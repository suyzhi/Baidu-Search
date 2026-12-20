"""定时维护：加深 TG 索引 + 复验过期链接 —— 让"越用越全"自动发生。

用法：
    pansearch maintain                      # 手动跑一轮
    pansearch maintain --json report.json   # 顺便落一份报告
    ./scripts/ops/install-schedule.sh       # 装成 launchd 定时任务（每 6 小时）
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from ..core.config import CACHE_DIR, cache_dir, verify_ttl_hours
from ..core.models import PanType, RawHit
from ..index.crawler import ensure_index
from ..parsing.dedupe import build_resources
from ..verify.cache import VerifyCache
from ..verify.pool import VerifierPool

STATE_PATH = CACHE_DIR / "maintain-state.json"
_INITIAL_STATE_PATH = STATE_PATH
LOCK_PATH = CACHE_DIR / "maintain.lock"
_INITIAL_LOCK_PATH = LOCK_PATH
# 锁多久算"异常残留"：用于无 PID 的损坏锁兜底；有 PID 时以进程存活为准
LOCK_STALE_SECONDS = 3 * 3600
# 抓最新时每个频道最多翻几页；翻不完的部分记成缺口，下一轮接着补
LATEST_PAGES = 50

# 记录当前进程按锁路径持有的 token，支持无参 release_lock() 且绝不误删他人锁
_OWNED_LOCK_TOKENS: dict[Path, str] = {}


def state_path() -> Path:
    """动态解析维护状态文件路径（兼容 monkeypatch 与 PANSEARCH_CACHE）。"""
    if STATE_PATH != _INITIAL_STATE_PATH:
        return Path(STATE_PATH)
    return cache_dir() / "maintain-state.json"


def lock_path() -> Path:
    """动态解析维护锁文件路径（兼容 monkeypatch 与 PANSEARCH_CACHE）。"""
    if LOCK_PATH != _INITIAL_LOCK_PATH:
        return Path(LOCK_PATH)
    return cache_dir() / "maintain.lock"


def pid_is_alive(pid: int) -> bool:
    """探测本地进程是否存活（ESRCH=已退出；EPERM=属于其他用户但存活）。"""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def rebuild_url(key: str) -> str | None:
    """把资源键还原成可验活的 URL。

    键的形态（见 parsing.normalize.resource_key）：baidu:1AbCdEf /
    mobile:<linkID> / magnet:<hash> / gdrive:<id> /
    quark:pan.quark.cn/s/xxx / 115:115cdn.com/s/xxx。
    """
    pan, _, rest = str(key or "").partition(":")
    if not rest or not pan:
        return None
    if pan == PanType.BAIDU.value:
        return f"https://pan.baidu.com/s/{rest}"
    if pan == PanType.MOBILE.value:
        if "/" in rest:
            return f"https://{rest}"
        return f"https://yun.139.com/shareweb/#/w/i/{rest}"
    if pan == PanType.MAGNET.value:
        return rest if rest.lower().startswith("magnet:") else f"magnet:?xt=urn:btih:{rest}"
    if pan == PanType.GDRIVE.value:
        if "/" in rest:
            return f"https://{rest}"
        return f"https://drive.google.com/file/d/{rest}/view"
    if pan in (PanType.MEGA.value, PanType.ED2K.value):
        # mega:<id> 丢失了 file/folder 类型，避免误按 file 验活误杀 folder；ed2k 暂不支持验活
        return None
    return f"https://{rest}"


@dataclass
class MaintainReport:
    started_at: str = ""
    finished_at: str = ""
    elapsed: float = 0.0
    skipped: str | None = None
    index: dict = field(default_factory=dict)
    verify: dict = field(default_factory=dict)
    cache: dict = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


# ------------------------------------------------------------------ 状态与锁
def load_state() -> dict:
    try:
        return json.loads(state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    target = state_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(state, ensure_ascii=False, indent=1)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def last_run_age_hours() -> float | None:
    ts = load_state().get("last_run")
    return None if not ts else (time.time() - float(ts)) / 3600


def _read_lock_info(path: Path) -> tuple[dict | None, float | None, int | None]:
    """读取锁文件 JSON、mtime 与 inode；锁文件已消失返回 (None, None, None)。"""
    try:
        st = path.stat()
    except FileNotFoundError:
        return None, None, None
    except OSError:
        return None, None, None
    try:
        raw = path.read_text(encoding="utf-8")
        info = json.loads(raw) if raw.strip() else None
        if not isinstance(info, dict):
            info = None
    except (OSError, ValueError):
        info = None
    return info, st.st_mtime, st.st_ino


def acquire_lock(token: str | None = None, *, now: float | None = None) -> str | None:
    """原子抢占 PID 感知运行锁（`O_CREAT | O_EXCL`）。

    * 成功时写入 `{pid, token, started_at}` JSON 并返回持有 token（非空真值）。
    * 若已有锁且对应 PID 仍存活，即使已超过 LOCK_STALE_SECONDS 也绝不抢占，返回 None。
    * 若已有锁的 PID 已退出，立即回收死锁并重新原子抢占，无需空等 3 小时。
    * 若锁文件损坏且缺少合法 PID，仅在超过 LOCK_STALE_SECONDS 后才回收。
    """
    target = lock_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tok = token or uuid.uuid4().hex
    ref_now = time.time() if now is None else float(now)

    for _ in range(4):
        payload = json.dumps(
            {"pid": os.getpid(), "token": tok, "started_at": ref_now},
            ensure_ascii=False,
        ).encode("utf-8")
        try:
            fd = os.open(str(target), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            info, mtime, ino = _read_lock_info(target)
            if mtime is None:
                # 竞争方刚释放锁，立即重试原子创建
                continue
            can_reclaim = False
            raw_pid = info.get("pid") if info else None
            if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) and raw_pid > 0:
                # 有合法 PID：严格以进程存活为准，死进程立即可回收，活进程绝不偷锁
                can_reclaim = not pid_is_alive(raw_pid)
            else:
                # 损坏/无 PID 的锁：避免误删刚创建还未写完的文件，需超过陈旧阈值
                started_at = float(info.get("started_at") or 0) if info else 0.0
                anchor = started_at if started_at > 0 else mtime
                can_reclaim = (ref_now - anchor) >= LOCK_STALE_SECONDS
            if not can_reclaim:
                return None
            # 确认仍是同一 inode 再删除，避免误删竞争方刚新建的活锁
            try:
                cur_st = target.stat()
                if cur_st.st_ino == ino:
                    target.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                return None
            continue
        except OSError:
            return None

        try:
            os.write(fd, payload)
        finally:
            os.close(fd)
        _OWNED_LOCK_TOKENS[target] = tok
        return tok

    return None


def release_lock(token: str | None = None) -> bool:
    """释放本进程持有的锁：仅当磁盘锁文件的 token 与调用方一致时才删除。"""
    target = lock_path()
    expected = token if token is not None else _OWNED_LOCK_TOKENS.get(target)
    if not expected:
        return False

    info, mtime, ino = _read_lock_info(target)
    if mtime is None:
        if _OWNED_LOCK_TOKENS.get(target) == expected:
            _OWNED_LOCK_TOKENS.pop(target, None)
        return False
    if not info or info.get("token") != expected:
        return False

    try:
        cur_st = target.stat()
        if cur_st.st_ino != ino:
            return False
        target.unlink()
    except OSError:
        return False
    finally:
        if _OWNED_LOCK_TOKENS.get(target) == expected:
            _OWNED_LOCK_TOKENS.pop(target, None)
    return True


def _merge_index_stats(latest: dict, deepen: dict) -> dict:
    """合并抓最新与深挖两阶段统计，避免空深挖把最新抓取的产出覆盖清零。"""
    latest_clean = {k: v for k, v in (latest or {}).items() if k != "error"}
    deepen_clean = {k: v for k, v in (deepen or {}).items() if k != "error"}
    merged: dict = {}
    # 保留两阶段的非核心附加字段
    merged.update(latest_clean)
    merged.update(deepen_clean)

    # 两阶段累加的产出计数
    for key in ("pages", "messages", "new", "errors", "rekeyed", "rate_limited"):
        if key in latest_clean or key in deepen_clean or key in ("pages", "messages", "new", "errors"):
            merged[key] = int(latest_clean.get(key) or 0) + int(deepen_clean.get(key) or 0)

    # 频道集合相同，取两阶段较大值（不会因深挖全部 exhausted=0 而清零）
    merged["channels"] = max(
        int(latest_clean.get("channels") or 0),
        int(deepen_clean.get("channels") or 0),
    )
    for key in ("skipped_empty", "paused_valuable"):
        if key in latest_clean or key in deepen_clean:
            merged[key] = max(int(latest_clean.get(key) or 0), int(deepen_clean.get(key) or 0))

    # 明细拆解，便于排查两阶段各自表现
    merged["latest_channels"] = int(latest_clean.get("channels") or 0)
    merged["latest_pages"] = int(latest_clean.get("pages") or 0)
    merged["latest_messages"] = int(latest_clean.get("messages") or 0)
    merged["latest_new"] = int(latest_clean.get("new") or 0)
    merged["deepen_channels"] = int(deepen_clean.get("channels") or 0)
    merged["deepen_pages"] = int(deepen_clean.get("pages") or 0)
    merged["deepen_messages"] = int(deepen_clean.get("messages") or 0)
    merged["deepen_new"] = int(deepen_clean.get("new") or 0)
    return merged


# ------------------------------------------------------------------ 主体
def stale_resources(
    cache: VerifyCache,
    *,
    older_than_hours: float,
    limit: int,
    dead_retry_days: float = 30.0,
    now: float | None = None,
) -> tuple[list, list[dict]]:
    """挑出这轮要复验的资源：**按"最久没验"排序**，并跳过已确认死掉的老链接。

    死链不会复活，反复验它们是纯浪费预算。超过 dead_retry_days 再验一次，
    是为了覆盖"分享者重新上传"这种小概率情况。
    """
    ref_now = time.time() if now is None else float(now)
    fetch_limit = max(limit * 3, limit)
    try:
        entries = cache.stale(
            older_than_hours=older_than_hours,
            limit=fetch_limit,
            dead_retry_days=dead_retry_days,
            now=ref_now,
        )
    except TypeError:
        entries = cache.stale(older_than_hours=older_than_hours, limit=fetch_limit)
    picked: list[dict] = []
    hits: list[RawHit] = []
    for entry in entries:
        status = str(entry.get("status") or "")
        if status in ("dead", "not_found") and entry.get("age_hours", 0) < dead_retry_days * 24:
            continue
        url = rebuild_url(entry.get("key"))
        if not url:
            continue
        picked.append(entry)
        hits.append(RawHit(source="maintain", kind="recheck", url=url, pwd=entry.get("pwd")))
        if len(picked) >= limit:
            break
    return build_resources(hits), picked


async def run_maintenance(
    *,
    index_pages: int = 3,
    verify_limit: int = 150,
    budget: float = 240.0,
    min_interval_hours: float = 6.0,
    force: bool = False,
    skip_index: bool = False,
    skip_verify: bool = False,
    now: float | None = None,
) -> MaintainReport:
    started = time.monotonic()
    st = datetime.fromtimestamp(now or time.time(), tz=timezone.utc).isoformat(timespec="seconds")
    report = MaintainReport(started_at=st)

    age = last_run_age_hours()
    if not force and age is not None and age < min_interval_hours:
        report.skipped = f"距上次维护 {age:.1f} 小时 < {min_interval_hours:g} 小时"
        report.finished_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        report.elapsed = round(time.monotonic() - started, 1)
        return report

    lock_token: str | None = None
    if not force:
        lock_token = acquire_lock(now=now)
        if not lock_token:
            report.skipped = "已有维护在跑（锁被占用）"
            report.finished_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            report.elapsed = round(time.monotonic() - started, 1)
            return report

    try:
        # ---- ① 加深 TG 索引（长期资产：越挖越全）----
        if index_pages > 0 and not skip_index:
            t0 = time.monotonic()
            try:
                # 先抓最新（翻到已有位置即停），再深挖历史：只深挖的话，频道挖到底后
                # 就再也收不到新消息（09-13 之后的新资源一直没进索引）。
                latest = await ensure_index(pages=LATEST_PAGES, concurrency=12)
                stats = await ensure_index(pages=index_pages, deepen=True, concurrency=12)
                report.index = _merge_index_stats(latest, stats)
                for part in (latest, stats):
                    if part.get("error"):
                        report.errors.append(f"index: {part['error']}")
            except Exception as exc:  # noqa: BLE001
                report.errors.append(f"index: {type(exc).__name__}: {exc}")
            report.index["seconds"] = round(time.monotonic() - t0, 1)

        # ---- ② 复验过期链接（把"等用户搜到才验"变成"主动巡检"）----
        if verify_limit > 0 and not skip_verify:
            t0 = time.monotonic()
            ttl = verify_ttl_hours()
            cache = VerifyCache(ttl_hours=ttl)
            try:
                before_pending = cache.pending_count(ttl, now=now)
                resources, picked = stale_resources(
                    cache, older_than_hours=ttl, limit=verify_limit, now=now
                )
                report.cache = {
                    "cached_links": cache.stats().get("cached_links", 0),
                    "expired_before": before_pending,
                }
                if resources:
                    remaining = max(5.0, budget - (time.monotonic() - started))
                    async with VerifierPool(cache=cache) as pool:
                        try:
                            await asyncio.wait_for(
                                pool.verify_all(resources, budget=0), timeout=remaining
                            )
                        except asyncio.TimeoutError:
                            report.errors.append(
                                f"verify: 超过本轮预算 {remaining:.0f}s，保留已完成部分"
                            )
                    stats = pool.stats
                    # pool.stats["alive"] 已按 Status.alive 计入 alive/need_pwd/wrong_pwd，
                    # 不可再把 need_pwd / wrong_pwd 重复加回去；拆出纯 alive_verified 供细分观察。
                    alive_total = int(stats.get("alive", 0))
                    need_pwd = int(stats.get("need_pwd", 0))
                    wrong_pwd = int(stats.get("wrong_pwd", 0))
                    report.verify = {
                        "candidates": len(resources),
                        "checked": int(stats.get("checked", 0)),
                        "alive": alive_total,
                        "alive_verified": max(0, alive_total - need_pwd - wrong_pwd),
                        "need_pwd": need_pwd,
                        "wrong_pwd": wrong_pwd,
                        "dead": int(stats.get("dead", 0)) + int(stats.get("not_found", 0)),
                        "unsupported": int(stats.get("unsupported", 0)),
                        "errors": int(stats.get("error", 0)),
                        "oldest_age_hours": picked[0]["age_hours"] if picked else None,
                    }
                else:
                    report.verify = {
                        "candidates": 0,
                        "checked": 0,
                        "alive": 0,
                        "alive_verified": 0,
                        "need_pwd": 0,
                        "wrong_pwd": 0,
                        "dead": 0,
                        "unsupported": 0,
                        "errors": 0,
                    }
                report.verify["seconds"] = round(time.monotonic() - t0, 1)
                report.verify["expired_after"] = cache.pending_count(ttl, now=now)
            finally:
                cache.close()

        # 先填充完成时间与耗时，再落盘，避免 maintain-state.json 里 finished_at=""/elapsed=0.0
        report.elapsed = round(time.monotonic() - started, 1)
        report.finished_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

        state = load_state()
        state.update({
            "last_run": time.time(),
            "last_report": asdict(report),
            "runs": int(state.get("runs") or 0) + 1,
        })
        save_state(state)
    finally:
        # force=True 未获取锁（lock_token=None），绝不删除其他活进程的锁
        if lock_token is not None:
            release_lock(lock_token)

    return report


__all__ = [
    "LATEST_PAGES",
    "LOCK_PATH",
    "LOCK_STALE_SECONDS",
    "STATE_PATH",
    "MaintainReport",
    "acquire_lock",
    "last_run_age_hours",
    "load_state",
    "lock_path",
    "pid_is_alive",
    "rebuild_url",
    "release_lock",
    "run_maintenance",
    "save_state",
    "stale_resources",
    "state_path",
]
