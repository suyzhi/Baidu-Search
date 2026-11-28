"""Telegram 消息的本地 SQLite 索引（表结构、迁移、写入、FTS5 构建、频道游标与检索）。"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

from ..core.config import CACHE_DIR
from ..parsing.query import query_info, query_terms
from . import search as _search
from . import text as _text
from .parser import TgMessage
from .text import ngram_encode

DEFAULT_DB = CACHE_DIR / "tg_index.sqlite3"
_KEEP = object()  # mark_channel：保持原值

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tg_messages (
    channel    TEXT NOT NULL,
    msg_id     INTEGER NOT NULL,
    posted_at  TEXT,
    text       TEXT NOT NULL,
    links      TEXT NOT NULL,      -- JSON: [{"url":..,"pwd":..}]
    indexed_at REAL NOT NULL,
    tokens     TEXT,               -- FTS5 的 CJK bigram 编码（见 index/text.py）
    PRIMARY KEY (channel, msg_id)
);
CREATE INDEX IF NOT EXISTS idx_tg_channel ON tg_messages(channel, msg_id DESC);
CREATE TABLE IF NOT EXISTS tg_channels (
    channel      TEXT PRIMARY KEY,
    newest_id    INTEGER,
    oldest_id    INTEGER,
    msg_count    INTEGER NOT NULL DEFAULT 0,
    last_crawl   REAL,
    last_status  TEXT
);
CREATE TABLE IF NOT EXISTS tg_meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""

# FTS5：外部内容表（索引存 tokens，正文仍在 tg_messages），触发器增量同步。
# WHEN 守卫很重要：旧库回填 tokens 之前都是 NULL，删/改时用 NULL 去做 'delete'
# 会让 FTS5 报错。
_FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS tg_fts USING fts5(
    tokens,
    content='tg_messages',
    content_rowid='rowid',
    tokenize='unicode61'
);
CREATE TRIGGER IF NOT EXISTS tg_messages_ai AFTER INSERT ON tg_messages
WHEN new.tokens IS NOT NULL BEGIN
    INSERT INTO tg_fts(rowid, tokens) VALUES (new.rowid, new.tokens);
END;
CREATE TRIGGER IF NOT EXISTS tg_messages_ad AFTER DELETE ON tg_messages
WHEN old.tokens IS NOT NULL BEGIN
    INSERT INTO tg_fts(tg_fts, rowid, tokens) VALUES ('delete', old.rowid, old.tokens);
END;
CREATE TRIGGER IF NOT EXISTS tg_messages_au AFTER UPDATE ON tg_messages BEGIN
    INSERT INTO tg_fts(tg_fts, rowid, tokens)
        SELECT 'delete', old.rowid, old.tokens WHERE old.tokens IS NOT NULL;
    INSERT INTO tg_fts(rowid, tokens)
        SELECT new.rowid, new.tokens WHERE new.tokens IS NOT NULL;
END;
CREATE VIRTUAL TABLE IF NOT EXISTS tg_vocab USING fts5vocab('tg_fts','row');
"""


class TgIndex:
    """TG 消息的本地索引（SQLite）。"""

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path or DEFAULT_DB)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=15)
        # WAL：launchd 每小时深挖一轮、一次写几十万行，rollback journal 下写事务期间
        # Web 端的检索会被整段阻塞甚至报 database is locked。WAL 读写互不阻塞。
        try:
            self.conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.Error:
            pass  # 另一进程正持有写锁：下次打开再切
        self.conn.execute("PRAGMA synchronous=NORMAL")
        existed = (
            self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tg_messages'"
            ).fetchone()
            is not None
        )
        self.conn.executescript(_SCHEMA)
        cols = {row[1] for row in self.conn.execute("PRAGMA table_info(tg_messages)")}
        if "tokens" not in cols:  # 旧库迁移：补列，FTS 待 build_fts 回填
            self.conn.execute("ALTER TABLE tg_messages ADD COLUMN tokens TEXT")
        ch_cols = {row[1] for row in self.conn.execute("PRAGMA table_info(tg_channels)")}
        if "link_count" not in ch_cols:  # 深挖按产出率分配页数用
            self.conn.execute("ALTER TABLE tg_channels ADD COLUMN link_count INTEGER")
        if "exhausted" not in ch_cols:  # 已挖到频道第一条消息
            self.conn.execute(
                "ALTER TABLE tg_channels ADD COLUMN exhausted INTEGER NOT NULL DEFAULT 0"
            )
        # 抓最新时没追平已有位置留下的缺口：下一轮从 gap_hi 往前补到 gap_lo
        for col in ("gap_hi", "gap_lo"):
            if col not in ch_cols:
                self.conn.execute(f"ALTER TABLE tg_channels ADD COLUMN {col} INTEGER")
        if "empty_streak" not in ch_cols:  # 最新页连续为空的轮数（频道失效/无预览）
            self.conn.execute(
                "ALTER TABLE tg_channels ADD COLUMN empty_streak INTEGER NOT NULL DEFAULT 0"
            )
        self.conn.executescript(_FTS_SCHEMA)
        if not existed:
            # 全新索引：空集即完整，可以直接用 FTS（触发器会增量维护）
            self._set_meta("fts_built", "1")
        self.conn.commit()

    def _set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO tg_meta(key, value) VALUES (?, ?)", (key, str(value))
        )

    def fts_ready(self) -> bool:
        """FTS 索引是否是**完整**的（旧库未回填时为 False，检索回退 LIKE）。"""
        row = self.conn.execute("SELECT value FROM tg_meta WHERE key='fts_built'").fetchone()
        return bool(row and row[0] == "1")

    # ---- 写入 ----
    def upsert(self, messages: list[TgMessage]) -> int:
        """写入消息，返回**真正新增**的条数。"""
        return self.upsert_counted(messages)[0]

    def upsert_counted(self, messages: list[TgMessage]) -> tuple[int, int]:
        """写入消息，返回 (新增条数, 其中含链接的条数)。

        已有且内容没变的消息直接跳过：原来一律 INSERT OR REPLACE，重翻已索引的页面时
        每条都要删一次、重建一次 FTS 倒排，而且 rowcount 把"原样覆盖"也算成新增 ——
        日志连续几天显示每轮"新增 2.4 万条"，总数却只多了几条。
        """
        if not messages:
            return 0, 0
        existing: dict[tuple[str, int], tuple[str, str]] = {}
        by_channel: dict[str, list[int]] = {}
        for m in messages:
            by_channel.setdefault(m.channel, []).append(m.msg_id)
        for channel, ids in by_channel.items():
            for i in range(0, len(ids), 500):
                chunk = ids[i:i + 500]
                marks = ",".join("?" * len(chunk))
                for msg_id, text, links in self.conn.execute(
                    f"SELECT msg_id, text, links FROM tg_messages"
                    f" WHERE channel = ? AND msg_id IN ({marks})",
                    (channel, *chunk),
                ):
                    existing[(channel, msg_id)] = (text, links)

        now = time.time()
        rows = []
        new = new_links = 0
        written: set[tuple[str, int]] = set()
        for m in messages:
            key = (m.channel, m.msg_id)
            links = json.dumps(m.links, ensure_ascii=False)
            if key in written or existing.get(key) == (m.text, links):
                continue
            if key not in existing:
                new += 1
                new_links += 1 if m.links else 0
            written.add(key)
            # 无链接消息的正文检索用不到，但频道/站点反查（找 t.me/xxx 提及）靠它，照存；
            # 要省空间用 `pansearch index compact`（约 0.9 GB / 10 GB）。
            rows.append((
                m.channel,
                m.msg_id,
                m.posted_at,
                m.text,
                links,
                now,
                ngram_encode(m.text) if m.links else None,
            ))
        if rows:
            self.conn.executemany(
                "INSERT OR REPLACE INTO tg_messages"
                " (channel, msg_id, posted_at, text, links, indexed_at, tokens)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
            self.conn.commit()
        return new, new_links

    # ---- FTS5 索引构建 ----
    def build_fts(self, *, batch: int = 2000) -> dict:
        """回填 tokens 并重建 FTS5 索引（旧库一次性迁移）。

        先删触发器（避免 27 万行逐条触发），按 rowid 分批编码回填，最后
        `rebuild` 一次性建倒排索引，再恢复触发器。全程按 rowid 区间推进，
        不持有打开的读游标，避免边读边写。
        """
        cur = self.conn
        for trg in ("tg_messages_ai", "tg_messages_ad", "tg_messages_au"):
            cur.execute(f"DROP TRIGGER IF EXISTS {trg}")
        cur.commit()

        last, done = 0, 0
        while True:
            rows = cur.execute(
                "SELECT rowid, text FROM tg_messages"
                " WHERE rowid > ? AND links != '[]' ORDER BY rowid LIMIT ?",
                (last, batch),
            ).fetchall()
            if not rows:
                break
            cur.executemany(
                "UPDATE tg_messages SET tokens = ? WHERE rowid = ?",
                [(ngram_encode(t), r) for r, t in rows],
            )
            last = rows[-1][0]
            done += len(rows)
            cur.commit()

        cur.execute("INSERT INTO tg_fts(tg_fts) VALUES('rebuild')")
        cur.executescript(_FTS_SCHEMA)  # 恢复触发器
        cur.execute("CREATE VIRTUAL TABLE IF NOT EXISTS tg_vocab USING fts5vocab('tg_fts','row')")
        self._set_meta("fts_built", "1")
        cur.commit()
        _text.reset_cache()
        return {"fts_docs": done}

    def mark_channel(
        self,
        channel: str,
        newest: int | None,
        oldest: int | None,
        status: str = "ok",
        *,
        exhausted: bool | None = None,
        added: tuple[int, int] | None = None,
        gap: tuple[int, int] | None | object = _KEEP,
        empty: bool | None = None,
    ) -> None:
        """更新频道游标与统计。

        added=(新增条数, 其中含链接条数) 时增量更新计数。原来每次都对该频道全量
        COUNT + SUM(links != '[]')：后者要读正文所在的数据页，51 万条的大频道一次就是
        几百 MB 读盘，每小时 457 个频道各来一遍。旧库没有 link_count 时仍全量统计一次。
        gap：抓最新留下的缺口 (gap_hi, gap_lo)，None 表示已补齐，缺省保持原值。
        empty：最新页是否为空（True 累加连续空轮数，False 清零，None 不变）。
        """
        prev = self.conn.execute(
            "SELECT newest_id, oldest_id, exhausted, msg_count, link_count,"
            "       gap_hi, gap_lo, empty_streak"
            " FROM tg_channels WHERE channel = ?",
            (channel,),
        ).fetchone()
        if added is not None and prev is not None and prev[4] is not None:
            count, links = int(prev[3] or 0) + added[0], int(prev[4]) + added[1]
        else:
            count, links = self.conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(links != '[]'), 0) FROM tg_messages"
                " WHERE channel = ?",
                (channel,),
            ).fetchone()
        prev_newest = prev[0] if prev else None
        prev_oldest = prev[1] if prev else None
        done = bool(prev[2]) if prev and exhausted is None else bool(exhausted)
        gap_hi, gap_lo = (
            ((prev[5], prev[6]) if prev else (None, None))
            if gap is _KEEP
            else (gap or (None, None))
        )
        streak = int(prev[7] or 0) if prev else 0
        if empty is True:
            streak += 1
        elif empty is False:
            streak = 0

        merged_newest = max([v for v in (newest, prev_newest) if v is not None], default=None)
        merged_oldest = min([v for v in (oldest, prev_oldest) if v is not None], default=None)
        self.conn.execute(
            "INSERT OR REPLACE INTO tg_channels"
            " (channel, newest_id, oldest_id, msg_count, last_crawl, last_status,"
            "  link_count, exhausted, gap_hi, gap_lo, empty_streak)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                channel,
                merged_newest,
                merged_oldest,
                count,
                time.time(),
                status,
                links,
                1 if done else 0,
                gap_hi,
                gap_lo,
                streak,
            ),
        )
        self.conn.commit()

    def channel_state(self) -> dict[str, dict]:
        """{频道: tg_channels 整行}，供抓取调度用。"""
        cols = (
            "newest_id",
            "oldest_id",
            "msg_count",
            "link_count",
            "exhausted",
            "last_crawl",
            "gap_hi",
            "gap_lo",
            "empty_streak",
        )
        return {
            row[0]: dict(zip(cols, row[1:]))
            for row in self.conn.execute(f"SELECT channel, {', '.join(cols)} FROM tg_channels")
        }

    def oldest_id(self, channel: str) -> int | None:
        row = self.conn.execute(
            "SELECT oldest_id FROM tg_channels WHERE channel = ?", (channel,)
        ).fetchone()
        return row[0] if row and row[0] is not None else None

    def newest_id(self, channel: str) -> int | None:
        row = self.conn.execute(
            "SELECT newest_id FROM tg_channels WHERE channel = ?", (channel,)
        ).fetchone()
        return row[0] if row and row[0] is not None else None

    def channel_yield(self) -> dict[str, tuple[int, int | None, bool]]:
        """{频道: (已索引消息数, 含链接消息数, 是否已挖到底)}，读 tg_channels 的缓存值。

        link_count 为 None 表示旧库还没被新版 mark_channel 统计过（下一轮抓取后补齐）。
        """
        return {
            ch: (int(n or 0), links, bool(done))
            for ch, n, links, done in self.conn.execute(
                "SELECT channel, msg_count, link_count, exhausted FROM tg_channels"
            )
        }

    def compact(self, *, batch: int = 20000, vacuum: bool = False) -> dict:
        """清空无链接消息的正文（保留行作为翻页/统计的占位），可选 VACUUM 回收磁盘。

        代价：之后无法再从这些消息里反查 t.me/xxx 频道提及（频道扩容的主要候选来源）。
        实测可省约 0.9 GB（10 GB 库）。VACUUM 需要约等于库大小的临时磁盘空间、
        耗时数分钟，且期间独占数据库，所以默认不做。
        """
        last, cleared = 0, 0
        while True:
            row = self.conn.execute(
                "SELECT MAX(rowid) FROM (SELECT rowid FROM tg_messages WHERE rowid > ?"
                " ORDER BY rowid LIMIT ?)",
                (last, batch),
            ).fetchone()
            if not row or row[0] is None:
                break
            cur = self.conn.execute(
                "UPDATE tg_messages SET text = '' WHERE rowid > ? AND rowid <= ?"
                " AND links = '[]' AND text != ''",
                (last, row[0]),
            )
            cleared += max(0, cur.rowcount)
            self.conn.commit()
            last = row[0]
        if vacuum:
            self.conn.execute("VACUUM")
        return {"cleared": cleared, "vacuumed": vacuum}

    def normalize_channel_keys(self, known: list[str]) -> int:
        """把历史遗留的频道键（大小写/别名不一致）归并到配置里的标准名。

        修复过的问题：data-post 写 `Baidu_Netdisk`、配置写 `Baidu_netdisk`，
        结果消息存进了另一个键，频道表里该频道显示 0 条、深度统计失真。
        """
        canonical: dict[str, str] = {}
        for c in known:
            canonical.setdefault(c.lower(), c)  # 与 load_channels 一致：第一次出现的写法
        moved = 0
        rows = self.conn.execute("SELECT DISTINCT channel FROM tg_messages").fetchall()
        for (ch,) in rows:
            target = canonical.get(str(ch).lower())
            if target and target != ch:
                try:
                    self.conn.execute(
                        "UPDATE OR REPLACE tg_messages SET channel = ? WHERE channel = ?",
                        (target, ch),
                    )
                    moved += 1
                except sqlite3.Error:
                    continue
        for (ch,) in self.conn.execute("SELECT channel FROM tg_channels").fetchall():
            target = canonical.get(str(ch).lower())
            if target and target != ch:
                self._merge_channel_row(ch, target)
                moved += 1
        if moved:
            self.conn.commit()
        return moved

    def _merge_channel_row(self, src: str, target: str) -> None:
        """把频道表里 src 这一行并进 target：游标取并集，不能整行覆盖。

        原来用 UPDATE OR REPLACE，src 行直接顶掉 target 行 —— target 已经深挖到的
        oldest_id 被 src 的浅游标覆盖，下一轮又从头翻。计数置空，下次抓取时重新统计。
        """
        cols = "newest_id, oldest_id, exhausted, last_crawl, last_status, empty_streak"
        a = self.conn.execute(
            f"SELECT {cols} FROM tg_channels WHERE channel = ?", (src,)
        ).fetchone()
        b = self.conn.execute(
            f"SELECT {cols} FROM tg_channels WHERE channel = ?", (target,)
        ).fetchone()
        self.conn.execute("DELETE FROM tg_channels WHERE channel = ?", (src,))
        rows = [r for r in (a, b) if r]
        if not rows:
            return
        newest = max((r[0] for r in rows if r[0] is not None), default=None)
        oldest = min((r[1] for r in rows if r[1] is not None), default=None)
        # 挖到底与否看游标更深的那一行
        deepest = [r for r in rows if r[1] is not None and r[1] == oldest] or rows
        exhausted = max(int(r[2] or 0) for r in deepest)
        last = max(rows, key=lambda r: r[3] or 0)
        self.conn.execute(
            "INSERT OR REPLACE INTO tg_channels"
            " (channel, newest_id, oldest_id, msg_count, last_crawl, last_status,"
            "  link_count, exhausted, gap_hi, gap_lo, empty_streak)"
            " VALUES (?, ?, ?, 0, ?, ?, NULL, ?, NULL, NULL, ?)",
            (
                target,
                newest,
                oldest,
                last[3],
                last[4],
                exhausted,
                min(int(r[5] or 0) for r in rows),
            ),
        )

    # ---- 查询 ----
    def is_empty(self) -> bool:
        return self.conn.execute("SELECT 1 FROM tg_messages LIMIT 1").fetchone() is None

    def search(self, kw: str, limit: int = 500) -> list[dict]:
        """按关键词检索本地索引。

        有完整 FTS5 索引时走 **BM25**（CJK bigram 倒排，毫秒级、真 IDF 排序）；
        没有（旧库尚未 build_fts）就回退 `LIKE '%词%'`。两条路径都保证：
        只取含资源链接的消息、主题词命中优先、命中词数多的优先。
        """
        terms = query_terms(kw)[:6]
        if not any(terms):
            return []
        subjects = list(query_info(kw).required) or terms
        if self.fts_ready():
            rows = self._search_fts(terms, subjects, limit)
            if rows is not None:
                return rows
        return self._search_like(terms, subjects, limit)

    def _search_fts(self, terms: list[str], subjects: list[str], limit: int) -> list[dict] | None:
        return _search.search_fts(self.conn, terms, subjects, limit)

    def _search_like(self, terms: list[str], subjects: list[str], limit: int) -> list[dict]:
        return _search.search_like(self.conn, terms, subjects, limit)

    def stats(self) -> dict:
        total = self.conn.execute("SELECT COUNT(*) FROM tg_messages").fetchone()[0]
        with_links = self.conn.execute(
            "SELECT COUNT(*) FROM tg_messages WHERE links != '[]'"
        ).fetchone()[0]
        # 以 tg_messages 为准实时统计，避免 tg_channels.msg_count 变脏
        channels = self.conn.execute(
            "SELECT COUNT(DISTINCT channel) FROM tg_messages"
        ).fetchone()[0]
        last = self.conn.execute("SELECT MAX(last_crawl) FROM tg_channels").fetchone()[0]
        return {
            "messages": total,
            "messages_with_links": with_links,
            "channels_indexed": channels,
            "db": str(self.path),
            "last_crawl": last,
        }

    def channel_rows(self) -> list[tuple]:
        """频道明细。消息数实时从 tg_messages 统计，不信 tg_channels 里的缓存值。"""
        return self.conn.execute(
            "SELECT c.channel,"
            "       (SELECT COUNT(*) FROM tg_messages m WHERE m.channel = c.channel),"
            "       c.newest_id, c.oldest_id, c.last_status"
            " FROM tg_channels c"
            " ORDER BY 2 DESC"
        ).fetchall()

    def close(self) -> None:
        self.conn.close()


__all__ = ["DEFAULT_DB", "TgIndex", "_KEEP"]
