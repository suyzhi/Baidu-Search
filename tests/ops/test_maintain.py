"""定时维护测试（离线）。

覆盖维护管道的关键不变量：
  · 资源键还原成 URL（百度的键里只有 surl，必须拼回 pan.baidu.com/s/<surl>）；
  · 复验队列选择（含百度裸 surl 归一、按最久没验排序、避免大量近期死链队头饿死活链）；
  · 原子 PID 感知锁（死进程立即可回收、活进程超时也绝不偷锁、按 token 释放、force=True 绝不误删他人锁）；
  · 统计与落盘（alive 不重复叠加 need_pwd/wrong_pwd、elapsed/finished_at 先于 save_state 填充、latest+deepen 统计合并）。
"""

from __future__ import annotations

import json
import os
import time

import httpx
import pytest

from pansearch.core.models import RawHit, Status, VerifyResult
from pansearch.ops import maintain
from pansearch.parsing.dedupe import build_resources
from pansearch.verify.baidu import BaiduVerifier
from pansearch.verify.cache import CACHE_VERSION, VerifyCache


def make_cache(tmp_path, entries):
    """造一个带条目的验活缓存：entries = [(resource_key, pwd, status, age_hours)]"""
    cache = VerifyCache(tmp_path / "c.sqlite3", ttl_hours=6)
    for key, pwd, status, age in entries:
        cache.put(key, VerifyResult(status=Status(status)), pwd=pwd)
        old = time.time() - age * 3600
        cache.conn.execute(
            "UPDATE verify_cache SET checked_at = ? WHERE surl = ?",
            (old, cache.make_key(key, pwd)),
        )
    cache.conn.commit()
    return cache


# ---------------------------------------------------------------- 键 → URL
@pytest.mark.parametrize(
    "key,expect",
    [
        ("baidu:1AbCdEf", "https://pan.baidu.com/s/1AbCdEf"),
        ("quark:pan.quark.cn/s/abc123", "https://pan.quark.cn/s/abc123"),
        ("115:115cdn.com/s/xyz", "https://115cdn.com/s/xyz"),
        ("alipan:www.alipan.com/s/abc", "https://www.alipan.com/s/abc"),
        ("", None),
        ("nonsense", None),
        ("baidu:", None),
    ],
)
def test_rebuild_url(key, expect):
    assert maintain.rebuild_url(key) == expect


# ---------------------------------------------------------------- 队列选择
def test_stale_resources_orders_by_age_and_skips_fresh_dead(tmp_path):
    cache = make_cache(
        tmp_path,
        [
            ("baidu:AAAAAAAA", "aaaa", "alive", 240),  # 最久
            ("baidu:BBBBBBBB", "bbbb", "alive", 120),
            ("baidu:CCCCCCCC", "cccc", "dead", 10),  # 刚确认死掉：不该再花预算
            ("baidu:DDDDDDDD", None, "not_found", 5),
            ("quark:pan.quark.cn/s/xyz", None, "alive", 200),
        ],
    )
    resources, picked = maintain.stale_resources(cache, older_than_hours=6, limit=10)
    keys = [p["key"] for p in picked]
    assert "baidu:CCCCCCCC" not in keys, "刚判死的链接不该反复验"
    assert "baidu:DDDDDDDD" not in keys
    assert keys[0] == "baidu:AAAAAAAA", "最久没验的排最前"
    assert {r.url for r in resources} == {
        "https://pan.baidu.com/s/AAAAAAAA",
        "https://pan.baidu.com/s/BBBBBBBB",
        "https://pan.quark.cn/s/xyz",
    }
    cache.close()


def test_stale_resources_recovers_bare_baidu_surls_and_avoids_dead_starvation(tmp_path):
    """百度裸 surl 必须正确重建为 URL；大量未满 30 天的死链绝不能饿死过期活链。"""
    now = 1_800_000_000.0
    cache = VerifyCache(tmp_path / "starve.sqlite3", ttl_hours=6)
    try:
        # 1200 条 10 天前判死的死链（早于活链的 2 天，但未满 30 天重验门槛）
        cache.conn.executemany(
            "INSERT INTO verify_cache (surl, status, checked_at) VALUES (?, 'dead', ?)",
            [
                (cache.make_key(f"quark:pan.quark.cn/s/dead{i:04d}"), now - 10 * 86400 - i)
                for i in range(1200)
            ],
        )
        # 3 条 2 天前的百度裸 surl 活链
        cache.conn.executemany(
            "INSERT INTO verify_cache (surl, status, checked_at) VALUES (?, 'alive', ?)",
            [
                (cache.make_key(f"1BareSurl{i:02d}", "abcd"), now - 48 * 3600 + i)
                for i in range(3)
            ],
        )
        cache.conn.commit()

        resources, picked = maintain.stale_resources(cache, older_than_hours=6, limit=5, now=now)
        assert len(picked) == 3
        assert {r.url for r in resources} == {
            "https://pan.baidu.com/s/1BareSurl00",
            "https://pan.baidu.com/s/1BareSurl01",
            "https://pan.baidu.com/s/1BareSurl02",
        }
        assert {r.pwd for r in resources} == {"abcd"}
    finally:
        cache.close()


def test_stale_resources_retries_long_dead(tmp_path):
    """死链超过 dead_retry_days 再验一次：分享者可能重新上传。"""
    cache = make_cache(tmp_path, [("baidu:ZZZZZZZZ", None, "dead", 24 * 40)])
    resources, picked = maintain.stale_resources(cache, older_than_hours=6, limit=5)
    assert len(picked) == 1 and len(resources) == 1
    cache.close()


def test_stale_resources_respects_limit(tmp_path):
    cache = make_cache(tmp_path, [(f"baidu:{i:08d}", None, "alive", 100 + i) for i in range(10)])
    _, picked = maintain.stale_resources(cache, older_than_hours=6, limit=3)
    assert len(picked) == 3
    cache.close()


async def test_baidu_rows_written_by_verifier_are_rechecked(tmp_path):
    """回归（PR #1）：BaiduVerifier 按裸 surl 写缓存（v2|1AbC…|pwd），过期后必须能被挑中并写回同一行。"""
    surl = "1AbCdEfGhIjKlMnOpQrStUv"
    cache = VerifyCache(tmp_path / "c.sqlite3", ttl_hours=6)
    verifier = BaiduVerifier(
        cfg={"rate_limit_qps": 0, "concurrency": 2, "timeout": 5, "retries": 0},
        cache=cache,
    )
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, json={"errno": 0})

    verifier._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    verifier._warmed = True
    try:
        res = build_resources([
            RawHit(source="t", kind="t", url=f"https://pan.baidu.com/s/{surl}", pwd="abcd")
        ])[0]
        await verifier.verify(res)
        rows = [r[0] for r in cache.conn.execute("SELECT surl FROM verify_cache")]
        assert rows == [cache.make_key(surl, "abcd")], "百度缓存键应是裸 surl"

        cache.conn.execute(
            "UPDATE verify_cache SET checked_at = ?", (time.time() - 48 * 3600,)
        )
        cache.conn.commit()

        resources, picked = maintain.stale_resources(cache, older_than_hours=6, limit=10)
        assert [p["key"] for p in picked] == [f"baidu:{surl}"]
        assert [(r.url, r.surl, r.pwd) for r in resources] == [
            (f"https://pan.baidu.com/s/{surl}", surl, "abcd")
        ]

        # 复验必须写回同一行，否则它会一直卡在队列最前面
        calls.clear()
        await verifier.verify(resources[0], use_cache=False)
        assert calls, "复验应真的发出请求"
        assert cache.pending_count(6) == 0
    finally:
        await verifier._client.aclose()
        cache.close()


def test_old_cache_version_rows_do_not_clog_recheck_window(tmp_path):
    """回归（PR #1）：旧 CACHE_VERSION 前缀 / 无前缀的行不会再被 put 刷新，不能堵住复验队列。"""
    limit = 3
    cache = make_cache(
        tmp_path,
        [
            ("1ALIVE01", None, "alive", 8),
            ("1ALIVE02", None, "alive", 7),
        ],
    )
    old = time.time() - 24 * 20 * 3600
    cache.conn.executemany(
        "INSERT INTO verify_cache (surl, status, checked_at) VALUES (?, 'alive', ?)",
        [(f"v{CACHE_VERSION - 1}|1OLDVER{i:02d}|", old - i) for i in range(limit * 5)]
        + [("no-version-prefix", old)],
    )
    cache.conn.commit()
    _, picked = maintain.stale_resources(cache, older_than_hours=6, limit=limit)
    assert [p["key"] for p in picked] == ["baidu:1ALIVE01", "baidu:1ALIVE02"]
    assert cache.pending_count(6) == 2
    cache.close()


# ---------------------------------------------------------------- 原子 PID 感知锁
def test_lock_is_atomic_pid_aware_and_token_guarded(tmp_path, monkeypatch):
    lock = tmp_path / "maintain.lock"
    monkeypatch.setattr(maintain, "LOCK_PATH", lock)

    tok1 = maintain.acquire_lock()
    assert isinstance(tok1, str) and len(tok1) > 0
    info = json.loads(lock.read_text(encoding="utf-8"))
    assert info["pid"] == os.getpid()
    assert info["token"] == tok1
    assert isinstance(info["started_at"], float)

    # 第二次抢锁必须失败
    assert maintain.acquire_lock() is None

    # 错误 token 绝不能删除别人的锁
    assert maintain.release_lock("wrong-token") is False
    assert lock.exists()

    # 正确 token 成功释放
    assert maintain.release_lock(tok1) is True
    assert not lock.exists()

    # 活进程即使跑了 5 小时（> LOCK_STALE_SECONDS）也绝不能被偷锁
    lock.write_text(
        json.dumps({"pid": os.getpid(), "token": "live-holder", "started_at": time.time() - 5 * 3600}),
        encoding="utf-8",
    )
    assert maintain.acquire_lock() is None, "活进程持有的长耗时锁绝不能被抢走"
    assert json.loads(lock.read_text(encoding="utf-8"))["token"] == "live-holder"

    # 死进程的锁哪怕只过了 1 秒也要立即回收（无需傻等 3 小时）
    monkeypatch.setattr(maintain, "pid_is_alive", lambda pid: pid == os.getpid())
    lock.write_text(
        json.dumps({"pid": 999999, "token": "dead-holder", "started_at": time.time() - 1}),
        encoding="utf-8",
    )
    tok2 = maintain.acquire_lock()
    assert isinstance(tok2, str) and tok2 != "dead-holder"
    assert json.loads(lock.read_text(encoding="utf-8"))["pid"] == os.getpid()
    assert maintain.release_lock(tok2) is True


async def test_run_maintenance_force_never_deletes_other_live_lock(tmp_path, monkeypatch):
    lock = tmp_path / "maintain.lock"
    state = tmp_path / "maintain-state.json"
    monkeypatch.setattr(maintain, "LOCK_PATH", lock)
    monkeypatch.setattr(maintain, "STATE_PATH", state)

    # 模拟另一个活进程已持有锁
    other_payload = {"pid": os.getpid(), "token": "other-live-token", "started_at": time.time()}
    lock.write_text(json.dumps(other_payload), encoding="utf-8")

    report = await maintain.run_maintenance(force=True, skip_index=True, skip_verify=True)
    assert report.skipped is None
    assert lock.exists(), "force=True 跳过抢锁，绝不能在 finally 里删除其他活进程的锁"
    assert json.loads(lock.read_text(encoding="utf-8"))["token"] == "other-live-token"


# ---------------------------------------------------------------- 维护主流程与统计修复
async def test_run_maintenance_skips_when_recent(tmp_path, monkeypatch):
    monkeypatch.setattr(maintain, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(maintain, "LOCK_PATH", tmp_path / "lock.json")
    maintain.save_state({"last_run": time.time() - 60})  # 1 分钟前刚跑过

    report = await maintain.run_maintenance(min_interval_hours=6.0, skip_index=True, skip_verify=True)
    assert report.skipped and "小时" in report.skipped
    assert maintain.LOCK_PATH.exists() is False, "跳过时不该留下锁"


async def test_run_maintenance_merges_latest_and_deepen_and_persists_elapsed(tmp_path, monkeypatch):
    monkeypatch.setattr(maintain, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(maintain, "LOCK_PATH", tmp_path / "lock.json")

    seen_calls: list[dict] = []

    async def fake_index(**kwargs):
        seen_calls.append(dict(kwargs))
        if kwargs.get("deepen"):
            # 所有频道已挖到底：deepen 全 0，不得覆盖 latest 的产出
            return {
                "channels": 0,
                "pages": 0,
                "messages": 0,
                "new": 0,
                "errors": 0,
                "skipped_exhausted": 430,
            }
        return {
            "channels": 420,
            "pages": 500,
            "messages": 3200,
            "new": 42,
            "errors": 1,
            "caught_up": 415,
        }

    monkeypatch.setattr(maintain, "ensure_index", fake_index)

    report = await maintain.run_maintenance(force=True, index_pages=3, verify_limit=0)
    assert len(seen_calls) == 2
    assert seen_calls[0].get("deepen") is not True
    assert seen_calls[1]["deepen"] is True and seen_calls[1]["pages"] == 3

    # latest + deepen 合并后保留真实产出，不被空 deepen 覆盖
    assert report.index["channels"] == 420
    assert report.index["pages"] == 500
    assert report.index["messages"] == 3200
    assert report.index["new"] == 42
    assert report.index["latest_new"] == 42
    assert report.index["deepen_new"] == 0
    assert report.index["skipped_exhausted"] == 430
    assert report.skipped is None

    # elapsed 和 finished_at 必须在 save_state() 之前已落盘
    saved = maintain.load_state()
    assert saved["runs"] == 1
    assert saved["last_report"]["finished_at"] != ""
    assert saved["last_report"]["finished_at"] == report.finished_at
    assert saved["last_report"]["elapsed"] == report.elapsed
    assert maintain.LOCK_PATH.exists() is False


async def test_run_maintenance_alive_not_double_counted(tmp_path, monkeypatch):
    """VerifierPool.stats['alive'] 已包含 need_pwd/wrong_pwd，report.verify 绝不能二次累加。"""
    monkeypatch.setattr(maintain, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(maintain, "LOCK_PATH", tmp_path / "lock.json")

    cache = make_cache(
        tmp_path,
        [
            ("baidu:1AAA0001", "aaaa", "alive", 48),
            ("baidu:1AAA0002", None, "alive", 48),
            ("baidu:1AAA0003", "xxxx", "alive", 48),
            ("baidu:1AAA0004", None, "alive", 48),
        ],
    )
    cache.close()

    class _FakePool:
        def __init__(self, cache=None):
            self.cache = cache
            # 模拟 VerifierPool._tally 的真实语义：alive=3 (1 pure + 1 need_pwd + 1 wrong_pwd), dead=1
            self.stats = {
                "checked": 4,
                "alive": 3,
                "need_pwd": 1,
                "wrong_pwd": 1,
                "dead": 1,
                "unsupported": 0,
                "error": 0,
            }

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        async def verify_all(self, resources, *, budget=0):
            return None

    monkeypatch.setattr(maintain, "VerifyCache", lambda ttl_hours=6: VerifyCache(tmp_path / "c.sqlite3", ttl_hours=ttl_hours))
    monkeypatch.setattr(maintain, "VerifierPool", _FakePool)

    report = await maintain.run_maintenance(force=True, skip_index=True, verify_limit=10)
    ver = report.verify
    assert ver["checked"] == 4
    assert ver["alive"] == 3, "alive 不能把 need_pwd 和 wrong_pwd 重复加进去变成 5"
    assert ver["alive"] <= ver["checked"]
    assert ver["alive_verified"] == 1
    assert ver["need_pwd"] == 1
    assert ver["wrong_pwd"] == 1
    assert ver["dead"] == 1
