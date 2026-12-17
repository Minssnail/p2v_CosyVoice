# -*- coding: utf-8 -*-
"""
CreditGuard — 成本护栏
========================

两套独立的闸门，按 plan_tier 切换：

  免费版 (free)：
    - 本地配额账本（heygen_quota.json），因为免费版没有可靠的"剩余条数"查询接口
    - 单条时长上限 (max_video_seconds)
    - 强制 purpose 字段留痕，防止调试把配额刷光

  付费版 (creator/pro/business)：
    - 实时查询 provider.get_balance()
    - 按引擎预估本次消耗，低于阈值告警，低于硬线直接拒绝

两套逻辑共用同一个 check() 入口，调用方（heygen_dh_service.py）不需要关心当前是哪种套餐。
"""

import os
import json
import time
import threading

from .provider_base import HeyGenError

# credits / 分钟（来自 heygen_avatar_quotas.md）
CREDIT_RATE_PER_MIN = {
    "avatar_iii": 3,
    "avatar_iv": 20,
    "avatar_v": 20,
    "heygen-avatar-6-turbo": 20,
}

# API 钱包账号按 USD/秒 计费，与网页版包月的 credits/分钟 是两套完全不同的
# 单位，不能混用——混用会让估算值差一个数量级。
#
# ⚠️ 此表须与 heygen/pose_map.py 的 ENGINES 保持一致（前端标价读那份，
# 这里做扣费预估与余额熔断，两边不一致会导致"标价 A、按 B 拦截"）。
# 数值来源：钱包余额实测（2026-09-05 / 2026-12-17），详见 pose_map.ENGINES 的注释。
USD_RATE_PER_SEC = {
    "avatar_iii": 0.0167,            # 实测 $0.33/19.8s
    "avatar_iv": 0.0371,             # 实测 $0.75/20.2s
    "avatar_v": 0.0371,              # 未实测，按与 IV 同价估算
    "heygen-avatar-6-turbo": 0.0500, # 实测 $0.10/2.0s (1080p)
}


def estimate_credits(duration_seconds: float, engine: str) -> float:
    """网页版包月账号：按 credits/分钟 估算。"""
    rate = CREDIT_RATE_PER_MIN.get(engine, CREDIT_RATE_PER_MIN["avatar_iv"])
    return round(duration_seconds / 60.0 * rate, 3)


def estimate_usd(duration_seconds: float, engine: str) -> float:
    """API 钱包账号：按 USD/秒 估算。"""
    rate = USD_RATE_PER_SEC.get(engine, USD_RATE_PER_SEC["avatar_iv"])
    return round(duration_seconds * rate, 4)


def estimate_cost(duration_seconds: float, engine: str, unit: str) -> float:
    """按余额币种自动选用对应的计价方式。"""
    return (estimate_usd(duration_seconds, engine) if unit == "usd"
            else estimate_credits(duration_seconds, engine))


class _QuotaLedger:
    """免费版配额账本，落盘为单个 JSON，原子写。"""

    def __init__(self, path: str, *, videos_limit: int):
        self.path = path
        self.videos_limit = videos_limit
        self._lock = threading.Lock()
        self._data = self._load()

    def _current_period(self) -> str:
        return time.strftime("%Y-%m")

    def _load(self) -> dict:
        period = self._current_period()
        default = {"plan_tier": "free", "period": period,
                   "videos_used": 0, "videos_limit": self.videos_limit,
                   "seconds_used": 0.0, "history": []}
        if not os.path.isfile(self.path):
            return default
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError):
            return default
        if data.get("period") != period:
            print(f"[HeyGen-Credit] 🗓️ 免费版配额周期滚动: {data.get('period')} → {period}")
            return default
        data.setdefault("videos_limit", self.videos_limit)
        data.setdefault("history", [])
        return data

    def _save(self):
        tmp = self.path + ".tmp"
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self._data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    def snapshot(self) -> dict:
        with self._lock:
            return dict(self._data)

    def check_available(self) -> None:
        with self._lock:
            used, limit = self._data["videos_used"], self._data["videos_limit"]
        if used >= limit:
            raise HeyGenError(
                f"免费版本月配额已用尽 ({used}/{limit})，请切换 provider=mock 继续联调，"
                f"或升级套餐",
                status=402, code="free_quota_exhausted",
                detail={"videos_used": used, "videos_limit": limit},
            )

    def record(self, *, video_id: str, seconds: float, purpose: str):
        with self._lock:
            self._data["videos_used"] += 1
            self._data["seconds_used"] += seconds
            self._data["history"].append({
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "video_id": video_id, "seconds": round(seconds, 2),
                "purpose": purpose,
            })
            self._save()
            used, limit = self._data["videos_used"], self._data["videos_limit"]
        print(f"[HeyGen-Credit] 📒 免费版配额记账: {used}/{limit} 条 "
              f"(本次 {seconds:.1f}s, 用途: {purpose})")


class CreditGuard:
    """
    调用方式：
        estimate = guard.check(duration_seconds, engine, purpose=purpose)
        ... 生成成功后 ...
        guard.record(video_id=video_id, duration_seconds=duration_seconds,
                     engine=engine, purpose=purpose)
    """

    def __init__(self, config: dict, provider=None):
        self.cfg = config
        self.provider = provider
        self.plan_tier = config.get("plan_tier", "free")
        self.is_free = self.plan_tier == "free"

        if self.is_free:
            self.max_video_seconds = float(config.get("max_video_seconds", 55))
            self.require_purpose = bool(config.get("require_purpose", True))
            self.ledger = _QuotaLedger(
                config.get("quota_ledger_path", "heygen_quota.json"),
                videos_limit=int(config.get("free_video_limit", 3)),
            )
        else:
            self.warn_threshold = float(config.get("credit_warn_threshold", 50))
            self.hard_stop = float(config.get("credit_hard_stop", 5))
            self.ledger = None

    # ── 前置检查（生成前调用） ──

    def check(self, duration_seconds: float, engine: str, *,
              purpose: str = "") -> dict:
        """
        Returns:
            {"plan_tier", "credits_estimated"|None, "watermarked": bool}

        Raises:
            HeyGenError(400) 参数问题（时长超限 / 缺 purpose），不消耗配额
            HeyGenError(402) 配额/余额不足
        """
        if self.is_free:
            return self._check_free(duration_seconds, purpose)
        return self._check_paid(duration_seconds, engine)

    def _check_free(self, duration_seconds: float, purpose: str) -> dict:
        if self.require_purpose and not (purpose or "").strip():
            raise HeyGenError(
                "免费版模式下 purpose 字段必填（用于配额留痕，防止调试刷光配额）",
                status=400, code="missing_purpose",
            )
        if duration_seconds > self.max_video_seconds:
            raise HeyGenError(
                f"音频时长 {duration_seconds:.1f}s 超过免费版单条上限 "
                f"{self.max_video_seconds:.0f}s",
                status=400, code="audio_too_long",
                detail={"duration": duration_seconds, "limit": self.max_video_seconds},
            )
        self.ledger.check_available()
        return {"plan_tier": "free", "credits_estimated": None, "watermarked": True}

    def _check_paid(self, duration_seconds: float, engine: str) -> dict:
        balance = self.provider.get_balance() if self.provider else {}
        unit = balance.get("unit", "credits")
        # 按余额币种选择计价方式：钱包账号是 USD/秒，包月账号是 credits/分钟
        estimated = estimate_cost(duration_seconds, engine, unit)
        remaining = balance.get("remaining")

        if remaining is not None:
            if remaining < self.hard_stop or remaining < estimated:
                raise HeyGenError(
                    f"余额不足: 剩余 {remaining} {unit}，"
                    f"预估消耗 {estimated} {unit}，硬线 {self.hard_stop}",
                    status=402, code="credits_exhausted",
                    detail={"remaining": remaining, "required": estimated,
                            "unit": unit},
                )
            if remaining < self.warn_threshold:
                print(f"[HeyGen-Credit] ⚠️ 余额告警: 剩余 {remaining} "
                      f"{unit} < 阈值 {self.warn_threshold}")

        print(f"[HeyGen-Credit] 💰 预估消耗 {estimated} {unit}"
              f"（{engine}, {duration_seconds:.1f}s），余额 {remaining} {unit}")
        return {"plan_tier": self.plan_tier, "credits_estimated": estimated,
                "credits_unit": unit, "watermarked": False}

    # ── 记账（生成成功后调用） ──

    def record(self, *, video_id: str, duration_seconds: float,
              engine: str, purpose: str = ""):
        if self.is_free:
            self.ledger.record(video_id=video_id, seconds=duration_seconds,
                               purpose=purpose)

    def status(self) -> dict:
        if self.is_free:
            snap = self.ledger.snapshot()
            return {
                "plan_tier": "free",
                "free_quota": {"used": snap["videos_used"],
                              "limit": snap["videos_limit"],
                              "max_seconds": self.max_video_seconds},
            }
        balance = self.provider.get_balance() if self.provider else {}
        return {"plan_tier": self.plan_tier,
                "credits_remaining": balance.get("remaining"),
                "credits_unit": balance.get("unit", "credits")}
