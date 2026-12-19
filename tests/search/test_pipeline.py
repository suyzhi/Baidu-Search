"""搜索编排测试：放宽查询、验活预算、单源超时隔离。"""

from __future__ import annotations

import asyncio

import pytest

from pansearch.search import pipeline
from pansearch.adapters.base import Adapter
from pansearch.core.models import Status, VerifyResult
from pansearch.search.pipeline import _fetch_hits, relaxed_queries, search


# ---------------------------------------------------------------- 放宽查询
@pytest.mark.parametrize(
    "kw,expected",
    [
        # 实测「沙丘 4K HDR」在聚合引擎只有个位数~几十条，「沙丘」有 180+ 条
        ("沙丘 4K HDR", ["沙丘"]),
        ("三体 全集", ["三体"]),
        ("Dune 4K", ["Dune"]),
        ("沙丘、4K、HDR", ["沙丘"]),
        ("蜡笔小新：奇奇怪怪！ 我的妖怪假期", ["蜡笔小新", "奇奇怪怪 我的妖怪假期", "我的妖怪假期"]),
    ],
)
def test_relaxed_queries_multiword(kw, expected):
    assert relaxed_queries(kw) == expected


@pytest.mark.parametrize(
    "kw,expected",
    [
        # 实测「沙丘 2」曾拆出补搜词 "2"，而索引里 18.4 万条消息含 "2"（占 87%）
        ("沙丘 2", ["沙丘"]),
        ("沙丘 2024", ["沙丘"]),
        ("沙丘、2", ["沙丘"]),
        ("阿凡达 2 4K", ["阿凡达"]),
        ("2 沙丘", ["沙丘"]),          # 主词无区分度时，只能靠限定词
        ("1 2", []),                  # 全是无区分度的词 -> 不补搜
    ],
)
def test_relaxed_queries_filters_useless_terms(kw, expected):
    assert relaxed_queries(kw) == expected


@pytest.mark.parametrize("kw", ["沙丘", "三体", "", "  ", "2", "2024"])
def test_relaxed_queries_single_word_is_noop(kw):
    assert relaxed_queries(kw) == []


def test_relaxed_queries_never_repeats_original():
    assert "沙丘 4K HDR" not in relaxed_queries("沙丘 4K HDR")


async def test_useless_relaxed_term_is_not_queried(monkeypatch):
    """「沙丘 2」不该再去补搜 "2"（那是全库扫描，白等几十秒）。"""
    adapter = StubAdapter({}, _quark_hits(2))
    monkeypatch.setattr(pipeline, "build_adapters", lambda names=None: [adapter])
    monkeypatch.setattr(pipeline, "VerifierPool", StubPool)

    await search("沙丘 2", do_verify=True, alive_only=False, relax=True, verify_budget=0)
    assert adapter.calls == ["沙丘 2", "沙丘"]


# ---------------------------------------------------------------- 桩
class StubAdapter(Adapter):
    name = "stub"
    kind = "pansou"

    def __init__(self, cfg=None, hits=None, delay: float = 0.0):
        super().__init__(cfg or {})
        self._hits = hits or []
        self._delay = delay
        self.calls: list[str] = []

    async def search(self, kw, client):
        self.calls.append(kw)
        if self._delay:
            await asyncio.sleep(self._delay)
        return list(self._hits)


class StubPool:
    """替掉真实的 VerifierPool，避免测试打网络。"""

    instances: list["StubPool"] = []

    def __init__(self, *a, **kw):
        self.stats = {"checked": 0, "cache_hit": 0, "alive": 0, "dead": 0,
                      "error": 0, "need_pwd": 0, "wrong_pwd": 0,
                      "unsupported": 0, "pruned": 0, "by_service": {}}
        self.seen = 0
        StubPool.instances.append(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def verify_all(self, resources, *, budget=0):
        if budget > 0:
            tail, resources = resources[budget:], resources[:budget]
            self.stats["budget_skipped"] = len(tail)
            for res in tail:
                res.verify = VerifyResult(status=Status.UNCHECKED, note="超出验活预算")
        self.seen = len(resources)
        for res in resources:
            res.verify = VerifyResult(status=Status.ALIVE, method="stub")
        self.stats["checked"] = len(resources)
        self.stats["alive"] = len(resources)


def _quark_hits(n: int, prefix: str = "沙丘") -> list:
    from pansearch.core.models import RawHit

    return [
        RawHit(source="stub", kind="pansou",
               url=f"https://pan.quark.cn/s/{prefix}{i:012d}", title=f"{prefix} 第{i}部")
        for i in range(n)
    ]


# ---------------------------------------------------------------- 验活预算
async def test_verify_budget_limits_verification(monkeypatch):
    adapter = StubAdapter({}, _quark_hits(40))
    monkeypatch.setattr(pipeline, "build_adapters", lambda names=None: [adapter])
    monkeypatch.setattr(pipeline, "VerifierPool", StubPool)
    StubPool.instances.clear()

    out = await search("沙丘", do_verify=True, alive_only=False,
                       relax=False, verify_budget=10)

    assert StubPool.instances[0].seen == 10, "只应验活预算内的 10 条"
    assert out.verify_budget_skipped == 30
    unchecked = [r for r in out.resources if r.status is Status.UNCHECKED]
    assert len(unchecked) == 30
    assert all("验活预算" in (r.verify.note or "") for r in unchecked)


async def test_verify_budget_zero_means_unlimited(monkeypatch):
    adapter = StubAdapter({}, _quark_hits(25))
    monkeypatch.setattr(pipeline, "build_adapters", lambda names=None: [adapter])
    monkeypatch.setattr(pipeline, "VerifierPool", StubPool)
    StubPool.instances.clear()

    out = await search("沙丘", do_verify=True, alive_only=False,
                       relax=False, verify_budget=0)
    assert StubPool.instances[0].seen == 25
    assert out.verify_budget_skipped == 0


async def test_budget_keeps_most_relevant(monkeypatch):
    """预算按相关性截断，被丢掉的必须是相关性最低的那批。"""
    from pansearch.core.models import RawHit

    hits = [
        RawHit(source="s", kind="pansou", url="https://pan.quark.cn/s/relevant0001",
               title="沙丘 4K HDR 全集"),
        *[RawHit(source="s", kind="pansou", url=f"https://pan.quark.cn/s/noise{i:07d}",
                 title=f"完全无关的东西 {i}") for i in range(20)],
    ]
    monkeypatch.setattr(pipeline, "build_adapters", lambda names=None: [StubAdapter({}, hits)])
    monkeypatch.setattr(pipeline, "VerifierPool", StubPool)
    StubPool.instances.clear()

    out = await search("沙丘 4K HDR", do_verify=True, alive_only=False,
                       relax=False, verify_budget=1)
    checked = [r for r in out.resources if r.status is Status.ALIVE]
    assert len(checked) == 1
    assert "沙丘" in checked[0].title


# ---------------------------------------------------------------- 单源超时
async def test_slow_source_is_skipped_not_fatal(monkeypatch):
    slow = StubAdapter({"deadline": 0.05}, delay=5.0)
    fast = StubAdapter({"deadline": 5.0}, _quark_hits(2))

    hits, errors, report = await _fetch_hits([slow, fast], None, "沙丘")

    assert len(hits) == 2, "快源的结果必须保留"
    assert "超时" in errors["stub"] or errors, "慢源必须被记录为超时"


async def test_source_error_is_isolated(monkeypatch):
    class Boom(StubAdapter):
        async def search(self, kw, client):
            raise RuntimeError("站点挂了")

    hits, errors, _ = await _fetch_hits([Boom({}), StubAdapter({}, _quark_hits(3))], None, "沙丘")
    assert len(hits) == 3
    assert "站点挂了" in errors["stub"]


# ---------------------------------------------------------------- 并行放宽
async def test_relaxed_queries_are_all_requested(monkeypatch):
    adapter = StubAdapter({}, _quark_hits(2))
    monkeypatch.setattr(pipeline, "build_adapters", lambda names=None: [adapter])
    monkeypatch.setattr(pipeline, "VerifierPool", StubPool)

    await search("沙丘 4K HDR", do_verify=True, alive_only=False, relax=True, verify_budget=0)
    assert adapter.calls == ["沙丘 4K HDR", "沙丘"]


async def test_relax_disabled_uses_single_query(monkeypatch):
    adapter = StubAdapter({}, _quark_hits(2))
    monkeypatch.setattr(pipeline, "build_adapters", lambda names=None: [adapter])
    monkeypatch.setattr(pipeline, "VerifierPool", StubPool)

    out = await search("沙丘 4K HDR", do_verify=True, alive_only=False, relax=False, verify_budget=0)
    assert adapter.calls == ["沙丘 4K HDR"]
    assert out.queries_used == ["沙丘 4K HDR"]


# ---------------------------------------------------------------- 中文别名
def test_alias_queries_expands_chinese_nicknames():
    """回归：实测「大气合成器」原始命中 0 条，而同义的 "Omnisphere" 有 20+ 条。"""
    from pansearch.search.pipeline import alias_queries

    assert alias_queries("大气合成器") == ["omnisphere"]
    assert alias_queries("血清") == ["serum"]
    assert alias_queries("康泰克") == ["kontakt"]


def test_alias_queries_keeps_qualifiers():
    from pansearch.search.pipeline import alias_queries

    assert alias_queries("大气合成器 4K") == ["omnisphere 4k"]


def test_alias_queries_noop_for_unknown_and_english():
    from pansearch.search.pipeline import alias_queries

    assert alias_queries("Serum") == []
    assert alias_queries("完全没收录的词") == []
    assert alias_queries("") == []


async def test_alias_hits_are_not_downweighted(monkeypatch):
    """别名是等价替换，不是放宽 —— 命中结果不该被 relaxed_penalty 降权。"""
    adapter = StubAdapter({}, _quark_hits(2, prefix="Omnisphere"))
    monkeypatch.setattr(pipeline, "build_adapters", lambda names=None: [adapter])
    monkeypatch.setattr(pipeline, "VerifierPool", StubPool)

    out = await search("大气合成器", do_verify=True, alive_only=False,
                       relax=True, verify_budget=0)
    assert "omnisphere" in adapter.calls
    assert all(r.from_primary for r in out.resources), "别名命中不该被当成补搜降权"


async def test_alias_hits_scored_against_alias_word(monkeypatch):
    """否则会自相矛盾：用别名取回一堆 "Omnisphere" 结果，再用「大气合成器」算相关性 -> 全 0.1 分。"""
    from pansearch.search.score import score_resource
    from pansearch.core.config import scoring_cfg
    from pansearch.core.models import RawHit

    adapter = StubAdapter({}, [
        RawHit(source="s", kind="pansou", url="https://pan.quark.cn/s/omnisphere01",
               title="Omnisphere 2 Factory Library", query="omnisphere"),
    ])
    monkeypatch.setattr(pipeline, "build_adapters", lambda names=None: [adapter])
    monkeypatch.setattr(pipeline, "VerifierPool", StubPool)

    out = await search("大气合成器", do_verify=True, alive_only=False,
                       relax=True, verify_budget=0)
    res = out.resources[0]
    assert "omnisphere" in res.queries
    assert score_resource(res, "大气合成器", scoring_cfg()) > 0.5


# ---------------------------------------------------------------- 慢源只跑主查询
class SlowStub(StubAdapter):
    """模拟 sitesearch：慢，且只该对主查询/别名查询运行。"""
    primary_only = True


async def test_primary_only_source_skips_relaxed_queries(monkeypatch):
    """回归：sitesearch 每个查询要 5~10 秒，跟着补搜词再跑一遍是纯浪费
    （实测补搜词 "模板" 只回 8 条却要 6 秒）。"""
    slow = SlowStub({}, _quark_hits(3))
    fast = StubAdapter({}, _quark_hits(3))
    monkeypatch.setattr(pipeline, "build_adapters", lambda names=None: [slow, fast])
    monkeypatch.setattr(pipeline, "VerifierPool", StubPool)

    await search("AE 模板", do_verify=True, alive_only=False, relax=True, verify_budget=0)

    assert slow.calls == ["AE 模板"], "慢源只该跑主查询"
    assert fast.calls == ["AE 模板", "AE", "模板"], "快源照常跑补搜"


async def test_primary_only_source_still_runs_for_alias(monkeypatch):
    """别名是等价替换（不是放宽），慢源也要跟着跑。"""
    slow = SlowStub({}, _quark_hits(3, prefix="Omnisphere"))
    monkeypatch.setattr(pipeline, "build_adapters", lambda names=None: [slow])
    monkeypatch.setattr(pipeline, "VerifierPool", StubPool)

    await search("大气合成器", do_verify=True, alive_only=False, relax=True, verify_budget=0)
    assert slow.calls == ["大气合成器", "omnisphere"]


# ---------------------------------------------------------------- 分阶段计时
async def test_outcome_exposes_stage_timings(monkeypatch):
    """只靠"总耗时"没法判断该优化哪一段 —— 实测多次以为瓶颈在验活，
    实际在抓取（抓取 15~21s，验活只要 0.5~1.2s）。"""
    monkeypatch.setattr(pipeline, "build_adapters", lambda names=None: [StubAdapter({}, _quark_hits(3))])
    monkeypatch.setattr(pipeline, "VerifierPool", StubPool)

    out = await search("测试", do_verify=True, alive_only=False, verify_budget=0)
    assert "fetch" in out.timings
    assert "verify" in out.timings
    assert out.timings["fetch"] >= 0
    assert out.slowest_stage in ("fetch", "prepare", "verify", "rank")


async def test_slowest_stage_empty_without_timings():
    out = pipeline.SearchOutcome(keyword="x")
    assert out.slowest_stage == ""


# ---------------------------------------------------------------- 别名词边界与语境门控
@pytest.mark.parametrize(
    "query",
    [
        "水果篮子",
        "水果 篮子",
        "水果",
        "逻辑学 教材",
        "逻辑 教材",
        "波浪理论",
        "波浪 理论",
        "臭氧层 纪录片",
        "臭氧 层",
        "维也纳新年音乐会",
        "维也纳 音乐会",
        "喷火龙",
        "喷火 战斗机",
        "远古巨兽",
        "巨兽 电影",
        "血清学 教材",
        "血清 蛋白",
    ],
)
def test_alias_queries_blocks_substring_and_non_audio_false_triggers(query):
    from pansearch.search.filters import alias_queries

    assert alias_queries(query) == []


def test_alias_queries_longest_match_and_context_positive():
    from pansearch.search.filters import alias_queries

    assert alias_queries("血清合成器") == ["serum"]
    assert alias_queries("水果 编曲") == ["fl studio 编曲"]
    assert alias_queries("水果studio") == ["fl studio"]
    assert alias_queries("逻辑 宿主") == ["logic pro 宿主"]
    assert alias_queries("波浪 插件") == ["waves 插件"]
    assert alias_queries("臭氧 母带") == ["izotope ozone 母带"]
    assert alias_queries("维也纳 音源") == ["vienna symphonic library 音源"]
    assert alias_queries("喷火 采样") == ["spitfire audio 采样"]
    assert alias_queries("巨兽 合成器") == ["massive 合成器"]
    assert alias_queries("血清 预设") == ["serum 预设"]

    # exact_only 无 context 规则：仅裸查询（可带修饰词）触发，带其它主题词不触发
    custom = {"香蕉": {"targets": ["BananaDAW"], "exact_only": True}}
    assert alias_queries("香蕉", aliases=custom) == ["bananadaw"]
    assert alias_queries("香蕉 4K", aliases=custom) == ["bananadaw 4k"]
    assert alias_queries("香蕉 牛奶", aliases=custom) == []


# ---------------------------------------------------------------- 内联查询操作符与 aclose
async def test_pipeline_inline_operators_exclude_phrase_pan_fmt_after(monkeypatch):
    from datetime import datetime, timezone

    from pansearch.core.models import PanType, RawHit

    hits = [
        RawHit(
            source="s", kind="tg", url="https://pan.baidu.com/s/1KEEP",
            title="Machine Learning 实战 4K 教程",
            shared_at=datetime(2025, 8, 1, tzinfo=timezone.utc),
        ),
        RawHit(
            source="s", kind="tg", url="https://pan.baidu.com/s/1EXCL",
            title="Machine Learning 零基础 4K 教程",
            shared_at=datetime(2025, 8, 1, tzinfo=timezone.utc),
        ),
        RawHit(
            source="s", kind="tg", url="https://pan.baidu.com/s/1ORDER",
            title="Learning Deep Machine 4K 教程",
            shared_at=datetime(2025, 8, 1, tzinfo=timezone.utc),
        ),
        RawHit(
            source="s", kind="tg", url="https://pan.baidu.com/s/1NOFMT",
            title="Machine Learning 实战 1080p",
            shared_at=datetime(2025, 8, 1, tzinfo=timezone.utc),
        ),
        RawHit(
            source="s", kind="tg", url="https://pan.baidu.com/s/1OLD",
            title="Machine Learning 实战 4K",
            shared_at=datetime(2024, 1, 1, tzinfo=timezone.utc),
        ),
        RawHit(
            source="s", kind="tg", url="https://pan.quark.cn/s/quark01",
            title="Machine Learning 实战 4K",
            shared_at=datetime(2025, 9, 1, tzinfo=timezone.utc),
        ),
        RawHit(
            source="s", kind="bt", url="magnet:?xt=urn:btih:0F0F45F06F13C55DF3384E4253FA6F69E99B73DF",
            title="Machine Learning 实战 4K",
            shared_at=datetime(2025, 9, 1, tzinfo=timezone.utc),
        ),
    ]
    adapter = StubAdapter({}, hits)
    monkeypatch.setattr(pipeline, "build_adapters", lambda names=None: [adapter])

    raw_q = '"Machine Learning" -零基础 pan:baidu,quark -pan:magnet fmt:4k after:2025-06'
    out = await search(raw_q, do_verify=False, alive_only=False, relax=False)

    assert adapter.calls == ["Machine Learning"], "发到源端的只能是干净正向词"
    assert out.keyword == raw_q
    assert {r.url for r in out.resources} == {
        "https://pan.baidu.com/s/1KEEP",
        "https://pan.quark.cn/s/quark01",
    }
    assert out.excluded_pruned == 4  # 1EXCL / 1ORDER / 1NOFMT / 1OLD

    # 与显式 types= 取交集
    out_baidu = await search(raw_q, types=[PanType.BAIDU], do_verify=False, alive_only=False, relax=False)
    assert [r.url for r in out_baidu.resources] == ["https://pan.baidu.com/s/1KEEP"]


async def test_pipeline_finish_reapplies_excludes_after_verify_title_hint(monkeypatch):
    from pansearch.core.models import RawHit

    class HintPool(StubPool):
        async def verify_all(self, resources, *, budget=0):
            for res in resources:
                res.title = "沙丘鹤 纪录片"
                res.titles.append("沙丘鹤 纪录片")
                res.verify = VerifyResult(status=Status.ALIVE, title_hint="沙丘鹤 纪录片")

    adapter = StubAdapter({}, [
        RawHit(source="s", kind="tg", url="https://pan.quark.cn/s/notitle01", title=None),
    ])
    monkeypatch.setattr(pipeline, "build_adapters", lambda names=None: [adapter])
    monkeypatch.setattr(pipeline, "VerifierPool", HintPool)

    out = await search("沙丘 -沙丘鹤", do_verify=True, alive_only=False, relax=False)
    assert out.resources == []
    assert out.excluded_pruned == 1


async def test_pipeline_cache_key_distinguishes_inline_operators(monkeypatch):
    adapter = StubAdapter({}, _quark_hits(2))
    monkeypatch.setattr(pipeline, "build_adapters", lambda names=None: [adapter])
    monkeypatch.setattr(pipeline, "sources_config", lambda: {"search_cache_ttl_seconds": 300})

    await search("沙丘", do_verify=False, alive_only=False, relax=False)
    await search("沙丘 -手游", do_verify=False, alive_only=False, relax=False)
    await search("沙丘 pan:baidu", do_verify=False, alive_only=False, relax=False)
    await search("沙丘 after:2025", do_verify=False, alive_only=False, relax=False)
    assert len(adapter.calls) == 4


async def test_pipeline_calls_adapter_aclose_on_completion_and_cancel(monkeypatch):
    closed = asyncio.Event()
    started = asyncio.Event()

    class ClosableAdapter(Adapter):
        name = "closable"
        kind = "pansou"

        def __init__(self, hang: bool = False):
            super().__init__({})
            self.hang = hang
            self.closed = False

        async def search(self, kw, client):
            started.set()
            if self.hang:
                await asyncio.Event().wait()
            return _quark_hits(1)

        async def aclose(self) -> None:
            self.closed = True
            closed.set()

    # 1. 正常结束调用 aclose
    a1 = ClosableAdapter(hang=False)
    monkeypatch.setattr(pipeline, "build_adapters", lambda names=None: [a1])
    await search("沙丘", do_verify=False, alive_only=False, relax=False)
    assert a1.closed is True

    # 2. 取消任务同样调用 aclose（换不同关键词避免命中查询级缓存）
    closed.clear()
    started.clear()
    a2 = ClosableAdapter(hang=True)
    monkeypatch.setattr(pipeline, "build_adapters", lambda names=None: [a2])
    task = asyncio.create_task(search("三体", do_verify=False, alive_only=False, relax=False))
    await asyncio.wait_for(started.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert a2.closed is True and closed.is_set()
