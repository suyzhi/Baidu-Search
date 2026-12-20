"""BT / 磁力站适配器测试（MockTransport，离线）。

背景：BT 站的搜索页**就是**结果页，magnet 直接写在行里；标题要么在 magnet 的
dn= 参数里，要么在同一行的标题链接里。这两条路都踩过坑（&amp; 把链接截断、
方括号被当成正文符号），所以逐条钉死。
"""

from __future__ import annotations

import httpx

from pansearch.adapters.btsearch import (
    BtSearchAdapter,
    _magnet_title,
    prepare_html,
    row_titles,
)

H1 = "0F0F45F06F13C55DF3384E4253FA6F69E99B73DF"
H2 = "7A008EE6FAE92282EEB19470ED45C3236A46B773"

# nyaa 风格：dn 里有标题，且带 &amp; 与裸方括号
NYAA_PAGE = f"""
<html><body><table>
<tr><td><a href="/view/1">[SubsPlease] Three-Body 01 (1080p)</a></td>
    <td><a href="magnet:?xt=urn:btih:{H1}&amp;dn=%5BSubsPlease%5D+Three-Body+01+(1080p)&amp;tr=udp">M</a></td></tr>
</table></body></html>
"""

# dmhy 风格：dn 为空，标题只在行内 <a> 文本里
DMHY_PAGE = f"""
<html><body><table>
<tr><td><a href="/topics/view/1">[GM-Team][国漫][三体][2022][01-15 Fin][AVC]</a></td>
    <td><a href="magnet:?xt=urn:btih:{H2}&dn=&tr=udp%3A%2F%2Ftracker">M</a></td></tr>
</table></body></html>
"""


def make_adapter(**cfg) -> BtSearchAdapter:
    base = {"concurrency": 2, "rate_limit_qps": 0, "retries": 0, "page_concurrency": 2}
    base.update(cfg)
    return BtSearchAdapter(base)


# ---------------------------------------------------------------- 预处理
def test_prepare_html_unescapes_amp_and_encodes_brackets():
    """回归：&amp; 里的分号会截断 magnet，裸方括号也会 —— 75 条 magnet 因此全无标题。"""
    prepared = prepare_html(NYAA_PAGE)
    assert "&amp;dn=" not in prepared
    assert "&dn=%5B" in prepared


def test_magnet_title_reads_dn():
    url = f"magnet:?xt=urn:btih:{H1}&dn=%5BSubsPlease%5D+Three-Body+01+%281080p%29&tr=x"
    assert _magnet_title(url) == "[SubsPlease] Three-Body 01 (1080p)"


def test_magnet_title_returns_none_without_dn():
    assert _magnet_title(f"magnet:?xt=urn:btih:{H2}&dn=&tr=x") is None


def test_row_titles_map_magnet_to_row_anchor_text():
    """dmhy 的 magnet 里 dn= 是空的，标题只能从同一行取，且按小写 btih 建索引。"""
    titles = row_titles(prepare_html(DMHY_PAGE))
    assert H2.lower() in titles
    assert titles[H2.lower()].startswith("[GM-Team]")


def test_btih_row_title_lookup_survives_magnet_truncation():
    """MAGNET_RE 在括号处截断磁力串时，按 btih 仍能正确找到同一行标题。"""
    html = f"""
    <html><body><table>
    <tr><td><a href="/topics/view/9">[字幕组] 沙丘 2 (4K HDR)</a></td>
        <td><a href="magnet:?xt=urn:btih:{H2}&amp;tr=udp://t.example/(parens)">M</a></td></tr>
    </table></body></html>
    """
    a = make_adapter()
    hits = a._extract(html, "dmhy", "https://share.dmhy.org/")
    assert len(hits) == 1
    assert hits[0].title == "[字幕组] 沙丘 2 (4K HDR)"


async def test_btsearch_detail_page_applies_relevance_gate_and_cfg_float():
    """_one_page 必须过主题相关性闸门，且 site.timeout=0 走 cfg_float 不被回退吃掉。"""
    seen_timeouts: list[float | None] = []

    def detail_router(request: httpx.Request) -> httpx.Response:
        seen_timeouts.append(request.extensions.get("timeout", {}).get("read"))
        url = str(request.url)
        if "/search" in url:
            return httpx.Response(
                200,
                text='<a href="https://bt.test/topic/good">1</a>'
                     '<a href="https://bt.test/topic/noise">2</a>',
            )
        if "/topic/good" in url:
            return httpx.Response(
                200,
                text=f"<html><head><title>沙丘 4K HDR</title></head>"
                     f"<body>magnet:?xt=urn:btih:{H1}</body></html>",
            )
        return httpx.Response(
            200,
            text=f"<html><head><title>最新电影 4K 合集</title></head>"
                 f"<body>magnet:?xt=urn:btih:{H2}</body></html>",
        )

    a = make_adapter(
        page_timeout=9.0,
        sites=[{
            "name": "bt",
            "search": "https://bt.test/search?q={q}",
            "detail_re": r"https://bt\.test/topic/[a-z]+",
            "verticals": ["movie"],
            "timeout": 0,
        }],
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(detail_router)) as client:
        hits = await a.search("沙丘 4K", client)

    urls = [h.url for h in hits]
    assert any(H1 in u for u in urls)
    assert not any(H2 in u for u in urls), "只命中 4K 修饰词的无关详情页必须被拦截"
    assert seen_timeouts[0] == 0.0, "site.timeout=0 不得被 or page_timeout 吞掉"


# ---------------------------------------------------------------- 垂直路由
def test_select_sites_follows_verticals():
    a = make_adapter()
    # 音源（audio-tool）命中 nyaa + 全领域磁力源；ASMR 命中含音声的站；设计类查询一个都不打
    audio_names = [s["name"] for s in a.select_sites("Omnisphere")]
    assert audio_names == [
        "nyaa", "torrents_csv", "knaben", "solidtorrents", "apibay", "btdig",
        "limetorrents", "rutor", "bt4g", "bitsearch",
    ]
    anime_names = {s["name"] for s in a.select_sites("蜡笔小新 剧场版")}
    assert {"kisssub", "bangumi_moe", "subsplease", "yts_bt", "tokyotosho", "bitsearch"} <= anime_names
    movie_names = {s["name"] for s in a.select_sites("沙丘 电影")}
    assert {"yts_bt", "limetorrents", "rutor", "bt4g", "bitsearch"} <= movie_names
    asmr_names = [s["name"] for s in a.select_sites("ASMR 耳かき")]
    assert "nyaa" in asmr_names and "acgnx" in asmr_names and "knaben" in asmr_names and "sukebei" in asmr_names
    # "三体" 不含任何垂直领域特征词 → 走"全都打"的兜底分支，所以是全部站点；
    # 数量由 max_sites 兜底，不会因为加站而无限变慢。
    expected = {s["name"] for s in a.sites}
    assert {s["name"] for s in a.select_sites("三体")} == expected
    assert a.select_sites("PPT模板 素材") == []


# ---------------------------------------------------------------- 端到端（mock）
def router(request: httpx.Request) -> httpx.Response:
    url = str(request.url)
    if "nyaa" in url:
        return httpx.Response(200, text=NYAA_PAGE)
    if "dmhy" in url:
        return httpx.Response(200, text=DMHY_PAGE)
    return httpx.Response(404)


async def test_search_extracts_magnets_with_titles():
    a = make_adapter(sites=[
        {"name": "nyaa", "search": "https://nyaa.si/?q={q}", "verticals": ["anime"]},
        {"name": "dmhy", "search": "https://share.dmhy.org/list?keyword={q}", "verticals": ["anime"]},
    ])
    async with httpx.AsyncClient(transport=httpx.MockTransport(router)) as client:
        hits = await a.search("三体", client)

    by_hash = {h.url.split("btih:")[1][:4]: h for h in hits}
    assert set(by_hash) == {H1[:4], H2[:4]}
    # nyaa 的标题来自 dn=，dmhy 的来自行内文本
    assert "SubsPlease" in (by_hash[H1[:4]].title or "")
    assert (by_hash[H2[:4]].title or "").startswith("[GM-Team]")
    assert all(h.kind == "bt" for h in hits)
    assert all(h.origin for h in hits), "必须记录来源页，便于复核"
    assert all(h.source.startswith("bt:") for h in hits)


async def test_site_failure_is_isolated_and_retried():
    calls = {"bad": 0}

    def flaky(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "bad" in url:
            calls["bad"] += 1
            return httpx.Response(504, text="gateway timeout")
        return router(request)

    a = make_adapter(retries=1, sites=[
        {"name": "bad", "search": "https://bad.example/?q={q}", "verticals": ["anime"]},
        {"name": "nyaa", "search": "https://nyaa.si/?q={q}", "verticals": ["anime"]},
    ])
    async with httpx.AsyncClient(transport=httpx.MockTransport(flaky)) as client:
        hits = await a.search("三体", client)

    assert calls["bad"] == 2, "5xx 要重试一次再放弃"
    assert any("nyaa" in h.source for h in hits), "一个站挂了不能影响另一个站"


async def test_no_site_selected_returns_empty_without_requests():
    seen: list[str] = []

    def recording(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, text="")

    a = make_adapter(sites=[
        {"name": "nyaa", "search": "https://nyaa.si/?q={q}", "verticals": ["anime"]},
    ])
    async with httpx.AsyncClient(transport=httpx.MockTransport(recording)) as client:
        hits = await a.search("PPT模板", client)     # design 领域，不该打 BT 站
    assert hits == [] and seen == []


async def test_json_bt_apis_and_asmr_routing():
    """JSON BT 聚合（solidtorrents / apibay）解析、全零 info_hash 跳过与 ASMR 垂类路由。"""
    from pansearch.adapters.btsearch import BtSearchAdapter, _format_bt_size

    assert _format_bt_size(1024 * 1024 * 512) == "512.0 MB"
    assert _format_bt_size(2 * 1024**3) == "2.0 GB"

    def json_router(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "apibay.test" in url:
            return httpx.Response(200, json=[
                {"name": "No results returned", "info_hash": "0" * 40, "size": "0"},
                {"name": "[RJ254160] ASMR Sleep FLAC", "info_hash": H1, "size": str(800 * 1024 * 1024)},
            ])
        if "solid.test" in url:
            return httpx.Response(200, json={
                "results": [
                    {"title": "ASMR Binaural WAV", "infohash": H2, "size": 1024**3},
                ]
            })
        return httpx.Response(404)

    a = BtSearchAdapter({
        "max_sites": 8,
        "sites": [
            {"name": "apibay", "format": "json", "items_key": "$", "title_key": "name",
             "hash_key": "info_hash", "size_key": "size",
             "search": "https://apibay.test/q.php?q={q}", "verticals": ["asmr"]},
            {"name": "solidtorrents", "format": "json", "items_key": "results", "title_key": "title",
             "hash_key": "infohash", "size_key": "size",
             "search": "https://solid.test/api/v1/search?q={q}", "verticals": ["asmr"]},
        ],
    })
    async with httpx.AsyncClient(transport=httpx.MockTransport(json_router)) as client:
        hits = await a.search("ASMR 助眠", client)

    assert len(hits) == 2
    by_src = {h.source: h for h in hits}
    assert set(by_src) == {"bt:apibay", "bt:solidtorrents"}
    assert "RJ254160" in (by_src["bt:apibay"].title or "")
    assert by_src["bt:apibay"].size == "800.0 MB"
    assert by_src["bt:solidtorrents"].size == "1.0 GB"


async def test_bt_strict_filters_rss_torrents_csv_and_btdig_relevance():
    """严格审查回归：0 做种死种、KMS/赌博/伪装 exe 垃圾种、DHT 串台噪声全部剔除，ACGNX RSS 正常抽取标题。"""
    H3 = "8E4E8471B226E311EB7B3B77476EEC7834052DBD"
    H4 = "9A4E8471B226E311EB7B3B77476EEC7834052AAA"
    H5 = "AA4E8471B226E311EB7B3B77476EEC7834052BBB"
    H6 = "BB4E8471B226E311EB7B3B77476EEC7834052CCC"

    rss_xml = f"""<?xml version="1.0" encoding="utf-8"?>
    <rss><channel>
      <item>
        <title><![CDATA[[千夏字幕组] 葬送的芙莉莲 [1080p]]]></title>
        <enclosure url="magnet:?xt=urn:btih:{H1}" length="2147483648" type="application/x-bittorrent" />
        <pubDate>Thu, 04 Dec 2026 12:00:00 +0800</pubDate>
      </item>
      <item>
        <title><![CDATA[澳门新葡京 棋牌 1xbet 葬送的芙莉莲]]></title>
        <enclosure url="magnet:?xt=urn:btih:{H2}" length="1024" />
      </item>
    </channel></rss>"""

    btdig_html = f"""<html><body><table>
      <tr><td><a href="magnet:?xt=urn:btih:{H3}&amp;dn=Queen+Discography">M</a></td></tr>
      <tr><td><a href="magnet:?xt=urn:btih:{H4}&amp;dn=The.Matrix.1999.1080p.BluRay">M</a></td></tr>
    </table></body></html>"""

    def strict_router(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "torrents-csv.test" in url:
            return httpx.Response(200, json={
                "torrents": [
                    {"infohash": H1, "name": "KMS Matrix v7.0 (Activate Windows & Office) lifetime", "size_bytes": 28000000, "seeders": 9999},
                    {"infohash": H2, "name": "The Matrix (1999) Dead Torrent", "size_bytes": 1000000, "seeders": 0},
                    {"infohash": H5, "name": "The Matrix 4K.exe", "size_bytes": 500000, "seeders": 50},
                    {"infohash": H6, "name": "The Matrix (1999) 1080p BluRay", "size_bytes": 2 * 1024**3, "seeders": 120},
                ]
            })
        if "acgnx.test" in url:
            return httpx.Response(200, text=rss_xml)
        if "btdig.test" in url:
            return httpx.Response(200, text=btdig_html)
        return httpx.Response(404)

    a = make_adapter(
        max_sites=6,
        sites=[
            {
                "name": "torrents_csv", "format": "json", "items_key": "torrents",
                "hash_key": "infohash", "title_key": "name", "size_key": "size_bytes",
                "seeders_key": "seeders", "min_seeders": 1,
                "search": "https://torrents-csv.test/search?q={q}", "verticals": ["movie"],
            },
            {
                "name": "btdig", "require_relevant": True,
                "search": "https://btdig.test/search?q={q}", "verticals": ["movie"],
            },
            {
                "name": "acgnx", "format": "rss",
                "search": "https://acgnx.test/rss.xml?keyword={q}", "verticals": ["anime"],
            },
        ],
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(strict_router)) as client:
        movie_hits = await a.search("Matrix 4K", client)
        anime_hits = await a.search("葬送的芙莉莲 动漫", client)

    movie_titles = [h.title for h in movie_hits]
    assert movie_titles == ["The Matrix (1999) 1080p BluRay", "The.Matrix.1999.1080p.BluRay"]
    assert len(anime_hits) == 1
    assert anime_hits[0].title == "[千夏字幕组] 葬送的芙莉莲 [1080p]"
    assert anime_hits[0].size == "2.0 GB"
    assert anime_hits[0].shared_at is not None


async def test_expanded_bt_formats_rss_json_yts_rutor_and_adult_spam():
    """覆盖 kisssub(RSS+内嵌网盘)/nyaa(RSS)/bangumi_moe(POST)/subsplease/limetorrents/yts_bt(回退)/rutor/bt4g。"""
    import json as _json

    H3 = "8E4E8471B226E311EB7B3B77476EEC7834052DBD"
    H4 = "9A4E8471B226E311EB7B3B77476EEC7834052AAA"
    H5 = "AA4E8471B226E311EB7B3B77476EEC7834052BBB"
    H6 = "BB4E8471B226E311EB7B3B77476EEC7834052CCC"
    H7 = "CC4E8471B226E311EB7B3B77476EEC7834052DDD"
    H8 = "DD4E8471B226E311EB7B3B77476EEC7834052EEE"
    H10 = "104E8471B226E311EB7B3B77476EEC7834052AAA"
    H11 = "114E8471B226E311EB7B3B77476EEC7834052BBB"
    H12 = "124E8471B226E311EB7B3B77476EEC7834052CCC"
    H13 = "134E8471B226E311EB7B3B77476EEC7834052DDD"
    H14 = "144E8471B226E311EB7B3B77476EEC7834052EEE"

    kisssub_xml = f"""<?xml version="1.0" encoding="utf-8"?>
    <rss><channel>
      <item>
        <title><![CDATA[[字幕组] 蜡笔小新 [1080P]]]></title>
        <link>http://www.kisssub.org/show-{H1.lower()}.html</link>
        <description><![CDATA[<div>链接: https://pan.baidu.com/s/14RXMfcbqojHEs-YEfp0S6A?pwd=52ml 提取码: 52ml</div><div>https://pan.quark.cn/s/abc123456789</div>]]></description>
        <enclosure url="http://v2.uploadbt.com/?r=down&amp;hash={H1.lower()}" type="application/x-bittorrent" />
        <pubDate>Sun, 06 Dec 2026 13:51:44 +0800</pubDate>
      </item>
    </channel></rss>"""

    nyaa_xml = f"""<rss xmlns:nyaa="https://nyaa.si/xmlns/nyaa"><channel>
      <item>
        <title>Crayon Shin-chan Movie (Zero Seeders)</title>
        <nyaa:seeders>0</nyaa:seeders>
        <nyaa:infoHash>{H2.lower()}</nyaa:infoHash>
        <nyaa:size>1.0 GiB</nyaa:size>
      </item>
      <item>
        <title>Crayon Shin-chan Movie [BDRip]</title>
        <pubDate>Thu, 09 Apr 2026 08:53:32 -0000</pubDate>
        <nyaa:seeders>8</nyaa:seeders>
        <nyaa:infoHash>{H3.lower()}</nyaa:infoHash>
        <nyaa:size>2.4 GiB</nyaa:size>
      </item>
    </channel></rss>"""

    lime_xml = f"""<rss><channel>
      <item>
        <title>蜡笔小新 Dead</title>
        <size>1000</size>
        <description>Seeds: 0 , Leechers 1</description>
        <enclosure url="https://itorrents.net/torrent/{H10}.torrent" />
      </item>
      <item>
        <title>蜡笔小新 Crayon Shin-chan 2026 1080p</title>
        <size>1073741824</size>
        <description>Seeds: 16 , Leechers 2</description>
        <enclosure url="https://itorrents.net/torrent/{H11}.torrent" />
      </item>
    </channel></rss>"""

    bt4g_xml = f"""<rss><channel>
      <item>
        <title>【AI增强】杏吧蜡笔小新1-今天约了一个小妹妹 自慰</title>
        <link>magnet:?xt=urn:btih:{H12}</link>
      </item>
      <item>
        <title>蜡笔小新 2026 1080P 中字</title>
        <pubDate>Sun,6 Dec 2026 07:27:39 -0000</pubDate>
        <link>magnet:?xt=urn:btih:{H13}&amp;dn=Crayon</link>
      </item>
    </channel></rss>"""

    rutor_html = f"""<html><body><table>
      <tr>
        <td><a href="magnet:?xt=urn:btih:{H8}&dn=rutor.info">M</a></td>
        <td><a href="/torrent/1">蜡笔小新 剧场版 1080p</a></td>
      </tr>
    </table></body></html>"""

    sukebei_html = f"""<html><body><table>
      <tr>
        <td><a href="magnet:?xt=urn:btih:{H14}&amp;dn=Sukebei+%E6%88%90%E4%BA%BA%E5%BD%B1%E9%99%A2+Release">M</a></td>
      </tr>
    </table></body></html>"""

    posted_bodies: list[dict] = []

    def multi_router(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "kisssub.test" in url:
            return httpx.Response(200, text=kisssub_xml)
        if "nyaa.test" in url:
            return httpx.Response(200, text=nyaa_xml)
        if "bangumi.test" in url:
            posted_bodies.append(_json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={
                "torrents": [{
                    "title": "[字幕组] 蜡笔小新 [MKV]",
                    "infoHash": H4.lower(),
                    "magnet": f"magnet:?xt=urn:btih:{H4.lower()}",
                    "size": "594.54 MB",
                    "publish_time": "2026-06-21T06:01:24.793Z",
                    "seeders": 0,
                }]
            })
        if "subsplease.test" in url:
            return httpx.Response(200, json={
                "Shin - 01": {
                    "show": "Shin-chan",
                    "episode": "01",
                    "release_date": "Sat, 05 Dec 2026 11:31:22 +0000",
                    "downloads": [
                        {"res": "1080", "magnet": f"magnet:?xt=urn:btih:{H5.lower()}&dn=sp"}
                    ],
                }
            })
        if "limetorrents.test" in url:
            return httpx.Response(200, text=lime_xml)
        if "yts-primary.test" in url:
            return httpx.Response(503, text="down")
        if "yts-fallback.test" in url:
            return httpx.Response(200, json={
                "data": {"movies": [{
                    "title_long": "Crayon Shin-chan (2026)",
                    "torrents": [
                        {"hash": H6, "quality": "720p", "type": "web", "seeds": 0, "size": "500 MB"},
                        {"hash": H7, "quality": "1080p", "type": "bluray", "seeds": 12, "size": "1.8 GB", "date_uploaded": "2026-08-01 10:00:00"},
                    ],
                }]}
            })
        if "rutor.test" in url:
            return httpx.Response(200, text=rutor_html)
        if "bt4g.test" in url:
            return httpx.Response(200, text=bt4g_xml)
        if "sukebei.test" in url:
            return httpx.Response(200, text=sukebei_html)
        return httpx.Response(404)

    a = make_adapter(
        max_sites=12,
        sites=[
            {"name": "kisssub", "format": "rss", "extract_pan_links": True,
             "search": "https://kisssub.test/rss-{q}.xml", "verticals": ["anime"]},
            {"name": "nyaa", "format": "rss", "min_seeders": 1,
             "search": "https://nyaa.test/?page=rss&q={q}", "verticals": ["anime"]},
            {"name": "bangumi_moe", "method": "POST", "body": '{"query": "{q}"}', "format": "json",
             "items_key": "torrents", "hash_key": "infoHash", "magnet_key": "magnet",
             "title_key": "title", "size_key": "size", "date_key": "publish_time",
             "search": "https://bangumi.test/api/v2/torrent/search", "verticals": ["anime"]},
            {"name": "subsplease", "format": "subsplease",
             "search": "https://subsplease.test/api/?s={q}", "verticals": ["anime"]},
            {"name": "limetorrents", "format": "rss", "min_seeders": 1, "require_relevant": True,
             "search": "https://limetorrents.test/searchrss/{q}/", "verticals": ["anime"]},
            {"name": "yts_bt", "format": "yts", "min_seeders": 1,
             "search": "https://yts-primary.test/api?q={q}",
             "fallback_urls": ["https://yts-fallback.test/api?q={q}"], "verticals": ["anime"]},
            {"name": "rutor", "require_relevant": True,
             "search": "https://rutor.test/search/{q}", "verticals": ["anime"]},
            {"name": "bt4g", "format": "rss", "require_relevant": True,
             "search": "https://bt4g.test/rss?q={q}", "verticals": ["anime"]},
            {"name": "sukebei", "adult": True,
             "search": "https://sukebei.test/?q={q}", "verticals": ["anime"]},
        ],
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(multi_router)) as client:
        hits = await a.search('蜡笔小新 "剧场版"', client)

    by_source: dict[str, list] = {}
    for h in hits:
        by_source.setdefault(h.source, []).append(h)

    # kisssub: 1 magnet from enclosure/link hash + 2 embedded pan links (with pwd=52ml)
    ks_urls = {h.url for h in by_source["bt:kisssub"]}
    assert any(H1.lower() in u for u in ks_urls)
    assert "https://pan.baidu.com/s/14RXMfcbqojHEs-YEfp0S6A" in ks_urls
    assert "https://pan.quark.cn/s/abc123456789" in ks_urls
    bd = next(h for h in by_source["bt:kisssub"] if "pan.baidu.com" in h.url)
    assert bd.pwd == "52ml"

    # nyaa RSS: 0 seeders filtered, 8 seeders kept with size
    assert len(by_source["bt:nyaa"]) == 1
    assert H3.lower() in by_source["bt:nyaa"][0].url
    assert by_source["bt:nyaa"][0].size == "2.4 GiB"

    # bangumi_moe: JSON escaped POST body + seeders=0 kept
    assert posted_bodies == [{"query": '蜡笔小新 "剧场版"'}]
    assert len(by_source["bt:bangumi_moe"]) == 1
    assert by_source["bt:bangumi_moe"][0].size == "594.54 MB"

    # subsplease
    assert len(by_source["bt:subsplease"]) == 1
    assert by_source["bt:subsplease"][0].title == "[SubsPlease] Shin-chan - 01 (1080p)"

    # limetorrents: 0 seeds dropped, 16 seeds kept
    assert len(by_source["bt:limetorrents"]) == 1
    assert by_source["bt:limetorrents"][0].size == "1.0 GB"

    # yts_bt: fallback URL worked, 0 seeds dropped, 12 seeds kept with trackers
    assert len(by_source["bt:yts_bt"]) == 1
    assert "Crayon Shin-chan (2026) [1080p bluray]" == by_source["bt:yts_bt"][0].title
    assert "tracker.opentrackr.org" in by_source["bt:yts_bt"][0].url

    # rutor: placeholder dn=rutor.info fell back to row title
    assert len(by_source["bt:rutor"]) == 1
    assert by_source["bt:rutor"][0].title == "蜡笔小新 剧场版 1080p"

    # bt4g: Chinese adult spam blocked; -0000 pubDate normalized to tz-aware; sukebei (adult: True) kept intact
    assert [h.title for h in by_source["bt:bt4g"]] == ["蜡笔小新 2026 1080P 中字"]
    assert by_source["bt:bt4g"][0].shared_at is not None and by_source["bt:bt4g"][0].shared_at.tzinfo is not None
    assert len(by_source["bt:sukebei"]) == 1

    # 去重合并（含跨源日期比较）不得出现 naive/aware datetime 冲突
    from pansearch.parsing.dedupe import build_resources

    dup = by_source["bt:bt4g"][0].model_copy(
        update={"source": "bt:dmhy", "shared_at": by_source["bt:kisssub"][0].shared_at}
    )
    assert build_resources([*hits, dup])


async def test_apibay_skips_pure_cjk_and_drops_unrelated_english_top100():
    """apibay 开启 ascii_only + require_relevant 后，纯中文查询不发请求，混排英文查询剔除无关 Top-100。"""
    from pansearch.adapters.btsearch import BtSearchAdapter

    seen_urls: list[str] = []

    def apibay_router(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        return httpx.Response(
            200,
            json=[
                {"name": "The Odyssey (2026) 1080p", "info_hash": H1, "size": str(2 * 1024**3), "seeders": "500"},
                {"name": "Dune Part Two (2024) 2160p", "info_hash": H2, "size": str(4 * 1024**3), "seeders": "120"},
            ],
        )

    a = BtSearchAdapter(
        {
            "max_sites": 4,
            "sites": [
                {
                    "name": "apibay",
                    "search": "https://apibay.test/q.php?q={q}",
                    "format": "json",
                    "items_key": "$",
                    "hash_key": "info_hash",
                    "title_key": "name",
                    "size_key": "size",
                    "seeders_key": "seeders",
                    "min_seeders": 1,
                    "require_relevant": True,
                    "ascii_only": True,
                    "verticals": ["movie", "anime", "asmr", "general"],
                }
            ],
        }
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(apibay_router)) as client:
        assert await a.search("蜡笔小新：奇奇怪怪！ 我的妖怪假期", client) == []
        assert await a.search("蜡笔小新 2026", client) == []
        assert seen_urls == []

        hits = await a.search("Dune", client)
    assert len(seen_urls) == 1
    assert [h.title for h in hits] == ["Dune Part Two (2024) 2160p"]


async def test_bitsearch_entity_decoding_and_tokyotosho_exclude_categories():
    """BitSearch 还原 &#x3D; 并剥离 [bitsearch.to] 前缀；TokyoTosho 排除 hentai 分类。"""
    from pansearch.adapters.btsearch import BtSearchAdapter, DEFAULT_SITES

    bitsearch_html = (
        f'<a href="magnet:?xt&#x3D;urn:btih:{H1}&amp;dn&#x3D;%5Bbitsearch.to%5D+Dune+Part+Two+2024+1080p">DL</a>'
    )
    tokyotosho_rss = f"""<?xml version="1.0"?>
    <rss><channel>
      <item>
        <title>Dune Anime OST FLAC</title>
        <category>Music</category>
        <description><![CDATA[<a href="magnet:?xt=urn:btih:{H1}">Magnet</a>]]></description>
      </item>
      <item>
        <title>Dune Hentai Doujin</title>
        <category>Hentai (Anime)</category>
        <description><![CDATA[<a href="magnet:?xt=urn:btih:{H2}">Magnet</a>]]></description>
      </item>
    </channel></rss>"""

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "bitsearch" in url:
            return httpx.Response(200, text=bitsearch_html)
        if "tokyotosho" in url:
            return httpx.Response(200, text=tokyotosho_rss)
        return httpx.Response(404)

    sites = [s for s in DEFAULT_SITES if s["name"] in ("bitsearch", "tokyotosho")]
    assert len(sites) == 2
    # sukebei 已升级为 RSS 且过滤 0 做种
    sukebei = next(s for s in DEFAULT_SITES if s["name"] == "sukebei")
    assert sukebei["format"] == "rss" and sukebei.get("min_seeders") == 1 and sukebei.get("adult") is True

    a = BtSearchAdapter({"sites": sites, "max_sites": 4})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        hits = await a.search("Dune", client)

    by_src = {h.source: h for h in hits}
    assert "bt:bitsearch" in by_src
    assert by_src["bt:bitsearch"].title == "Dune Part Two 2024 1080p"
    assert "bt:tokyotosho" in by_src
    assert [h.title for h in hits if h.source == "bt:tokyotosho"] == ["Dune Anime OST FLAC"]
