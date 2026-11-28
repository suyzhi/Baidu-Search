"""只读诊断模块（ops/doctor.py）离线测试。

覆盖：
  · 严格只读：空缓存目录不创建任何 DB 文件；在外部持有 BEGIN IMMEDIATE 写锁时仍可读；
  · 离线全量诊断（DB 健康 / journal_mode / FTS5 / integrity quick_check / 配置校验 /
    运维保鲜与死进程锁 / launchd plist 目标路径 / 高产出暂停频道 & 冷却禁用站点）；
  · 退出码语义（ok=0, fail=1, warn=2）与 JSON 序列化；
  · live=True 联网探针（全部离线 mock httpx.Client）；
  · collect_status() 轻量快照结构、30s TTL 缓存、本地回环端口探测。
"""

from __future__ import annotations

import ast
import json
import os
import plistlib
import socket
import sqlite3
import time
from datetime import datetime
from pathlib import Path

import httpx

from pansearch.catalog.health import SiteHealth
from pansearch.core import config as cfg_mod
from pansearch.core.models import Status, VerifyResult
from pansearch.index.parser import TgMessage
from pansearch.index.store import TgIndex
from pansearch.ops import doctor, maintain, sweep
from pansearch.verify.cache import VerifyCache


def _seed_healthy_env(tmp_path: Path, monkeypatch):
    """在 tmp_path 下构造一个全部检查均为 ok 的完整只读环境。"""
    cache_root = tmp_path / "cache"
    cache_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PANSEARCH_CACHE", str(cache_root))
    monkeypatch.setattr("pansearch.verify.cache.DEFAULT_DB", cache_root / "index.sqlite3")
    monkeypatch.setattr("pansearch.index.store.DEFAULT_DB", cache_root / "tg_index.sqlite3")
    monkeypatch.setattr("pansearch.catalog.health.CACHE_DIR", cache_root)
    monkeypatch.setattr(maintain, "STATE_PATH", cache_root / "maintain-state.json")
    monkeypatch.setattr(maintain, "LOCK_PATH", cache_root / "maintain.lock")
    monkeypatch.setattr(sweep, "SWEEP_STATE_PATH", cache_root / "sweep-state.json")

    with TgIndex(cache_root / "tg_index.sqlite3") as idx:
        idx.upsert([
            TgMessage("good_ch", 1, None, "沙丘 4K", [{"url": "https://pan.quark.cn/s/ok0001"}])
        ])
        idx.mark_channel("good_ch", newest=1, oldest=1)

    with VerifyCache(cache_root / "index.sqlite3", ttl_hours=6) as vc:
        vc.put("quark:pan.quark.cn/s/ok0001", VerifyResult(status=Status.ALIVE))

    with SiteHealth(cache_root / "site_health.sqlite3") as sh:
        sh.record("mikanani.me", hits=10)

    maintain.save_state({
        "last_run": time.time() - 1800,
        "runs": 3,
        "last_report": {"finished_at": "2026-11-28T10:00:00+00:00", "elapsed": 12.3, "errors": []},
    })
    (cache_root / "sweep-state.json").write_text(
        json.dumps({"date": datetime.now().strftime("%Y-%m-%d"), "checked": 40}),
        encoding="utf-8",
    )

    agents = tmp_path / "LaunchAgents"
    agents.mkdir()
    doctor.reset_status_cache()
    return cache_root, agents


# ---------------------------------------------------------------- 边界与严格只读
def test_doctor_has_no_adapters_import_or_dot_conn_access():
    src = Path(doctor.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and "adapters" in node.module:
            raise AssertionError(f"ops/doctor.py 禁止导入 adapters：{node.module}")
        if isinstance(node, ast.Attribute):
            assert node.attr != "conn", "ops/doctor.py 禁止访问 .conn"


def test_doctor_and_collect_status_are_strictly_read_only(tmp_path, monkeypatch):
    empty_cache = tmp_path / "nonexistent_cache"
    monkeypatch.setenv("PANSEARCH_CACHE", str(empty_cache))
    monkeypatch.setattr("pansearch.verify.cache.DEFAULT_DB", empty_cache / "index.sqlite3")
    monkeypatch.setattr("pansearch.index.store.DEFAULT_DB", empty_cache / "tg_index.sqlite3")
    monkeypatch.setattr("pansearch.catalog.health.CACHE_DIR", empty_cache)
    monkeypatch.setattr(maintain, "STATE_PATH", empty_cache / "maintain-state.json")
    monkeypatch.setattr(maintain, "LOCK_PATH", empty_cache / "maintain.lock")
    monkeypatch.setattr(sweep, "SWEEP_STATE_PATH", empty_cache / "sweep-state.json")
    doctor.reset_status_cache()

    rep = doctor.run_doctor(launch_agents_dir=tmp_path / "no_agents")
    st = doctor.collect_status(ttl=0, probe_local=False)

    assert not empty_cache.exists(), "只读诊断绝不能创建 .cache 目录或任何 SQLite 文件"
    assert rep.status == "warn"
    assert rep.exit_code == 2
    assert st["index"]["exists"] is False


def test_doctor_reads_cleanly_while_writer_holds_immediate_lock(tmp_path, monkeypatch):
    cache_root, agents = _seed_healthy_env(tmp_path, monkeypatch)
    writer = sqlite3.connect(str(cache_root / "tg_index.sqlite3"), isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    try:
        rep = doctor.run_doctor(launch_agents_dir=agents)
        st = doctor.collect_status(ttl=0, probe_local=False)
        assert rep.status == "ok"
        assert rep.exit_code == 0
        assert st["status"] == "ok"
        assert st["index"]["messages"] == 1
    finally:
        writer.execute("ROLLBACK")
        writer.close()


# ---------------------------------------------------------------- 健康基线 & DB / 配置 / 运维检查
def test_doctor_healthy_baseline_and_integrity_check(tmp_path, monkeypatch):
    _, agents = _seed_healthy_env(tmp_path, monkeypatch)
    rep = doctor.run_doctor(integrity=True, launch_agents_dir=agents)
    assert rep.status == "ok", [c.to_dict() for c in rep.checks if c.status != "ok"]
    assert rep.exit_code == 0
    assert rep.duration_ms < 2000
    payload = rep.to_dict()
    assert payload["exit_code"] == 0
    by_name = {c["name"]: c for c in payload["checks"]}
    assert by_name["db.tg_index"]["detail"]["fts_built"] is True
    assert by_name["db.tg_index"]["detail"]["integrity_ok"] is True
    assert by_name["config.sites"]["status"] == "ok"
    assert by_name["config.tg_channels"]["status"] == "ok"
    assert by_name["config.yaml"]["status"] == "ok"


def test_doctor_warns_non_wal_and_fails_corrupted_db(tmp_path, monkeypatch):
    cache_root, agents = _seed_healthy_env(tmp_path, monkeypatch)
    # 将 site_health.sqlite3 改为 rollback delete 模式 -> 触发 warn
    db = sqlite3.connect(str(cache_root / "site_health.sqlite3"))
    db.execute("PRAGMA journal_mode=DELETE")
    db.close()

    rep_warn = doctor.run_doctor(launch_agents_dir=agents)
    by_name = {c.name: c for c in rep_warn.checks}
    assert by_name["db.site_health"].status == "warn"
    assert "DELETE" in by_name["db.site_health"].summary.upper()
    assert rep_warn.status == "warn"
    assert rep_warn.exit_code == 2

    # 破坏验活库文件 -> 触发 fail
    (cache_root / "index.sqlite3").write_bytes(b"not a valid sqlite file!!!")
    rep_fail = doctor.run_doctor(integrity=True, launch_agents_dir=agents)
    by_name_fail = {c.name: c for c in rep_fail.checks}
    assert by_name_fail["db.verify_cache"].status == "fail"
    assert rep_fail.status == "fail"
    assert rep_fail.exit_code == 1


def test_doctor_detects_config_errors_and_duplicates(tmp_path, monkeypatch):
    _, agents = _seed_healthy_env(tmp_path, monkeypatch)
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    monkeypatch.setenv("PANSEARCH_CONFIG", str(cfg_dir))
    cfg_mod.reload_config()
    try:
        (cfg_dir / "sources.yaml").write_text("sources: {}\n", encoding="utf-8")
        (cfg_dir / "pan_errno.yaml").write_text("default: unknown\n", encoding="utf-8")
        (cfg_dir / "baidu_errno.yaml").write_text("default: unknown\n", encoding="utf-8")
        (cfg_dir / "tg_channels.txt").write_text("Quark_Movies\nquark_movies\nother\n", encoding="utf-8")
        (cfg_dir / "sites.yaml").write_text(
            "sites:\n"
            "  - name: badsite\n"
            "    domain: bad.example\n"
            "    search: https://bad.example/search\n"
            "    result_re: 'https://bad\\.example/[a-z'\n"
            "    verified: true\n",
            encoding="utf-8",
        )

        rep = doctor.run_doctor(launch_agents_dir=agents)
        by_name = {c.name: c for c in rep.checks}
        assert by_name["config.sites"].status == "fail"
        assert by_name["config.tg_channels"].status == "warn"
        assert by_name["config.tg_channels"].detail["case_duplicates"] == 1
        assert rep.exit_code == 1
    finally:
        monkeypatch.delenv("PANSEARCH_CONFIG", raising=False)
        cfg_mod.reload_config()


def test_doctor_detects_stale_ops_dead_lock_launchd_and_asset_alerts(tmp_path, monkeypatch):
    cache_root, agents = _seed_healthy_env(tmp_path, monkeypatch)

    # 1. 陈旧维护/巡检状态
    maintain.save_state({"last_run": time.time() - 72 * 3600, "runs": 1, "last_report": {}})
    (cache_root / "sweep-state.json").write_text(
        json.dumps({"date": "2020-01-01", "checked": 0}), encoding="utf-8"
    )
    # 2. 死进程残留锁
    monkeypatch.setattr(doctor, "pid_is_alive", lambda pid: False)
    (cache_root / "maintain.lock").write_text(
        json.dumps({"pid": 999999, "token": "dead", "started_at": time.time() - 10}),
        encoding="utf-8",
    )
    # 3. 高产出 TG 频道被连续空页暂停
    db = sqlite3.connect(str(cache_root / "tg_index.sqlite3"))
    db.execute(
        "INSERT OR REPLACE INTO tg_channels (channel, msg_count, link_count, empty_streak, exhausted)"
        " VALUES ('kfcfoodcourt', 25000, 19159, 4, 0)"
    )
    db.commit()
    db.close()
    # 4. 站点健康度出现冷却禁用站
    with SiteHealth(cache_root / "site_health.sqlite3") as sh:
        for _ in range(6):
            sh.record("broken.example", hits=0, error="http:502")
    # 5. launchd plist 指向不存在的路径
    bad_plist = {
        "Label": "com.pansearch.maintain",
        "ProgramArguments": [str(tmp_path / "missing_pansearch_bin"), "maintain"],
        "WorkingDirectory": str(tmp_path / "missing_dir"),
    }
    (agents / "com.pansearch.maintain.plist").write_bytes(plistlib.dumps(bad_plist))

    rep = doctor.run_doctor(launch_agents_dir=agents)
    by_name = {c.name: c for c in rep.checks}
    assert by_name["ops.maintain"].status == "warn"
    assert by_name["ops.sweep"].status == "warn"
    assert by_name["ops.lock"].status == "warn"
    assert by_name["ops.lock"].detail["pid_alive"] is False
    assert by_name["assets.tg_channels"].status == "warn"
    assert by_name["assets.tg_channels"].detail["paused_valuable"] == 1
    assert by_name["assets.site_health"].status == "warn"
    assert len(by_name["assets.site_health"].detail["disabled"]) == 1
    assert by_name["ops.launchd"].status == "fail"
    assert rep.status == "fail"
    assert rep.exit_code == 1


# ---------------------------------------------------------------- live=True 探针（离线 mock）
def test_doctor_live_probes_mocked(tmp_path, monkeypatch):
    _, agents = _seed_healthy_env(tmp_path, monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if ":8888" in url:
            return httpx.Response(200, json={"data": []})
        if ":8889" in url:
            return httpx.Response(403, text="JSON disabled")
        if "t.me/s/" in url:
            return httpx.Response(200, text="<html>ok</html>")
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    real_client = httpx.Client

    def _mock_client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_client(*args, **kwargs)

    monkeypatch.setattr(doctor.httpx, "Client", _mock_client)

    rep = doctor.run_doctor(live=True, launch_agents_dir=agents)
    by_name = {c.name: c for c in rep.checks}
    assert by_name["live.pansou"].status == "ok"
    assert by_name["live.searxng"].status == "fail"
    assert by_name["live.telegram"].status == "ok"
    assert rep.exit_code == 1


# ---------------------------------------------------------------- collect_status + TTL 缓存 + 本地探活
def test_collect_status_schema_caching_and_local_probe(tmp_path, monkeypatch):
    cache_root, _ = _seed_healthy_env(tmp_path, monkeypatch)

    # 起一个临时本地监听端口验证 _tcp_probe_local 的真实可达/不可达判定
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    open_port = srv.getsockname()[1]

    closed_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    closed_sock.bind(("127.0.0.1", 0))
    closed_port = closed_sock.getsockname()[1]
    closed_sock.close()

    monkeypatch.setattr(
        doctor,
        "_local_service_urls",
        lambda: (f"http://127.0.0.1:{open_port}", f"http://127.0.0.1:{closed_port}/search?q={{q}}"),
    )
    doctor.reset_status_cache()
    try:
        st1 = doctor.collect_status(ttl=30.0, probe_local=True)
        assert st1["status"] == "ok"
        assert set(st1.keys()) == {"status", "index", "cache", "services", "warnings", "checked_at"}
        assert set(st1["index"].keys()) == {
            "exists",
            "messages",
            "with_links",
            "channels",
            "paused_valuable",
            "size_mb",
        }
        assert set(st1["cache"].keys()) == {"total", "dead", "stale"}
        assert st1["index"]["exists"] is True
        assert st1["index"]["messages"] == 1
        assert st1["index"]["with_links"] == 1
        assert st1["index"]["channels"] == 1
        assert st1["index"]["paused_valuable"] == 0
        assert st1["cache"]["total"] == 1
        assert st1["services"] == {"pansou_local": True, "searxng_local": False}

        # 命中 30s TTL 缓存：即便改动 DB 仍返回缓存快照，reset 后才刷新
        with VerifyCache(cache_root / "index.sqlite3", ttl_hours=6) as vc:
            vc.put("quark:pan.quark.cn/s/ok0002", VerifyResult(status=Status.ALIVE))
        st_cached = doctor.collect_status(ttl=30.0, probe_local=True)
        assert st_cached["cache"]["total"] == 1

        doctor.reset_status_cache()
        st_fresh = doctor.collect_status(ttl=30.0, probe_local=False)
        assert st_fresh["cache"]["total"] == 2
        assert st_fresh["services"] == {"pansou_local": False, "searxng_local": False}
    finally:
        srv.close()
