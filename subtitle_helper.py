# -*- coding: utf-8 -*-
"""
硬字幕生成与烧录模块（ASS + FFmpeg libass）

特点：
1. 直接使用教师原始 PPT 讲稿（保留原数字格式如 "1957年"，不出现 ASR 错别字）；
2. 按标点边界智能分行（单行约 18~24 字，避免 1~2 字孤尾）；
3. 支持按分段精确音频时长（segment_timings）或整页时长做加权字数时间轴对齐；
4. 自动适配演播室（1280x800）、全屏 PPT、圆形头像模式的安全边距，避免遮挡人物或 PPT 核心内容。
"""

import json
import os
import re
import subprocess
from typing import List, Optional, Tuple


# 标点权重：句末停顿更长，逗号次之
_SENTENCE_END = set("。！？；.!?;")
_CLAUSE_BREAK = set("，、：,:")
_IGNORED_CHARS = set(" \t\r\n\"'“”‘’（）()【】[]《》<>—–-~～·…")


def _char_weight(ch: str) -> float:
    if ch in _SENTENCE_END:
        return 2.4
    if ch in _CLAUSE_BREAK:
        return 1.3
    if ch in _IGNORED_CHARS:
        return 0.15
    if "\u4e00" <= ch <= "\u9fff":
        return 1.0
    if ch.isdigit():
        return 0.85
    if ch.isalpha():
        return 0.45
    return 0.5


def _text_weight(s: str) -> float:
    w = sum(_char_weight(c) for c in s)
    return max(w, 1.0)


def _display_len(s: str) -> float:
    """估算视觉宽度（1 个汉字 ≈ 1.0，英文/数字 ≈ 0.55）。"""
    total = 0.0
    for c in s:
        if "\u4e00" <= c <= "\u9fff" or c in "，。！？；：、（）【】《》“”‘’":
            total += 1.0
        else:
            total += 0.55
    return total


def split_subtitle_lines(text: str, max_chars: int = 24) -> List[str]:
    """将一段讲稿按标点自然切分为适合屏幕底部展示的字幕行。"""
    if not text:
        return []
    # 清理多余空白与句末后紧跟的多余逗号（如 "。，"），保留单个空格（如英文词间）
    cleaned = re.sub(r"[\r\n]+", "，", text).strip()
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r"([。！？；.!?;])[，,]+", r"\1", cleaned)
    cleaned = re.sub(r"[，,]{2,}", "，", cleaned).strip("，, ")
    if not cleaned:
        return []

    # 1. 先按句末与子句标点切分成自然短语（避免在邮箱/域名/小数点如 qq.com、3.5 的点号处切开）
    raw_clauses = re.split(r"(?<=[。！？；，、：!?;,:])|(?<=\.)(?![A-Za-z0-9.])", cleaned)
    clauses = [c.strip() for c in raw_clauses if c and c.strip()]

    # 2. 将过长的单句按 max_chars 软拆，将过短的相邻子句合并
    pieces: List[str] = []
    for cl in clauses:
        if _display_len(cl) <= max_chars:
            pieces.append(cl)
        else:
            # 过长无标点句：尽量在空格或等分处切开
            cur = ""
            for ch in cl:
                cur += ch
                if _display_len(cur) >= max_chars:
                    pieces.append(cur.strip())
                    cur = ""
            if cur.strip():
                pieces.append(cur.strip())

    # 3. 合并相邻短子句，使每行尽量饱满但不超过 max_chars
    lines: List[str] = []
    for p in pieces:
        if not lines:
            lines.append(p)
            continue
        prev = lines[-1]
        # 若前一句以强句末结束且已有一定长度，倾向另起一行
        prev_is_sentence_end = prev[-1] in _SENTENCE_END
        combined = prev + p
        if (not prev_is_sentence_end and _display_len(combined) <= max_chars) or (
            _display_len(p) <= 5 and _display_len(combined) <= max_chars + 4
        ):
            lines[-1] = combined
        else:
            lines.append(p)

    # 4. 清理每行末尾多余的逗号/顿号（句号/问号/感叹号保留更自然）
    final_lines = []
    for ln in lines:
        ln = ln.strip().rstrip("，,、")
        if ln:
            final_lines.append(ln)
    return final_lines


def _fmt_ass_time(sec: float) -> str:
    sec = max(0.0, float(sec))
    cs = int(round(sec * 100))
    h = cs // 360000
    cs %= 360000
    m = cs // 6000
    cs %= 6000
    s = cs // 100
    cs %= 100
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _escape_ass_text(s: str) -> str:
    return s.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}").replace("\n", "\\N")


def probe_video_size(video_path: str) -> Tuple[int, int]:
    """用 ffprobe 获取视频分辨率，失败时返回 (1280, 720)。"""
    try:
        cmd = [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height", "-of", "json", video_path,
        ]
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=15)
        streams = json.loads(r.stdout).get("streams") or []
        if streams:
            return int(streams[0]["width"]), int(streams[0]["height"])
    except Exception:
        pass
    return 1280, 720


def build_slide_ass(
    text: str,
    total_duration: float,
    ass_path: str,
    video_w: int = 1280,
    video_h: int = 800,
    segment_timings: Optional[List[Tuple[str, float]]] = None,
    layout_style: str = "studio",
    circle_position: str = "bottom_right",
) -> Optional[str]:
    """
    为单页视频生成 ASS 字幕文件。

    Args:
        text:            该页完整展示讲稿（原始文本，如保留 "1957年"）
        total_duration:  该页音频总时长（秒）
        ass_path:        输出 .ass 路径
        video_w/video_h: 视频分辨率
        segment_timings: 可选，[(seg_display_text, seg_duration), ...] 用于多段音频精准锚定
        layout_style:    'studio' | 'default' | 'circle'
        circle_position: 圆形头像位置，用于在底部有圆圈时加大左右安全边距
    """
    if total_duration <= 0.1:
        return None

    # 计算每行字幕的 (start, end, line_text)
    events: List[Tuple[float, float, str]] = []

    if segment_timings:
        # 使用每段实际音频时长锚定时间窗口，大幅降低长页内的漂移
        seg_total = sum(max(0.0, d) for _, d in segment_timings)
        scale = (total_duration / seg_total) if seg_total > 0.1 else 1.0
        cursor = 0.0
        for seg_txt, seg_dur in segment_timings:
            dur = max(0.0, float(seg_dur)) * scale
            if dur <= 0.05:
                continue
            lines = split_subtitle_lines(seg_txt, max_chars=24)
            if not lines:
                cursor += dur
                continue
            weights = [_text_weight(ln) for ln in lines]
            w_sum = sum(weights) or 1.0
            t = cursor
            for i, (ln, w) in enumerate(zip(lines, weights)):
                dt = dur * (w / w_sum)
                t_end = (cursor + dur) if i == len(lines) - 1 else (t + dt)
                events.append((t, t_end, ln))
                t = t_end
            cursor += dur
    else:
        lines = split_subtitle_lines(text, max_chars=24)
        if not lines:
            return None
        weights = [_text_weight(ln) for ln in lines]
        w_sum = sum(weights) or 1.0
        t = 0.0
        for i, (ln, w) in enumerate(zip(lines, weights)):
            dt = total_duration * (w / w_sum)
            t_end = total_duration if i == len(lines) - 1 else (t + dt)
            events.append((t, t_end, ln))
            t = t_end

    if not events:
        return None

    # 根据分辨率与版式自动计算字号与安全边距
    font_size = max(26, int(round(video_h * 0.045)))  # 800p -> 36, 720p -> 32, 1080p -> 49
    if layout_style == "studio":
        # 演播室大屏框底部位于 y=640（总高 800），下方有 160px 空间，字幕放在底部区域最协调
        margin_v = max(28, int(round(video_h * 0.055)))
        margin_l = max(48, int(round(video_w * 0.05)))
        margin_r = max(48, int(round(video_w * 0.05)))
    elif layout_style == "circle" and circle_position in ("bottom_right", "bottom_left"):
        # 底部角落有圆形头像时，左右留足安全边距，确保字幕居中不与圆圈重叠
        margin_v = max(24, int(round(video_h * 0.04)))
        margin_l = int(round(video_w * 0.19))
        margin_r = int(round(video_w * 0.19))
    else:
        # 标准全屏或顶部圆形头像
        margin_v = max(24, int(round(video_h * 0.042)))
        margin_l = max(48, int(round(video_w * 0.06)))
        margin_r = max(48, int(round(video_w * 0.06)))

    outline = max(1.8, round(font_size * 0.065, 1))
    shadow = max(1.0, round(font_size * 0.035, 1))

    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        f"PlayResX: {video_w}\n"
        f"PlayResY: {video_h}\n"
        "WrapStyle: 2\n"
        "ScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        # 白字 + 深炭黑描边 + 柔和阴影，浅色/深色背景都清晰易读
        f"Style: Default,Microsoft YaHei,{font_size},&H00FFFFFF,&H000000FF,&H001A1A1A,&H80000000,"
        f"-1,0,0,0,100,100,1,0,1,{outline},{shadow},2,{margin_l},{margin_r},{margin_v},1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )

    body_lines = []
    for st, ed, ln in events:
        if ed - st < 0.05:
            continue
        body_lines.append(
            f"Dialogue: 0,{_fmt_ass_time(st)},{_fmt_ass_time(ed)},Default,,0,0,0,,{_escape_ass_text(ln)}"
        )

    if not body_lines:
        return None

    os.makedirs(os.path.dirname(os.path.abspath(ass_path)), exist_ok=True)
    with open(ass_path, "w", encoding="utf-8-sig") as f:
        f.write(header + "\n".join(body_lines) + "\n")
    return ass_path


def _escape_ffmpeg_filter_path(path: str) -> str:
    """将路径转义为 FFmpeg libass 滤镜参数格式（重点处理 Windows 盘符冒号）。"""
    p = os.path.abspath(path).replace("\\", "/")
    p = p.replace(":", "\\:")
    p = p.replace("'", "\\'")
    return p


def burn_ass_subtitles(input_video: str, ass_path: str, output_video: str) -> bool:
    """将 ASS 硬字幕烧录到视频中（音频流直接 copy，优先使用 NVENC 硬件编码）。"""
    if not os.path.isfile(input_video) or not os.path.isfile(ass_path):
        return False

    vf = f"ass='{_escape_ffmpeg_filter_path(ass_path)}'"
    base_cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", input_video,
        "-vf", vf,
        "-c:a", "copy",
        "-pix_fmt", "yuv420p",
    ]

    # 优先 NVENC，失败自动回退 libx264
    for vcodec_args in (
        ["-c:v", "h264_nvenc", "-preset", "p1", "-r", "24"],
        ["-c:v", "libx264", "-preset", "fast", "-crf", "20", "-r", "24"],
    ):
        cmd = base_cmd + vcodec_args + [output_video]
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8")
        if r.returncode == 0 and os.path.isfile(output_video) and os.path.getsize(output_video) > 0:
            return True
    return False
