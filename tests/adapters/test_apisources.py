"""公开 API 数据源适配器测试（离线）。

背景：学术与漫画爬页面基本爬不到 —— 实测 Gutenberg / libgen.li /
manhuagui / dm5 / manhuaren 的搜索页只返回导航链接（JS 渲染），
抽不到任何条目。但这几家有公开 API，所以单独做一层。
"""

from __future__ import annotations

import httpx
import pytest

from pansearch.adapters.apisources import (
    ApiSourcesAdapter,
    build_link,
    build_title,
    dig,
    dig_list,
    parse_items,
)

# ---------------------------------------------------------------- 点路径取值
def test_dig_scalar_paths():
    data = {"a": {"b": {"c": 42}}}
    assert dig(data, "a.b.c") == 42
    assert dig(data, "a.b") == {"c": 42}
    assert dig(data, "a.x") is None
    assert dig(data, None) is None
    assert dig("string", "a.b") is None


def test_dig_list_index_and_flatten():
    assert dig({"items": [{"t": "x"}, {"t": "y"}]}, "items.1.t") == "y"
    # 列表里逐项取字段，返回第一个非空
    assert dig({"items": [{}, {"t": "y"}]}, "items.t") == "y"
    # 目标本身是列表时取第一个非空（crossref 的 title 就是数组）
    assert dig({"title": ["", "real"]}, "title") == "real"


def test_dig_list_keeps_the_list():
    """回归：dig() 会把列表展开成第一个元素（那是"取字段"的语义），
    用它取 items 只会拿到 1 条 —— 实测 crossref/openalex 各返回 20 条却只出 1 条。"""
    data = {"message": {"items": [{"n": 1}, {"n": 2}, {"n": 3}]}}
    assert len(dig_list(data, "message.items")) == 3
    assert dig_list(data, "message.nope") == []
    assert dig_list({"x": {"y": 5}}, "x.y") == [5]      # 非列表包成单元素


# ---------------------------------------------------------------- 响应解析
CROSSREF = '{"message":{"items":[{"title":["A"],"URL":"https://doi.org/10.1/a"},' \
           '{"title":["B"],"URL":"https://doi.org/10.1/b"}]}}'
ARXIV_XML = ('<feed><entry><id>http://arxiv.org/abs/1234.5678v1</id>'
             '<title>Some Paper</title></entry>'
             '<entry><id>http://arxiv.org/abs/9999.0001v2</id>'
             '<title>Another Paper</title></entry></feed>')


def test_parse_items_json():
    cfg = {"format": "json", "items": "message.items"}
    items = parse_items(CROSSREF, cfg)
    assert len(items) == 2
    assert build_link(items[0], {"link": "URL"}) == "https://doi.org/10.1/a"


def test_parse_items_xml():
    """XML 条目是字符串块，字段要用标签名再抽一次（dig 对字符串无效）。"""
    cfg = {"format": "xml", "items": "entry", "title": "title", "link": "id"}
    items = parse_items(ARXIV_XML, cfg)
    assert len(items) == 2
    assert build_link(items[0], cfg) == "http://arxiv.org/abs/1234.5678v1"
    assert build_title(items[0], cfg) == "Some Paper"


def test_parse_items_bad_json_returns_empty():
    assert parse_items("not json", {"format": "json", "items": "x"}) == []


def test_build_link_template():
    item = {"id": "92164e01-0c3f-43b2"}
    url = build_link(item, {"link_template": "https://mangadex.org/title/{id}"})
    assert url == "https://mangadex.org/title/92164e01-0c3f-43b2"


def test_build_link_template_missing_field_returns_none():
    assert build_link({}, {"link_template": "https://x/{id}"}) is None


def test_build_link_rejects_non_http():
    assert build_link({"link": "ftp://x"}, {"link": "link"}) is None
    assert build_link({"link": "10.1234/abc"}, {"link": "link"}) is None


# ---------------------------------------------------------------- 垂直路由
def _adapter() -> ApiSourcesAdapter:
    return ApiSourcesAdapter({"apis": [
        {"name": "arxiv", "vertical": "academic", "url": "https://arxiv.test/?q={q}",
         "format": "xml", "items": "entry", "title": "title", "link": "id"},
        {"name": "mangadex", "vertical": "comic,anime", "url": "https://mangadex.test/?q={q}",
         "format": "json", "items": "data", "title": "attributes.title.en",
         "link_template": "https://mangadex.org/title/{id}"},
        {"name": "crossref", "vertical": "academic", "url": "https://crossref.test/?q={q}",
         "format": "json", "items": "message.items", "title": "title", "link": "URL"},
    ]})


def test_select_apis_routes_by_vertical():
    a = _adapter()
    assert {x["name"] for x in a.select_apis("quantum physics")} == {"arxiv", "crossref"}
    assert {x["name"] for x in a.select_apis("漫画 海贼王")} == {"mangadex"}
    # 认不出领域时一个都不打，避免无谓请求
    assert a.select_apis("zzzzz") == []


def test_select_apis_supports_multi_vertical():
    a = _adapter()
    assert "mangadex" in {x["name"] for x in a.select_apis("新番 anime")}


# ---------------------------------------------------------------- 端到端（mock）
def handler(request: httpx.Request) -> httpx.Response:
    url = str(request.url)
    if "arxiv" in url:
        return httpx.Response(200, text=ARXIV_XML)
    if "crossref" in url:
        return httpx.Response(200, text=CROSSREF)
    if "mangadex" in url:
        return httpx.Response(200, json={"data": [
            {"id": "abc-123", "attributes": {"title": {"en": "Dungeon Meshi"}}}]})
    return httpx.Response(404)


async def test_search_aggregates_multiple_apis():
    a = _adapter()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        hits = await a.search("machine learning", client)
    urls = {h.url for h in hits}
    assert "http://arxiv.org/abs/1234.5678v1" in urls
    assert "https://doi.org/10.1/a" in urls
    assert all(h.kind == "api" for h in hits)
    assert all(h.source.startswith("api:") for h in hits)
    assert all(h.title for h in hits)


async def test_search_returns_nothing_for_unrouted_query():
    a = _adapter()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await a.search("zzzzz", client) == []


async def test_single_api_failure_is_isolated():
    def flaky(request: httpx.Request) -> httpx.Response:
        if "arxiv" in str(request.url):
            raise httpx.ConnectError("boom")
        return handler(request)

    a = _adapter()
    async with httpx.AsyncClient(transport=httpx.MockTransport(flaky)) as client:
        hits = await a.search("machine learning", client)
    assert hits, "一个 API 挂了不能影响另一个"
    assert all("arxiv" not in h.source for h in hits)


def test_shipped_api_config_is_valid():
    from pansearch.adapters.apisources import _load_apis, load_apis

    assert _load_apis is load_apis
    apis = load_apis()
    assert apis, "config/apis.yaml 里的 API 都不可用？"
    for api in apis:
        name = api.get("name")
        # 关键词可以落在 URL（GET）或 body（POST/PUT，figshare / modelscope 这类接口收 JSON body）
        if str(api.get("method") or "get").upper() in ("POST", "PUT"):
            assert api.get("url"), name
            assert "{q}" in str(api.get("body") or ""), f"{name}: POST/PUT 的查询词必须写在 body 里"
        else:
            assert api.get("url") and "{q}" in api["url"], name
        # HTML 搜索页用 link_re 抽链接，不需要 items
        if str(api.get("format") or "").lower() == "html":
            assert api.get("link_re"), f"{name}: html 格式必须给 link_re"
        else:
            assert api.get("items"), name
            assert api.get("link") or api.get("link_template"), name
        assert api.get("vertical"), name


async def test_post_body_json_escapes_special_characters():
    """POST body 里的 {q} 必须做 JSON 转义，避免引号/反斜杠破坏请求体。"""
    import json

    captured: list[dict] = []

    def post_handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json=[
            {"title": "Result", "url_public_html": "https://figshare.com/articles/1"}
        ])

    a = ApiSourcesAdapter({"apis": [{
        "name": "figshare",
        "vertical": "academic",
        "method": "POST",
        "url": "https://api.figshare.test/v2/articles/search",
        "body": '{"search_for": "{q}", "page_size": 10}',
        "format": "json",
        "items": "$",
        "title": "title",
        "link": "url_public_html",
    }]})
    kw = 'machine "learning" \\ paper'
    async with httpx.AsyncClient(transport=httpx.MockTransport(post_handler)) as client:
        hits = await a.search(kw, client)

    assert len(hits) == 1
    assert captured == [{"search_for": kw, "page_size": 10}]


def test_direct_pan_type_is_registered():
    """API 直链要被识别成一等资源类型，否则会被 build_resources 丢掉。"""
    from pansearch.core.models import PanType
    from pansearch.parsing.normalize import detect_pan_type

    assert detect_pan_type("http://arxiv.org/abs/1234.5678") is PanType.DIRECT
    assert detect_pan_type("https://doi.org/10.1/abc") is PanType.DIRECT
    assert detect_pan_type("https://mangadex.org/title/abc") is PanType.DIRECT


# ---------------------------------------------------------------- 限流
def _rate_adapter(min_interval: float) -> ApiSourcesAdapter:
    return ApiSourcesAdapter({"apis": [
        {"name": "arxiv", "vertical": "academic", "url": "https://arxiv.test/?q={q}",
         "format": "xml", "items": "entry", "title": "title", "link": "id",
         "min_interval": min_interval},
    ]})


async def test_rate_limit_spaces_requests():
    """回归：arXiv 要求请求间隔 ≥3 秒，连发会被 429。
    被限流时那一发要等 16 秒还返回 0 条 —— 既慢又白等。"""
    stamps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        import time as _t

        stamps.append(_t.monotonic())
        return httpx.Response(200, text=ARXIV_XML)

    a = _rate_adapter(0.25)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        for _ in range(3):
            await a.search("machine learning", client)

    assert len(stamps) == 3
    gaps = [b - a_ for a_, b in zip(stamps, stamps[1:])]
    assert all(g >= 0.2 for g in gaps), f"请求间隔不足: {gaps}"


async def test_rate_limit_zero_means_no_delay():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=ARXIV_XML)

    a = _rate_adapter(0)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert len(await a.search("machine learning", client)) > 0


async def test_http_429_is_recorded_and_skipped():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, text="slow down")

    a = _rate_adapter(0)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        hits = await a.search("machine learning", client)
    assert hits == []
    assert "arxiv" in a.rate_limited, "被限流要记下来，便于排查为什么这个 API 没结果"


async def test_asmr_vertical_routing_nsfw_tagging_and_fallbacks():
    """ASMR 垂类路由、RJ 编号识别、nsfw_field 标记与 --sfw 过滤、title_fallbacks、fallback_urls。"""
    from pansearch.parsing.routing import classify
    from pansearch.search.filters import filter_adult_hits

    assert "asmr" in classify("ASMR 助眠")
    assert "asmr" in classify("同人音声 耳かき")
    assert "asmr" in classify("RJ254160")
    assert "asmr" in classify("rj01068095")

    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append(url)
        if "primary.asmr.test" in url:
            return httpx.Response(503, text="down")
        if "backup.asmr.test" in url:
            return httpx.Response(200, json={
                "works": [
                    {"id": 254160, "source_id": "RJ254160", "title": "癒しの耳かき", "nsfw": False},
                    {"id": 999999, "source_id": "RJ999999", "title": "R18 音声", "nsfw": True},
                ]
            })
        return httpx.Response(404)

    a = ApiSourcesAdapter({"apis": [{
        "name": "asmr_one",
        "vertical": "asmr",
        "url": "https://primary.asmr.test/api/search/{q}",
        "fallback_urls": ["https://backup.asmr.test/api/search/{q}"],
        "format": "json",
        "items": "works",
        "title": "missing_title",
        "title_fallbacks": ["title"],
        "title_prefix_field": "source_id",
        "link_template": "https://asmr.one/work/{source_id}",
        "nsfw_field": "nsfw",
    }]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        hits = await a.search("ASMR 助眠", client)

    assert len(calls) == 2, "主域名 503 后必须自动回退到 fallback_urls"
    assert len(hits) == 2
    assert hits[0].title == "[RJ254160] 癒しの耳かき"
    assert hits[0].source == "api:asmr_one"
    assert hits[1].source == "api:asmr_one:nsfw"

    # --sfw 仅过滤 nsfw=True 条目，保留全年龄 ASMR
    sfw_hits, pruned = filter_adult_hits(hits, cfg={"adult_sources": ["api:asmr_one:nsfw"]})
    assert pruned == 1
    assert [h.url for h in sfw_hits] == ["https://asmr.one/work/RJ254160"]


def test_parse_items_html_two_group_href_title():
    from pansearch.adapters.apisources import _html_items

    html = '<a href="https://www.dlsite.com/home/work/=/product_id/RJ254160.html" title="癒しの耳かき">x</a>'
    cfg = {
        "format": "html_links",
        "link_re": r'href="(https://www\.dlsite\.com/home/work/=/product_id/RJ\d+\.html)"[^>]*title="([^"]+)"',
    }
    items = _html_items(html, cfg)
    assert items == [("https://www.dlsite.com/home/work/=/product_id/RJ254160.html", "癒しの耳かき")]


def test_scalar_json_items_and_multiline_html_anchors():
    from pansearch.adapters.apisources import _html_items

    # Iconify 风格：items 是字符串数组，{$} 拼链接、title: "$" 取原字符串
    cfg = {
        "format": "json",
        "items": "icons",
        "title": "$",
        "link_template": "https://icon-sets.iconify.design/{$}/",
    }
    items = parse_items('{"icons": ["mdi:arrow", "lucide:home"]}', cfg)
    assert items == ["mdi:arrow", "lucide:home"]
    assert build_title(items[0], cfg) == "mdi:arrow"
    assert build_link(items[0], cfg) == "https://icon-sets.iconify.design/mdi%3Aarrow/"

    # 伪射手风格：跨行锚点 + 跳过空锚文本（#disqus_thread）
    html = (
        '<a href="/xml/sub/669/669818.xml">\n\t3 body problem / <span>三体</span>\t</a>'
        '<a href="/xml/sub/669/669818.xml#disqus_thread"></a>'
    )
    hcfg = {
        "format": "html",
        "base": "https://assrt.net",
        "link_re": r'<a[^>]+href="(/xml/sub/\d+/\d+\.xml)"[^>]*>(.*?)</a>',
    }
    assert _html_items(html, hcfg) == [
        ("https://assrt.net/xml/sub/669/669818.xml", "3 body problem / 三体"),
    ]
