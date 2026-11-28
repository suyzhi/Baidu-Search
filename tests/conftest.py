"""测试全局配置。

查询级缓存是进程内的，跨测试会串味（同一个关键词 + 同一组参数会拿到上一条用例的
结果），所以每条用例前后都清一次。
"""

from __future__ import annotations

import pytest

from pansearch.search import pipeline


@pytest.fixture(autouse=True)
def _isolated_verify_db(tmp_path, monkeypatch):
    """验活缓存 / 永久死链表默认落在 .cache/index.sqlite3：用例里构造的假链接一旦被
    模拟成"失效"就会写进真实的死链表，之后真实搜索会把同键资源直接跳过。"""
    monkeypatch.setattr("pansearch.verify.cache.DEFAULT_DB", tmp_path / "verify.sqlite3")


@pytest.fixture(autouse=True)
def _clear_query_cache():
    pipeline.clear_query_cache()
    yield
    pipeline.clear_query_cache()
