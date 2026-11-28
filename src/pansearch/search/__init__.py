"""搜索编排层：相关性打分、查询扩展与过滤、并发多源编排。"""

from .filters import (
    MIN_RELAX_TERM_LEN,
    adult_sources,
    alias_queries,
    filter_adult_hits,
    is_adult_source,
    is_nsfw,
    nsfw_markers,
    relaxed_queries,
)
from .pipeline import (
    EARLY_VERIFY_MIN_RELEVANCE,
    PREVIEW_MIN_INTERVAL_SECONDS,
    PREVIEW_MIN_NEW_HITS,
    PreviewThrottle,
    SearchOutcome,
    build_adapters,
    clear_query_cache,
    search,
)
from .score import (
    WORK_KEY_CHARS,
    anchor_term,
    confidently_irrelevant,
    score_all,
    score_resource,
    sort_resources,
    work_key,
)

__all__ = [
    "EARLY_VERIFY_MIN_RELEVANCE",
    "MIN_RELAX_TERM_LEN",
    "PREVIEW_MIN_INTERVAL_SECONDS",
    "PREVIEW_MIN_NEW_HITS",
    "WORK_KEY_CHARS",
    "PreviewThrottle",
    "SearchOutcome",
    "adult_sources",
    "alias_queries",
    "anchor_term",
    "build_adapters",
    "clear_query_cache",
    "confidently_irrelevant",
    "filter_adult_hits",
    "is_adult_source",
    "is_nsfw",
    "nsfw_markers",
    "relaxed_queries",
    "score_all",
    "score_resource",
    "search",
    "sort_resources",
    "work_key",
]
