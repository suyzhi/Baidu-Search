"""只读系统诊断与轻量状态采集（供 `pansearch doctor` 与 Web `/api/status` 共用）。

设计红线：
  * 全部 SQLite 检查严格使用 `file:<path>?mode=ro` 只读 URI，绝不建库、不写 DDL、不抢写锁；
  * 全部 TG 索引统计走 O(channels) 的 `tg_channels` 聚合，绝不对 15GB `tg_messages` 做全表扫描；
  * 离线诊断目标 <200ms；联网探测仅在显式 `live=True` 时触发（3s 短超时）。
"""

from __future__ import annotations

import json
import plistlib
import re
import socket
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

import httpx
import yaml

from ..catalog import health as catalog_health
from ..catalog.store import SiteEntry, validate_entry
from ..core.config import (
    cache_dir,
    config_dir,
    site_health_db_path,
    sources_config,
    tg_index_db_path,
    verify_db_path,
    verify_ttl_hours,
    yaml_load,
)
from ..core.http import default_ssl_context
from ..index import store as index_store
from ..index.crawler import EMPTY_SKIP_STREAK, VALUABLE_CHANNEL_MIN_LINKS
from ..verify import cache as verify_cache_mod
from .maintain import LOCK_STALE_SECONDS, lock_path, pid_is_alive, state_path
from .sweep import sweep_state_path

CheckStatus = Literal["ok", "warn", "fail"]
_STATUS_RANK: dict[str, int] = {"ok": 0, "warn": 1, "fail": 2}
_MAINTAIN_STALE_HOURS = 48.0
_SWEEP_STALE_DAYS = 3
_FREELIST_WARN_RATIO = 0.25
_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

# `/api/status` 30s 进程内缓存（按环境路径 + probe_local 分桶，避免测试与多实例串味）
_STATUS_CACHE_LOCK = threading.Lock()
_STATUS_CACHE: dict[tuple[bool, str, str, str], tuple[float, dict]] = {}


@dataclass
class DoctorCheck:
    name: str
    status: CheckStatus
    summary: str
    detail: dict | list | str | None = None

    def to_dict(self) -> dict:
        out: dict = {
            "name": self.name,
            "status": self.status,
            "summary": self.summary,
        }
        if self.detail is not None:
            out["detail"] = self.detail
        return out


@dataclass
class DoctorReport:
    status: CheckStatus
    checks: list[DoctorCheck] = field(default_factory=list)
    checked_at: str = ""
    duration_ms: float = 0.0
    summary: str = ""

    @property
    def exit_code(self) -> int:
        if self.status == "fail":
            return 1
        if self.status == "warn":
            return 2
        return 0

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "exit_code": self.exit_code,
            "checked_at": self.checked_at,
            "duration_ms": self.duration_ms,
            "summary": self.summary,
            "checks": [c.to_dict() for c in self.checks],
        }


# ------------------------------------------------------------------ 路径与只读 SQLite
def _resolve_tg_db() -> Path:
    path = tg_index_db_path()
    if path.exists():
        return path
    cand = Path(index_store.DEFAULT_DB)
    if cand != path and cand.exists():
        return cand
    return path


def _resolve_verify_db() -> Path:
    path = verify_db_path()
    if path.exists():
        return path
    cand = Path(verify_cache_mod.DEFAULT_DB)
    if cand != path and cand.exists():
        return cand
    return path


def _resolve_site_health_db() -> Path:
    path = site_health_db_path()
    if path.exists():
        return path
    cand = Path(catalog_health.CACHE_DIR) / "site_health.sqlite3"
    if cand != path and cand.exists():
        return cand
    return path


def _open_ro(path: Path, timeout: float = 1.0) -> sqlite3.Connection:
    uri = f"{path.resolve().as_uri()}?mode=ro"
    db = sqlite3.connect(uri, uri=True, timeout=timeout)
    db.execute(f"PRAGMA busy_timeout={int(timeout * 1000)}")
    return db


def _size_mb(path: Path) -> float:
    try:
        total = path.stat().st_size
        wal = path.with_name(path.name + "-wal")
        if wal.exists():
            total += wal.stat().st_size
        return round(total / (1024 * 1024), 2)
    except OSError:
        return 0.0


def _rollup_status(statuses: list[CheckStatus]) -> CheckStatus:
    best: CheckStatus = "ok"
    for st in statuses:
        if _STATUS_RANK.get(st, 0) > _STATUS_RANK[best]:
            best = st
    return best


def _table_exists(db: sqlite3.Connection, name: str) -> bool:
    row = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


# ------------------------------------------------------------------ 1. SQLite 健康检查
def _check_sqlite_db(
    check_name: str,
    label: str,
    path: Path,
    *,
    expect_fts: bool = False,
    integrity: bool = False,
) -> DoctorCheck:
    if not path.exists():
        return DoctorCheck(
            name=check_name,
            status="warn",
            summary=f"{label} 尚未初始化（文件不存在）",
            detail={"path": str(path), "exists": False, "size_mb": 0.0},
        )

    size_mb = _size_mb(path)
    try:
        db = _open_ro(path)
    except sqlite3.Error as exc:
        return DoctorCheck(
            name=check_name,
            status="fail",
            summary=f"{label} 无法以只读模式打开：{exc}",
            detail={"path": str(path), "exists": True, "size_mb": size_mb, "error": str(exc)},
        )

    issues: list[str] = []
    status: CheckStatus = "ok"
    detail: dict = {"path": str(path), "exists": True, "size_mb": size_mb}
    try:
        mode_row = db.execute("PRAGMA journal_mode").fetchone()
        journal_mode = str(mode_row[0]).lower() if mode_row else "unknown"
        freelist_row = db.execute("PRAGMA freelist_count").fetchone()
        page_count_row = db.execute("PRAGMA page_count").fetchone()
        freelist = int(freelist_row[0]) if freelist_row else 0
        page_count = int(page_count_row[0]) if page_count_row else 0
        freelist_ratio = round(freelist / page_count, 4) if page_count > 0 else 0.0

        detail.update({
            "journal_mode": journal_mode,
            "freelist_count": freelist,
            "page_count": page_count,
            "freelist_ratio": freelist_ratio,
        })

        if journal_mode != "wal":
            status = _rollup_status([status, "warn"])
            issues.append(f"journal_mode={journal_mode}（建议 WAL）")

        if freelist > 0 and freelist_ratio >= _FREELIST_WARN_RATIO:
            status = _rollup_status([status, "warn"])
            issues.append(f"空闲页占比 {freelist_ratio * 100:.1f}%（freelist={freelist}）")

        if expect_fts:
            fts_built = False
            if _table_exists(db, "tg_meta"):
                row = db.execute("SELECT value FROM tg_meta WHERE key = 'fts_built'").fetchone()
                fts_built = bool(row and str(row[0]) == "1")
            detail["fts_built"] = fts_built
            has_msgs = _table_exists(db, "tg_messages") and (
                db.execute("SELECT 1 FROM tg_messages LIMIT 1").fetchone() is not None
            )
            if has_msgs and not fts_built:
                status = _rollup_status([status, "warn"])
                issues.append("FTS5 索引未构建（检索将回退慢速 LIKE）")
            elif fts_built and _table_exists(db, "tg_fts_docsize") and _table_exists(db, "tg_channels"):
                fts_docs = int(
                    (db.execute("SELECT COUNT(*) FROM tg_fts_docsize").fetchone() or [0])[0] or 0
                )
                total_msgs = int(
                    (db.execute("SELECT COALESCE(SUM(msg_count), 0) FROM tg_channels").fetchone() or [0])[0]
                    or 0
                )
                orphan_docs = max(0, fts_docs - total_msgs)
                orphan_ratio = round(orphan_docs / fts_docs, 4) if fts_docs > 0 else 0.0
                detail["fts_docs"] = fts_docs
                detail["fts_orphan_docs"] = orphan_docs
                detail["fts_orphan_ratio"] = orphan_ratio
                if total_msgs > 0 and orphan_docs > 10000 and orphan_ratio >= 0.20:
                    status = _rollup_status([status, "warn"])
                    issues.append(
                        f"FTS5 含 {orphan_docs} 条幽灵文档（占比 {orphan_ratio * 100:.0f}%，建议运行 pansearch index optimize）"
                    )

        if integrity:
            qc_rows = db.execute("PRAGMA quick_check").fetchall()
            qc_msgs = [str(r[0]) for r in qc_rows]
            qc_ok = qc_msgs == ["ok"]
            detail["integrity_ok"] = qc_ok
            if not qc_ok:
                detail["integrity_errors"] = qc_msgs[:10]
                status = "fail"
                issues.append(f"quick_check 失败：{qc_msgs[0] if qc_msgs else 'unknown'}")
    except sqlite3.Error as exc:
        return DoctorCheck(
            name=check_name,
            status="fail",
            summary=f"{label} 读取元数据失败：{exc}",
            detail={**detail, "error": str(exc)},
        )
    finally:
        db.close()

    if issues:
        summary = f"{label} ({size_mb:.2f} MB)：" + "；".join(issues)
    else:
        fts_note = "，FTS5 已建" if detail.get("fts_built") else ""
        qc_note = "，quick_check 通过" if integrity else ""
        summary = f"{label} 正常（{size_mb:.2f} MB，WAL，freelist={detail['freelist_count']}{fts_note}{qc_note}）"
    return DoctorCheck(name=check_name, status=status, summary=summary, detail=detail)


# ------------------------------------------------------------------ 2. 配置校验
def _check_sites_config() -> DoctorCheck:
    path = config_dir() / "sites.yaml"
    if not path.exists():
        return DoctorCheck(
            name="config.sites",
            status="warn",
            summary="config/sites.yaml 不存在",
            detail={"path": str(path), "exists": False},
        )
    try:
        data = yaml_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        return DoctorCheck(
            name="config.sites",
            status="fail",
            summary=f"config/sites.yaml 解析失败：{exc}",
            detail={"path": str(path), "error": str(exc)},
        )
    if not isinstance(data, dict):
        return DoctorCheck(
            name="config.sites",
            status="fail",
            summary="config/sites.yaml 顶层结构不是映射",
            detail={"path": str(path)},
        )

    raw_sites = data.get("sites") or []
    errors: list[str] = []
    seen_names: dict[str, int] = {}
    dup_names: list[str] = []
    for item in raw_sites:
        if not isinstance(item, dict):
            errors.append(f"非法站点条目：{item!r}")
            continue
        entry = SiteEntry.from_dict(item)
        errors.extend(validate_entry(entry))
        name_key = entry.name.strip().lower()
        if name_key:
            seen_names[name_key] = seen_names.get(name_key, 0) + 1
            if seen_names[name_key] == 2:
                dup_names.append(entry.name)

    detail = {
        "path": str(path),
        "total": len(raw_sites),
        "errors": errors,
        "duplicate_names": dup_names,
    }
    if errors:
        return DoctorCheck(
            name="config.sites",
            status="fail",
            summary=f"sites.yaml 有 {len(errors)} 处配置错误（{errors[0]}）",
            detail=detail,
        )
    if dup_names:
        return DoctorCheck(
            name="config.sites",
            status="warn",
            summary=f"sites.yaml 含 {len(dup_names)} 个重复站点名：{', '.join(dup_names[:5])}",
            detail=detail,
        )
    return DoctorCheck(
        name="config.sites",
        status="ok",
        summary=f"sites.yaml 校验通过（{len(raw_sites)} 个站点，正则/占位符/名称均正常）",
        detail=detail,
    )


def _check_tg_channels_config() -> DoctorCheck:
    path = config_dir() / "tg_channels.txt"
    if not path.exists():
        return DoctorCheck(
            name="config.tg_channels",
            status="warn",
            summary="config/tg_channels.txt 不存在",
            detail={"path": str(path), "exists": False},
        )
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        return DoctorCheck(
            name="config.tg_channels",
            status="fail",
            summary=f"无法读取 config/tg_channels.txt：{exc}",
            detail={"path": str(path), "error": str(exc)},
        )

    seen: dict[str, str] = {}
    duplicates: list[str] = []
    total = 0
    for line in lines:
        name = line.split("#", 1)[0].strip().lstrip("@")
        if not name:
            continue
        total += 1
        key = name.lower()
        if key in seen:
            duplicates.append(f"{name} (与 {seen[key]} 重复)")
        else:
            seen[key] = name

    detail = {
        "path": str(path),
        "unique": len(seen),
        "total_entries": total,
        "case_duplicates": len(duplicates),
        "duplicates": duplicates[:20],
    }
    if total == 0:
        return DoctorCheck(
            name="config.tg_channels",
            status="warn",
            summary="tg_channels.txt 为空",
            detail=detail,
        )
    if duplicates:
        return DoctorCheck(
            name="config.tg_channels",
            status="warn",
            summary=f"tg_channels.txt 存在 {len(duplicates)} 处大小写重复频道（共 {len(seen)} 个唯一频道）",
            detail=detail,
        )
    return DoctorCheck(
        name="config.tg_channels",
        status="ok",
        summary=f"tg_channels.txt 正常（{len(seen)} 个唯一频道，无重复）",
        detail=detail,
    )


def _check_yaml_configs() -> DoctorCheck:
    names = ("sources.yaml", "pan_errno.yaml", "baidu_errno.yaml")
    missing: list[str] = []
    failed: list[str] = []
    ok_files: list[str] = []
    cfg_root = config_dir()
    for name in names:
        path = cfg_root / name
        if not path.exists():
            missing.append(name)
            continue
        try:
            parsed = yaml_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:
            failed.append(f"{name}: {exc}")
            continue
        if not isinstance(parsed, dict):
            failed.append(f"{name}: 顶层不是映射")
            continue
        ok_files.append(name)

    detail = {"dir": str(cfg_root), "ok": ok_files, "missing": missing, "failed": failed}
    if failed:
        return DoctorCheck(
            name="config.yaml",
            status="fail",
            summary=f"核心 YAML 配置解析失败（{len(failed)} 个）：{failed[0]}",
            detail=detail,
        )
    if missing:
        return DoctorCheck(
            name="config.yaml",
            status="warn",
            summary=f"缺少配置文件：{', '.join(missing)}",
            detail=detail,
        )
    return DoctorCheck(
        name="config.yaml",
        status="ok",
        summary=f"核心配置正常（{', '.join(ok_files)}）",
        detail=detail,
    )


# ------------------------------------------------------------------ 3. 运维保鲜与锁
def _check_maintain_state(now: float) -> DoctorCheck:
    path = state_path()
    if not path.exists():
        return DoctorCheck(
            name="ops.maintain",
            status="warn",
            summary="maintain-state.json 不存在（尚未运行过定时维护）",
            detail={"path": str(path), "exists": False},
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return DoctorCheck(
            name="ops.maintain",
            status="fail",
            summary=f"maintain-state.json 损坏：{exc}",
            detail={"path": str(path), "error": str(exc)},
        )
    last_run = data.get("last_run")
    age_hours = round((now - float(last_run)) / 3600, 1) if last_run else None
    runs = int(data.get("runs") or 0)
    last_report = data.get("last_report") or {}
    errors = list(last_report.get("errors") or [])
    detail = {
        "path": str(path),
        "age_hours": age_hours,
        "runs": runs,
        "finished_at": last_report.get("finished_at") or "",
        "elapsed": last_report.get("elapsed"),
        "errors": errors,
    }
    if age_hours is None:
        return DoctorCheck(
            name="ops.maintain",
            status="warn",
            summary="maintain-state.json 缺少 last_run 时间戳",
            detail=detail,
        )
    if age_hours > _MAINTAIN_STALE_HOURS:
        return DoctorCheck(
            name="ops.maintain",
            status="warn",
            summary=f"定时维护已停滞 {age_hours:.1f} 小时（阈值 {_MAINTAIN_STALE_HOURS:g}h，累计 {runs} 轮）",
            detail=detail,
        )
    if errors:
        return DoctorCheck(
            name="ops.maintain",
            status="warn",
            summary=f"最近一轮维护（{age_hours:.1f}h 前）含 {len(errors)} 条错误",
            detail=detail,
        )
    return DoctorCheck(
        name="ops.maintain",
        status="ok",
        summary=f"定时维护正常（上次 {age_hours:.1f} 小时前，累计 {runs} 轮）",
        detail=detail,
    )


def _check_sweep_state(now: float) -> DoctorCheck:
    path = sweep_state_path()
    if not path.exists():
        return DoctorCheck(
            name="ops.sweep",
            status="warn",
            summary="sweep-state.json 不存在（尚未运行过死链巡检）",
            detail={"path": str(path), "exists": False},
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return DoctorCheck(
            name="ops.sweep",
            status="fail",
            summary=f"sweep-state.json 损坏：{exc}",
            detail={"path": str(path), "error": str(exc)},
        )

    day_str = str(data.get("date") or "")
    checked = int(data.get("checked") or 0)
    today = datetime.fromtimestamp(now).date()
    age_days: int | None = None
    if day_str:
        try:
            age_days = (today - date.fromisoformat(day_str)).days
        except ValueError:
            age_days = None

    detail = {"path": str(path), "date": day_str, "checked": checked, "age_days": age_days}
    if age_days is None:
        return DoctorCheck(
            name="ops.sweep",
            status="warn",
            summary=f"sweep-state.json 日期字段无效：{day_str!r}",
            detail=detail,
        )
    if age_days > _SWEEP_STALE_DAYS:
        return DoctorCheck(
            name="ops.sweep",
            status="warn",
            summary=f"死链巡检已停滞 {age_days} 天（上次 {day_str}，检验 {checked} 条）",
            detail=detail,
        )
    return DoctorCheck(
        name="ops.sweep",
        status="ok",
        summary=f"死链巡检正常（最近 {day_str}，已验 {checked} 条）",
        detail=detail,
    )


def _check_maintain_lock(now: float) -> DoctorCheck:
    path = lock_path()
    if not path.exists():
        return DoctorCheck(
            name="ops.lock",
            status="ok",
            summary="无维护锁占用",
            detail={"path": str(path), "locked": False},
        )
    try:
        info = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return DoctorCheck(
            name="ops.lock",
            status="warn",
            summary=f"maintain.lock 格式损坏：{exc}",
            detail={"path": str(path), "locked": True, "error": str(exc)},
        )
    pid = info.get("pid") if isinstance(info, dict) else None
    started_at = float(info.get("started_at") or 0) if isinstance(info, dict) else 0.0
    age_s = round(max(0.0, now - started_at), 1) if started_at > 0 else None
    alive = pid_is_alive(pid) if isinstance(pid, int) and not isinstance(pid, bool) else False
    detail = {
        "path": str(path),
        "locked": True,
        "pid": pid,
        "pid_alive": alive,
        "age_seconds": age_s,
    }
    if not alive:
        return DoctorCheck(
            name="ops.lock",
            status="warn",
            summary=f"检测到死进程残留锁（PID={pid} 已退出，下次运行将自动回收）",
            detail=detail,
        )
    if age_s is not None and age_s > LOCK_STALE_SECONDS:
        return DoctorCheck(
            name="ops.lock",
            status="warn",
            summary=f"维护任务仍在运行但已持续 {age_s / 3600:.1f} 小时（PID={pid}）",
            detail=detail,
        )
    return DoctorCheck(
        name="ops.lock",
        status="ok",
        summary=f"维护任务正在运行（PID={pid}）",
        detail=detail,
    )


def _extract_plist_targets(plist: dict) -> list[Path]:
    targets: list[Path] = []
    workdir = plist.get("WorkingDirectory")
    base = Path(str(workdir)) if workdir else None
    if base is not None:
        targets.append(base)
    args = plist.get("ProgramArguments") or []
    if args:
        first = str(args[0])
        if first:
            targets.append(Path(first))
        for arg in args[1:]:
            s = str(arg)
            # 识别 bash -lc 字符串里的相对脚本路径（如 ./scripts/ops/deepen-index.sh）
            for m in re.findall(r"(?:\./)?scripts/[A-Za-z0-9_./-]+\.sh", s):
                rel = m[2:] if m.startswith("./") else m
                targets.append((base / rel) if base is not None else Path(rel))
    return targets


def _check_launchd_plists(launch_agents_dir: Path | None = None) -> DoctorCheck:
    agents_dir = launch_agents_dir if launch_agents_dir is not None else (
        Path.home() / "Library" / "LaunchAgents"
    )
    if not agents_dir.is_dir():
        return DoctorCheck(
            name="ops.launchd",
            status="ok",
            summary="未检测到 LaunchAgents 目录",
            detail={"dir": str(agents_dir), "plists": []},
        )
    plists = sorted(agents_dir.glob("com.pansearch.*.plist"))
    if not plists:
        return DoctorCheck(
            name="ops.launchd",
            status="ok",
            summary="未安装 pansearch launchd 定时任务",
            detail={"dir": str(agents_dir), "plists": []},
        )

    broken: list[str] = []
    checked_info: list[dict] = []
    for pfile in plists:
        try:
            data = plistlib.loads(pfile.read_bytes())
        except Exception as exc:  # noqa: BLE001
            broken.append(f"{pfile.name}: 解析失败 ({exc})")
            checked_info.append({"file": str(pfile), "error": str(exc)})
            continue
        targets = _extract_plist_targets(data if isinstance(data, dict) else {})
        missing = [str(t) for t in targets if not t.exists()]
        checked_info.append({
            "file": str(pfile),
            "label": data.get("Label") if isinstance(data, dict) else None,
            "missing_targets": missing,
        })
        if missing:
            broken.append(f"{pfile.name}: 目标路径不存在 {', '.join(missing)}")

    detail = {"dir": str(agents_dir), "plists": checked_info, "broken": broken}
    if broken:
        return DoctorCheck(
            name="ops.launchd",
            status="fail",
            summary=f"launchd 配置存在 {len(broken)} 处失效路径（{broken[0]}）",
            detail=detail,
        )
    return DoctorCheck(
        name="ops.launchd",
        status="ok",
        summary=f"已安装 {len(plists)} 个 launchd 任务，目标路径均有效",
        detail=detail,
    )


# ------------------------------------------------------------------ 4. 资产健康
def _query_tg_channel_health(tg_path: Path) -> tuple[dict, str | None]:
    """O(channels) 只读查询 TG 频道资产状态；绝不扫描 tg_messages。"""
    empty = {
        "exists": False,
        "messages": 0,
        "with_links": 0,
        "channels": 0,
        "paused_total": 0,
        "paused_valuable": 0,
        "paused_valuable_channels": [],
        "zero_link_channels": 0,
        "exhausted_channels": 0,
        "size_mb": 0.0,
        "fts_built": False,
        "journal_mode": None,
    }
    if not tg_path.exists():
        return empty, None
    out = dict(empty)
    out["exists"] = True
    out["size_mb"] = _size_mb(tg_path)
    try:
        db = _open_ro(tg_path)
    except sqlite3.Error as exc:
        return out, str(exc)

    try:
        mode_row = db.execute("PRAGMA journal_mode").fetchone()
        out["journal_mode"] = str(mode_row[0]).lower() if mode_row else None
        if _table_exists(db, "tg_meta"):
            row = db.execute("SELECT value FROM tg_meta WHERE key = 'fts_built'").fetchone()
            out["fts_built"] = bool(row and str(row[0]) == "1")
        if _table_exists(db, "tg_channels"):
            cols = {r[1] for r in db.execute("PRAGMA table_info(tg_channels)")}
            has_links = "link_count" in cols
            has_streak = "empty_streak" in cols
            has_exhausted = "exhausted" in cols
            rows = db.execute(
                f"SELECT channel, msg_count,"
                f" {'link_count' if has_links else 'NULL'},"
                f" {'empty_streak' if has_streak else '0'},"
                f" {'exhausted' if has_exhausted else '0'}"
                " FROM tg_channels"
            ).fetchall()
            messages = 0
            with_links = 0
            active_channels = 0
            paused_total = 0
            paused_val: list[dict] = []
            zero_link = 0
            exhausted = 0
            for ch, mc, lc, streak, ex in rows:
                mc_i = int(mc or 0)
                lc_i = int(lc or 0)
                streak_i = int(streak or 0)
                messages += mc_i
                with_links += lc_i
                if mc_i > 0:
                    active_channels += 1
                if ex:
                    exhausted += 1
                if mc_i >= 500 and lc is not None and lc_i == 0:
                    zero_link += 1
                if streak_i >= EMPTY_SKIP_STREAK:
                    paused_total += 1
                    if lc_i >= VALUABLE_CHANNEL_MIN_LINKS:
                        paused_val.append({
                            "channel": str(ch),
                            "link_count": lc_i,
                            "empty_streak": streak_i,
                        })
            paused_val.sort(key=lambda x: x["link_count"], reverse=True)
            out.update({
                "messages": messages,
                "with_links": with_links,
                "channels": active_channels,
                "paused_total": paused_total,
                "paused_valuable": len(paused_val),
                "paused_valuable_channels": paused_val[:20],
                "zero_link_channels": zero_link,
                "exhausted_channels": exhausted,
            })
            # 极小测试库仅 upsert 未 mark_channel 时做轻量兜底（生产库 tg_channels 非空不会进入）
            if not rows and _table_exists(db, "tg_messages"):
                if db.execute("SELECT 1 FROM tg_messages LIMIT 1").fetchone() is not None:
                    out["messages"] = int(
                        db.execute("SELECT COUNT(*) FROM tg_messages").fetchone()[0]
                    )
                    out["with_links"] = int(
                        db.execute(
                            "SELECT COUNT(*) FROM tg_messages WHERE links != '[]'"
                        ).fetchone()[0]
                    )
                    out["channels"] = int(
                        db.execute(
                            "SELECT COUNT(DISTINCT channel) FROM tg_messages"
                        ).fetchone()[0]
                    )
    except sqlite3.Error as exc:
        return out, str(exc)
    finally:
        db.close()
    return out, None


def _check_tg_asset_health() -> DoctorCheck:
    info, err = _query_tg_channel_health(_resolve_tg_db())
    if err:
        return DoctorCheck(
            name="assets.tg_channels",
            status="fail",
            summary=f"读取 TG 频道资产状态失败：{err}",
            detail={"error": err},
        )
    if not info["exists"]:
        return DoctorCheck(
            name="assets.tg_channels",
            status="warn",
            summary="TG 索引尚未初始化",
            detail=info,
        )
    if info["paused_valuable"] > 0:
        top_names = ", ".join(
            f"{c['channel']}({c['link_count']}链)" for c in info["paused_valuable_channels"][:5]
        )
        return DoctorCheck(
            name="assets.tg_channels",
            status="warn",
            summary=f"{info['paused_valuable']} 个高产出 TG 频道被连续空页暂停：{top_names}",
            detail=info,
        )
    return DoctorCheck(
        name="assets.tg_channels",
        status="ok",
        summary=(
            f"TG 频道资产正常（{info['channels']} 个活跃频道，"
            f"{info['messages']} 条消息 / {info['with_links']} 条含链，无高产出频道被暂停）"
        ),
        detail=info,
    )


def _check_site_health_assets(now: float) -> DoctorCheck:
    path = _resolve_site_health_db()
    if not path.exists():
        return DoctorCheck(
            name="assets.site_health",
            status="ok",
            summary="暂无资源站健康度记录",
            detail={"path": str(path), "exists": False, "total": 0, "disabled": [], "failing": []},
        )
    try:
        db = _open_ro(path)
    except sqlite3.Error as exc:
        return DoctorCheck(
            name="assets.site_health",
            status="fail",
            summary=f"无法读取站点健康度库：{exc}",
            detail={"path": str(path), "error": str(exc)},
        )

    try:
        if not _table_exists(db, "site_health"):
            return DoctorCheck(
                name="assets.site_health",
                status="ok",
                summary="站点健康度表尚未初始化",
                detail={"path": str(path), "total": 0, "disabled": [], "failing": []},
            )
        cols = {r[1] for r in db.execute("PRAGMA table_info(site_health)")}
        has_cd = "cooldown_until" in cols
        rows = db.execute(
            f"SELECT domain, attempts, hits, fails, last_error,"
            f" {'cooldown_until' if has_cd else 'NULL'} FROM site_health"
        ).fetchall()
    except sqlite3.Error as exc:
        return DoctorCheck(
            name="assets.site_health",
            status="fail",
            summary=f"查询站点健康度失败：{exc}",
            detail={"path": str(path), "error": str(exc)},
        )
    finally:
        db.close()

    disabled: list[dict] = []
    failing: list[dict] = []
    empty_domain_rows = 0
    for domain, attempts, hits, fails, last_error, cooldown_until in rows:
        d = str(domain or "")
        if not d.strip():
            empty_domain_rows += 1
            continue
        fails_i = int(fails or 0)
        if fails_i >= 6 and (cooldown_until is None or float(cooldown_until) > now):
            disabled.append({
                "domain": d,
                "fails": fails_i,
                "last_error": last_error,
                "cooldown_until": cooldown_until,
            })
        elif fails_i > 0:
            failing.append({
                "domain": d,
                "fails": fails_i,
                "attempts": int(attempts or 0),
                "hits": int(hits or 0),
                "last_error": last_error,
            })

    detail = {
        "path": str(path),
        "total": len(rows),
        "disabled": disabled,
        "failing": failing,
        "empty_domain_rows": empty_domain_rows,
    }
    if disabled or empty_domain_rows:
        parts = []
        if disabled:
            names = ", ".join(x["domain"] for x in disabled[:5])
            parts.append(f"{len(disabled)} 个站点冷却禁用（{names}）")
        if empty_domain_rows:
            parts.append(f"含 {empty_domain_rows} 条空域名脏记录")
        return DoctorCheck(
            name="assets.site_health",
            status="warn",
            summary="；".join(parts),
            detail=detail,
        )
    if failing:
        return DoctorCheck(
            name="assets.site_health",
            status="ok",
            summary=f"资源站健康度正常（{len(rows)} 个站点，{len(failing)} 个偶发失败，无禁用站）",
            detail=detail,
        )
    return DoctorCheck(
        name="assets.site_health",
        status="ok",
        summary=f"资源站健康度正常（{len(rows)} 个站点，无连续失败）",
        detail=detail,
    )


# ------------------------------------------------------------------ 5. 本地与联网探测
def _local_service_urls() -> tuple[str, str]:
    """从 sources.yaml 读取本地 PanSou 与 SearXNG 地址（缺失时用默认环回地址）。"""
    cfg = sources_config() or {}
    sources = cfg.get("sources") or {}

    pansou_url = "http://127.0.0.1:8888"
    for inst in (sources.get("pansou") or {}).get("instances") or []:
        parsed = urlparse(str(inst))
        if parsed.hostname in _LOCAL_HOSTS:
            pansou_url = str(inst).rstrip("/")
            break

    searxng_tpl = str(
        ((sources.get("websearch") or {}).get("engines") or {}).get("searxng")
        or "http://127.0.0.1:8889/search?q={q}&format=json"
    )
    return pansou_url, searxng_tpl


def _tcp_probe_local(url: str, timeout: float = 0.5) -> bool:
    """毫秒级本地回环端口探测（仅允许 localhost/127.0.0.1/::1）。"""
    parsed = urlparse(url)
    host = parsed.hostname or ""
    if host not in _LOCAL_HOSTS:
        return False
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _probe_live_pansou(base_url: str, timeout: float) -> DoctorCheck:
    url = f"{base_url.rstrip('/')}/api/search"
    t0 = time.monotonic()
    try:
        with httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            verify=default_ssl_context(http2=False),
        ) as client:
            resp = client.get(url, params={"kw": "test"})
        ms = round((time.monotonic() - t0) * 1000, 1)
        if resp.status_code == 200:
            return DoctorCheck(
                name="live.pansou",
                status="ok",
                summary=f"本地 PanSou 可达（{base_url}，{ms}ms）",
                detail={"url": base_url, "status_code": resp.status_code, "latency_ms": ms},
            )
        return DoctorCheck(
            name="live.pansou",
            status="warn",
            summary=f"本地 PanSou 返回异常状态码 HTTP {resp.status_code}（{base_url}）",
            detail={"url": base_url, "status_code": resp.status_code, "latency_ms": ms},
        )
    except httpx.HTTPError as exc:
        return DoctorCheck(
            name="live.pansou",
            status="warn",
            summary=f"本地 PanSou 不可达（{base_url}：{type(exc).__name__}）",
            detail={"url": base_url, "error": str(exc)},
        )


def _probe_live_searxng(template_url: str, timeout: float) -> DoctorCheck:
    url = template_url.replace("{q}", "test")
    t0 = time.monotonic()
    try:
        with httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            verify=default_ssl_context(http2=False),
        ) as client:
            resp = client.get(url)
        ms = round((time.monotonic() - t0) * 1000, 1)
        if resp.status_code == 200:
            try:
                resp.json()
            except ValueError:
                return DoctorCheck(
                    name="live.searxng",
                    status="fail",
                    summary=f"SearXNG 返回非 JSON 响应（{url}）",
                    detail={"url": url, "status_code": 200, "latency_ms": ms},
                )
            return DoctorCheck(
                name="live.searxng",
                status="ok",
                summary=f"本地 SearXNG JSON 接口可达（{ms}ms）",
                detail={"url": url, "status_code": 200, "latency_ms": ms},
            )
        if resp.status_code == 403:
            return DoctorCheck(
                name="live.searxng",
                status="fail",
                summary="SearXNG JSON 接口返回 403（请检查 settings.yml 是否开启 formats: json）",
                detail={"url": url, "status_code": 403, "latency_ms": ms},
            )
        return DoctorCheck(
            name="live.searxng",
            status="warn",
            summary=f"本地 SearXNG 返回 HTTP {resp.status_code}",
            detail={"url": url, "status_code": resp.status_code, "latency_ms": ms},
        )
    except httpx.HTTPError as exc:
        return DoctorCheck(
            name="live.searxng",
            status="warn",
            summary=f"本地 SearXNG 不可达（{type(exc).__name__}）",
            detail={"url": url, "error": str(exc)},
        )


def _probe_live_telegram(timeout: float) -> DoctorCheck:
    url = "https://t.me/s/telegram"
    t0 = time.monotonic()
    try:
        with httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            verify=default_ssl_context(http2=False),
        ) as client:
            resp = client.get(url)
        ms = round((time.monotonic() - t0) * 1000, 1)
        if resp.status_code == 200:
            return DoctorCheck(
                name="live.telegram",
                status="ok",
                summary=f"t.me/s/ 预览可达（{ms}ms）",
                detail={"url": url, "status_code": 200, "latency_ms": ms},
            )
        return DoctorCheck(
            name="live.telegram",
            status="warn",
            summary=f"t.me/s/ 返回 HTTP {resp.status_code}",
            detail={"url": url, "status_code": resp.status_code, "latency_ms": ms},
        )
    except httpx.HTTPError as exc:
        return DoctorCheck(
            name="live.telegram",
            status="warn",
            summary=f"t.me/s/ 不可达（{type(exc).__name__}）",
            detail={"url": url, "error": str(exc)},
        )


# ------------------------------------------------------------------ 公开入口
def run_doctor(
    live: bool = False,
    integrity: bool = False,
    *,
    launch_agents_dir: Path | None = None,
    live_timeout: float = 3.0,
) -> DoctorReport:
    """运行全量只读健康诊断（离线 <200ms；`live=True` 时并发做 3s 短超时联网探测）。"""
    t0 = time.monotonic()
    now = time.time()

    checks: list[DoctorCheck] = [
        # 1. SQLite DB 健康
        _check_sqlite_db(
            "db.tg_index", "TG 索引库", _resolve_tg_db(), expect_fts=True, integrity=integrity
        ),
        _check_sqlite_db(
            "db.verify_cache", "验活缓存库", _resolve_verify_db(), integrity=integrity
        ),
        _check_sqlite_db(
            "db.site_health", "站点健康度库", _resolve_site_health_db(), integrity=integrity
        ),
        # 2. 配置校验
        _check_sites_config(),
        _check_tg_channels_config(),
        _check_yaml_configs(),
        # 3. 运维保鲜与锁
        _check_maintain_state(now),
        _check_sweep_state(now),
        _check_maintain_lock(now),
        _check_launchd_plists(launch_agents_dir),
        # 4. 资产健康
        _check_tg_asset_health(),
        _check_site_health_assets(now),
    ]

    if live:
        pansou_url, searxng_tpl = _local_service_urls()
        with ThreadPoolExecutor(max_workers=3) as pool:
            f_pansou = pool.submit(_probe_live_pansou, pansou_url, live_timeout)
            f_searxng = pool.submit(_probe_live_searxng, searxng_tpl, live_timeout)
            f_tg = pool.submit(_probe_live_telegram, live_timeout)
            checks.extend([f_pansou.result(), f_searxng.result(), f_tg.result()])

    overall = _rollup_status([c.status for c in checks])
    n_fail = sum(1 for c in checks if c.status == "fail")
    n_warn = sum(1 for c in checks if c.status == "warn")
    if overall == "ok":
        summary = f"全部 {len(checks)} 项检查通过"
    else:
        parts = []
        if n_fail:
            parts.append(f"{n_fail} 项失败")
        if n_warn:
            parts.append(f"{n_warn} 项告警")
        summary = f"{'、'.join(parts)}（共 {len(checks)} 项）"

    return DoctorReport(
        status=overall,
        checks=checks,
        checked_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        duration_ms=round((time.monotonic() - t0) * 1000, 1),
        summary=summary,
    )


def _query_verify_cache_counts(path: Path, now: float) -> tuple[dict, str | None, str | None]:
    """严格只读读取验活缓存统计与 journal_mode。"""
    counts = {"total": 0, "dead": 0, "stale": 0}
    if not path.exists():
        return counts, None, None
    try:
        db = _open_ro(path)
    except sqlite3.Error as exc:
        return counts, None, str(exc)

    try:
        mode_row = db.execute("PRAGMA journal_mode").fetchone()
        journal_mode = str(mode_row[0]).lower() if mode_row else None
        if _table_exists(db, "verify_cache"):
            counts["total"] = int(db.execute("SELECT COUNT(*) FROM verify_cache").fetchone()[0])
            ttl_hours = verify_ttl_hours()
            cutoff = now - ttl_hours * 3600
            dead_cutoff = min(cutoff, now - 30.0 * 86400)
            counts["stale"] = int(
                db.execute(
                    "SELECT COUNT(*) FROM verify_cache"
                    " WHERE checked_at <= ?"
                    "   AND (status NOT IN ('dead', 'not_found') OR checked_at <= ?)",
                    (cutoff, dead_cutoff),
                ).fetchone()[0]
            )
        if _table_exists(db, "dead_links"):
            counts["dead"] = int(db.execute("SELECT COUNT(*) FROM dead_links").fetchone()[0])
        return counts, journal_mode, None
    except sqlite3.Error as exc:
        return counts, None, str(exc)
    finally:
        db.close()


def reset_status_cache() -> None:
    """清空 `collect_status()` 的进程内 TTL 缓存（供测试或配置变更后调用）。"""
    with _STATUS_CACHE_LOCK:
        _STATUS_CACHE.clear()


def collect_status(ttl: float = 30.0, probe_local: bool = True) -> dict:
    """为 Web `/api/status` 采集轻量、严格只读的系统状态快照（默认缓存 30s）。"""
    tg_db = _resolve_tg_db()
    vc_db = _resolve_verify_db()
    cache_key = (bool(probe_local), str(cache_dir()), str(tg_db), str(vc_db))
    mono_now = time.monotonic()

    if ttl > 0:
        with _STATUS_CACHE_LOCK:
            cached = _STATUS_CACHE.get(cache_key)
            if cached is not None and (mono_now - cached[0]) < ttl:
                return dict(cached[1])

    now = time.time()
    warnings: list[str] = []
    has_fail = False

    tg_info, tg_err = _query_tg_channel_health(tg_db)
    if tg_err:
        has_fail = True
        warnings.append(f"TG 索引库读取失败：{tg_err}")
    elif not tg_info["exists"]:
        warnings.append("TG 索引库尚未初始化")
    else:
        if tg_info["journal_mode"] and tg_info["journal_mode"] != "wal":
            warnings.append(f"TG 索引库 journal_mode={tg_info['journal_mode']}（非 WAL）")
        if tg_info["messages"] > 0 and not tg_info["fts_built"]:
            warnings.append("TG 索引尚未构建 FTS5 全文索引")
        if tg_info["paused_valuable"] > 0:
            warnings.append(f"{tg_info['paused_valuable']} 个高产出 TG 频道被连续空页暂停")

    cache_counts, vc_mode, vc_err = _query_verify_cache_counts(vc_db, now)
    if vc_err:
        has_fail = True
        warnings.append(f"验活缓存库读取失败：{vc_err}")
    elif vc_mode and vc_mode != "wal":
        warnings.append(f"验活缓存库 journal_mode={vc_mode}（非 WAL）")

    sh_db = _resolve_site_health_db()
    if sh_db.exists():
        sh_check = _check_sqlite_db("db.site_health", "站点健康度库", sh_db)
        if sh_check.status == "fail":
            has_fail = True
            warnings.append(sh_check.summary)
        elif sh_check.status == "warn":
            warnings.append(sh_check.summary)

    lock_check = _check_maintain_lock(now)
    if lock_check.status == "warn":
        warnings.append(lock_check.summary)

    if state_path().exists():
        maint_check = _check_maintain_state(now)
        if maint_check.status == "fail":
            has_fail = True
            warnings.append(maint_check.summary)
        elif maint_check.status == "warn":
            warnings.append(maint_check.summary)

    if probe_local:
        pansou_url, searxng_tpl = _local_service_urls()
        pansou_ok = _tcp_probe_local(pansou_url, timeout=0.5)
        searxng_ok = _tcp_probe_local(searxng_tpl.replace("{q}", "test"), timeout=0.5)
    else:
        pansou_ok = False
        searxng_ok = False

    status: CheckStatus = "fail" if has_fail else ("warn" if warnings else "ok")
    result = {
        "status": status,
        "index": {
            "exists": bool(tg_info["exists"]),
            "messages": int(tg_info["messages"]),
            "with_links": int(tg_info["with_links"]),
            "channels": int(tg_info["channels"]),
            "paused_valuable": int(tg_info["paused_valuable"]),
            "size_mb": float(tg_info["size_mb"]),
        },
        "cache": cache_counts,
        "services": {
            "pansou_local": pansou_ok,
            "searxng_local": searxng_ok,
        },
        "warnings": warnings,
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }

    if ttl > 0:
        with _STATUS_CACHE_LOCK:
            _STATUS_CACHE[cache_key] = (mono_now, result)
    return dict(result)


__all__ = [
    "DoctorCheck",
    "DoctorReport",
    "collect_status",
    "reset_status_cache",
    "run_doctor",
]
