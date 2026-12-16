# -*- coding: utf-8 -*-
"""
幻灯片版式分类器 —— 用本地多模态模型判断哪些页面适合数字人出场。

背景：数字人是全流程里唯一按秒外付费的环节，不该每页都上。
真正需要"人出镜"的是**信息密度低、靠讲述串场**的页面（标题页、章节过渡页、
总结页、结尾页）；正文页信息在 PPT 上，人出镜反而抢画面、还费钱。

原先前端用 `第一页 or 最后一页` 的位置启发式，遇到"封面+目录+3个章节页"
这类结构就会漏掉中间的过渡页。这里改为把**缩略图 + 讲稿**一起交给
本地部署的多模态模型判断版式。

模型：vLLM 托管的 gemma-4-moe（OpenAI 兼容接口），纯内网、零 API 成本。
"""

import base64
import concurrent.futures
import io
import json
import os
import re
import urllib.error
import urllib.request

# ── 配置 ────────────────────────────────────────────────────────────────
# 允许用 config_local.py 覆盖；缺省指向内网 vLLM 服务
_DEFAULTS = {
    "endpoint": "http://10.255.1.118:8000/v1",
    "model": "gemma-4-moe",
    "timeout": 60,          # 单页请求超时（秒）
    "max_workers": 4,       # 并发页数，别调太高以免把 vLLM 打满
    "max_image_px": 768,    # 缩略图送模型前的长边上限
    "enabled": True,
}


def _load_config() -> dict:
    cfg = dict(_DEFAULTS)
    try:
        from config_local import SLIDE_CLASSIFIER_CONFIG
        cfg.update(SLIDE_CLASSIFIER_CONFIG or {})
    except ImportError:
        pass
    # endpoint 允许写成 .../V1 或带尾斜杠，统一规整，避免拼出 //chat/completions
    cfg["endpoint"] = (cfg.get("endpoint") or "").rstrip("/")
    return cfg


CONFIG = _load_config()

# ── 页面类型 ────────────────────────────────────────────────────────────
# dh=True 的类型即"建议数字人出场"。判据是**信息密度**而非页码位置。
PAGE_TYPES = {
    "title":    {"label": "标题页", "dh": True,  "desc": "封面 / 课程标题页"},
    "section":  {"label": "过渡页", "dh": True,  "desc": "章节分隔 / 目录 / 导入页"},
    "summary":  {"label": "总结页", "dh": True,  "desc": "小结 / 回顾 / 要点归纳"},
    "closing":  {"label": "结尾页", "dh": True,  "desc": "结束语 / 致谢 / 答疑"},
    "content":  {"label": "内容页", "dh": False, "desc": "正文，含图表/代码/密集文字"},
}
_FALLBACK_TYPE = "content"

_PROMPT = """你是课件版式分析助手。下面是一页 PPT 的截图和它的讲稿备注。
请判断这一页属于哪种版式，用于决定是否让数字人讲师出镜。

版式类型（只能选一个）：
- title   标题页：课程封面、大标题页，正文极少
- section 过渡页：章节分隔页、目录页、导入设问页，起承上启下作用
- summary 总结页：小结、回顾、要点归纳
- closing 结尾页：结束语、致谢、答疑、联系方式
- content 内容页：讲解知识点的正文页，含较多文字、图表、表格、代码或截图

判断要点：
1. 以**画面信息密度**为主要依据：正文密集、有图表/代码/表格 → content
2. 标题页和过渡页通常画面很空，只有一两行大字
3. 不要只看页码位置，中间的章节分隔页同样是 section
4. **画面主体是软件截图、产品界面、操作演示、照片或示意图的，一律是 content**，
   哪怕文字很少、留白很多——这类页面要让学员看清画面，不是过渡页
5. 只有"没有具体内容、纯粹起引导/分隔作用"的页面才算 title/section/closing

讲稿备注：{notes}

只输出 JSON，不要任何解释或代码块标记：
{{"type": "上述五个类型之一", "reason": "12字以内的中文理由"}}"""


class ClassifierError(Exception):
    """分类失败。调用方应回退到位置启发式，而不是让整个预览挂掉。"""


# ── 图片处理 ────────────────────────────────────────────────────────────
def _encode_image(path: str, max_px: int) -> str:
    """缩略图 → base64 JPEG。

    预览图是 1920 宽的 PNG（约 200KB），判断版式用不上这个分辨率。
    缩到长边 768 再转 JPEG，请求体能小一个数量级，明显快于原图。
    """
    from PIL import Image

    with Image.open(path) as im:
        im = im.convert("RGB")
        if max(im.size) > max_px:
            ratio = max_px / max(im.size)
            im = im.resize((int(im.width * ratio), int(im.height * ratio)),
                           Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=80)
    return base64.b64encode(buf.getvalue()).decode("ascii")


# ── 模型调用 ────────────────────────────────────────────────────────────
def _extract_json(text: str) -> dict:
    """从模型输出里抠出 JSON。

    即便提示词写了"不要代码块"，模型仍可能裹 ```json fence 或加前后缀，
    直接 json.loads 会炸。先整体试，再退而求其次找第一个花括号块。
    """
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.MULTILINE).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    m = re.search(r"\{[^{}]*\}", text, re.DOTALL)
    if m:
        try:
            return json.loads(m.group(0))
        except json.JSONDecodeError:
            pass
    raise ClassifierError(f"模型输出非 JSON: {text[:120]}")


def _call_model(image_b64: str, notes: str, cfg: dict) -> dict:
    notes_part = (notes or "").strip()[:500] or "（本页无讲稿）"
    payload = {
        "model": cfg["model"],
        "messages": [{
            "role": "user",
            "content": [
                {"type": "image_url",
                 "image_url": {"url": f"data:image/jpeg;base64,{image_b64}"}},
                {"type": "text", "text": _PROMPT.format(notes=notes_part)},
            ],
        }],
        # 版式判断要的是稳定复现，不是创意：温度拉到 0
        "temperature": 0,
        "max_tokens": 120,
    }
    req = urllib.request.Request(
        f"{cfg['endpoint']}/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=cfg["timeout"]) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:200]
        raise ClassifierError(f"HTTP {e.code}: {detail}") from e
    except Exception as e:
        raise ClassifierError(f"{type(e).__name__}: {e}") from e

    try:
        content = body["choices"][0]["message"]["content"]
    except (KeyError, IndexError) as e:
        raise ClassifierError(f"响应结构异常: {str(body)[:200]}") from e
    return _extract_json(content)


def _classify_one(slide: dict, cfg: dict) -> dict:
    """判断单页。任何异常都收敛为 fallback 结果，不向上抛。"""
    page = slide.get("page")
    thumb = slide.get("thumbnail_path")
    try:
        if not thumb or not os.path.isfile(thumb):
            raise ClassifierError(f"缩略图不存在: {thumb}")
        result = _call_model(_encode_image(thumb, cfg["max_image_px"]),
                             slide.get("notes", ""), cfg)
        ptype = str(result.get("type", "")).strip().lower()
        if ptype not in PAGE_TYPES:
            # 模型偶尔会答"标题页"这类中文标签，做一次宽松映射
            ptype = next((k for k, v in PAGE_TYPES.items()
                          if v["label"] in str(result.get("type", ""))), _FALLBACK_TYPE)
        return {
            "page": page,
            "type": ptype,
            "label": PAGE_TYPES[ptype]["label"],
            "dh_recommended": PAGE_TYPES[ptype]["dh"],
            "reason": str(result.get("reason", ""))[:30],
            "source": "model",
        }
    except Exception as e:
        print(f"[SlideClassifier] 第 {page} 页判断失败，回退启发式: {e}")
        return {
            "page": page,
            "type": _FALLBACK_TYPE,
            "label": PAGE_TYPES[_FALLBACK_TYPE]["label"],
            "dh_recommended": False,   # 由 classify_slides 统一按位置兜底
            "reason": "模型不可用",
            "source": "fallback",
        }


# ── 对外接口 ────────────────────────────────────────────────────────────
def health(cfg: dict | None = None) -> dict:
    """探活。前端据此决定要不要展示"智能推荐"入口。"""
    cfg = cfg or CONFIG
    if not cfg.get("enabled", True):
        return {"available": False, "reason": "已在配置中关闭"}
    try:
        req = urllib.request.Request(f"{cfg['endpoint']}/models")
        with urllib.request.urlopen(req, timeout=5) as resp:
            models = json.loads(resp.read().decode("utf-8"))
        ids = [m.get("id") for m in models.get("data", [])]
        return {
            "available": cfg["model"] in ids,
            "model": cfg["model"],
            "served_models": ids,
            "endpoint": cfg["endpoint"],
        }
    except Exception as e:
        return {"available": False, "reason": f"{type(e).__name__}: {e}",
                "endpoint": cfg["endpoint"]}


def classify_slides(slides: list[dict], cfg: dict | None = None) -> list[dict]:
    """批量判断，返回与入参同序的结果列表。

    slides 每项需含 page / thumbnail_path / notes。
    并发发请求：19 页串行要一分多钟，用户在前端干等；并发 4 路后降到十几秒。
    """
    cfg = cfg or CONFIG
    if not slides:
        return []

    results: dict[int, dict] = {}
    workers = max(1, min(int(cfg.get("max_workers", 4)), len(slides)))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(_classify_one, s, cfg): s.get("page") for s in slides}
        for fut in concurrent.futures.as_completed(futures):
            r = fut.result()          # _classify_one 内部已兜底，不会抛
            results[r["page"]] = r

    ordered = [results[s["page"]] for s in slides]

    # 全部失败（服务挂了）时退回原有的位置启发式，保证功能可用
    if ordered and all(r["source"] == "fallback" for r in ordered):
        print("[SlideClassifier] 模型整体不可用，全量回退首尾页启发式")
        for i, r in enumerate(ordered):
            if i == 0 or i == len(ordered) - 1:
                r.update(dh_recommended=True, label="首/尾页", reason="模型不可用")

    # 无讲稿的页面合成不出语音，数字人无从口型同步，一律不推荐。
    # 放在最后统一压制，模型判成什么类型都不例外。
    notes_by_page = {s["page"]: (s.get("notes") or "").strip() for s in slides}
    for r in ordered:
        if r["dh_recommended"] and not notes_by_page.get(r["page"]):
            r.update(dh_recommended=False, reason="无讲稿，不生成语音")
    return ordered
