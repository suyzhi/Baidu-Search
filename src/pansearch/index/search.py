"""TG 本地索引的 FTS5 分层召回与 LIKE 回退检索。"""

from __future__ import annotations

import json
import re
import sqlite3
import time
import unicodedata
from pathlib import Path

from ..core.logging import get_logger
from ..parsing.query import (
    matching_text,
    normalize_text,
    strip_url_noise,
    term_present,
    term_present_norm,
)
from .text import match_phrase, ngram_tokens, token_df, total_fts_docs

logger = get_logger(__name__)

_PURE_CJK = re.compile(r"[㐀-鿿]+")
# 仅匹配可能经 NFKC 折叠为 ASCII 字母/数字/#/+ 的全角字符，绝不误伤中文标点（：（））
_FULLWIDTH_ASCII_RE = re.compile(r"[\uff10-\uff19\uff21-\uff3a\uff41-\uff5a\uff03\uff0b]")

# 候选数 / 词频阈值：
# SQLite FTS5 的 bm25() 会遍历每个查询词的完整倒排表来计算 IDF；
# 当库较大且查询含高频词（4k / hdr / 教程 / c，DF > BM25_MAX_TERM_DF）时，
# 即使最终只有几十条交集命中，bm25() 仍需扫描上百万倒排项耗时 100~200ms。
# 此时跳过 bm25 改走子查询 ORDER BY rowid DESC，由 Python 层按标题相关性重排，快 20~100 倍。
RANK_MAX_CANDIDATES = 8000
BM25_MAX_TERM_DF = 8000
SMALL_DB_DOCS = 50000
# 需要逐条复核的层最多检查多少条候选（「C#」的候选是所有含字母 c 的消息）
SCAN_CAP = 30000
RECHECK_BUDGET_SECONDS = 1.5
# 多主题词查询在 AND 层已命中足够多精确结果时，跳过昂贵且高噪的 OR 补足层
OR_FALLBACK_THRESHOLD = 5


def _sql_symbol_filters(check: list[str], need_all: bool) -> tuple[str, tuple]:
    """针对含 # / + 的短符号词（如 C# / C++ / F#），把粗筛下推到 SQLite C 层 instr()，
    避免把上万条仅含字母 c 的大正文行解码拷贝进 Python。"""
    if not need_all or not check:
        return "", ()
    clauses: list[str] = []
    params: list[str] = []
    for t in check:
        if not t.isascii() or len(t) > 4:
            continue
        if "#" in t:
            clauses.append("(instr(m.text, ?) > 0 OR instr(m.text, ?) > 0 OR instr(m.text, '＃') > 0)")
            params.extend((t.upper(), t.lower()))
        elif "+" in t:
            clauses.append("(instr(m.text, ?) > 0 OR instr(m.text, ?) > 0 OR instr(m.text, '＋') > 0)")
            params.extend((t.upper(), t.lower()))
    if not clauses:
        return "", ()
    return " WHERE " + " AND ".join(clauses), tuple(params)


def recheck(text: str, terms: list[str], need_all: bool) -> bool:
    """按 term_present 语义复核；先做廉价的微秒级子串/符号预筛，排除 99%+ 候选。

    避免在 3000 字正文上对每条候选无脑调用 unicodedata.normalize("NFKC") 与繁简转换。
    """
    low_ascii: str | None = None
    folded: str | None = None
    has_fw: bool | None = None
    results: list[bool | None] = []
    for t in terms:
        if t.isascii():
            # 符号词（C# / C++ / F#）：原文连 '#' / '+'（含全角）都没有就不可能命中
            if "#" in t and "#" not in text and "＃" not in text:
                results.append(False)
                if need_all:
                    return False
                continue
            if "+" in t and "+" not in text and "＋" not in text:
                results.append(False)
                if need_all:
                    return False
                continue
            if low_ascii is None:
                low_ascii = strip_url_noise(text.lower())
            if t not in low_ascii:
                if has_fw is None:
                    has_fw = bool(_FULLWIDTH_ASCII_RE.search(text))
                if not has_fw:
                    results.append(False)
                    if need_all:
                        return False
                    continue
                if folded is None:
                    folded = unicodedata.normalize("NFKC", text).casefold()
                if t not in folded:
                    results.append(False)
                    if need_all:
                        return False
                    continue
        results.append(None)  # 待精确复核
    low = None
    for t, pre in zip(terms, results):
        if pre is False:
            continue
        if low is None:
            low = matching_text(text)
        if term_present_norm(low, normalize_text(t)):
            if not need_all:
                return True
        elif need_all:
            return False
    return need_all


def _fetch_messages_by_rowids(
    conn: sqlite3.Connection, rowids: list[int]
) -> dict[int, tuple]:
    """按升序 rowid 批量顺序回表，避免随机逆序跳页与重复读取跨层已见行。"""
    if not rowids:
        return {}
    sorted_ids = sorted(rowids)
    by_id: dict[int, tuple] = {}
    for i in range(0, len(sorted_ids), 500):
        chunk = sorted_ids[i : i + 500]
        marks = ",".join("?" * len(chunk))
        for row in conn.execute(
            "SELECT rowid, channel, msg_id, posted_at, text, links FROM tg_messages"
            f" WHERE rowid IN ({marks})",
            chunk,
        ):
            by_id[row[0]] = row
    return by_id


# 仅当最小词频不超过此阈值时，FTS5 正向全扫 rowid 并在 Python 取最新 N 条（比 ORDER BY rowid DESC 快 3~7 倍）
_FWD_ROWID_MAX_DF = 2500


def _tier_df_bounds(
    conn: sqlite3.Connection,
    tier_tokens: list[str],
    is_or: bool,
    db_path: str | Path | None,
) -> tuple[int, int, int]:
    """用缓存的 tg_vocab O(1) 估算该层 (min_df, second_min_df, max_df)，省去昂贵的 SELECT COUNT(*) 双查询。"""
    if not tier_tokens:
        return 0, 0, 0
    dfs: list[int] = []
    for tok in tier_tokens:
        df = token_df(conn, tok, db_path)
        if df is not None:
            dfs.append(df)
    if not dfs:
        return 0, 0, 0
    if is_or:
        return sum(dfs), max(dfs), max(dfs)
    dfs.sort()
    second = dfs[1] if len(dfs) >= 2 else dfs[0]
    return dfs[0], second, dfs[-1]


def search_fts(
    conn: sqlite3.Connection,
    terms: list[str],
    subjects: list[str],
    limit: int,
    *,
    db_path: str | Path | None = None,
) -> list[dict] | None:
    """分层召回（零双查询 + 词频感知快路径 + 子查询先行 JOIN）。

    层级（前一层不够 limit 才往下走，已取到的消息不重复）：
      1. 全部查询词都出现（主题词 + 画质/格式等限定词）
      2. 全部主题词都出现
      3. 任一主题词出现（仅多主题词且前两层结果稀缺时触发）
    """
    phrases: list[str] = []
    phrase_tokens: list[list[str]] = []
    to_recheck: list[str] = []
    for t in subjects:
        toks = ngram_tokens(t)
        phrase = match_phrase(t)
        if phrase is None:
            solid = [x for x in toks if len(x) > 1 or x.isascii()]
            if solid:
                phrase = "(" + " AND ".join(f'"{x}"' for x in solid) + ")"
                used_toks = solid
            elif toks:
                phrase = "(" + " AND ".join(f'"{x}"*' for x in toks) + ")"
                used_toks = []
            else:
                return None
        else:
            used_toks = toks
            if re.fullmatch(r"[a-z]{4,}", t):
                # 索引把 Serum2 当整词；前缀召回后按词边界剔除 serumology。
                phrase += "*"
                used_toks = []  # 前缀展开的 DF 可能远大于精确 token，保守视为高频
        if not (_PURE_CJK.fullmatch(t) and len(t) > 1):
            to_recheck.append(t)
        phrases.append(phrase)
        phrase_tokens.append(used_toks)
    if not phrases:
        return None

    extra_phrases: list[str] = []
    extra_tokens: list[str] = []
    for t in terms:
        if t in subjects:
            continue
        p = match_phrase(t)
        if p:
            extra_phrases.append(p)
            extra_tokens.extend(ngram_tokens(t))

    base = " AND ".join(phrases)
    base_tokens = [tok for group in phrase_tokens for tok in group]
    has_prefix = any(not group for group in phrase_tokens)

    # (MATCH 表达式, 命中词数, 需要复核的词, 复核语义 all/any, token 列表, 是否 OR 层, 含前缀)
    tiers: list[tuple[str, int, list[str], bool, list[str], bool, bool]] = []
    if extra_phrases:
        tiers.append((
            " AND ".join([base, *extra_phrases]),
            len(phrases) + len(extra_phrases),
            to_recheck,
            True,
            [*base_tokens, *extra_tokens],
            False,
            has_prefix,
        ))
    tiers.append((base, len(phrases), to_recheck, True, base_tokens, False, has_prefix))
    if len(phrases) > 1:
        tiers.append((" OR ".join(phrases), 1, list(subjects), False, base_tokens, True, has_prefix))

    n_docs = total_fts_docs(conn, db_path)
    small_db = n_docs <= SMALL_DB_DOCS

    out: list[dict] = []
    seen: set[int] = set()
    spent = 0.0
    try:
        for match, hits, check, need_all, tier_toks, is_or, tier_prefix in tiers:
            want = limit - len(out)
            if want <= 0 or (check and spent > RECHECK_BUDGET_SECONDS):
                break
            # 多主题词查询在 AND 层已有充足精确结果时，跳过高噪 OR 层
            if is_or and len(out) >= OR_FALLBACK_THRESHOLD:
                break

            min_df = second_df = max_df = 0
            if small_db:
                use_bm25 = True
            elif tier_prefix or is_or:
                use_bm25 = False
                if not is_or and tier_toks:
                    min_df, second_df, max_df = _tier_df_bounds(conn, tier_toks, is_or=False, db_path=db_path)
            else:
                min_df, second_df, max_df = _tier_df_bounds(conn, tier_toks, is_or=False, db_path=db_path)
                # 只要存在高频词（如 4k / hdr / 教程 / c）或全部命中本就放得进 limit，
                # 就直接跳过昂贵的 bm25()，走子查询快路径！
                use_bm25 = (
                    max_df > 0
                    and max_df <= BM25_MAX_TERM_DF
                    and min_df > want
                    and min_df <= RANK_MAX_CANDIDATES
                )

            # 子查询先在 tg_fts 中截断 LIMIT，再按主键 rowid 回表取 tg_messages，
            # 彻底避免在 ORDER BY 前把上万条大文本溢出页全部回表读入内存。
            sym_where, sym_params = _sql_symbol_filters(check, need_all)
            if check:
                # 若更严格的前一层已命中 ≥20 条精确结果，宽松补充层的符号扫描收紧预算，
                # 防止在低频符号词（如 C# 仅剩 token "c"）上把上万条非符号消息全量回表。
                fetch_limit = min(SCAN_CAP, 1500) if (sym_where and len(out) >= 20) else SCAN_CAP
            else:
                fetch_limit = min(SCAN_CAP, want + len(seen) + (0 if small_db else 8))

            # 快路径（大库非 bm25 且无符号下推）：
            # 1) 仅从 tg_fts 读取 8 字节 rowid（小词频走正向全扫快 3~7 倍，Python 取最新 N 条）；
            # 2) 先在 Python 剔除跨层已见 rowid，再按升序 rowid 批量顺序回表 tg_messages，
            #    零重复回表、顺序 B-tree I/O，同时保持对幽灵行与 recheck 预算的完整兜底。
            if not use_bm25 and not small_db and not sym_where:
                tier: list[dict] = []
                cand_ids: list[int] | None = None
                used_fwd_complete = False
                if (
                    not is_or
                    and not tier_prefix
                    and min_df > 0
                    and min_df <= max(want, _FWD_ROWID_MAX_DF)
                ):
                    fwd_cap = min(SCAN_CAP, min_df + 64)
                    raw_ids = [
                        r[0]
                        for r in conn.execute(
                            "SELECT rowid FROM tg_fts WHERE tg_fts MATCH ? LIMIT ?",
                            (match, fwd_cap),
                        )
                    ]
                    if len(raw_ids) < fwd_cap:
                        used_fwd_complete = True
                        cand_ids = [rid for rid in reversed(raw_ids) if rid not in seen]

                if used_fwd_complete:
                    assert cand_ids is not None
                    if not check:
                        offset = 0
                        n_cand = len(cand_ids)
                        while len(tier) < want and offset < n_cand:
                            need = want - len(tier)
                            batch_ids = cand_ids[offset : offset + need + 16]
                            offset += len(batch_ids)
                            by_id = _fetch_messages_by_rowids(conn, batch_ids)
                            for rid in batch_ids:
                                row = by_id.get(rid)
                                if row is None:
                                    continue
                                rowid, channel, msg_id, posted_at, text, links = row
                                if not links or links == "[]":
                                    continue
                                seen.add(rowid)
                                tier.append({
                                    "channel": channel,
                                    "msg_id": msg_id,
                                    "posted_at": posted_at,
                                    "text": text,
                                    "links": json.loads(links),
                                    "hits": hits,
                                    "bm25": 0.0,
                                })
                                if len(tier) >= want:
                                    break
                    else:
                        chunk_sz = min(256, max(64, want * 2))
                        for offset in range(0, len(cand_ids), chunk_sz):
                            if len(tier) >= want or spent > RECHECK_BUDGET_SECONDS:
                                break
                            batch_ids = cand_ids[offset : offset + chunk_sz]
                            by_id = _fetch_messages_by_rowids(conn, batch_ids)
                            for rid in batch_ids:
                                if spent > RECHECK_BUDGET_SECONDS:
                                    break
                                row = by_id.get(rid)
                                if row is None:
                                    continue
                                rowid, channel, msg_id, posted_at, text, links = row
                                if not links or links == "[]":
                                    continue
                                t0 = time.perf_counter()
                                passed = recheck(text or "", check, need_all)
                                spent += time.perf_counter() - t0
                                if not passed:
                                    if spent > RECHECK_BUDGET_SECONDS:
                                        break
                                    continue
                                seen.add(rowid)
                                tier.append({
                                    "channel": channel,
                                    "msg_id": msg_id,
                                    "posted_at": posted_at,
                                    "text": text,
                                    "links": json.loads(links),
                                    "hits": hits,
                                    "bm25": 0.0,
                                })
                                if len(tier) >= want or spent > RECHECK_BUDGET_SECONDS:
                                    break
                else:
                    # 单游标流式 DESC 取 rowid + 升序批量回表：
                    # 绝不预先物化 SCAN_CAP(30000) 条 rowid，也无需多轮 rowid < ? 重扫，
                    # 自然穿透任意连续幽灵行 / 无链行 / 已见行，并在每条严格守住 recheck 预算。
                    fts_cur = conn.execute(
                        "SELECT rowid FROM tg_fts WHERE tg_fts MATCH ?"
                        " ORDER BY rowid DESC LIMIT ?",
                        (match, SCAN_CAP),
                    )
                    try:
                        first_chunk = True
                        while len(tier) < want and not (check and spent > RECHECK_BUDGET_SECONDS):
                            need = want - len(tier)
                            if check:
                                batch_sz = min(256, max(64, need * 2))
                            else:
                                extra = min(256, len(seen)) if first_chunk else 0
                                batch_sz = min(500, need + 24 + extra)
                            first_chunk = False
                            raw_rows = fts_cur.fetchmany(batch_sz)
                            if not raw_rows:
                                break
                            batch_ids = [r[0] for r in raw_rows if r[0] not in seen]
                            if not batch_ids:
                                continue
                            by_id = _fetch_messages_by_rowids(conn, batch_ids)
                            for rid in batch_ids:
                                if check and spent > RECHECK_BUDGET_SECONDS:
                                    break
                                row = by_id.get(rid)
                                if row is None:
                                    continue
                                rowid, channel, msg_id, posted_at, text, links = row
                                if not links or links == "[]":
                                    continue
                                if check:
                                    t0 = time.perf_counter()
                                    passed = recheck(text or "", check, need_all)
                                    spent += time.perf_counter() - t0
                                    if not passed:
                                        if spent > RECHECK_BUDGET_SECONDS:
                                            break
                                        continue
                                seen.add(rowid)
                                tier.append({
                                    "channel": channel,
                                    "msg_id": msg_id,
                                    "posted_at": posted_at,
                                    "text": text,
                                    "links": json.loads(links),
                                    "hits": hits,
                                    "bm25": 0.0,
                                })
                                if len(tier) >= want or (check and spent > RECHECK_BUDGET_SECONDS):
                                    break
                    finally:
                        fts_cur.close()
                tier.sort(key=lambda d: d["posted_at"] or "", reverse=True)
                out.extend(tier)
                continue

            # SQLite FTS5 正向扫描（无 ORDER BY）比倒排逆序解压（ORDER BY rowid DESC）快 2~3 倍：
            # 仅当最小词频 ≤ want（全部命中必然装得进结果集），或多词精确 AND 交集规模极小时启用，
            # 随后 Python 层按 posted_at DESC 排序，确保零召回损失且不牺牲最新消息优先顺序。
            use_forward_scan = (
                not use_bm25
                and not small_db
                and not is_or
                and min_df > 0
                and (
                    min_df <= want
                    or (sym_where and min_df <= fetch_limit)
                    or (
                        not tier_prefix
                        and not check
                        and len(tier_toks) >= 2
                        and min_df <= 1600
                        and second_df > 0
                        and second_df <= max(5000, int(n_docs * 0.05))
                    )
                )
            )
            order_clause = "" if use_forward_scan else (" ORDER BY rank" if use_bm25 else " ORDER BY rowid DESC")
            bm_col = "bm25(tg_fts)" if use_bm25 else "0.0"

            tier: list[dict] = []
            # 对未运行 optimize 的旧库：若 FTS 中存在幽灵 rowid 导致首轮 JOIN 召回不足，
            # 自动沿更小 rowid 续扫一轮补齐（已 optimize 的库 0 幽灵行，首轮即满）。
            # 正向全取或带 sym_where 时单轮已扫全量，无需续扫。
            max_rowid_bound: int | None = None
            max_passes = 1 if (use_bm25 or small_db or sym_where or use_forward_scan) else 3
            for _pass in range(max_passes):
                if max_rowid_bound is None:
                    sub_sql = (
                        f"SELECT rowid, {bm_col} AS bm FROM tg_fts"
                        f" WHERE tg_fts MATCH ?{order_clause} LIMIT ?"
                    )
                    sub_params: tuple = (match, fetch_limit, *sym_params)
                else:
                    sub_sql = (
                        f"SELECT rowid, {bm_col} AS bm FROM tg_fts"
                        f" WHERE tg_fts MATCH ? AND rowid < ?{order_clause} LIMIT ?"
                    )
                    sub_params = (match, max_rowid_bound, min(SCAN_CAP, fetch_limit * 2), *sym_params)

                cur = conn.execute(
                    "SELECT m.rowid, m.channel, m.msg_id, m.posted_at, m.text, m.links, f.bm"
                    f" FROM ({sub_sql}) f"
                    " JOIN tg_messages m ON m.rowid = f.rowid"
                    f"{sym_where}",
                    sub_params,
                )
                pass_rows = 0
                min_seen_rowid: int | None = None
                for rowid, channel, msg_id, posted_at, text, links, bm in cur:
                    pass_rows += 1
                    if min_seen_rowid is None or rowid < min_seen_rowid:
                        min_seen_rowid = rowid
                    if rowid in seen:
                        continue
                    if not links or links == "[]":
                        continue
                    if check:
                        t0 = time.perf_counter()
                        passed = recheck(text or "", check, need_all)
                        spent += time.perf_counter() - t0
                        if not passed:
                            if spent > RECHECK_BUDGET_SECONDS:
                                break
                            continue
                    seen.add(rowid)
                    tier.append({
                        "channel": channel,
                        "msg_id": msg_id,
                        "posted_at": posted_at,
                        "text": text,
                        "links": json.loads(links),
                        "hits": hits,
                        "bm25": -float(bm or 0.0),
                    })
                    if len(tier) >= want:
                        break
                if len(tier) >= want or (check and spent > RECHECK_BUDGET_SECONDS):
                    break
                if pass_rows == 0 or min_seen_rowid is None:
                    break
                # 仅当首轮未拿满且怀疑被幽灵行吃掉时续扫
                if pass_rows >= fetch_limit:
                    break
                max_rowid_bound = min_seen_rowid
                fetch_limit = min(SCAN_CAP, max(fetch_limit * 2, want * 3))
            if use_bm25:
                tier.sort(key=lambda d: d["posted_at"] or "", reverse=True)
                tier.sort(key=lambda d: -d["bm25"])
            else:
                tier.sort(key=lambda d: d["posted_at"] or "", reverse=True)
            out.extend(tier)
    except sqlite3.OperationalError as exc:
        logger.warning("FTS5 检索失败（跳过 LIKE 回退以避免全表扫描）：%s", exc)
        return []
    return out[:limit]


def search_like(
    conn: sqlite3.Connection, terms: list[str], subjects: list[str], limit: int
) -> list[dict]:
    def pattern(term):
        return "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"

    like = [pattern(t) for t in terms]
    subject_like = [pattern(t) for t in subjects]
    score_expr = " + ".join(["CASE WHEN text LIKE ? ESCAPE '\\' THEN 1 ELSE 0 END"] * len(terms))
    where = " OR ".join(["text LIKE ? ESCAPE '\\'"] * len(subjects))
    # LIKE 只负责粗筛；URL 子串和英文词内部命中必须在 LIMIT 前剔除。
    conn.create_function(
        "pan_matches", 1, lambda text: any(term_present(text or "", t) for t in subjects)
    )

    sql = (
        f"SELECT channel, msg_id, posted_at, text, links, ({score_expr}) AS hits"
        f" FROM tg_messages WHERE links != '[]' AND ({where}) AND pan_matches(text)"
        " ORDER BY hits DESC, posted_at DESC, channel, msg_id DESC LIMIT ?"
    )
    params = [*like, *subject_like, limit]
    rows = conn.execute(sql, params).fetchall()
    return [
        {
            "channel": r[0],
            "msg_id": r[1],
            "posted_at": r[2],
            "text": r[3],
            "links": json.loads(r[4] or "[]"),
            "hits": r[5],
        }
        for r in rows
    ]


__all__ = [
    "BM25_MAX_TERM_DF",
    "OR_FALLBACK_THRESHOLD",
    "RANK_MAX_CANDIDATES",
    "RECHECK_BUDGET_SECONDS",
    "SCAN_CAP",
    "recheck",
    "search_fts",
    "search_like",
]
