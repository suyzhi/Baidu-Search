"""本地缓存（验活 TTL 缓存）与基础 core/http/config/models 契约测试（全部离线）。"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time

import pytest

from pansearch.adapters.base import Adapter
from pansearch.core import config as cfg_mod
from pansearch.core.http import RateLimiter, parse_retry_after
from pansearch.core.models import PanType, Resource, Status, VerifyResult
from pansearch.ops import maintain
from pansearch.verify.cache import CACHE_VERSION, VerifyCache


# ---------------------------------------------------------------- VerifyCache 基础
def test_put_get_roundtrip(tmp_path):
    with VerifyCache(tmp_path / "c.sqlite3", ttl_hours=6) as cache:
        cache.put(
            "1AAA",
            VerifyResult(
                status=Status.ALIVE,
                errno=0,
                method="share_verify",
                title_hint="沙丘 4K",
                size_hint="12.4 GB",
            ),
            "abcd",
        )
        got = cache.get("1AAA", "abcd")
        assert got is not None
        assert got.status is Status.ALIVE
        assert got.errno == 0
        assert (got.method or "").startswith("cache")
        assert got.title_hint == "沙丘 4K"
        assert got.size_hint == "12.4 GB"


def test_legacy_db_migrates_size_hint_without_version_bump(tmp_path):
    """旧库缺少 size_hint 列时严格做加法迁移，旧条目正常读出 size_hint=None。"""
    db = tmp_path / "legacy.sqlite3"
    conn = sqlite3.connect(str(db))
    conn.executescript(
        """
        CREATE TABLE verify_cache (
            surl         TEXT PRIMARY KEY,
            status       TEXT NOT NULL,
            errno        INTEGER,
            method       TEXT,
            note         TEXT,
            checked_at   REAL NOT NULL,
            pwd_verified INTEGER NOT NULL DEFAULT 0,
            title_hint   TEXT
        );
        CREATE TABLE dead_links (
            key TEXT PRIMARY KEY, status TEXT NOT NULL,
            errno INTEGER, note TEXT, marked_at REAL NOT NULL
        );
        """
    )
    conn.execute(
        "INSERT INTO verify_cache (surl, status, errno, method, checked_at, pwd_verified, title_hint)"
        " VALUES (?, 'alive', 0, 'baidu', ?, 1, '旧标题')",
        (f"v{CACHE_VERSION}|1OLD|1234", time.time()),
    )
    conn.commit()
    conn.close()

    with VerifyCache(db, ttl_hours=6) as cache:
        got = cache.get("1OLD", "1234")
        assert got is not None
        assert got.status is Status.ALIVE
        assert got.title_hint == "旧标题"
        assert got.size_hint is None
        cols = {r[1] for r in cache.conn.execute("PRAGMA table_info(verify_cache)")}
        assert "size_hint" in cols


def test_key_includes_pwd(tmp_path):
    with VerifyCache(tmp_path / "c.sqlite3") as cache:
        cache.put("1AAA", VerifyResult(status=Status.ALIVE), "abcd")
        assert cache.get("1AAA", "abcd") is not None
        assert cache.get("1AAA", "zzzz") is None      # 不同提取码
        assert cache.get("1AAA", None) is None


def test_ttl_expiry(tmp_path):
    with VerifyCache(tmp_path / "c.sqlite3", ttl_hours=0.0001) as cache:   # 0.36 秒
        cache.put("1AAA", VerifyResult(status=Status.ALIVE), "abcd")
        assert cache.get("1AAA", "abcd") is not None
        time.sleep(0.5)
        assert cache.get("1AAA", "abcd") is None


def test_stats_and_log(tmp_path):
    with VerifyCache(tmp_path / "c.sqlite3") as cache:
        cache.put("1AAA", VerifyResult(status=Status.ALIVE))
        cache.log_search("三体", 10, 4)
        info = cache.stats()
        assert info["cached_links"] == 1
        rows = cache.conn.execute("SELECT kw, hits, alive FROM search_log").fetchall()
        assert rows == [("三体", 10, 4)]


# ---------------------------------------------------------------- stale / 索引 / 公共 API
def test_stale_normalizes_bare_baidu_surl_and_preserves_rebuild_url_guard(tmp_path):
    """百度缓存写的是裸 surl，stale() 必须归一成 baidu:<surl> 以便 rebuild_url 还原。"""
    with VerifyCache(tmp_path / "c.sqlite3", ttl_hours=6) as cache:
        cache.put("1OHITBareSurl", VerifyResult(status=Status.ALIVE), pwd="abcd")
        cache.put("quark:pan.quark.cn/s/xyz", VerifyResult(status=Status.ALIVE))
        old = time.time() - 48 * 3600
        cache.conn.execute("UPDATE verify_cache SET checked_at = ?", (old,))
        cache.conn.commit()

        entries = cache.stale(older_than_hours=6, limit=10)
        keys = {e["key"] for e in entries}
        assert keys == {"baidu:1OHITBareSurl", "quark:pan.quark.cn/s/xyz"}
        assert maintain.rebuild_url("baidu:1OHITBareSurl") == "https://pan.baidu.com/s/1OHITBareSurl"
        assert maintain.rebuild_url("nonsense") is None


def test_stale_and_pending_count_prevent_dead_link_head_of_line_starvation(tmp_path):
    """大量未满 30 天的旧死链绝不能堵在队头把过期活链饿死。"""
    now = 1_800_000_000.0
    with VerifyCache(tmp_path / "c.sqlite3", ttl_hours=6) as cache:
        # 1000 条 10 天前判死的死链（早于活链的 1 天，但未满 30 天重验门槛）
        dead_ts = now - 10 * 86400
        cache.conn.executemany(
            "INSERT INTO verify_cache (surl, status, checked_at) VALUES (?, ?, ?)",
            [
                (cache.make_key(f"quark:pan.quark.cn/s/dead{i:04d}"), "dead", dead_ts - i)
                for i in range(1000)
            ],
        )
        # 5 条 1 天前验过的活链（已过 6h TTL）
        live_ts = now - 24 * 3600
        cache.conn.executemany(
            "INSERT INTO verify_cache (surl, status, checked_at) VALUES (?, ?, ?)",
            [
                (cache.make_key(f"1LIVE{i:04d}"), "alive", live_ts + i)
                for i in range(5)
            ],
        )
        # 1 条 40 天前判死的死链（已超过 30 天重验门槛）
        cache.conn.execute(
            "INSERT INTO verify_cache (surl, status, checked_at) VALUES (?, 'not_found', ?)",
            (cache.make_key("1OLDDEAD"), now - 40 * 86400),
        )
        cache.conn.commit()

        assert cache.pending_count(older_than_hours=6, now=now) == 6
        picked = cache.stale(older_than_hours=6, limit=10, now=now)
        keys = [e["key"] for e in picked]
        assert keys[0] == "baidu:1OLDDEAD"
        assert set(keys[1:]) == {f"baidu:1LIVE{i:04d}" for i in range(5)}
        assert len(keys) == 6


def test_verify_cache_indexes_used_by_query_planner(tmp_path):
    with VerifyCache(tmp_path / "c.sqlite3") as cache:
        eqp_stale = " ".join(
            str(r[-1])
            for r in cache.conn.execute(
                "EXPLAIN QUERY PLAN SELECT surl, status, checked_at FROM verify_cache"
                " WHERE checked_at <= ? AND (status NOT IN ('dead', 'not_found') OR checked_at <= ?)"
                " ORDER BY checked_at ASC LIMIT 20",
                (100.0, 50.0),
            ).fetchall()
        )
        assert "idx_verify_checked_at" in eqp_stale
        assert "TEMP B-TREE" not in eqp_stale

        eqp_log = " ".join(
            str(r[-1])
            for r in cache.conn.execute(
                "EXPLAIN QUERY PLAN SELECT kw FROM search_log WHERE ts >= ?", (100.0,)
            ).fetchall()
        )
        assert "idx_search_log_ts" in eqp_log


def test_verify_cache_public_history_and_dead_summary_apis(tmp_path):
    now = 1_800_000_000.0
    with VerifyCache(tmp_path / "c.sqlite3") as cache:
        cache.conn.executemany(
            "INSERT INTO search_log (kw, ts, hits, alive) VALUES (?, ?, ?, ?)",
            [
                ("沙丘", now - 100, 20, 12),
                ("沙丘", now - 50, 25, 15),
                ("三体", now - 10, 10, 8),
                ("老词", now - 90 * 86400, 3, 1),
            ],
        )
        cache.mark_dead("1DEAD1", VerifyResult(status=Status.DEAD, errno=-9, note="expired"))
        cache.mark_dead("quark:pan.quark.cn/s/d2", VerifyResult(status=Status.NOT_FOUND))
        cache.conn.commit()

        recent = cache.recent_searches(limit=10)
        assert [r["kw"] for r in recent] == ["三体", "沙丘", "老词"]
        assert recent[1]["count"] == 2
        assert recent[1]["hits"] == 25 and recent[1]["alive"] == 15

        pop_30d = cache.popular_keywords(days=30, limit=10, now=now)
        assert pop_30d == [("沙丘", 2), ("三体", 1)]
        pop_all = cache.popular_keywords(days=None, limit=10, now=now)
        assert pop_all == [("沙丘", 2), ("三体", 1), ("老词", 1)]

        summary = cache.dead_summary(limit=10)
        assert summary["total"] == 2
        assert summary["by_status"] == {"dead": 1, "not_found": 1} or summary["by_status"] == {"not_found": 1, "dead": 1}
        assert len(summary["recent"]) == 2

        assert cache.clear_search_history("三体") == 1
        assert [r["kw"] for r in cache.recent_searches()] == ["沙丘", "老词"]
        assert cache.clear_search_history() == 3
        assert cache.recent_searches() == []


# ---------------------------------------------------------------- Core Models / Config / HTTP / Adapter
def test_resource_copy_text_includes_pwd_for_all_pan_types():
    baidu = Resource(
        key="baidu:1AbCdEf", pan_type=PanType.BAIDU,
        url="https://pan.baidu.com/s/1AbCdEf?pwd=abcd", surl="1AbCdEf", pwd="abcd",
    )
    assert baidu.copy_text() == "https://pan.baidu.com/s/1AbCdEf 提取码: abcd"

    quark = Resource(
        key="quark:pan.quark.cn/s/xyz", pan_type=PanType.QUARK,
        url="https://pan.quark.cn/s/xyz", pwd="8x2k",
    )
    assert quark.copy_text() == "https://pan.quark.cn/s/xyz 提取码: 8x2k"

    p115 = Resource(
        key="115:115cdn.com/s/abc", pan_type=PanType.P115,
        url="https://115cdn.com/s/abc", pwd="p9f2",
    )
    assert p115.copy_text() == "https://115cdn.com/s/abc 提取码: p9f2"

    no_pwd = Resource(
        key="aliyun:www.alipan.com/s/zzz", pan_type=PanType.ALIYUN,
        url="https://www.alipan.com/s/zzz",
    )
    assert no_pwd.copy_text() == "https://www.alipan.com/s/zzz"
    assert no_pwd.work_group is None and no_pwd.group_size == 1


def test_dynamic_config_paths_and_fallback_warnings(tmp_path, monkeypatch, caplog):
    custom_cache = tmp_path / "dyn_cache"
    monkeypatch.setenv("PANSEARCH_CACHE", str(custom_cache))
    assert cfg_mod.cache_dir() == custom_cache
    assert cfg_mod.verify_db_path() == custom_cache / "index.sqlite3"
    assert cfg_mod.tg_index_db_path() == custom_cache / "tg_index.sqlite3"
    assert cfg_mod.site_health_db_path() == custom_cache / "site_health.sqlite3"

    # PANSEARCH_CONFIG 覆盖
    custom_cfg = tmp_path / "empty_cfg"
    custom_cfg.mkdir()
    monkeypatch.setenv("PANSEARCH_CONFIG", str(custom_cfg))
    assert cfg_mod.config_dir() == custom_cfg
    cfg_mod.reload_config()
    try:
        with caplog.at_level(logging.WARNING, logger="pansearch"):
            assert cfg_mod.sources_config() == {}
        assert "sources.yaml" in caplog.text

        # 无 PANSEARCH_CONFIG 且 PROJECT_ROOT/config 不存在 -> 回退 Path.cwd()/config
        monkeypatch.delenv("PANSEARCH_CONFIG", raising=False)
        monkeypatch.setattr(cfg_mod, "PROJECT_ROOT", tmp_path / "wheel_root")
        cwd_dir = tmp_path / "workdir"
        (cwd_dir / "config").mkdir(parents=True)
        monkeypatch.chdir(cwd_dir)
        assert cfg_mod.config_dir() == cwd_dir / "config"
    finally:
        cfg_mod.reload_config()

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="pansearch"):
        assert cfg_mod.cfg_float({"x": "bad"}, "x", 3.5) == 3.5
        assert cfg_mod.cfg_int({"y": "oops"}, "y", 7) == 7
        assert cfg_mod.cfg_bool({"z": "maybe"}, "z", True) is True
        assert cfg_mod.cfg_bool({"z": "off"}, "z", True) is False
    assert "x" in caplog.text and "y" in caplog.text and "z" in caplog.text


async def test_rate_limiter_aimd_and_retry_after():
    assert parse_retry_after("2.5") == pytest.approx(2.5)
    assert parse_retry_after("-3") == 0.0
    assert parse_retry_after("not-a-date") is None

    limiter = RateLimiter(20.0)  # base_interval = 0.05s
    assert limiter.interval == pytest.approx(0.05)
    assert limiter.cooldown_until == 0.0

    # 乘法降速 + Retry-After 共享冷却
    limiter.penalize(retry_after=0.06)
    assert limiter.interval == pytest.approx(0.10)
    assert limiter.cooldown_until > time.monotonic()

    t0 = time.monotonic()
    await limiter.acquire()
    elapsed = time.monotonic() - t0
    assert elapsed >= 0.04

    # 加法恢复到基础速率
    for _ in range(20):
        limiter.reward()
    assert limiter.interval == pytest.approx(0.05)


async def test_adapter_default_aclose_hook():
    class _Dummy(Adapter):
        name = "dummy"
        kind = "test"

        async def search(self, kw, client):
            return []

    assert await _Dummy().aclose() is None


def test_conftest_isolates_all_caches_in_tmp_path():
    """回归：默认构造的存储路径绝不能落在仓库真实 .cache/ 下。"""
    from pansearch.catalog.health import SiteHealth
    from pansearch.index.store import TgIndex
    from pansearch.index.text import term_idf

    real_cache = cfg_mod.PROJECT_ROOT / ".cache"
    with VerifyCache() as vc, SiteHealth() as sh, TgIndex() as ti:
        assert real_cache not in vc.path.parents
        assert real_cache not in sh.path.parents
        assert real_cache not in ti.path.parents
    assert term_idf("沙丘") is None
