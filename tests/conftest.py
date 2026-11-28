"""测试全局配置。

彻底隔离全部本地 SQLite / 状态文件路径与进程内全局缓存，确保离线 pytest
永远不会读取或污染真实 `.cache/`，也不会跨测试串味。
"""

from __future__ import annotations

import pytest

from pansearch.adapters import pansou
from pansearch.index import text as index_text
from pansearch.search import pipeline


def _reset_web_shared_cache() -> None:
    try:
        from pansearch.web import server as web_server
    except ImportError:
        return
    cache = getattr(web_server, "_shared_cache", None)
    if cache is not None:
        try:
            cache.close()
        except Exception:  # noqa: BLE001
            pass
        web_server._shared_cache = None


@pytest.fixture(autouse=True)
def _isolated_state_and_caches(tmp_path, monkeypatch):
    """隔离所有 DB/状态路径到 tmp_path，并在每条用例前后清理进程内全局状态。"""
    cache_root = tmp_path / "cache"
    monkeypatch.setenv("PANSEARCH_CACHE", str(cache_root))
    monkeypatch.setattr("pansearch.verify.cache.DEFAULT_DB", cache_root / "verify.sqlite3")
    monkeypatch.setattr("pansearch.catalog.health.CACHE_DIR", cache_root)
    monkeypatch.setattr("pansearch.index.store.DEFAULT_DB", cache_root / "tg_index.sqlite3")
    monkeypatch.setattr("pansearch.index.text.DEFAULT_DB", cache_root / "tg_index.sqlite3")
    monkeypatch.setattr("pansearch.ops.maintain.STATE_PATH", cache_root / "maintain-state.json")
    monkeypatch.setattr("pansearch.ops.maintain.LOCK_PATH", cache_root / "maintain.lock")
    monkeypatch.setattr("pansearch.ops.sweep.SWEEP_STATE_PATH", cache_root / "sweep-state.json")

    index_text.reset_cache()
    pansou._HEALTH.clear()
    pipeline.clear_query_cache()
    _reset_web_shared_cache()
    try:
        yield
    finally:
        index_text.reset_cache()
        pansou._HEALTH.clear()
        pipeline.clear_query_cache()
        _reset_web_shared_cache()
