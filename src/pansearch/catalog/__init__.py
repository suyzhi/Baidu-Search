"""垂直资源站目录子系统：目录持久化、搜索模板探测与运行时健康度。"""

from .health import COOLDOWN_BASE_SECONDS, COOLDOWN_MAX_SECONDS, SiteHealth, cooldown_seconds
from .patterns import (
    PROBE_TERMS,
    SEARCH_PATTERNS,
    count_result_links,
    count_share_links,
    derive_result_candidates,
    derive_result_re,
    detect_search_forms,
    extract_detail_urls,
)
from .probe import UA, ProbeResult, probe_domain, probe_many
from .store import (
    CATALOG_PATH,
    VERTICALS,
    SiteEntry,
    derive_site_name,
    load_catalog,
    save_catalog,
    validate_entry,
)

__all__ = [
    "CATALOG_PATH",
    "COOLDOWN_BASE_SECONDS",
    "COOLDOWN_MAX_SECONDS",
    "PROBE_TERMS",
    "SEARCH_PATTERNS",
    "UA",
    "VERTICALS",
    "ProbeResult",
    "SiteEntry",
    "SiteHealth",
    "cooldown_seconds",
    "count_result_links",
    "count_share_links",
    "derive_result_candidates",
    "derive_result_re",
    "derive_site_name",
    "detect_search_forms",
    "extract_detail_urls",
    "load_catalog",
    "probe_domain",
    "probe_many",
    "save_catalog",
    "validate_entry",
]
