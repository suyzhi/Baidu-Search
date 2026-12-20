"""热门搜索词死链巡检：优先检验本地索引中用户真正会看到的前排链接。

每天有硬上限 —— 全库几百万条链接全验一遍会被网盘接口风控。
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import sqlite3
import tempfile
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from ..core.config import CACHE_DIR, cache_dir, tg_index_db_path, verify_ttl_hours
from ..core.logging import get_logger
from ..core.models import RawHit, Resource, Status
from ..index import store as index_store
from ..index.parser import rows_to_hits
from ..index.store import TgIndex
from ..parsing.dedupe import build_resources
from ..search.score import confidently_irrelevant, score_all
from ..verify.cache import VerifyCache, dead_subset
from ..verify.pool import VerifierPool
from .maintain import rebuild_url

logger = get_logger(__name__)

SWEEP_STATE_PATH = CACHE_DIR / "sweep-state.json"
_INITIAL_SWEEP_STATE_PATH = SWEEP_STATE_PATH
SWEEP_KEYWORD_DAYS = 30
# 同一网盘连续报错/超时达到该阈值，本轮熔断该网盘，避免风控下继续空打
PAN_ERROR_BREAKER_THRESHOLD = 5
# 兜底抽样最多检查多少个高产出 TG 频道、每个频道取最新几条消息
_FALLBACK_TOP_CHANNELS = 20
_FALLBACK_MSGS_PER_CHANNEL = 25


def sweep_state_path() -> Path:
    """动态解析巡检状态文件路径（兼容 monkeypatch 与 PANSEARCH_CACHE）。"""
    if SWEEP_STATE_PATH != _INITIAL_SWEEP_STATE_PATH:
        return Path(SWEEP_STATE_PATH)
    return cache_dir() / "sweep-state.json"


def _resolve_tg_db_path() -> Path:
    path = tg_index_db_path()
    if path.exists():
        return path
    cand = Path(index_store.DEFAULT_DB)
    if cand != path and cand.exists():
        return cand
    return path


def popular_keywords(
    cache: VerifyCache,
    *,
    limit: int = 40,
    days: float | None = SWEEP_KEYWORD_DAYS,
    now: float | None = None,
) -> list[str]:
    """最近 days 天（None / <=0 表示全量历史）搜索次数最多的关键词。"""
    pairs = cache.popular_keywords(days=days, limit=limit, now=now)
    return [kw for kw, _cnt in pairs if str(kw).strip()]


_REAL_VERIFIER_POOL = VerifierPool
_DEFAULT_CACHE_IS_DEAD = VerifyCache.is_dead
_DEFAULT_CACHE_DEAD_KEYS = VerifyCache.dead_keys


def _prefetch_dead_and_cached(
    pool: VerifierPool, queues: list[list[Resource]]
) -> tuple[set[str] | None, bool, dict[tuple[str, str | None], object]]:
    """批量预取死链集合与已缓存键集合，同时完整尊重 VerifierPool/VerifyCache 的覆写与 monkeypatch。"""
    cache = getattr(pool, "cache", None)
    all_res = [r for q in queues for r in q if pool.supports(r.pan_type)]
    all_keys = [r.key for r in all_res]

    dead_set: set[str] | None = None
    dead_keys_fn = getattr(cache, "dead_keys", None)
    can_batch_dead = callable(dead_keys_fn) and not (
        isinstance(cache, VerifyCache)
        and type(cache).is_dead is not _DEFAULT_CACHE_IS_DEAD
        and type(cache).dead_keys is _DEFAULT_CACHE_DEAD_KEYS
    )
    if can_batch_dead:
        dead_set = dead_keys_fn(all_keys)
    elif not callable(getattr(cache, "is_dead", None)):
        dead_set = dead_subset(all_keys, getattr(cache, "path", None))

    use_batch_cache = isinstance(pool, _REAL_VERIFIER_POOL) and pool._can_batch_cache()
    batch_cached: dict[tuple[str, str | None], object] = {}
    if use_batch_cache and all_res:
        pairs = [
            (ckey, r.pwd)
            for r in all_res
            if (ckey := (r.surl if r.pan_type.value == "baidu" else r.key))
        ]
        if pairs:
            batch_cached = cache.get_many(pairs)
    return dead_set, use_batch_cache, batch_cached


def _is_known_dead(pool: VerifierPool, res: Resource, fallback_dead: set[str] | None = None) -> bool:
    """优先复用已打开的 pool.cache，避免每词重复开关 SQLite 连接。"""
    cache = getattr(pool, "cache", None)
    is_dead_fn = getattr(cache, "is_dead", None)
    if callable(is_dead_fn):
        return bool(is_dead_fn(res.key))
    if fallback_dead is not None:
        return res.key in fallback_dead
    return res.key in dead_subset([res.key], getattr(cache, "path", None))


def _keyword_queue(index: TgIndex, kw: str, per_keyword: int) -> list[Resource]:
    rows = index.search(kw, limit=per_keyword * 2)
    resources = build_resources(rows_to_hits(rows, kw))
    score_all(resources, kw)
    resources = [r for r in resources if not confidently_irrelevant(r, kw)]
    resources.sort(key=lambda r: (-r.relevance, -r.score))
    return resources[:per_keyword]


def sweep_candidates(
    pool: VerifierPool,
    keywords: list[str],
    *,
    limit: int,
    per_keyword: int = 60,
    index: TgIndex | None = None,
    seen: set[str] | None = None,
) -> list[Resource]:
    """跨热门词**轮询（round-robin）**挑选排前、未缓存且未死链的链接。

    轮询可防止前 1~2 个高命中热词直接吃光本轮配额、饿死第 3~40 个关键词。
    复用已打开的 `pool.cache` 做死链过滤，并以只读模式打开 `TgIndex`。
    """
    if limit <= 0 or not keywords:
        return []

    own = index is None
    if index is None:
        try:
            index = TgIndex(_resolve_tg_db_path(), read_only=True)
        except (FileNotFoundError, sqlite3.Error):
            return []

    picked: list[Resource] = []
    seen_keys = seen if seen is not None else set()
    try:
        queues = [_keyword_queue(index, kw, per_keyword) for kw in keywords]
    finally:
        if own:
            index.close()

    dead_set, use_batch_cache, batch_cached = _prefetch_dead_and_cached(pool, queues)

    cursors = [0] * len(queues)
    active = list(range(len(queues)))
    while active and len(picked) < limit:
        next_active: list[int] = []
        for qi in active:
            if len(picked) >= limit:
                break
            queue = queues[qi]
            pos = cursors[qi]
            added = False
            while pos < len(queue):
                res = queue[pos]
                pos += 1
                if res.key in seen_keys:
                    continue
                if not pool.supports(res.pan_type):
                    continue
                if dead_set is not None:
                    if res.key in dead_set:
                        continue
                elif _is_known_dead(pool, res):
                    continue
                seen_keys.add(res.key)
                if use_batch_cache:
                    ckey = res.surl if res.pan_type.value == "baidu" else res.key
                    if ckey and (ckey, res.pwd) in batch_cached:
                        continue
                elif pool.cached_result(res) is not None:
                    continue
                picked.append(res)
                added = True
                break
            cursors[qi] = pos
            if added and pos < len(queue):
                next_active.append(qi)
        active = next_active

    return picked


def _recent_high_yield_tg_candidates(
    pool: VerifierPool,
    *,
    limit: int,
    index: TgIndex | None = None,
    seen: set[str] | None = None,
) -> list[Resource]:
    """第 3 级兜底（上）：按高产出频道的 `(channel, msg_id)` 主键索引取最新未验链接。

    复用只读 TgIndex 连接，绝不对 15GB `tg_messages` 做全表扫描。
    """
    if limit <= 0:
        return []

    own = index is None
    if index is None:
        try:
            index = TgIndex(_resolve_tg_db_path(), read_only=True)
        except (FileNotFoundError, sqlite3.Error):
            return []

    queues: list[list[Resource]] = []
    try:
        ch_state = index.channel_state()
        ranked_channels = [
            ch
            for ch, st in sorted(
                ch_state.items(),
                key=lambda kv: (
                    int(kv[1].get("link_count") or 0) > 0,
                    float(kv[1].get("last_crawl") or 0.0),
                    int(kv[1].get("link_count") or 0),
                ),
                reverse=True,
            )
            if int(st.get("link_count") or 0) > 0 or int(st.get("msg_count") or 0) > 0
        ][:_FALLBACK_TOP_CHANNELS]
        for rows in index.recent_channel_rows(
            ranked_channels or None,
            per_channel=_FALLBACK_MSGS_PER_CHANNEL,
            max_channels=_FALLBACK_TOP_CHANNELS,
        ):
            res_list = build_resources(rows_to_hits(rows, ""))
            if res_list:
                queues.append(res_list)
    except sqlite3.Error:
        return []
    finally:
        if own:
            index.close()

    dead_set, use_batch_cache, batch_cached = _prefetch_dead_and_cached(pool, queues)

    picked: list[Resource] = []
    seen_keys = seen if seen is not None else set()
    cursors = [0] * len(queues)
    active = list(range(len(queues)))
    while active and len(picked) < limit:
        next_active: list[int] = []
        for qi in active:
            if len(picked) >= limit:
                break
            queue = queues[qi]
            pos = cursors[qi]
            added = False
            while pos < len(queue):
                res = queue[pos]
                pos += 1
                if res.key in seen_keys or not pool.supports(res.pan_type):
                    continue
                if dead_set is not None:
                    if res.key in dead_set:
                        continue
                elif _is_known_dead(pool, res):
                    continue
                seen_keys.add(res.key)
                if use_batch_cache:
                    ckey = res.surl if res.pan_type.value == "baidu" else res.key
                    if ckey and (ckey, res.pwd) in batch_cached:
                        continue
                elif pool.cached_result(res) is not None:
                    continue
                picked.append(res)
                added = True
                break
            cursors[qi] = pos
            if added and pos < len(queue):
                next_active.append(qi)
        active = next_active
    return picked


def _expired_live_cache_candidates(
    pool: VerifierPool,
    *,
    limit: int,
    ttl_hours: float,
    now: float | None = None,
    seen: set[str] | None = None,
) -> list[Resource]:
    """第 3 级兜底（下）：从验活缓存中拾取已过期的非死链条目进行复验。"""
    if limit <= 0:
        return []
    cache = getattr(pool, "cache", None)
    stale_fn = getattr(cache, "stale", None)
    if not callable(stale_fn):
        return []
    ref_now = time.time() if now is None else float(now)
    try:
        entries = stale_fn(
            older_than_hours=ttl_hours,
            limit=max(limit * 3, limit),
            dead_retry_days=30.0,
            now=ref_now,
        )
    except TypeError:
        entries = stale_fn(older_than_hours=ttl_hours, limit=max(limit * 3, limit))

    seen_keys = seen if seen is not None else set()
    hits: list[RawHit] = []
    for entry in entries:
        status = str(entry.get("status") or "")
        if status in (Status.DEAD.value, Status.NOT_FOUND.value):
            continue
        url = rebuild_url(entry.get("key"))
        if not url:
            continue
        hits.append(RawHit(source="sweep:stale", kind="recheck", url=url, pwd=entry.get("pwd")))

    picked: list[Resource] = []
    for res in build_resources(hits):
        if res.key in seen_keys or not pool.supports(res.pan_type):
            continue
        if _is_known_dead(pool, res):
            continue
        seen_keys.add(res.key)
        picked.append(res)
        if len(picked) >= limit:
            break
    return picked


def collect_sweep_candidates(
    pool: VerifierPool,
    cache: VerifyCache,
    *,
    limit: int,
    keyword_limit: int = 40,
    per_keyword: int = 60,
    days: float = SWEEP_KEYWORD_DAYS,
    index: TgIndex | None = None,
    now: float | None = None,
) -> tuple[list[Resource], dict]:
    """三级候选取样，确保巡检绝不因近 30 天无搜索记录而空转。

    Tier 1: 近 30 天 `search_log` 热门词（轮询取样）
    Tier 2: 全历史 `search_log` 热门词（补足/兜底）
    Tier 3: 最新高产出 TG 频道未验链接 → 过期活链缓存条目
    """
    if limit <= 0:
        return [], {"keywords": 0, "tier": "none", "tiers_used": []}

    picked: list[Resource] = []
    seen: set[str] = set()
    tiers_used: list[str] = []
    tried_kws: set[str] = set()

    # Tier 1: 近 30 天热门词
    kws_recent = popular_keywords(cache, limit=keyword_limit, days=days, now=now)
    if kws_recent:
        batch = sweep_candidates(
            pool,
            kws_recent,
            limit=limit,
            per_keyword=per_keyword,
            index=index,
            seen=seen,
        )
        tried_kws.update(kws_recent)
        if batch:
            picked.extend(batch)
            tiers_used.append("recent_30d")

    # Tier 2: 全历史搜索词（当 Tier 1 为空或候选不足时补齐）
    kws_all: list[str] = []
    if len(picked) < limit:
        kws_all = [
            kw
            for kw in popular_keywords(cache, limit=keyword_limit, days=None, now=now)
            if kw not in tried_kws
        ]
        if kws_all:
            batch = sweep_candidates(
                pool,
                kws_all,
                limit=limit - len(picked),
                per_keyword=per_keyword,
                index=index,
                seen=seen,
            )
            tried_kws.update(kws_all)
            if batch:
                picked.extend(batch)
                tiers_used.append("all_time_search")

    # Tier 3a: 高产出 TG 频道最新未验链接
    if len(picked) < limit:
        batch = _recent_high_yield_tg_candidates(
            pool, limit=limit - len(picked), index=index, seen=seen
        )
        if batch:
            picked.extend(batch)
            tiers_used.append("tg_recent")

    # Tier 3b: 过期活链缓存
    if len(picked) < limit:
        ttl = verify_ttl_hours()
        batch = _expired_live_cache_candidates(
            pool, limit=limit - len(picked), ttl_hours=ttl, now=now, seen=seen
        )
        if batch:
            picked.extend(batch)
            tiers_used.append("stale_cache")

    primary_tier = tiers_used[0] if tiers_used else "empty"
    return picked, {
        "keywords": len(tried_kws),
        "keywords_recent": len(kws_recent),
        "keywords_all_time": len(kws_all),
        "tier": primary_tier,
        "tiers_used": tiers_used,
    }


# ------------------------------------------------------------------ 原子状态读写
def _sweep_used_today(today: str) -> int:
    try:
        state = json.loads(sweep_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    return int(state.get("checked") or 0) if state.get("date") == today else 0


def _atomic_write_json(target: Path, data: dict) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _save_sweep_used(today: str, checked: int) -> None:
    target = sweep_state_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_file = target.with_suffix(target.suffix + ".lock")
    with open(lock_file, "a+", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            _atomic_write_json(target, {"date": today, "checked": int(checked)})
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def _add_sweep_used(today: str, delta: int) -> int:
    """在文件锁保护下原子累加当日已巡检条数，避免并发巡检丢计数。"""
    target = sweep_state_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_file = target.with_suffix(target.suffix + ".lock")
    with open(lock_file, "a+", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            current = _sweep_used_today(today)
            total = current + max(0, int(delta))
            _atomic_write_json(target, {"date": today, "checked": total})
            return total
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


# ------------------------------------------------------------------ 熔断验活执行
async def _verify_with_circuit_breaker(
    pool: VerifierPool,
    resources: list[Resource],
    *,
    budget: float,
    error_threshold: int = PAN_ERROR_BREAKER_THRESHOLD,
    per_item_timeout: float = 20.0,
) -> dict:
    """按网盘分队列并行验活；单网盘连续错误/超时 >= error_threshold 时本轮熔断。"""
    by_pan: dict[str, list[Resource]] = defaultdict(list)
    for res in resources:
        by_pan[res.pan_type.value].append(res)

    deadline = time.monotonic() + max(0.1, float(budget))
    tripped: list[str] = []
    breaker_skipped: dict[str, int] = {}
    timed_out = False
    extra_errors = 0

    async def _run_pan(pan: str, items: list[Resource]) -> None:
        nonlocal timed_out, extra_errors
        consec_errors = 0
        for idx, res in enumerate(items):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            item_limit = min(per_item_timeout, remaining)
            try:
                result = await asyncio.wait_for(
                    pool.verify(res, use_cache=False), timeout=item_limit
                )
                is_err = result.status is Status.UNKNOWN or result.method == "circuit_open"
            except asyncio.TimeoutError:
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
                is_err = True
                extra_errors += 1
            except Exception as exc:  # noqa: BLE001
                logger.warning("巡检验活异常（pan=%s, key=%s）：%s", pan, res.key, exc)
                is_err = True
                extra_errors += 1

            if is_err:
                consec_errors += 1
                if error_threshold > 0 and consec_errors >= error_threshold:
                    tripped.append(pan)
                    skipped = len(items) - idx - 1
                    if skipped > 0:
                        breaker_skipped[pan] = skipped
                    logger.warning(
                        "网盘 %s 连续 %d 次验活异常/超时，本轮熔断（跳过剩余 %d 条）",
                        pan,
                        consec_errors,
                        skipped,
                    )
                    break
            else:
                consec_errors = 0

    await asyncio.gather(*(_run_pan(pan, items) for pan, items in by_pan.items()))
    return {
        "tripped": sorted(tripped),
        "breaker_skipped": breaker_skipped,
        "timed_out": timed_out,
        "extra_errors": extra_errors,
    }


async def run_sweep(
    *,
    limit: int = 150,
    daily_cap: int = 3000,
    budget: float = 240.0,
    keywords: int = 40,
    cache: VerifyCache | None = None,
    index: TgIndex | None = None,
    error_breaker: int = PAN_ERROR_BREAKER_THRESHOLD,
    now: float | None = None,
) -> dict:
    """死链巡检一轮：返回 {candidates, checked, alive, dead, used_today, ...}。"""
    today = (
        datetime.fromtimestamp(now).strftime("%Y-%m-%d")
        if now is not None
        else datetime.now().strftime("%Y-%m-%d")
    )
    used = _sweep_used_today(today)
    room = max(0, min(limit, daily_cap - used))
    report: dict = {"used_today": used, "daily_cap": daily_cap}
    if room == 0:
        report["skipped"] = f"今天已巡检 {used} 条，达到每日上限 {daily_cap}"
        return report

    own = cache is None
    cache = cache or VerifyCache(ttl_hours=verify_ttl_hours())
    started = time.monotonic()
    try:
        async with VerifierPool(cache=cache) as pool:
            resources, meta = await asyncio.to_thread(
                collect_sweep_candidates,
                pool,
                cache,
                limit=room,
                keyword_limit=keywords,
                index=index,
                now=now,
            )
            report["keywords"] = meta["keywords"]
            report["source"] = meta["tier"]
            report["tiers_used"] = meta["tiers_used"]
            report["candidates"] = len(resources)
            cb_info = {"tripped": [], "breaker_skipped": {}, "timed_out": False, "extra_errors": 0}
            if resources:
                cb_info = await _verify_with_circuit_breaker(
                    pool,
                    resources,
                    budget=budget,
                    error_threshold=error_breaker,
                )
                if cb_info["timed_out"]:
                    report["timeout"] = f"超过本轮预算 {budget:g}s，保留已完成部分"
                if cb_info["tripped"]:
                    report["breaker_tripped"] = cb_info["tripped"]
                    report["breaker_skipped"] = cb_info["breaker_skipped"]
            stats = pool.stats
        checked = int(stats.get("checked", 0))
        report.update({
            "checked": checked,
            "alive": int(stats.get("alive", 0)),
            "dead": int(stats.get("dead", 0)),
            "other": int(stats.get("error", 0)) + int(cb_info["extra_errors"]),
            "seconds": round(time.monotonic() - started, 1),
        })
        report["used_today"] = _add_sweep_used(today, checked)
    finally:
        if own:
            cache.close()
    return report


__all__ = [
    "PAN_ERROR_BREAKER_THRESHOLD",
    "SWEEP_KEYWORD_DAYS",
    "SWEEP_STATE_PATH",
    "collect_sweep_candidates",
    "popular_keywords",
    "run_sweep",
    "sweep_candidates",
    "sweep_state_path",
]
