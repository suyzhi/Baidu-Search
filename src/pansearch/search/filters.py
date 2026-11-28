"""查询扩展（放宽补搜 / 别名等价替换）与成人内容来源过滤。"""

from __future__ import annotations

from ..core.config import alias_config, sources_config
from ..core.models import RawHit, Resource
from ..parsing.query import MODIFIERS, normalize_text, split_query

# 补搜词的最小长度：单字符没有区分度
MIN_RELAX_TERM_LEN = 2


def _usable_relaxed_term(term: str) -> bool:
    """补搜词必须真的有区分度，否则不如不补。

    实测踩过的坑：「沙丘 2」会拆出补搜词 "2"，而本地 TG 索引里有 18.4 万条消息
    含 "2"（占 87%）—— 等于拿无意义的词全库扫描，白白拉长搜索时间，
    还会把大量不相关结果塞进验活预算。
    """
    t = term.strip()
    if len(t) < MIN_RELAX_TERM_LEN:
        return False
    if not any(ch.isalnum() for ch in t):  # 纯符号
        return False
    if t.isdigit() or normalize_text(t) in MODIFIERS:
        return False
    return True


def relaxed_queries(kw: str) -> list[str]:
    """从多词查询派生放宽查询。

    PanSou 这类聚合引擎对多词查询召回很差：实测「沙丘 4K HDR」只有 3 条，
    而「沙丘」有 180+ 条。所以补搜有区分度的词，跳过纯画质、格式和数字。
    """
    parts = split_query(kw)
    if len(parts) < 2:
        return []

    candidates: list[str] = []
    if _usable_relaxed_term(parts[0]):
        candidates.append(parts[0])
    tail = " ".join(p for p in parts[1:] if _usable_relaxed_term(p)).strip()
    if tail:
        candidates.append(tail)

    return [q for q in dict.fromkeys(candidates) if q and q != kw.strip()]


def alias_queries(kw: str) -> list[str]:
    """把查询里的中文俗称替换成实际检索词。

    实测「大气合成器」原始命中 0 条，而同一件事搜 "Omnisphere" 能出 20+ 条 ——
    资源站和聚合引擎里只有英文名，中文用户搜的是社区俗称。
    这类替换**不降权**（它是等价替换，不是放宽），命中结果按替换后的词打分。
    """
    aliases = alias_config()
    if not aliases:
        return []
    # 先去标点再匹配/替换：「《大气合成器》」「大气合成器!」这类也要能命中别名。
    low = " ".join(split_query(kw)).casefold()
    out: list[str] = []
    for alias, targets in aliases.items():
        a = str(alias).strip().lower()
        if not a or a not in low:
            continue
        for target in targets or []:
            replaced = low.replace(a, str(target).strip().lower())
            if replaced and replaced != low:
                out.append(replaced)
    return list(dict.fromkeys(out))


def adult_sources(cfg: dict | None = None) -> tuple[str, ...]:
    """config/sources.yaml 里标记为成人内容的来源标签。"""
    raw = (cfg if cfg is not None else sources_config()).get("adult_sources") or []
    return tuple(str(s).lower() for s in raw if str(s).strip())


def is_adult_source(source: str | None, *, cfg: dict | None = None) -> bool:
    low = str(source or "").lower()
    return any(marker in low for marker in adult_sources(cfg))


def filter_adult_hits(
    hits: list[RawHit], *, cfg: dict | None = None
) -> tuple[list[RawHit], int]:
    """--sfw：按来源过滤成人源命中，返回 (保留的命中, 过滤掉的条数)。

    按"来源"而不是按标题关键词过滤：javdb 这类源返回的**就是**成人内容，
    靠标题猜既会漏（不同语言/缩写）也会误伤（"写真集""深夜剧"这类正常资源）。
    """
    markers = adult_sources(cfg)
    if not markers:
        return hits, 0
    kept = [h for h in hits if not any(m in str(h.source or "").lower() for m in markers)]
    return kept, len(hits) - len(kept)


def nsfw_markers(cfg: dict | None = None) -> tuple[str, ...]:
    """成人内容源的标记（config/sources.yaml 的 nsfw_sources）。

    做法是**按来源标记而不是按关键词猜**：javdb 这种源返回的就是成人内容，
    打标记最准确；靠标题关键词判断既会漏也会误伤（"写真集"之类的正常资源）。
    """
    raw = (cfg if cfg is not None else sources_config()).get("nsfw_sources") or []
    return tuple(str(m).lower() for m in raw)


def is_nsfw(resource: Resource, *, cfg: dict | None = None) -> bool:
    markers = nsfw_markers(cfg)
    if not markers:
        return False
    for label in [*resource.sources, *resource.kinds]:
        low = str(label).lower()
        if any(m in low for m in markers):
            return True
    return False


__all__ = [
    "MIN_RELAX_TERM_LEN",
    "adult_sources",
    "alias_queries",
    "filter_adult_hits",
    "is_adult_source",
    "is_nsfw",
    "nsfw_markers",
    "relaxed_queries",
]
