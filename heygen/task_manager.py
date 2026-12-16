# -*- coding: utf-8 -*-
"""
TaskManager — 并发闸门 + 任务状态机
=====================================

支撑 /api/generate_async + /api/task/<id>，也被 /api/generate（同步）复用：
同步端点内部把工作提交给同一个线程池，再 future.result(timeout) 阻塞等待，
这样并发闸门（max_concurrent）对同步/异步两条路径统一生效。

状态机: queued → uploading → submitted → polling_cloud → downloading
                → transcoding → completed | failed
"""

import time
import uuid
import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout

from .provider_base import HeyGenError

_STAGES = ("queued", "uploading", "submitted", "polling_cloud",
           "downloading", "transcoding", "completed", "failed")


class TaskManager:
    def __init__(self, max_concurrent: int = 1):
        self.max_concurrent = max(1, int(max_concurrent))
        self._pool = ThreadPoolExecutor(max_workers=self.max_concurrent,
                                        thread_name_prefix="heygen-dh")
        self._lock = threading.Lock()
        self._tasks: dict[str, dict] = {}
        self._futures: dict[str, object] = {}
        print(f"[HeyGen-Task] ⚙️ TaskManager 就绪 | max_concurrent={self.max_concurrent}")

    # ── 提交 ──

    def submit(self, fn, *args, task_id: str | None = None, **kwargs) -> str:
        """
        提交一个任务到线程池，立即返回 task_id。fn 需接受 (task_id, update, *args, **kwargs)，
        其中 update(stage, **extra) 由任务体在执行过程中调用，用于刷新状态。
        """
        task_id = task_id or uuid.uuid4().hex[:12]
        with self._lock:
            self._tasks[task_id] = {
                "task_id": task_id, "status": "queued", "stage": "queued",
                "progress": 0.0, "created_at": time.time(),
                "result": None, "error": None,
            }

        def _update(stage: str, **extra):
            with self._lock:
                if task_id in self._tasks:
                    self._tasks[task_id].update(stage=stage, status=stage, **extra)

        def _run():
            try:
                result = fn(task_id, _update, *args, **kwargs)
                with self._lock:
                    self._tasks[task_id].update(
                        status="completed", stage="completed",
                        progress=1.0, result=result,
                        finished_at=time.time(),
                    )
                return result
            except HeyGenError as e:
                with self._lock:
                    self._tasks[task_id].update(
                        status="failed", stage="failed",
                        error=e.to_dict(), error_status=e.status,
                        finished_at=time.time(),
                    )
                raise
            except Exception as e:
                with self._lock:
                    self._tasks[task_id].update(
                        status="failed", stage="failed",
                        error={"error": "internal_error", "message": str(e)},
                        error_status=500, finished_at=time.time(),
                    )
                raise

        future = self._pool.submit(_run)
        with self._lock:
            self._futures[task_id] = future
        return task_id

    # ── 查询 ──

    def get(self, task_id: str) -> dict | None:
        with self._lock:
            task = self._tasks.get(task_id)
            return dict(task) if task else None

    def wait(self, task_id: str, timeout: float) -> dict:
        """
        阻塞等待任务结束（供同步端点 /api/generate 内部复用）。

        Raises:
            HeyGenError: 任务失败时，透传原始错误；超时则抛 504
        """
        with self._lock:
            future = self._futures.get(task_id)
        if future is None:
            raise HeyGenError(f"未知 task_id: {task_id}", status=404, code="task_not_found")

        try:
            future.result(timeout=timeout)
        except FutureTimeout:
            raise HeyGenError(f"任务超时 (>{timeout}s): {task_id}",
                              status=504, code="task_timeout")
        except HeyGenError:
            raise
        except Exception as e:
            raise HeyGenError(f"任务执行失败: {e}", status=502, code="task_failed")

        return self.get(task_id)

    def active_count(self) -> int:
        with self._lock:
            return sum(1 for t in self._tasks.values()
                       if t["status"] not in ("completed", "failed"))

    def shutdown(self):
        self._pool.shutdown(wait=False, cancel_futures=True)
