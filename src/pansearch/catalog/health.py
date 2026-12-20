"""资源站运行时健康度（SQLite）：记录成功率与连续失败，指数退避冷却与半开自动恢复。"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from ..core.config import CACHE_DIR, site_health_db_path
from ..core.logging import get_logger

logger = get_logger(__name__)

_INITIAL_CACHE_DIR = CACHE_DIR
COOLDOWN_BASE_SECONDS = 3600.0
COOLDOWN_MAX_SECONDS = 7 * 24 * 3600.0


def _default_path() -> Path:
    if CACHE_DIR != _INITIAL_CACHE_DIR:
        return Path(CACHE_DIR) / "site_health.sqlite3"
    return site_health_db_path()


def cooldown_seconds(fails: int, threshold: int = 6) -> float:
    """连续失败达到阈值后的指数冷却时长：1h * 2^(fails - threshold)，封顶 7 天。"""
    if fails < threshold:
        return 0.0
    exp = min(fails - threshold, 8)
    return min(COOLDOWN_BASE_SECONDS * (2 ** exp), COOLDOWN_MAX_SECONDS)


class SiteHealth:
    """站点健康度：记录每个站被打了多少次、出了多少条、最近一次错误与冷却窗口。

    用途是**自动淘汰 + 自动恢复**：
      * 连续失败达到阈值后进入指数退避冷却（1h → 2h → 4h → … → 7d）
      * 冷却到期后自动半开重试，恢复产出即重置连续失败计数
    """

    SCHEMA = """
    CREATE TABLE IF NOT EXISTS site_health (
        domain         TEXT PRIMARY KEY,
        attempts       INTEGER NOT NULL DEFAULT 0,
        hits           INTEGER NOT NULL DEFAULT 0,
        ok_runs        INTEGER NOT NULL DEFAULT 0,
        fails          INTEGER NOT NULL DEFAULT 0,
        zero_streak    INTEGER NOT NULL DEFAULT 0,
        last_hits      INTEGER NOT NULL DEFAULT 0,
        last_ok_at     REAL,
        last_error     TEXT,
        cooldown_until REAL,
        updated_at     REAL
    );
    """

    def __init__(self, path: str | Path | None = None, *, busy_timeout_ms: int = 5000):
        self.path = Path(path) if path is not None else _default_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.busy_timeout_ms = max(0, int(busy_timeout_ms))
        self.conn = sqlite3.connect(
            str(self.path), check_same_thread=False, timeout=self.busy_timeout_ms / 1000
        )
        self._configure()
        self.conn.executescript(self.SCHEMA)
        self._migrate()
        self.conn.commit()

    def __enter__(self) -> SiteHealth:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _configure(self) -> None:
        try:
            self.conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.Error as exc:
            logger.warning("站点健康度库开启 WAL 失败（path=%s）：%s", self.path, exc)
        self.conn.execute(f"PRAGMA busy_timeout={self.busy_timeout_ms}")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        try:
            self.conn.execute("PRAGMA cache_size=-2048")
            self.conn.execute("PRAGMA temp_store=MEMORY")
        except sqlite3.Error:
            pass

    def _migrate(self) -> None:
        cols = {row[1] for row in self.conn.execute("PRAGMA table_info(site_health)")}
        if "zero_streak" not in cols:
            self.conn.execute(
                "ALTER TABLE site_health ADD COLUMN zero_streak INTEGER NOT NULL DEFAULT 0"
            )
        if "cooldown_until" not in cols:
            self.conn.execute("ALTER TABLE site_health ADD COLUMN cooldown_until REAL")

    def record(
        self,
        domain: str,
        hits: int,
        error: str | None = None,
        *,
        now: float | None = None,
        max_consecutive_fails: int = 6,
    ) -> None:
        clean = str(domain or "").strip()
        if not clean:
            return
        ts = time.time() if now is None else float(now)
        n_hits = max(0, int(hits))
        threshold = max(1, int(max_consecutive_fails))

        if error:
            init_cooldown = ts + cooldown_seconds(1, threshold) if 1 >= threshold else None
            self.conn.execute(
                "INSERT INTO site_health"
                " (domain, attempts, hits, ok_runs, fails, zero_streak,"
                "  last_hits, last_ok_at, last_error, cooldown_until, updated_at)"
                " VALUES (:domain, 1, :hits, 0, 1, 0, :hits, NULL, :error, :init_cd, :now)"
                " ON CONFLICT(domain) DO UPDATE SET"
                "   attempts = site_health.attempts + 1,"
                "   hits = site_health.hits + :hits,"
                "   fails = site_health.fails + 1,"
                "   last_hits = :hits,"
                "   last_ok_at = site_health.last_ok_at,"
                "   last_error = :error,"
                "   cooldown_until = CASE"
                "     WHEN site_health.fails + 1 < :threshold THEN NULL"
                "     WHEN site_health.fails + 1 - :threshold = 0 THEN :now + 3600.0"
                "     WHEN site_health.fails + 1 - :threshold = 1 THEN :now + 7200.0"
                "     WHEN site_health.fails + 1 - :threshold = 2 THEN :now + 14400.0"
                "     WHEN site_health.fails + 1 - :threshold = 3 THEN :now + 28800.0"
                "     WHEN site_health.fails + 1 - :threshold = 4 THEN :now + 57600.0"
                "     WHEN site_health.fails + 1 - :threshold = 5 THEN :now + 115200.0"
                "     WHEN site_health.fails + 1 - :threshold = 6 THEN :now + 230400.0"
                "     WHEN site_health.fails + 1 - :threshold = 7 THEN :now + 460800.0"
                "     ELSE :now + 604800.0"
                "   END,"
                "   updated_at = :now",
                {
                    "domain": clean,
                    "hits": n_hits,
                    "error": str(error),
                    "init_cd": init_cooldown,
                    "threshold": threshold,
                    "now": ts,
                },
            )
        elif n_hits > 0:
            self.conn.execute(
                "INSERT INTO site_health"
                " (domain, attempts, hits, ok_runs, fails, zero_streak,"
                "  last_hits, last_ok_at, last_error, cooldown_until, updated_at)"
                " VALUES (:domain, 1, :hits, 1, 0, 0, :hits, :now, NULL, NULL, :now)"
                " ON CONFLICT(domain) DO UPDATE SET"
                "   attempts = site_health.attempts + 1,"
                "   hits = site_health.hits + :hits,"
                "   ok_runs = site_health.ok_runs + 1,"
                "   fails = 0,"
                "   zero_streak = 0,"
                "   last_hits = :hits,"
                "   last_ok_at = :now,"
                "   last_error = NULL,"
                "   cooldown_until = NULL,"
                "   updated_at = :now",
                {"domain": clean, "hits": n_hits, "now": ts},
            )
        else:
            # 0 命中但无错误：保留历史 last_ok_at，累加 zero_streak
            self.conn.execute(
                "INSERT INTO site_health"
                " (domain, attempts, hits, ok_runs, fails, zero_streak,"
                "  last_hits, last_ok_at, last_error, cooldown_until, updated_at)"
                " VALUES (:domain, 1, 0, 0, 0, 1, 0, NULL, NULL, NULL, :now)"
                " ON CONFLICT(domain) DO UPDATE SET"
                "   attempts = site_health.attempts + 1,"
                "   zero_streak = site_health.zero_streak + 1,"
                "   last_hits = 0,"
                "   last_ok_at = site_health.last_ok_at,"
                "   last_error = NULL,"
                "   updated_at = :now",
                {"domain": clean, "now": ts},
            )
        self.conn.commit()

    def disabled(self, max_consecutive_fails: int = 6, *, now: float | None = None) -> set[str]:
        """返回当前仍处于跳过/冷却期内的站点；冷却到期自动半开恢复。"""
        ref_now = time.time() if now is None else float(now)
        rows = self.conn.execute(
            "SELECT domain FROM site_health"
            " WHERE fails >= ? AND (cooldown_until IS NULL OR cooldown_until > ?)",
            (int(max_consecutive_fails), ref_now),
        ).fetchall()
        return {r[0] for r in rows}

    def stats(self, limit: int = 50) -> list[tuple]:
        return self.conn.execute(
            "SELECT domain, attempts, hits, ok_runs, fails, last_hits, last_error"
            " FROM site_health ORDER BY hits DESC, attempts DESC LIMIT ?",
            (int(limit),),
        ).fetchall()

    def records(self) -> dict[str, dict]:
        """返回全部站点健康度字典（供运行时排序 / 审计使用，无需直接访问 `.conn`）。"""
        cols = (
            "attempts",
            "hits",
            "ok_runs",
            "fails",
            "zero_streak",
            "last_hits",
            "last_ok_at",
            "last_error",
            "cooldown_until",
            "updated_at",
        )
        return {
            row[0]: dict(zip(cols, row[1:]))
            for row in self.conn.execute(f"SELECT domain, {', '.join(cols)} FROM site_health")
        }

    def clear(self) -> int:
        """清空所有站点健康度记录，返回删除行数。"""
        cur = self.conn.execute("DELETE FROM site_health")
        self.conn.commit()
        return max(0, cur.rowcount)

    def close(self) -> None:
        self.conn.close()


__all__ = ["COOLDOWN_BASE_SECONDS", "COOLDOWN_MAX_SECONDS", "SiteHealth", "cooldown_seconds"]
