"""查询扩展（放宽补搜 / 别名等价替换）与成人内容来源过滤。"""

from __future__ import annotations

import re

from ..core.config import alias_config, sources_config
from ..core.models import RawHit, Resource
from ..parsing.query import MODIFIERS, normalize_text, split_query, term_present

# 补搜词的最小长度：单字符没有区分度
MIN_RELAX_TERM_LEN = 2
_DISTINCTIVE_CJK_CLAUSE_RE = re.compile(r"[\u3400-\u9fff]{4,}")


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
    usable_tail = [p for p in parts[1:] if _usable_relaxed_term(p)]
    tail = " ".join(usable_tail).strip()
    if tail:
        candidates.append(tail)
    if len(usable_tail) >= 2:
        cjk_clauses = [p for p in usable_tail if _DISTINCTIVE_CJK_CLAUSE_RE.fullmatch(p)]
        if cjk_clauses:
            best_clause = max(enumerate(cjk_clauses), key=lambda ix: (len(ix[1]), ix[0]))[1]
            if best_clause != tail:
                candidates.append(best_clause)

    return [q for q in dict.fromkeys(candidates) if q and q != kw.strip()]


def _parse_alias_spec(raw: object) -> tuple[tuple[str, ...], tuple[str, ...], bool]:
    """解析 aliases.yaml 单条配置，向后兼容 list 与 {targets, context, exact_only}。"""
    if isinstance(raw, dict):
        raw_targets = raw.get("targets") or []
        if isinstance(raw_targets, str):
            raw_targets = [raw_targets]
        targets = tuple(str(t).strip() for t in raw_targets if str(t).strip())
        raw_ctx = raw.get("context") or []
        if isinstance(raw_ctx, str):
            raw_ctx = [raw_ctx]
        context = tuple(
            c for c in (normalize_text(str(x)) for x in raw_ctx) if c
        )
        exact_only = bool(raw.get("exact_only", False))
        return targets, context, exact_only
    if isinstance(raw, str):
        t = raw.strip()
        return ((t,) if t else ()), (), False
    if isinstance(raw, (list, tuple)):
        targets = tuple(str(t).strip() for t in raw if str(t).strip())
        return targets, (), False
    return (), (), False


def _context_matches(other_tokens: list[str], context: tuple[str, ...]) -> bool:
    if not other_tokens or not context:
        return False
    other_text = " ".join(other_tokens)
    for ctx in context:
        if ctx in other_tokens or term_present(other_text, ctx):
            return True
    return False


def alias_queries(kw: str, *, aliases: dict | None = None) -> list[str]:
    """把查询里的中文俗称替换成实际检索词（按词边界、最长优先、支持语境门控）。

    实测「大气合成器」原始命中 0 条，而同一件事搜 "Omnisphere" 能出 20+ 条 ——
    资源站和聚合引擎里只有英文名，中文用户搜的是社区俗称。
    这类替换**不降权**（它是等价替换，不是放宽），命中结果按替换后的词打分。

    词边界 + 语境门控防止「水果篮子 → fl studio篮子」「逻辑学 教材 → logic pro学 教材」
    「血清合成器 → serum合成器」等子串误触发。
    """
    alias_map = alias_config() if aliases is None else aliases
    if not alias_map:
        return []

    # 先去标点并规范化再按词匹配：「《大气合成器》」「大气合成器!」也能命中别名。
    tokens = [t for t in (normalize_text(p) for p in split_query(kw)) if t]
    if not tokens:
        return []
    low = " ".join(tokens)

    entries: list[tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], bool]] = []
    for alias, spec in alias_map.items():
        a_tokens = tuple(t for t in (normalize_text(p) for p in split_query(str(alias))) if t)
        targets, context, exact_only = _parse_alias_spec(spec)
        if not a_tokens or not targets:
            continue
        entries.append((a_tokens, targets, context, exact_only))

    # 最长优先：例如「血清合成器」「xfer serum」先于「血清」匹配，避免重复生成残缺串
    entries.sort(key=lambda item: (-len(item[0]), -len(" ".join(item[0]))))

    covered: set[int] = set()
    out: list[str] = []
    n_tok = len(tokens)
    for a_tokens, targets, context, exact_only in entries:
        span_len = len(a_tokens)
        if span_len > n_tok:
            continue
        for i in range(n_tok - span_len + 1):
            span = set(range(i, i + span_len))
            if span & covered:
                continue
            if tuple(tokens[i : i + span_len]) != a_tokens:
                continue
            other_tokens = [tok for idx, tok in enumerate(tokens) if idx not in span]
            if context or exact_only:
                other_subjects = [
                    tok for tok in other_tokens if tok not in MODIFIERS and not tok.isdigit()
                ]
                has_ctx = _context_matches(other_tokens, context)
                is_bare = len(other_subjects) == 0
                if context and exact_only:
                    allowed = has_ctx or is_bare
                elif context:
                    allowed = has_ctx
                else:
                    allowed = is_bare
                if not allowed:
                    continue
            covered.update(span)
            for target in targets:
                norm_target = normalize_text(target)
                if not norm_target:
                    continue
                replaced = " ".join([*tokens[:i], norm_target, *tokens[i + span_len :]]).strip()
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
