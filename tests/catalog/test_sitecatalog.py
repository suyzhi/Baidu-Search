"""垂直路由 + 资源站目录测试（离线）。"""

from __future__ import annotations

import httpx
import pytest

from pansearch.parsing.routing import GENERAL_VERTICAL, VERTICAL_KEYWORDS, classify
from pansearch.catalog.patterns import _path_shape
from pansearch.catalog import (
    SiteEntry,
    SiteHealth,
    count_result_links,
    derive_result_re,
    load_catalog,
    save_catalog,
)


# ---------------------------------------------------------------- 垂直路由
@pytest.mark.parametrize(
    "kw,expected",
    [
        ("沙丘 4K HDR", "movie"),
        ("Serum 合成器", "audio-tool"),
        ("大气合成器", "audio-tool"),
        ("三体 电子书", "ebook"),
        ("考研数学 网课", "course"),
        ("Photoshop 破解", "software"),
        ("塞尔达 switch 汉化", "game"),
        ("周杰伦 无损", "music"),
        ("论文 sci-hub", "academic"),
        ("新番 动漫", "anime"),
    ],
)
def test_classify_main_vertical(kw, expected):
    assert expected in classify(kw)


def test_classify_returns_empty_for_unknown():
    """一个特征词都没命中时返回空 —— 调用方只打通用站，而不是乱打一通。"""
    assert classify("zzzzz") == []
    assert classify("") == []


def test_classify_respects_max_verticals():
    # "4K HDR 音乐 无损 电子书" 同时踩到多个领域
    got = classify("4K HDR 无损 电子书", max_verticals=2)
    assert len(got) <= 2


def test_every_vertical_has_keywords():
    for vertical, words in VERTICAL_KEYWORDS.items():
        assert words, f"{vertical} 没有任何特征词"


# ---------------------------------------------------------------- 形状推导
@pytest.mark.parametrize(
    "path,expected",
    [
        ("/bilibilispxzq.html", r"/[a-z0-9_-]+\.html"),
        ("/15884.html", r"/\d+\.html"),
        ("/amazound-ppg-storm-for-kontakt/", r"/[a-z0-9_-]+/"),
        # slug 里混数字也不能被切碎（先替换单词、再替换纯数字）
        ("/luftrum-chronos-for-omnisphere-3-omnisphere-3/", r"/[a-z0-9_-]+/"),
        ("/archives/1234", r"/[a-z0-9_-]+/\d+"),
    ],
)
def test_path_shape(path, expected):
    assert _path_shape(path) == expected


@pytest.mark.parametrize(
    "path,expected",
    [
        # 回归：字符类少了下划线会在第一个 _ 处断掉，整条正则匹配不到任何详情页。
        # 实测 dmhy 的 slug 是 725310_Fushigi_Yugi_TV_OVA_2025_11_12.html
        ("/topics/view/725310_Fushigi_Yugi_TV_OVA_2025_11_12.html",
         r"/[a-z0-9_-]+/[a-z0-9_-]+/\d+_[a-z0-9_-]+\.html"),
        ("/comic/santi_huanchuangweilai/", r"/[a-z0-9_-]+/[a-z0-9_-]+/"),
    ],
)
def test_path_shape_supports_underscores(path, expected):
    assert _path_shape(path) == expected


@pytest.mark.parametrize("path", ["/category/vst/", "/wp-json/", "/tag/abc/", "/feed"])
def test_path_shape_rejects_site_noise(path):
    assert _path_shape(path) is None


def test_derive_result_candidates_returns_multiple_shapes():
    """回归：只取"最常见形状"会选错 —— dmhy 的分类列表链接（254 个）比
    真详情页（35 个）多，推导出的正则指向列表页，于是被判"没有网盘链接"。
    """
    from pansearch.catalog import derive_result_candidates

    # 列表页链接故意放更多，详情页放更少
    html = "".join(f'<a href="/topics/list/sort_id/{i}">c</a>' for i in range(1, 20))
    html += "".join(
        f'<a href="/topics/view/{700000 + i}_Some_Title_{i}.html">d</a>' for i in range(3)
    )
    cands = derive_result_candidates(html, "https://share.dmhy.org", top=3)
    # 路径会被压成占位符（/topics/list/sort_id/2 -> /[a-z0-9_-]+/[a-z0-9_-]+/[a-z0-9_-]+/\d+），
    # 所以不能靠字面量 "list" 判断，只能看结构
    assert len(cands) >= 2, "必须给出多个候选，才能挑到真正的详情页形状"
    assert any(c.endswith(r"/\d+") for c in cands), "列表页形状（以数字 ID 结尾）应在候选里"
    assert any(".html" in c for c in cands), "真详情页形状（.html 结尾）必须被给出"


def test_derive_result_re_picks_dominant_shape():
    html = """
    <a href="/category/vst/">cat</a>
    <a href="/basic-wavez-presets-for-serum/">1</a>
    <a href="/ghosthack-serum-presets/">2</a>
    <a href="/another-serum-bank/">3</a>
    """
    got = derive_result_re(html, "https://looptorrent.net")
    assert got == r"https://looptorrent\.net/[a-z0-9_-]+/"


def test_derive_result_re_empty_when_no_detail_links():
    assert derive_result_re('<a href="/about">x</a>', "https://x.com") == ""


def test_count_result_links_recognizes_slug_permalinks():
    """回归：只认 /123.html 会漏掉 WordPress 的 /slug/ 永久链接。"""
    html = ('<a href="/about">a</a>'
            '<a href="/amazound-ppg-storm-for-kontakt/">1</a>'
            '<a href="/luftrum-luftrum-34-for-omnisphere-3/">2</a>')
    assert count_result_links(html) == 2


# ---------------------------------------------------------------- 目录读写
def test_catalog_roundtrip(tmp_path):
    path = tmp_path / "sites.yaml"
    sites = [
        SiteEntry(name="ghxi", domain="www.ghxi.com", search="https://www.ghxi.com/?s={q}",
                  result_re=r"https://www\.ghxi\.com/[a-z0-9_-]+\.html",
                  verticals=["software"], verified=True),
        SiteEntry(name="looptorrent", domain="looptorrent.net",
                  search="https://looptorrent.net/?s={q}",
                  result_re=r"https://looptorrent\.net/[a-z0-9_-]+/",
                  verticals=["audio-tool", "music"], verified=True),
    ]
    save_catalog(sites, path)
    loaded = load_catalog(path)
    assert {e.host for e in loaded} == {"www.ghxi.com", "looptorrent.net"}
    ghxi = next(e for e in loaded if e.host == "www.ghxi.com")
    assert ghxi.verticals == ["software"] and ghxi.verified
    assert ghxi.result_re == r"https://www\.ghxi\.com/[a-z0-9_-]+\.html"


def test_catalog_missing_file_is_empty(tmp_path):
    assert load_catalog(tmp_path / "nope.yaml") == []


def test_shipped_catalog_entries_are_usable():
    """仓库自带的目录里，所有条目必须通过校验（正则可编译、含 {q}、无畸形路径、名称与域名不重复）。"""
    import re

    from pansearch.catalog import validate_entry

    entries = load_catalog()
    assert entries
    names = [e.name for e in entries]
    domains = [e.host for e in entries]
    assert len(names) == len(set(names)), f"目录存在重复 name: {names}"
    assert len(domains) == len(set(domains)), f"目录存在重复 domain: {domains}"
    for entry in entries:
        assert validate_entry(entry) == [], f"{entry.domain}: {validate_entry(entry)}"
        if entry.result_re:
            re.compile(entry.result_re)
        if entry.verified:
            assert entry.search and "{q}" in entry.search, entry.domain
            assert entry.result_re, entry.domain
    assert GENERAL_VERTICAL  # 通用标签常量存在


# ---------------------------------------------------------------- 健康度
def test_health_tracks_and_disables_failing_sites(tmp_path):
    health = SiteHealth(tmp_path / "h.sqlite3")
    health.record("good.com", 5)
    health.record("good.com", 3)
    for _ in range(6):
        health.record("bad.com", 0, "timeout")
    assert health.disabled() == {"bad.com"}
    # 成功一次就重置连续失败计数
    health.record("bad.com", 2)
    assert "bad.com" not in health.disabled()
    health.close()


def test_health_stats_sorted_by_hits(tmp_path):
    health = SiteHealth(tmp_path / "h.sqlite3")
    health.record("few.com", 1)
    health.record("many.com", 9)
    rows = health.stats()
    assert [r[0] for r in rows] == ["many.com", "few.com"]
    health.close()


# ---------------------------------------------------------------- 路由选择
def test_select_sites_filters_by_vertical_without_catalog(monkeypatch, tmp_path):
    """目录为空时退回内置清单（内置的都没有 verticals -> 视为通用）。"""
    from pansearch.adapters import sitesearch as mod

    monkeypatch.setattr(mod, "load_catalog", lambda *a, **k: [])
    adapter = mod.SiteSearchAdapter({"health_tracking": False, "max_sites": 3})
    picked = adapter.select_sites("Serum 合成器")
    assert len(picked) == 3


def test_select_sites_uses_verticals(monkeypatch):
    from pansearch.adapters import sitesearch as mod

    catalog = [
        SiteEntry(name="vst", domain="vst.example", search="https://vst.example/?s={q}",
                  result_re="https://vst\\.example/[a-z]+/", verticals=["audio-tool"], verified=True),
        SiteEntry(name="book", domain="book.example", search="https://book.example/?s={q}",
                  result_re="https://book\\.example/[a-z]+/", verticals=["ebook"], verified=True),
        SiteEntry(name="any", domain="any.example", search="https://any.example/?s={q}",
                  result_re="https://any\\.example/[a-z]+/", verticals=["general"], verified=True),
    ]
    monkeypatch.setattr(mod, "load_catalog", lambda *a, **k: catalog)
    adapter = mod.SiteSearchAdapter({"health_tracking": False})

    picked = {e.name for e in adapter.select_sites("Serum 合成器")}
    assert picked == {"vst", "any"}, "只该打音频类和通用站，不该打电子书站"

    picked2 = {e.name for e in adapter.select_sites("电子书 epub")}
    assert picked2 == {"book", "any"}

    # 认不出领域时只打通用站
    picked3 = {e.name for e in adapter.select_sites("zzzzz")}
    assert picked3 == {"any"}


def test_select_sites_skips_unverified(monkeypatch):
    from pansearch.adapters import sitesearch as mod

    catalog = [
        SiteEntry(name="draft", domain="d.example", search="https://d.example/?s={q}",
                  result_re="x", verticals=["general"], verified=False),
    ]
    monkeypatch.setattr(mod, "load_catalog", lambda *a, **k: catalog)
    adapter = mod.SiteSearchAdapter({"health_tracking": False})
    assert adapter.select_sites("随便") == []


# ---------------------------------------------------------------- 价值校验
def test_count_share_links_finds_netdisk_and_magnet():
    from pansearch.catalog import count_share_links

    html = ('<a href="https://pan.quark.cn/s/abc123">夸克</a>'
            '<a href="https://pan.baidu.com/s/1AbCdEfGhIjKlMnOp">百度</a>'
            '<p>magnet:?xt=urn:btih:0F0F45F06F13C55DF3384E4253FA6F69E99B73DF</p>')
    assert count_share_links(html) == 3


def test_count_share_links_zero_for_streaming_site():
    """回归：ikanbot/rytv 是在线播放站、assrt 是字幕站 —— 搜索完全正常，
    但详情页里没有网盘链接，收进目录纯属占位浪费请求。"""
    from pansearch.catalog import count_share_links

    assert count_share_links('<a href="/play/12345.html">在线观看</a>') == 0
    assert count_share_links('<a href="https://example.com/download.zip">下载字幕</a>') == 0


def test_count_share_links_ignores_plain_http():
    from pansearch.catalog import count_share_links

    assert count_share_links('<a href="https://www.google.com">x</a>') == 0


async def test_probe_rejects_site_without_share_links():
    """搜得出结果但详情页没网盘链接的站，必须被判为不可用。"""
    from pansearch.catalog import probe as sc

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "?s=" in url or "search" in url:
            return httpx.Response(200, text=(
                '<html><head><title>search</title></head><body>'
                '<a href="/play/video-aaa-bbb/">1</a>'
                '<a href="/play/video-ccc-ddd/">2</a>'
                '<a href="/play/video-eee-fff/">3</a>'
                '<a href="/play/video-ggg-hhh/">4</a>'
                '</body></html>'))
        # 详情页：只有在线播放，没有网盘
        return httpx.Response(200, text="<html><head><title>剧集</title></head>"
                                        "<body><a href='/play/x'>在线观看</a></body></html>")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await sc.probe_domain(client, "stream.example", terms=["剧集"])
    assert result.ok is False


async def test_probe_accepts_site_with_share_links():
    from pansearch.catalog import probe as sc

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "page-" in url:                     # 详情页：含网盘链接
            return httpx.Response(200, text=(
                '<html><head><title>资源 剧集</title></head><body>'
                '<a href="https://pan.quark.cn/s/abc123">夸克</a>'
                '<a href="https://pan.baidu.com/s/1AbCdEfGhIjKlMnOp">百度</a>'
                '</body></html>'))
        # 只有"真词"能搜出结果；无意义串返回空列表（对照法要求）
        if "%E5%89%A7%E9%9B%86" in url or "剧集" in url:
            return httpx.Response(200, text=(
                '<html><head><title>search 剧集</title></head><body>'
                '<a href="/page-aaa/">1</a><a href="/page-bbb/">2</a>'
                '<a href="/page-ccc/">3</a><a href="/page-ddd/">4</a>'
                '</body></html>'))
        return httpx.Response(200, text='<html><head><title>空</title></head><body></body></html>')

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await sc.probe_domain(client, "res.example", terms=["剧集"])
    assert result.ok is True
    assert result.link_yield > 0
    assert result.result_re


def test_maccms_pattern_is_available():
    """MacCMS/苹果CMS 是中文影视站的事实标准，缺了它影视类会全军覆没。"""
    from pansearch.catalog import SEARCH_PATTERNS

    assert any("vodsearch" in p for p in SEARCH_PATTERNS)
    assert any("vod/search" in p for p in SEARCH_PATTERNS)


# ---------------------------------------------------------------- 搜索表单探测
@pytest.mark.parametrize(
    "html,base,expected",
    [
        # Gutenberg / libgen / Standard Ebooks 的搜索 URL 是猜不到的，只能从表单读
        ('<form action="/ebooks/search/" method="get"><input type="text" name="query">'
         '<input type="submit"></form>',
         "https://www.gutenberg.org",
         "https://www.gutenberg.org/ebooks/search/?query={q}"),
        ('<form action="/index.php"><input type="hidden" name="x" value="1">'
         '<input name="req"></form>',
         "https://libgen.li",
         "https://libgen.li/index.php?req={q}"),
        ('<form action="/ebooks"><input type="search" name="query"></form>',
         "https://standardebooks.org",
         "https://standardebooks.org/ebooks?query={q}"),
    ],
)
def test_detect_search_forms(html, base, expected):
    from pansearch.catalog import detect_search_forms

    assert expected in detect_search_forms(html, base)


def test_detect_search_forms_skips_post():
    from pansearch.catalog import detect_search_forms

    assert detect_search_forms(
        '<form action="/s" method="post"><input name="q"></form>', "https://x.com"
    ) == []


def test_detect_search_forms_handles_relative_action():
    from pansearch.catalog import detect_search_forms

    got = detect_search_forms('<form action="search"><input name="kw"></form>', "https://a.b/c")
    assert got == ["https://a.b/c/search?kw={q}"]


def test_detect_search_forms_ignores_button_only_forms():
    from pansearch.catalog import detect_search_forms

    assert detect_search_forms(
        '<form action="/x"><input type="submit" name="go"></form>', "https://a.b"
    ) == []


# ---------------------------------------------------------------- 文档类资源
def test_count_share_links_counts_direct_documents():
    """学术/电子书领域的"资源"就是 PDF/EPUB 本身，不是网盘链接 ——
    只认网盘会把 libgen、Gutenberg 这类全判成"无产出"。"""
    from pansearch.catalog import count_share_links

    assert count_share_links('<a href="/ebooks/12345.epub">下载</a>') == 1
    assert count_share_links('<a href="https://x.com/a.pdf">pdf</a>') == 1
    assert count_share_links('<a href="/d.djvu">d</a><a href="/b.mobi">m</a>') == 2


def test_count_share_links_excludes_generic_archives():
    """故意不收 .zip/.rar/.exe：任何软件站的下载按钮都是，会把误报放回来。"""
    from pansearch.catalog import count_share_links

    assert count_share_links('<a href="/soft/a.zip">下载</a>') == 0
    assert count_share_links('<a href="/soft/a.rar">下载</a>') == 0
    assert count_share_links('<a href="/soft/a.exe">下载</a>') == 0


async def test_measure_yield_unescapes_base_for_relative_hrefs():
    """回归：base 是从正则里抠出来的，带着 re.escape 留下的反斜杠
    （https://share\\.dmhy\\.org）。直接拿去 urljoin 会拼出畸形 URL，
    所有请求失败、产出恒为 0 —— 这静默地误杀了**所有使用相对 href 的站**。
    """
    from pansearch.catalog.probe import _measure_link_yield

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if "/view/" in str(request.url):
            return httpx.Response(200, text=(
                '<html><head><title>资源</title></head><body>'
                '<a href="https://pan.quark.cn/s/abc123">夸克</a>'
                '<p>magnet:?xt=urn:btih:0F0F45F06F13C55DF3384E4253FA6F69E99B73DF</p>'
                '</body></html>'))
        return httpx.Response(404)

    # 搜索页用**相对** href（dmhy 就是这样）
    search_html = ('<a href="/topics/view/725310_Some_Title_2025_11_12.html">1</a>'
                   '<a href="/topics/view/725311_Another_Title_2025_11_13.html">2</a>')
    result_re = r"https://share\.dmhy\.org/[a-z0-9_-]+/[a-z0-9_-]+/\d+_[a-z0-9_-]+\.html"

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        yield_ = await _measure_link_yield(client, result_re, search_html, sample=2)

    assert yield_ > 0, "相对 href + 转义过的 base 必须也能抓到详情页"
    assert all("\\" not in u for u in seen), f"请求 URL 里不该有反斜杠: {seen[:2]}"
    assert all(u.startswith("https://share.dmhy.org/") for u in seen), seen[:2]


# ---------------------------------------------------------------- SiteHealth 并发 / 冷却 / last_ok_at
def test_site_health_wal_busy_timeout_empty_domain_and_clear(tmp_path):
    with SiteHealth(tmp_path / "h.sqlite3") as health:
        mode = str(health.conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        assert mode == "wal"
        assert health.conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000

        health.record("", 5)
        health.record("   ", 0, "timeout")
        assert health.stats() == []

        health.record("a.example", 3)
        assert health.clear() == 1
        assert health.stats() == []


def test_site_health_preserves_last_ok_at_and_exponential_cooldown_recovery(tmp_path):
    from pansearch.catalog import COOLDOWN_BASE_SECONDS, COOLDOWN_MAX_SECONDS, cooldown_seconds

    assert cooldown_seconds(5) == 0.0
    assert cooldown_seconds(6) == COOLDOWN_BASE_SECONDS
    assert cooldown_seconds(7) == 2 * COOLDOWN_BASE_SECONDS
    assert cooldown_seconds(8) == 4 * COOLDOWN_BASE_SECONDS
    assert cooldown_seconds(20) == COOLDOWN_MAX_SECONDS

    t0 = 1_800_000_000.0
    with SiteHealth(tmp_path / "h.sqlite3") as health:
        health.record("ok.example", 5, now=t0)
        # 0 命中不能清空历史 last_ok_at，且累加 zero_streak
        health.record("ok.example", 0, now=t0 + 60)
        health.record("ok.example", 0, now=t0 + 120)
        rec = health.records()["ok.example"]
        assert rec["last_ok_at"] == pytest.approx(t0)
        assert rec["zero_streak"] == 2

        # 连续 6 次失败进入 1 小时冷却；last_ok_at 仍保留
        for i in range(6):
            health.record("ok.example", 0, "http:502", now=t0 + 200 + i)
        rec = health.records()["ok.example"]
        assert rec["last_ok_at"] == pytest.approx(t0)
        assert rec["fails"] == 6
        assert rec["cooldown_until"] == pytest.approx(t0 + 205 + COOLDOWN_BASE_SECONDS)
        assert "ok.example" in health.disabled(now=t0 + 205 + 100)

        # 冷却到期自动半开恢复（不再被 disabled 屏蔽）
        assert "ok.example" not in health.disabled(now=t0 + 205 + COOLDOWN_BASE_SECONDS + 1)

        # 半开重试再次失败 -> fails=7, 冷却升至 2 小时
        t_retry = t0 + 205 + COOLDOWN_BASE_SECONDS + 10
        health.record("ok.example", 0, "timeout", now=t_retry)
        rec2 = health.records()["ok.example"]
        assert rec2["fails"] == 7
        assert rec2["cooldown_until"] == pytest.approx(t_retry + 2 * COOLDOWN_BASE_SECONDS)
        assert "ok.example" in health.disabled(now=t_retry + 3600)

        # 恢复命中后清零 fails / zero_streak / cooldown_until
        health.record("ok.example", 4, now=t_retry + 10000)
        rec3 = health.records()["ok.example"]
        assert rec3["fails"] == 0 and rec3["zero_streak"] == 0
        assert rec3["cooldown_until"] is None
        assert rec3["last_ok_at"] == pytest.approx(t_retry + 10000)


def test_site_health_migrates_legacy_table_and_handles_concurrent_writer(tmp_path):
    import sqlite3
    import threading
    import time

    db = tmp_path / "legacy_health.sqlite3"
    conn = sqlite3.connect(str(db))
    conn.executescript(
        """
        CREATE TABLE site_health (
            domain TEXT PRIMARY KEY,
            attempts INTEGER NOT NULL DEFAULT 0,
            hits INTEGER NOT NULL DEFAULT 0,
            ok_runs INTEGER NOT NULL DEFAULT 0,
            fails INTEGER NOT NULL DEFAULT 0,
            last_hits INTEGER NOT NULL DEFAULT 0,
            last_ok_at REAL,
            last_error TEXT,
            updated_at REAL
        );
        """
    )
    conn.commit()
    conn.close()

    with SiteHealth(db) as h1, SiteHealth(db) as h2:
        cols = {r[1] for r in h1.conn.execute("PRAGMA table_info(site_health)")}
        assert {"zero_streak", "cooldown_until"} <= cols

        h1.conn.execute("BEGIN IMMEDIATE")
        h1.conn.execute(
            "INSERT OR REPLACE INTO site_health (domain, attempts, hits) VALUES ('lock.example', 1, 1)"
        )
        res: dict = {}

        def writer():
            try:
                h2.record("other.example", 2)
                res["ok"] = True
            except Exception as exc:  # noqa: BLE001
                res["err"] = exc

        t = threading.Thread(target=writer)
        t.start()
        time.sleep(0.2)
        h1.conn.commit()
        t.join(timeout=5)
        assert res.get("ok") is True, res


# ---------------------------------------------------------------- patterns / store 校验与命名
def test_detail_re_and_path_shape_reject_protocol_relative_and_degenerate():
    html = (
        '<a href="//cdn.other.com/12345.html">cdn</a>'
        '<a href="https://699pic.com//99999.html">bad</a>'
        '<a href="/post/12345.html">good</a>'
    )
    assert count_result_links(html) == 1
    assert derive_result_re(html, "https://699pic.com") == r"https://699pic\.com/[a-z0-9_-]+/\d+\.html"
    assert _path_shape("//other.com/123.html") is None
    assert _path_shape("/+/12345") is None
    assert _path_shape("/12345-+/") is None


def test_derive_site_name_and_catalog_validation_and_clean_exports(tmp_path):
    from pansearch.catalog import derive_site_name, patterns as pat_mod, probe as probe_mod, validate_entry

    assert all(not n.startswith("_") for n in pat_mod.__all__)
    assert all(not n.startswith("_") for n in probe_mod.__all__)

    assert derive_site_name("www.gutenberg.org") == "gutenberg"
    assert derive_site_name("www.pdfzj.com") == "pdfzj"
    assert derive_site_name("www.example.com.cn") == "example"
    assert derive_site_name("foo.co.uk") == "foo"
    assert derive_site_name("share.dmhy.org") == "dmhy"
    assert derive_site_name("https://m.itmop.com/") == "itmop"

    bad_re = SiteEntry(
        name="bad", domain="bad.example",
        search="https://bad.example/?s={q}", result_re="https://bad\\.example/[a-z0", verified=True,
    )
    assert validate_entry(bad_re)
    with pytest.raises(ValueError, match="正则"):
        save_catalog([bad_re], tmp_path / "out.yaml")
    assert not (tmp_path / "out.yaml").exists()

    bad_tpl = SiteEntry(
        name="noq", domain="noq.example",
        search="https://noq.example/?s=fixed", result_re=r"https://noq\.example/\d+\.html", verified=True,
    )
    assert validate_entry(bad_tpl)
    with pytest.raises(ValueError, match=r"\{q\}"):
        save_catalog([bad_tpl], tmp_path / "out2.yaml")

    bad_shape = SiteEntry(
        name="slash", domain="slash.example",
        search="https://slash.example/?s={q}", result_re=r"https://slash\.example/+/\d+", verified=True,
    )
    assert validate_entry(bad_shape)
    with pytest.raises(ValueError):
        save_catalog([bad_shape], tmp_path / "out3.yaml")
