"""搜索编排：并发打多源 → 归一化 → 去重 → 边抓边验 → 排序。"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from copy import copy
from dataclasses import dataclass, field
from datetime import timezone
from functools import lru_cache

import httpx

from ..adapters import REGISTRY, partial_hits
from ..core.config import cfg_float, cfg_int, sources_config, verify_cfg
from ..core.http import DEFAULT_UA, default_ssl_context
from ..core.models import PanType, RawHit, Resource
from ..parsing.dedupe import build_resources
from ..parsing.query import (
    ParsedQuery,
    matching_text,
    parse_query,
    split_query,
    term_present,
)
from ..verify.cache import VerifyCache, dead_subset
from ..verify.pool import VerifierPool, prune
from .filters import (
    adult_sources,
    alias_queries,
    filter_adult_hits,
    is_adult_source,
    is_nsfw,
    nsfw_markers,
    relaxed_queries,
)
from .score import confidently_irrelevant, score_all, sort_resources

UA = DEFAULT_UA
_default_ssl_context = default_ssl_context


def _clone_outcome(outcome: SearchOutcome) -> SearchOutcome:
    """深拷贝 SearchOutcome（使用 Resource.fast_clone 替代极慢的 copy.deepcopy，快 ~25~60 倍）。"""
    vs = outcome.verify_stats
    if vs:
        vs_copy = dict(vs)
        if isinstance(vs.get("by_service"), dict):
            vs_copy["by_service"] = {k: dict(v) if isinstance(v, dict) else v for k, v in vs["by_service"].items()}
    else:
        vs_copy = {}
    return SearchOutcome(
        keyword=outcome.keyword,
        resources=[r.fast_clone() for r in outcome.resources],
        raw_hits=outcome.raw_hits,
        dedup_count=outcome.dedup_count,
        pruned=outcome.pruned,
        strict=outcome.strict,
        verify_budget_skipped=outcome.verify_budget_skipped,
        verify_timeout_skipped=outcome.verify_timeout_skipped,
        irrelevant_pruned=outcome.irrelevant_pruned,
        excluded_pruned=outcome.excluded_pruned,
        nsfw_pruned=outcome.nsfw_pruned,
        used_sources=list(outcome.used_sources),
        queries_used=list(outcome.queries_used),
        errors=dict(outcome.errors),
        source_report={k: dict(v) for k, v in outcome.source_report.items()},
        degraded=list(outcome.degraded),
        adult_pruned=outcome.adult_pruned,
        from_cache=outcome.from_cache,
        dead_skipped=outcome.dead_skipped,
        verify_stats=vs_copy,
        timings=dict(outcome.timings),
    )

_STATUS_RANK = {"ok": 0, "empty": 1, "degraded": 2, "timeout": 3, "error": 4}

# 查询级缓存：同一关键词 + 同一组参数在 TTL 内直接复用整份结果。
# 意义不是省 CPU，而是**一致性** —— 同一个搜索不会因为某次网络抖动给出不同的答案，
# 这也是"可靠"最容易被用户感知的一面。进程内、容量有限、命中返回深拷贝（防串改）。
_QUERY_CACHE: dict[str, tuple[float, "SearchOutcome"]] = {}
_QUERY_CACHE_MAX = 64

# ---- 流式预览节流 ----
# "先显示，再补全"原本是：**任意一个**"数据源 × 查询"任务一返回就重跑一遍
# build_resources（去重）+ score_all（打分）再推一帧。一次搜索可能派发 20 个任务，
# 而 TG 本地索引 0.02s 就能返回几百条 —— 结果密集到达时等于在**同一次搜索里**把
# 去重+打分完整重跑 20 次，且一次比一次数据量大。CPU 花在重复劳动上，结果量上千时
# 反而让"先显示"的这几帧变卡（这些计算在 to_thread 里，不阻塞抓取，但抢 CPU）。
#
# 两个放行条件互相独立：间隔保证"慢慢到货"时界面也在动，新增条数保证大结果集
# 不会长时间停在旧的一屏。首帧永远放行。
PREVIEW_MIN_INTERVAL_SECONDS = 0.4
PREVIEW_MIN_NEW_HITS = 25

# 边抓边验只送"匹配程度最高一档"的结果：此时还不知道全局排名，
# 低相关的留给收尾阶段按全局相关性分配预算。
EARLY_VERIFY_MIN_RELEVANCE = 0.85


@dataclass
class SearchOutcome:
    keyword: str
    resources: list[Resource] = field(default_factory=list)
    raw_hits: int = 0
    dedup_count: int = 0
    pruned: int = 0
    strict: bool = False
    verify_budget_skipped: int = 0
    verify_timeout_skipped: int = 0
    irrelevant_pruned: int = 0
    # 内联查询操作符（-exclude / "exact" / fmt: / after:）剔掉的结果数
    excluded_pruned: int = 0
    # --sfw 时被剔掉的成人站结果数（用于在摘要里如实说明"过滤了多少"）
    nsfw_pruned: int = 0
    used_sources: list[str] = field(default_factory=list)
    queries_used: list[str] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)
    # 每个数据源的状态/耗时/产出；degraded 是失败、超时或部分失败的源。
    # 有了它，"结果少"才能区分成"确实没有"还是"某个源挂了"—— 不允许静默降级。
    source_report: dict[str, dict] = field(default_factory=dict)
    degraded: list[str] = field(default_factory=list)
    # --sfw 时被过滤掉的成人源命中数（如实展示，避免"结果变少但不知道为什么"）
    adult_pruned: int = 0
    # 本次结果是否来自查询级缓存（重复搜索稳定、且省掉一次全网抓取）
    from_cache: bool = False
    # 命中永久死链表、在打分和验活之前就跳过的条数
    dead_skipped: int = 0
    verify_stats: dict = field(default_factory=dict)
    # 分阶段耗时（秒）。只靠"总耗时"没法判断该优化哪一段 ——
    # 实测多次以为瓶颈在验活，实际在抓取阶段。
    timings: dict[str, float] = field(default_factory=dict)

    @property
    def alive_count(self) -> int:
        return sum(1 for r in self.resources if r.status.alive)

    @property
    def slowest_stage(self) -> str:
        if not self.timings:
            return ""
        stages = {k: v for k, v in self.timings.items() if k != "total"}
        return max(stages, key=stages.get) if stages else ""


def build_adapters(names: list[str] | None = None):
    cfg = sources_config().get("sources") or {}
    adapters = []
    for name, scfg in cfg.items():
        if names and name not in names:
            continue
        if not scfg.get("enabled"):
            continue
        cls = REGISTRY.get(name)
        if cls is None:
            continue
        adapters.append(cls(scfg))
    return adapters


def clear_query_cache() -> None:
    _QUERY_CACHE.clear()


def _query_cache_key(
    kw,
    types,
    source_names,
    do_verify,
    alive_only,
    strict,
    relax,
    verify_budget,
    sfw: bool = False,
    parsed: ParsedQuery | None = None,
) -> str:
    pq = parsed if parsed is not None else parse_query(kw)
    return "|".join([
        kw,
        pq.positive,
        ",".join(pq.excludes),
        ",".join(pq.exact_phrases),
        ",".join(sorted(p.value for p in pq.include_pans)),
        ",".join(sorted(p.value for p in pq.exclude_pans)),
        ",".join(sorted(pq.required_formats)),
        pq.after_date.isoformat() if pq.after_date else "",
        ",".join(sorted(t.value for t in (types or []))),
        ",".join(sorted(source_names or [])),
        str(bool(do_verify)),
        str(bool(alive_only)),
        str(bool(strict)),
        str(bool(relax)),
        str(verify_budget),
        str(bool(sfw)),
    ])


def _merge_pan_filters(
    types: list[PanType] | None, parsed: ParsedQuery
) -> tuple[set[PanType] | None, set[PanType]]:
    """合并外部 --type 参数与内联 pan:/-pan: 操作符。"""
    allowed: set[PanType] | None = set(types) if types else None
    if parsed.include_pans:
        inc = set(parsed.include_pans)
        allowed = inc if allowed is None else (allowed & inc)
    excluded = set(parsed.exclude_pans)
    return allowed, excluded


def _has_query_constraints(parsed: ParsedQuery) -> bool:
    return bool(
        parsed.excludes
        or parsed.exact_phrases
        or parsed.required_formats
        or parsed.after_date is not None
    )


@lru_cache(maxsize=512)
def _phrase_regex(words: tuple[str, ...]) -> re.Pattern[str]:
    body = r"[\s,，、/|·:：;；._-]+".join(re.escape(w) for w in words)
    prefix = r"(?<![a-z0-9])" if (words[0][0].isascii() and words[0][0].isalnum()) else ""
    suffix = r"(?![a-z0-9+#])" if (words[-1][-1].isascii() and words[-1][-1].isalnum()) else ""
    return re.compile(prefix + body + suffix)


@lru_cache(maxsize=256)
def _fmt_url_regex(fmt: str) -> re.Pattern[str]:
    return re.compile(r"(?<![a-z0-9])" + re.escape(fmt) + r"(?![a-z0-9])")


def _phrase_present(text: str, phrase: str) -> bool:
    norm_text = matching_text(text)
    if not norm_text or not phrase:
        return False
    words = phrase.split()
    if len(words) <= 1:
        return term_present(norm_text, phrase)
    return bool(_phrase_regex(tuple(words)).search(norm_text))


def _matches_query_constraints(res: Resource, parsed: ParsedQuery) -> bool:
    """强约束过滤：-exclude / "exact phrase" / fmt: / after:。"""
    titles = [t for t in dict.fromkeys([res.title, *res.titles]) if t]

    if parsed.excludes:
        for ex in parsed.excludes:
            if any(_phrase_present(t, ex) for t in titles):
                return False

    if parsed.exact_phrases:
        if not titles:
            return False
        for phrase in parsed.exact_phrases:
            if not any(_phrase_present(t, phrase) for t in titles):
                return False

    if parsed.required_formats:
        url_low = (res.url or "").lower()
        for fmt in parsed.required_formats:
            in_title = any(term_present(t, fmt) for t in titles)
            in_url = (fmt in url_low) and bool(_fmt_url_regex(fmt).search(url_low))
            if not (in_title or in_url):
                return False

    if parsed.after_date is not None:
        if res.shared_at is None:
            return False
        when = res.shared_at
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        if when < parsed.after_date:
            return False

    return True


def _merge_report(acc: dict[str, dict], rep: dict[str, dict]) -> None:
    """把一次查询的源状态并入总表：累计产出、取最大耗时、取最差状态。

    只要拿到了结果，最差也只能是 degraded —— 一次补搜超时不该让主力源显示成"挂了"。
    """
    for name, r in rep.items():
        cur = acc.get(name)
        if cur is None:
            acc[name] = dict(r)
            continue
        cur["hits"] += r["hits"]
        cur["seconds"] = round(max(cur["seconds"], r["seconds"]), 2)
        if _STATUS_RANK[r["status"]] > _STATUS_RANK.get(cur["status"], 0):
            cur["status"] = r["status"]
        if r.get("error") and not cur.get("error"):
            cur["error"] = r["error"]
        if cur["hits"] > 0 and cur["status"] in ("error", "timeout"):
            cur["status"] = "degraded"


async def _fetch_hits(
    adapters, client: httpx.AsyncClient, query: str, *, deadline: float | None = None
) -> tuple[list[RawHit], dict[str, str], dict[str, dict]]:
    """并发打所有数据源，**每个源有自己的截止时间**，超时就跳过。

    实测各源耗时差异极大（TG 本地索引 0.0s / PanSou 8~25s / Brave 15~22s）。
    一刀切的截止时间会误伤：定 15s 时 PanSou 常被砍掉，而定 30s 又要为低产出的
    Brave 白等。所以按各源自己的 `deadline` 配置（缺省用全局 fetch_deadline）。
    """
    default = (
        float(deadline)
        if deadline is not None
        else cfg_float(sources_config(), "fetch_deadline", 15.0)
    )

    async def one(adapter) -> tuple[list[RawHit], str | None, float]:
        limit = cfg_float(adapter.cfg, "deadline", default)
        collected: list[RawHit] = []
        token = partial_hits.set(collected)
        got: list[RawHit] | None = None
        t0 = time.monotonic()
        try:
            got = await asyncio.wait_for(adapter.search(query, client), timeout=limit)
            error = None
        except asyncio.TimeoutError:
            got, error = collected, f"超时（>{limit:g}s），保留已取得的 {len(collected)} 条命中"
        except Exception as exc:
            got, error = collected, f"{type(exc).__name__}: {exc}"
        finally:
            partial_hits.reset(token)
        # 记录**该来源内部**的名次，供 RRF 多源融合使用
        for i, hit in enumerate(got):
            try:
                hit.rank = i
            except (AttributeError, ValueError):
                pass
        return got, error, time.monotonic() - t0

    results = await asyncio.gather(*(one(a) for a in adapters), return_exceptions=True)

    hits: list[RawHit] = []
    errors: dict[str, str] = {}
    report: dict[str, dict] = {}
    for adapter, result in zip(adapters, results):
        if isinstance(result, BaseException):
            errors[adapter.name] = (
                str(result)
                if isinstance(result, RuntimeError)
                else f"{type(result).__name__}: {result}"
            )
            report[adapter.name] = {
                "status": "error",
                "hits": 0,
                "seconds": 0.0,
                "error": errors[adapter.name],
            }
            continue
        got, error, secs = result
        hits.extend(got)
        if error:
            errors[adapter.name] = error
        if error and not got:
            status = "timeout" if "超时" in error else "error"
        elif error:
            status = "degraded"  # 部分成功：拿到了结果，但源本身报错/超时
        elif got:
            status = "ok"
        else:
            status = "empty"
        report[adapter.name] = {
            "status": status,
            "hits": len(got),
            "seconds": round(secs, 2),
            "error": error,
        }
    return hits, errors, report


class PreviewThrottle:
    """判断这一批新命中值不值得重算并推送一帧预览。"""

    def __init__(
        self,
        min_interval: float = PREVIEW_MIN_INTERVAL_SECONDS,
        min_new_hits: int = PREVIEW_MIN_NEW_HITS,
    ):
        self.min_interval = max(0.0, float(min_interval))
        self.min_new_hits = max(1, int(min_new_hits))
        self.last_at: float | None = None
        self.last_hits = 0
        self.emitted = 0
        self.skipped = 0

    def should_emit(self, now: float, hits: int) -> bool:
        if self.last_at is None:  # 首帧：界面尽快有东西看
            return True
        if hits - self.last_hits >= self.min_new_hits:
            return True
        return (now - self.last_at) >= self.min_interval

    def mark(self, now: float, hits: int) -> None:
        self.last_at, self.last_hits = now, hits
        self.emitted += 1


def _drop_dead(resources: list[Resource], dead_db) -> tuple[list[Resource], int]:
    """剔除永久死链表里的资源（dead_db 为 None 时不过滤）。"""
    if dead_db is None or not resources:
        return resources, 0
    dead = dead_subset([r.key for r in resources], dead_db)
    if not dead:
        return resources, 0
    kept = [r for r in resources if r.key not in dead]
    return kept, len(resources) - len(kept)


def _prepare(
    outcome: SearchOutcome,
    hits: list[RawHit],
    equivalents: list[str],
    types: list[PanType] | None,
    alive_only: bool,
    sfw: bool = False,
    dead_db=None,
    *,
    src_cfg: dict | None = None,
    parsed: ParsedQuery | None = None,
) -> None:
    pq = parsed if parsed is not None else parse_query(outcome.keyword)
    score_kw = pq.positive or outcome.keyword
    outcome.raw_hits = len(hits)
    resources = build_resources(hits)
    outcome.dedup_count = len(resources)
    resources, outcome.dead_skipped = _drop_dead(resources, dead_db)
    if sfw:
        kept = [r for r in resources if not is_nsfw(r, cfg=src_cfg)]
        outcome.nsfw_pruned = len(resources) - len(kept)
        resources = kept
    allowed_pans, excluded_pans = _merge_pan_filters(types, pq)
    if allowed_pans is not None:
        resources = [r for r in resources if r.pan_type in allowed_pans]
    if excluded_pans:
        resources = [r for r in resources if r.pan_type not in excluded_pans]
    if _has_query_constraints(pq):
        kept = [r for r in resources if _matches_query_constraints(r, pq)]
        outcome.excluded_pruned = len(resources) - len(kept)
        resources = kept
    else:
        outcome.excluded_pruned = 0
    if len(equivalents) == 1:
        eq0 = equivalents[0]
        for res in resources:
            rq = res.queries
            if not rq:
                res.__dict__["queries"] = [eq0]
            elif eq0 not in rq:
                rq.append(eq0)
    else:
        for res in resources:
            res.__dict__["queries"] = list(dict.fromkeys([*res.queries, *equivalents]))
    score_all(resources, score_kw)
    if alive_only:
        kept = [r for r in resources if not confidently_irrelevant(r, score_kw)]
        outcome.irrelevant_pruned = len(resources) - len(kept)
        resources = kept
    outcome.resources = resources


def _early_candidates(
    hits: list[RawHit],
    kw: str,
    equivalents: list[str],
    types: list[PanType] | None,
    sfw: bool,
    dead_db=None,
    *,
    src_cfg: dict | None = None,
    parsed: ParsedQuery | None = None,
) -> list[Resource]:
    """一批新到的命中里值得立即验活的资源，按相关性从高到低。"""
    pq = parsed if parsed is not None else parse_query(kw)
    score_kw = pq.positive or kw
    resources, _ = _drop_dead(build_resources(hits), dead_db)
    if sfw:
        resources = [r for r in resources if not is_nsfw(r, cfg=src_cfg)]
    allowed_pans, excluded_pans = _merge_pan_filters(types, pq)
    if allowed_pans is not None:
        resources = [r for r in resources if r.pan_type in allowed_pans]
    if excluded_pans:
        resources = [r for r in resources if r.pan_type not in excluded_pans]
    if _has_query_constraints(pq):
        resources = [r for r in resources if _matches_query_constraints(r, pq)]
    if len(equivalents) == 1:
        eq0 = equivalents[0]
        for res in resources:
            rq = res.queries
            if not rq:
                res.__dict__["queries"] = [eq0]
            elif eq0 not in rq:
                rq.append(eq0)
    else:
        for res in resources:
            res.__dict__["queries"] = list(dict.fromkeys([*res.queries, *equivalents]))
    score_all(resources, score_kw)
    picked = [r for r in resources if r.relevance >= EARLY_VERIFY_MIN_RELEVANCE]
    picked.sort(key=lambda r: (-r.relevance, -r.score))
    return picked


def _finish(
    outcome: SearchOutcome,
    alive_only: bool,
    strict: bool,
    *,
    parsed: ParsedQuery | None = None,
    rescore: bool = True,
) -> None:
    pq = parsed if parsed is not None else parse_query(outcome.keyword)
    score_kw = pq.positive or outcome.keyword
    resources = outcome.resources
    if rescore:
        if _has_query_constraints(pq):
            kept = [r for r in resources if _matches_query_constraints(r, pq)]
            outcome.excluded_pruned += len(resources) - len(kept)
            resources = kept
        resources = sort_resources(score_all(resources, score_kw))
        if alive_only:
            kept = [r for r in resources if not confidently_irrelevant(r, score_kw)]
            outcome.irrelevant_pruned += len(resources) - len(kept)
            resources, outcome.pruned = prune(kept, strict=strict)
    else:
        resources = sort_resources(resources)
        if alive_only:
            resources, outcome.pruned = prune(resources, strict=strict)
    outcome.resources = resources


async def search(
    kw: str,
    *,
    types: list[PanType] | None = None,
    source_names: list[str] | None = None,
    do_verify: bool = True,
    alive_only: bool = False,
    strict: bool = False,
    relax: bool = True,
    sfw: bool = False,
    verify_budget: int | None = None,
    limit: int | None = None,
    on_progress: Callable[[SearchOutcome], Awaitable[None]] | None = None,
    cache: VerifyCache | None = None,
) -> SearchOutcome:
    started = time.monotonic()
    kw = kw.strip()
    parsed = parse_query(kw)
    positive_kw = parsed.positive.strip()
    # 发给各源的是"干净检索词"：用户常把标题原样粘进来（“三体”、"三体"、《三体》全集、三体!），
    # 或附带内联操作符（-排除 / pan: / fmt: / after:）；发到源端只传剥离后的正向词，
    # 展示仍用用户原词，打分使用 parsed.positive。
    query_kw = " ".join(split_query(positive_kw)) or positive_kw
    src_cfg = sources_config()

    if not kw or not query_kw:
        outcome = SearchOutcome(keyword=kw)
        outcome.strict = strict
        return outcome

    # ---- 查询级缓存：命中即返回整份结果（含验活状态），保证重复搜索一致 ----
    cache_ttl = cfg_float(src_cfg, "search_cache_ttl_seconds", 0.0)
    cache_key = None
    if cache_ttl > 0 and not limit:
        cache_key = _query_cache_key(
            kw, types, source_names, do_verify, alive_only, strict, relax, verify_budget, sfw,
            parsed=parsed,
        )
        hit = _QUERY_CACHE.get(cache_key)
        if hit and time.monotonic() - hit[0] <= cache_ttl:
            cached = _clone_outcome(hit[1])
            cached.from_cache = True
            cached.timings = {"total": time.monotonic() - started}
            return cached

    adapters = build_adapters(source_names)
    outcome = SearchOutcome(keyword=kw, used_sources=[a.name for a in adapters])
    outcome.queries_used = [query_kw]
    outcome.strict = strict

    if not adapters:
        outcome.errors["_"] = "没有启用的数据源，请检查 config/sources.yaml"
        return outcome

    # budget: 0 是文档化的"不限制（全量验活）"，不能被 or 吃掉
    budget = max(
        0,
        int(verify_budget if verify_budget is not None else cfg_int(verify_cfg(), "budget", 300)),
    )
    # 边抓边验只花一部分预算：先到的源（TG 本地索引）不能把预算吃光，
    # 慢源里更相关的结果还要验。
    share = cfg_float(verify_cfg(), "early_verify_share", 0.75)
    early_limit = int(budget * share) if budget > 0 else 0
    early_enabled = do_verify and share > 0 and (budget == 0 or early_limit > 0)

    async with AsyncExitStack() as stack:
        for adapter in adapters:
            aclose = getattr(adapter, "aclose", None)
            if callable(aclose):
                stack.push_async_callback(aclose)
        client = await stack.enter_async_context(
            httpx.AsyncClient(
                timeout=httpx.Timeout(30.0, connect=10.0),
                follow_redirects=True,
                http2=True,
                verify=_default_ssl_context(),
                headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"},
            )
        )
        pool = (
            await stack.enter_async_context(VerifierPool(cache=cache)) if do_verify else None
        )
        prefetch = getattr(pool, "prefetch", None) if early_enabled else None
        peek = getattr(pool, "peek", None)
        # 只看存活时，永久死链表里的资源在打分/验活之前就剔掉；看全部（--all）时保留
        dead_db = getattr(getattr(pool, "cache", None), "path", None) if alive_only else None

        _t_start = time.monotonic()
        # 主查询 / 补搜 / 别名替换 一起并行发出：
        #   补搜（relaxed=True）要降权 —— 它是放宽，召回多但精准度低
        #   别名（relaxed=False）不降权 —— 它是等价替换，命中结果按替换后的词打分
        plan: list[tuple[str, bool]] = [(query_kw, False)]
        if relax:
            plan += [(q, True) for q in relaxed_queries(positive_kw)]
            plan += [(q, False) for q in alias_queries(positive_kw)]
        plan = list(dict.fromkeys(plan))
        equivalents = [q for q, relaxed in plan if not relaxed]
        jobs = []
        hits: list[RawHit] = []
        completed: dict[int, list[RawHit]] = {}
        total_hits_count = 0
        adult_pruned_total = 0
        throttle = PreviewThrottle(
            cfg_float(src_cfg, "preview_min_interval_seconds", PREVIEW_MIN_INTERVAL_SECONDS),
            cfg_int(src_cfg, "preview_min_new_hits", PREVIEW_MIN_NEW_HITS),
        )

        async def fetch_job(number, adapter, query, relaxed):
            batch = await _fetch_hits([adapter], client, query)
            return number, query, relaxed, batch

        for q, is_relaxed in plan:
            for adapter in adapters:
                if adapter.primary_only and is_relaxed:
                    continue
                jobs.append(asyncio.create_task(fetch_job(len(jobs), adapter, q, is_relaxed)))
        try:
            for task in asyncio.as_completed(jobs):
                number, query, is_relaxed, (got, errs, rep) = await task
                batch = [
                    RawHit.fast_construct(
                        source=h.source,
                        kind=h.kind,
                        url=h.url,
                        pwd=h.pwd,
                        title=h.title,
                        size=h.size,
                        shared_at=h.shared_at,
                        origin=h.origin,
                        relaxed=is_relaxed,
                        query=query,
                        rank=h.rank,
                    )
                    for h in got
                ]
                if sfw and batch:
                    batch, pruned_n = filter_adult_hits(batch, cfg=src_cfg)
                    adult_pruned_total += pruned_n
                completed[number] = batch
                total_hits_count += len(batch)
                for name, err in errs.items():
                    outcome.errors.setdefault(name, err)
                _merge_report(outcome.source_report, rep)
                if prefetch and batch:
                    candidates = await asyncio.to_thread(
                        _early_candidates, batch, positive_kw, equivalents, types, sfw, dead_db,
                        src_cfg=src_cfg, parsed=parsed,
                    )
                    prefetch(candidates, limit=early_limit)
                if on_progress and got:
                    now = time.monotonic()
                    if not throttle.should_emit(now, total_hits_count):
                        # 节流掉的那几帧不是"丢结果"：完整结果由收尾的
                        # _prepare + on_progress("complete") 给出。
                        throttle.skipped += 1
                    else:
                        throttle.mark(now, total_hits_count)
                        outcome.degraded = sorted(
                            name
                            for name, report in outcome.source_report.items()
                            if report["status"] in ("error", "timeout", "degraded")
                        )
                        outcome.adult_pruned = adult_pruned_total
                        cur_hits = [h for n in sorted(completed) for h in completed[n]]
                        outcome.queries_used = list(
                            dict.fromkeys([query_kw, *[h.query for h in cur_hits if h.query]])
                        )
                        preview = copy(outcome)
                        await asyncio.to_thread(
                            _prepare, preview, cur_hits, equivalents, types, alive_only, sfw, dead_db,
                            src_cfg=src_cfg, parsed=parsed,
                        )
                        if peek:
                            for res in preview.resources:
                                if res.verify is None and (known := peek(res)) is not None:
                                    res.verify = known
                        preview.resources = sort_resources(preview.resources)
                        if alive_only:
                            preview.resources, _ = prune(preview.resources, strict=strict)
                        preview.timings = {"elapsed": time.monotonic() - started}
                        await on_progress(preview)
        finally:
            for job in jobs:
                if not job.done():
                    job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
        outcome.degraded = sorted(
            name
            for name, report in outcome.source_report.items()
            if report["status"] in ("error", "timeout", "degraded")
        )
        outcome.adult_pruned = adult_pruned_total
        hits = [h for n in sorted(completed) for h in completed[n]]
        outcome.queries_used = list(
            dict.fromkeys([query_kw, *[h.query for h in hits if h.query]])
        )
        outcome.timings["fetch"] = time.monotonic() - _t_start
        prep_start = time.monotonic()
        # sfw 也要传：命中级过滤（adult_sources）在上面的循环里做了，这里还有一层
        # 资源级兜底（nsfw_sources，按去重后的 sources/kinds 判）。两处必须一致，
        # 否则最后一帧预览和最终结果会不一样。
        await asyncio.to_thread(
            _prepare, outcome, hits, equivalents, types, alive_only, sfw, dead_db,
            src_cfg=src_cfg, parsed=parsed,
        )
        outcome.timings["prepare"] = time.monotonic() - prep_start
        resources = outcome.resources
        verify_start = time.monotonic()

        if pool is not None and resources:
            # ---- 验活预算：先按相关性排序，只验活最相关的前 N 条 ----
            resources.sort(key=lambda r: (-r.relevance, -r.score))
            await pool.verify_all(resources, budget=budget)
            outcome.verify_stats = dict(pool.stats)
            outcome.verify_budget_skipped = pool.stats.get("budget_skipped", 0)
            outcome.verify_timeout_skipped = pool.stats.get("timeout_skipped", 0)
        outcome.timings["verify"] = (
            time.monotonic() - verify_start if do_verify and resources else 0.0
        )

    final_start = time.monotonic()
    await asyncio.to_thread(
        _finish, outcome, alive_only, strict, parsed=parsed, rescore=bool(do_verify)
    )
    resources = outcome.resources
    outcome.timings["rank"] = time.monotonic() - final_start
    outcome.timings["total"] = time.monotonic() - started

    if limit:
        resources = resources[:limit]

    outcome.resources = resources

    # 只在"有结果"或"没有源降级"时缓存 —— 一次源故障导致的空结果必须允许重试，
    # 不能被缓存成"确实没有"。
    if cache_key and (resources or not outcome.degraded):
        _QUERY_CACHE[cache_key] = (time.monotonic(), _clone_outcome(outcome))
        if len(_QUERY_CACHE) > _QUERY_CACHE_MAX:
            oldest = min(_QUERY_CACHE, key=lambda k: _QUERY_CACHE[k][0])
            _QUERY_CACHE.pop(oldest, None)
    return outcome


__all__ = [
    "EARLY_VERIFY_MIN_RELEVANCE",
    "PREVIEW_MIN_INTERVAL_SECONDS",
    "PREVIEW_MIN_NEW_HITS",
    "PreviewThrottle",
    "SearchOutcome",
    "UA",
    "adult_sources",
    "alias_queries",
    "build_adapters",
    "clear_query_cache",
    "filter_adult_hits",
    "is_adult_source",
    "is_nsfw",
    "nsfw_markers",
    "relaxed_queries",
    "search",
]
