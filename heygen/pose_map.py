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

# 支持动作提示的引擎
_MOTION_CAPABLE = {"avatar_iv"}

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
        "desc": "性价比最高，口型同步稳定",
        "note": "不支持姿态动作（选了也不生效）",
    },
    "avatar_iv": {
        "label": "Avatar IV",
        "usd_per_sec": 0.0371,
        "price_display": "$0.04",
        "price_verified": True,
        "motion": True,           # 支持 motionPrompt + expressiveness
        "desc": "支持姿态动作与表情，画面更生动",
        "note": "姿态选择在此模型下才真正生效",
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
        "desc": "最高保真，由参考视频驱动动作",
        "note": "需形象所在分组有可用参考视频",
        "selectable": False,      # 不在前端选择器中展示
    },
}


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


def motion_prompt(pose: str, engine: str, text_prompt: str = "") -> str | None:
    """
    生成 motionPrompt。引擎不支持时返回 None（由调用方决定是否打日志）。

    Args:
        pose:        6 种预设之一
        engine:      avatar_iii | avatar_iv | avatar_v
        text_prompt: 上游透传的自由文本，追加在姿态提示之后
    """
    if engine not in _MOTION_CAPABLE:
        return None
    parts = [MOTION_PROMPTS.get(normalize(pose), MOTION_PROMPTS[DEFAULT_POSE])]
    if text_prompt:
        parts.append(text_prompt.strip())
    return ", ".join(p for p in parts if p)


def describe(engine: str) -> dict:
    """/api/poses 用：列出姿态及其在当前引擎下是否真正生效。"""
    effective = engine in _MOTION_CAPABLE
    return {
        pose: {
            **meta,
            "motion_prompt": MOTION_PROMPTS[pose],
            "effective": effective,
        }
        for pose, meta in POSE_PRESETS.items()
    }
