"""Web UI：本地网页版搜索器（FastAPI + 零构建单页）。"""

from __future__ import annotations

import asyncio
import inspect
import json
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .. import __version__
from ..core.config import verify_ttl_hours
from ..core.logging import get_logger, setup_logging
from ..core.models import RawHit
from ..ops.doctor import collect_status
from ..parsing.dedupe import build_resources
from ..search.pipeline import SearchOutcome, clear_query_cache, search as run_search
from ..verify.cache import VerifyCache
from ..verify.pool import VerifierPool
from .serializers import (
    VERIFY_MAX_ITEMS,
    VerifyItem,
    VerifyRequest,
    parse_sources,
    parse_types,
    serialize_outcome as _serialize,
    status_fields,
    verify_response_item,
)

INDEX_HTML = Path(__file__).parent / "index.html"
STATIC_DIR = Path(__file__).parent / "static"

logger = get_logger(__name__)

# --sfw / adult 过滤的接口说明（CLI 与 Web 的默认值刻意不同，见 README）
SFW_DESC = "过滤成人来源（javdb / sukebei，见 sources.yaml 的 adult_sources）；Web 端默认开启"

# Web 端**共用一条**验活缓存连接。
# 原来每个搜索请求都会在 pipeline 里 VerifierPool() 自建一个 VerifyCache —— 既白付
# 一次建连接 + schema/migrate 检查，又让并发请求各自持一条连接写同一张表
# （配合 cache 里的 WAL + busy_timeout 才是真的安全）。这里在应用生命周期内复用一个实例。
_shared_cache: VerifyCache | None = None
_html_cache: tuple[int, str] | None = None


def shared_cache() -> VerifyCache:
    """进程内共享的验活缓存（懒建；由 lifespan 负责关闭）。"""
    global _shared_cache
    if _shared_cache is None:
        _shared_cache = VerifyCache(ttl_hours=verify_ttl_hours())
    return _shared_cache


def _render_index_html() -> str:
    """带轻量 mtime 缓存的首页读取，同时替换静态资源版本占位符。"""
    global _html_cache
    mtime = INDEX_HTML.stat().st_mtime_ns
    if _html_cache is None or _html_cache[0] != mtime:
        raw = INDEX_HTML.read_text(encoding="utf-8")
        _html_cache = (mtime, raw.replace("__VERSION__", __version__))
    return _html_cache[1]


def _clean_kw(kw: str) -> str:
    cleaned = kw.strip()
    if not cleaned:
        raise HTTPException(status_code=422, detail="搜索关键词不能为空")
    return cleaned


def _supports_kwarg(fn, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global _shared_cache
    shared_cache()  # 启动即建连：把 WAL / 迁移的一次性成本挪出请求路径
    try:
        yield
    finally:
        if _shared_cache is not None:
            _shared_cache.close()
            _shared_cache = None


class _StreamingSafeGZipMiddleware:
    """对 JSON / HTML / 静态资源启用 GZip 压缩（4~7x 省流量），同时放行 NDJSON 流式接口以保证首帧零缓冲。"""

    def __init__(self, asgi_app, *, minimum_size: int = 512, compresslevel: int = 5):
        self._raw_app = asgi_app
        self._gzip_app = GZipMiddleware(
            asgi_app, minimum_size=minimum_size, compresslevel=compresslevel
        )

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            path = scope.get("path", "")
            if path == "/api/search/stream":
                await self._raw_app(scope, receive, send)
                return
            if path.startswith("/static/"):
                async def send_with_cache(message):
                    if message.get("type") == "http.response.start" and message.get("status") in (200, 304):
                        headers = list(message.get("headers") or [])
                        if not any(k.lower() == b"cache-control" for k, _ in headers):
                            # 配合 StaticFiles 自带 ETag / Last-Modified 做 304 瞬时协商缓存，
                            # 既避免重复传文件，又保证升级 app.js/styles.css 后立即生效绝不陈旧 24h。
                            headers.append((b"cache-control", b"public, max-age=0, must-revalidate"))
                        message = {**message, "headers": headers}
                    await send(message)

                await self._gzip_app(scope, receive, send_with_cache)
                return
        await self._gzip_app(scope, receive, send)


app = FastAPI(
    title="pansearch",
    description="全网网盘资源搜索器",
    docs_url="/docs",
    lifespan=lifespan,
)
app.add_middleware(_StreamingSafeGZipMiddleware, minimum_size=512, compresslevel=5)

STATIC_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/", response_class=HTMLResponse)
async def index() -> HTMLResponse:
    return HTMLResponse(_render_index_html())


@app.get("/api/health")
async def health() -> dict:
    return {"ok": True, "app": "pansearch", "version": __version__}


@app.get("/api/status")
async def api_status(probe_local: bool = Query(True)) -> dict:
    """只读采集本地索引、验活缓存与本地服务（PanSou / SearXNG）状态。"""
    try:
        return await asyncio.to_thread(collect_status, ttl=30.0, probe_local=probe_local)
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取系统状态失败: %s", exc, exc_info=True)
        return {
            "status": "warn",
            "index": {
                "exists": False,
                "messages": 0,
                "with_links": 0,
                "channels": 0,
                "paused_valuable": 0,
                "size_mb": 0.0,
            },
            "cache": {"total": 0, "dead": 0, "stale": 0},
            "services": {"pansou_local": False, "searxng_local": False},
            "warnings": [f"状态采集失败：{exc}"],
            "checked_at": "",
        }


@app.get("/api/history")
async def api_history(limit: int = Query(20, ge=1, le=100)) -> dict:
    """返回最近搜索与近 30 天常搜关键词。"""
    cache = shared_cache()
    if cache is None:
        return {"recent": [], "popular": []}
    recent = cache.recent_searches(limit=limit)
    popular = [
        {"kw": kw, "count": cnt}
        for kw, cnt in cache.popular_keywords(days=30, limit=min(limit, 12))
    ]
    return {"recent": recent, "popular": popular}


@app.delete("/api/history")
async def api_delete_history(kw: Optional[str] = Query(None)) -> dict:
    """删除单条关键词历史（传 kw）或清空全部历史（不传 kw）。"""
    cache = shared_cache()
    if cache is None:
        return {"deleted": 0}
    if kw is not None:
        target = kw.strip()
        if not target:
            raise HTTPException(status_code=422, detail="关键词不能为空")
        deleted = cache.clear_search_history(target)
    else:
        deleted = cache.clear_search_history(None)
    return {"deleted": deleted}


def _log_search(kw: str, outcome: SearchOutcome) -> None:
    """记一笔搜索：死链巡检按"最近最常搜的词"挑链接（原来只有命令行记录）。"""
    if outcome.from_cache:
        return
    try:
        cache = shared_cache()
        if cache is not None:
            cache.log_search(kw, len(outcome.resources), outcome.alive_count)
    except Exception:  # noqa: BLE001  记录失败不影响搜索
        logger.warning("记录搜索历史失败 kw=%r", kw, exc_info=True)


@app.get("/api/search")
async def api_search(
    kw: str = Query(..., min_length=1, max_length=500, description="搜索关键词"),
    types: Optional[str] = Query(None, description="网盘类型，逗号分隔"),
    limit: int = Query(50, ge=1, le=500),
    alive_only: bool = Query(True),
    strict: bool = Query(False, description="严格模式：连无法验活的网盘一并剔除"),
    verify: bool = Query(True),
    sfw: bool = Query(True, description=SFW_DESC),
    sources: Optional[str] = Query(None, description="限定数据源，逗号分隔"),
) -> JSONResponse:
    kw = _clean_kw(kw)
    type_list = parse_types(types)
    source_list = parse_sources(sources)

    try:
        outcome = await run_search(
            kw,
            types=type_list,
            source_names=source_list,
            do_verify=verify,
            alive_only=alive_only,
            strict=strict,
            sfw=sfw,
            limit=None,
            cache=shared_cache(),
        )
    except Exception:
        # 能走到这里的通常是真正的程序 bug（数据源故障已经在 pipeline 内部被隔离成
        # errors/degraded），必须服务端留痕，而不是只让客户端看到一个 500。
        logger.exception("搜索失败（非流式）kw=%r types=%s sources=%s sfw=%s", kw, types, sources, sfw)
        raise
    _log_search(kw, outcome)
    return JSONResponse(_serialize(outcome, limit))


@app.post("/api/verify")
async def api_verify(req: VerifyRequest) -> dict:
    """按需验活：用户翻到哪里验到哪里，亦支持单卡强制重验（no_cache=True）。

    搜索时的验活预算只覆盖最相关的一批；「显示更多」露出的未校验结果由前端送到这里，
    结果写进同一个验活缓存（死链同样进永久死链表），并失效查询缓存以免后续搜索返回旧状态。
    """
    resources = []
    for item in req.items:
        built = build_resources([RawHit(source="web", kind="recheck", url=item.url, pwd=item.pwd)])
        resources.append(built[0] if built else None)
    targets = [r for r in resources if r is not None]
    if targets:
        async with VerifierPool(cache=shared_cache()) as pool:
            if req.no_cache or _supports_kwarg(pool.verify_all, "no_cache"):
                await pool.verify_all(targets, budget=len(targets), no_cache=req.no_cache)
            else:
                await pool.verify_all(targets, budget=len(targets))
        clear_query_cache()
    return {
        "results": [
            verify_response_item(item, res) for item, res in zip(req.items, resources)
        ]
    }


@app.get("/api/search/stream")
async def api_search_stream(
    kw: str = Query(..., min_length=1, max_length=500),
    types: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=500),
    alive_only: bool = Query(True),
    strict: bool = Query(False),
    verify: bool = Query(True),
    sfw: bool = Query(True, description=SFW_DESC),
    sources: Optional[str] = Query(None, description="限定数据源，逗号分隔"),
) -> StreamingResponse:
    kw = _clean_kw(kw)
    type_list = parse_types(types)
    source_list = parse_sources(sources)

    async def events():
        # 最多缓存最新一帧；客户端慢也不会积累大量完整结果快照。
        queue = asyncio.Queue(maxsize=1)

        async def emit(event, data):
            if queue.full():
                queue.get_nowait()
            queue.put_nowait({"event": event, "data": data})

        async def progress(outcome):
            await emit("progress", _serialize(outcome, limit))

        async def run():
            try:
                outcome = await run_search(
                    kw,
                    types=type_list,
                    source_names=source_list,
                    do_verify=verify,
                    alive_only=alive_only,
                    strict=strict,
                    sfw=sfw,
                    on_progress=progress,
                    cache=shared_cache(),
                )
                _log_search(kw, outcome)
                await emit("complete", _serialize(outcome, limit))
            except Exception as exc:
                logger.exception("流式搜索失败 kw=%r types=%s sources=%s sfw=%s", kw, types, sources, sfw)
                await emit("error", {"message": str(exc)})

        task = asyncio.create_task(run())
        try:
            yield json.dumps({"event": "start"}) + "\n"
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=10)
                except asyncio.TimeoutError:
                    yield json.dumps({"event": "heartbeat"}) + "\n"
                    continue
                yield json.dumps(event, ensure_ascii=False) + "\n"
                if event["event"] in ("complete", "error"):
                    break
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    return StreamingResponse(
        events(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


def serve(host: str = "127.0.0.1", port: int = 8765, reload: bool = False) -> None:
    import uvicorn

    # 先装好项目日志，再起服务：Web 层的异常才有地方落。
    setup_logging()
    logger.info("pansearch Web UI: http://%s:%s (reload=%s)", host, port, reload)
    target = "pansearch.web.server:app" if reload else app
    uvicorn.run(target, host=host, port=port, reload=reload, log_level="info")


__all__ = [
    "INDEX_HTML",
    "SFW_DESC",
    "STATIC_DIR",
    "VERIFY_MAX_ITEMS",
    "VerifyItem",
    "VerifyRequest",
    "app",
    "lifespan",
    "serve",
    "shared_cache",
    "status_fields",
]
