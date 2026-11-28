"""死链巡检（ops/sweep.py）离线测试。

覆盖：
  · 架构边界：ops/sweep.py 不导入 adapters，也不直接访问 .conn.；
  · 3 级候选兜底（近 30d search_log → 全历史 search_log → 高产出 TG 最新消息 / 过期活链缓存）；
  · 跨关键词轮询（round-robin）公平性（前 2 个热词不能饿死后续关键词）；
  · 复用已打开的 pool.cache 过滤死链（不重复打开 SQLite 连接）+ TgIndex 只读打开；
  · sweep-state.json 原子落盘与当日配额累加；
  · 单网盘连续错误/超时 >= 5 次自动熔断，不影响其它网盘继续验活。
"""

from __future__ import annotations

import ast
import json
import time
from pathlib import Path

from pansearch.core.models import PanType, RawHit, Status, VerifyResult
from pansearch.index.parser import TgMessage
from pansearch.index.store import TgIndex
from pansearch.ops import sweep
from pansearch.parsing.dedupe import build_resources
from pansearch.verify.cache import VerifyCache


def _msg(i: int, text: str, channel: str = "high_ch", url: str | None = None) -> TgMessage:
    link = url or f"https://pan.quark.cn/s/sw{i:010d}"
    return TgMessage(channel, i, None, text, [{"url": link}])


class _StubPool:
    def __init__(self, cache: VerifyCache, *, supported: set[PanType] | None = None):
        self.cache = cache
        self._supported = supported

    def supports(self, pan_type: PanType) -> bool:
        return True if self._supported is None else pan_type in self._supported

    def cached_result(self, res):
        key = res.surl if res.pan_type is PanType.BAIDU else res.key
        return self.cache.get(key, res.pwd) if key else None


# ---------------------------------------------------------------- 边界检查
def test_sweep_has_no_adapters_import_or_dot_conn_access():
    src = Path(sweep.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and "adapters" in node.module:
            raise AssertionError(f"ops/sweep.py 禁止导入 adapters：{node.module}")
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert "adapters" not in alias.name
        if isinstance(node, ast.Attribute):
            assert node.attr != "conn", "ops/sweep.py 禁止直接访问 .conn"


# ---------------------------------------------------------------- 轮询公平性 & 复用 cache
def test_sweep_candidates_round_robin_fairness_and_reuses_pool_cache(tmp_path, monkeypatch):
    idx = TgIndex(tmp_path / "tg.sqlite3")
    cache = VerifyCache(tmp_path / "v.sqlite3")
    try:
        msgs = []
        for i in range(1, 11):
            msgs.append(_msg(i, f"沙丘 4K 第{i}版"))
        for i in range(11, 21):
            msgs.append(_msg(i, f"三体 4K 第{i}版"))
        for i in range(21, 31):
            msgs.append(_msg(i, f"流浪地球 4K 第{i}版"))
        idx.upsert(msgs)

        # 标记一条为已知死链，且断言 sweep_candidates 复用 pool.cache.is_dead 而不调 dead_subset
        dead_key = f"quark:pan.quark.cn/s/sw{1:010d}"
        cache.mark_dead(dead_key, VerifyResult(status=Status.DEAD))

        def _forbid_dead_subset(*args, **kwargs):
            raise AssertionError("已有 pool.cache.is_dead 时不应再调用 dead_subset 反复打开 SQLite")

        monkeypatch.setattr(sweep, "dead_subset", _forbid_dead_subset)

        picked = sweep.sweep_candidates(
            _StubPool(cache),
            ["沙丘", "三体", "流浪地球"],
            limit=9,
            per_keyword=10,
            index=idx,
        )
        assert len(picked) == 9
        assert dead_key not in {r.key for r in picked}

        # 每个关键词必须公平分到 3 条，且按轮询交错排布（前 3 条覆盖 3 个词）
        def bucket(res) -> str:
            title = res.title or ""
            for kw in ("沙丘", "三体", "流浪地球"):
                if kw in title:
                    return kw
            return "other"

        buckets = [bucket(r) for r in picked]
        assert set(buckets[:3]) == {"沙丘", "三体", "流浪地球"}
        assert buckets.count("沙丘") == 3
        assert buckets.count("三体") == 3
        assert buckets.count("流浪地球") == 3
    finally:
        idx.close()
        cache.close()


# ---------------------------------------------------------------- 3 级兜底
def test_collect_sweep_candidates_three_tier_fallback(tmp_path):
    now = 1_800_000_000.0
    idx = TgIndex(tmp_path / "tg.sqlite3")
    cache = VerifyCache(tmp_path / "v.sqlite3")
    try:
        idx.upsert([
            _msg(1, "奥本海默 4K 原盘", channel="movies_hi"),
            _msg(2, "百年孤独 电子书", channel="books_hi"),
            _msg(3, "最新高产出资源 4K", channel="movies_hi"),
        ])
        idx.mark_channel("movies_hi", newest=3, oldest=1)
        idx.mark_channel("books_hi", newest=2, oldest=2)

        # Tier 2: 仅有 90 天前的历史搜索（近 30 天 0 热门词）
        cache.conn.execute(
            "INSERT INTO search_log (kw, ts, hits, alive) VALUES (?, ?, 10, 5)",
            ("奥本海默", now - 90 * 86400),
        )
        cache.conn.commit()
        assert sweep.popular_keywords(cache, days=30, now=now) == []

        picked, meta = sweep.collect_sweep_candidates(
            _StubPool(cache), cache, limit=1, index=idx, now=now
        )
        assert meta["tier"] == "all_time_search"
        assert len(picked) == 1
        assert "奥本海默" in (picked[0].title or "")

        # Tier 3a: 清空 search_log -> 兜底抽高产出 TG 频道最新未验消息
        cache.clear_search_history()
        picked3a, meta3a = sweep.collect_sweep_candidates(
            _StubPool(cache), cache, limit=2, index=idx, now=now
        )
        assert meta3a["tier"] == "tg_recent"
        assert len(picked3a) == 2
    finally:
        idx.close()
        cache.close()


def test_collect_sweep_candidates_tier3_expired_live_cache_fallback(tmp_path, monkeypatch):
    """search_log 为空且无 TG 索引时，兜底拾取过期活链缓存条目（跳过死链）。"""
    now = 1_800_000_000.0
    cache = VerifyCache(tmp_path / "v.sqlite3", ttl_hours=6)
    monkeypatch.setattr(sweep, "_resolve_tg_db_path", lambda: tmp_path / "missing_tg.sqlite3")
    try:
        cache.conn.executemany(
            "INSERT INTO verify_cache (surl, status, checked_at) VALUES (?, ?, ?)",
            [
                (cache.make_key("1LIVE001", "abcd"), "alive", now - 48 * 3600),
                (cache.make_key("quark:pan.quark.cn/s/live002"), "need_pwd", now - 36 * 3600),
                (cache.make_key("quark:pan.quark.cn/s/dead003"), "dead", now - 48 * 3600),
            ],
        )
        cache.conn.commit()

        picked, meta = sweep.collect_sweep_candidates(
            _StubPool(cache), cache, limit=5, now=now
        )
        assert meta["tier"] == "stale_cache"
        assert {r.key for r in picked} == {
            "baidu:1LIVE001",
            "quark:pan.quark.cn/s/live002",
        }
    finally:
        cache.close()


# ---------------------------------------------------------------- 熔断 + 原子状态
async def test_run_sweep_per_pan_circuit_breaker_and_atomic_state(tmp_path, monkeypatch):
    state_file = tmp_path / "sweep-state.json"
    monkeypatch.setattr(sweep, "SWEEP_STATE_PATH", state_file)

    idx = TgIndex(tmp_path / "tg.sqlite3")
    cache = VerifyCache(tmp_path / "v.sqlite3")
    try:
        msgs = []
        # 10 条百度链接 + 6 条夸克链接
        for i in range(1, 11):
            msgs.append(
                _msg(i, f"三体 百度第{i}集", url=f"https://pan.baidu.com/s/1SWEEP{i:05d}")
            )
        for i in range(11, 17):
            msgs.append(
                _msg(i, f"三体 夸克第{i}集", url=f"https://pan.quark.cn/s/qsw{i:08d}")
            )
        idx.upsert(msgs)
        idx.mark_channel("high_ch", newest=16, oldest=1)
        cache.log_search("三体", 16, 0)

        calls_by_pan: dict[str, int] = {"baidu": 0, "quark": 0}

        class _BreakerPool:
            def __init__(self, cache=None):
                self.cache = cache
                self.stats = {"checked": 0, "alive": 0, "dead": 0, "error": 0}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return None

            def supports(self, pan_type: PanType) -> bool:
                return pan_type in (PanType.BAIDU, PanType.QUARK)

            def cached_result(self, res):
                return None

            async def verify(self, res, *, use_cache: bool = True):
                pan = res.pan_type.value
                calls_by_pan[pan] = calls_by_pan.get(pan, 0) + 1
                self.stats["checked"] += 1
                if pan == "baidu":
                    self.stats["error"] += 1
                    res.verify = VerifyResult(status=Status.UNKNOWN, note="429 rate limited")
                else:
                    self.stats["alive"] += 1
                    res.verify = VerifyResult(status=Status.ALIVE)
                return res.verify

        monkeypatch.setattr(sweep, "VerifierPool", _BreakerPool)

        rep = await sweep.run_sweep(
            limit=20, daily_cap=100, budget=30.0, cache=cache, index=idx, error_breaker=5
        )
        assert calls_by_pan["baidu"] == 5, "百度连续 5 次异常后必须立即熔断，不再打剩余 5 条"
        assert calls_by_pan["quark"] == 6, "夸克不受百度熔断影响，应全部跑完"
        assert rep["breaker_tripped"] == ["baidu"]
        assert rep["breaker_skipped"] == {"baidu": 5}
        assert rep["checked"] == 11
        assert rep["alive"] == 6
        assert rep["other"] == 5
        assert rep["used_today"] == 11

        # 确认原子写入干净落盘且无临时文件残留
        saved = json.loads(state_file.read_text(encoding="utf-8"))
        assert saved["checked"] == 11
        assert not list(tmp_path.glob("*.tmp"))
    finally:
        idx.close()
        cache.close()


async def test_circuit_breaker_resets_counter_after_success():
    """连续 4 次失败 + 1 次成功 + 4 次失败不应触发阈值=5 的熔断。"""
    resources = build_resources(
        [
            RawHit(source="t", kind="t", url=f"https://pan.baidu.com/s/1RESET{i:05d}")
            for i in range(9)
        ]
    )
    outcomes = [Status.UNKNOWN] * 4 + [Status.ALIVE] + [Status.UNKNOWN] * 4

    class _MixedPool:
        def __init__(self):
            self.calls = 0

        async def verify(self, res, *, use_cache: bool = True):
            st = outcomes[self.calls]
            self.calls += 1
            return VerifyResult(status=st)

    pool = _MixedPool()
    info = await sweep._verify_with_circuit_breaker(pool, resources, budget=10.0, error_threshold=5)
    assert pool.calls == 9
    assert info["tripped"] == []
    assert info["breaker_skipped"] == {}
