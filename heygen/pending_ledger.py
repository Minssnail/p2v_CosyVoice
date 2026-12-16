# -*- coding: utf-8 -*-
"""
PendingLedger — 已提交但未取回的云端任务台账
================================================

解决一类真实发生过的损失：视频**已提交到 HeyGen 并开始扣费**，但本地在
轮询/下载阶段因网络中断失败，任务被判失败 —— 钱花了，产物没拿到，而
video_id 随着异常一起丢了，之后再也找不回来。

（2026-09-04 实测：video_id=44bff1216a... 已在云端 completed，本地却因
 SSL 中断放弃，损失 $0.32。后来靠人工翻日志才找回。）

做法：create_video 一拿到 video_id 就立刻落盘登记；全流程成功后销账。
留在台账里的就是"钱已付、货未取"的孤儿任务，可随时凭 video_id 回云端取回。

台账是**账本不是缓存**：宁可多留一条冗余记录，也不能丢一条已扣费的任务。
"""

import os
import json
import time
import threading


class PendingLedger:
    """线程安全的孤儿任务台账，落盘为单个 JSON。"""

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self._data: dict = self._load()
        if self._data:
            print(f"[HeyGen-Pending] 📋 发现 {len(self._data)} 条未取回的云端任务"
                  f"（已扣费但产物未落地），可通过 /api/recover 取回")

    # ── 持久化 ──

    def _load(self) -> dict:
        if not os.path.isfile(self.path):
            return {}
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            print(f"[HeyGen-Pending] ⚠️ 台账读取失败({e})，按空台账处理")
            return {}

    def _save(self):
        tmp = self.path + ".tmp"
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self._data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    # ── 记账 ──

    def add(self, video_id: str, **context):
        """
        提交成功后立刻登记。context 需带足重建产物所需的信息：
        task_id / out_dir / matte_mode / output_format / purpose / engine 等。
        """
        record = {
            "video_id": video_id,
            "submitted_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "submitted_ts": time.time(),
            **context,
        }
        with self._lock:
            self._data[video_id] = record
            self._save()
        print(f"[HeyGen-Pending] 📝 已登记待取回任务: {video_id} "
              f"(purpose={context.get('purpose')})")

    def resolve(self, video_id: str):
        """产物已成功落地，销账。"""
        with self._lock:
            if video_id in self._data:
                del self._data[video_id]
                self._save()
                print(f"[HeyGen-Pending] ✅ 任务已取回并销账: {video_id}")

    def mark_failed(self, video_id: str, reason: str):
        """取回失败，保留记录并记下原因，便于人工排查。"""
        with self._lock:
            if video_id in self._data:
                self._data[video_id]["last_error"] = str(reason)[:300]
                self._data[video_id]["last_try_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
                self._save()

    # ── 查询 ──

    def reload(self):
        """
        从磁盘重新载入台账。

        台账是"钱已付、货未取"的账本，宁可多读一次也不能漏。进程启动后如果
        只信内存副本，以下情况会漏掉已扣费的任务：另一个服务实例写入的记录、
        运维手工补录的记录、以及同一文件被外部工具修复过的情况。
        取回操作频率极低，这点 I/O 完全值得。
        """
        with self._lock:
            self._data = self._load()

    def list_pending(self, purpose_prefix: str = "") -> list[dict]:
        """列出待取回任务；给了前缀就只返回 purpose 匹配的那些。"""
        with self._lock:
            items = list(self._data.values())
        if purpose_prefix:
            items = [r for r in items
                     if str(r.get("purpose", "")).startswith(purpose_prefix)]
        return sorted(items, key=lambda r: r.get("submitted_ts", 0))

    def count(self) -> int:
        with self._lock:
            return len(self._data)
