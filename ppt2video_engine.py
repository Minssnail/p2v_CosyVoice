import os
# --- 🟢 网络修复 ---
os.environ.pop("HTTP_PROXY", None)
os.environ.pop("HTTPS_PROXY", None)
os.environ.pop("http_proxy", None)
os.environ.pop("https_proxy", None)

import asyncio
import subprocess
import tempfile
import win32com.client
import pythoncom
import shutil
import random
import json
import aiohttp
import edge_tts
import threading
import time as _time
from pptx import Presentation 

try:
    import azure.cognitiveservices.speech as speechsdk
    AZURE_AVAILABLE = True
except ImportError:
    AZURE_AVAILABLE = False

# ================= ⚙️ 引擎配置 =================
TTS_PROVIDER = os.environ.get("TTS_PROVIDER", "cosyvoice").lower()

# 从本地配置文件读取敏感信息（config_local.py 不纳入版本控制）
try:
    from config_local import (
        AZURE_SPEECH_KEY, AZURE_SPEECH_REGION, COSYVOICE_SERVERS,
        DASHSCOPE_API_KEY, DASHSCOPE_MODEL
    )
except ImportError:
    print("[WARN] 未找到 config_local.py，请从 config_local.example.py 复制并填写实际配置")
    AZURE_SPEECH_KEY = ""
    AZURE_SPEECH_REGION = "eastus"
    COSYVOICE_SERVERS = [
        {"host": "YOUR_GPU_SERVER_IP", "port_range": (9880, 9888)},
    ]
    DASHSCOPE_API_KEY = ""
    DASHSCOPE_MODEL = "cosyvoice-v3.5-plus"

def _interleave_urls_by_host(urls):
    """
    按 Host IP 交错排列 URL，以优化物理负载均衡
    输入: [A1, A2, A3, B1, B2]
    输出: [A1, B1, A2, B2, A3]
    """
    from collections import defaultdict
    from urllib.parse import urlparse
    
    by_host = defaultdict(list)
    for url in urls:
        parsed = urlparse(url)
        host = parsed.hostname or (parsed.netloc.split(':')[0] if parsed.netloc else url.split('//')[-1].split(':')[0]) or "unknown"
        by_host[host].append(url)
        
    hosts = sorted(list(by_host.keys()))
    lists = [by_host[h] for h in hosts]
    
    interleaved = []
    while any(lists):
        for lst in lists:
            if lst:
                interleaved.append(lst.pop(0))
    return interleaved

# 自动发现所有可用实例（跨多台服务器）
async def _discover_cosyvoice_instances():
    """
    扫描所有服务器并返回所有真正可用的CosyVoice实例
    1. TCP连接测试 (快速筛选)
    2. API健康检查 (验证服务可用性)
    """
    import socket
    import aiohttp

    # 第一步：TCP快速扫描
    tcp_alive = []
    print("[CHECK] 开始TCP端口扫描...")

    for server_config in COSYVOICE_SERVERS:
        host = server_config["host"]
        port_start, port_end = server_config["port_range"]

        for port in range(port_start, port_end + 1):
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.settimeout(1)
                result = s.connect_ex((host, port))
                s.close()
                if result == 0:
                    tcp_alive.append(f"http://{host}:{port}")
            except:
                pass

    if not tcp_alive:
        print("[ERROR] 未发现任何可用实例!")
        return []

    print(f"[CHECK] TCP扫描完成: 发现 {len(tcp_alive)} 个端口开放")

    # 第二步：并发API健康检查
    print("[CHECK] 开始API健康检查...")

    async def check_api健康(url):
        """检查单个实例的API可用性"""
        try:
            timeout = aiohttp.ClientTimeout(total=10)  # 10秒超时
            async with aiohttp.ClientSession(timeout=timeout) as session:
                # 尝试访问健康检查端点或根路径
                for ep in [f"{url}/api/health", f"{url}/health"]:
                    try:
                        async with session.get(ep) as resp:
                            if resp.status == 200:
                                return url, True
                    except:
                        pass

                # 如果/health不存在，尝试测试TTS端点是否响应
                # 发送一个极短的测试请求
                try:
                    data = aiohttp.FormData()
                    data.add_field("tts_text", "测试")
                    data.add_field("speaker_id", "test")

                    async with session.post(f"{url}/api/tts/zero_shot", data=data) as resp:
                        # 只要能响应就认为是可用的（可能返回错误，但服务活着）
                        return url, True
                except:
                    pass

                return url, False

        except Exception as e:
            return url, False

    # 并发检查所有实例
    tasks = [check_api健康(url) for url in tcp_alive]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    # 筛选真正可用的实例
    api_alive = []
    for result in results:
        if isinstance(result, tuple):
            url, is_healthy = result
            if is_healthy:
                api_alive.append(url)
                print(f"  [OK] {url}")
            else:
                print(f"  [FAIL] {url} - API无响应")
        else:
            # 处理异常情况
            pass

    print(f"[CHECK] API健康检查完成: {len(api_alive)}/{len(tcp_alive)} 个实例可用")

    return _interleave_urls_by_host(api_alive)

# 同步版本的TCP扫描（用于快速预检）
def _discover_cosyvoice_instances_tcp_only():
    """仅TCP扫描版本（同步），用于向后兼容"""
    import socket
    alive = []

    for server_config in COSYVOICE_SERVERS:
        host = server_config["host"]
        port_start, port_end = server_config["port_range"]

        for port in range(port_start, port_end + 1):
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.settimeout(1)
                result = s.connect_ex((host, port))
                s.close()
                if result == 0:
                    alive.append(f"http://{host}:{port}")
            except:
                pass

    return _interleave_urls_by_host(alive)

# 并发数将在任务启动时根据实例数量动态调整
# 原则：每个实例分配1个并发请求，充分利用所有实例
MAX_TTS_CONCURRENT = 1  # 初始值，任务启动时会动态调整

# 默认实例列表（启动时会动态发现）
COSYVOICE_API_URLS = []  # 初始为空，任务启动时会通过 _discover_cosyvoice_instances() 动态发现

MAX_RENDER_CONCURRENT = 8

# 背景图路径与多学科演播室预设
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
BACKGROUND_IMAGE_PATH = os.path.join(BASE_DIR, 'static', 'assets', 'bg_tech.png')

STUDIO_BG_PRESETS = {
    "tech":       {"label": "科技前沿", "desc": "计算机 / AI / 工科", "file": "bg_tech.png"},
    "humanities": {"label": "书香人文", "desc": "文学 / 历史 / 外语 / 教育", "file": "bg_humanities.png"},
    "business":   {"label": "经管商务", "desc": "经管 / 金融 / 法学 / 企培", "file": "bg_business.png"},
    "medical":    {"label": "医学健康", "desc": "医学 / 护理 / 生物 / 科普", "file": "bg_medical.png"},
    "art":        {"label": "艺术展厅", "desc": "设计 / 艺术 / 新媒体 / 美育", "file": "bg_art.png"},
    "classroom":  {"label": "校园教室", "desc": "常规课堂 / 基础学科 / 教研", "file": "bg_classroom.png"},
    "party":      {"label": "党建思政", "desc": "思政课 / 党建专题 / 宣讲", "file": "bg_party.png"},
}

# 画面切换方式预设（演播室与数字人半身模式下严格仅在大屏框内切换，背景与数字人不动）
TRANSITION_PRESETS = {
    "fade":      {"label": "渐入渐出", "icon": "🌫️", "desc": "柔和淡入淡出，稳重大方"},
    "slide":     {"label": "滑入滑出", "icon": "⬅️", "desc": "左滑出、右滑入，无黑屏"},
    "crossfade": {"label": "叠化溶解", "icon": "✨", "desc": "平滑交叉融合，不闪黑"},
    "slide_up":  {"label": "上推翻页", "icon": "⬆️", "desc": "上滑出、底部推入"},
    "wipe":      {"label": "横向擦除", "icon": "📖", "desc": "左至右平滑揭页覆盖"},
    "none":      {"label": "直接切换", "icon": "⚡", "desc": "无过渡动画，瞬间切页"},
}

_PAIR_TRANSITIONS = ("slide", "slide_up", "crossfade", "wipe")


def normalize_transition(val) -> str:
    key = (str(val or "fade")).strip().lower()
    return key if key in TRANSITION_PRESETS else "fade"

TTS_STYLE_PRESETS = {
    "default":      {"label": "默认自然", "desc": "还原原声自然语调", "instruct": ""},
    "gentle":       {"label": "温和亲切", "desc": "像老师面对面耐心讲解", "instruct": "请用温和亲切、清晰自然的老师讲课语气朗读"},
    "passionate":   {"label": "热情生动", "desc": "有感染力，适合导入与宣讲", "instruct": "请用热情洋溢、生动富有感染力的语气朗读"},
    "formal":       {"label": "庄重沉稳", "desc": "适合思政、学术报告与专业课", "instruct": "请用庄重沉稳、严谨大气的播音讲课语气朗读"},
    "lively":       {"label": "轻松活泼", "desc": "明快亲和，适合通识与科普", "instruct": "请用轻松活泼、明快亲和的语气朗读"},
    "storytelling": {"label": "娓娓道来", "desc": "舒缓有画面感，适合人文历史", "instruct": "请用舒缓沉静、娓娓道来富有画面感的语气朗读"},
}


def resolve_tts_instruct(tts_style="default", tts_style_custom=""):
    """将语气风格预设或自定义指令解析为最终传给引擎的 instruct_text（空串表示默认自然）。"""
    custom = (tts_style_custom or "").strip()
    if custom:
        return custom[:80]
    key = (tts_style or "default").strip()
    preset = TTS_STYLE_PRESETS.get(key)
    return preset["instruct"] if preset else ""


def resolve_studio_bg_path(studio_bg="tech"):
    """将预设 ID 解析为演播室背景图绝对路径，非法或缺失时回退到默认科技背景。"""
    key = (studio_bg or "tech").strip()
    preset = STUDIO_BG_PRESETS.get(key)
    if preset:
        candidate = os.path.join(BASE_DIR, 'static', 'assets', preset['file'])
        if os.path.isfile(candidate):
            return candidate
    return BACKGROUND_IMAGE_PATH

# 🎯 精准屏幕布局 (用户手工测量数据)
SCREEN_LAYOUT = {
    "x": 38, "y": 66, "w": 990, "h": 558
}

# ─── 进度管理 ────────────────────────────────────
# { session_id: { "stage": str, "current": int, "total": int, "detail": str, "done": bool, "success": bool } }
_progress_store = {}
_progress_lock = threading.Lock()

def update_progress(session_id, stage, current=0, total=0, detail="", done=False, success=True):
    """更新某个 session 的进度"""
    with _progress_lock:
        _progress_store[session_id] = {
            "stage": stage,
            "current": current,
            "total": total,
            "detail": detail,
            "done": done,
            "success": success,
        }

def get_progress(session_id):
    """获取某个 session 的当前进度"""
    with _progress_lock:
        return _progress_store.get(session_id, {
            "stage": "waiting", "current": 0, "total": 0,
            "detail": "等待中...", "done": False, "success": True
        }).copy()

def clear_progress(session_id):
    """清理已完成的进度"""
    with _progress_lock:
        _progress_store.pop(session_id, None)

# ===============================================

def cleanup_folder(folder):
    if os.path.exists(folder): shutil.rmtree(folder, ignore_errors=True)


# ─── 事后重合成支持 ───────────────────────────────────────────
# 目的：换个数字人画面比例时，不必重新生成数字人（那是要花钱的云端调用），
# 只用已有素材重跑"渲染+合成"即可。这里在清理临时目录前把必需素材留档。

RECOMPOSE_DIR = os.path.join(BASE_DIR, 'static', 'outputs', 'recompose')
REVIEW_DIR = os.path.join(BASE_DIR, 'static', 'outputs', 'review')


def _save_recompose_manifest(session_id, output_video_path, slides_data,
                             dh_results, dh_pages, video_mode, pip_layout,
                             studio_bg="tech", enable_subtitles=False, slide_pause=0.8,
                             transition="fade"):
    """把重合成所需的素材与元信息留档到 static/outputs/recompose/<session_id>/。"""
    sess_dir = os.path.join(RECOMPOSE_DIR, session_id)
    img_dir = os.path.join(sess_dir, 'images')
    aud_dir = os.path.join(sess_dir, 'audio')
    for d in (img_dir, aud_dir):
        os.makedirs(d, exist_ok=True)

    pages = []
    for idx, d in enumerate(slides_data):
        img_dst = aud_dst = None
        if d.get('img') and os.path.isfile(d['img']):
            img_dst = os.path.join(img_dir, f"{idx + 1}.png")
            shutil.copy2(d['img'], img_dst)
        if d.get('aud') and os.path.isfile(d['aud']):
            aud_dst = os.path.join(aud_dir, f"{idx + 1}.wav")
            shutil.copy2(d['aud'], aud_dst)
        dh = dh_results.get(idx) or {}
        pages.append({
            'index': idx,
            'page_num': idx + 1,
            'image': img_dst,
            'audio': aud_dst,
            'notes_display': d.get('notes_display') or d.get('notes') or '',
            'segment_timings': d.get('segment_timings'),
            # 数字人产物指向 heygen_work/，不随 temp_dir 清理而消失
            'avatar_video': dh.get('video_path'),
            'alpha_matte': dh.get('matte_path'),
            'has_dh': bool(dh.get('video_path')),
        })

    manifest = {
        'session_id': session_id,
        'output': os.path.basename(output_video_path),
        'video_mode': video_mode,
        'studio_bg': studio_bg if studio_bg in STUDIO_BG_PRESETS else 'tech',
        'enable_subtitles': bool(enable_subtitles),
        'slide_pause': round(max(0.0, min(3.0, float(slide_pause or 0.0))), 2),
        'transition': normalize_transition(transition),
        'dh_pages': dh_pages,
        'pip_layout': pip_layout,
        'created_at': _time.strftime('%Y-%m-%dT%H:%M:%S%z'),
        'pages': pages,
    }
    with open(os.path.join(sess_dir, 'manifest.json'), 'w', encoding='utf-8') as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
    print(f"[OK] 重合成素材已留档: {sess_dir} ({len(pages)} 页)")
    return manifest


def _apply_hard_subtitles(video_path, audio_path, notes_display, work_dir, page_tag,
                          layout_style="studio", circle_position="bottom_right",
                          segment_timings=None):
    """若该页有讲稿，生成 ASS 并原地烧录硬字幕（失败时静默保留原视频，不中断任务）。"""
    if not notes_display or not os.path.isfile(video_path):
        return video_path
    try:
        from subtitle_helper import build_slide_ass, burn_ass_subtitles, probe_video_size
        vw, vh = probe_video_size(video_path)
        dur = get_audio_duration(audio_path)
        ass_path = os.path.join(work_dir, f"sub_{page_tag}.ass")
        built = build_slide_ass(
            text=notes_display,
            total_duration=dur,
            ass_path=ass_path,
            video_w=vw,
            video_h=vh,
            segment_timings=segment_timings,
            layout_style=layout_style,
            circle_position=circle_position,
        )
        if not built:
            return video_path
        sub_out = video_path.replace(".mp4", "_sub.mp4")
        if burn_ass_subtitles(video_path, built, sub_out):
            os.replace(sub_out, video_path)
        elif os.path.exists(sub_out):
            os.remove(sub_out)
    except Exception as e:
        print(f"[WARN] 硬字幕烧录失败 ({page_tag})，已保留无字幕画面: {e}")
    return video_path


def recompose_with_layout(session_id, pip_layout=None, output_path=None, studio_bg=None,
                          enable_subtitles=None, slide_pause=None, transition=None,
                          video_mode_override=None):
    """
    用留档素材重新合成成片（同步执行，不涉及任何云端调用、不产生费用）。

    Args:
        session_id:  原任务的 session_id
        pip_layout:  新的画中画布局（例如换了 height_ratio）
        output_path: 输出路径，默认写成 <session>_r<比例>_output.mp4，
                     不覆盖原片，方便用户对比后再决定用哪个

    Returns:
        输出文件的 basename

    Raises:
        FileNotFoundError: 素材已被清理或该任务本就没有数字人
    """
    sess_dir = os.path.join(RECOMPOSE_DIR, session_id)
    mf_path = os.path.join(sess_dir, 'manifest.json')
    if not os.path.isfile(mf_path):
        raise FileNotFoundError(f"未找到该任务的重合成素材: {session_id}")
    with open(mf_path, encoding='utf-8') as f:
        manifest = json.load(f)

    from digital_human import composite_pip
    work = os.path.join(sess_dir, '_work')
    cleanup_folder(work)
    os.makedirs(work, exist_ok=True)

    video_mode = manifest.get('video_mode', 'presenter')
    has_any_dh = any(bool(p.get('has_dh')) for p in manifest.get('pages', []))
    if not has_any_dh and video_mode_override in ('studio', 'default'):
        video_mode = video_mode_override
    eff_layout = pip_layout if pip_layout is not None else (manifest.get('pip_layout') or {})
    is_circle = has_any_dh and eff_layout.get('style') == 'circle'
    base_slide_mode = "default" if is_circle else ("studio" if has_any_dh else video_mode)
    bg_key = (studio_bg or eff_layout.get('studio_bg') or manifest.get('studio_bg') or 'tech').strip()
    if bg_key not in STUDIO_BG_PRESETS:
        bg_key = 'tech'
    use_subtitles = bool(manifest.get('enable_subtitles', False) if enable_subtitles is None else enable_subtitles)
    if slide_pause is None:
        pause_sec = float(manifest.get('slide_pause', 0.0) or 0.0)
    else:
        pause_sec = round(max(0.0, min(3.0, float(slide_pause or 0.0))), 2)
    eff_transition = normalize_transition(transition if transition in TRANSITION_PRESETS else manifest.get('transition', 'fade'))
    c_pos = eff_layout.get('circle_position', 'bottom_right')
    seg_paths = []

    valid_pages = [
        p for p in manifest['pages']
        if p.get('image') and p.get('audio') and os.path.isfile(p['image']) and os.path.isfile(p['audio'])
    ]

    async def _render_all():
        for i, p in enumerate(valid_pages):
            next_img = valid_pages[i + 1]['image'] if (i + 1) < len(valid_pages) else None
            seg = os.path.join(work, f"seg_{p['page_num']}.mp4")
            if p.get('has_dh') and os.path.isfile(p.get('avatar_video') or '') \
                               and os.path.isfile(p.get('alpha_matte') or ''):
                # 数字人页：圆形模式用全屏 PPT 作底层，演播室模式用演播室视频作底层
                base_vid = os.path.join(work, f"base_{p['page_num']}.mp4")
                await render_slide_video(p['image'], p['audio'], base_vid,
                                         video_mode=base_slide_mode, studio_bg=bg_key,
                                         slide_pause=pause_sec,
                                         transition=eff_transition, next_img_path=next_img)
                if os.path.exists(base_vid):
                    composite_pip(ppt_image=None,
                                  avatar_video=p['avatar_video'],
                                  alpha_matte=p['alpha_matte'],
                                  audio_path=p['audio'],
                                  output_path=seg,
                                  layout=eff_layout,
                                  base_video=base_vid,
                                  slide_pause=pause_sec)
                    os.remove(base_vid)
                sub_style = 'circle' if is_circle else 'studio'
            else:
                # 非数字人页：与数字人页底层分辨率保持一致，确保 concat -c copy 无缝拼接
                mode = base_slide_mode if video_mode == "presenter" else video_mode
                await render_slide_video(p['image'], p['audio'], seg,
                                         video_mode=mode, studio_bg=bg_key,
                                         slide_pause=pause_sec,
                                         transition=eff_transition, next_img_path=next_img)
                sub_style = 'studio' if mode == 'studio' else 'default'
            if os.path.exists(seg):
                if use_subtitles and p.get('notes_display'):
                    _apply_hard_subtitles(
                        seg, p['audio'], p['notes_display'], work, f"rc_p{p['page_num']}",
                        layout_style=sub_style, circle_position=c_pos,
                        segment_timings=p.get('segment_timings'),
                    )
                seg_paths.append(seg)

    asyncio.run(_render_all())
    if not seg_paths:
        raise FileNotFoundError("没有可用于重合成的页面素材")

    if not output_path:
        if has_any_dh and is_circle:
            pos_abbr = {
                'bottom_right': 'br', 'bottom_left': 'bl',
                'top_right': 'tr', 'top_left': 'tl',
            }.get(c_pos, 'br')
            cbg_key = eff_layout.get('circle_bg', 'soft_blue')
            cr = int(round(float(eff_layout.get('circle_ratio') or 0.24) * 100))
            tag = f"c_{pos_abbr}_{cbg_key}_{cr}"
        elif has_any_dh:
            ratio = eff_layout.get('height_ratio')
            r_tag = f"r{int(round(float(ratio) * 100))}" if ratio else "recomposed"
            tag = f"{r_tag}_{bg_key}" if bg_key != 'tech' else r_tag
        else:
            tag = f"studio_{bg_key}" if video_mode == "studio" else "recomp"
        if pause_sec > 0.01:
            tag = f"{tag}_p{int(round(pause_sec * 10))}"
        else:
            tag = f"{tag}_p0"
        if use_subtitles:
            tag = f"{tag}_sub"
        output_path = os.path.join(
            os.path.dirname(os.path.join(BASE_DIR, 'static', 'outputs', 'x')),
            f"{session_id}_{tag}_output.mp4")

    list_path = os.path.join(work, 'list.txt')
    with open(list_path, 'w', encoding='utf-8') as f:
        for v in seg_paths:
            f.write(f"file '{os.path.abspath(v).replace(os.sep, '/')}'\n")
    subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "concat", "-safe", "0", "-i", list_path,
                    "-c", "copy", "-movflags", "+faststart", output_path])
    cleanup_folder(work)
    print(f"[OK] 重合成完成: {output_path}")
    return os.path.basename(output_path)

def validate_pptx_package(pptx_path):
    """上传预检：校验 pptx 包结构，返回 (是否可用, 错误说明)。"""
    import zipfile
    try:
        zf = zipfile.ZipFile(pptx_path)
    except zipfile.BadZipFile:
        return False, "文件不是有效的 PPTX (ZIP) 包"
    except Exception as e:
        return False, f"文件无法读取: {e}"
    with zf:
        names = zf.namelist()
        if "[Content_Types].xml" not in names:
            return False, "文件缺少 [Content_Types].xml，不是有效的 PPTX"
        if "ppt/presentation.xml" not in names:
            return False, "文件缺少 ppt/presentation.xml，不是有效的 PPTX"
        # 嵌套子包特征：ppt/ 树内再次出现 ppt/ 子树，即生成工具把另一套
        # 演示文稿部件塞进了包内（真实案例：ppt/cover/ppt/slideLayouts/...）。
        # PowerPoint 会拒绝打开这类文件，GUI 弹"内容有问题"修复框，
        # COM 直接 E_FAIL 或返回 0 页。
        nested = [n for n in names
                  if n.startswith("ppt/") and ("ppt/" in n[4:] or n.endswith("/[Content_Types].xml"))]
        if nested:
            return False, ("文件包结构异常（内含嵌套子包），PowerPoint 无法打开。"
                           "请用 PowerPoint/WPS 打开该文件并另存为新的 PPTX 后重新上传")
    return True, ""


def _find_libreoffice():
    """定位 soffice.exe，找不到返回 None"""
    candidates = [
        r"E:\Libreoffice\program\soffice.exe",  # 本机实际安装路径
        os.path.join(os.environ.get('ProgramFiles', r'C:\Program Files'),
                     'LibreOffice', 'program', 'soffice.exe'),
        os.path.join(os.environ.get('ProgramFiles(x86)', r'C:\Program Files (x86)'),
                     'LibreOffice', 'program', 'soffice.exe'),
    ]
    for c in candidates:
        if c and os.path.exists(c):
            return c
    return shutil.which('soffice')


def _ppt_to_images_libreoffice(pptx_path, output_dir):
    """PowerPoint COM 打不开时的兜底：LibreOffice 转 PDF，再用 PyMuPDF 逐页出图。
    返回是否成功导出（至少 1 张）。"""
    soffice = _find_libreoffice()
    if not soffice:
        print("[WARN] [PPT] 未找到 LibreOffice，跳过 fallback")
        return False
    try:
        import pymupdf as _pdf
    except ImportError:
        try:
            import fitz as _pdf  # PyMuPDF 旧版别名
        except ImportError:
            print("[WARN] [PPT] 未安装 PyMuPDF，LibreOffice fallback 不可用（pip install pymupdf）")
            return False

    work = tempfile.mkdtemp(prefix="lo_convert_")
    try:
        r = subprocess.run(
            [soffice, "--headless", "--convert-to", "pdf", "--outdir", work, pptx_path],
            capture_output=True, timeout=240)
        pdfs = [f for f in os.listdir(work) if f.lower().endswith('.pdf')]
        if not pdfs:
            print(f"[WARN] [PPT] LibreOffice 转换未产出 PDF: {r.stderr.decode('utf-8', 'ignore')[:200]}")
            return False
        doc = _pdf.open(os.path.join(work, pdfs[0]))
        exported = 0
        for i, page in enumerate(doc):
            # 等比缩放到宽度 1920（与 PowerPoint 导出分辨率一致，高度随幻灯片比例）
            zoom = 1920 / page.rect.width
            pix = page.get_pixmap(matrix=_pdf.Matrix(zoom, zoom))
            pix.save(os.path.join(output_dir, f"{i + 1}.png"))
            exported += 1
        print(f"[OK] [PPT] LibreOffice fallback 导出 {exported} 张图片")
        return exported > 0
    except Exception as e:
        print(f"[WARN] [PPT] LibreOffice fallback 失败: {type(e).__name__}: {e}")
        return False
    finally:
        shutil.rmtree(work, ignore_errors=True)


def ppt_to_images(pptx_path, output_dir):
    pptx_abs_path = os.path.abspath(pptx_path)
    output_abs_dir = os.path.abspath(output_dir)
    if not os.path.exists(output_abs_dir): os.makedirs(output_abs_dir)
    pythoncom.CoInitialize()
    powerpoint = None
    presentation = None
    try:
        powerpoint = win32com.client.Dispatch("PowerPoint.Application")
        presentation = powerpoint.Presentations.Open(pptx_abs_path, ReadOnly=True, WithWindow=False)
        slide_count = presentation.Slides.Count
        for i, slide in enumerate(presentation.Slides):
            image_filename = os.path.join(output_abs_dir, f"{i+1}.png")
            slide.Export(image_filename, "PNG", 1920, 1080)
        exported = len([f for f in os.listdir(output_abs_dir) if f.endswith('.png')])
        if exported == 0:
            # 能打开但 0 页导出：包结构异常的另一种表现，继续跑会在渲染阶段才诡异失败
            print(f"[ERROR] [PPT] PowerPoint 打开成功但导出 0 张图片 (Slides.Count={slide_count})，文件包结构异常: {os.path.basename(pptx_path)}")
            return False
        if exported < slide_count:
            print(f"[WARN] [PPT] 仅导出 {exported}/{slide_count} 张图片: {os.path.basename(pptx_path)}")
        return True
    except Exception as e:
        print(f"[ERROR] [PPT] PowerPoint 解析失败: {type(e).__name__}: {e}")
        return False
    finally:
        if presentation:
            try: presentation.Close()
            except: pass
        if powerpoint:
            try: powerpoint.Quit()
            except: pass
        pythoncom.CoUninitialize()

async def _generate_edge(text, output_file, voice_name, speed=1.0):
    await asyncio.sleep(random.uniform(0.5, 2.0))
    try:
        spd = max(0.5, min(2.0, float(speed or 1.0)))
    except (TypeError, ValueError):
        spd = 1.0
    pct = int(round((spd - 1.0) * 100))
    rate_str = f"{pct:+d}%"
    for attempt in range(5): 
        try:
            communicate = edge_tts.Communicate(text, voice_name, rate=rate_str)
            await communicate.save(output_file)
            return True
        except: await asyncio.sleep(2)
    return False

async def _generate_azure(text, output_file, voice_name):
    if not AZURE_AVAILABLE: return False
    def _sync_task():
        try:
            speech_config = speechsdk.SpeechConfig(subscription=AZURE_SPEECH_KEY, region=AZURE_SPEECH_REGION)
            speech_config.speech_synthesis_voice_name = voice_name
            speech_config.set_speech_synthesis_output_format(speechsdk.SpeechSynthesisOutputFormat.Audio16Khz32KBitRateMonoMp3)
            audio_config = speechsdk.audio.AudioOutputConfig(filename=output_file)
            synthesizer = speechsdk.SpeechSynthesizer(speech_config=speech_config, audio_config=audio_config)
            return synthesizer.speak_text_async(text).get().reason == speechsdk.ResultReason.SynthesizingAudioCompleted
        except: return False
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _sync_task)

async def _verify_speaker_on_all_instances(speaker_id, api_urls):
    """验证音色是否在所有实例上都存在"""
    async def _check_single(api_url):
        try:
            timeout = aiohttp.ClientTimeout(total=5)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(f"{api_url}/api/speakers") as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        speakers_list = data.get('speakers', [])
                        return speaker_id in speakers_list
                    return False
        except:
            return False

    tasks = [_check_single(url) for url in api_urls]
    results = await asyncio.gather(*tasks)

    available_count = sum(results)
    total_count = len(api_urls)

    if available_count < total_count:
        print(f"[WARN] 音色 {speaker_id} 仅在 {available_count}/{total_count} 个实例上可用")
        return False
    else:
        print(f"[OK] 音色 {speaker_id} 在所有 {total_count} 个实例上可用")
        return True


async def _register_zero_shot_speaker(session_id, prompt_wav, prompt_text, api_urls=None, speaker_id=None):
    """在所有 CosyVoice 实例上预注册零样本音色（使用aiohttp异步优化）"""
    if not speaker_id:
        speaker_id = f"p2v_{session_id}"
    success_count = 0

    # 使用传入的实例列表，如果没有则使用全局变量
    target_urls = api_urls if api_urls else COSYVOICE_API_URLS

    async def _register_single(api_url):
        nonlocal success_count
        url = f"{api_url}/api/speakers/register"
        try:
            timeout = aiohttp.ClientTimeout(total=60)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                data = aiohttp.FormData()
                data.add_field("speaker_id", speaker_id)
                data.add_field("prompt_text", prompt_text)

                with open(prompt_wav, "rb") as f:
                    file_content = f.read()

                data.add_field("prompt_wav", file_content,
                               filename=os.path.basename(prompt_wav),
                               content_type="audio/wav")

                async with session.post(url, data=data) as resp:
                    resp.raise_for_status()
                    success_count += 1
                    return True
        except Exception as e:
            print(f"[WARN] [CosyVoice] 注册到 {api_url} 失败: {e}")
            return False

    # 并发注册到所有实例
    tasks = [_register_single(api_url) for api_url in target_urls]
    await asyncio.gather(*tasks)

    if success_count > 0:
        print(f"[OK] [CosyVoice] 音色预注册成功: {speaker_id} → {success_count}/{len(target_urls)} 个实例")
        return speaker_id
    else:
        print(f"[WARN] [CosyVoice] 所有实例注册失败，回退到逐页上传模式")
        return None

async def _unregister_speaker(speaker_id, api_urls=None):
    """清理所有实例上已注册的临时音色（使用aiohttp异步优化）"""
    # 使用传入的实例列表，如果没有则使用全局变量
    target_urls = api_urls if api_urls else COSYVOICE_API_URLS

    async def _delete_single(api_url):
        try:
            timeout = aiohttp.ClientTimeout(total=10)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.delete(f"{api_url}/api/speakers/{speaker_id}") as resp:
                    resp.raise_for_status()
                    return True
        except:
            return False

    # 并发删除所有实例上的音色
    tasks = [_delete_single(api_url) for api_url in target_urls]
    await asyncio.gather(*tasks)

import re

_CN_DIGITS = str.maketrans("0123456789", "零一二三四五六七八九")
_YEAR_DURATION_SUFFIX = (
    "前", "后", "来", "历史", "文化", "文明", "左右", "以上", "以下", "时间", "岁月", "历程"
)


_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])([A-Za-z0-9][A-Za-z0-9._%+-]{0,63})@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)"
)


def _normalize_emails_for_tts(text: str) -> str:
    """将讲稿中的电子邮箱规范化为自然中文口语读法，避免 TTS 将 QQ 号/数字按亿万读出或吞掉 @ 和点。

    例：
      '623765443@qq.com'      -> '六二三七六五四四三艾特QQ点com'
      'teacher@163.com'       -> 'teacher艾特一六三点com'
      'abc_01@pku.edu.cn'     -> 'abc下划线零一艾特pku点edu点cn'
    """
    if not text or "@" not in text:
        return text

    def _norm_part(part: str, is_domain: bool = False) -> str:
        # 域名中常见纯字母缩写转大写（如 qq -> QQ），利于 TTS 按字母朗读
        if is_domain:
            labels = part.split(".")
            out_labels = []
            for lb in labels:
                if lb.lower() == "qq":
                    out_labels.append("QQ")
                else:
                    # 域名中的数字（如 163 / 126 / 139）逐位读出
                    out_labels.append(re.sub(r"\d+", lambda m: m.group(0).translate(_CN_DIGITS), lb))
            return "点".join(out_labels)
        # 用户名部分：数字逐位读出，常见符号转中文
        s = re.sub(r"\d+", lambda m: m.group(0).translate(_CN_DIGITS), part)
        s = s.replace(".", "点").replace("_", "下划线").replace("-", "横杠")
        return s

    def _repl(m):
        local_part, domain_part = m.group(1), m.group(2)
        return f"{_norm_part(local_part, False)}艾特{_norm_part(domain_part, True)}"

    return _EMAIL_RE.sub(_repl, text)


def _normalize_years_for_tts(text: str) -> str:
    """将讲稿中的 4 位阿拉伯数字年份规范化为逐字中文读法，避免 TTS 按基数词朗读。

    例：
      '1957 年'        -> '一九五七年'
      '2026年3月'      -> '二零二六年3月'
      '1957-1960年'    -> '一九五七至一九六零年'
      '2025-2026学年'  -> '二零二五至二零二六学年'
      '2000年前'       -> '2000年前'（保留时长表述，不误转）
    """
    if not text:
        return text
    import re

    def _to_cn(y: str) -> str:
        return y.translate(_CN_DIGITS)

    # 1. 年份区间/并列：1957-1960年、1957~1960年、2025-2026学年、1957、1958年
    def _repl_range(m):
        y1, sep, y2, unit = m.group(1), m.group(2), m.group(3), m.group(4)
        cn_sep = "至" if sep in ("-", "—", "–", "~", "～", "/") else sep
        return f"{_to_cn(y1)}{cn_sep}{_to_cn(y2)}{unit}"

    text = re.sub(
        r"(?<!\d)([12]\d{3})\s*([-—–~～/至到、和与及])\s*([12]\d{3})\s*(学年|年度|年)",
        _repl_range,
        text,
    )

    # 2. 单个 4 位年份（1000~2999，允许数字与“年”之间有空格）
    def _repl_single(m):
        y = m.group(1)
        if y in ("1000", "2000"):
            after = text[m.end():]
            if any(after.startswith(s) for s in _YEAR_DURATION_SUFFIX):
                return m.group(0)
        return f"{_to_cn(y)}年"

    text = re.sub(r"(?<!\d)([12]\d{3})\s*年", _repl_single, text)
    return text


def _clean_slide_notes(raw_notes: str) -> str:
    """规范化 PPT 讲稿换行：行尾已有标点时不追加多余逗号，避免出现 '。，' / '！，' / '，，'。"""
    if not raw_notes:
        return ""
    lines = [ln.strip() for ln in re.split(r"[\r\n]+", raw_notes) if ln.strip()]
    if not lines:
        return ""
    out = lines[0]
    end_punct = "。！？；，、：.!?;,:—–…"
    for ln in lines[1:]:
        if out and out[-1] in end_punct:
            out += ln
        else:
            out += "，" + ln
    # 清理原稿中可能残留的 '。，' / '！，' / '？，' / '；，' / 重复逗号
    out = re.sub(r"([。！？；.!?;])[，,]+", r"\1", out)
    out = re.sub(r"[，,]{2,}", "，", out)
    return out.strip()


def _normalize_symbols_for_tts(text: str) -> str:
    """将讲稿中容易被 TTS 吞掉的 '+' / '＋'（如 '自主 + 学用结合'、'AI+教育'）转为 '加'。"""
    if not text or ("+" not in text and "＋" not in text):
        return text
    # 两侧均为中文/字母/数字/括号/引号时转为“加”；自动跳过 C++、+10% 等
    return re.sub(
        r'(?<=[\u4e00-\u9fffA-Za-z0-9\)）】》"”\'’])\s*[+＋]\s*(?![0-9]+(?:\.[0-9]+)?%)(?=[\u4e00-\u9fffA-Za-z0-9\(（【《"“\'’])',
        "加",
        text,
    )


def _normalize_prosody_for_tts(text: str) -> str:
    """常见中文歧义词断句优化（仅用于 TTS 朗读，硬字幕仍保留原文）。

    例：
      '四项目的：' -> '四项、目的：'（避免被切分成 '四/项目/的'）
    """
    if not text:
        return text
    # “数量/多/各/每 + 项 + 目的”易被误切分为“项目+的”，插入顿号强制正确断词
    text = re.sub(r"([一二三四五六七八九十两多各每\d]+项)目的", r"\1、目的", text)
    return text


def _normalize_text_for_tts(text: str) -> str:
    """TTS 朗读前统一文本规范化（邮箱 + 4 位年份 + 加号符号 + 歧义断词）。展示用硬字幕仍保留原文。"""
    if not text:
        return text
    text = _normalize_emails_for_tts(text)
    text = _normalize_years_for_tts(text)
    text = _normalize_symbols_for_tts(text)
    text = _normalize_prosody_for_tts(text)
    return text


def _split_long_text(text, max_length=200):
    """
    智能分段：将长文本按照句子边界切分成多个短段
    - max_length: 每段最大字符数（默认200）
    - 返回: 分段后的文本列表
    """
    import re

    if len(text) <= max_length:
        return [text]

    # 定义句子结束符号
    sentence_endings = ('。', '！', '？', '；', '.', '!', ';', '\n')

    segments = []
    current_segment = ""

    # 按字符遍历文本
    for idx, char in enumerate(text):
        current_segment += char

        # 排除小数点（3.0）、域名/邮箱点号（qq.com / edu.cn / v3.5）与省略号（...），不作为句末断句点
        is_non_sentence_dot = (
            char == '.' and (
                (0 < idx < len(text) - 1
                 and text[idx - 1].isascii() and text[idx - 1].isalnum()
                 and text[idx + 1].isascii() and text[idx + 1].isalnum())
                or (idx > 0 and text[idx - 1] == '.')
                or (idx + 1 < len(text) and text[idx + 1] == '.')
            )
        )

        # 遇到句子结束符号且当前段达到一定长度，考虑分段
        if char in sentence_endings and not is_non_sentence_dot and len(current_segment) >= 50:
            # 如果当前段接近 max_length，就切分
            if len(current_segment) >= max_length * 0.8:
                segments.append(current_segment.strip())
                current_segment = ""

    # 添加剩余内容
    if current_segment.strip():
        segments.append(current_segment.strip())

    # 对仍超过 max_length 的分段，优先按逗号/顿号/冒号切分，避免硬劈半个词
    comma_breaks = ('，', ',', '、', '：', ':')
    refined = []
    for seg in segments:
        while len(seg) > max_length:
            cut_pos = -1
            for pos in range(max_length, max(max_length // 3, 20) - 1, -1):
                if seg[pos - 1] in comma_breaks:
                    cut_pos = pos
                    break
            if cut_pos == -1:
                cut_pos = max_length
            refined.append(seg[:cut_pos].strip())
            seg = seg[cut_pos:].strip()
        if seg:
            refined.append(seg)
    segments = refined

    # 🔧 修复：合并过短的尾部分段（<10个有效字符），避免CosyVoice返回500
    MIN_SEGMENT_LENGTH = 10
    if len(segments) > 1:
        merged = []
        for seg in segments:
            # 计算有效字符数（去除标点和空白）
            meaningful_chars = re.sub(r'[\s，。！？；、：""''（）【】《》…—·,.!?;:()\[\]\-\s]', '', seg)
            if len(meaningful_chars) < MIN_SEGMENT_LENGTH and merged:
                # 过短的段合并到前一段
                merged[-1] = merged[-1] + seg
                print(f"[SPLIT] 合并过短分段({len(meaningful_chars)}字有效内容)到前一段")
            else:
                merged.append(seg)
        segments = merged

    # 过滤掉纯标点/空白的分段
    segments = [s for s in segments if s.strip() and
                any(c.isalnum() or '\u4e00' <= c <= '\u9fff' for c in s)]

    return segments if segments else [text]

async def _generate_cosyvoice(text, output_file, voice_name, prompt_wav=None, prompt_text="",
                               registered_spk_id=None, api_url=None, page_num=None, api_urls=None):
    """
    调用 CosyVoice API 生成语音（使用aiohttp异步优化 + 长文本自动分段）
    - api_url: 指定目标实例的 URL（单实例模式）
    - api_urls: 实例URL列表（多实例负载均衡）
    - page_num: 页码（用于错误提示）
    - 自动分段: 文本超过200字时自动分段并并发处理
    """
    # 获取可用实例列表
    if api_urls:
        available_urls = api_urls
    else:
        available_urls = COSYVOICE_API_URLS

    base_url = api_url or available_urls[0]
    page_info = f"第{page_num}页" if page_num else "当前页面"

    # 🆕 长文本自动分段
    MAX_SEGMENT_LENGTH = 200  # 每段最大字符数
    segments = _split_long_text(text, MAX_SEGMENT_LENGTH)

    if len(segments) > 1:
        print(f"[SPLIT] {page_info} 文本分段: {len(text)}字 → {len(segments)}段 (每段≤{MAX_SEGMENT_LENGTH}字)")

    # 如果只有一段，使用原来的逻辑
    if len(segments) == 1:
        return await _generate_single_segment(
            segments[0], output_file, voice_name, prompt_wav, prompt_text,
            registered_spk_id, available_urls, page_info
        )

    # 🆕 多段并发处理（先满血使用所有实例，故障时才转移）
    temp_dir = os.path.dirname(output_file)
    segment_files = []

    # 创建临时文件路径
    for i in range(len(segments)):
        seg_file = os.path.join(temp_dir, f"segment_{os.path.basename(output_file)}_{i}.wav")
        segment_files.append(seg_file)

    # 🔧 全局故障转移：区分"繁忙"与"真实故障"
    # 只记录真实故障（HTTP错误），繁忙（超时）不永久标记
    import asyncio
    failed_instances = set()  # 记录真实失败的实例
    busy_instances = set()    # 临时记录当前繁忙的实例
    failover_lock = asyncio.Lock()  # 保护失败集合的锁

    async def _generate_segment(idx):
        nonlocal failed_instances, busy_instances

        seg_text = segments[idx]
        seg_file = segment_files[idx]
        seg_page_info = f"{page_info}-段{idx+1}/{len(segments)}"

        # 轮询分配主实例（确保每个段使用不同的主实例）
        primary_url = available_urls[idx % len(available_urls)]

        # 先尝试主实例（增加超时到120秒）
        try:
            result = await _try_single_instance(
                seg_text, seg_file, voice_name, prompt_wav, prompt_text,
                registered_spk_id, primary_url, seg_page_info, timeout=120
            )
            if result:
                # 成功后从繁忙列表移除（如果之前被标记）
                async with failover_lock:
                    if primary_url in busy_instances:
                        busy_instances.discard(primary_url)
                return True
        except asyncio.TimeoutError:
            # 超时 = 繁忙，临时标记但不永久禁用
            async with failover_lock:
                if primary_url not in busy_instances:
                    busy_instances.add(primary_url)
                    print(f"[BUSY] {seg_page_info} 主实例 {primary_url} 繁忙（超时120秒），尝试备用实例...")
        except Exception as e:
            # HTTP错误等真实故障，永久标记
            error_msg = str(e)
            print(f"[FAIL] {seg_page_info} 主实例 {primary_url} 失败: {error_msg[:100]}")

            # 判断是否为真实故障（HTTP 4xx/5xx错误）
            is_real_failure = any(code in error_msg for code in ['400', '422', '500', '502', '503'])

            if is_real_failure:
                async with failover_lock:
                    if primary_url not in failed_instances:
                        failed_instances.add(primary_url)
                        print(f"[FAILOVER] {seg_page_info} 主实例 {primary_url} 标记为故障（HTTP错误）")

        # 准备备用实例列表（跳过真实故障，但考虑繁忙实例）
        available_backup = [url for url in available_urls if url not in failed_instances]

        if not available_backup:
            print(f"[ERROR] {seg_page_info} 所有实例均已故障")
            return False

        for backup_url in available_backup:
            # 跳过当前正在处理的主实例（避免重复）
            if backup_url == primary_url:
                continue

            try:
                print(f"[RETRY] {seg_page_info} 尝试备用实例 {backup_url}")
                result = await _try_single_instance(
                    seg_text, seg_file, voice_name, prompt_wav, prompt_text,
                    registered_spk_id, backup_url, seg_page_info, timeout=120
                )
                if result:
                    print(f"[SUCCESS] {seg_page_info} 备用实例 {backup_url} 成功!")
                    return True
            except asyncio.TimeoutError:
                # 备用实例也繁忙，不标记为故障
                print(f"[BUSY] {seg_page_info} 备用实例 {backup_url} 繁忙")
                continue
            except Exception as e:
                # 判断是否为真实故障
                error_msg = str(e)
                print(f"[FAIL] {seg_page_info} 备用实例 {backup_url} 失败: {error_msg[:100]}")

                is_real_failure = any(code in error_msg for code in ['400', '422', '500', '502', '503'])
                if is_real_failure:
                    async with failover_lock:
                        if backup_url not in failed_instances:
                            failed_instances.add(backup_url)
                continue

        return False

    # 🔧 工作池模式：始终保持 max_concurrent 个任务并发运行
    # 一个完成，立即启动下一个，充分利用所有实例
    max_concurrent = len(available_urls)  # 并发数 = 实例数
    semaphore = asyncio.Semaphore(max_concurrent)

    async def process_with_limit(idx):
        """使用信号量限制并发数"""
        async with semaphore:
            return await _generate_segment(idx)

    print(f"[POOL] 启动工作池：并发数={max_concurrent}，总分段数={len(segments)}")

    # 启动所有任务，但信号量会限制同时运行的只有 max_concurrent 个
    results = await asyncio.gather(*[process_with_limit(i) for i in range(len(segments))])

    # 检查是否所有分段都成功
    if not all(results):
        # 清理临时文件
        for f in segment_files:
            if os.path.exists(f): os.remove(f)
        return False

    # 🆕 使用 ffmpeg 合并音频段
    try:
        # 创建合并列表文件
        list_file = os.path.join(temp_dir, f"merge_list_{os.path.basename(output_file)}.txt")
        with open(list_file, "w", encoding="utf-8") as f:
            for seg_file in segment_files:
                f.write(f"file '{os.path.abspath(seg_file).replace(os.sep, '/')}'\n")

        # 使用 ffmpeg concat 合并音频
        # 注意：输入是 WAV 格式，输出也用 WAV 以避免重新编码
        # 如果输出文件名是 .mp3，ffmpeg 会自动转码
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "concat", "-safe", "0", "-i", list_file,
            output_file
        ]
        process = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        stdout, stderr = await process.communicate()

        if process.returncode != 0:
            print(f"[ERROR] {page_info} 音频合并失败: {stderr.decode('utf-8')}")
            return False

        # 清理临时文件
        for f in segment_files:
            if os.path.exists(f): os.remove(f)
        if os.path.exists(list_file): os.remove(list_file)

        print(f"[OK] {page_info} 分段合并完成: {len(segments)}段 → {output_file}")
        return True

    except Exception as e:
        print(f"[ERROR] {page_info} 音频合并异常: {e}")
        return False


async def _try_single_instance(text, output_file, voice_name, prompt_wav, prompt_text,
                                registered_spk_id, base_url, page_info, timeout=60,
                                speed=1.0, instruct_text=""):
    """
    尝试单个实例生成音频（不进行故障转移）
    - base_url: 单个实例的URL
    - timeout: 超时时间（秒）
    - speed: 语速倍率 (0.5~2.0)
    - instruct_text: 非空时走 /api/tts/instruct（CosyVoice3 instruct2 模式，自动复用归档参考音频）
    """
    try:
        spd = max(0.5, min(2.0, float(speed or 1.0)))
    except (TypeError, ValueError):
        spd = 1.0
    instruct = (instruct_text or "").strip()

    # 若指定了语气风格，优先找到可用参考音频（临时上传 或 已注册音色的本地归档 WAV）
    instruct_wav = None
    if instruct:
        if prompt_wav and os.path.isfile(prompt_wav):
            instruct_wav = prompt_wav
        elif registered_spk_id:
            cand = os.path.join(BASE_DIR, "static", "uploads", f"voice_{registered_spk_id}_std.wav")
            if os.path.isfile(cand):
                instruct_wav = cand

    url = f"{base_url}/api/tts/sft"
    data = aiohttp.FormData()
    data.add_field("tts_text", text)
    data.add_field("speed", f"{spd:.2f}")

    file_obj = None
    try:
        if instruct and instruct_wav:
            url = f"{base_url}/api/tts/instruct"
            data.add_field("instruct_text", instruct)
            file_obj = open(instruct_wav, "rb")
            data.add_field("prompt_wav", file_obj,
                           filename=os.path.basename(instruct_wav),
                           content_type="audio/wav")
        elif registered_spk_id:
            url = f"{base_url}/api/tts/zero_shot"
            data.add_field("speaker_id", registered_spk_id)
        elif voice_name == "zero_shot" and prompt_wav:
            url = f"{base_url}/api/tts/zero_shot"
            data.add_field("prompt_text", prompt_text)
            file_obj = open(prompt_wav, "rb")
            data.add_field("prompt_wav", file_obj,
                           filename=os.path.basename(prompt_wav),
                           content_type="audio/wav")
        else:
            data.add_field("speaker_id", voice_name)

        try:
            client_timeout = aiohttp.ClientTimeout(total=timeout)
            async with aiohttp.ClientSession(timeout=client_timeout) as session:
                async with session.post(url, data=data) as resp:
                    resp.raise_for_status()
                    content = await resp.read()
                    with open(output_file, "wb") as f:
                        f.write(content)
                    return True

        except asyncio.TimeoutError:
            raise Exception(f"超时({timeout}秒)")
        except aiohttp.ClientResponseError as e:
            raise Exception(f"HTTP错误({e.status})")
        except aiohttp.ClientConnectionError as e:
            raise Exception(f"连接失败")
        except Exception as e:
            raise Exception(f"未知错误: {str(e)[:50]}")

    finally:
        if file_obj and not file_obj.closed:
            file_obj.close()


async def _generate_single_segment(text, output_file, voice_name, prompt_wav, prompt_text,
                                    registered_spk_id, available_urls, page_info):
    """
    生成单个文本段的音频（内部函数，带自动故障转移）
    - available_urls: 可用实例URL列表，自动按顺序尝试
    - 用于单段文本场景
    """
    max_timeout = 60  # 单次尝试超时时间（秒）

    for url_idx, base_url in enumerate(available_urls):
        print(f"[TRY] {page_info} 尝试实例 {url_idx+1}/{len(available_urls)}: {base_url}")
        try:
            result = await _try_single_instance(
                text, output_file, voice_name, prompt_wav, prompt_text,
                registered_spk_id, base_url, page_info, timeout=max_timeout
            )
            if result:
                if url_idx > 0:
                    print(f"[FAILOVER_SUCCESS] {page_info} 故障转移成功! (实例{url_idx+1})")
                return True
        except Exception as e:
            print(f"[FAIL] {page_info} 实例 {base_url} 失败: {str(e)}")
            if url_idx < len(available_urls) - 1:
                print(f"  → 尝试下一个实例...")
                continue
            else:
                print(f"[ERROR] {page_info} 所有实例均已失败")
                return False

    return False

import threading
# 全局线程安全信号量，限制所有并发任务和多用户环境下对阿里云百炼 API 的总并发数为 2，彻底杜绝限流报错
_dashscope_global_semaphore = threading.Semaphore(2)
# 全局线程安全迁移锁，限制多用户或多任务并发时对同一个本地音色进行重复的云端上传克隆
_migration_lock = threading.Lock()

async def _generate_dashscope(text, output_file, voice_id, speed=1.0, instruct_text=""):
    """
    调用阿里云百炼 (DashScope) API 进行语音合成（运行在线程池中防阻塞，带自动指数退避重试功能）
    """
    import asyncio
    import re

    # 🧹 鲁棒的文本清洗：过滤非法 Unicode 替换符、控制字符和非 BMP 字符 (如 Emoji)，全面保障 cosyvoice 引擎稳定性
    if text:
        text = text.replace('\uFFFD', '')
        text = re.sub(r'[\x00-\x1f\x7f-\x9f]', '', text)
        text = "".join(c for c in text if ord(c) <= 0xFFFF)
        text = re.sub(r'\s+', ' ', text).strip()

    if not text:
        print("[WARN] 文本在清洗后为空，跳过 DashScope 合成并将生成 1 秒静音占位音频。")
        try:
            # 写入一个最简 16kHz Mono 16-bit WAV 静音文件 (44字节头部 + 32000字节静音数据 = 1秒)
            with open(output_file, 'wb') as f:
                f.write(b'RIFF\x24\x7d\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00\x80\x3e\x00\x00\x00\x7d\x00\x00\x02\x00\x10\x00data\x00\x7d\x00\x00' + b'\x00' * 32000)
            return True
        except Exception as ex:
            print(f"[ERROR] 生成静音占位音频失败: {ex}")
            return False

    loop = asyncio.get_event_loop()
    
    def _sync_call():
        import dashscope
        import time
        import random
        from dashscope.audio.tts_v2 import SpeechSynthesizer
        
        # 确保 API key 已设置
        dashscope.api_key = DASHSCOPE_API_KEY
        
        model_name = DASHSCOPE_MODEL or "cosyvoice-v3.5-plus"
        target_voice = voice_id or "rap"  # 兜底默认音色
        
        max_attempts = 5
        base_delay = 1.0  # 初始延迟时间 (秒)
        
        # 使用全局线程安全信号量进行并发排队限制，保障多用户并发时的系统稳定性
        try:
            spd = max(0.5, min(2.0, float(speed or 1.0)))
        except (TypeError, ValueError):
            spd = 1.0
        instruct = (instruct_text or "").strip()

        with _dashscope_global_semaphore:
            for attempt in range(1, max_attempts + 1):
                try:
                    synth_kwargs = {"model": model_name, "voice": target_voice, "speech_rate": spd}
                    if instruct:
                        synth_kwargs["instruction"] = instruct
                    synthesizer = SpeechSynthesizer(**synth_kwargs)
                    audio_data = synthesizer.call(text)
                    
                    if not audio_data:
                        raise ValueError("阿里云百炼语音合成返回空数据，请检查 API Key、模型名称或 Voice ID 是否正确。")
                        
                    with open(output_file, 'wb') as f:
                        f.write(audio_data)
                    return True
                    
                except Exception as e:
                    err_msg = str(e)
                    # 判断是否是限流错误
                    is_throttled = "RateQuota" in err_msg or "rate limit" in err_msg.lower() or "too many requests" in err_msg.lower()
                    # 判断是否是服务端引擎临时性错误（418 引擎错误、530 并发冲突、WebSocket 断连等）
                    _engine_error_keywords = ["418", "530", "TaskFailed", "websocket closed", "Engine return error",
                                              "connection", "TimeoutError", "start speech synthesizer failed"]
                    is_engine_error = any(kw.lower() in err_msg.lower() for kw in _engine_error_keywords)
                    
                    if (is_throttled or is_engine_error) and attempt < max_attempts:
                        # 引擎错误使用更长的基础延迟（平台级波动需要更多恢复时间）
                        err_base_delay = 2.0 if is_engine_error else base_delay
                        sleep_time = err_base_delay * (2 ** (attempt - 1)) + random.uniform(0.1, 0.5)
                        if is_throttled:
                            print(f"[WARN] 阿里云百炼合成限流 (Rate Limit)，正在进行第 {attempt}/{max_attempts} 次重试，等待 {sleep_time:.2f} 秒...")
                        else:
                            print(f"[WARN] 阿里云百炼引擎临时错误: {err_msg[:120]}，正在进行第 {attempt}/{max_attempts} 次重试，等待 {sleep_time:.2f} 秒...")
                        time.sleep(sleep_time)
                    else:
                        # 如果不是可重试错误，或者已经达到最大尝试次数，则抛出异常
                        raise e
            return False
        
    try:
        return await loop.run_in_executor(None, _sync_call)
    except Exception as e:
        print(f"[ERROR] 阿里云百炼语音合成失败: {e}")
        return False

async def text_to_speech_wrapper(text, output_file, semaphore, voice_name,
                                  prompt_wav=None, prompt_text="",
                                  registered_spk_id=None, api_url=None, page_num=None, api_urls=None,
                                  tts_provider=None):
    async with semaphore:
        if not text.strip(): return True
        t0 = _time.time()
        effective_provider = (tts_provider or TTS_PROVIDER).lower()

        # 🔧 自动检测音色类型：Neural 格式音色（Edge TTS）不走 CosyVoice
        is_neural_voice = isinstance(voice_name, str) and "Neural" in voice_name

        if is_neural_voice:
            # Edge TTS 格式（如 zh-CN-XiaoxiaoNeural）→ 走 Edge TTS
            result = await _generate_edge(text, output_file, voice_name)
        elif effective_provider == "dashscope":
            voice_id = registered_spk_id or voice_name
            result = await _generate_dashscope(text, output_file, voice_id)
        elif effective_provider == "cosyvoice":
            result = await _generate_cosyvoice(text, output_file, voice_name,
                                               prompt_wav, prompt_text,
                                               registered_spk_id, api_url, page_num, api_urls)
        elif effective_provider == "azure":
            result = await _generate_azure(text, output_file, voice_name)
        else:
            result = await _generate_edge(text, output_file, voice_name)
        elapsed = _time.time() - t0
        server_tag = api_url.split(':')[-1] if api_url else 'cloud'
        status = "[OK]" if result else "[ERROR]"
        # 4. 显示进度详情：显示页码
        page_info = f"第{page_num}页" if page_num else "N/A"
        print(f"  {status} [TTS] {page_info} | {os.path.basename(output_file)} | {elapsed:.1f}s | {len(text)}字 | :{server_tag}")
        return result

async def create_silent_audio(duration, output_path):
    if os.path.exists(output_path): return
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono", "-t", str(duration), "-c:a", "libmp3lame", "-q:a", "4", output_path]
    subprocess.run(cmd, check=True)

def get_audio_duration(audio_path):
    try:
        cmd = ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", audio_path]
        result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8")
        return float(json.loads(result.stdout)['format']['duration'])
    except: return 3.0

def build_random_filter(duration):
    if duration < 2.0: return f"fade=t=in:st=0:d=0.5,fade=t=out:st={duration-0.5}:d=0.5", "Fade"
    effects = ["fade", "blur"]
    chosen = random.choice(effects)
    if chosen == "fade": vf = f"fade=t=in:st=0:d=0.5,fade=t=out:st={duration-0.5}:d=0.5"
    else: vf = f"boxblur=luma_radius=20:luma_power=1:enable='between(t,0,0.5)+between(t,{duration-0.5},{duration})',fade=t=in:st=0:d=0.5,fade=t=out:st={duration-0.5}:d=0.5"
    return vf, chosen

def _build_pair_transition_filter(cur_in: str, nxt_in: str, out_lbl: str,
                                  w: int, h: int, t0: float, td: float,
                                  transition: str) -> str:
    """
    构建两页之间的无缝过渡滤镜（严格限定在 w x h 区域内，无黑屏闪断）：
    - slide:     上一页左滑出、下一页右滑入（hstack + 动态 ease-out crop）
    - slide_up:  上一页上滑出、下一页底部推入（vstack + 动态 ease-out crop）
    - crossfade: 叠化溶解（xfade=transition=fade）
    - wipe:      横向擦除左→右揭页（xfade=transition=wiperight）
    """
    prep = (
        f"[{cur_in}]scale={w}:{h},setsar=1,format=yuv420p[cur];"
        f"[{nxt_in}]scale={w}:{h},setsar=1,format=yuv420p[nxt];"
    )
    if transition == "slide":
        crop_x = f"if(lt(t,{t0:.3f}),0,min({w},{w}*(1-pow(1-min(1,(t-{t0:.3f})/{td:.3f}),2))))"
        return prep + f"[cur][nxt]hstack=inputs=2,crop=w={w}:h={h}:x='{crop_x}':y=0[{out_lbl}]"
    if transition == "slide_up":
        crop_y = f"if(lt(t,{t0:.3f}),0,min({h},{h}*(1-pow(1-min(1,(t-{t0:.3f})/{td:.3f}),2))))"
        return prep + f"[cur][nxt]vstack=inputs=2,crop=w={w}:h={h}:x=0:y='{crop_y}'[{out_lbl}]"
    if transition == "crossfade":
        return prep + f"[cur][nxt]xfade=transition=fade:duration={td:.3f}:offset={t0:.3f}[{out_lbl}]"
    if transition == "wipe":
        return prep + f"[cur][nxt]xfade=transition=wiperight:duration={td:.3f}:offset={t0:.3f}[{out_lbl}]"
    return prep + f"[cur]copy[{out_lbl}]"


# --- 4. 渲染单页 (支持多模式、多学科演播室背景、换页停顿与 6 种画面切换) ---
async def render_slide_video(img_path, audio_path, output_video_path, video_mode="studio",
                             effect_override=None, studio_bg="tech", slide_pause=0.0,
                             transition="fade", next_img_path=None):
    if os.path.exists(output_video_path): os.remove(output_video_path)
    duration = get_audio_duration(audio_path)
    pause = max(0.0, min(3.0, float(slide_pause or 0.0)))
    total_dur = duration + pause
    trans = normalize_transition(transition)
    use_pair = (trans in _PAIR_TRANSITIONS)
    has_next = bool(use_pair and next_img_path and os.path.isfile(next_img_path))
    td = min(0.45, max(0.15, total_dur * 0.25))
    t0 = max(0.0, total_dur - td)

    if trans == "none":
        raw_effect_filter = "null"
    elif use_pair:
        # 无缝双页切换模式的最后一页：仅在结尾做柔和淡出，页首不做黑场淡入
        raw_effect_filter = f"fade=t=out:st={max(0.0, total_dur - 0.45):.3f}:d=0.45" if total_dur >= 1.0 else "null"
    else:
        raw_effect_filter, _ = build_random_filter(total_dur)

    cmd = []

    # 🌟 模式一：演播室模式 (演播室背景固定不动，仅大屏框内 PPT 画面执行切换)
    if video_mode == "studio":
        bg_path = resolve_studio_bg_path(studio_bg)
        if not os.path.exists(bg_path): return None
        w, h = SCREEN_LAYOUT['w'], SCREEN_LAYOUT['h']
        x, y = SCREEN_LAYOUT['x'], SCREEN_LAYOUT['y']

        if has_next:
            pair_vf = _build_pair_transition_filter("1:v", "2:v", "ppt", w, h, t0, td, trans)
            if pause > 0.01:
                filter_complex = (
                    f"{pair_vf};"
                    f"[0:v][ppt]overlay=x={x}:y={y}:shortest=1[outv];"
                    f"[3:a]apad=pad_dur={pause:.3f}[outa]"
                )
                cmd = [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-framerate", "24", "-loop", "1", "-i", bg_path,
                    "-framerate", "24", "-loop", "1", "-i", img_path,
                    "-framerate", "24", "-loop", "1", "-i", next_img_path,
                    "-i", audio_path,
                    "-filter_complex", filter_complex,
                    "-map", "[outv]", "-map", "[outa]",
                    "-c:v", "h264_nvenc", "-preset", "p1", "-r", "24", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "128k",
                    "-t", f"{total_dur:.3f}",
                    output_video_path
                ]
            else:
                filter_complex = (
                    f"{pair_vf};"
                    f"[0:v][ppt]overlay=x={x}:y={y}:shortest=1[outv]"
                )
                cmd = [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-framerate", "24", "-loop", "1", "-i", bg_path,
                    "-framerate", "24", "-loop", "1", "-i", img_path,
                    "-framerate", "24", "-loop", "1", "-i", next_img_path,
                    "-i", audio_path,
                    "-filter_complex", filter_complex,
                    "-map", "[outv]", "-map", "3:a",
                    "-c:v", "h264_nvenc", "-preset", "p1", "-r", "24", "-pix_fmt", "yuv420p",
                    "-t", f"{total_dur:.3f}",
                    output_video_path
                ]
        elif pause > 0.01:
            filter_complex = (
                f"[1:v]scale={w}:{h},setsar=1,{raw_effect_filter}[ppt];"
                f"[0:v][ppt]overlay=x={x}:y={y}:shortest=1[outv];"
                f"[2:a]apad=pad_dur={pause:.3f}[outa]"
            )
            cmd = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-loop", "1", "-i", bg_path,
                "-loop", "1", "-i", img_path,
                "-i", audio_path,
                "-filter_complex", filter_complex,
                "-map", "[outv]", "-map", "[outa]",
                "-c:v", "h264_nvenc", "-preset", "p1", "-r", "24", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "128k",
                "-t", f"{total_dur:.3f}",
                output_video_path
            ]
        else:
            filter_complex = (
                f"[1:v]scale={w}:{h},setsar=1,{raw_effect_filter}[ppt];"
                f"[0:v][ppt]overlay=x={x}:y={y}:shortest=1[outv]"
            )
            cmd = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-loop", "1", "-i", bg_path,
                "-loop", "1", "-i", img_path,
                "-i", audio_path,
                "-filter_complex", filter_complex,
                "-map", "[outv]", "-map", "2:a",
                "-c:v", "h264_nvenc", "-preset", "p1", "-r", "24", "-pix_fmt", "yuv420p", "-shortest",
                output_video_path
            ]

    # 🌟 模式二：默认模式 (全屏PPT，无背景)
    else:
        if has_next:
            pair_vf = _build_pair_transition_filter("0:v", "1:v", "outv", 1920, 1080, t0, td, trans)
            if pause > 0.01:
                filter_complex = (
                    f"{pair_vf};"
                    f"[2:a]apad=pad_dur={pause:.3f}[outa]"
                )
                cmd = [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-framerate", "24", "-loop", "1", "-i", img_path,
                    "-framerate", "24", "-loop", "1", "-i", next_img_path,
                    "-i", audio_path,
                    "-filter_complex", filter_complex,
                    "-map", "[outv]", "-map", "[outa]",
                    "-c:v", "h264_nvenc", "-preset", "p1", "-r", "24", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "128k",
                    "-t", f"{total_dur:.3f}",
                    output_video_path
                ]
            else:
                cmd = [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-framerate", "24", "-loop", "1", "-i", img_path,
                    "-framerate", "24", "-loop", "1", "-i", next_img_path,
                    "-i", audio_path,
                    "-filter_complex", pair_vf,
                    "-map", "[outv]", "-map", "2:a",
                    "-c:v", "h264_nvenc", "-preset", "p1", "-r", "24", "-pix_fmt", "yuv420p",
                    "-t", f"{total_dur:.3f}",
                    output_video_path
                ]
        elif pause > 0.01:
            filter_complex = (
                f"[0:v]{raw_effect_filter}[outv];"
                f"[1:a]apad=pad_dur={pause:.3f}[outa]"
            )
            cmd = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-loop", "1", "-i", img_path,
                "-i", audio_path,
                "-filter_complex", filter_complex,
                "-map", "[outv]", "-map", "[outa]",
                "-c:v", "h264_nvenc", "-preset", "p1", "-r", "24", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "128k",
                "-t", f"{total_dur:.3f}",
                output_video_path
            ]
        else:
            cmd = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-loop", "1", "-i", img_path, # 只有一个视频输入
                "-i", audio_path,
                "-vf", raw_effect_filter,     # 直接应用转场滤镜
                "-c:v", "h264_nvenc", "-preset", "p1", "-r", "24", "-pix_fmt", "yuv420p", "-shortest",
                output_video_path
            ]

    try:
        process = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        # 使用 communicate() 读取输出，防止缓冲区填满导致的死锁 (假死)
        stdout, stderr = await process.communicate()

        if process.returncode != 0:
            print(f"[WARN] [FFmpeg Error] {stderr.decode('utf-8')}")
            return None

        return output_video_path
    except Exception as e:
        print(f"[ERROR] [Render Error] {e}")
        return None

# --- 主任务 (带进度回调) ---
def _run_dh_pages_concurrent(
    session_id: str,
    dh_audio_files: dict,
    digital_human_photo: str,
    temp_dir: str,
    pose_assignments: dict | None = None,
    dh_engine: str | None = None,
    dh_expressiveness: str | None = None,
    max_workers: int | None = None,
) -> dict:
    """
    并发生成数字人视频（HeyGen 云端引擎默认 3 路并发；本地 GPU 引擎自动回退 1 路串行），
    并内置每页独立子目录隔离、线程安全进度上报与失败页云端台账自动回收。
    """
    import concurrent.futures
    import threading
    from digital_human import (
        ECHOMIMIC_ENGINE,
        auto_assign_poses,
        generate_matted_video,
        recover_pending,
    )

    if not dh_audio_files:
        return {}

    if not pose_assignments:
        pose_assignments = auto_assign_poses(list(dh_audio_files.keys()))

    if max_workers is None:
        if ECHOMIMIC_ENGINE == "heygen":
            try:
                from config_local import HEYGEN_CONFIG
                max_workers = int((HEYGEN_CONFIG or {}).get("max_concurrent", 3))
            except Exception:
                max_workers = 3
            max_workers = max(1, min(5, max_workers))
        else:
            max_workers = 1

    dh_output_dir = os.path.join(temp_dir, "digital_human")
    os.makedirs(dh_output_dir, exist_ok=True)
    dh_purpose_prefix = f"ppt2video:{session_id}:"
    dh_total = len(dh_audio_files)
    workers = min(max_workers, dh_total)
    mode_tag = f"（{workers}路并发）" if workers > 1 else ""

    # 单页音频超 4 分钟日志提醒（不阻断，方便排查长音频超时）
    for page_num, audio_path in dh_audio_files.items():
        dur = get_audio_duration(audio_path)
        if dur > 240.0:
            print(f"[WARN] 第{page_num}页数字人音频长达 {dur:.1f}s（超过 4 分钟），云端渲染耗时较长")

    update_progress(session_id, "dh_generate", 0, dh_total, f"正在生成数字人视频{mode_tag}...")

    dh_results = {}
    dh_done = 0
    progress_lock = threading.Lock()

    def _gen_one(page_num: int, audio_path: str):
        nonlocal dh_done
        page_idx = int(page_num) - 1
        pose = (pose_assignments or {}).get(page_num) or (pose_assignments or {}).get(str(page_num)) or "neutral"
        page_output_dir = os.path.join(dh_output_dir, f"page_{page_num}")
        os.makedirs(page_output_dir, exist_ok=True)
        res = None
        try:
            res = generate_matted_video(
                photo_path=digital_human_photo,
                audio_path=audio_path,
                output_dir=page_output_dir,
                pose=pose,
                purpose=f"{dh_purpose_prefix}page_{page_num}",
                engine=dh_engine or "",
                expressiveness=dh_expressiveness or "",
            )
        except Exception as e:
            print(f"[WARN] 第{page_num}页数字人生成失败: {e}")

        with progress_lock:
            if res:
                dh_results[page_idx] = res
            dh_done += 1
            update_progress(
                session_id,
                "dh_generate",
                dh_done,
                dh_total,
                f"已完成 {dh_done}/{dh_total} 页数字人{mode_tag}",
            )
        return page_idx, res

    if workers <= 1:
        for pno, apath in dh_audio_files.items():
            _gen_one(pno, apath)
    else:
        print(f"[DH] 🚀 启动 {workers} 路并发生成 {dh_total} 页数字人: pages={list(dh_audio_files.keys())}")
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(_gen_one, pno, apath) for pno, apath in dh_audio_files.items()]
            for fut in concurrent.futures.as_completed(futs):
                fut.result()

    # ── 失败页自动回收（凭 9892 台账取回云端已扣费产物，防止网络抖动丢页或重复扣费）──
    failed_pages = [p for p in dh_audio_files if (int(p) - 1) not in dh_results]
    if failed_pages:
        print(f"[RECOVER] {len(failed_pages)} 页数字人缺失，尝试从云端取回已付费产物: {failed_pages}")
        update_progress(session_id, "dh_generate", dh_done, dh_total, "正在找回云端已生成的数字人...")
        try:
            recovered = recover_pending(purpose_prefix=dh_purpose_prefix)
            for page_num in failed_pages:
                key = f"{dh_purpose_prefix}page_{page_num}"
                if key in recovered:
                    dh_results[int(page_num) - 1] = recovered[key]
                    print(f"[RECOVER] ✅ 第{page_num}页已从云端取回")
            still = [p for p in failed_pages if (int(p) - 1) not in dh_results]
            if still:
                print(f"[RECOVER] 第{still}页仍无数字人（云端也没有可用产物）")
        except Exception as e:
            print(f"[WARN] 云端取回失败: {e}")

    update_progress(session_id, "matting", dh_total, dh_total, f"数字人抠图完成 ({len(dh_results)}/{dh_total} 页)")
    print(f"[OK] 数字人生成完成: {len(dh_results)}/{dh_total} 页")
    return dh_results


async def generate_video_task(ppt_path, output_video_path, temp_dir, voice_name, video_mode, session_id,
                              dh_pages=None, digital_human_photo=None, pose_assignments=None,
                              dh_provider='echomimic', pip_layout=None, dh_engine=None, dh_expressiveness=None,
                              studio_bg="tech", enable_subtitles=False,
                              tts_speed=1.0, tts_style="default", tts_style_custom="",
                              slide_pause=0.8, tts_provider=None,
                              stop_after_tts_for_review=False, review_meta=None,
                              transition="fade"):
    total_slides = 0
    effective_provider = (tts_provider or TTS_PROVIDER).lower()
    try:
        tts_speed = max(0.5, min(2.0, float(tts_speed or 1.0)))
    except (TypeError, ValueError):
        tts_speed = 1.0
    try:
        slide_pause = round(max(0.0, min(3.0, float(slide_pause if slide_pause is not None else 0.8))), 2)
    except (TypeError, ValueError):
        slide_pause = 0.8
    tts_instruct = resolve_tts_instruct(tts_style, tts_style_custom)

    # 动态选择语音引擎与实例设置
    if effective_provider == "dashscope":
        COSYVOICE_API_URLS = []
        # 🔧 设为 1：阿里云百炼 CosyVoice 声音复刻服务对同个自定义 Voice ID 的并发有严格限制
        # 设置单任务内单并发顺序请求，彻底规避 [cosyvoice]Engine return error code: 530 并发冲突错误
        max_tts_concurrent = 1
        print(f"[TASK] ═════════════════════════════════════════")
        print(f"[TASK] 阿里云百炼 (DashScope) 声音复刻模式")
        print(f"[TASK] 并发数限制: {max_tts_concurrent} (顺序流式合成)")
        print(f"[TASK] ═════════════════════════════════════════")
    else:
        # 动态发现可用实例（包含真实API测试）
        COSYVOICE_API_URLS = await _discover_cosyvoice_instances()

        # 根据实例数量动态调整并发数
        # 原则：每个实例分配1个并发请求，充分利用所有实例
        instance_count = len(COSYVOICE_API_URLS)
        max_tts_concurrent = max(instance_count, 1)  # 至少为1

        print(f"[TASK] ═════════════════════════════════════════")
        print(f"[TASK] CosyVoice 多实例并发模式")
        print(f"[TASK] 最终可用实例: {instance_count} 个")
        print(f"[TASK] 实例列表: {COSYVOICE_API_URLS}")
        print(f"[TASK] 客户端并发: {max_tts_concurrent} (每个实例1并发)")
        print(f"[TASK] ═════════════════════════════════════════")

    # ── 阶段 1：解析 PPT ──
    update_progress(session_id, "parse", 0, 0, "正在解析 PPT 提取幻灯片...")
    img_dir, vid_dir = os.path.join(temp_dir, "images"), os.path.join(temp_dir, "videos")
    if not os.path.exists(vid_dir): os.makedirs(vid_dir)
    if not ppt_to_images(ppt_path, img_dir):
        print(f"[WARN] [PPT] PowerPoint 转换失败，尝试 LibreOffice fallback: {os.path.basename(ppt_path)}")
        if not _ppt_to_images_libreoffice(ppt_path, img_dir):
            print(f"[ERROR] [PPT] PPT 转图片失败，任务终止: {os.path.basename(ppt_path)}")
            update_progress(session_id, "error", done=True, success=False,
                            detail="PPT 解析失败：文件格式异常，请用 PowerPoint/WPS 打开后另存为新 PPTX 重新上传")
            return False

    prs = Presentation(ppt_path)
    tts_tasks, slides_data = [], []
    tts_semaphore = asyncio.Semaphore(max_tts_concurrent)

    # 提取零样本克隆参数
    prompt_wav = voice_name.get("prompt_wav") if isinstance(voice_name, dict) else None
    prompt_text = voice_name.get("prompt_text", "") if isinstance(voice_name, dict) else ""
    real_voice_name = voice_name.get("voice_name", "中文女") if isinstance(voice_name, dict) else voice_name

    # 🆕 检查是否使用已保存的用户音色
    registered_spk_id = voice_name.get("registered_speaker_id") if isinstance(voice_name, dict) else None

    if effective_provider == "dashscope":
        if registered_spk_id and registered_spk_id.startswith('u'):
            import db
            # 1. 尝试从数据库获取已有的云端映射 Voice ID
            mapped_id = db.get_dashscope_voice_id(registered_spk_id)
            if mapped_id:
                print(f"[DASH_MIGRATE] 音色 {registered_spk_id} 已映射云端 ID: {mapped_id}，秒级复用")
                registered_spk_id = mapped_id
            else:
                # 2. 未映射，获取全局线程锁，开启 Double-Checked Locking 并发保护
                with _migration_lock:
                    mapped_id = db.get_dashscope_voice_id(registered_spk_id)
                    if mapped_id:
                        print(f"[DASH_MIGRATE] 双重检查：音色 {registered_spk_id} 已由排队前序任务成功克隆: {mapped_id}")
                        registered_spk_id = mapped_id
                    else:
                        local_wav_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "uploads", f"voice_{registered_spk_id}_std.wav")
                        if os.path.exists(local_wav_path):
                            import requests
                            print(f"[DASH_MIGRATE] 检测到本地音色 {registered_spk_id}，开启自动云端迁移...")
                            update_progress(session_id, "parse", 0, 0, "检测到本地音色，正在自动迁移注册至云端...")
                            
                            # 1. 上传至 tmpfile.link
                            url = "https://tmpfile.link/api/upload"
                            dl_url = None
                            try:
                                with open(local_wav_path, "rb") as f:
                                    files = {"file": f}
                                    r = requests.post(url, files=files, timeout=30)
                                    r.raise_for_status()
                                    res = r.json()
                                    dl_url = res.get("downloadLink")
                            except Exception as e:
                                print(f"[DASH_MIGRATE] 自动迁移文件上传失败: {e}")
                            
                            # 2. 注册到百炼云端并更新数据库映射映射 (保留本地 ID，仅记录 dashscope_voice_id)
                            if dl_url:
                                try:
                                    from dashscope.audio.tts_v2 import VoiceEnrollmentService
                                    import dashscope
                                    dashscope.api_key = DASHSCOPE_API_KEY
                                    service = VoiceEnrollmentService()
                                    
                                    model = DASHSCOPE_MODEL or "cosyvoice-v3.5-plus"
                                    print(f"[DASH_MIGRATE] 正在将音色自动注册到阿里云百炼 ({model})...")
                                    
                                    created_voice_id = service.create_voice(
                                        target_model=model,
                                        prefix="p2v",
                                        url=dl_url
                                    )
                                    print(f"[DASH_MIGRATE] 阿里云百炼注册成功! 新 Voice ID: {created_voice_id}")
                                    
                                    # 关联数据库映射
                                    db.update_dashscope_voice_id(registered_spk_id, created_voice_id)
                                    
                                    # 替换会话变量
                                    registered_spk_id = created_voice_id
                                    
                                except Exception as e:
                                    print(f"[DASH_MIGRATE] 阿里云百炼注册失败: {e}")
                        else:
                            print(f"[DASH_MIGRATE] 自动迁移失败：未找到本地 WAV 文件 {local_wav_path}")

    if effective_provider != "dashscope":
        if not registered_spk_id and real_voice_name == "zero_shot" and prompt_wav:
            # 临时克隆模式：需要预注册到所有动态发现的实例
            update_progress(session_id, "parse", 0, 0, "正在预注册教师音色...")
            registered_spk_id = await _register_zero_shot_speaker(session_id, prompt_wav, prompt_text, COSYVOICE_API_URLS)

        # 🔧 重要：如果使用已保存的音色ID，需要确保它在所有实例上都存在
        # 因为新实例（如118服务器的实例）可能没有这个音色
        if registered_spk_id:
            # 验证音色是否在所有实例上可用
            is_available = await _verify_speaker_on_all_instances(registered_spk_id, COSYVOICE_API_URLS)

            # 如果不可用且有原始音频文件，重新分发到所有实例
            if not is_available and prompt_wav:
                print(f"[SYNC] 音色 {registered_spk_id} 不在所有实例上，正在同步...")
                await _register_zero_shot_speaker(session_id, prompt_wav, prompt_text, COSYVOICE_API_URLS, speaker_id=registered_spk_id)
                print(f"[SYNC] 音色同步完成")
            elif not is_available and not prompt_wav:
                # 🆕 自动多实例同步逻辑：尝试载入本地归档音频进行秒级同步
                if registered_spk_id.startswith('u'):
                    local_wav_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "uploads", f"voice_{registered_spk_id}_std.wav")
                    if os.path.exists(local_wav_path):
                        import db
                        voice_rec = db.get_voice_by_only_speaker_id(registered_spk_id)
                        db_prompt_text = voice_rec.get("prompt_text", "") if voice_rec else ""
                        
                        print(f"[SYNC] 检测到本地音色 {registered_spk_id} 在部分实例上缺失，正在启动自动同步注册流程...")
                        update_progress(session_id, "parse", 0, 0, "正在同步音色到新实例...")
                        
                        # 重新分发注册到所有实例
                        await _register_zero_shot_speaker(session_id, local_wav_path, db_prompt_text, COSYVOICE_API_URLS, speaker_id=registered_spk_id)
                        print(f"[SYNC] 音色 {registered_spk_id} 已成功同步至所有本地可用实例！")
                        is_available = True
                
                if not is_available:
                    print(f"[WARN] 音色 {registered_spk_id} 不在所有实例上，且缺少原始音频文件，部分实例可能失败")
                    print(f"[WARN] 建议重新上传音频文件以确保一致性")

    print(f"[ENGINE] [Engine] 开始处理 | 模式: {video_mode} | 音色: {real_voice_name}" +
          (f" | speaker_id: {registered_spk_id}" if registered_spk_id else ""))

    for i, slide in enumerate(prs.slides):
        idx = i + 1
        raw_notes = slide.notes_slide.notes_text_frame.text if slide.has_notes_slide and slide.notes_slide.notes_text_frame else ""
        notes_display = _clean_slide_notes(raw_notes)
        notes = _normalize_text_for_tts(notes_display)
        img, aud, vid = os.path.join(img_dir, f"{idx}.png"), os.path.join(temp_dir, f"audio_{idx}.wav"), os.path.join(vid_dir, f"seg_{idx}.mp4")
        if not os.path.exists(img): continue
        slides_data.append({"img": img, "aud": aud, "vid": vid, "notes": notes, "notes_display": notes_display})
        if not notes:
            await create_silent_audio(3, aud)

    total_slides = len(slides_data)
    update_progress(session_id, "parse", total_slides, total_slides, f"解析完毕, 共 {total_slides} 页幻灯片")

    # ── 阶段 2：语音合成 ──
    tts_done = 0
    tts_total_start = _time.time()
    num_servers = len(COSYVOICE_API_URLS) if effective_provider != "dashscope" else 1
    tts_failed = []

    # 收集需要合成的页面
    tts_items = [(i, d) for i, d in enumerate(slides_data) if d["notes"]]
    tts_need = len(tts_items)

    if tts_items:
        if effective_provider == "dashscope":
            update_progress(session_id, "tts", 0, total_slides,
                            f"正在使用阿里云百炼合成语音，共 {tts_need} 页...")

            async def _do_slide_tts(page_idx, page_num, d):
                nonlocal tts_done
                async with tts_semaphore:
                    voice_id = registered_spk_id or real_voice_name
                    t_start = _time.time()
                    text_len = len(d["notes"])
                    
                    if text_len <= 800:
                        # 800字以内，直接整页一次性提交，音色极致流畅且省并发
                        print(f"[SEND] [DashScope] 第{page_num}页 -> 百炼云端合成 ({DASHSCOPE_MODEL}, speed={tts_speed:.2f}) | {text_len}字")
                        result = await _generate_dashscope(d["notes"], d["aud"], voice_id,
                                                           speed=tts_speed, instruct_text=tts_instruct)
                    else:
                        # 超过800字，为防止阿里云百炼单次1000字限值报错，进行智能分段合成后合并
                        print(f"[SPLIT] [DashScope] 第{page_num}页文本过长 ({text_len}字) -> 进行智能分段...")
                        disp_segments = _split_long_text(d.get("notes_display") or d["notes"], max_length=500)
                        temp_dir = os.path.dirname(d["aud"])
                        seg_files = []
                        seg_results = []
                        
                        for s_idx, disp_seg in enumerate(disp_segments):
                            seg_text = _normalize_text_for_tts(disp_seg)
                            seg_file = os.path.join(temp_dir, f"seg_p{page_num}_s{s_idx}.wav")
                            seg_files.append(seg_file)
                            print(f"[SEND] [DashScope] 第{page_num}页-分段{s_idx+1}/{len(disp_segments)} ({len(seg_text)}字)")
                            seg_res = await _generate_dashscope(seg_text, seg_file, voice_id,
                                                                speed=tts_speed, instruct_text=tts_instruct)
                            seg_results.append(seg_res)
                        
                        if all(seg_results):
                            # 记录分段精确时长供硬字幕时间轴对齐
                            d["segment_timings"] = [
                                (disp_seg, get_audio_duration(sf))
                                for disp_seg, sf in zip(disp_segments, seg_files)
                            ]
                            # 使用 ffmpeg 合并
                            list_file = os.path.join(temp_dir, f"merge_dashscope_p{page_num}.txt")
                            with open(list_file, "w", encoding="utf-8") as lf:
                                for sf in seg_files:
                                    lf.write(f"file '{os.path.abspath(sf).replace(os.sep, '/')}'\n")
                            
                            cmd = [
                                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                                "-f", "concat", "-safe", "0", "-i", list_file,
                                d["aud"]
                            ]
                            try:
                                process = await asyncio.create_subprocess_exec(*cmd,
                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                                await process.communicate()
                                result = (process.returncode == 0)
                                # 清理临时文件
                                for sf in seg_files:
                                    if os.path.exists(sf): os.remove(sf)
                                if os.path.exists(list_file): os.remove(list_file)
                            except Exception as e:
                                print(f"[ERROR] [DashScope] 合并大文本分段失败: {e}")
                                result = False
                        else:
                            result = False
                            # 清理已生成的临时分段文件
                            for sf in seg_files:
                                if os.path.exists(sf): os.remove(sf)
                    
                    t_elapsed = _time.time() - t_start
                    
                    if result:
                         tts_done += 1
                         update_progress(session_id, "tts", tts_done, total_slides,
                                         f"已完成 {tts_done}/{tts_need} 页语音合成")
                         print(f"  [OK] [TTS] 第{page_num}页 | {os.path.basename(d['aud'])} | {t_elapsed:.1f}s | {text_len}字")
                    else:
                         print(f"  [ERROR] [TTS] 第{page_num}页合成失败")
                         if page_num not in tts_failed:
                             tts_failed.append(page_num)

            # 并发执行所有页面的合成任务（信号量限制最大并发）
            tasks = [_do_slide_tts(idx, idx + 1, d) for idx, d in tts_items]
            await asyncio.gather(*tasks)

            if tts_failed:
                update_progress(session_id, "error", done=True, success=False,
                                detail=f"第 {tts_failed[0]} 页语音合成失败")
                return False
                
            update_progress(session_id, "tts", total_slides, total_slides,
                            f"全部 {tts_need} 页云端语音合成完成")
        else:
            update_progress(session_id, "tts", 0, total_slides,
                            f"正在合成语音，共 {tts_need} 页...")

            # 🆕 第一步：预分段，收集所有分段任务（基于原展示文本分段，保留原字幕文本 + 对应 TTS 规范化文本）
            MAX_SEGMENT_LENGTH = 200  # 每段最大字符数
            all_segments = []  # (page_idx, page_num, segment_idx, tts_text, d)
            page_display_segments = {}
            for idx, d in tts_items:
                disp_text = d.get("notes_display") or d["notes"]
                disp_segments = _split_long_text(disp_text, MAX_SEGMENT_LENGTH)
                page_display_segments[idx] = disp_segments
                page_num = idx + 1
                for seg_idx, disp_seg in enumerate(disp_segments):
                    all_segments.append((idx, page_num, seg_idx, _normalize_text_for_tts(disp_seg), d))

            total_segments = len(all_segments)
            print(f"[TTS] 预分段完成: {tts_need}页 → {total_segments}段")

            # 🔧 第二步：按分段并发（始终保持 max_concurrent 个分段在处理）
            max_concurrent = num_servers  # 并发数 = 实例数
            segment_semaphore = asyncio.Semaphore(max_concurrent)

            completed_pages = set()  # 记录已完成的页

            async def _do_segment_tts(page_idx, page_num, seg_idx, seg_text, slide_data):
                """处理单个分段（带故障转移）"""
                nonlocal tts_done

                async with segment_semaphore:
                    # 生成分段音频临时文件
                    temp_dir = os.path.dirname(slide_data["aud"])
                    seg_file = os.path.join(temp_dir, f"seg_p{page_num}_s{seg_idx}.wav")

                    seg_page_info = f"第{page_num}页-段{seg_idx+1}"

                    # 🌟 改进：使用全局轮询计数器，确保任务均匀分布到所有实例
                    global _tts_round_robin_counter
                    try:
                        _tts_round_robin_counter
                    except NameError:
                        _tts_round_robin_counter = 0

                    # 使用全局计数器获取下一个实例索引（确保均匀分布）
                    list_len = len(COSYVOICE_API_URLS)
                    primary_idx = _tts_round_robin_counter % list_len
                    _tts_round_robin_counter += 1

                    # 构建轮询队列：[当前选中的实例, 其他实例按顺序]
                    rotated_urls = [COSYVOICE_API_URLS[primary_idx]] + \
                                   [COSYVOICE_API_URLS[i] for i in range(list_len) if i != primary_idx]

                    # 🔧 Neural 音色（Edge TTS）直接走 Edge TTS，不走 CosyVoice
                    is_neural = isinstance(real_voice_name, str) and "Neural" in real_voice_name
                    if is_neural:
                        print(f"[SEND] {seg_page_info} -> Edge TTS ({real_voice_name}, speed={tts_speed:.2f})")
                        result = await _generate_edge(seg_text, seg_file, real_voice_name, speed=tts_speed)
                        if result:
                            return page_idx, page_num, seg_idx, seg_file, True
                        print(f"[FAIL] {seg_page_info} Edge TTS 失败")
                        return page_idx, page_num, seg_idx, seg_file, False

                    # 🔧 故障转移：遍历轮询好的实例队列（CosyVoice 路径）
                    for attempt_idx, api_url in enumerate(rotated_urls):
                        try:
                            if attempt_idx == 0:
                                mode_tag = f"instruct" if tts_instruct else "zero_shot"
                                print(f"[SEND] {seg_page_info} -> {api_url} ({mode_tag}, speed={tts_speed:.2f})")
                            
                            result = await _try_single_instance(
                                seg_text, seg_file, real_voice_name, prompt_wav, prompt_text,
                                registered_spk_id, api_url, seg_page_info, timeout=300,
                                speed=tts_speed, instruct_text=tts_instruct
                            )
                            # 成功
                            if attempt_idx > 0:
                                print(f"[RETRY_SUCCESS] {seg_page_info} 备用实例 {api_url} 成功")
                            else:
                                print(f"[SUCCESS] {seg_page_info} 实例 {api_url} 生成完毕!")
                            return page_idx, page_num, seg_idx, seg_file, True
                        except Exception as e:
                            # 失败，尝试下一个实例
                            print(f"[FAIL] {seg_page_info} 实例 {api_url} 失败: {str(e)[:80]}")
                            continue

                    # 所有实例都失败，输出文本内容用于调试
                    print(f"[ERROR] {seg_page_info} 所有实例均失败")
                    if len(seg_text) > 100:
                        print(f"[DEBUG] 失败文本({len(seg_text)}字): {seg_text[:100]}...")
                    else:
                        print(f"[DEBUG] 失败文本({len(seg_text)}字): {seg_text}")
                    return page_idx, page_num, seg_idx, seg_file, False

            # 启动所有分段任务（信号量会限制并发数）
            segment_coros = [
                _do_segment_tts(idx, page_num, seg_idx, seg_text, d)
                for idx, page_num, seg_idx, seg_text, d in all_segments
            ]
            segment_results = await asyncio.gather(*segment_coros)

            # 🆕 第三步：合并每个页面的分段音频
            from collections import defaultdict
            page_segments = defaultdict(list)  # page_idx -> [(seg_idx, seg_file), ...]

            for page_idx, page_num, seg_idx, seg_file, success in segment_results:
                if success:
                    page_segments[page_idx].append((seg_idx, seg_file))
                else:
                    # 标记页面失败
                    if page_num not in tts_failed:
                        tts_failed.append(page_num)

            # 合并每个页面的分段
            for page_idx, segments_list in page_segments.items():
                if not segments_list:
                    continue

                # 按seg_idx排序
                segments_list.sort(key=lambda x: x[0])

                # 如果只有一个分段，直接重命名
                if len(segments_list) == 1:
                    _, seg_file = segments_list[0]
                    target_file = slides_data[page_idx]["aud"]
                    if os.path.exists(seg_file):
                        os.rename(seg_file, target_file)
                        tts_done += 1
                        update_progress(session_id, "tts", tts_done, total_slides,
                                        f"已完成 {tts_done}/{tts_need} 页语音合成")
                else:
                    # 多个分段，先记录每段精确音频时长（用于硬字幕精准锚定），再合并
                    disp_segs = page_display_segments.get(page_idx) or []
                    if len(disp_segs) == len(segments_list):
                        slides_data[page_idx]["segment_timings"] = [
                            (disp_segs[s_idx], get_audio_duration(s_file))
                            for s_idx, s_file in segments_list
                        ]
                        if stop_after_tts_for_review:
                            rev_seg_dir = os.path.join(REVIEW_DIR, session_id, "audio")
                            os.makedirs(rev_seg_dir, exist_ok=True)
                            rev_segs = []
                            for s_idx, s_file in segments_list:
                                dst_s = os.path.join(rev_seg_dir, f"p{page_idx+1}_s{s_idx}.wav")
                                if os.path.isfile(s_file):
                                    shutil.copy2(s_file, dst_s)
                                rev_segs.append({
                                    "seg_idx": s_idx,
                                    "audio": dst_s,
                                    "text_display": disp_segs[s_idx],
                                    "text_tts": _normalize_text_for_tts(disp_segs[s_idx]),
                                    "duration": round(get_audio_duration(dst_s), 2),
                                })
                            slides_data[page_idx]["review_segments"] = rev_segs
                    target_file = slides_data[page_idx]["aud"]
                    temp_dir = os.path.dirname(target_file)
                    list_file = os.path.join(temp_dir, f"merge_p{page_idx}.txt")

                    with open(list_file, "w", encoding="utf-8") as f:
                        for seg_idx, seg_file in segments_list:
                            f.write(f"file '{os.path.abspath(seg_file).replace(os.sep, '/')}'\n")

                    cmd = [
                        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                        "-f", "concat", "-safe", "0", "-i", list_file,
                        target_file
                    ]

                    try:
                         process = await asyncio.create_subprocess_exec(*cmd,
                             stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                         await process.communicate()

                         if process.returncode == 0:
                             # 清理临时分段文件
                             for _, seg_file in segments_list:
                                 if os.path.exists(seg_file):
                                     os.remove(seg_file)
                             if os.path.exists(list_file):
                                 os.remove(list_file)

                             tts_done += 1
                             update_progress(session_id, "tts", tts_done, total_slides,
                                             f"已完成 {tts_done}/{tts_need} 页语音合成")
                         else:
                             if page_idx + 1 not in tts_failed:
                                 tts_failed.append(page_idx + 1)
                    except Exception as e:
                         print(f"[ERROR] 合并第{page_idx+1}页音频失败: {e}")
                         if page_idx + 1 not in tts_failed:
                             tts_failed.append(page_idx + 1)

            if tts_failed:
                update_progress(session_id, "error", done=True, success=False,
                                detail=f"第 {tts_failed[0]} 页语音合成失败")
                if registered_spk_id: await _unregister_speaker(registered_spk_id)
                return False

            update_progress(session_id, "tts", total_slides, total_slides,
                            f"全部 {tts_need} 页语音合成完成")
    else:
        tts_done = total_slides

    tts_total_elapsed = _time.time() - tts_total_start
    print(f"[TIME] [TTS 总耗时] {tts_total_elapsed:.1f}s | {len(tts_items)} 页 | {num_servers} 实例并行 | 平均 {tts_total_elapsed/max(len(tts_items),1):.1f}s/页")

    # ── 🆕 两段式「先审听语音」截断点：在此落盘审听素材 + 运行 AI 初审，暂不扣数字人费用 ──
    if stop_after_tts_for_review:
        rev_dir = os.path.join(REVIEW_DIR, session_id)
        rev_img_dir = os.path.join(rev_dir, "images")
        rev_aud_dir = os.path.join(rev_dir, "audio")
        os.makedirs(rev_img_dir, exist_ok=True)
        os.makedirs(rev_aud_dir, exist_ok=True)

        review_slides = []
        for idx, d in enumerate(slides_data):
            pnum = idx + 1
            dst_img = os.path.join(rev_img_dir, f"{pnum}.png")
            dst_aud = os.path.join(rev_aud_dir, f"{pnum}.wav")
            if os.path.isfile(d["img"]):
                shutil.copy2(d["img"], dst_img)
            if os.path.isfile(d["aud"]):
                shutil.copy2(d["aud"], dst_aud)
            dur = get_audio_duration(dst_aud) if os.path.isfile(dst_aud) else 0.0
            rev_segs = d.get("review_segments")
            if not rev_segs and os.path.isfile(dst_aud) and (d.get("notes") or d.get("notes_display")):
                dst_s0 = os.path.join(rev_aud_dir, f"p{pnum}_s0.wav")
                shutil.copy2(dst_aud, dst_s0)
                rev_segs = [{
                    "seg_idx": 0,
                    "audio": dst_s0,
                    "text_display": d.get("notes_display") or d.get("notes") or "",
                    "text_tts": d.get("notes") or "",
                    "duration": round(dur, 2),
                }]
            review_slides.append({
                "page_num": pnum,
                "image": dst_img,
                "audio": dst_aud,
                "duration": round(dur, 2),
                "notes_display": d.get("notes_display") or d.get("notes") or "",
                "notes_tts": d.get("notes") or "",
                "segment_timings": d.get("segment_timings"),
                "segments": rev_segs or [],
                "is_dh": bool(video_mode == "presenter" and dh_pages and pnum in dh_pages),
                "audit": {"status": "unchecked", "summary": "待质检", "asr_text": "", "issues": [], "suggested_tts_text": ""},
            })

        # 运行本地 AI 初审（paraformer + pypinyin 同音过滤 + 内网 gemma-4-moe）
        update_progress(session_id, "audit", 0, len(review_slides), "AI 正在逐页初审语音发音与断句...")
        try:
            import audio_reviewer
            def _on_audit(done_cnt, tot_cnt):
                update_progress(session_id, "audit", done_cnt, tot_cnt, f"AI 已初审 {done_cnt}/{tot_cnt} 页语音...")
            audit_map = await asyncio.to_thread(audio_reviewer.audit_all_slides, review_slides, None, _on_audit)
            for s in review_slides:
                if s["page_num"] in audit_map:
                    s["audit"] = audit_map[s["page_num"]]
        except Exception as e:
            print(f"[WARN] [Review] AI 初审整体降级（可人工试听）: {e}")

        state = {
            "session_id": session_id,
            "status": "reviewing",
            "output_video_path": output_video_path,
            "output_filename": os.path.basename(output_video_path),
            "video_mode": video_mode,
            "studio_bg": studio_bg,
            "enable_subtitles": bool(enable_subtitles),
            "slide_pause": slide_pause,
            "transition": normalize_transition(transition),
            "tts_speed": tts_speed,
            "tts_style": tts_style,
            "tts_style_custom": tts_style_custom,
            "tts_provider": effective_provider,
            "voice_config": voice_name if isinstance(voice_name, dict) else {"voice_name": voice_name},
            "dh_pages": dh_pages or [],
            "digital_human_photo": digital_human_photo,
            "pose_assignments": pose_assignments,
            "pip_layout": pip_layout,
            "dh_engine": dh_engine,
            "dh_expressiveness": dh_expressiveness,
            "review_meta": review_meta or {},
            "slides": review_slides,
            "created_at": _time.time(),
        }
        with open(os.path.join(rev_dir, "review_state.json"), "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)

        cleanup_folder(temp_dir)
        print(f"[OK] [Review] 审听素材与 AI 报告已就绪: {rev_dir} ({len(review_slides)} 页)")
        update_progress(session_id, "done", 1, 1, "语音与 AI 初审完成，请进入审听工作台！", done=True, success=True)
        return True

    # ── 阶段 3+4 (仅 presenter 模式)：数字人生成 + 视频抠图（HeyGen 默认 3 路并发） ──
    dh_results = {}  # {page_idx: {"video_path": ..., "matte_path": ...}}
    if video_mode == "presenter" and dh_pages and digital_human_photo:
        try:
            dh_audio_files = {}
            for page_num in dh_pages:
                page_idx = int(page_num) - 1  # 页码转索引
                if 0 <= page_idx < len(slides_data) and os.path.exists(slides_data[page_idx]['aud']):
                    dh_audio_files[int(page_num)] = slides_data[page_idx]['aud']

            if dh_audio_files:
                dh_results = _run_dh_pages_concurrent(
                    session_id=session_id,
                    dh_audio_files=dh_audio_files,
                    digital_human_photo=digital_human_photo,
                    temp_dir=temp_dir,
                    pose_assignments=pose_assignments,
                    dh_engine=dh_engine,
                    dh_expressiveness=dh_expressiveness,
                )
        except ImportError as e:
            print(f"[WARN] 数字人模块导入失败: {e}，跳过数字人生成")
        except Exception as e:
            print(f"[WARN] 数字人生成阶段出错: {e}，继续渲染（不含数字人）")

    # ── 阶段 5：视频渲染（按页独立决定模式） ──
    render_done = 0
    render_sem = asyncio.Semaphore(MAX_RENDER_CONCURRENT)

    async def do_render(idx, d):
        nonlocal render_done
        async with render_sem:
            if not os.path.exists(d['aud']): return None

            # presenter模式：按页独立决定渲染方式
            is_circle_layout = (pip_layout or {}).get("style") == "circle"
            dh_base_mode = "default" if is_circle_layout else "studio"
            sub_layout_style = "default"
            eff_trans = normalize_transition(transition)
            next_img = slides_data[idx + 1]['img'] if (idx + 1) < len(slides_data) else None
            if video_mode == "presenter" and idx in dh_results:
                # 选中页面：圆形头像模式用全屏 PPT 作底图；演播室半身模式用 studio 作底图
                sub_layout_style = "circle" if is_circle_layout else "studio"
                try:
                    from digital_human import composite_pip
                    base_vid = d['vid'].replace('.mp4', '_base.mp4')
                    await render_slide_video(d['img'], d['aud'], base_vid,
                                             video_mode=dh_base_mode, studio_bg=studio_bg,
                                             slide_pause=slide_pause,
                                             transition=eff_trans, next_img_path=next_img)
                    if os.path.exists(base_vid):
                        composite_pip(
                            ppt_image=None,
                            avatar_video=dh_results[idx].get('video_path', ''),
                            alpha_matte=dh_results[idx].get('matte_path', ''),
                            audio_path=d['aud'],
                            output_path=d['vid'],
                            layout=pip_layout,
                            base_video=base_vid,
                            slide_pause=slide_pause,
                        )
                        if os.path.exists(base_vid):
                            os.remove(base_vid)
                        result = d['vid'] if os.path.exists(d['vid']) else None
                    else:
                        result = None
                except Exception as e:
                    print(f"[WARN] 第{idx+1}页数字人合成失败: {e}，回退到 {dh_base_mode} 模式")
                    result = await render_slide_video(d['img'], d['aud'], d['vid'],
                                                      video_mode=dh_base_mode, studio_bg=studio_bg,
                                                      slide_pause=slide_pause,
                                                      transition=eff_trans, next_img_path=next_img)
            elif video_mode == "presenter" and dh_pages and (idx + 1) in dh_pages:
                # 选中了数字人但生成失败的页面：保持对应底图画风（无数字人）
                sub_layout_style = "studio" if dh_base_mode == "studio" else "default"
                print(f"[WARN] 第{idx+1}页数字人缺失，按 {dh_base_mode} 模式渲染（无数字人）")
                result = await render_slide_video(d['img'], d['aud'], d['vid'],
                                                  video_mode=dh_base_mode, studio_bg=studio_bg,
                                                  slide_pause=slide_pause,
                                                  transition=eff_trans, next_img_path=next_img)
            elif video_mode == "presenter":
                # 未选中页面：全屏模式
                sub_layout_style = "default"
                result = await render_slide_video(d['img'], d['aud'], d['vid'],
                                                  video_mode="default", slide_pause=slide_pause,
                                                  transition=eff_trans, next_img_path=next_img)
            else:
                # 其他模式：原有逻辑
                sub_layout_style = "studio" if video_mode == "studio" else "default"
                result = await render_slide_video(d['img'], d['aud'], d['vid'],
                                                  video_mode=video_mode, studio_bg=studio_bg,
                                                  slide_pause=slide_pause,
                                                  transition=eff_trans, next_img_path=next_img)

            # 硬字幕烧录（用户勾选时，在单页成片/数字人合成后叠在最上层）
            if result and enable_subtitles and d.get('notes_display'):
                await asyncio.to_thread(
                    _apply_hard_subtitles,
                    result, d['aud'], d['notes_display'], temp_dir, f"p{idx+1}",
                    sub_layout_style,
                    (pip_layout or {}).get("circle_position", "bottom_right"),
                    d.get('segment_timings'),
                )

            render_done += 1
            update_progress(session_id, "render", render_done, total_slides,
                            f"已渲染 {render_done}/{total_slides} 页视频")
            return result

    update_progress(session_id, "render", 0, total_slides, "正在渲染视频片段...")
    render_tasks = [do_render(i, d) for i, d in enumerate(slides_data)]
    valid_vids = [v for v in await asyncio.gather(*render_tasks) if v]
    if not valid_vids:
        print(f"[ERROR] [Render] 视频渲染失败：全部 {total_slides} 页均失败（常见原因：PPT 图片导出缺失、音频缺失）")
        update_progress(session_id, "error", done=True, success=False, detail="视频渲染失败")
        return False
    if len(valid_vids) < total_slides:
        print(f"[WARN] [Render] 仅 {len(valid_vids)}/{total_slides} 页渲染成功，缺失页将从成片跳过")

    # ── 阶段 6：合并输出 ──
    update_progress(session_id, "merge", 0, 1, "正在合并视频片段为最终文件...")
    list_path = os.path.join(temp_dir, "list.txt")
    with open(list_path, "w", encoding="utf-8") as f:
        for v in valid_vids: f.write(f"file '{os.path.abspath(v).replace(os.sep, '/')}'\n")

    subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", list_path, "-c", "copy", "-movflags", "+faststart", output_video_path])

    # 有数字人的任务：把"事后换比例重新合成"所需的素材留一份再清理临时目录。
    # 数字人产物本身在 heygen_work/ 下不会被删，但幻灯片图和分段音频在 temp_dir
    # 里，清掉就再也重建不了。存图+音频（而不是存渲染好的分段视频）体积小得多，
    # 且足以重渲任意页面。
    # 所有模式任务均留档轻量化重合成素材（幻灯片图 + 分段音频 + 讲稿），
    # 以便生成后零费用调整换页停顿、硬字幕、演播室背景及数字人版式。
    try:
        _save_recompose_manifest(session_id, output_video_path, slides_data,
                                 dh_results or {}, dh_pages, video_mode, pip_layout,
                                 studio_bg=studio_bg, enable_subtitles=enable_subtitles,
                                 slide_pause=slide_pause, transition=transition)
    except Exception as e:
        print(f"[WARN] 重合成素材保存失败（不影响本次成片）: {e}")

    cleanup_folder(temp_dir)
    # 只清理临时音色（p2v_ 前缀），不清理用户已保存的音色（u 前缀）
    if registered_spk_id and registered_spk_id.startswith("p2v_"):
        await _unregister_speaker(registered_spk_id)
    print(f"[OK] 完成: {output_video_path}")

    update_progress(session_id, "done", 1, 1, "视频生成完成！", done=True, success=True)
    return True

# 🆕 入口函数 — 支持数字人参数
def run_generation(ppt_path, output_path, session_id, voice_name, video_mode="studio", effect_type="random", **kwargs):
    """视频生成入口。kwargs 支持 presenter 模式额外参数：
       dh_pages, digital_human_photo, pose_assignments, dh_provider, pip_layout, dh_engine, dh_expressiveness
    """
    temp_dir = os.path.join(os.path.dirname(output_path), f"temp_{session_id}")
    update_progress(session_id, "init", 0, 0, "任务已提交，正在初始化...")
    try:
        result = bool(asyncio.run(generate_video_task(
            ppt_path, output_path, temp_dir, voice_name, video_mode, session_id, **kwargs
        )))
        # 失败任务不会走到成功路径的 cleanup，这里统一兜底清理，避免 temp_* 残留
        if not result:
            cleanup_folder(temp_dir)
        return result
    except Exception as e:
        print(f"[ERROR] 错误: {e}")
        update_progress(session_id, "error", done=True, success=False, detail=f"系统错误: {e}")
        cleanup_folder(temp_dir)
        return False


# ═══════════════════════════════════════════════════════════════════════════════
# 🆕 两段式「先审听语音 + AI 质检」：读取状态 / 单页重合成 / 确认继续出片
# ═══════════════════════════════════════════════════════════════════════════════

def load_review_state(session_id: str) -> dict | None:
    st_path = os.path.join(REVIEW_DIR, session_id, "review_state.json")
    if not os.path.isfile(st_path):
        return None
    with open(st_path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_review_state(session_id: str, state: dict):
    st_path = os.path.join(REVIEW_DIR, session_id, "review_state.json")
    os.makedirs(os.path.dirname(st_path), exist_ok=True)
    with open(st_path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


async def _regen_single_slide_async(session_id: str, page_num: int, new_tts_text: str,
                                    tts_speed=None, tts_style=None, tts_style_custom=None) -> dict:
    state = load_review_state(session_id)
    if not state:
        raise FileNotFoundError(f"未找到审听会话: {session_id}")

    slide = next((s for s in state.get("slides", []) if int(s["page_num"]) == int(page_num)), None)
    if not slide:
        raise ValueError(f"页码不存在: {page_num}")

    text_clean = _clean_slide_notes(new_tts_text or "")
    if not text_clean:
        raise ValueError("朗读稿不能为空")

    eff_provider = (state.get("tts_provider") or TTS_PROVIDER).lower()
    spd = float(tts_speed if tts_speed is not None else state.get("tts_speed", 1.0))
    spd = max(0.5, min(2.0, spd))
    sty = tts_style if tts_style is not None else state.get("tts_style", "default")
    sty_custom = tts_style_custom if tts_style_custom is not None else state.get("tts_style_custom", "")
    instruct = resolve_tts_instruct(sty, sty_custom)

    vc = state.get("voice_config") or {}
    real_voice_name = vc.get("voice_name", "中文女")
    prompt_wav = vc.get("prompt_wav")
    prompt_text = vc.get("prompt_text", "")
    registered_spk_id = vc.get("registered_speaker_id")

    aud_path = slide["audio"]
    work_dir = os.path.join(REVIEW_DIR, session_id, "_regen_tmp")
    os.makedirs(work_dir, exist_ok=True)
    new_aud = os.path.join(work_dir, f"regen_p{page_num}.wav")
    seg_timings = None

    is_neural = isinstance(real_voice_name, str) and "Neural" in real_voice_name
    if is_neural:
        ok = await _generate_edge(text_clean, new_aud, real_voice_name, speed=spd)
        if not ok:
            raise RuntimeError("Edge TTS 单页重合成失败")
    elif eff_provider == "dashscope":
        voice_id = registered_spk_id or real_voice_name
        if registered_spk_id and registered_spk_id.startswith("u"):
            import db
            mapped = db.get_dashscope_voice_id(registered_spk_id)
            if mapped:
                voice_id = mapped
        segs = _split_long_text(text_clean, max_length=500)
        if len(segs) == 1:
            ok = await _generate_dashscope(segs[0], new_aud, voice_id, speed=spd, instruct_text=instruct)
            if not ok:
                raise RuntimeError("云端百炼单页重合成失败")
        else:
            seg_files = []
            for i, st in enumerate(segs):
                sf = os.path.join(work_dir, f"ds_p{page_num}_{i}.wav")
                ok = await _generate_dashscope(st, sf, voice_id, speed=spd, instruct_text=instruct)
                if not ok:
                    raise RuntimeError(f"云端百炼分段 {i+1} 重合成失败")
                seg_files.append(sf)
            seg_timings = [(st, get_audio_duration(sf)) for st, sf in zip(segs, seg_files)]
            lf = os.path.join(work_dir, f"ds_list_{page_num}.txt")
            with open(lf, "w", encoding="utf-8") as f:
                for sf in seg_files:
                    f.write(f"file '{os.path.abspath(sf).replace(os.sep, '/')}'\n")
            subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", lf, new_aud], check=True)
    else:
        urls = await _discover_cosyvoice_instances()
        if not urls:
            raise RuntimeError("未发现可用本地 CosyVoice 实例")
        segs = _split_long_text(text_clean, max_length=200)
        seg_files = []
        for i, st in enumerate(segs):
            sf = os.path.join(work_dir, f"cv_p{page_num}_{i}.wav")
            ok = False
            for u in urls:
                try:
                    ok = await _try_single_instance(
                        st, sf, real_voice_name, prompt_wav, prompt_text,
                        registered_spk_id, u, f"重合成-第{page_num}页段{i+1}",
                        timeout=180, speed=spd, instruct_text=instruct,
                    )
                    if ok:
                        break
                except Exception:
                    continue
            if not ok:
                raise RuntimeError(f"本地 CosyVoice 第 {page_num} 页段 {i+1} 重合成失败")
            seg_files.append(sf)
        if len(seg_files) == 1:
            shutil.copy2(seg_files[0], new_aud)
        else:
            seg_timings = [(st, get_audio_duration(sf)) for st, sf in zip(segs, seg_files)]
            lf = os.path.join(work_dir, f"cv_list_{page_num}.txt")
            with open(lf, "w", encoding="utf-8") as f:
                for sf in seg_files:
                    f.write(f"file '{os.path.abspath(sf).replace(os.sep, '/')}'\n")
            subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", lf, new_aud], check=True)

    shutil.copy2(new_aud, aud_path)
    cleanup_folder(work_dir)

    slide["notes_tts"] = text_clean
    slide["duration"] = round(get_audio_duration(aud_path), 2)
    slide["segment_timings"] = seg_timings

    # 单页重合成后立即自动复检该页发音
    try:
        import audio_reviewer
        slide["audit"] = await asyncio.to_thread(
            audio_reviewer.audit_slide_audio,
            aud_path, slide.get("notes_display", ""), text_clean, None
        )
    except Exception as e:
        slide["audit"] = {"status": "unchecked", "summary": f"复检暂不可用: {e}", "asr_text": "", "issues": [], "suggested_tts_text": ""}

    save_review_state(session_id, state)
    return slide


def regenerate_single_slide_audio(session_id: str, page_num: int, new_tts_text: str,
                                  tts_speed=None, tts_style=None, tts_style_custom=None) -> dict:
    return asyncio.run(_regen_single_slide_async(session_id, page_num, new_tts_text, tts_speed, tts_style, tts_style_custom))


async def _regen_single_segment_async(session_id: str, page_num: int, seg_idx: int, new_seg_text: str) -> dict:
    """仅重新合成该页中的单个分段（3-6秒），并用 ffmpeg concat -c copy 秒级重拼整页音频。"""
    state = load_review_state(session_id)
    if not state:
        raise FileNotFoundError(f"未找到审听会话: {session_id}")
    slide = next((s for s in state.get("slides", []) if int(s["page_num"]) == int(page_num)), None)
    if not slide:
        raise ValueError(f"页码不存在: {page_num}")
    segs = slide.get("segments") or []
    target_seg = next((sg for sg in segs if int(sg["seg_idx"]) == int(seg_idx)), None)
    if not target_seg:
        raise ValueError(f"该页未留存分段 {seg_idx}，请使用整页重合成")

    text_clean = _clean_slide_notes(new_seg_text or "")
    if not text_clean:
        raise ValueError("该段朗读稿不能为空")

    eff_provider = (state.get("tts_provider") or TTS_PROVIDER).lower()
    spd = max(0.5, min(2.0, float(state.get("tts_speed", 1.0) or 1.0)))
    instruct = resolve_tts_instruct(state.get("tts_style", "default"), state.get("tts_style_custom", ""))
    vc = state.get("voice_config") or {}
    real_voice_name = vc.get("voice_name", "中文女")
    prompt_wav = vc.get("prompt_wav")
    prompt_text = vc.get("prompt_text", "")
    registered_spk_id = vc.get("registered_speaker_id")

    seg_aud_path = target_seg["audio"]
    work_dir = os.path.join(REVIEW_DIR, session_id, "_regen_seg_tmp")
    os.makedirs(work_dir, exist_ok=True)
    new_seg_wav = os.path.join(work_dir, f"p{page_num}_s{seg_idx}.wav")

    is_neural = isinstance(real_voice_name, str) and "Neural" in real_voice_name
    if is_neural:
        ok = await _generate_edge(text_clean, new_seg_wav, real_voice_name, speed=spd)
        if not ok:
            raise RuntimeError("Edge TTS 分段重合成失败")
    elif eff_provider == "dashscope":
        voice_id = registered_spk_id or real_voice_name
        if registered_spk_id and registered_spk_id.startswith("u"):
            import db
            mapped = db.get_dashscope_voice_id(registered_spk_id)
            if mapped:
                voice_id = mapped
        ok = await _generate_dashscope(text_clean, new_seg_wav, voice_id, speed=spd, instruct_text=instruct)
        if not ok:
            raise RuntimeError("云端百炼分段重合成失败")
    else:
        urls = await _discover_cosyvoice_instances()
        if not urls:
            raise RuntimeError("未发现可用本地 CosyVoice 实例")
        ok = False
        for u in urls:
            try:
                ok = await _try_single_instance(
                    text_clean, new_seg_wav, real_voice_name, prompt_wav, prompt_text,
                    registered_spk_id, u, f"单段重合成-P{page_num}S{seg_idx+1}",
                    timeout=180, speed=spd, instruct_text=instruct,
                )
                if ok:
                    break
            except Exception:
                continue
        if not ok:
            raise RuntimeError(f"本地 CosyVoice P{page_num} 段 {seg_idx+1} 重合成失败")

    shutil.copy2(new_seg_wav, seg_aud_path)
    target_seg["text_tts"] = text_clean
    target_seg["duration"] = round(get_audio_duration(seg_aud_path), 2)

    # 重新拼接整页 WAV（<0.1s）
    segs_sorted = sorted(segs, key=lambda x: int(x["seg_idx"]))
    page_aud = slide["audio"]
    if len(segs_sorted) == 1:
        shutil.copy2(segs_sorted[0]["audio"], page_aud)
    else:
        lf = os.path.join(work_dir, f"concat_p{page_num}.txt")
        with open(lf, "w", encoding="utf-8") as f:
            for sg in segs_sorted:
                f.write(f"file '{os.path.abspath(sg['audio']).replace(os.sep, '/')}'\n")
        subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", lf, page_aud], check=True)
    cleanup_folder(work_dir)

    slide["notes_tts"] = "".join(sg.get("text_tts", "") for sg in segs_sorted)
    slide["duration"] = round(get_audio_duration(page_aud), 2)
    slide["segment_timings"] = [(sg.get("text_display") or sg.get("text_tts") or "", float(sg.get("duration") or 0)) for sg in segs_sorted]

    try:
        import audio_reviewer
        slide["audit"] = await asyncio.to_thread(
            audio_reviewer.audit_slide_audio,
            page_aud, slide.get("notes_display", ""), slide["notes_tts"], None
        )
    except Exception as e:
        slide["audit"] = {"status": "unchecked", "summary": f"复检暂不可用: {e}", "asr_text": "", "issues": [], "suggested_tts_text": ""}

    save_review_state(session_id, state)
    return slide


def regenerate_single_segment_audio(session_id: str, page_num: int, seg_idx: int, new_seg_text: str) -> dict:
    return asyncio.run(_regen_single_segment_async(session_id, page_num, seg_idx, new_seg_text))


async def resume_from_review_async(session_id: str) -> bool:
    """复用审听通过的图片与音频，跳过 TTS，直接完成数字人生成、渲染、硬字幕、合并与留档。"""
    state = load_review_state(session_id)
    if not state:
        update_progress(session_id, "error", done=True, success=False, detail="未找到审听任务状态")
        return False

    output_video_path = state["output_video_path"]
    video_mode = state.get("video_mode", "studio")
    studio_bg = state.get("studio_bg", "tech")
    enable_subtitles = bool(state.get("enable_subtitles", False))
    slide_pause = float(state.get("slide_pause", 0.8) or 0.0)
    transition = normalize_transition(state.get("transition", "fade"))
    dh_pages = state.get("dh_pages") or []
    digital_human_photo = state.get("digital_human_photo")
    pose_assignments = state.get("pose_assignments")
    pip_layout = state.get("pip_layout")
    dh_engine = state.get("dh_engine")
    dh_expressiveness = state.get("dh_expressiveness")

    temp_dir = os.path.join(os.path.dirname(output_video_path), f"temp_resume_{session_id}")
    vid_dir = os.path.join(temp_dir, "videos")
    os.makedirs(vid_dir, exist_ok=True)

    slides_data = []
    for s in state.get("slides", []):
        pnum = int(s["page_num"])
        slides_data.append({
            "img": s["image"],
            "aud": s["audio"],
            "vid": os.path.join(vid_dir, f"seg_{pnum}.mp4"),
            "notes": s.get("notes_tts") or "",
            "notes_display": s.get("notes_display") or "",
            "segment_timings": s.get("segment_timings"),
        })
    total_slides = len(slides_data)

    # ── 阶段 3+4 (仅 presenter 模式)：数字人生成 + 视频抠图（HeyGen 默认 3 路并发 + 失败页回收） ──
    dh_results = {}
    if video_mode == "presenter" and dh_pages and digital_human_photo:
        try:
            dh_audio_files = {}
            for page_num in dh_pages:
                page_idx = int(page_num) - 1
                if 0 <= page_idx < len(slides_data) and os.path.exists(slides_data[page_idx]["aud"]):
                    dh_audio_files[int(page_num)] = slides_data[page_idx]["aud"]
            if dh_audio_files:
                dh_results = _run_dh_pages_concurrent(
                    session_id=session_id,
                    dh_audio_files=dh_audio_files,
                    digital_human_photo=digital_human_photo,
                    temp_dir=temp_dir,
                    pose_assignments=pose_assignments,
                    dh_engine=dh_engine,
                    dh_expressiveness=dh_expressiveness,
                )
        except Exception as e:
            print(f"[WARN] [Resume] 数字人阶段异常: {e}")

    # ── 阶段 5：视频渲染 ──
    render_done = 0
    render_sem = asyncio.Semaphore(MAX_RENDER_CONCURRENT)

    async def do_render(idx, d):
        nonlocal render_done
        async with render_sem:
            if not os.path.exists(d["aud"]):
                return None
            is_circle_layout = (pip_layout or {}).get("style") == "circle"
            dh_base_mode = "default" if is_circle_layout else "studio"
            sub_layout_style = "default"
            next_img = slides_data[idx + 1]["img"] if (idx + 1) < len(slides_data) else None
            if video_mode == "presenter" and idx in dh_results:
                sub_layout_style = "circle" if is_circle_layout else "studio"
                try:
                    from digital_human import composite_pip
                    base_vid = d["vid"].replace(".mp4", "_base.mp4")
                    await render_slide_video(d["img"], d["aud"], base_vid,
                                             video_mode=dh_base_mode, studio_bg=studio_bg,
                                             slide_pause=slide_pause,
                                             transition=transition, next_img_path=next_img)
                    if os.path.exists(base_vid):
                        composite_pip(
                            ppt_image=None,
                            avatar_video=dh_results[idx].get("video_path", ""),
                            alpha_matte=dh_results[idx].get("matte_path", ""),
                            audio_path=d["aud"],
                            output_path=d["vid"],
                            layout=pip_layout,
                            base_video=base_vid,
                            slide_pause=slide_pause,
                        )
                        if os.path.exists(base_vid):
                            os.remove(base_vid)
                        result = d["vid"] if os.path.exists(d["vid"]) else None
                    else:
                        result = None
                except Exception as e:
                    print(f"[WARN] [Resume] 第{idx+1}页数字人合成失败: {e}")
                    result = await render_slide_video(d["img"], d["aud"], d["vid"],
                                                      video_mode=dh_base_mode, studio_bg=studio_bg,
                                                      slide_pause=slide_pause,
                                                      transition=transition, next_img_path=next_img)
            elif video_mode == "presenter" and dh_pages and (idx + 1) in dh_pages:
                sub_layout_style = "studio" if dh_base_mode == "studio" else "default"
                result = await render_slide_video(d["img"], d["aud"], d["vid"],
                                                  video_mode=dh_base_mode, studio_bg=studio_bg,
                                                  slide_pause=slide_pause,
                                                  transition=transition, next_img_path=next_img)
            elif video_mode == "presenter":
                sub_layout_style = "default"
                result = await render_slide_video(d["img"], d["aud"], d["vid"],
                                                  video_mode="default", slide_pause=slide_pause,
                                                  transition=transition, next_img_path=next_img)
            else:
                sub_layout_style = "studio" if video_mode == "studio" else "default"
                result = await render_slide_video(d["img"], d["aud"], d["vid"],
                                                  video_mode=video_mode, studio_bg=studio_bg,
                                                  slide_pause=slide_pause,
                                                  transition=transition, next_img_path=next_img)

            if result and enable_subtitles and d.get("notes_display"):
                await asyncio.to_thread(
                    _apply_hard_subtitles,
                    result, d["aud"], d["notes_display"], temp_dir, f"p{idx+1}",
                    sub_layout_style,
                    (pip_layout or {}).get("circle_position", "bottom_right"),
                    d.get("segment_timings"),
                )

            render_done += 1
            update_progress(session_id, "render", render_done, total_slides,
                            f"已渲染 {render_done}/{total_slides} 页视频")
            return result

    update_progress(session_id, "render", 0, total_slides, "正在渲染视频片段...")
    valid_vids = [v for v in await asyncio.gather(*[do_render(i, d) for i, d in enumerate(slides_data)]) if v]
    if not valid_vids:
        update_progress(session_id, "error", done=True, success=False, detail="视频渲染失败")
        cleanup_folder(temp_dir)
        return False

    update_progress(session_id, "merge", 0, 1, "正在合并视频片段为最终文件...")
    list_path = os.path.join(temp_dir, "list.txt")
    with open(list_path, "w", encoding="utf-8") as f:
        for v in valid_vids:
            f.write(f"file '{os.path.abspath(v).replace(os.sep, '/')}'\n")
    subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "concat", "-safe", "0", "-i", list_path, "-c", "copy", "-movflags", "+faststart", output_video_path])

    try:
        _save_recompose_manifest(session_id, output_video_path, slides_data,
                                 dh_results or {}, dh_pages, video_mode, pip_layout,
                                 studio_bg=studio_bg, enable_subtitles=enable_subtitles,
                                 slide_pause=slide_pause, transition=transition)
    except Exception as e:
        print(f"[WARN] [Resume] 重合成素材保存失败: {e}")

    cleanup_folder(temp_dir)
    state["status"] = "completed"
    save_review_state(session_id, state)
    print(f"[OK] [Resume] 审听确认后成片完成: {output_video_path}")
    update_progress(session_id, "done", 1, 1, "视频生成完成！", done=True, success=True)
    return True


def run_resume_review(session_id: str) -> bool:
    update_progress(session_id, "init", 0, 0, "已确认语音，正在启动后续合成...")
    try:
        return bool(asyncio.run(resume_from_review_async(session_id)))
    except Exception as e:
        print(f"[ERROR] [Resume] 失败: {e}")
        update_progress(session_id, "error", done=True, success=False, detail=f"系统错误: {e}")
        return False