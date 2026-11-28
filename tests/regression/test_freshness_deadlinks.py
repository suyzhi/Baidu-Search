"""2026-09-30 回归测试：索引保鲜、永久死链、按需验活、同作品排序（全部离线）。

锁住的实测问题：
  * 频道清单里大小写重复的 9 对频道互相覆盖深挖游标，每轮重翻 100 页、索引不增长
  * 定时任务只深挖不抓最新，频道挖到底后新消息再也进不来（索引停在 9 月初）
  * 失效/无预览的频道每轮都重试
  * upsert 把"原样覆盖"算成新增（日志每轮"新增 2.4 万条"，总数只多几条）
  * 「三体」前 30 名里 13 条是同一条合集帖拆出来的链接
"""

from __future__ import annotations

import json
import time

import httpx
from fastapi.testclient import TestClient

from pansearch.ops import maintain, sweep
from pansearch.search import pipeline
from pansearch.web import server as webapp
from pansearch.parsing.dedupe import build_resources
from pansearch.core.models import RawHit, Status, VerifyResult
from pansearch.search.score import score_all, sort_resources, work_key
from pansearch.verify.cache import VerifyCache, dead_subset
from pansearch.index import (EMPTY_SKIP_STREAK, TgCrawler, TgIndex, TgMessage,
                               load_channels)
from pansearch.verify.pool import VerifierPool


def _msg(i, text="沙丘 4K", channel="ch", links=True):
    return TgMessage(channel, i, None, text,
                     [{"url": f"https://pan.quark.cn/s/f{i:010d}"}] if links else [])


class _FakeCrawler(TgCrawler):
    """按 before 返回预设页面；最新页（before=None）可以随轮次变化。"""

    def __init__(self, pages_by_before, **kw):
        super().__init__(pages_delay=0, **kw)
        self.pages_by_before = pages_by_before
        self.requested = []

    async def _page(self, client, channel, before):
        self.requested.append(before)
        msgs = self.pages_by_before.get(before, [])
        return msgs, "ok" if msgs else "empty"


def _page(ids, channel="ch"):
    return [_msg(i, channel=channel) for i in ids]


# ---------------------------------------------------------------- 频道清单与游标
def test_load_channels_dedupes_case_insensitively(tmp_path):
    f = tmp_path / "ch.txt"
    f.write_text("Quark_Movies\nfoo\nquark_movies\nFOO\nbar\n", encoding="utf-8")
    assert load_channels(f) == ["Quark_Movies", "foo", "bar"]


def test_default_channel_list_has_no_case_duplicates():
    names = load_channels()
    assert len({n.lower() for n in names}) == len(names)


def test_merging_case_variants_keeps_the_deeper_cursor(tmp_path):
    """原来 UPDATE OR REPLACE 让浅游标整行顶掉深游标，下一轮又从最新页重翻。"""
    idx = TgIndex(tmp_path / "tg.sqlite3")
    try:
        idx.upsert(_page(range(71004, 71010), channel="quark_movies"))
        idx.upsert(_page(range(73021, 73025), channel="Quark_Movies"))
        idx.mark_channel("quark_movies", newest=75036, oldest=71004)
        idx.mark_channel("Quark_Movies", newest=75036, oldest=73021)

        idx.normalize_channel_keys(["Quark_Movies"])
        state = idx.channel_state()
        assert set(state) == {"Quark_Movies"}
        assert state["Quark_Movies"]["oldest_id"] == 71004
        assert state["Quark_Movies"]["newest_id"] == 75036
        # 计数置空，下次抓取时按实际消息重新统计
        idx.mark_channel("Quark_Movies", None, None, added=(0, 0))
        assert idx.channel_state()["Quark_Movies"]["msg_count"] == 10
    finally:
        idx.close()


def test_merge_keeps_exhausted_flag_of_deeper_row(tmp_path):
    idx = TgIndex(tmp_path / "tg.sqlite3")
    try:
        idx.mark_channel("abc", newest=10, oldest=1, exhausted=True)
        idx.mark_channel("ABC", newest=12, oldest=8)
        idx.normalize_channel_keys(["ABC"])
        st = idx.channel_state()["ABC"]
        assert (st["newest_id"], st["oldest_id"], st["exhausted"]) == (12, 1, 1)
    finally:
        idx.close()


# ---------------------------------------------------------------- 写入计数
def test_upsert_counts_only_truly_new_messages(tmp_path):
    idx = TgIndex(tmp_path / "tg.sqlite3")
    try:
        assert idx.upsert_counted(_page([1, 2]) + [_msg(3, links=False)]) == (3, 2)
        assert idx.upsert(_page([1, 2])) == 0                  # 原样重翻不算新增
        idx.upsert([_msg(2, text="黑夏 改写了")])                # 改写照样更新正文
        assert idx.search("黑夏")[0]["msg_id"] == 2
        assert idx.stats()["messages"] == 3
    finally:
        idx.close()


def test_mark_channel_counts_incrementally(tmp_path):
    idx = TgIndex(tmp_path / "tg.sqlite3")
    try:
        idx.upsert(_page([1, 2]))
        idx.mark_channel("ch", 2, 1)                           # 首次：全量统计
        new = idx.upsert_counted(_page([3]) + [_msg(4, links=False)])
        idx.mark_channel("ch", 4, 3, added=new)
        st = idx.channel_state()["ch"]
        assert (st["msg_count"], st["link_count"]) == (4, 3)
    finally:
        idx.close()


# ---------------------------------------------------------------- 抓最新 + 缺口
async def test_latest_crawl_leaves_gap_and_fills_it_next_round(tmp_path):
    idx = TgIndex(tmp_path / "tg.sqlite3")
    try:
        idx.upsert(_page([10]))
        idx.mark_channel("ch", newest=10, oldest=10)
        pages = {None: _page([40, 41, 42]), 40: _page([30, 31]), 30: _page([20, 21]),
                 20: _page([9, 10, 11]), 50: _page([41, 42])}
        first = _FakeCrawler(pages, index=idx)
        await first.crawl(["ch"], pages=2)                     # 只够翻 2 页，没追平 10
        st = idx.channel_state()["ch"]
        assert (st["gap_hi"], st["gap_lo"]) == (30, 10)
        assert first.stats["gaps_opened"] == 1

        pages[None] = _page([50, 51])                          # 这期间又发了新消息
        second = _FakeCrawler(pages, index=idx)
        await second.crawl(["ch"], pages=5)
        assert second.requested == [30, 20, None, 50]           # 先补缺口，再抓最新
        st = idx.channel_state()["ch"]
        assert st["gap_hi"] is None and st["newest_id"] == 51
        assert idx.stats()["messages"] == 12
    finally:
        idx.close()


async def test_gap_is_kept_when_page_request_fails(tmp_path):
    idx = TgIndex(tmp_path / "tg.sqlite3")
    try:
        idx.mark_channel("ch", newest=50, oldest=1, gap=(30, 10))

        class Failing(_FakeCrawler):
            async def _page(self, client, channel, before):
                self.requested.append(before)
                return [], "http:429"

        crawler = Failing({}, index=idx)
        await crawler.crawl(["ch"], pages=3)
        assert crawler.requested == [30]                        # 缺口没补上就不去翻最新
        st = idx.channel_state()["ch"]
        assert (st["gap_hi"], st["gap_lo"]) == (30, 10)
        assert st["empty_streak"] == 0                          # 限流不算"频道为空"
    finally:
        idx.close()


async def test_empty_channel_is_paused_then_retried_daily(tmp_path):
    idx = TgIndex(tmp_path / "tg.sqlite3")
    try:
        for _ in range(EMPTY_SKIP_STREAK):
            await _FakeCrawler({}, index=idx).crawl(["gone"], pages=3)
        paused = _FakeCrawler({}, index=idx)
        stats = await paused.crawl(["gone"], pages=3)
        deepen = _FakeCrawler({}, index=idx)
        await deepen.crawl(["gone"], pages=3, deepen=True)
        assert paused.requested == [] and deepen.requested == []
        assert stats["skipped_empty"] == 1

        idx.conn.execute("UPDATE tg_channels SET last_crawl = ?", (time.time() - 2 * 86400,))
        retry = _FakeCrawler({None: _page([1])}, index=idx)
        await retry.crawl(["gone"], pages=3)
        assert retry.requested[0] is None
        assert idx.channel_state()["gone"]["empty_streak"] == 0  # 有消息了就恢复
    finally:
        idx.close()


# ---------------------------------------------------------------- 永久死链
def _quark(i, title="沙丘"):
    return build_resources([RawHit(source="t", kind="t", url=f"https://pan.quark.cn/s/d{i:010d}",
                                   title=title)])[0]


def test_dead_links_are_backfilled_from_cache_and_can_be_cleared(tmp_path):
    path = tmp_path / "v.sqlite3"
    cache = VerifyCache(path)
    cache.conn.execute("DROP TABLE dead_links")                # 模拟升级前的旧库
    cache.put("1AbCdEf", VerifyResult(status=Status.NOT_FOUND))            # 百度存裸 surl
    cache.put("quark:pan.quark.cn/s/x1", VerifyResult(status=Status.DEAD))
    cache.put("quark:pan.quark.cn/s/ok", VerifyResult(status=Status.ALIVE))
    cache.close()

    cache = VerifyCache(path)
    assert dead_subset(["baidu:1AbCdEf", "quark:pan.quark.cn/s/x1",
                        "quark:pan.quark.cn/s/ok"], path) == {"baidu:1AbCdEf",
                                                              "quark:pan.quark.cn/s/x1"}
    assert cache.clear_dead("baidu:1AbCdEf") == 1
    assert cache.clear_dead() == 1
    cache.close()
    cache = VerifyCache(path)                                   # 清空后不会再被回填
    assert cache.stats()["dead_links"] == 0
    cache.close()


async def test_pool_marks_fresh_dead_results_permanently(tmp_path):
    cache = VerifyCache(tmp_path / "v.sqlite3")
    pool = VerifierPool(cfg={"retries": 0}, cache=cache)
    await pool.__aenter__()
    await pool._client.aclose()
    pool._client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"status": 404, "code": 41006})))
    try:
        dead, unknown = _quark(1), _quark(2)
        await pool.verify(dead)
        assert dead.status is Status.NOT_FOUND and cache.is_dead(dead.key)

        pool._client = httpx.AsyncClient(transport=httpx.MockTransport(
            lambda r: httpx.Response(500, text="oops")))
        await pool.verify(unknown)
        assert not cache.is_dead(unknown.key)                   # 说不准的不算失效
    finally:
        await pool.__aexit__()
        cache.close()


def test_prepare_drops_known_dead_before_scoring(tmp_path):
    path = tmp_path / "v.sqlite3"
    cache = VerifyCache(path)
    cache.mark_dead(_quark(1).key, VerifyResult(status=Status.DEAD))
    cache.close()
    hits = [RawHit(source="t", kind="t", url=f"https://pan.quark.cn/s/d{i:010d}", title="沙丘")
            for i in (1, 2)]
    outcome = pipeline.SearchOutcome(keyword="沙丘")
    pipeline._prepare(outcome, hits, [], None, True, dead_db=path)
    assert [r.key for r in outcome.resources] == [_quark(2).key]
    assert outcome.dead_skipped == 1
    outcome = pipeline.SearchOutcome(keyword="沙丘")
    pipeline._prepare(outcome, hits, [], None, True, dead_db=None)   # 看全部时不跳过
    assert len(outcome.resources) == 2


# ---------------------------------------------------------------- 同作品排序
def test_same_work_links_move_behind_other_works():
    same = "1. 沙丘：预言（2024）第1季 2. 军舰岛（2017） 3. 万里归省"
    resources = [_quark(1, same), _quark(2, same), _quark(3, same),
                 _quark(4, "沙丘：预言 第一季 4K SDR"), _quark(5, "沙丘：预言 (2024) S01 REMUX")]
    for r in resources:
        r.verify = VerifyResult(status=Status.ALIVE)
    score_all(resources, "沙丘 预言")
    for r in resources:
        r.score = 1.0                                           # 分数相同，只看分组效果
    order = [int(r.key[-2:]) for r in sort_resources(resources)]
    assert order == [1, 4, 5, 2, 3]
    assert [int(r.key[-2:]) for r in sort_resources(resources, diversify=False)] == [1, 2, 3, 4, 5]


def test_diversify_never_crosses_tiers():
    """同作品的第二条仍然排在所有低一档（未确认 / 低相关）结果之前。"""
    a1, a2, b = _quark(1, "沙丘 预言 4K"), _quark(2, "沙丘 预言 4K"), _quark(3, "沙丘 预言 1080P")
    a1.verify = a2.verify = VerifyResult(status=Status.ALIVE)
    b.verify = VerifyResult(status=Status.UNCHECKED)
    score_all([a1, a2, b], "沙丘 预言")
    assert [r.key for r in sort_resources([b, a2, a1])][-1] == b.key


def test_work_key_is_conservative():
    assert work_key(_quark(1, "沙丘：预言 更新至04集")) != work_key(_quark(2, "沙丘：预言 更新至05集"))
    assert work_key(_quark(1, "《沙丘：预言》全6集")) == work_key(_quark(2, "沙丘 预言 全6集"))
    assert work_key(_quark(1, "夸克")) is None


# ---------------------------------------------------------------- 按需验活
class _FakePool:
    def __init__(self, cache=None):
        self.seen = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def verify_all(self, resources, *, budget=0):
        for r in resources:
            self.seen.append(r.key)
            r.verify = VerifyResult(status=Status.NOT_FOUND if "dead" in r.key else Status.ALIVE)


def test_api_verify_returns_statuses_in_request_order(monkeypatch):
    monkeypatch.setattr(webapp, "VerifierPool", _FakePool)
    monkeypatch.setattr(webapp, "shared_cache", lambda: None)
    client = TestClient(webapp.app)
    resp = client.post("/api/verify", json={"items": [
        {"url": "https://pan.quark.cn/s/dead01"},
        {"url": "https://example.com/not-a-pan"},
        {"url": "https://pan.baidu.com/s/1AbCdEfGh", "pwd": "abcd"},
    ]})
    assert resp.status_code == 200
    got = resp.json()["results"]
    assert [r["status"] for r in got] == ["not_found", "unchecked", "alive"]
    assert got[0]["url"] == "https://pan.quark.cn/s/dead01"

    too_many = {"items": [{"url": f"https://pan.quark.cn/s/{i}"} for i in range(61)]}
    assert client.post("/api/verify", json=too_many).status_code == 422


def test_index_html_verifies_revealed_results():
    html = webapp.INDEX_HTML.read_text(encoding="utf-8")
    js = (webapp.STATIC_DIR / "app.js").read_text(encoding="utf-8")
    assert "/static/app.js" in html
    assert "fetch('/api/verify'" in js
    assert "shown += PAGE; renderResults(); verifyShown();" in js


def test_web_search_is_logged_for_sweep(tmp_path, monkeypatch):
    cache = VerifyCache(tmp_path / "v.sqlite3")

    async def fake_search(kw, **kwargs):
        return pipeline.SearchOutcome(keyword=kw)

    monkeypatch.setattr(webapp, "run_search", fake_search)
    monkeypatch.setattr(webapp, "shared_cache", lambda: cache)
    client = TestClient(webapp.app)
    assert "complete" in client.get("/api/search/stream", params={"kw": "三体"}).text
    assert sweep.popular_keywords(cache) == ["三体"]
    cache.close()


# ---------------------------------------------------------------- 死链巡检
class _SweepPool:
    def __init__(self, cache):
        self.cache = cache

    def supports(self, pan_type):
        return True

    def cached_result(self, res):
        return self.cache.get(res.key, res.pwd)


def test_sweep_picks_top_unverified_links_of_popular_keywords(tmp_path):
    idx = TgIndex(tmp_path / "tg.sqlite3")
    cache = VerifyCache(tmp_path / "v.sqlite3")
    try:
        idx.upsert([_msg(1, "沙丘 预言 4K"), _msg(2, "沙丘 预言 1080P"), _msg(3, "沙丘 预言 全集"),
                    _msg(4, "三体 全集")])
        for _ in range(3):
            cache.log_search("沙丘 预言", 10, 5)
        cache.log_search("很久以前搜过", 1, 1)
        cache.conn.execute("UPDATE search_log SET ts = ? WHERE kw = '很久以前搜过'",
                           (time.time() - 90 * 86400,))
        key = lambda i: f"quark:pan.quark.cn/s/f{i:010d}"
        cache.put(key(1), VerifyResult(status=Status.ALIVE))            # 刚验过
        cache.mark_dead(key(2), VerifyResult(status=Status.DEAD))       # 已知死链

        kws = sweep.popular_keywords(cache)
        assert kws == ["沙丘 预言"]
        picked = sweep.sweep_candidates(_SweepPool(cache), kws, limit=10, index=idx)
        assert [r.key for r in picked] == [key(3)]
    finally:
        idx.close()
        cache.close()


async def test_sweep_respects_daily_cap(tmp_path, monkeypatch):
    state = tmp_path / "sweep.json"
    monkeypatch.setattr(sweep, "SWEEP_STATE_PATH", state)
    from datetime import datetime
    state.write_text(json.dumps({"date": datetime.now().strftime("%Y-%m-%d"), "checked": 3000}))
    rep = await sweep.run_sweep(limit=150, daily_cap=3000)
    assert "每日上限" in rep["skipped"]
