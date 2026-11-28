"""资源站运行时健康度（SQLite）：记录成功率与连续失败，自动淘汰失效站点。"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from ..core.config import CACHE_DIR


class SiteHealth:
    """站点健康度：记录每个站被打了多少次、出了多少条、最近一次错误。

    用途是**自动淘汰**：目录会越加越多，但总有一部分站会挂掉/改版/被墙。
    连续失败若干次的站会被暂时跳过，不用手工维护清单。
    """

    SCHEMA = """
    CREATE TABLE IF NOT EXISTS site_health (
        domain      TEXT PRIMARY KEY,
        attempts    INTEGER NOT NULL DEFAULT 0,
        hits        INTEGER NOT NULL DEFAULT 0,
        ok_runs     INTEGER NOT NULL DEFAULT 0,
        fails       INTEGER NOT NULL DEFAULT 0,
        last_hits   INTEGER NOT NULL DEFAULT 0,
        last_ok_at  REAL,
        last_error  TEXT,
        updated_at  REAL
    );
    """

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path or (CACHE_DIR / "site_health.sqlite3"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self.conn.executescript(self.SCHEMA)
        self.conn.commit()

    def record(self, domain: str, hits: int, error: str | None = None) -> None:
        now = time.time()
        row = self.conn.execute(
            "SELECT attempts, hits, ok_runs, fails FROM site_health WHERE domain = ?",
            (domain,),
        ).fetchone()
        attempts, total_hits, ok_runs, fails = row if row else (0, 0, 0, 0)
        attempts += 1
        total_hits += hits
        if error:
            fails += 1
        elif hits > 0:
            ok_runs += 1
            fails = 0  # 成功一次就重置连续失败
        self.conn.execute(
            "INSERT OR REPLACE INTO site_health"
            " (domain, attempts, hits, ok_runs, fails, last_hits, last_ok_at, last_error, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                domain,
                attempts,
                total_hits,
                ok_runs,
                fails,
                hits,
                now if hits > 0 else None,
                error,
                now,
            ),
        )
        self.conn.commit()

    def disabled(self, max_consecutive_fails: int = 6) -> set[str]:
        rows = self.conn.execute(
            "SELECT domain FROM site_health WHERE fails >= ?", (max_consecutive_fails,)
        ).fetchall()
        return {r[0] for r in rows}

    def stats(self, limit: int = 50) -> list[tuple]:
        return self.conn.execute(
            "SELECT domain, attempts, hits, ok_runs, fails, last_hits, last_error"
            " FROM site_health ORDER BY hits DESC, attempts DESC LIMIT ?",
            (limit,),
        ).fetchall()

    def close(self) -> None:
        self.conn.close()


__all__ = ["SiteHealth"]
