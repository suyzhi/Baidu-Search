"""热门搜索词死链巡检：优先检验本地索引中用户真正会看到的前排链接。

每天有硬上限 —— 全库几百万条链接全验一遍会被网盘接口风控。
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime

from ..adapters.telegram import TelegramAdapter
from ..core.config import CACHE_DIR, verify_ttl_hours
from ..index.store import TgIndex
from ..parsing.dedupe import build_resources
from ..search.score import confidently_irrelevant, score_all
from ..verify.cache import VerifyCache, dead_subset
from ..verify.pool import VerifierPool

SWEEP_STATE_PATH = CACHE_DIR / "sweep-state.json"
SWEEP_KEYWORD_DAYS = 30


def popular_keywords(
    cache: VerifyCache,
    *,
    limit: int = 40,
    days: float = SWEEP_KEYWORD_DAYS,
    now: float | None = None,
) -> list[str]:
    """最近 days 天搜索次数最多的关键词（次数相同的按最近一次搜索排）。"""
    since = (now or time.time()) - days * 86400
    rows = cache.conn.execute(
        "SELECT kw FROM search_log WHERE ts >= ? GROUP BY kw"
        " ORDER BY COUNT(*) DESC, MAX(ts) DESC LIMIT ?",
        (since, int(limit)),
    ).fetchall()
    return [kw for (kw,) in rows if str(kw).strip()]


def sweep_candidates(
    pool: VerifierPool,
    keywords: list[str],
    *,
    limit: int,
    per_keyword: int = 60,
    index=None,
) -> list:
    """每个热门词在本地 TG 索引里排前 per_keyword 名、还没有有效缓存的链接。

    已在永久死链表里的、验活缓存还没过期的、该网盘不支持验活的都跳过。
    """
    own = index is None
    index = index or TgIndex()
    picked, seen = [], set()
    try:
        for kw in keywords:
            if len(picked) >= limit:
                break
            rows = index.search(kw, limit=per_keyword * 2)
            resources = build_resources(TelegramAdapter._to_hits(rows, kw))
            score_all(resources, kw)
            resources = [r for r in resources if not confidently_irrelevant(r, kw)]
            resources.sort(key=lambda r: (-r.relevance, -r.score))
            resources = resources[:per_keyword]
            dead = dead_subset([r.key for r in resources], getattr(pool.cache, "path", None))
            for res in resources:
                if res.key in seen or res.key in dead or not pool.supports(res.pan_type):
                    continue
                seen.add(res.key)
                if pool.cached_result(res) is not None:
                    continue
                picked.append(res)
                if len(picked) >= limit:
                    break
    finally:
        if own:
            index.close()
    return picked


def _sweep_used_today(today: str) -> int:
    try:
        state = json.loads(SWEEP_STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    return int(state.get("checked") or 0) if state.get("date") == today else 0


def _save_sweep_used(today: str, checked: int) -> None:
    SWEEP_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    SWEEP_STATE_PATH.write_text(
        json.dumps({"date": today, "checked": checked}), encoding="utf-8"
    )


async def run_sweep(
    *,
    limit: int = 150,
    daily_cap: int = 3000,
    budget: float = 240.0,
    keywords: int = 40,
    cache: VerifyCache | None = None,
) -> dict:
    """死链巡检一轮：返回 {candidates, checked, alive, dead, used_today, ...}。"""
    today = datetime.now().strftime("%Y-%m-%d")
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
        kws = popular_keywords(cache, limit=keywords)
        report["keywords"] = len(kws)
        async with VerifierPool(cache=cache) as pool:
            resources = await asyncio.to_thread(sweep_candidates, pool, kws, limit=room)
            report["candidates"] = len(resources)
            if resources:
                try:
                    await asyncio.wait_for(pool.verify_all(resources, budget=0), timeout=budget)
                except asyncio.TimeoutError:
                    report["timeout"] = f"超过本轮预算 {budget:g}s，保留已完成部分"
            stats = pool.stats
        checked = int(stats.get("checked", 0))
        report.update({
            "checked": checked,
            "alive": stats.get("alive", 0),
            "dead": stats.get("dead", 0),
            "other": stats.get("error", 0),
            "seconds": round(time.monotonic() - started, 1),
        })
        report["used_today"] = used + checked
        _save_sweep_used(today, used + checked)
    finally:
        if own:
            cache.close()
    return report


__all__ = [
    "SWEEP_KEYWORD_DAYS",
    "SWEEP_STATE_PATH",
    "popular_keywords",
    "run_sweep",
    "sweep_candidates",
]
