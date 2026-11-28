"""本地索引子系统：CJK bigram 全文编码/IDF、TG 消息解析、SQLite 索引、抓取与频道采收。"""

from .crawler import EMPTY_RETRY_SECONDS, EMPTY_SKIP_STREAK, TgCrawler, deepen_pages, ensure_index
from .harvest import (
    KEEP_CATEGORIES,
    ChannelHit,
    HarvestResult,
    append_channels,
    harvest_tgnav,
    load_candidate_file,
    verify_channel,
    verify_many,
)
from .parser import DEFAULT_CHANNELS_FILE, TgMessage, load_channels, parse_channel_page
from .search import RANK_MAX_CANDIDATES, RECHECK_BUDGET_SECONDS, SCAN_CAP
from .store import DEFAULT_DB, TgIndex
from .text import match_phrase, ngram_encode, ngram_tokens, reset_cache, term_idf

__all__ = [
    "DEFAULT_CHANNELS_FILE",
    "DEFAULT_DB",
    "EMPTY_RETRY_SECONDS",
    "EMPTY_SKIP_STREAK",
    "KEEP_CATEGORIES",
    "RANK_MAX_CANDIDATES",
    "RECHECK_BUDGET_SECONDS",
    "SCAN_CAP",
    "ChannelHit",
    "HarvestResult",
    "TgCrawler",
    "TgIndex",
    "TgMessage",
    "append_channels",
    "deepen_pages",
    "ensure_index",
    "harvest_tgnav",
    "load_candidate_file",
    "load_channels",
    "match_phrase",
    "ngram_encode",
    "ngram_tokens",
    "parse_channel_page",
    "reset_cache",
    "term_idf",
    "verify_channel",
    "verify_many",
]
