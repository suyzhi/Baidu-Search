"""本地存储：验活结果 TTL 缓存（D 环私有索引的基础）。"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from ..core.config import CACHE_DIR, DEFAULT_DB, cfg_float, verify_cfg, verify_db_path
from ..core.logging import get_logger
from ..core.models import Status, VerifyResult

logger = get_logger(__name__)

_INITIAL_DEFAULT_DB = DEFAULT_DB
_DEAD_STATUSES = (Status.DEAD.value, Status.NOT_FOUND.value)

# 缓存语义版本：新增字段 / 改变判定逻辑时 +1，旧缓存自动失效
CACHE_VERSION = 5

_SCHEMA = """
CREATE TABLE IF NOT EXISTS verify_cache (
    surl         TEXT PRIMARY KEY,
    status       TEXT NOT NULL,
    errno        INTEGER,
    method       TEXT,
    note         TEXT,
    checked_at   REAL NOT NULL,
    pwd_verified INTEGER NOT NULL DEFAULT 0,
    title_hint   TEXT,
    size_hint    TEXT
);
CREATE INDEX IF NOT EXISTS idx_verify_checked_at ON verify_cache(checked_at);
CREATE TABLE IF NOT EXISTS search_log (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    kw       TEXT NOT NULL,
    ts       REAL NOT NULL,
    hits     INTEGER,
    alive    INTEGER
);
CREATE INDEX IF NOT EXISTS idx_search_log_ts ON search_log(ts);
-- 确认失效的分享，永久记录（不随验活缓存过期）：检索时直接跳过，不再占验活预算
CREATE TABLE IF NOT EXISTS dead_links (
    key        TEXT PRIMARY KEY,   -- 资源键，与 Resource.key 相同（baidu:<surl> / quark:host/path）
    status     TEXT NOT NULL,
    errno      INTEGER,
    note       TEXT,
    marked_at  REAL NOT NULL
);
"""


def _default_db() -> Path:
    if DEFAULT_DB != _INITIAL_DEFAULT_DB:
        return Path(DEFAULT_DB)
    return verify_db_path()


def _ro_uri(target: Path) -> str:
    return f"{target.resolve().as_uri()}?mode=ro"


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
    target = Path(path) if path is not None else _default_db()
    if not keys or not target.exists():
        return set()
    out: set[str] = set()
    try:
        conn = sqlite3.connect(_ro_uri(target), uri=True, timeout=2)
    except sqlite3.Error:
        return set()
    try:
        for i in range(0, len(keys), 500):
            chunk = keys[i:i + 500]
            marks = ",".join("?" * len(chunk))
            out.update(
                k
                for (k,) in conn.execute(
                    f"SELECT key FROM dead_links WHERE key IN ({marks})", chunk
                )
            )
    except sqlite3.Error:
        return set()
    finally:
        conn.close()
    return out


class VerifyCache:
    """按 (surl, 提取码) 缓存验活结果，避免重复打百度接口。

    注意：状态依赖提取码（码对=alive / 码错=wrong_pwd），所以缓存键必须带上 pwd。
    """

    def __init__(
        self,
        path: str | Path | None = None,
        ttl_hours: float = 6.0,
        *,
        dead_ttl_hours: float | None = None,
        busy_timeout_ms: int = 5000,
    ):
        self.path = Path(path) if path is not None else _default_db()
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
        had_dead_table = (
            self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='dead_links'"
            ).fetchone()
            is not None
        )
        self.conn.executescript(_SCHEMA)
        self._migrate(backfill_dead=not had_dead_table)
        self.conn.commit()

    def __enter__(self) -> VerifyCache:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _configure(self) -> None:
        """并发相关 PRAGMA —— 必须在任何读写之前执行。"""
        try:
            mode = self.conn.execute("PRAGMA journal_mode=WAL").fetchone()
            logger.debug("验活缓存 journal_mode=%s path=%s", mode[0] if mode else "?", self.path)
        except sqlite3.Error as exc:
            logger.warning("开启 WAL 失败，退回默认 journal 模式（path=%s）：%s", self.path, exc)
        self.conn.execute(f"PRAGMA busy_timeout={self.busy_timeout_ms}")
        self.conn.execute("PRAGMA synchronous=NORMAL")

    def _migrate(self, *, backfill_dead: bool = False) -> None:
        """旧库补列，严格向后兼容（不升 CACHE_VERSION，不破坏既有缓存）。"""
        cols = {row[1] for row in self.conn.execute("PRAGMA table_info(verify_cache)")}
        if "pwd_verified" not in cols:
            self.conn.execute(
                "ALTER TABLE verify_cache ADD COLUMN pwd_verified INTEGER NOT NULL DEFAULT 0"
            )
        if "title_hint" not in cols:
            self.conn.execute("ALTER TABLE verify_cache ADD COLUMN title_hint TEXT")
        if "size_hint" not in cols:
            self.conn.execute("ALTER TABLE verify_cache ADD COLUMN size_hint TEXT")
        # 历史规则误把夸克 41008（需要提取码）判成 dead、以及天翼/移动尾随中文访问码脏键写入永久死链表，幂等自愈
        self.conn.execute(
            "DELETE FROM dead_links WHERE key LIKE 'quark:%' AND errno = 41008"
        )
        self.conn.execute(
            "DELETE FROM dead_links WHERE key LIKE 'tianyi:%（%' OR key LIKE 'tianyi:%EF%BC%88%' OR key LIKE 'tianyi:%(%'"
        )
        self.conn.execute(
            "DELETE FROM dead_links WHERE key LIKE 'mobile:%（%' OR key LIKE 'mobile:%EF%BC%88%' OR key LIKE 'mobile:%(%'"
        )
        # 旧 _is_past_timestamp 误把天翼有效天数(1/7/30/2100)判过期写进 dead_links：
        # 仅在从旧版库（PRAGMA user_version < 5）升级时一次性清理，避免后续重开库误删新写入的真实过期天翼链接。
        ver_row = self.conn.execute("PRAGMA user_version").fetchone()
        user_version = int(ver_row[0]) if ver_row and ver_row[0] is not None else 0
        if user_version < 5:
            self.conn.execute(
                "DELETE FROM dead_links WHERE key LIKE 'tianyi:%' AND errno = 200 AND note = '分享链接已过期'"
            )
            self.conn.execute("PRAGMA user_version = 5")
        # 死链表是后加的：第一次建表时把缓存里已经验出的死链一次性补进去
        if backfill_dead:
            rows = self.conn.execute(
                "SELECT surl, status, errno, note, checked_at FROM verify_cache"
                f" WHERE status IN ({','.join('?' * len(_DEAD_STATUSES))})",
                _DEAD_STATUSES,
            ).fetchall()
            backfill = []
            for surl, status, errno, note, checked_at in rows:
                parts = str(surl).split("|")
                if len(parts) >= 2 and parts[0] == f"v{CACHE_VERSION}" and parts[1]:
                    backfill.append((dead_key(parts[1]), status, errno, note, checked_at))
            self.conn.executemany(
                "INSERT OR IGNORE INTO dead_links (key, status, errno, note, marked_at)"
                " VALUES (?, ?, ?, ?, ?)",
                backfill,
            )

    @staticmethod
    def make_key(surl: str, pwd: str | None = None) -> str:
        # 版本前缀：语义变化时改 CACHE_VERSION 即可让旧缓存整体失效
        return f"v{CACHE_VERSION}|{surl}|{pwd or ''}"

    def get(self, surl: str, pwd: str | None = None) -> VerifyResult | None:
        row = self.conn.execute(
            "SELECT status, errno, method, note, checked_at, pwd_verified, title_hint, size_hint"
            " FROM verify_cache WHERE surl = ?",
            (self.make_key(surl, pwd),),
        ).fetchone()
        if not row:
            return None
        status, errno, method, note, checked_at, pwd_verified, title_hint, size_hint = row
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
            size_hint=size_hint,
        )

    def get_many(self, items: list[tuple[str, str | None]]) -> dict[tuple[str, str | None], VerifyResult]:
        """批量查询验活缓存（单次 IN 查询替代 N 次往返，大幅加速大结果集验活恢复）。"""
        if not items:
            return {}
        key_to_pair: dict[str, tuple[str, str | None]] = {}
        for surl, pwd in items:
            if not surl:
                continue
            mk = self.make_key(surl, pwd)
            key_to_pair.setdefault(mk, (surl, pwd))
        if not key_to_pair:
            return {}
        now = time.time()
        all_keys = list(key_to_pair)
        out: dict[tuple[str, str | None], VerifyResult] = {}
        for i in range(0, len(all_keys), 500):
            chunk = all_keys[i : i + 500]
            marks = ",".join("?" * len(chunk))
            rows = self.conn.execute(
                "SELECT surl, status, errno, method, note, checked_at, pwd_verified, title_hint, size_hint"
                f" FROM verify_cache WHERE surl IN ({marks})",
                chunk,
            ).fetchall()
            for raw_key, status, errno, method, note, checked_at, pwd_verified, title_hint, size_hint in rows:
                ttl = self.dead_ttl if status in _DEAD_STATUSES else self.ttl
                if ttl > 0 and now - checked_at > ttl:
                    continue
                try:
                    st = Status(status)
                except ValueError:
                    continue
                pair = key_to_pair.get(raw_key)
                if pair is not None:
                    out[pair] = VerifyResult(
                        status=st,
                        errno=errno,
                        method=f"cache:{method or ''}".rstrip(":"),
                        note=note,
                        checked_at=_dt(checked_at),
                        pwd_verified=bool(pwd_verified),
                        title_hint=title_hint,
                        size_hint=size_hint,
                    )
        return out

    def put(self, surl: str, result: VerifyResult, pwd: str | None = None) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO verify_cache"
            " (surl, status, errno, method, note, checked_at, pwd_verified, title_hint, size_hint)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                self.make_key(surl, pwd),
                result.status.value,
                result.errno,
                result.method,
                result.note,
                time.time(),
                1 if result.pwd_verified else 0,
                result.title_hint,
                result.size_hint,
            ),
        )
        self.conn.commit()

    def stats(self) -> dict:
        row = self.conn.execute("SELECT COUNT(*) FROM verify_cache").fetchone()
        dead = self.conn.execute("SELECT COUNT(*) FROM dead_links").fetchone()
        return {
            "cached_links": row[0] if row else 0,
            "dead_links": dead[0] if dead else 0,
            "db": str(self.path),
        }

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
        return (
            self.conn.execute("SELECT 1 FROM dead_links WHERE key = ?", (dead_key(key),)).fetchone()
            is not None
        )

    def clear_dead(self, key: str | None = None) -> int:
        """撤销死链标记：给 key 只撤一条，不给则清空（验活规则出错时的后悔药）。"""
        if key:
            cur = self.conn.execute("DELETE FROM dead_links WHERE key = ?", (dead_key(key),))
        else:
            cur = self.conn.execute("DELETE FROM dead_links")
        self.conn.commit()
        return max(0, cur.rowcount)

    def dead_summary(self, limit: int = 50) -> dict:
        """汇总永久死链表统计与最近记录，避免外部直接碰 `.conn`。"""
        by_status = {
            str(status): int(cnt)
            for status, cnt in self.conn.execute(
                "SELECT status, COUNT(*) FROM dead_links GROUP BY status ORDER BY COUNT(*) DESC"
            ).fetchall()
        }
        recent_rows = self.conn.execute(
            "SELECT key, status, errno, note, marked_at FROM dead_links"
            " ORDER BY marked_at DESC LIMIT ?",
            (max(0, int(limit)),),
        ).fetchall()
        return {
            "total": sum(by_status.values()),
            "by_status": by_status,
            "recent": [
                {
                    "key": key,
                    "status": status,
                    "errno": errno,
                    "note": note,
                    "marked_at": float(marked_at),
                }
                for key, status, errno, note, marked_at in recent_rows
            ],
        }

    # ------------------------------------------------------------------ 定时复验
    def stale(
        self,
        older_than_hours: float,
        limit: int = 200,
        *,
        dead_retry_days: float | None = 30.0,
        now: float | None = None,
    ) -> list[dict]:
        """列出已经/即将过期的缓存条目，供定时复验使用。

        死链重试截止时间下推到 SQL 过滤，避免大量未满 dead_retry_days 的老死链堵在
        ORDER BY checked_at ASC 队头造成活链饿死；同时将百度裸 surl 经 dead_key()
        归一为 `baidu:<surl>`，使下游 rebuild_url() 能够正常重建 URL。
        """
        ref_now = time.time() if now is None else float(now)
        cutoff = ref_now - older_than_hours * 3600
        prefix = f"v{CACHE_VERSION}|"
        if dead_retry_days is not None:
            dead_cutoff = min(cutoff, ref_now - dead_retry_days * 86400)
            rows = self.conn.execute(
                "SELECT surl, status, checked_at FROM verify_cache"
                " WHERE checked_at <= ?"
                "   AND substr(surl, 1, ?) = ?"
                "   AND (status NOT IN (?, ?) OR checked_at <= ?)"
                " ORDER BY checked_at ASC LIMIT ?",
                (
                    cutoff,
                    len(prefix),
                    prefix,
                    _DEAD_STATUSES[0],
                    _DEAD_STATUSES[1],
                    dead_cutoff,
                    int(limit),
                ),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT surl, status, checked_at FROM verify_cache"
                " WHERE checked_at <= ?"
                "   AND substr(surl, 1, ?) = ?"
                " ORDER BY checked_at ASC LIMIT ?",
                (cutoff, len(prefix), prefix, int(limit)),
            ).fetchall()
        out: list[dict] = []
        for surl, status, checked_at in rows:
            # 缓存键格式：v{CACHE_VERSION}|<resource_key_or_baidu_surl>|<pwd>（前缀已由 SQL 保证）
            parts = str(surl).split("|")
            if len(parts) < 2 or not parts[1]:
                continue
            out.append({
                "key": dead_key(parts[1]),
                "pwd": parts[2] if len(parts) > 2 and parts[2] else None,
                "status": status,
                "checked_at": checked_at,
                "age_hours": round((ref_now - checked_at) / 3600, 1),
            })
        return out

    def pending_count(
        self,
        older_than_hours: float,
        *,
        dead_retry_days: float | None = 30.0,
        now: float | None = None,
    ) -> int:
        ref_now = time.time() if now is None else float(now)
        cutoff = ref_now - older_than_hours * 3600
        prefix = f"v{CACHE_VERSION}|"
        if dead_retry_days is not None:
            dead_cutoff = min(cutoff, ref_now - dead_retry_days * 86400)
            row = self.conn.execute(
                "SELECT COUNT(*) FROM verify_cache"
                " WHERE checked_at <= ?"
                "   AND substr(surl, 1, ?) = ?"
                "   AND (status NOT IN (?, ?) OR checked_at <= ?)",
                (cutoff, len(prefix), prefix, _DEAD_STATUSES[0], _DEAD_STATUSES[1], dead_cutoff),
            ).fetchone()
        else:
            row = self.conn.execute(
                "SELECT COUNT(*) FROM verify_cache"
                " WHERE checked_at <= ?"
                "   AND substr(surl, 1, ?) = ?",
                (cutoff, len(prefix), prefix),
            ).fetchone()
        return int(row[0]) if row else 0

    # ------------------------------------------------------------------ 搜索历史
    def log_search(self, kw: str, hits: int, alive: int) -> None:
        self.conn.execute(
            "INSERT INTO search_log (kw, ts, hits, alive) VALUES (?, ?, ?, ?)",
            (kw, time.time(), hits, alive),
        )
        self.conn.commit()

    def recent_searches(self, limit: int = 20) -> list[dict]:
        """按最近一次搜索时间倒序返回去重后的搜索历史。"""
        rows = self.conn.execute(
            "SELECT s.kw, COUNT(*) AS cnt, MAX(s.ts) AS last_ts,"
            "       (SELECT hits FROM search_log s2 WHERE s2.kw = s.kw"
            "        ORDER BY s2.ts DESC, s2.id DESC LIMIT 1),"
            "       (SELECT alive FROM search_log s2 WHERE s2.kw = s.kw"
            "        ORDER BY s2.ts DESC, s2.id DESC LIMIT 1)"
            " FROM search_log s"
            " GROUP BY s.kw"
            " ORDER BY last_ts DESC"
            " LIMIT ?",
            (max(0, int(limit)),),
        ).fetchall()
        return [
            {
                "kw": str(kw),
                "count": int(cnt),
                "last_ts": float(last_ts),
                "hits": int(hits) if hits is not None else 0,
                "alive": int(alive) if alive is not None else 0,
            }
            for kw, cnt, last_ts, hits, alive in rows
            if str(kw or "").strip()
        ]

    def clear_search_history(self, kw: str | None = None) -> int:
        """清除搜索历史：传入 kw 只删该词，否则清空全部。"""
        if kw is not None:
            cur = self.conn.execute("DELETE FROM search_log WHERE kw = ?", (kw,))
        else:
            cur = self.conn.execute("DELETE FROM search_log")
        self.conn.commit()
        return max(0, cur.rowcount)

    def popular_keywords(
        self,
        days: int | float | None = 30,
        limit: int = 40,
        *,
        now: float | None = None,
    ) -> list[tuple[str, int]]:
        """返回最近 days 天（None/<=0 表示全量）内按搜索次数倒序的热门关键词与次数。"""
        lim = max(0, int(limit))
        if days is not None and days > 0:
            since = (time.time() if now is None else float(now)) - float(days) * 86400
            rows = self.conn.execute(
                "SELECT kw, COUNT(*) AS cnt FROM search_log WHERE ts >= ?"
                " GROUP BY kw ORDER BY cnt DESC, MAX(ts) DESC LIMIT ?",
                (since, lim),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT kw, COUNT(*) AS cnt FROM search_log"
                " GROUP BY kw ORDER BY cnt DESC, MAX(ts) DESC LIMIT ?",
                (lim,),
            ).fetchall()
        return [(str(kw), int(cnt)) for kw, cnt in rows if str(kw or "").strip()]

    def close(self) -> None:
        self.conn.close()


def _dt(ts: float):
    from datetime import datetime, timezone

    return datetime.fromtimestamp(ts, tz=timezone.utc)


__all__ = ["CACHE_VERSION", "CACHE_DIR", "DEFAULT_DB", "VerifyCache", "dead_key", "dead_subset"]
