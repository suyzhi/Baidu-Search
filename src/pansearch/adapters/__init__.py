"""适配器注册：import 即注册全部 9 个内置数据源适配器。"""

from . import (  # noqa: F401
    apisources,
    bilibili,
    btsearch,
    community,
    panagg,
    pansou,
    sitesearch,
    telegram,
    websearch,
)
from .base import REGISTRY, Adapter, partial_hits, publish_hits, register

__all__ = [
    "REGISTRY",
    "Adapter",
    "apisources",
    "bilibili",
    "btsearch",
    "community",
    "panagg",
    "pansou",
    "partial_hits",
    "publish_hits",
    "register",
    "sitesearch",
    "telegram",
    "websearch",
]
