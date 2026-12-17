# -*- coding: utf-8 -*-
"""
姿态映射 — POSE_PRESETS → HeyGen motionPrompt
==============================================

复用 digital_human.py 里现有的 6 种姿态语义，映射成 HeyGen 的自然语言动作提示。

⚠️ motionPrompt / expressiveness **仅 Avatar IV 支持**：
   Avatar III 传入会被云端拒绝，因此本模块在 avatar_iii 下主动返回 None，
   这是 Avatar III 换取 6.7 倍性价比的代价。
"""

# 与 digital_human.py::POSE_PRESETS 保持同名同序
POSE_PRESETS = {
    "neutral":    {"desc": "中性站姿", "emoji": "🧍", "use_for": "一般内容"},
    "presenting": {"desc": "展示姿态", "emoji": "👉", "use_for": "介绍新概念"},
    "explaining": {"desc": "讲解姿态", "emoji": "🤲", "use_for": "详细解释"},
    "thinking":   {"desc": "思考姿态", "emoji": "🤔", "use_for": "分析讨论"},
    "pointing":   {"desc": "指示姿态", "emoji": "📌", "use_for": "强调要点"},
    "greeting":   {"desc": "迎宾姿态", "emoji": "👋", "use_for": "开场/结束"},
}

MOTION_PROMPTS = {
    "neutral":    "standing naturally, relaxed shoulders, minimal hand movement",
    "presenting": "open palm gesture toward the side, presenting a concept",
    "explaining": "both hands open and moving gently while explaining",
    "thinking":   "slight head tilt, thoughtful expression, hand near chin",
    "pointing":   "raising index finger to emphasize a key point",
    "greeting":   "friendly waving gesture, welcoming smile",
}

# Avatar 6 / 6 Turbo 专属导演级提示词（面向右侧画中画微课讲师场景）：
# 1. 加入时间节奏过渡（避免挥手/指点/思考等瞬时动作贯穿整段）；
# 2. 加入画中画空间约束（面向镜头、双手控制在胸腹画框内不出画、示意方向朝向左侧大屏）。
_V6_BASE_GUARD = (
    "facing the camera with steady eye contact, calm professional lecturer posture, "
    "keep hands comfortably within the chest-to-waist frame without leaving the edges, "
    "smooth natural pacing with no repetitive loops"
)

MOTION_PROMPTS_V6 = {
    "neutral": (
        f"{_V6_BASE_GUARD}; relaxed shoulders, subtle natural head nods on key phrases, "
        "minimal hand movement"
    ),
    "presenting": (
        f"{_V6_BASE_GUARD}; warm confident delivery, occasionally making a gentle open-palm "
        "gesture slightly toward the viewer's left as if introducing content on a slide, "
        "then naturally relaxing the hands back"
    ),
    "explaining": (
        f"{_V6_BASE_GUARD}; engaging teaching demeanor, fluid conversational hand gestures "
        "around chest height synchronized with speech rhythm and emphasis, subtle warm smiles"
    ),
    "thinking": (
        f"{_V6_BASE_GUARD}; brief thoughtful slight head tilt and reflective expression when "
        "posing a question or analyzing, then returning smoothly to composed explanation "
        "without holding a frozen hand-on-chin pose"
    ),
    "pointing": (
        f"{_V6_BASE_GUARD}; poised authoritative tone, briefly raising an index finger or "
        "making a crisp emphasizing gesture on key points, then lowering the hand naturally "
        "between phrases"
    ),
    "greeting": (
        f"{_V6_BASE_GUARD}; begins with a warm welcoming smile and a brief friendly wave "
        "for the first one to two seconds, then smoothly lowers the hand into a relaxed, "
        "approachable speaking posture for the rest of the talk"
    ),
}

# 支持动作提示的引擎（Avatar IV 与 Avatar 6 Turbo 均支持 motionPrompt）
_MOTION_CAPABLE = {"avatar_iv", "heygen-avatar-6-turbo"}
_V6_MOTION_ENGINES = {"heygen-avatar-6-turbo", "heygen-avatar-6"}

# 默认姿态，需与前端姿态卡片默认选中项、digital_human.DEFAULT_POSE 一致
DEFAULT_POSE = "presenting"


# ─── 数字人模型（引擎）清单 ─────────────────────────────────
# 前端选择器与后端计价共用这一份定义，避免两处各写一套导致标价与实际不符。
#
# 价格来源：**钱包余额实测**（2026-09-05），非官方文档推算。
# 早期调研文档给的 $0.0216 / $0.05 均偏高（分别高估 30% / 35%），已废弃。
#
#   引擎        样本                        总扣费/总秒数      单价
#   avatar_iii  5.0s + 14.8s = 19.8s        $0.33            $0.0167/秒
#   avatar_iv   14.9s + 5.3s = 20.2s        $0.75            $0.0371/秒
#
# 同引擎两个样本的单次单价高度一致（III: 0.0160/0.0169，IV: 0.0369/0.0377），
# 说明按秒线性计费、无明显最低消费。IV 实际约为 III 的 2.23 倍。
# 余额读数精确到分，短样本的单价误差略大，故以"总扣费/总秒数"汇总为准。
ENGINES = {
    # price_display 与 usd_per_sec 刻意分开：
    #   usd_per_sec  —— 实测精确值，用于扣费预估与余额熔断，不能取整
    #   price_display —— 前端展示用，向上取整到分，读起来干净且不会低报
    "avatar_iii": {
        "label": "Avatar III",
        "usd_per_sec": 0.0167,
        "price_display": "$0.02",
        "price_verified": True,
        "motion": False,          # 不支持 motionPrompt，姿态选择会被丢弃
        "expressiveness": False,
        "default_resolution": "720p",
        "desc": "720p · 性价比最高，口型同步稳定",
        "note": "不支持姿态动作（选了也不生效）",
    },
    "avatar_iv": {
        "label": "Avatar IV",
        "usd_per_sec": 0.0371,
        "price_display": "$0.04",
        "price_verified": True,
        "motion": True,           # 支持 motionPrompt + expressiveness
        "expressiveness": True,
        "default_resolution": "720p",
        "desc": "720p · 支持姿态动作与表情，画面自然",
        "note": "姿态与动作表现力均生效",
    },
    "heygen-avatar-6-turbo": {
        "label": "Avatar 6 Turbo",
        # 2026-12-17 钱包余额实测：2.0s 实扣 $0.1000 → $0.0500/秒
        "usd_per_sec": 0.0500,
        "price_display": "$0.05",
        "price_verified": True,
        "motion": True,           # 支持 motionPrompt（语义驱动动态动作）
        "expressiveness": False,  # 不传四代 expressiveness 字段
        "default_resolution": "1080p",
        "desc": "1080p · 六代高速版，语义驱动自然动作",
        "note": "1080p 高清画质，支持姿态动作",
    },
    # Avatar V 暂不开放给前端选择：它靠参考视频驱动动作，需要形象所在分组里
    # 有可用的 digital_twin 参考，条件不满足时会直接失败；价格又与 IV 相同，
    # 对当前场景没有额外价值。保留定义供后端按需调用。
    "avatar_v": {
        "label": "Avatar V",
        # 未实测；按官方文档 V 与 IV 同价，故沿用 IV 的实测值作为估算
        "usd_per_sec": 0.0371,
        "price_display": "$0.04",
        "price_verified": False,
        "motion": False,          # 走参考视频驱动，不吃 motionPrompt
        "expressiveness": False,
        "default_resolution": "720p",
        "desc": "最高保真，由参考视频驱动动作",
        "note": "需形象所在分组有可用参考视频",
        "selectable": False,      # 不在前端选择器中展示
    },
}


def default_resolution(engine: str, fallback: str = "720p") -> str:
    """按引擎返回默认分辨率（如 Avatar 6 Turbo 自动 1080p，三/四代沿用 720p）。"""
    return (ENGINES.get(engine) or {}).get("default_resolution") or fallback


def engine_options() -> list[dict]:
    """供前端渲染模型选择器；顺序即展示顺序（按价格从低到高）。"""
    return [{"id": k, **v} for k, v in ENGINES.items()
            if v.get("selectable", True)]


def is_valid(pose: str) -> bool:
    return pose in POSE_PRESETS


def normalize(pose: str | None) -> str:
    """未知姿态回退到 DEFAULT_POSE（与 digital_human.py 的容错行为一致）。"""
    if pose and pose in POSE_PRESETS:
        return pose
    if pose:
        print(f"[HeyGen-Pose] ⚠️ 未知姿态 '{pose}'，回退至 '{DEFAULT_POSE}'")
    return DEFAULT_POSE


def _prompts_for_engine(engine: str) -> dict[str, str]:
    return MOTION_PROMPTS_V6 if engine in _V6_MOTION_ENGINES else MOTION_PROMPTS


def motion_prompt(pose: str, engine: str, text_prompt: str = "") -> str | None:
    """
    生成 motionPrompt。引擎不支持时返回 None（由调用方决定是否打日志）。
    Avatar IV 使用简短提示词，Avatar 6 系列自动路由至导演级 MOTION_PROMPTS_V6。

    Args:
        pose:        6 种预设之一
        engine:      avatar_iii | avatar_iv | avatar_v | heygen-avatar-6-turbo
        text_prompt: 上游透传的自由文本，追加在姿态提示之后
    """
    if engine not in _MOTION_CAPABLE:
        return None
    table = _prompts_for_engine(engine)
    parts = [table.get(normalize(pose), table[DEFAULT_POSE])]
    if text_prompt:
        parts.append(text_prompt.strip())
    return ", ".join(p for p in parts if p)


def describe(engine: str) -> dict:
    """/api/poses 用：列出姿态及其在当前引擎下是否真正生效。"""
    effective = engine in _MOTION_CAPABLE
    table = _prompts_for_engine(engine)
    return {
        pose: {
            **meta,
            "motion_prompt": table[pose],
            "effective": effective,
        }
        for pose, meta in POSE_PRESETS.items()
    }
