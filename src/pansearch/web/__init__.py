"""本地 Web UI 模块（FastAPI 接口与零构建单页前端）。"""

from .serializers import (
    TYPE_ALIASES,
    VERIFY_MAX_ITEMS,
    VerifyItem,
    VerifyRequest,
    parse_sources,
    parse_types,
    serialize_outcome,
    status_fields,
    verify_response_item,
)
from .server import INDEX_HTML, SFW_DESC, STATIC_DIR, app, serve, shared_cache

__all__ = [
    "INDEX_HTML",
    "SFW_DESC",
    "STATIC_DIR",
    "TYPE_ALIASES",
    "VERIFY_MAX_ITEMS",
    "VerifyItem",
    "VerifyRequest",
    "app",
    "parse_sources",
    "parse_types",
    "serialize_outcome",
    "serve",
    "shared_cache",
    "status_fields",
    "verify_response_item",
]
