"""公共网络工具：统一默认 User-Agent 与支持 AIMD / Retry-After 的异步限速器。"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def parse_retry_after(value: str | None) -> float | None:
    """解析 HTTP Retry-After 响应头（支持秒数与 HTTP-date），返回非负秒数或 None。"""
    if not value:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        secs = float(raw)
        return max(0.0, secs) if secs == secs else None
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, delta)
    except (TypeError, ValueError):
        return None


class RateLimiter:
    """令牌桶 + AIMD / Retry-After 自适应冷却限速器。

    基础行为保持完全兼容：`RateLimiter(qps)` + `await limiter.acquire()` 保证
    同一目标请求间隔不低于 `1 / qps` 秒。
    遇到限流（429 / 风控）时调用 `penalize(retry_after=...)` 乘法降速并设置共享冷却截止时间
    `cooldown_until`；恢复正常后调用 `reward()` 加法回升至基础速率。
    """

    def __init__(
        self,
        qps: float,
        *,
        max_interval: float | None = None,
        max_cooldown: float = 120.0,
    ):
        self._base_qps = float(qps) if qps > 0 else 0.0
        self.base_interval = 1.0 / self._base_qps if self._base_qps > 0 else 0.0
        self.interval = self.base_interval
        self._max_interval = (
            float(max_interval)
            if max_interval is not None
            else (max(self.base_interval * 16.0, 30.0) if self.base_interval > 0 else 30.0)
        )
        self._max_cooldown = max(0.0, float(max_cooldown))
        self._lock = asyncio.Lock()
        self._next = 0.0
        self.cooldown_until = 0.0
        self._penalties = 0

    def penalize(self, retry_after: float | None = None) -> float:
        """乘法降速（间隔加倍）并按 Retry-After 或退避时间推进共享冷却窗口。"""
        self._penalties += 1
        if self.interval > 0:
            self.interval = min(self.interval * 2.0, self._max_interval)
        if retry_after is not None:
            wait = max(0.0, min(float(retry_after), self._max_cooldown))
        elif self.interval > 0:
            wait = min(self.interval, self._max_cooldown)
        else:
            wait = min(0.5 * (2 ** (self._penalties - 1)), self._max_cooldown)
        if wait > 0:
            self.cooldown_until = max(self.cooldown_until, time.monotonic() + wait)
        return wait

    def reward(self) -> None:
        """成功响应后加法回升 QPS，逐步恢复到基础间隔。"""
        if self._penalties > 0:
            self._penalties -= 1
        if self.base_interval <= 0 or self.interval <= self.base_interval:
            return
        cur_qps = 1.0 / self.interval
        step = max(0.25, self._base_qps * 0.1)
        new_qps = min(self._base_qps, cur_qps + step)
        self.interval = self.base_interval if new_qps >= self._base_qps else (1.0 / new_qps)

    async def acquire(self) -> None:
        if self.interval <= 0 and self.cooldown_until <= 0:
            return
        async with self._lock:
            now = time.monotonic()
            target = max(self._next, self.cooldown_until)
            wait = target - now
            if wait > 0:
                await asyncio.sleep(wait)
                now = time.monotonic()
            if self.cooldown_until > 0 and now >= self.cooldown_until:
                self.cooldown_until = 0.0
            self._next = now + self.interval


__all__ = ["DEFAULT_UA", "RateLimiter", "parse_retry_after"]
