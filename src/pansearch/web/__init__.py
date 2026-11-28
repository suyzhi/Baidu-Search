"""本地 Web UI 模块（FastAPI 接口与零构建单页前端）。"""

from .server import INDEX_HTML, SFW_DESC, app, serve, shared_cache
from .serializers import (
    VERIFY_MAX_ITEMS,
    VerifyItem,
    VerifyRequest,
    parse_types,
    serialize_outcome,
    status_fields,
)

__all__ = [
    "INDEX_HTML",
    "SFW_DESC",
    "VERIFY_MAX_ITEMS",
    "VerifyItem",
    "VerifyRequest",
    "app",
    "parse_types",
    "serialize_outcome",
    "serve",
    "shared_cache",
    "status_fields",
]
