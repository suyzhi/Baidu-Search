"""验活器抽象基类与公共辅助函数。"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod

import httpx

from ..core.config import cfg_bool, cfg_float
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


class ServiceVerifier(ABC):
    """单个网盘服务的验活器。"""

    name: str = ""
    pan_types: tuple[PanType, ...] = ()
    default_qps: float = 3.0
    referer: str = ""

    def __init__(self, cfg: dict | None = None):
        self.cfg = cfg or {}

    @property
    def enabled(self) -> bool:
        return cfg_bool(self.cfg, "enabled", True)

    @property
    def qps(self) -> float:
        # qps: 0 在 RateLimiter 里的语义是"不限速"，是合法配置
        return cfg_float(self.cfg, "qps", self.default_qps)

    def supports(self, pan_type: PanType) -> bool:
        return pan_type in self.pan_types

    @staticmethod
    def _status(
        value: str,
        errno: object = None,
        note: str | None = None,
        method: str = "",
        pwd_verified: bool = False,
        title_hint: str | None = None,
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
        )

    @abstractmethod
    async def check(self, res: Resource, client: httpx.AsyncClient) -> VerifyResult:
        ...


__all__ = ["ServiceVerifier", "decide_status", "path_id"]
