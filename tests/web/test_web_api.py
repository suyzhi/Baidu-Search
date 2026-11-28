"""Web API 与零构建前端契约测试（100% 离线，不触碰真实 .cache/）。"""

from __future__ import annotations

import asyncio
import json
import sys
import types
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from pansearch import __version__
from pansearch.core.models import PanType, RawHit, Status, VerifyResult
from pansearch.parsing.dedupe import build_resources
from pansearch.search import pipeline
from pansearch.verify.cache import VerifyCache
from pansearch.web import serializers, server as webapp


# ------------------------------------------------------------------ 静态资源与前端契约
def test_index_and_static_assets_served_with_version_cache_bust():
    with TestClient(webapp.app) as client:
        root = client.get("/")
        assert root.status_code == 200
        assert "text/html" in root.headers["content-type"]
        assert f"/static/styles.css?v={__version__}" in root.text
        assert f"/static/app.js?v={__version__}" in root.text
        assert "__VERSION__" not in root.text

        css = client.get("/static/styles.css")
        assert css.status_code == 200
        assert "text/css" in css.headers["content-type"]
        assert ".card.dead" in css.text
        assert ".batch-bar" in css.text
        assert ".drawer" in css.text

        js = client.get("/static/app.js")
        assert js.status_code == 200
        assert "javascript" in js.headers["content-type"]
        # M1: 只置灰确认失效，绝不置灰未校验/不支持验活卡片
        assert "DEAD.has(r.status) ? ' dead' : ''" in js.text
        assert "r.alive ? '' : ' dead'" not in js.text
        # M1: 非 HTTPS 局域网剪贴板兜底 + 点击复制提取码
        assert "execCommand('copy')" in js.text
        assert "data-copy-pwd" in js.text
        # M1: 超过 300 排名网盘自动补拉 + 独立 AbortController 验活
        assert "fetch('/api/search?'" in js.text
        assert "activeVerify" in js.text
        # M2: popstate 重置、URL 同步、停止流按钮、3 态主题
        assert "resetHome" in js.text
        assert "p.set('sfw', '0')" in js.text
        assert "p.set('verify', '0')" in js.text
        assert "p.set('sources', src)" in js.text
        assert "已手动停止，保留已获取结果" in js.text
        assert "THEME_STATES" in js.text
        # F1-F4: 高亮、重验、CSV BOM + 公式注入中和、收藏、历史、状态胶囊
        assert "<mark>" in js.text
        assert "no_cache: true" in js.text
        assert "\\uFEFF" in js.text
        assert "pansearch-favorites-v1" in js.text
        assert "/api/history" in js.text
        assert "/api/status" in js.text


def test_health_endpoint_returns_app_and_version():
    with TestClient(webapp.app) as client:
        resp = client.get("/api/health")
        assert resp.status_code == 200
        assert resp.json() == {"ok": True, "app": "pansearch", "version": __version__}


def test_web_module_exports_and_logger_hygiene():
    import pansearch.web as web_pkg

    assert webapp.logger.name == "pansearch.web.server"
    for mod in (web_pkg, webapp, serializers):
        for name in mod.__all__:
            assert not name.startswith("_"), f"{mod.__name__}.__all__ 不应导出私有符号 {name!r}"
            assert hasattr(mod, name), f"{mod.__name__}.__all__ 含未定义符号 {name!r}"
    assert "_serialize" not in webapp.__all__


def test_serve_wires_reload_flag(monkeypatch):
    calls: list[tuple] = []
    fake_uvicorn = types.SimpleNamespace(
        run=lambda target, **kwargs: calls.append((target, kwargs))
    )
    monkeypatch.setitem(sys.modules, "uvicorn", fake_uvicorn)

    webapp.serve(host="127.0.0.1", port=9000, reload=False)
    webapp.serve(host="0.0.0.0", port=9001, reload=True)

    assert calls[0][0] is webapp.app
    assert calls[0][1]["reload"] is False
    assert calls[1][0] == "pansearch.web.server:app"
    assert calls[1][1]["reload"] is True


# ------------------------------------------------------------------ /api/status
def test_api_status_read_only_when_db_absent(monkeypatch):
    monkeypatch.setattr(
        webapp,
        "collect_status",
        lambda ttl=30.0, probe_local=True: {
            "status": "warn",
            "index": {"exists": False, "messages": 0, "with_links": 0, "channels": 0, "paused_valuable": 0, "size_mb": 0.0},
            "cache": {"total": 0, "dead": 0, "stale": 0},
            "services": {"pansou_local": False, "searxng_local": False},
            "warnings": ["TG 索引库尚未初始化"],
            "checked_at": "2026-11-28T00:00:00+00:00",
        },
    )
    with TestClient(webapp.app) as client:
        resp = client.get("/api/status")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "warn"
        assert data["index"]["exists"] is False
        assert data["services"]["pansou_local"] is False


def test_api_status_survives_collector_exception(monkeypatch):
    def boom(**kwargs):
        raise RuntimeError("disk offline")

    monkeypatch.setattr(webapp, "collect_status", boom)
    with TestClient(webapp.app) as client:
        resp = client.get("/api/status")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "warn"
        assert any("disk offline" in w for w in body["warnings"])


def test_api_status_real_collector_with_empty_isolated_cache():
    with TestClient(webapp.app) as client:
        resp = client.get("/api/status", params={"probe_local": "false"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] in ("ok", "warn", "fail")
        assert "index" in body and "cache" in body and "services" in body


# ------------------------------------------------------------------ /api/history
def test_api_history_get_and_delete(tmp_path, monkeypatch):
    cache = VerifyCache(tmp_path / "h.sqlite3")
    monkeypatch.setattr(webapp, "shared_cache", lambda: cache)
    try:
        cache.log_search("三体", 42, 30)
        cache.log_search("沙丘", 18, 12)
        cache.log_search("三体", 50, 36)

        client = TestClient(webapp.app)
        resp = client.get("/api/history", params={"limit": 10})
        assert resp.status_code == 200
        body = resp.json()
        assert [r["kw"] for r in body["recent"]] == ["三体", "沙丘"]
        assert body["recent"][0]["count"] == 2
        assert body["recent"][0]["hits"] == 50
        assert body["popular"][0] == {"kw": "三体", "count": 2}

        # 空白 kw 参数返回 422（防止误清全部历史）
        assert client.delete("/api/history", params={"kw": "   "}).status_code == 422

        # 删除单个关键词
        d1 = client.delete("/api/history", params={"kw": "沙丘"})
        assert d1.status_code == 200
        assert d1.json()["deleted"] == 1
        assert [r["kw"] for r in client.get("/api/history").json()["recent"]] == ["三体"]

        # 清空全部历史
        d2 = client.delete("/api/history")
        assert d2.status_code == 200
        assert d2.json()["deleted"] == 2
        assert client.get("/api/history").json() == {"recent": [], "popular": []}
    finally:
        cache.close()


# ------------------------------------------------------------------ /api/search & /api/search/stream
def _make_sample_resource(url: str, *, title: str, pwd: str | None = None, source: str = "tg:movies"):
    res = build_resources([
        RawHit(
            source=source,
            kind="tg",
            url=url,
            pwd=pwd,
            title=title,
            size="4.2 GB",
            shared_at=datetime(2026, 5, 1, tzinfo=timezone.utc),
            origin="https://t.me/movies/123",
        )
    ])[0]
    res.work_group = "santi_4k"
    res.group_size = 3
    res.verify = VerifyResult(status=Status.ALIVE, method="quark", errno=0)
    return res


def test_api_search_validation_aliases_sources_and_serialization(tmp_path, monkeypatch):
    cache = VerifyCache(tmp_path / "s.sqlite3")
    seen: dict = {}

    async def fake_search(kw, **kwargs):
        seen.clear()
        seen["kw"] = kw
        seen.update(kwargs)
        r1 = _make_sample_resource("https://pan.quark.cn/s/aaaa00000001", title="三体 4K", pwd="xy12")
        r2 = _make_sample_resource("https://pan.baidu.com/s/1AbCdEfGh", title="三体 BD", pwd="abcd")
        out = pipeline.SearchOutcome(
            keyword=kw,
            resources=[r1, r2],
            raw_hits=5,
            dedup_count=2,
            excluded_pruned=4,
            used_sources=kwargs.get("source_names") or ["telegram"],
        )
        return out

    monkeypatch.setattr(webapp, "run_search", fake_search)
    monkeypatch.setattr(webapp, "shared_cache", lambda: cache)
    try:
        client = TestClient(webapp.app)

        # 空串、纯空白、超长关键词均返回 422
        assert client.get("/api/search", params={"kw": ""}).status_code == 422
        assert client.get("/api/search", params={"kw": "   "}).status_code == 422
        assert client.get("/api/search", params={"kw": "a" * 501}).status_code == 422

        # 未知网盘 / 未知数据源均返回 422
        assert client.get("/api/search", params={"kw": "三体", "types": "unknown_pan"}).status_code == 422
        assert client.get("/api/search", params={"kw": "三体", "sources": "no_such_source"}).status_code == 422

        # 大小写 + 中文别名 + 全角逗号 + sources=telegram
        resp = client.get(
            "/api/search",
            params={
                "kw": "  三体 -试看  ",
                "types": "BAIDU,夸克，阿里,迅雷,磁力,baidu",
                "sources": "telegram",
                "limit": 1,
            },
        )
        assert resp.status_code == 200
        assert seen["kw"] == "三体 -试看"
        assert seen["types"] == [
            PanType.BAIDU,
            PanType.QUARK,
            PanType.ALIYUN,
            PanType.XUNLEI,
            PanType.MAGNET,
        ]
        assert seen["source_names"] == ["telegram"]

        data = resp.json()
        assert data["total"] == 2
        assert data["shown"] == 1
        assert data["type_counts"] == {"quark": 1, "baidu": 1}
        assert data["excluded_pruned"] == 4
        item = data["results"][0]
        assert item["work_group"] == "santi_4k"
        assert item["group_size"] == 3
        assert item["kinds"] == ["tg"]
        assert "提取码: xy12" in item["copy_text"]
    finally:
        cache.close()


def test_api_search_stream_events_sources_and_validation(monkeypatch):
    seen: dict = {}

    async def fake_search(kw, **kwargs):
        seen.clear()
        seen.update(kwargs)
        if kw == "boom":
            raise RuntimeError("上游崩溃")
        r1 = _make_sample_resource("https://pan.quark.cn/s/bbbb00000001", title="沙丘 4K")
        on_progress = kwargs.get("on_progress")
        if on_progress is not None:
            await on_progress(pipeline.SearchOutcome(keyword=kw, resources=[r1], raw_hits=1, dedup_count=1))
            await asyncio.sleep(0.01)
        return pipeline.SearchOutcome(
            keyword=kw, resources=[r1], raw_hits=2, dedup_count=1, excluded_pruned=1
        )

    monkeypatch.setattr(webapp, "run_search", fake_search)
    monkeypatch.setattr(webapp, "shared_cache", lambda: None)
    client = TestClient(webapp.app)

    assert client.get("/api/search/stream", params={"kw": "   "}).status_code == 422
    assert client.get("/api/search/stream", params={"kw": "沙丘", "sources": "bogus"}).status_code == 422

    resp = client.get(
        "/api/search/stream",
        params={"kw": "沙丘", "types": "百度，夸克", "sources": "telegram,pansou"},
    )
    assert resp.status_code == 200
    events = [json.loads(line) for line in resp.text.splitlines() if line.strip()]
    assert [e["event"] for e in events] == ["start", "progress", "complete"]
    assert seen["types"] == [PanType.BAIDU, PanType.QUARK]
    assert seen["source_names"] == ["telegram", "pansou"]
    assert events[-1]["data"]["excluded_pruned"] == 1
    assert events[-1]["data"]["results"][0]["work_group"] == "santi_4k"

    err_resp = client.get("/api/search/stream", params={"kw": "boom"})
    err_events = [json.loads(line) for line in err_resp.text.splitlines() if line.strip()]
    assert err_events[-1]["event"] == "error"
    assert "上游崩溃" in err_events[-1]["data"]["message"]


# ------------------------------------------------------------------ POST /api/verify
def test_api_verify_no_cache_hints_limit_and_invalidates_query_cache(monkeypatch):
    recorded: dict = {}

    class SpyPool:
        def __init__(self, cache=None):
            self.cache = cache

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        async def verify_all(self, resources, *, budget=0, no_cache=False):
            recorded["budget"] = budget
            recorded["no_cache"] = no_cache
            for res in resources:
                res.verify = VerifyResult(
                    status=Status.ALIVE,
                    method="aliyun",
                    errno=0,
                    title_hint="沙丘2.2024.2160p.HDR",
                    size_hint="18.6 GB",
                )
                res.title = res.verify.title_hint
                res.size = res.verify.size_hint

    monkeypatch.setattr(webapp, "VerifierPool", SpyPool)
    monkeypatch.setattr(webapp, "shared_cache", lambda: None)

    # 先塞一条查询缓存，验活后必须被清空
    pipeline._QUERY_CACHE["dummy-key"] = (0.0, pipeline.SearchOutcome(keyword="沙丘"))
    assert len(pipeline._QUERY_CACHE) == 1

    client = TestClient(webapp.app)
    resp = client.post(
        "/api/verify",
        json={
            "no_cache": True,
            "items": [
                {"url": "https://www.alipan.com/s/BxHcDJNyfA3"},
                {"url": "https://example.com/not-a-pan"},
            ],
        },
    )
    assert resp.status_code == 200
    assert recorded == {"budget": 1, "no_cache": True}
    assert len(pipeline._QUERY_CACHE) == 0, "验活后必须清掉查询缓存，避免后续搜索读到旧状态"

    got = resp.json()["results"]
    assert len(got) == 2
    assert got[0]["status"] == "alive"
    assert got[0]["title"] == "沙丘2.2024.2160p.HDR"
    assert got[0]["display_title"] == "沙丘2.2024.2160p.HDR"
    assert got[0]["size"] == "18.6 GB"
    assert got[1]["status"] == "unchecked"
    assert "title" not in got[1]

    # 超过 60 条拒绝
    over = {"items": [{"url": f"https://pan.quark.cn/s/q{i:09d}"} for i in range(61)]}
    assert client.post("/api/verify", json=over).status_code == 422


# ------------------------------------------------------------------ serializers 单元测试
def test_serializers_parse_types_and_sources():
    assert serializers.parse_types(None) is None
    assert serializers.parse_types(" , ， ") is None
    assert serializers.parse_types("BAIDU, 夸克，阿里, 迅雷, 磁力, bd") == [
        PanType.BAIDU,
        PanType.QUARK,
        PanType.ALIYUN,
        PanType.XUNLEI,
        PanType.MAGNET,
    ]
    with pytest.raises(HTTPException) as exc:
        serializers.parse_types("baidu,nope")
    assert exc.value.status_code == 422

    assert serializers.parse_sources(None) is None
    assert serializers.parse_sources("TELEGRAM，pansou, telegram") == ["telegram", "pansou"]
    with pytest.raises(HTTPException) as exc2:
        serializers.parse_sources("telegram,invalid_adapter")
    assert exc2.value.status_code == 422


def test_verify_response_item_reads_verify_hints_fallback():
    res = build_resources([RawHit(source="web", kind="recheck", url="https://pan.quark.cn/s/cccc00000001")])[0]
    # 即使 res.title / res.size 未被回填，也应从 res.verify.title_hint / size_hint 读取
    res.verify = VerifyResult(
        status=Status.ALIVE,
        method="quark",
        title_hint="流浪地球2 4K",
        size_hint="22.1 GB",
    )
    out = serializers.verify_response_item(serializers.VerifyItem(url=res.url), res)
    assert out["title"] == "流浪地球2 4K"
    assert out["display_title"] == "流浪地球2 4K"
    assert out["size"] == "22.1 GB"
    assert out["alive"] is True
