# -*- coding: utf-8 -*-
"""
AI 语音审听质检模块（双模式可插拔：asr_llm / native_audio）

设计目标：
1. asr_llm 模式（当前默认，立即可用）：
   - 使用阿里云百炼 paraformer-realtime-v2 对每页 WAV 音频进行听写；
   - 使用 pypinyin 进行代码级同音异形字硬过滤（如 得/的、五/5、会/慧 拼音一致绝不误报错读字）；
   - 将原讲稿、ASR 听写稿与异音字候选交给内网 gemma-4-moe（10.255.1.118:8000/v1）并发生成质检报告。
2. native_audio 模式（预留无缝升级）：
   - 后续 118 服务器部署原生音频大模型（如 Qwen2.5-Omni-7B / 带音频塔 Gemma-4-E4B）后，
     只需在 config_local.py 中将 AUDIO_REVIEW_CONFIG["mode"] 改为 "native_audio" 即可切换。
3. 容错降级：任何单页质检异常或网络超时均降级为 status="unchecked"，绝不阻塞人工审听与出片。
"""

import base64
import concurrent.futures
import difflib
import json
import os
import re
import subprocess
import tempfile
from typing import Callable, Dict, List, Optional

import requests


_DEFAULTS = {
    "enabled": True,
    "mode": "asr_llm",  # "asr_llm" | "native_audio"
    "llm_endpoint": "http://10.255.1.118:8000/v1",
    "llm_model": "gemma-4-moe",
    "audio_llm_endpoint": "http://10.255.1.118:8000/v1",
    "audio_llm_model": "Qwen2.5-Omni-7B",
    "second_pass_verify": True,
    "second_pass_model": "qwen3-asr-flash",
    "second_pass_url": "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
    "timeout": 75,
    "max_workers": 4,
}


def _load_config() -> dict:
    cfg = dict(_DEFAULTS)
    try:
        from config_local import SLIDE_CLASSIFIER_CONFIG
        if SLIDE_CLASSIFIER_CONFIG:
            if SLIDE_CLASSIFIER_CONFIG.get("endpoint"):
                cfg["llm_endpoint"] = SLIDE_CLASSIFIER_CONFIG["endpoint"]
            if SLIDE_CLASSIFIER_CONFIG.get("model"):
                cfg["llm_model"] = SLIDE_CLASSIFIER_CONFIG["model"]
    except ImportError:
        pass
    try:
        from config_local import AUDIO_REVIEW_CONFIG
        cfg.update(AUDIO_REVIEW_CONFIG or {})
    except ImportError:
        pass
    cfg["llm_endpoint"] = (cfg.get("llm_endpoint") or "").rstrip("/")
    cfg["audio_llm_endpoint"] = (cfg.get("audio_llm_endpoint") or "").rstrip("/")
    return cfg


def _get_dashscope_key() -> str:
    try:
        from config_local import DASHSCOPE_API_KEY
        return DASHSCOPE_API_KEY or ""
    except ImportError:
        return os.environ.get("DASHSCOPE_API_KEY", "")


# ── 拼音同音字硬过滤 ────────────────────────────────────────────────────────

_PUNCT_RE = re.compile(r"[\s，。！？；、：,.!?;:\"'“”‘’（）()【】\[\]《》<>—–\-~～·…/\\]+")
_DIGIT_TO_CN = str.maketrans("0123456789", "零一二三四五六七八九")
# 常见英文单字母在中文语境下的近似读音，防止如 "5G" vs "五忌" 被误判为错读
_LETTER_CN_PHONETIC = {
    "a": "ei", "b": "bi", "c": "si", "d": "di", "e": "yi", "f": "ef",
    "g": "ji", "h": "ei", "i": "ai", "j": "jei", "k": "kei", "l": "el",
    "m": "em", "n": "en", "o": "ou", "p": "pi", "q": "qiu", "r": "a",
    "s": "es", "t": "ti", "u": "you", "v": "wei", "w": "da", "x": "eks",
    "y": "wai", "z": "zi",
}


def _strip_punct(s: str) -> str:
    return _PUNCT_RE.sub("", s or "")


def _to_pinyin_str(s: str) -> str:
    """将中文/数字/单字母缩写转为标准化拼音序列，用于精准过滤同音异形字（含 5G/五忌 等）。"""
    if not s:
        return ""
    s_norm = s.lower().translate(_DIGIT_TO_CN)
    try:
        from pypinyin import Style, pinyin
        tokens = []
        for ch in s_norm:
            if "a" <= ch <= "z":
                tokens.append(_LETTER_CN_PHONETIC.get(ch, ch))
            else:
                pys = pinyin(ch, style=Style.NORMAL, errors="default")
                if pys and pys[0] and pys[0][0]:
                    tokens.append(pys[0][0])
        return " ".join(tokens)
    except Exception:
        return s_norm


def _find_non_homophone_diffs(ref_text: str, asr_text: str) -> List[Dict[str, str]]:
    """
    对比原讲稿与 ASR 听写稿，用 pypinyin 硬过滤掉所有同音异形字（如 得/的、会/慧、5/五），
    仅返回读音确实不同的【异音替换】或【明显漏字/多字】候选。
    """
    ref_clean = _strip_punct(ref_text)
    asr_clean = _strip_punct(asr_text)
    if not ref_clean or not asr_clean:
        return []

    sm = difflib.SequenceMatcher(None, ref_clean, asr_clean)
    diffs: List[Dict[str, str]] = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        r_seg = ref_clean[i1:i2]
        a_seg = asr_clean[j1:j2]
        ctx_l = ref_clean[max(0, i1 - 4):i1]
        ctx_r = ref_clean[i2:min(len(ref_clean), i2 + 4)]
        ctx = f"{ctx_l}【{r_seg}】{ctx_r}" if r_seg else f"{ctx_l}【缺失】{ctx_r}"

        if tag == "replace":
            # 拼音完全相同 -> 同音异形字（如 得/的、五/5、会/慧），硬过滤不报误读！
            if _to_pinyin_str(r_seg) == _to_pinyin_str(a_seg):
                continue
            diffs.append({
                "kind": "mispronounce",
                "original": r_seg,
                "heard": a_seg,
                "context": ctx,
            })
        elif tag == "delete" and len(r_seg) >= 1:
            # 忽略单字虚词微弱吞音以外的漏字，全部交由 LLM 结合上下文判定
            diffs.append({
                "kind": "missing",
                "original": r_seg,
                "heard": "",
                "context": ctx,
            })
        elif tag == "insert" and len(a_seg) >= 2:
            diffs.append({
                "kind": "extra",
                "original": "",
                "heard": a_seg,
                "context": ctx,
            })
    return diffs[:15]


# ── ASR 听写层（16kHz 单声道 WAV 转码 + Paraformer 听写）────────────────────

def _ensure_16k_wav(audio_path: str) -> tuple[str, bool]:
    """确保音频为 16kHz 单声道 WAV，返回 (wav_path, is_temp)。"""
    tmp_wav = tempfile.NamedTemporaryFile(suffix="_16k.wav", delete=False)
    tmp_wav.close()
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", audio_path, "-ac", "1", "-ar", "16000", "-f", "wav", tmp_wav.name,
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=30)
    if r.returncode == 0 and os.path.isfile(tmp_wav.name) and os.path.getsize(tmp_wav.name) > 44:
        return tmp_wav.name, True
    try:
        os.remove(tmp_wav.name)
    except OSError:
        pass
    return audio_path, False


def _transcribe_paraformer_with_spans(audio_path: str) -> tuple[str, List[dict]]:
    """返回 (完整听写文本, 句子级时间戳列表[{'start_sec', 'end_sec', 'text'}])。"""
    api_key = _get_dashscope_key()
    if not api_key:
        raise RuntimeError("未配置 DASHSCOPE_API_KEY，无法调用 Paraformer 听写")
    import dashscope
    from dashscope.audio.asr import Recognition

    dashscope.api_key = api_key
    wav16k, is_tmp = _ensure_16k_wav(audio_path)
    try:
        rec = Recognition(model="paraformer-realtime-v2", format="wav", sample_rate=16000, callback=None)
        res = rec.call(wav16k)
        if res.status_code != 200:
            raise RuntimeError(f"Paraformer HTTP {res.status_code}: {res.message}")
        sents = res.get_sentence() or []
        spans = []
        texts = []
        for s in sents:
            txt = (s.get("text") or "").strip()
            if not txt:
                continue
            texts.append(txt)
            bt = float(s.get("begin_time") or 0) / 1000.0
            et = float(s.get("end_time") or 0) / 1000.0
            raw_words = s.get("words") or []
            words = []
            for w in raw_words:
                wt = (w.get("text") or "").strip()
                if not wt:
                    continue
                words.append({
                    "text": wt,
                    "start_sec": float(w.get("begin_time") or 0) / 1000.0,
                    "end_sec": float(w.get("end_time") or 0) / 1000.0,
                })
            spans.append({"start_sec": round(bt, 2), "end_sec": round(et, 2), "text": txt, "words": words})
        return "".join(texts).strip(), spans
    finally:
        if is_tmp and os.path.exists(wav16k):
            try:
                os.remove(wav16k)
            except OSError:
                pass


def _fmt_mmss(sec: float) -> str:
    s = max(0, int(round(float(sec))))
    return f"{s // 60:02d}:{s % 60:02d}"


def _char_pos_to_sec(sp: dict, char_pos: int, total_chars: int) -> float:
    """将句子内去标点字符偏移量精确映射到词级时间戳（秒）；无词级时间戳时按比例线性插值。"""
    st = float(sp.get("start_sec") or 0.0)
    ed = float(sp.get("end_sec") or st)
    words = sp.get("words") or []
    if words:
        cur = 0
        for w in words:
            wc = _strip_punct(w.get("text") or "")
            wlen = len(wc)
            if wlen == 0:
                continue
            if char_pos < cur + wlen:
                w_st = float(w.get("start_sec") or st)
                w_ed = float(w.get("end_sec") or w_st)
                frac = (char_pos - cur) / max(1, wlen)
                return round(w_st + frac * max(0.0, w_ed - w_st), 1)
            cur += wlen
        # 超过最后一个词则返回句末
        return round(float(words[-1].get("end_sec") or ed), 1)
    ratio = max(0.0, min(1.0, char_pos / max(1, total_chars)))
    return round(st + ratio * max(0.0, ed - st), 1)


def _locate_issue_time(issue: dict, spans: List[dict]) -> tuple[Optional[float], Optional[float], str]:
    """根据 issue 的 heard / original 文本精确定位原稿在音频中开始的时间点（秒）。"""
    if not spans:
        return None, None, ""
    needle = _strip_punct(issue.get("heard") or "")
    orig_needle = _strip_punct(issue.get("original") or "")
    if not needle and not orig_needle:
        return None, None, ""

    matched_sp = None
    match_pos = 0
    match_len = 0

    # 1. 优先精确子串命中（先匹配 heard，再匹配 original）
    for sp in spans:
        sc = _strip_punct(sp["text"])
        if not sc:
            continue
        if needle and needle in sc:
            matched_sp = sp
            match_pos = sc.find(needle)
            match_len = len(needle)
            break
        if orig_needle and orig_needle in sc:
            matched_sp = sp
            match_pos = sc.find(orig_needle)
            match_len = len(orig_needle)
            break

    # 2. 次选最长公共子串匹配度最高的一句，并取公共子串起点推算原稿起点
    if matched_sp is None:
        best_score = 0.0
        target = needle or orig_needle
        for sp in spans:
            sc = _strip_punct(sp["text"])
            if not sc:
                continue
            m = difflib.SequenceMatcher(None, target, sc).find_longest_match(0, len(target), 0, len(sc))
            score = m.size / max(1, min(len(target), 12))
            if score > best_score:
                best_score = score
                matched_sp = sp
                match_pos = max(0, m.b - m.a)
                match_len = len(target)
        if best_score < 0.30:
            matched_sp = None

    if matched_sp is None:
        return None, None, ""

    sc = _strip_punct(matched_sp["text"])
    exact_start = _char_pos_to_sec(matched_sp, match_pos, len(sc))
    exact_end = _char_pos_to_sec(matched_sp, min(len(sc), match_pos + max(1, match_len)), len(sc))
    if exact_end < exact_start:
        exact_end = exact_start
    return exact_start, exact_end, f"{_fmt_mmss(exact_start)} 起"


# ── LLM 质检比对层（复用内网 gemma-4-moe）──────────────────────────────────

_AUDIT_SYSTEM_PROMPT = """你是严谨、克制的中文课程配音质检助手（目标是**高准确率、极低误报**）。
你将收到：
1. 【原讲稿】（PPT 原文）
2. 【实际朗读稿】（送给 TTS 合成的文本）
3. 【ASR 听写稿】（实际音频转写结果）
4. 【已过滤同音字后的异音/漏字候选】（已由代码用拼音过滤掉所有同音异形字）

请严格遵守以下【禁报红线】，**绝不制造误报噪音**：
1. **严禁因为 ASR 少打/多打标点而报断句错误**：ASR 转写中文流畅口语时经常省略顿号（`、`）、逗号（`，`）或改变句号位置，这**不代表配音缺乏停顿**！例如“沟通、礼仪、谈判”听写成“沟通礼仪谈判”、“知识、能力、素养”听写成“知识能力素养”属于正常 ASR 现象，**一律不报错**！
2. **严禁把同音异形字或数字/字母等价写法报成错读**：例如 `得/的`、`五/5`、`五忌/5G`、`会/慧`、`在/再`、`章/张`、`做/作`，**一律不报错**！
3. **严禁误报邮箱/网址/年份**：只要 ASR 听写中完整包含了邮箱数字和域名（哪怕中间多了一个标点如 `623765443。@qq.com`），说明读音完全正确，**不报错**！
4. **单字音近模糊且语义通顺的谨慎处理**：若仅单个虚词（如“这/照”“件/届”）在 ASR 中出现轻微误听但上下文完整，标注为 `"warn"`（轻微疑似）而非 `"error"`。

【只检出真正影响课程质量的高置信问题】：
- `mispronounce`（错读字）：**异音实词**读错（如“展后答谢”读成“点后答谢”、“沿着”读成“研制”、“台阶”读成“塔阶”）；
- `missing`（漏读/多读）：关键实词被漏读（如“商务礼仪六原则”漏读成“商务礼六原则”），或凭空多读出原文没有的字（如多出“借字”）；
- `prosody`（严重断词错位）：仅当**明确改变了词义或把词切碎**时才报（例如“四项目的”读成语义不通的错位，或明显整句混乱）；普通并列顿号缺失绝不报！

如果本页没有上述高置信问题，status **必须**返回 `"pass"`，issues 返回 `[]`。

严格按如下 JSON 格式输出（不要输出多余解释）：
{
  "status": "pass" | "warn" | "error",
  "summary": "一句话总结",
  "issues": [
    {
      "type": "mispronounce" | "missing" | "prosody",
      "severity": "high" | "low",
      "original": "原稿片段（保留4-12字上下文便于定位）",
      "heard": "ASR 实际听写对应片段",
      "reason": "简短原因说明",
      "suggestion": "建议如何修改朗读稿"
    }
  ],
  "suggested_tts_text": ""
}"""


def _slice_audio_clip(audio_path: str, start_sec: float, end_sec: Optional[float] = None) -> Optional[str]:
    """切出疑似错读点前后约 7-9 秒的 16kHz 单声道 WAV 临时片段，供二次复核使用。"""
    clip_st = max(0.0, float(start_sec) - 2.2)
    span_ed = float(end_sec) if end_sec is not None else (float(start_sec) + 3.0)
    clip_dur = min(10.0, max(7.0, (span_ed - clip_st) + 2.2))
    tmp_wav = tempfile.NamedTemporaryFile(suffix="_clip.wav", delete=False)
    tmp_wav.close()
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-ss", f"{clip_st:.2f}", "-t", f"{clip_dur:.2f}",
        "-i", audio_path, "-ac", "1", "-ar", "16000", "-f", "wav", tmp_wav.name,
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=20)
    if r.returncode == 0 and os.path.isfile(tmp_wav.name) and os.path.getsize(tmp_wav.name) > 44:
        return tmp_wav.name
    try:
        os.remove(tmp_wav.name)
    except OSError:
        pass
    return None


def _verify_issue_second_pass(audio_path: str, issue: dict, cfg: dict) -> dict:
    """
    轻量二次复核（qwen3-asr-flash，仅切 ~7s 片段）：
    - 两家 ASR 均与原稿不一致 -> tier='confirmed'（红标：检出错读）
    - qwen3-asr-flash 听写拼音与原稿一致 -> tier='subtle'（灰蓝标：轻微含糊/仅初审提示，仍保留时间点供按需点听）
    """
    out = dict(issue)
    out.setdefault("tier", "confirmed" if issue.get("type") in ("mispronounce", "missing") else "subtle")
    if not cfg.get("second_pass_verify", True):
        return out
    api_key = _get_dashscope_key()
    st_sec = issue.get("start_sec")
    orig_clean = _strip_punct(issue.get("original") or "")
    if not api_key or st_sec is None or not orig_clean or not audio_path or not os.path.isfile(audio_path):
        return out

    clip_path = _slice_audio_clip(audio_path, st_sec, issue.get("end_sec"))
    if not clip_path:
        return out
    try:
        with open(clip_path, "rb") as f:
            b64 = base64.b64encode(f.read()).decode("utf-8")
        payload = {
            "model": cfg.get("second_pass_model") or "qwen3-asr-flash",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_audio",
                            "input_audio": {"data": f"data:audio/wav;base64,{b64}"},
                        }
                    ],
                }
            ],
            "extra_body": {"asr_options": {"language": "zh", "enable_itn": False}},
        }
        r = requests.post(
            cfg.get("second_pass_url") or "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json=payload,
            timeout=20,
        )
        if r.status_code != 200:
            return out
        v2_text = ((r.json().get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        v2_text = v2_text.strip()
        if not v2_text:
            return out

        orig_py = _to_pinyin_str(orig_clean)
        v2_py = _to_pinyin_str(_strip_punct(v2_text))
        matched = bool(orig_py and orig_py in v2_py)
        # 若原稿较长且切片开头略截掉1字，检查差异核心词是否也在二次复核中完整命中
        if not matched and len(orig_py.split()) >= 4:
            o_toks = orig_py.split()
            v_toks = v2_py.split()
            m = difflib.SequenceMatcher(None, o_toks, v_toks).find_longest_match(0, len(o_toks), 0, len(v_toks))
            if m.size >= len(o_toks) - 1:
                matched = True

        out["verified_asr"] = v2_text
        if matched:
            out["tier"] = "subtle"
            out["severity"] = "low"
            out["verify_note"] = f"二次复核听清（{v2_text[:32]}），可能为轻微含糊或初审误听"
        else:
            out["tier"] = "confirmed"
            out["severity"] = "high"
            out["verify_note"] = f"二次复核同样存在差异（{v2_text[:32]}）"
    except Exception:
        pass
    finally:
        try:
            os.remove(clip_path)
        except OSError:
            pass
    return out


def _extract_json(raw: str) -> dict:
    txt = (raw or "").strip()
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", txt, re.S)
    if m:
        txt = m.group(1)
    else:
        s = txt.find("{")
        e = txt.rfind("}")
        if s != -1 and e != -1 and e > s:
            txt = txt[s:e + 1]
    return json.loads(txt)


def _audit_asr_plus_llm(
    audio_path: str,
    display_text: str,
    tts_text: str,
    cfg: dict,
) -> dict:
    asr_text, spans = _transcribe_paraformer_with_spans(audio_path)
    if not asr_text:
        return {
            "status": "warn",
            "summary": "音频听写结果为空，请人工确认是否有声",
            "asr_text": "",
            "issues": [{"type": "missing", "severity": "high", "original": display_text[:30], "heard": "(无声/空)", "reason": "ASR 未识别出有效语音", "suggestion": "请点击试听确认音频是否正常", "start_sec": 0.0, "end_sec": 3.0, "time_range": "00:00 ~ 00:03"}],
            "suggested_tts_text": "",
        }

    # 用拼音硬过滤同音异形字，给 LLM 精准的异音候选（对比 display_text 与 tts_text 取交集最小差异）
    diffs_disp = _find_non_homophone_diffs(display_text, asr_text)
    diffs_tts = _find_non_homophone_diffs(tts_text, asr_text) if tts_text and tts_text != display_text else diffs_disp
    diffs = diffs_tts if len(diffs_tts) <= len(diffs_disp) else diffs_disp

    user_msg = (
        f"【原讲稿】：\n{display_text}\n\n"
        f"【实际朗读稿】：\n{tts_text or display_text}\n\n"
        f"【ASR 听写稿】：\n{asr_text}\n\n"
        f"【已过滤同音字后的异音/漏字候选】：\n"
        f"{json.dumps(diffs, ensure_ascii=False) if diffs else '无异音/漏字差异（若无明显语义错位，请直接返回 pass）'}"
    )

    payload = {
        "model": cfg["llm_model"],
        "messages": [
            {"role": "system", "content": _AUDIT_SYSTEM_PROMPT},
            {"role": "user", "content": user_msg},
        ],
        "temperature": 0.0,
        "max_tokens": 900,
    }
    r = requests.post(f"{cfg['llm_endpoint']}/chat/completions", json=payload, timeout=cfg["timeout"])
    r.raise_for_status()
    content = r.json()["choices"][0]["message"]["content"]
    parsed = _extract_json(content)

    # 二次代码硬过滤：
    # 1) 同音异形字（含 5G/五忌、得/的、四步/四部、纬/尾）误判为 mispronounce/missing -> 剔除
    # 2) 纯标点差异（去标点后原稿与听写拼音完全一致）被误判为 prosody -> 剔除
    raw_issues = parsed.get("issues") or []
    clean_issues = []
    for iss in raw_issues:
        itype = iss.get("type", "warn")
        orig_s = _strip_punct(iss.get("original", ""))
        heard_s = _strip_punct(iss.get("heard", ""))
        if orig_s and heard_s and _to_pinyin_str(orig_s) == _to_pinyin_str(heard_s):
            if itype in ("mispronounce", "missing"):
                continue
            # 若仅因 ASR 漏打顿号/逗号而报 prosody，剔除噪音
            reason_s = iss.get("reason") or ""
            if itype == "prosody" and any(k in reason_s for k in ("缺乏停顿", "顿号", "停顿较短", "逗号", "标点")):
                continue
        st_sec, ed_sec, tr = _locate_issue_time(iss, spans)
        clean_issues.append({
            "type": itype,
            "severity": iss.get("severity", "high" if itype in ("mispronounce", "missing") else "low"),
            "original": iss.get("original", ""),
            "heard": iss.get("heard", ""),
            "reason": iss.get("reason", ""),
            "suggestion": iss.get("suggestion", ""),
            "start_sec": st_sec,
            "end_sec": ed_sec,
            "time_range": tr,
        })

    # 轻量二次复核（qwen3-asr-flash 并发切 7s 片段交叉核验，总增耗 ~1.5-2s）：
    # 两家均错 -> tier="confirmed"（检出错读）；仅初审怀疑、二审听清 -> tier="subtle"（轻微含糊保留提醒）
    if clean_issues and cfg.get("second_pass_verify", True):
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(clean_issues))) as ex:
            clean_issues = list(ex.map(lambda item: _verify_issue_second_pass(audio_path, item, cfg), clean_issues))

    status = parsed.get("status", "pass")
    if not clean_issues:
        status = "pass"
        summary = "发音清晰准确，未发现明显问题"
    else:
        confirmed_cnt = sum(1 for i in clean_issues if i.get("tier") == "confirmed")
        subtle_cnt = len(clean_issues) - confirmed_cnt
        if confirmed_cnt > 0:
            status = "error"
            if subtle_cnt > 0:
                summary = f"检出 {confirmed_cnt} 处高置信错读，另有 {subtle_cnt} 处轻微含糊提示"
            elif len(clean_issues) < len(raw_issues):
                summary = f"检出 {confirmed_cnt} 处错读，建议点击时间段复听"
            else:
                summary = parsed.get("summary") or f"检出 {confirmed_cnt} 处错读，建议点击时间段复听"
        else:
            status = "warn"
            summary = f"二次复核未见明显错字，保留 {subtle_cnt} 处轻微含糊提示（可按需点听）"

    return {
        "status": status,
        "summary": summary,
        "asr_text": asr_text,
        "issues": clean_issues,
        "suggested_tts_text": (parsed.get("suggested_tts_text") or "").strip(),
    }


def _audit_native_audio(audio_path: str, display_text: str, tts_text: str, cfg: dict) -> dict:
    """预留原生音频大模型接口（OpenAI 兼容 input_audio）。"""
    wav16k, is_tmp = _ensure_16k_wav(audio_path)
    try:
        b64 = base64.b64encode(open(wav16k, "rb").read()).decode("utf-8")
    finally:
        if is_tmp and os.path.exists(wav16k):
            try:
                os.remove(wav16k)
            except OSError:
                pass

    prompt = (
        f"{_AUDIT_SYSTEM_PROMPT}\n\n"
        f"【原讲稿】：\n{display_text}\n\n"
        f"【实际朗读稿】：\n{tts_text or display_text}"
    )
    payload = {
        "model": cfg["audio_llm_model"],
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "input_audio", "input_audio": {"data": b64, "format": "wav"}},
                    {"type": "text", "text": prompt},
                ],
            }
        ],
        "temperature": 0.0,
        "max_tokens": 900,
    }
    r = requests.post(f"{cfg['audio_llm_endpoint']}/chat/completions", json=payload, timeout=cfg["timeout"])
    r.raise_for_status()
    parsed = _extract_json(r.json()["choices"][0]["message"]["content"])
    issues = parsed.get("issues") or []
    status = parsed.get("status", "pass" if not issues else "warn")
    return {
        "status": status if issues else "pass",
        "summary": parsed.get("summary") or ("发音清晰准确，未发现明显问题" if not issues else f"发现 {len(issues)} 处疑似问题"),
        "asr_text": "",
        "issues": issues,
        "suggested_tts_text": (parsed.get("suggested_tts_text") or "").strip(),
    }


def audit_slide_audio(
    audio_path: str,
    display_text: str,
    tts_text: str = "",
    cfg: Optional[dict] = None,
) -> dict:
    """对单页音频执行 AI 质检，失败时优雅降级为 unchecked，不抛出异常。"""
    conf = cfg or _load_config()
    if not conf.get("enabled", True):
        return {"status": "unchecked", "summary": "AI 质检未启用，请人工试听", "asr_text": "", "issues": [], "suggested_tts_text": ""}
    if not (display_text or tts_text or "").strip():
        return {"status": "pass", "summary": "本页无讲稿（静音过渡页）", "asr_text": "", "issues": [], "suggested_tts_text": ""}
    if not audio_path or not os.path.isfile(audio_path):
        return {"status": "unchecked", "summary": "音频文件缺失", "asr_text": "", "issues": [], "suggested_tts_text": ""}

    try:
        if conf.get("mode") == "native_audio":
            return _audit_native_audio(audio_path, display_text, tts_text, conf)
        return _audit_asr_plus_llm(audio_path, display_text, tts_text, conf)
    except Exception as e:
        print(f"[WARN] [AudioAudit] 单页质检降级 ({os.path.basename(audio_path)}): {e}")
        return {
            "status": "unchecked",
            "summary": f"AI 初审暂不可用（请人工试听）",
            "asr_text": "",
            "issues": [],
            "suggested_tts_text": "",
        }


def audit_all_slides(
    slides_list: List[dict],
    cfg: Optional[dict] = None,
    progress_cb: Optional[Callable[[int, int], None]] = None,
) -> Dict[int, dict]:
    """
    并发质检所有页面，返回 {page_num: report_dict}。
    slides_list 每项需包含 page_num, audio, notes_display, notes_tts。
    """
    conf = cfg or _load_config()
    total = len(slides_list)
    if total == 0:
        return {}

    results: Dict[int, dict] = {}
    done = 0
    max_workers = max(1, min(int(conf.get("max_workers", 4)), total))

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        fut_map = {
            pool.submit(
                audit_slide_audio,
                s.get("audio", ""),
                s.get("notes_display", ""),
                s.get("notes_tts", ""),
                conf,
            ): s["page_num"]
            for s in slides_list
        }
        for fut in concurrent.futures.as_completed(fut_map):
            pnum = fut_map[fut]
            try:
                results[pnum] = fut.result()
            except Exception as e:
                results[pnum] = {"status": "unchecked", "summary": f"质检异常: {e}", "asr_text": "", "issues": [], "suggested_tts_text": ""}
            done += 1
            if progress_cb:
                try:
                    progress_cb(done, total)
                except Exception:
                    pass
    return results
