"""Telegram 消息的本地 SQLite 索引（表结构、迁移、写入、FTS5 构建、频道游标与检索）。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from pathlib import Path

from ..core.config import CACHE_DIR, tg_index_db_path
from ..core.logging import get_logger
from ..parsing.extract import extract_from_text
from ..parsing.query import query_info, query_terms
from . import search as _search
from . import text as _text
from .parser import TgMessage
from .text import ngram_encode

logger = get_logger(__name__)

DEFAULT_DB = CACHE_DIR / "tg_index.sqlite3"
_INITIAL_DEFAULT_DB = DEFAULT_DB
_KEEP = object()  # mark_channel：保持原值

# SQLite 性能 PRAGMA：16MB 私有页缓存 + 2GB 内存映射 I/O（依赖 OS 统一页缓存，避免 128MB×N 进程 RSS 膨胀）
_SQLITE_CACHE_KB = 16384
_SQLITE_MMAP_BYTES = 2 * 1024 * 1024 * 1024


def _apply_pragmas(
    conn: sqlite3.Connection,
    *,
    read_only: bool,
    busy_timeout_ms: int,
    db_path: Path,
) -> None:
    conn.execute(f"PRAGMA busy_timeout={busy_timeout_ms}")
    stmts = [
        f"PRAGMA cache_size=-{_SQLITE_CACHE_KB}",
        f"PRAGMA mmap_size={_SQLITE_MMAP_BYTES}",
        "PRAGMA temp_store=MEMORY",
    ]
    if read_only:
        stmts.append("PRAGMA query_only=ON")
    for stmt in stmts:
        try:
            conn.execute(stmt)
        except sqlite3.Error:
            pass
    if not read_only:
        # 必须开启 recursive_triggers，确保任何 REPLACE 隐式删除都触发 tg_messages_ad，
        # 避免 tg_fts 长期累积数百万幽灵文档。
        try:
            conn.execute("PRAGMA recursive_triggers=ON")
        except sqlite3.Error:
            pass
        # WAL：launchd 每小时深挖一轮、一次写几十万行，rollback journal 下写事务期间
        # Web 端的检索会被整段阻塞甚至报 database is locked。WAL 读写互不阻塞。
        try:
            conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.Error as exc:
            logger.warning("TG 索引开启 WAL 失败（path=%s）：%s", db_path, exc)
        conn.execute("PRAGMA synchronous=NORMAL")


def _default_db() -> Path:
    if DEFAULT_DB != _INITIAL_DEFAULT_DB:
        return Path(DEFAULT_DB)
    return tg_index_db_path()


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
CREATE TRIGGER IF NOT EXISTS tg_messages_au AFTER UPDATE OF tokens ON tg_messages BEGIN
    INSERT INTO tg_fts(tg_fts, rowid, tokens)
        SELECT 'delete', old.rowid, old.tokens WHERE old.tokens IS NOT NULL;
    INSERT INTO tg_fts(rowid, tokens)
        SELECT new.rowid, new.tokens WHERE new.tokens IS NOT NULL;
END;
CREATE VIRTUAL TABLE IF NOT EXISTS tg_vocab USING fts5vocab('tg_fts','row');
"""


class TgIndex:
    """TG 消息的本地索引（SQLite）。"""

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        read_only: bool = False,
        busy_timeout_ms: int = 15000,
    ):
        self.path = Path(path) if path is not None else _default_db()
        self.read_only = bool(read_only)
        self.busy_timeout_ms = max(0, int(busy_timeout_ms))
        if self.read_only:
            if not self.path.exists():
                raise FileNotFoundError(self.path)
            uri = f"{self.path.resolve().as_uri()}?mode=ro"
            self.conn = sqlite3.connect(
                uri, uri=True, check_same_thread=False, timeout=self.busy_timeout_ms / 1000
            )
            _apply_pragmas(
                self.conn,
                read_only=True,
                busy_timeout_ms=self.busy_timeout_ms,
                db_path=self.path,
            )
            return

        self.path.parent.mkdir(parents=True, exist_ok=True)
        is_new_file = not self.path.exists() or self.path.stat().st_size == 0
        self.conn = sqlite3.connect(
            str(self.path), check_same_thread=False, timeout=self.busy_timeout_ms / 1000
        )
        if is_new_file:
            # 必须在 WAL 初始化写入第 1 页前开启增量回收，否则 SQLite 会静默忽略
            try:
                self.conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
            except sqlite3.Error:
                pass
        _apply_pragmas(
            self.conn,
            read_only=False,
            busy_timeout_ms=self.busy_timeout_ms,
            db_path=self.path,
        )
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

    def __enter__(self) -> TgIndex:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def interrupt(self) -> None:
        """中止当前连接上正在执行的 SQL（供超时/取消路径及时释放工作线程）。"""
        try:
            self.conn.interrupt()
        except sqlite3.Error:
            pass

    def _get_meta(self, key: str) -> str | None:
        try:
            row = self.conn.execute("SELECT value FROM tg_meta WHERE key = ?", (key,)).fetchone()
        except sqlite3.OperationalError:
            return None
        return str(row[0]) if row and row[0] is not None else None

    def _set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO tg_meta(key, value) VALUES (?, ?)", (key, str(value))
        )

    def fts_ready(self) -> bool:
        """FTS 索引是否是**完整**的（旧库未回填时为 False，检索回退 LIKE）。"""
        return self._get_meta("fts_built") == "1"

    # ---- 写入 ----
    def upsert(self, messages: list[TgMessage]) -> int:
        """写入消息，返回**真正新增**的条数。"""
        return self.upsert_counted(messages)[0]

    def upsert_counted(self, messages: list[TgMessage]) -> tuple[int, int]:
        """写入消息，返回 (新增条数, 含链接消息净增量 delta_links)。

        已有且内容没变的消息直接跳过；已有消息被编辑导致链接有无变化时，精确反映
        delta_links（+1 / -1），避免 tg_channels.link_count 长期漂移。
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
        new = delta_links = 0
        written: set[tuple[str, int]] = set()
        for m in messages:
            key = (m.channel, m.msg_id)
            links = json.dumps(m.links, ensure_ascii=False)
            if key in written or existing.get(key) == (m.text, links):
                continue
            has_links = bool(m.links)
            if key not in existing:
                new += 1
                delta_links += 1 if has_links else 0
            else:
                old_links = existing[key][1]
                had_links = bool(old_links) and old_links != "[]"
                if has_links != had_links:
                    delta_links += 1 if has_links else -1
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
            # 用 ON CONFLICT DO UPDATE 原地更新，保持 rowid 不变并正确触发 tg_messages_au，
            # 彻底根除 INSERT OR REPLACE 导致的 FTS5 幽灵文档膨胀。
            self.conn.executemany(
                "INSERT INTO tg_messages"
                " (channel, msg_id, posted_at, text, links, indexed_at, tokens)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(channel, msg_id) DO UPDATE SET"
                "   posted_at = excluded.posted_at,"
                "   text = excluded.text,"
                "   links = excluded.links,"
                "   indexed_at = excluded.indexed_at,"
                "   tokens = excluded.tokens",
                rows,
            )
            self.conn.commit()
        return new, delta_links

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
        cur.execute("INSERT INTO tg_fts(tg_fts) VALUES('optimize')")
        cur.executescript(_FTS_SCHEMA)  # 恢复触发器
        cur.execute("CREATE VIRTUAL TABLE IF NOT EXISTS tg_vocab USING fts5vocab('tg_fts','row')")
        self._set_meta("fts_built", "1")
        cur.commit()
        _text.reset_cache()
        return {"fts_docs": done}

    def fts_health(self) -> dict:
        """检查 FTS5 倒排索引的幽灵文档膨胀与分片碎片情况（毫秒级）。"""
        fts_docs = 0
        segments = 0
        try:
            row = self.conn.execute("SELECT COUNT(*) FROM tg_fts_docsize").fetchone()
            fts_docs = int(row[0] or 0) if row else 0
        except sqlite3.Error:
            fts_docs = 0
        try:
            row = self.conn.execute("SELECT COUNT(DISTINCT segid) FROM tg_fts_idx").fetchone()
            segments = int(row[0] or 0) if row else 0
        except sqlite3.Error:
            segments = 0
        info = self.stats(fast=True)
        total_docs = int(info.get("messages") or 0)
        link_docs = int(info.get("messages_with_links") or 0)
        # FTS5 external-content rebuild 会为 tg_messages 每行写入一条 docsize 槽位，
        # 因此真正多余的幽灵文档数是 fts_docs 超出 tg_messages 总行数的部分。
        orphan_docs = max(0, fts_docs - total_docs)
        orphan_ratio = round(orphan_docs / fts_docs, 4) if fts_docs > 0 else 0.0
        return {
            "fts_docs": fts_docs,
            "total_docs": total_docs,
            "link_docs": link_docs,
            "orphan_docs": orphan_docs,
            "orphan_ratio": orphan_ratio,
            "segments": segments,
        }

    def optimize_fts(self, *, rebuild: bool | None = None) -> dict:
        """清理 FTS5 幽灵文档并合并分片，直接利用 tg_messages.tokens（纯 SQLite C 层重建）。"""
        before = self.fts_health()
        need_rebuild = (
            bool(rebuild)
            if rebuild is not None
            else (before["orphan_docs"] > 1000 and before["orphan_ratio"] >= 0.10)
        )
        t0 = time.perf_counter()
        if need_rebuild:
            self.conn.execute("INSERT INTO tg_fts(tg_fts) VALUES('rebuild')")
        self.conn.execute("INSERT INTO tg_fts(tg_fts) VALUES('optimize')")
        self._set_meta("fts_built", "1")
        self.conn.commit()
        _text.reset_cache()
        after = self.fts_health()
        return {
            "rebuilt": need_rebuild,
            "seconds": round(time.perf_counter() - t0, 2),
            "before": before,
            "after": after,
        }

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

        added=(新增条数, 含链接条数净增量) 时增量更新计数，避免每轮对大频道全表扫描。
        """
        prev = self.conn.execute(
            "SELECT newest_id, oldest_id, exhausted, msg_count, link_count,"
            "       gap_hi, gap_lo, empty_streak"
            " FROM tg_channels WHERE channel = ?",
            (channel,),
        ).fetchone()
        if added is not None and prev is not None and prev[4] is not None:
            count = max(0, int(prev[3] or 0) + added[0])
            links = max(0, int(prev[4]) + added[1])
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
        """{频道: (已索引消息数, 含链接消息数, 是否已挖到底)}，读 tg_channels 的缓存值。"""
        return {
            ch: (int(n or 0), links, bool(done))
            for ch, n, links, done in self.conn.execute(
                "SELECT channel, msg_count, link_count, exhausted FROM tg_channels"
            )
        }

    def compact(self, *, batch: int = 20000, vacuum: bool = False) -> dict:
        """清空无链接消息的正文（保留行作为翻页/统计的占位），清理冗余索引并可选 VACUUM 回收磁盘。"""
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
        # PRIMARY KEY (channel, msg_id) 已完整覆盖 (channel, msg_id DESC) 倒序扫描与计数，
        # 删除旧库残留的重复 idx_tg_channel 索引可释放整棵千万级 B-tree 空间。
        dropped_redundant_index = False
        try:
            has_redundant = self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_tg_channel'"
            ).fetchone()
            if has_redundant is not None:
                self.conn.execute("DROP INDEX IF EXISTS idx_tg_channel")
                self.conn.commit()
                dropped_redundant_index = True
        except sqlite3.Error:
            pass
        if vacuum:
            self.conn.execute("VACUUM")
            try:
                self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
        else:
            try:
                av = self.conn.execute("PRAGMA auto_vacuum").fetchone()
                if av and int(av[0]) == 2:
                    self.conn.execute("PRAGMA incremental_vacuum(4096)")
            except sqlite3.Error:
                pass
        return {
            "cleared": cleared,
            "vacuumed": vacuum,
            "dropped_redundant_index": dropped_redundant_index,
        }

    def backfill_links(
        self,
        *,
        needles: tuple[str, ...] = (
            "kdocs.cn",
            "docs.qq.com",
            "drive.google.com",
            "1drv.ms",
            "onedrive.live.com",
            "mega.nz",
            "mega.co.nz",
            "ed2k://",
            "lanzou",
            "woozooo.com",
            "ctfile.",
            "545c.com",
            "72k.us",
            "guangyapan.com",
            "yun.139.com",
            "caiyun.139.com",
            "123pan.cn",
            "123592.com",
            "115vod.com",
        ),
        batch: int = 50000,
    ) -> dict:
        """按最新链接识别规则增量回填历史消息的 `links` 字段，不触发 FTS5 重建。"""
        t0 = time.monotonic()
        # 升级旧库触发器，确保仅更新 links 时不触发昂贵的 FTS5 删写
        if self.fts_ready():
            self.conn.executescript(
                "DROP TRIGGER IF EXISTS tg_messages_au;"
                "CREATE TRIGGER tg_messages_au AFTER UPDATE OF tokens ON tg_messages BEGIN"
                " INSERT INTO tg_fts(tg_fts, rowid, tokens)"
                "   SELECT 'delete', old.rowid, old.tokens WHERE old.tokens IS NOT NULL;"
                " INSERT INTO tg_fts(rowid, tokens)"
                "   SELECT new.rowid, new.tokens WHERE new.tokens IS NOT NULL;"
                "END;"
            )
            self.conn.commit()

        lower_needles = tuple(n.lower() for n in needles)
        scanned = 0
        updated = 0
        activated = 0  # 从 links='[]' 激活为含链接的消息数
        added_links = 0
        channel_deltas: dict[str, int] = {}
        last = 0
        while True:
            rows = self.conn.execute(
                "SELECT rowid, channel, text, links, tokens FROM tg_messages"
                " WHERE rowid > ? ORDER BY rowid LIMIT ?",
                (last, batch),
            ).fetchall()
            if not rows:
                break
            last = rows[-1][0]
            updates_links_only: list[tuple[str, int]] = []
            updates_with_tokens: list[tuple[str, str, int]] = []
            tokens_only: list[tuple[str, int]] = []
            for rowid, channel, text, raw_links, raw_tokens in rows:
                scanned += 1
                if not text:
                    continue
                low = text.lower()
                if not any(n in low for n in lower_needles):
                    # 若某条已含链接的消息因早期回填漏填 tokens，也一并补齐进 FTS5
                    if raw_tokens is None and raw_links and raw_links != "[]":
                        tokens_only.append((ngram_encode(text), rowid))
                    continue
                hits = extract_from_text(text, source=f"tg:{channel}", kind="tg")
                if not hits:
                    if raw_tokens is None and raw_links and raw_links != "[]":
                        tokens_only.append((ngram_encode(text), rowid))
                    continue
                try:
                    existing = json.loads(raw_links) if raw_links and raw_links != "[]" else []
                except ValueError:
                    existing = []
                if not isinstance(existing, list):
                    existing = []
                seen_urls = {
                    str(item.get("url") or "")
                    for item in existing
                    if isinstance(item, dict) and item.get("url")
                }
                fresh = [
                    {"url": h.url, "pwd": h.pwd}
                    for h in hits
                    if h.url and h.url not in seen_urls
                ]
                if not fresh:
                    if raw_tokens is None and existing:
                        tokens_only.append((ngram_encode(text), rowid))
                    continue
                was_empty = not existing
                merged = existing + fresh
                merged_json = json.dumps(merged, ensure_ascii=False)
                if raw_tokens is None:
                    updates_with_tokens.append((merged_json, ngram_encode(text), rowid))
                else:
                    updates_links_only.append((merged_json, rowid))
                updated += 1
                added_links += len(fresh)
                if was_empty:
                    activated += 1
                    channel_deltas[channel] = channel_deltas.get(channel, 0) + 1
            if updates_links_only:
                self.conn.executemany(
                    "UPDATE tg_messages SET links = ? WHERE rowid = ?", updates_links_only
                )
            if updates_with_tokens:
                self.conn.executemany(
                    "UPDATE tg_messages SET links = ?, tokens = ? WHERE rowid = ?",
                    updates_with_tokens,
                )
            if tokens_only:
                self.conn.executemany(
                    "UPDATE tg_messages SET tokens = ? WHERE rowid = ?", tokens_only
                )
            if updates_links_only or updates_with_tokens or tokens_only:
                self.conn.commit()

        if channel_deltas:
            for ch, delta in channel_deltas.items():
                self.conn.execute(
                    "UPDATE tg_channels SET link_count = COALESCE(link_count, 0) + ?"
                    " WHERE channel = ?",
                    (delta, ch),
                )
            self.conn.commit()
        return {
            "scanned": scanned,
            "updated": updated,
            "activated": activated,
            "added_links": added_links,
            "seconds": round(time.monotonic() - t0, 2),
        }

    def normalize_channel_keys(self, known: list[str], *, force: bool = False) -> int:
        """把历史遗留的频道键（大小写/别名不一致）归并到配置里的标准名。

        先用 O(channels) 的 `tg_channels` 检查 + `tg_meta` 的清单摘要守卫，清单未变且
        `tg_channels` 无大小写漂移时直接返回 0，避免每轮抓取都扫描 570 万行 `tg_messages`。
        """
        canonical: dict[str, str] = {}
        for c in known:
            canonical.setdefault(c.lower(), c)  # 与 load_channels 一致：第一次出现的写法
        digest = hashlib.sha256(
            "\n".join(f"{k}={v}" for k, v in sorted(canonical.items())).encode("utf-8")
        ).hexdigest()[:16]

        ch_rows = [
            str(ch) for (ch,) in self.conn.execute("SELECT channel FROM tg_channels").fetchall()
        ]
        mismatched_channels = [
            ch for ch in ch_rows if (target := canonical.get(ch.lower())) and target != ch
        ]
        if not force and not mismatched_channels and self._get_meta("channel_keys_hash") == digest:
            return 0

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
                except sqlite3.Error as exc:
                    logger.warning("归并 tg_messages 频道键失败 %s -> %s：%s", ch, target, exc)
                    continue
        for ch in mismatched_channels:
            target = canonical[ch.lower()]
            self._merge_channel_row(ch, target)
            moved += 1
        self._set_meta("channel_keys_hash", digest)
        self.conn.commit()
        return moved

    def _merge_channel_row(self, src: str, target: str) -> None:
        """把频道表里 src 这一行并进 target：游标取并集，不能整行覆盖。"""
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
        try:
            return self.conn.execute("SELECT 1 FROM tg_messages LIMIT 1").fetchone() is None
        except sqlite3.OperationalError:
            return True

    def search(self, kw: str, limit: int = 500) -> list[dict]:
        """按关键词检索本地索引。

        有完整 FTS5 索引时走 **BM25**（CJK bigram 倒排，毫秒级、真 IDF 排序）；
        仅在旧库尚未 `build_fts`（`not fts_ready()`）时才回退 `LIKE`，锁冲突/中断等
        运行期错误绝不触发全表 LIKE 扫描。
        """
        terms = query_terms(kw)[:6]
        if not any(terms):
            return []
        subjects = list(query_info(kw).required) or terms
        if self.fts_ready():
            rows = self._search_fts(terms, subjects, limit)
            return rows if rows is not None else []
        return self._search_like(terms, subjects, limit)

    def _search_fts(self, terms: list[str], subjects: list[str], limit: int) -> list[dict] | None:
        return _search.search_fts(self.conn, terms, subjects, limit, db_path=self.path)

    def _search_like(self, terms: list[str], subjects: list[str], limit: int) -> list[dict]:
        return _search.search_like(self.conn, terms, subjects, limit)

    def message_count(self) -> int:
        """快速返回消息总数：优先走 O(channels) 聚合，无缓存统计时回退覆盖索引计数。"""
        row = self.conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(msg_count), 0) FROM tg_channels"
        ).fetchone()
        if row and row[0] > 0 and row[1] > 0:
            return int(row[1])
        return int(self.conn.execute("SELECT COUNT(*) FROM tg_messages").fetchone()[0])

    def stats(self, *, fast: bool = False) -> dict:
        """汇总索引覆盖统计。

        `fast=True` 时走 O(channels) 的 `tg_channels` 聚合（毫秒级，避免对 15GB
        `tg_messages` 做全表扫描）；若 `tg_channels` 尚未填充完整计数则自动回退精确查询。
        """
        if fast:
            row = self.conn.execute(
                "SELECT COALESCE(SUM(msg_count), 0),"
                "       COALESCE(SUM(link_count), 0),"
                "       COUNT(CASE WHEN msg_count > 0 THEN 1 END),"
                "       MAX(last_crawl),"
                "       COUNT(*),"
                "       COALESCE(SUM(CASE WHEN link_count IS NULL AND msg_count > 0 THEN 1 ELSE 0 END), 0)"
                " FROM tg_channels"
            ).fetchone()
            if row and row[4] > 0 and row[5] == 0:
                return {
                    "messages": int(row[0] or 0),
                    "messages_with_links": int(row[1] or 0),
                    "channels_indexed": int(row[2] or 0),
                    "db": str(self.path),
                    "last_crawl": row[3],
                }
            if row and row[4] == 0 and self.is_empty():
                return {
                    "messages": 0,
                    "messages_with_links": 0,
                    "channels_indexed": 0,
                    "db": str(self.path),
                    "last_crawl": None,
                }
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

    def recent_channel_rows(
        self, channels: list[str] | None = None, *, per_channel: int = 25, max_channels: int = 20
    ) -> list[list[dict]]:
        """按高产出频道的 (channel, msg_id) 主键索引倒序取最新含链消息（复用当前连接，零全表扫描）。"""
        targets = list(channels) if channels is not None else []
        if not targets:
            targets = [
                str(ch)
                for (ch,) in self.conn.execute(
                    "SELECT DISTINCT channel FROM tg_messages LIMIT ?",
                    (max(1, int(max_channels)),),
                ).fetchall()
            ]
        out: list[list[dict]] = []
        lim = max(1, int(per_channel))
        for ch in targets:
            rows: list[dict] = []
            for channel, msg_id, posted_at, text, links_raw in self.conn.execute(
                "SELECT channel, msg_id, posted_at, text, links FROM tg_messages"
                " WHERE channel = ? AND links != '[]'"
                " ORDER BY msg_id DESC LIMIT ?",
                (ch, lim),
            ).fetchall():
                try:
                    links = json.loads(links_raw) if links_raw else []
                except ValueError:
                    links = []
                if links:
                    rows.append({
                        "channel": channel,
                        "msg_id": msg_id,
                        "posted_at": posted_at,
                        "text": text,
                        "links": links,
                    })
            if rows:
                out.append(rows)
        return out

    def close(self) -> None:
        self.conn.close()


# ---- 只读连接池（复用 16MB 页缓存与 2GB mmap，按 (path, dev, ino) 隔离防测试串库）----
_RO_POOL_LOCK = threading.Lock()
_RO_POOL: dict[tuple[str, int, int], list[TgIndex]] = {}
_RO_POOL_MAX_PER_DB = 2
_RO_POOL_MAX_DBS = 4


def _db_identity(path: Path) -> tuple[str, int, int]:
    st = path.stat()
    return (str(path.resolve()), int(st.st_dev), int(st.st_ino))


def acquire_readonly(path: str | Path | None = None) -> tuple[TgIndex, tuple[str, int, int]]:
    """借出一条预热好的只读 TgIndex 连接（调用方用完须归还给 release_readonly）。"""
    target = Path(path) if path is not None else _default_db()
    if not target.exists():
        raise FileNotFoundError(target)
    ident = _db_identity(target)
    with _RO_POOL_LOCK:
        bucket = _RO_POOL.get(ident)
        if bucket:
            return bucket.pop(), ident
    return TgIndex(target, read_only=True), ident


def release_readonly(index: TgIndex, ident: tuple[str, int, int], *, discard: bool = False) -> None:
    """归还只读 TgIndex 连接；发生异常/中断或文件已替换时直接关闭。"""
    if discard:
        index.close()
        return
    try:
        current = _db_identity(index.path)
    except OSError:
        index.close()
        return
    if current != ident:
        index.close()
        return
    with _RO_POOL_LOCK:
        if ident not in _RO_POOL and len(_RO_POOL) >= _RO_POOL_MAX_DBS:
            oldest_key = next(iter(_RO_POOL))
            for stale in _RO_POOL.pop(oldest_key, ()):
                stale.close()
        bucket = _RO_POOL.setdefault(ident, [])
        if len(bucket) < _RO_POOL_MAX_PER_DB:
            bucket.append(index)
            return
    index.close()


def close_readonly_pool() -> None:
    """关闭并清空全部缓存的只读连接（测试/重建索引前可调用）。"""
    with _RO_POOL_LOCK:
        items = list(_RO_POOL.values())
        _RO_POOL.clear()
    for bucket in items:
        for idx in bucket:
            try:
                idx.close()
            except sqlite3.Error:
                pass


__all__ = [
    "DEFAULT_DB",
    "TgIndex",
    "acquire_readonly",
    "close_readonly_pool",
    "release_readonly",
]
