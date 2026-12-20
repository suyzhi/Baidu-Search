"""验活器抽象基类、熔断器与公共辅助函数。"""

from __future__ import annotations

import math
import re
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

import httpx

from ..core.config import cfg_bool, cfg_float
from ..core.http import RateLimiter, parse_retry_after
from ..core.models import PanType, Resource, Status, VerifyResult
from ..parsing.normalize import safe_urlsplit

# 分享 ID 取 /s/<id> 或 /t/<id> 之后的那一段
_ID_RE = re.compile(r"/(?:s|t)/([A-Za-z0-9_-]+)")


def path_id(url: str) -> str | None:
    """从网盘分享链接里取出分享 ID / code（对畸形 URL 也安全）。"""
    path = safe_urlsplit(url).path
    m = _ID_RE.search(path)
    if m:
        return m.group(1)
    tail = path.strip("/").split("/")[-1] if path.strip("/") else ""
    return tail or None


def decide_status(mapping: dict, value: object, default: str = "unknown") -> str:
    return str(mapping.get(str(value), default))


def format_size_bytes(raw: object) -> str | None:
    """把字节数（或已是人类可读的大小字符串）格式化为可读大小，如 '1.25 GB'。"""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            num = float(text)
        except ValueError:
            return text
    elif isinstance(raw, (int, float)):
        num = float(raw)
    else:
        return None
    if not math.isfinite(num) or num <= 0:
        return None
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if num < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(round(num))} B"
            fmt = f"{num:.2f}" if num < 10 else f"{num:.1f}"
            fmt = fmt.rstrip("0").rstrip(".")
            return f"{fmt} {unit}"
        num /= 1024.0
    return None


@dataclass
class HttpSignal:
    """单次 HTTP 验活响应的健康信号，用于驱动限速器与按网盘熔断器。"""

    status_code: int = 0
    throttled: bool = False       # HTTP 429 / 403
    server_error: bool = False    # HTTP 5xx
    retry_after: float | None = None

    @property
    def circuit_failure(self) -> bool:
        return self.throttled or self.server_error


_http_signals: ContextVar[list[HttpSignal] | None] = ContextVar(
    "_verify_http_signals", default=None
)


@contextmanager
def capture_http_signals() -> Iterator[list[HttpSignal]]:
    """按异步任务隔离收集本次验活过程中产生的 HTTP 限流 / 5xx 信号。"""
    signals: list[HttpSignal] = []
    token = _http_signals.set(signals)
    try:
        yield signals
    finally:
        _http_signals.reset(token)


def observe_http_response(
    resp: httpx.Response,
    limiter: RateLimiter | None = None,
    *,
    throttled_codes: tuple[int, ...] = (429, 403),
) -> HttpSignal:
    """分类 HTTP 响应、联动 RateLimiter AIMD，并将信号上报给当前任务收集器。"""
    code = int(resp.status_code)
    retry_after = parse_retry_after(resp.headers.get("Retry-After"))
    throttled = code in throttled_codes
    server_error = code >= 500
    sig = HttpSignal(
        status_code=code,
        throttled=throttled,
        server_error=server_error,
        retry_after=retry_after,
    )
    if limiter is not None:
        if throttled:
            limiter.penalize(retry_after)
        elif not server_error:
            limiter.reward()
    sink = _http_signals.get()
    if sink is not None:
        sink.append(sig)
    return sig


class ServiceCircuit:
    """轻量进程内单服务熔断器：closed -> open(until) -> half_open。

    * 连续出现 `threshold`（默认 5）次限流/服务端错误（HTTP 429/403/5xx）后熔断，
      按指数阶梯冷却（默认 30s -> 120s -> 300s）。
    * 冷却到期后进入 `half_open`，仅放行 1 条探测请求：
      成功则关闭熔断并重置冷却阶梯；失败则立即重新熔断并升级冷却时间。
    """

    def __init__(
        self,
        *,
        threshold: int = 5,
        cooldowns: tuple[float, ...] = (30.0, 120.0, 300.0),
        clock: Callable[[], float] = time.monotonic,
    ):
        self.threshold = max(1, int(threshold))
        cleaned = tuple(max(0.0, float(c)) for c in cooldowns)
        self.cooldowns: tuple[float, ...] = cleaned or (30.0, 120.0, 300.0)
        self._clock = clock
        self._state: str = "closed"
        self.open_until: float = 0.0
        self.consecutive_failures: int = 0
        self._trip_count: int = 0
        self._probe_in_flight: bool = False

    @property
    def state(self) -> str:
        if self._state == "open" and self._clock() >= self.open_until:
            return "half_open"
        return self._state

    @property
    def probe_in_flight(self) -> bool:
        return self._probe_in_flight

    def remaining_seconds(self, now: float | None = None) -> float:
        if self._state != "open":
            return 0.0
        t = self._clock() if now is None else float(now)
        return max(0.0, self.open_until - t)

    def allow_request(self, now: float | None = None) -> bool:
        t = self._clock() if now is None else float(now)
        if self._state == "closed":
            return True
        if self._state == "open":
            if t < self.open_until:
                return False
            self._state = "half_open"
            self._probe_in_flight = True
            return True
        # half_open：一次只放行单条探测，避免恢复期并发雪崩
        if self._probe_in_flight:
            return False
        self._probe_in_flight = True
        return True

    def record_success(self) -> None:
        self._state = "closed"
        self.consecutive_failures = 0
        self._trip_count = 0
        self.open_until = 0.0
        self._probe_in_flight = False

    def record_failure(
        self,
        now: float | None = None,
        *,
        retry_after: float | None = None,
    ) -> bool:
        """记录一次限流/5xx 错误；若触发或重新打开熔断返回 True。"""
        t = self._clock() if now is None else float(now)
        if self._state == "half_open" or (self._state == "open" and t >= self.open_until):
            self.consecutive_failures += 1
            self._trip(t, retry_after=retry_after)
            return True
        if self._state == "closed":
            self.consecutive_failures += 1
            if self.consecutive_failures >= self.threshold:
                self._trip(t, retry_after=retry_after)
                return True
            return False
        # 已在冷却窗口内收到在途请求的失败回报：不重复升级冷却阶梯
        self.consecutive_failures += 1
        return False

    def release_probe(self) -> None:
        """半开探测被取消/异常中断时释放探测锁，避免熔断器永久卡在 half_open。"""
        self._probe_in_flight = False

    def _trip(self, now: float, *, retry_after: float | None = None) -> None:
        idx = min(self._trip_count, len(self.cooldowns) - 1)
        base_cd = self.cooldowns[idx]
        if retry_after is not None:
            cd = max(base_cd, min(float(retry_after), self.cooldowns[-1]))
        else:
            cd = base_cd
        self._trip_count += 1
        self._state = "open"
        self.open_until = now + cd
        self._probe_in_flight = False


class ServiceVerifier(ABC):
    """单个网盘服务的验活器。"""

    name: str = ""
    pan_types: tuple[PanType, ...] = ()
    default_qps: float = 3.0
    referer: str = ""
    validates_password: bool = False

    def __init__(self, cfg: dict | None = None):
        self.cfg = cfg or {}
        self.limiter: RateLimiter | None = None

    @property
    def enabled(self) -> bool:
        return cfg_bool(self.cfg, "enabled", True)

    @property
    def qps(self) -> float:
        # qps: 0 在 RateLimiter 里的语义是"不限速"，是合法配置
        return cfg_float(self.cfg, "qps", self.default_qps)

    def supports(self, pan_type: PanType) -> bool:
        return pan_type in self.pan_types

    def _observe_response(
        self,
        resp: httpx.Response,
        *,
        throttled_codes: tuple[int, ...] = (429, 403),
    ) -> HttpSignal:
        return observe_http_response(resp, self.limiter, throttled_codes=throttled_codes)

    async def _acquire_limiter(self) -> None:
        """多段验活（Stage 2/3 请求）前再次获取限速令牌，避免真实 QPS 翻倍触发 429/403。"""
        if self.limiter is not None:
            await self.limiter.acquire()

    @staticmethod
    def _status(
        value: str,
        errno: object = None,
        note: str | None = None,
        method: str = "",
        pwd_verified: bool = False,
        title_hint: str | None = None,
        size_hint: str | None = None,
    ) -> VerifyResult:
        try:
            st = Status(value)
        except ValueError:
            st = Status.UNKNOWN
        return VerifyResult(
            status=st,
            errno=errno if isinstance(errno, int) else None,
            method=method or None,
            note=note,
            pwd_verified=pwd_verified,
            title_hint=(str(title_hint).strip() or None) if title_hint else None,
            size_hint=(str(size_hint).strip() or None) if size_hint else None,
        )

    @abstractmethod
    async def check(self, res: Resource, client: httpx.AsyncClient) -> VerifyResult:
        ...


__all__ = [
    "HttpSignal",
    "ServiceCircuit",
    "ServiceVerifier",
    "capture_http_signals",
    "decide_status",
    "format_size_bytes",
    "observe_http_response",
    "path_id",
]
