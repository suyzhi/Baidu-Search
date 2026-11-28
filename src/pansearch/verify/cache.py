"""本地存储：验活结果 TTL 缓存（D 环私有索引的基础）。"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from ..core.config import CACHE_DIR, DEFAULT_DB, cfg_float, verify_cfg
from ..core.logging import get_logger
from ..core.models import Status, VerifyResult

logger = get_logger("store")

_DEAD_STATUSES = (Status.DEAD.value, Status.NOT_FOUND.value)

# 缓存语义版本：新增字段 / 改变判定逻辑时 +1，旧缓存自动失效
CACHE_VERSION = 2

_SCHEMA = """
CREATE TABLE IF NOT EXISTS verify_cache (
    surl         TEXT PRIMARY KEY,
    status       TEXT NOT NULL,
    errno        INTEGER,
    method       TEXT,
    note         TEXT,
    checked_at   REAL NOT NULL,
    pwd_verified INTEGER NOT NULL DEFAULT 0,
    title_hint   TEXT
);
CREATE TABLE IF NOT EXISTS search_log (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    kw       TEXT NOT NULL,
    ts       REAL NOT NULL,
    hits     INTEGER,
    alive    INTEGER
);
-- 确认失效的分享，永久记录（不随验活缓存过期）：检索时直接跳过，不再占验活预算
CREATE TABLE IF NOT EXISTS dead_links (
    key        TEXT PRIMARY KEY,   -- 资源键，与 Resource.key 相同（baidu:<surl> / quark:host/path）
    status     TEXT NOT NULL,
    errno      INTEGER,
    note       TEXT,
    marked_at  REAL NOT NULL
);
"""


def dead_key(surl_or_key: str) -> str:
    """验活缓存里百度存的是裸 surl，其余网盘存资源键；统一成资源键。"""
    key = str(surl_or_key or "")
    return key if ":" in key else f"baidu:{key}"


def dead_subset(keys, path: str | Path | None = None) -> set[str]:
    """keys 里已确认失效的那些。

    每次新开一条只读连接：搜索的去重/打分在工作线程里跑，不和事件循环线程上的
    共享缓存连接抢同一个 sqlite 句柄；WAL 下只读连接毫秒级。库或表不存在时返回空集。
    """
    keys = [k for k in dict.fromkeys(keys) if k]
    target = Path(path or DEFAULT_DB)
    if not keys or not target.exists():
        return set()
    out: set[str] = set()
    try:
        conn = sqlite3.connect(f"file:{target}?mode=ro", uri=True, timeout=2)
    except sqlite3.Error:
        return set()
    try:
        for i in range(0, len(keys), 500):
            chunk = keys[i:i + 500]
            marks = ",".join("?" * len(chunk))
            out.update(k for (k,) in conn.execute(
                f"SELECT key FROM dead_links WHERE key IN ({marks})", chunk))
    except sqlite3.Error:
        return set()
    finally:
        conn.close()
    return out


class VerifyCache:
    """按 (surl, 提取码) 缓存验活结果，避免重复打百度接口。

    注意：状态依赖提取码（码对=alive / 码错=wrong_pwd），所以缓存键必须带上 pwd。
    """

    def __init__(self, path: str | Path | None = None, ttl_hours: float = 6.0, *,
                 dead_ttl_hours: float | None = None, busy_timeout_ms: int = 5000):
        self.path = Path(path or DEFAULT_DB)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.ttl = ttl_hours * 3600
        # 死链单独一个长 TTL：失效的分享几乎不会复活，6 小时就重验等于把验活预算
        # 反复花在已知结果上。ttl<=0（永不过期）时死链同样永不过期。
        if dead_ttl_hours is None:
            dead_ttl_hours = cfg_float(verify_cfg(), "dead_cache_ttl_hours", 720.0)
        self.dead_ttl = 0.0 if self.ttl <= 0 else max(self.ttl, dead_ttl_hours * 3600)
        self.busy_timeout_ms = max(0, int(busy_timeout_ms))
        # connect(timeout=) 就是 sqlite3_busy_timeout 的入口；这里显式给值，而不是
        # 吃 Python 默认的 5 秒靠运气。
        self.conn = sqlite3.connect(
            str(self.path), check_same_thread=False, timeout=self.busy_timeout_ms / 1000
        )
        self._configure()
        had_dead_table = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='dead_links'"
        ).fetchone() is not None
        self.conn.executescript(_SCHEMA)
        self._migrate(backfill_dead=not had_dead_table)
        self.conn.commit()

    def _configure(self) -> None:
        """并发相关 PRAGMA —— 必须在任何读写之前执行。

        为什么必须有：VerifierPool 没收到外部 cache 时会自己建一个 VerifyCache，
        而 Web 的每个搜索请求都会走到那里（各自一条连接），uvicorn 单进程也能并发
        处理多个请求。默认 rollback-journal 模式下两个连接同时写 verify_cache，
        后到的写会**立刻**抛 database is locked（用户侧表现为搜索接口报错），
        多个进程（Web + 定时复验 + CLI）同时写也是同一个问题。

        * journal_mode=WAL：读写互不阻塞
        * busy_timeout：真的撞上写锁时排队等待重试，而不是直接失败
        * synchronous=NORMAL：WAL 下的常规选择（省一次 fsync，崩溃安全性不降级到
          "可能损坏"，最坏丢最近若干个事务）
        """
        try:
            mode = self.conn.execute("PRAGMA journal_mode=WAL").fetchone()
            logger.debug("验活缓存 journal_mode=%s path=%s",
                         mode[0] if mode else "?", self.path)
        except sqlite3.Error as exc:
            # 网络盘 / 某些容器文件系统不支持 WAL。退化回默认模式也要能跑，但必须留痕：
            # 那种环境下并发写冲突会重新变成 database is locked。
            logger.warning("开启 WAL 失败，退回默认 journal 模式（path=%s）：%s", self.path, exc)
        self.conn.execute(f"PRAGMA busy_timeout={self.busy_timeout_ms}")
        self.conn.execute("PRAGMA synchronous=NORMAL")

    def _migrate(self, *, backfill_dead: bool = False) -> None:
        """旧库补列，避免升级后读不到 pwd_verified。"""
        cols = {row[1] for row in self.conn.execute("PRAGMA table_info(verify_cache)")}
        if "pwd_verified" not in cols:
            self.conn.execute(
                "ALTER TABLE verify_cache ADD COLUMN pwd_verified INTEGER NOT NULL DEFAULT 0"
            )
        if "title_hint" not in cols:
            self.conn.execute("ALTER TABLE verify_cache ADD COLUMN title_hint TEXT")
        # 死链表是后加的：第一次建表时把缓存里已经验出的死链一次性补进去
        if backfill_dead:
            rows = self.conn.execute(
                "SELECT surl, status, errno, note, checked_at FROM verify_cache"
                f" WHERE status IN ({','.join('?' * len(_DEAD_STATUSES))})", _DEAD_STATUSES,
            ).fetchall()
            backfill = []
            for surl, status, errno, note, checked_at in rows:
                parts = str(surl).split("|")
                if len(parts) >= 2 and parts[0] == f"v{CACHE_VERSION}" and parts[1]:
                    backfill.append((dead_key(parts[1]), status, errno, note, checked_at))
            self.conn.executemany(
                "INSERT OR IGNORE INTO dead_links (key, status, errno, note, marked_at)"
                " VALUES (?, ?, ?, ?, ?)", backfill)

    @staticmethod
    def make_key(surl: str, pwd: str | None = None) -> str:
        # 版本前缀：语义变化时改 CACHE_VERSION 即可让旧缓存整体失效
        return f"v{CACHE_VERSION}|{surl}|{pwd or ''}"

    def get(self, surl: str, pwd: str | None = None) -> VerifyResult | None:
        row = self.conn.execute(
            "SELECT status, errno, method, note, checked_at, pwd_verified, title_hint"
            " FROM verify_cache WHERE surl = ?",
            (self.make_key(surl, pwd),),
        ).fetchone()
        if not row:
            return None
        status, errno, method, note, checked_at, pwd_verified, title_hint = row
        ttl = self.dead_ttl if status in _DEAD_STATUSES else self.ttl
        if ttl > 0 and time.time() - checked_at > ttl:
            return None
        try:
            st = Status(status)
        except ValueError:
            return None
        return VerifyResult(
            status=st,
            errno=errno,
            method=f"cache:{method or ''}".rstrip(":"),
            note=note,
            checked_at=_dt(checked_at),
            pwd_verified=bool(pwd_verified),
            title_hint=title_hint,
        )

    def put(self, surl: str, result: VerifyResult, pwd: str | None = None) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO verify_cache"
            " (surl, status, errno, method, note, checked_at, pwd_verified, title_hint)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                self.make_key(surl, pwd),
                result.status.value,
                result.errno,
                result.method,
                result.note,
                time.time(),
                1 if result.pwd_verified else 0,
                result.title_hint,
            ),
        )
        self.conn.commit()

    def stats(self) -> dict:
        row = self.conn.execute("SELECT COUNT(*) FROM verify_cache").fetchone()
        dead = self.conn.execute("SELECT COUNT(*) FROM dead_links").fetchone()
        return {"cached_links": row[0] if row else 0,
                "dead_links": dead[0] if dead else 0, "db": str(self.path)}

    # ------------------------------------------------------------------ 永久死链
    def mark_dead(self, key: str, result: VerifyResult) -> None:
        """联网验活**明确**返回失效/不存在时记下来（超时、风控、未知都不算）。"""
        if result.status.value not in _DEAD_STATUSES or not key:
            return
        self.conn.execute(
            "INSERT OR REPLACE INTO dead_links (key, status, errno, note, marked_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (dead_key(key), result.status.value, result.errno, result.note, time.time()),
        )
        self.conn.commit()

    def is_dead(self, key: str) -> bool:
        return self.conn.execute("SELECT 1 FROM dead_links WHERE key = ?",
                                 (dead_key(key),)).fetchone() is not None

    def clear_dead(self, key: str | None = None) -> int:
        """撤销死链标记：给 key 只撤一条，不给则清空（验活规则出错时的后悔药）。"""
        if key:
            cur = self.conn.execute("DELETE FROM dead_links WHERE key = ?", (dead_key(key),))
        else:
            cur = self.conn.execute("DELETE FROM dead_links")
        self.conn.commit()
        return max(0, cur.rowcount)

    # ------------------------------------------------------------------ 定时复验
    def stale(self, older_than_hours: float, limit: int = 200) -> list[dict]:
        """列出已经/即将过期的缓存条目，供定时复验使用。

        为什么要它：验活缓存有 TTL（默认 6 小时），过期后**下一次搜索才会去重验**——
        也就是说一个关键词可能半年没人搜过，它下面的链接就半年没被复核过。
        定时任务按"最久没验的先验"把队列推平，而不是靠用户偶然搜到。

        返回 [{key, pwd, status, checked_at, age_hours}]；key 是资源键
        （baidu:1AbC / quark:pan.quark.cn/s/xxx），复验时用它重建 Resource。
        """
        cutoff = time.time() - older_than_hours * 3600
        rows = self.conn.execute(
            "SELECT surl, status, checked_at FROM verify_cache"
            " WHERE checked_at <= ? ORDER BY checked_at ASC LIMIT ?",
            (cutoff, int(limit)),
        ).fetchall()
        out: list[dict] = []
        for surl, status, checked_at in rows:
            # 缓存键格式：v{CACHE_VERSION}|<resource_key>|<pwd>
            # （旧库可能残留不带版本前缀的键，拆不出两段就跳过这一条）
            parts = str(surl).split("|")
            if len(parts) < 2:
                continue
            out.append({
                "key": parts[1],
                "pwd": parts[2] if len(parts) > 2 and parts[2] else None,
                "status": status,
                "checked_at": checked_at,
                "age_hours": round((time.time() - checked_at) / 3600, 1),
            })
        return out

    def pending_count(self, older_than_hours: float) -> int:
        cutoff = time.time() - older_than_hours * 3600
        row = self.conn.execute(
            "SELECT COUNT(*) FROM verify_cache WHERE checked_at <= ?", (cutoff,)
        ).fetchone()
        return int(row[0]) if row else 0


    def log_search(self, kw: str, hits: int, alive: int) -> None:
        self.conn.execute(
            "INSERT INTO search_log (kw, ts, hits, alive) VALUES (?, ?, ?, ?)",
            (kw, time.time(), hits, alive),
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()


def _dt(ts: float):
    from datetime import datetime, timezone

    return datetime.fromtimestamp(ts, tz=timezone.utc)


__all__ = ["CACHE_VERSION", "CACHE_DIR", "DEFAULT_DB", "VerifyCache", "dead_key", "dead_subset"]
