"""Telegram 频道索引测试（离线，用真实页面片段做 fixture）。"""

from __future__ import annotations

from pansearch.index import TgIndex, TgMessage, load_channels, parse_channel_page

# 取自 t.me/s/ 真实页面的结构片段（保留关键 class 与 data-post）
PAGE = """
<div class="tgme_widget_message_wrap js-widget_message_wrap">
  <div class="tgme_widget_message text_not_supported_wrap js-widget_message"
       data-post="Netdisk_Movies/5094" data-view="eyJ4IjoxfQ==">
    <div class="tgme_widget_message_bubble">
      <div class="tgme_widget_message_text js-message_text" dir="auto">
        资源名称：沙丘：预言 (2024) 4K HDR 内封简中<br/>
        链接：https://pan.baidu.com/s/1etZdVXAv3tJBuk42BpmujA 提取码: hvdw
      </div>
      <div class="tgme_widget_message_footer">
        <time datetime="2026-09-11T10:00:00+00:00">Sep 11</time>
      </div>
    </div>
  </div>
</div>
<div class="tgme_widget_message_wrap js-widget_message_wrap">
  <div class="tgme_widget_message text_not_supported_wrap js-widget_message"
       data-post="Netdisk_Movies/5093">
    <div class="tgme_widget_message_bubble">
      <div class="tgme_widget_message_text js-message_text" dir="auto">
        三体 全集 https://pan.quark.cn/s/251cd20497e6 和
        https://115cdn.com/s/swwfcbh3wrb 密码 p9f2
      </div>
      <time datetime="2026-09-10T08:30:00+00:00">Sep 10</time>
    </div>
  </div>
</div>
<div class="tgme_widget_message_wrap">
  <div class="tgme_widget_message" data-post="Netdisk_Movies/5092">
    <div class="tgme_widget_message_text js-message_text">这条没有任何网盘链接，只是闲聊</div>
  </div>
</div>
"""


def test_parse_channel_page_extracts_messages():
    msgs = parse_channel_page(PAGE, "Netdisk_Movies")
    assert [m.msg_id for m in msgs] == [5094, 5093, 5092]
    assert all(m.channel == "Netdisk_Movies" for m in msgs)


def test_parse_extracts_links_and_passwords():
    msgs = {m.msg_id: m for m in parse_channel_page(PAGE, "ch")}
    first = msgs[5094]
    assert len(first.links) == 1
    assert first.links[0]["url"] == "https://pan.baidu.com/s/1etZdVXAv3tJBuk42BpmujA"
    assert first.links[0]["pwd"] == "hvdw"
    assert first.posted_at == "2026-09-11T10:00:00+00:00"

    second = msgs[5093]
    urls = {l["url"] for l in second.links}
    assert urls == {"https://pan.quark.cn/s/251cd20497e6", "https://115cdn.com/s/swwfcbh3wrb"}
    p115 = next(l for l in second.links if "115" in l["url"])
    assert p115["pwd"] == "p9f2"


def test_message_without_links_is_still_indexed():
    msgs = {m.msg_id: m for m in parse_channel_page(PAGE, "ch")}
    assert msgs[5092].links == []
    assert "闲聊" in msgs[5092].text


def test_parse_empty_page():
    assert parse_channel_page("<html><body>no messages</body></html>", "ch") == []


def test_message_channel_uses_requested_name_not_data_post():
    """回归：data-post 的大小写/别名与配置不一致，照抄会把消息存到别的键下。

    实测 data-post 是 `Baidu_Netdisk`，而配置里写的是 `Baidu_netdisk`，
    结果该频道在频道表里显示 0 条消息、深度统计也失真。
    """
    page = '<div class="tgme_widget_message" data-post="Baidu_Netdisk/777">' \
           '<div class="tgme_widget_message_text js-message_text">沙丘 4K</div></div>'
    msgs = parse_channel_page(page, "Baidu_netdisk")
    assert [m.channel for m in msgs] == ["Baidu_netdisk"]


def test_forwarded_message_does_not_hijack_channel_key():
    """转发消息的 data-post 指向原频道，也不能改归属。"""
    page = '<div class="tgme_widget_message" data-post="kfcfoodcourt/1">' \
           '<div class="tgme_widget_message_text js-message_text">三体</div></div>'
    msgs = parse_channel_page(page, "yunpanx")
    assert msgs[0].channel == "yunpanx"


# ---------------------------------------------------------------- 索引
def make_index(tmp_path) -> TgIndex:
    return TgIndex(tmp_path / "tg.sqlite3")


def test_index_upsert_and_search(tmp_path):
    idx = make_index(tmp_path)
    msgs = parse_channel_page(PAGE, "Netdisk_Movies")
    assert idx.upsert(msgs) == 3
    idx.mark_channel("Netdisk_Movies", newest=5094, oldest=5092)

    rows = idx.search("沙丘")
    assert len(rows) == 1
    assert rows[0]["msg_id"] == 5094
    assert rows[0]["links"][0]["pwd"] == "hvdw"
    idx.close()


def test_index_search_multiterm_ranks_by_hit_count(tmp_path):
    idx = make_index(tmp_path)
    idx.upsert([
        TgMessage(channel="a", msg_id=1, posted_at=None, text="沙丘 4K HDR 全集",
                  links=[{"url": "https://pan.baidu.com/s/1AAA", "pwd": None}]),
        TgMessage(channel="b", msg_id=2, posted_at=None, text="沙丘 纪录片",
                  links=[{"url": "https://pan.baidu.com/s/1BBB", "pwd": None}]),
        TgMessage(channel="c", msg_id=3, posted_at=None, text="完全无关",
                  links=[{"url": "https://pan.baidu.com/s/1CCC", "pwd": None}]),
    ])
    rows = idx.search("沙丘 4K")
    assert [r["msg_id"] for r in rows] == [1, 2]      # 命中两词的排前面，无关的不返回
    idx.close()


def test_index_search_subject_term_is_never_crowded_out(tmp_path):
    """回归（核心 bug）：多词查询是 OR 语义，只含限定词的消息会挤满 LIMIT。

    实测「SolidWorks 破解」400 条里含 subject 的只有 **2** 条，
    只含「破解」的有 399 条；按命中词数排序时主题词命中的消息一条都剩不下。
    """
    idx = make_index(tmp_path)
    idx.upsert([
        TgMessage(channel=f"noise{i}", msg_id=i, posted_at=None, text=f"4K HDR 通用内容 {i}",
                  links=[{"url": f"https://pan.quark.cn/s/noise{i:010d}", "pwd": None}])
        for i in range(50)
    ] + [
        TgMessage(channel="real", msg_id=999, posted_at=None, text="沙丘 纪录片",
                  links=[{"url": "https://pan.quark.cn/s/subject0001", "pwd": None}]),
    ])
    rows = idx.search("沙丘 4K HDR", limit=10)
    assert rows[0]["msg_id"] == 999, "主题词命中的消息必须永远排在只含限定词的消息前面"
    idx.close()


def test_is_empty(tmp_path):
    idx = make_index(tmp_path)
    assert idx.is_empty() is True
    idx.upsert([TgMessage(channel="a", msg_id=1, posted_at=None, text="随便")])
    assert idx.is_empty() is False
    idx.close()


def test_index_upsert_is_idempotent(tmp_path):
    idx = make_index(tmp_path)
    msgs = parse_channel_page(PAGE, "ch")
    idx.upsert(msgs)
    idx.upsert(msgs)                                   # 同一批再写一次
    assert idx.stats()["messages"] == 3
    idx.close()


def test_tg_digest_links_get_their_own_title():
    """回归（核心 bug 的更深根因）：合集帖里每个链接只该拿自己那段前文当标题。

    实测一条 21 个链接的合集帖，搜「SolidWorks」时 21 个链接全被判相关
    （「iSkysoft PDF Editor」「AG视频解析」…）—— 就因为整条消息里出现过
    "SolidWorks"。按链接取局部标题后，只有真正那条留下。
    """
    from pansearch.adapters.telegram import TelegramAdapter

    text = ("会声会影软件及教程 https://www.aliyundrive.com/s/AAAA "
            "iSkysoft PDF Editor PDF转WORD工具 https://www.aliyundrive.com/s/BBBB "
            "常用软件（MATLAB、AutoCAD、SolidWorks、CATIA） https://www.aliyundrive.com/s/CCCC "
            "Solidworks视频教程 https://www.aliyundrive.com/s/DDDD")

    assert "PDF Editor" in TelegramAdapter._local_title(
        text, "https://www.aliyundrive.com/s/BBBB", "SolidWorks")
    assert "SolidWorks" in TelegramAdapter._local_title(
        text, "https://www.aliyundrive.com/s/CCCC", "SolidWorks")

    rows = [{
        "channel": "c", "msg_id": 1, "posted_at": None, "text": text,
        "links": [{"url": f"https://www.aliyundrive.com/s/{x}", "pwd": None}
                  for x in ("AAAA", "BBBB", "CCCC", "DDDD")],
    }]
    hits = TelegramAdapter._to_hits(rows, "SolidWorks")
    titles = {h.url.rsplit("/", 1)[-1]: (h.title or "").lower() for h in hits}
    assert "solidworks" in titles["CCCC"]
    assert "solidworks" in titles["DDDD"]
    assert "solidworks" not in titles["BBBB"], "PDF Editor 那条不该带上别人的主题词"


def test_tg_local_title_falls_back_when_link_not_in_text():
    from pansearch.adapters.telegram import TelegramAdapter

    assert TelegramAdapter._local_title("没有任何链接的正文", "https://x/y", "k") is None


def test_index_tracks_oldest_for_deepening(tmp_path):
    idx = make_index(tmp_path)
    idx.upsert(parse_channel_page(PAGE, "ch"))
    idx.mark_channel("ch", newest=5094, oldest=5092)
    assert idx.oldest_id("ch") == 5092

    # 继续向历史翻页：oldest 应该变小，newest 保持
    idx.upsert([TgMessage(channel="ch", msg_id=5000, posted_at=None, text="更早的消息")])
    idx.mark_channel("ch", newest=5000, oldest=5000)
    assert idx.oldest_id("ch") == 5000
    idx.close()


def test_index_stats(tmp_path):
    idx = make_index(tmp_path)
    idx.upsert(parse_channel_page(PAGE, "Netdisk_Movies"))
    idx.mark_channel("Netdisk_Movies", newest=5094, oldest=5092)
    info = idx.stats()
    assert info["messages"] == 3
    assert info["messages_with_links"] == 2
    assert info["channels_indexed"] == 1
    idx.close()


def test_search_empty_index_returns_nothing(tmp_path):
    idx = make_index(tmp_path)
    assert idx.search("沙丘") == []
    assert idx.search("") == []
    idx.close()


def test_normalize_channel_keys_merges_case_mismatch(tmp_path):
    """历史遗留的大小写不一致键要能被归并到配置里的标准名。"""
    idx = make_index(tmp_path)
    idx.upsert([
        TgMessage(channel="Baidu_Netdisk", msg_id=1, posted_at=None,
                  text="沙丘", links=[{"url": "https://pan.baidu.com/s/1AAA", "pwd": None}]),
        TgMessage(channel="dianying4K", msg_id=2, posted_at=None,
                  text="三体", links=[{"url": "https://pan.baidu.com/s/1BBB", "pwd": None}]),
    ])
    idx.mark_channel("Baidu_Netdisk", 1, 1)
    idx.mark_channel("dianying4K", 2, 2)

    moved = idx.normalize_channel_keys(["Baidu_netdisk", "dianying4k", "other"])
    assert moved == 4                                   # 两张表各 2 行

    channels = {r[0] for r in idx.conn.execute("SELECT DISTINCT channel FROM tg_messages")}
    assert channels == {"Baidu_netdisk", "dianying4k"}
    assert idx.oldest_id("Baidu_netdisk") == 1
    assert idx.stats()["messages"] == 2
    idx.close()


def test_normalize_channel_keys_handles_pk_collision(tmp_path):
    """归并时若同一 msg_id 在两个键下都有，不能因主键冲突而失败。"""
    idx = make_index(tmp_path)
    idx.upsert([
        TgMessage(channel="Q_dongman", msg_id=5, posted_at=None, text="旧"),
        TgMessage(channel="Q_dongman".lower() if False else "q_dongman",
                  msg_id=5, posted_at=None, text="新"),
    ])
    idx.normalize_channel_keys(["Q_dongman"])
    rows = idx.conn.execute("SELECT channel, text FROM tg_messages").fetchall()
    assert len(rows) == 1
    assert rows[0][0] == "Q_dongman"
    idx.close()


# ---------------------------------------------------------------- 频道清单
def test_load_channels_parses_comments_and_blanks(tmp_path):
    f = tmp_path / "ch.txt"
    f.write_text(
        "# 注释行\n\nNetdisk_Movies\n  bdwpzhpd  \n@ucquark\n# 另一个注释\nNetdisk_Movies\n",
        encoding="utf-8",
    )
    assert load_channels(f) == ["Netdisk_Movies", "bdwpzhpd", "ucquark"]


def test_default_channel_list_exists_and_is_big():
    channels = load_channels()
    assert len(channels) >= 80, "内置 TG 频道清单不应少于 80 个"
    assert "Netdisk_Movies" in channels
    assert all(not c.startswith("@") for c in channels)


def test_default_channel_file_has_no_raw_case_duplicates():
    """config/tg_channels.txt 原文自身也不应残留大小写重复行。"""
    from pansearch.index.parser import DEFAULT_CHANNELS_FILE

    raw_names = [
        line.split("#", 1)[0].strip().lstrip("@")
        for line in DEFAULT_CHANNELS_FILE.read_text(encoding="utf-8").splitlines()
    ]
    raw_names = [n for n in raw_names if n]
    assert len({n.lower() for n in raw_names}) == len(raw_names)


# ---------------------------------------------------------------- 只读模式、并发、统计与健壮性
def test_read_only_missing_db_raises_file_not_found(tmp_path):
    import pytest

    missing = tmp_path / "nested" / "nope.sqlite3"
    with pytest.raises(FileNotFoundError):
        TgIndex(missing, read_only=True)
    assert not missing.parent.exists(), "read_only=True 缺失库时不该建目录或建文件"


def test_read_only_skips_ddl_and_reads_under_concurrent_writer(tmp_path):
    import sqlite3

    import pytest

    db = tmp_path / "ro.sqlite3"
    with TgIndex(db) as writer:
        writer.upsert(parse_channel_page(PAGE, "Netdisk_Movies"))
        writer.mark_channel("Netdisk_Movies", newest=5094, oldest=5092)

        # 另一个连接持有未提交写事务（BEGIN IMMEDIATE），只读连接必须零 DDL、不阻塞
        writer.conn.execute("BEGIN IMMEDIATE")
        writer.conn.execute(
            "INSERT INTO tg_meta(key, value) VALUES ('lock_test', '1')"
        )
        try:
            with TgIndex(db, read_only=True) as ro:
                assert ro.read_only is True
                assert ro.fts_ready() is True
                rows = ro.search("沙丘")
                assert len(rows) == 1 and rows[0]["msg_id"] == 5094
                assert ro.stats(fast=True)["messages"] == 3
                with pytest.raises(sqlite3.OperationalError):
                    ro.conn.execute("INSERT INTO tg_meta(key, value) VALUES ('x', 'y')")
                ro.interrupt()
        finally:
            writer.conn.commit()


def test_stats_fast_uses_tg_channels_and_falls_back_when_incomplete(tmp_path):
    with TgIndex(tmp_path / "fast.sqlite3") as idx:
        assert idx.stats(fast=True)["messages"] == 0
        idx.upsert(parse_channel_page(PAGE, "Netdisk_Movies"))
        # tg_channels 尚未写时自动回退精确计数
        assert idx.stats(fast=True)["messages"] == 3
        idx.mark_channel("Netdisk_Movies", newest=5094, oldest=5092)
        fast = idx.stats(fast=True)
        exact = idx.stats(fast=False)
        assert fast["messages"] == exact["messages"] == 3
        assert fast["messages_with_links"] == exact["messages_with_links"] == 2
        assert fast["channels_indexed"] == exact["channels_indexed"] == 1


def test_upsert_counted_tracks_link_delta_on_message_edits(tmp_path):
    with TgIndex(tmp_path / "delta.sqlite3") as idx:
        m1 = TgMessage("ch", 1, None, "无链接消息", [])
        m2 = TgMessage("ch", 2, None, "有链接消息", [{"url": "https://pan.quark.cn/s/a1", "pwd": None}])
        added = idx.upsert_counted([m1, m2])
        assert added == (2, 1)
        idx.mark_channel("ch", newest=2, oldest=1, added=added)

        # 编辑已有无链接消息 -> 补上链接：new=0, delta_links=+1
        edit_add = idx.upsert_counted([
            TgMessage("ch", 1, None, "补了链接", [{"url": "https://pan.quark.cn/s/a2", "pwd": None}])
        ])
        assert edit_add == (0, 1)
        idx.mark_channel("ch", newest=2, oldest=1, added=edit_add)
        assert idx.channel_state()["ch"]["link_count"] == 2

        # 编辑已有含链接消息 -> 删掉链接：new=0, delta_links=-1
        edit_del = idx.upsert_counted([TgMessage("ch", 2, None, "链接被删", [])])
        assert edit_del == (0, -1)
        idx.mark_channel("ch", newest=2, oldest=1, added=edit_del)
        assert idx.channel_state()["ch"]["link_count"] == 1


def test_normalize_channel_keys_is_guarded_after_first_pass(tmp_path):
    with TgIndex(tmp_path / "norm.sqlite3") as idx:
        idx.upsert([TgMessage("ch", 1, None, "hi", [])])
        idx.mark_channel("ch", 1, 1)
        assert idx.normalize_channel_keys(["ch"]) == 0
        # 直接塞入一个未记录在 tg_channels 里的旧大小写行，验证守卫确实跳过了全表扫描
        idx.conn.execute(
            "INSERT INTO tg_messages (channel, msg_id, text, links, indexed_at)"
            " VALUES ('CH', 99, 'x', '[]', 0)"
        )
        idx.conn.commit()
        assert idx.normalize_channel_keys(["ch"]) == 0
        # 清单变更或 force=True 时立即触发归并
        assert idx.normalize_channel_keys(["ch"], force=True) == 1


def test_search_fts_operational_error_logs_warning_without_like_fallback(tmp_path, monkeypatch, caplog):
    import logging
    import sqlite3

    import pytest

    from pansearch.index import search as idx_search

    with TgIndex(tmp_path / "err.sqlite3") as idx:
        idx.upsert(parse_channel_page(PAGE, "Netdisk_Movies"))

        class _LockedConn:
            def execute(self, *args, **kwargs):
                raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(idx, "_search_like", lambda *a: pytest.fail("锁错误绝不能回退 LIKE"))
        monkeypatch.setattr(
            idx, "_search_fts",
            lambda terms, subjects, limit: idx_search.search_fts(_LockedConn(), terms, subjects, limit),
        )
        with caplog.at_level(logging.WARNING, logger="pansearch"):
            assert idx.search("沙丘") == []
        assert "database is locked" in caplog.text


def test_term_idf_is_thread_safe_and_isolated_across_dbs(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from pansearch.index import text as idx_text

    db1 = tmp_path / "db1.sqlite3"
    db2 = tmp_path / "db2.sqlite3"
    with TgIndex(db1) as i1, TgIndex(db2) as i2:
        # db1: "沙丘" 在 10 条里只出现 1 次（高 IDF）
        i1.upsert([
            TgMessage("c", 1, None, "沙丘 4K", [{"url": "https://pan.quark.cn/s/a1", "pwd": None}]),
            *[
                TgMessage("c", k, None, f"其他资源 {k}", [{"url": f"https://pan.quark.cn/s/b{k}", "pwd": None}])
                for k in range(2, 11)
            ],
        ])
        # db2: "沙丘" 在 10 条里每条都出现（低 IDF）
        i2.upsert([
            TgMessage("c", k, None, f"沙丘 合集 {k}", [{"url": f"https://pan.quark.cn/s/c{k}", "pwd": None}])
            for k in range(1, 11)
        ])

    idx_text.reset_cache()
    try:
        def query_pair(n: int):
            p = db1 if n % 2 == 0 else db2
            return (n % 2, idx_text.term_idf("沙丘", path=p))

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(query_pair, range(40)))

        v1 = {val for tag, val in results if tag == 0}
        v2 = {val for tag, val in results if tag == 1}
        assert len(v1) == 1 and len(v2) == 1
        idf1, idf2 = next(iter(v1)), next(iter(v2))
        assert idf1 is not None and idf2 is not None
        assert idf1 > idf2
    finally:
        idx_text.reset_cache()


def test_rows_to_hits_public_helper_and_clean_store_exports():
    from pansearch.index import parser as idx_parser
    from pansearch.index import store as idx_store

    assert all(not name.startswith("_") for name in idx_store.__all__)

    text = (
        "软件A https://www.aliyundrive.com/s/AAAA "
        "SolidWorks 教程 https://www.aliyundrive.com/s/BBBB"
    )
    rows = [{
        "channel": "ch",
        "msg_id": 42,
        "posted_at": "2026-09-11T10:00:00Z",
        "text": text,
        "links": [
            {"url": "https://www.aliyundrive.com/s/AAAA", "pwd": None},
            {"url": "https://www.aliyundrive.com/s/BBBB", "pwd": "1234"},
        ],
    }]
    hits = idx_parser.rows_to_hits(rows, "SolidWorks")
    assert len(hits) == 2
    assert hits[1].pwd == "1234"
    assert "SolidWorks" in (hits[1].title or "")
    assert "SolidWorks" not in (hits[0].title or "")
    assert hits[0].shared_at is not None and hits[0].shared_at.year == 2026

    custom = idx_parser.rows_to_hits(rows, "SolidWorks", local_title_fn=lambda *a: "CUSTOM")
    assert all(h.title == "CUSTOM" for h in custom)


async def test_crawler_429_retry_after_and_gather_exception_accounting(tmp_path, caplog):
    import logging

    import httpx

    from pansearch.index import TgCrawler

    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "0.02"})
        return httpx.Response(200, text=PAGE)

    with TgIndex(tmp_path / "crawl.sqlite3") as idx:
        crawler = TgCrawler(index=idx, pages_delay=0)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with caplog.at_level(logging.WARNING, logger="pansearch"):
                msgs, status = await crawler._page(client, "Netdisk_Movies", None)
        assert status == "ok" and len(msgs) == 3
        assert crawler.stats.get("rate_limited") == 1
        assert crawler._cooldown_until > 0
        assert "429" in caplog.text

        # gather 里的未捕获异常必须记入 stats["errors"] 并写告警日志
        class _BoomCrawler(TgCrawler):
            async def crawl_channel(self, *args, **kwargs):
                raise RuntimeError("boom-channel")

        boom = _BoomCrawler(index=idx, pages_delay=0)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="pansearch"):
            stats = await boom.crawl(["Netdisk_Movies"], pages=1)
        assert stats["errors"] == 1
        assert "boom-channel" in caplog.text


async def test_crawler_bottom_backoff_valuable_and_zero_link_throttle(tmp_path, caplog):
    import logging
    import time

    from pansearch.index import (
        EMPTY_MAX_RETRY_SECONDS,
        EMPTY_RETRY_SECONDS,
        TgCrawler,
        empty_retry_seconds,
    )

    # 指数退避曲线：1d -> 2d -> 4d -> 7d 封顶
    assert empty_retry_seconds(2) == 0.0
    assert empty_retry_seconds(3) == EMPTY_RETRY_SECONDS
    assert empty_retry_seconds(4) == 2 * EMPTY_RETRY_SECONDS
    assert empty_retry_seconds(5) == 4 * EMPTY_RETRY_SECONDS
    assert empty_retry_seconds(6) == EMPTY_MAX_RETRY_SECONDS
    assert empty_retry_seconds(20) == EMPTY_MAX_RETRY_SECONDS

    with TgIndex(tmp_path / "sched.sqlite3") as idx:
        # 1) latest crawl 遇到 bottom=True 时不能开幽灵缺口
        idx.upsert([TgMessage("trunc", 10, None, "old", [{"url": "https://pan.quark.cn/s/x1", "pwd": None}])])
        idx.mark_channel("trunc", newest=10, oldest=10)

        class _TruncCrawler(TgCrawler):
            async def _page(self, client, channel, before):
                if before is None:
                    return [TgMessage(channel, 20, None, "new", [{"url": "https://pan.quark.cn/s/x2", "pwd": None}])], "ok"
                return [], "empty"  # 历史被截断，20 之前为空 -> bottom=True

        tc = _TruncCrawler(index=idx, pages_delay=0)
        await tc.crawl(["trunc"], pages=5)
        st = idx.channel_state()["trunc"]
        assert st["gap_hi"] is None and tc.stats.get("gaps_opened", 0) == 0
        assert tc.stats.get("caught_up") == 1

        # 2) 高产出频道连续空页暂停 -> paused_valuable 计数 + 告警
        # 3) 长期 0 链频道（msg_count>=500, link_count==0）24h 内抓最新降频跳过
        now = time.time()
        idx.conn.execute(
            "INSERT INTO tg_channels (channel, newest_id, oldest_id, msg_count, last_crawl,"
            " last_status, link_count, exhausted, empty_streak)"
            " VALUES ('valuable', 100, 1, 500, ?, 'empty', 200, 0, 3)",
            (now - 60,),
        )
        idx.conn.execute(
            "INSERT INTO tg_channels (channel, newest_id, oldest_id, msg_count, last_crawl,"
            " last_status, link_count, exhausted, empty_streak)"
            " VALUES ('chatty', 600, 1, 600, ?, 'ok', 0, 0, 0)",
            (now - 3600,),
        )
        idx.conn.commit()

        requested: list[str] = []

        class _SpyCrawler(TgCrawler):
            async def _page(self, client, channel, before):
                requested.append(channel)
                return [], "ok"

        spy = _SpyCrawler(index=idx, pages_delay=0)
        with caplog.at_level(logging.WARNING, logger="pansearch"):
            stats = await spy.crawl(["valuable", "chatty"], pages=1)
        assert requested == []
        assert stats["skipped_empty"] == 1
        assert stats["paused_valuable"] == 1
        assert stats["skipped_zero_link"] == 1
        assert "valuable" in caplog.text

        # 超过 24 小时后，零链频道重新允许抓最新
        idx.conn.execute("UPDATE tg_channels SET last_crawl = ? WHERE channel = 'chatty'", (now - 90000,))
        idx.conn.commit()
        spy2 = _SpyCrawler(index=idx, pages_delay=0)
        await spy2.crawl(["chatty"], pages=1)
        assert requested == ["chatty"]


def test_upsert_on_conflict_zero_fts_orphans_and_optimize(tmp_path):
    """回归：重复 upsert 同一 (channel, msg_id) 不能在 FTS5 产生幽灵行，且 optimize_fts/pool 工作正常。"""
    from pansearch.index.store import acquire_readonly, close_readonly_pool, release_readonly

    db = tmp_path / "fts_health.sqlite3"
    with TgIndex(db) as idx:
        msg1 = TgMessage("ch", 1, "2026-01-01T00:00:00Z", "沙丘 4K 第一版",
                         [{"url": "https://pan.quark.cn/s/aaaa1111", "pwd": None}])
        msg2 = TgMessage("ch", 1, "2026-01-02T00:00:00Z", "沙丘 4K 更新版",
                         [{"url": "https://pan.quark.cn/s/aaaa1111", "pwd": None}])
        idx.upsert([msg1])
        idx.upsert([msg2])
        idx.upsert([msg2])

        h = idx.fts_health()
        assert h["total_docs"] == 1
        assert h["fts_docs"] == 1
        assert h["orphan_docs"] == 0

        res = idx.optimize_fts(rebuild=True)
        assert res["after"]["orphan_docs"] == 0
        assert res["after"]["segments"] <= 1

    # 只读连接池复用 + 清理
    ro, ident = acquire_readonly(db)
    try:
        rows = ro.search("沙丘 4K", limit=10)
        assert len(rows) == 1 and "更新版" in rows[0]["text"]
    finally:
        release_readonly(ro, ident)
    ro2, ident2 = acquire_readonly(db)
    assert ro2 is ro, "只读连接池应复用刚归还的连接"
    release_readonly(ro2, ident2)
    close_readonly_pool()


def test_rows_to_hits_cjk_compilation_and_bilingual_body_isolation():
    """多链接中文合集帖中的纯英文无关条目被隔离；单链英标+中正文保留全文上下文。"""
    from pansearch.index.parser import rows_to_hits

    # 1. 多链接中文合集帖：跳过纯英文无关兄弟条目 Raised.by.Wolves
    comp_row = {
        "channel": "games",
        "msg_id": 10,
        "posted_at": "2026-01-01T00:00:00Z",
        "text": (
            "刺客信条：英灵殿 豪华中文版 https://pan.quark.cn/s/valhalla01 "
            "Raised.by.Wolves.S01.1080p https://pan.quark.cn/s/wolves0002"
        ),
        "links": [
            {"url": "https://pan.quark.cn/s/valhalla01", "pwd": None},
            {"url": "https://pan.quark.cn/s/wolves0002", "pwd": None},
        ],
    }
    hits = rows_to_hits([comp_row], "刺客信条 英灵殿")
    assert [h.url for h in hits] == ["https://pan.quark.cn/s/valhalla01"]

    # 2. 单链接「纯英文短标题 + URL + 中文正文」：回退保留中文正文，防止被误当作纯英文译名豁免
    blog_row = {
        "channel": "nlp",
        "msg_id": 20,
        "posted_at": "2026-01-01T00:00:00Z",
        "text": "Bayesian GAN https://arxiv.org/abs/1705.09558 本文介绍后验分布的采样方法。",
        "links": [{"url": "https://arxiv.org/abs/1705.09558", "pwd": None}],
    }
    hits2 = rows_to_hits([blog_row], "鼓组 采样 合集")
    assert len(hits2) == 1
    assert "采样" in (hits2[0].title or "")


def test_verify_cache_get_many_batch_lookup(tmp_path):
    """VerifyCache.get_many 批量查询与逐条 get 结果完全一致。"""
    from pansearch.core.models import Status, VerifyResult
    from pansearch.verify.cache import VerifyCache

    with VerifyCache(tmp_path / "vcache.sqlite3") as vc:
        vc.put("k1", VerifyResult(status=Status.ALIVE, method="quark"))
        vc.put("k2", VerifyResult(status=Status.DEAD, method="baidu"), pwd="abcd")
        batch = vc.get_many([("k1", None), ("k2", "abcd"), ("missing", None), ("k1", None)])
        assert set(batch) == {("k1", None), ("k2", "abcd")}
        assert batch[("k1", None)].status is Status.ALIVE
        assert batch[("k2", "abcd")].status is Status.DEAD
        assert vc.get_many([]) == {}


def test_tgindex_backfill_links_activates_doc_lanzou_gdrive_mega_ed2k(tmp_path):
    """增量回填把旧库里 links='[]' 的新识别网盘/文档/海外云盘/电驴激活，且不破坏 FTS5。"""
    with TgIndex(tmp_path / "bf.sqlite3") as idx:
        msgs = [
            TgMessage("ch1", 1, "2026-10-01", "工具合集 https://www.kdocs.cn/l/souw8gzz7L5t", []),
            TgMessage("ch1", 2, "2026-10-02", "蓝奏旧域 https://pan.lanzou.com/b44314", []),
            TgMessage("ch1", 3, "2026-10-03", "电驴 ed2k://|file|Old.mkv|999|0123456789abcdef0123456789abcdef|/", []),
            TgMessage("ch1", 4, "2026-10-04", "普通闲聊无链接", []),
        ]
        idx.upsert(msgs)
        idx.mark_channel("ch1", newest=4, oldest=1, added=(4, 0))
        assert idx.search("工具合集") == []

        info = idx.backfill_links()
        assert info["updated"] == 3
        assert info["activated"] == 3
        assert info["added_links"] == 3
        assert idx.channel_state()["ch1"]["link_count"] == 3
        assert len(idx.search("工具合集")) == 1
        assert len(idx.search("蓝奏旧域")) == 1
        assert len(idx.search("电驴")) == 1
        # 幂等：重复执行不再重复写入
        info2 = idx.backfill_links()
        assert info2["updated"] == 0 and info2["added_links"] == 0
