"""TG 本地索引的 FTS5 分层召回与 LIKE 回退检索。"""

from __future__ import annotations

import json
import re
import sqlite3
import time
import unicodedata

from ..core.logging import get_logger
from ..parsing.query import matching_text, term_present
from .text import match_phrase, ngram_tokens

logger = get_logger(__name__)

_PURE_CJK = re.compile(r"[㐀-鿿]+")

# 候选数超过这个值就不做全量 bm25 排序：FTS5 的 ORDER BY rank 要给**每个**命中打分，
# 实测 473 万条索引里「电影」（31 万命中）0.5 s、「4K」4.5 s；ORDER BY rowid 只要几毫秒。
RANK_MAX_CANDIDATES = 20000
# 需要逐条复核的层最多检查多少条候选（「C#」的候选是所有含字母 c 的消息）
SCAN_CAP = 30000
RECHECK_BUDGET_SECONDS = 1.5


def recheck(text: str, terms: list[str], need_all: bool) -> bool:
    """按 term_present 语义复核；先做一次廉价的子串预筛，绝大多数候选在这里就被排除。

    matching_text（繁简转换 + 去 URL）每条约 0.7 ms，对上万条候选逐条做太贵；
    拉丁词经 NFKC + casefold 后的子串包含是 term_present 的必要条件。
    """
    folded = None
    results = []
    for t in terms:
        if t.isascii():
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
        if term_present(low, t):
            if not need_all:
                return True
        elif need_all:
            return False
    return need_all


def search_fts(
    conn: sqlite3.Connection, terms: list[str], subjects: list[str], limit: int
) -> list[dict] | None:
    """分层召回，每层都由倒排索引直接给出，不再"多取 4 倍再回 Python 重排"。

    层级（前一层不够 limit 才往下走，已取到的消息不重复）：
      1. 全部查询词都出现（主题词 + 画质/格式等限定词）
      2. 全部主题词都出现
      3. 任一主题词出现（仅多主题词查询；打分阶段会给低相关）

    原来是"主题词 OR 召回 → ORDER BY rank 取 4×limit → Python 逐条归一化复核"。
    索引涨到 473 万条后：ORDER BY rank 要给**每个**命中算 bm25（「4K」4.5 s），
    复核 1600 条长正文又是 1 秒多。现在大候选集按 rowid 取（毫秒级），
    纯中文主题词的 bigram 短语已与 term_present 等价，不再复核。
    """
    phrases = []
    to_recheck: list[str] = []
    for t in subjects:
        phrase = match_phrase(t)
        if phrase is None:
            # 含孤立单个汉字（「全DLC」「哆啦A梦」「书」）：bigram 短语表达不了。
            # 各 token 分别 AND，单个汉字用前缀匹配以它开头的 bigram，再逐条复核。
            # 原来这里回退全表 LIKE，473 万条索引上要 45~75 秒（fulltest 里直接超时）。
            # 词里还有别的 token 时干脆不把孤立汉字交给 FTS：「全」* 会展开成
            # 全集/全部/… 的全部 bigram，合并上百万条倒排，比复核本身还慢。
            toks = ngram_tokens(t)
            solid = [x for x in toks if len(x) > 1 or x.isascii()]
            if solid:
                phrase = "(" + " AND ".join(f'"{x}"' for x in solid) + ")"
            elif toks:
                phrase = "(" + " AND ".join(f'"{x}"*' for x in toks) + ")"
            else:
                return None
        elif re.fullmatch(r"[a-z]{4,}", t):
            # 索引把 Serum2 当整词；前缀召回后按词边界剔除 serumology。
            # 两三个字母的词（fl、ps）前缀会展开成 flac/flv/… 大量无关 token，只做整词匹配。
            phrase += "*"
        if not (_PURE_CJK.fullmatch(t) and len(t) > 1):
            # 英文/符号词要复核词边界与 URL 子串（Serumology、C++ 与 C#、链接里的 c#）；
            # 纯中文多字词的 bigram 短语已与 term_present 等价，不再复核。
            to_recheck.append(t)
        phrases.append(phrase)
    if not phrases:
        return None
    extras = [p for t in terms if t not in subjects and (p := match_phrase(t))]

    base = " AND ".join(phrases)
    # (MATCH 表达式, 命中词数, 需要复核的词, 复核语义 all/any)
    tiers: list[tuple[str, int, list[str], bool]] = []
    if extras:
        tiers.append((" AND ".join([base, *extras]), len(phrases) + len(extras), to_recheck, True))
    tiers.append((base, len(phrases), to_recheck, True))
    if len(phrases) > 1:
        # OR 层不知道是哪个主题词命中的，只要任一主题词真实出现即可
        tiers.append((" OR ".join(phrases), 1, list(subjects), False))

    out: list[dict] = []
    seen: set[int] = set()
    # 复核（繁简归一 + 正则）每条约 0.7 ms；候选多而命中率低时给复核设个时间上限，
    # 宁可少几条也不能让 TG 源拖到超时、一条都交不出。只计复核本身的耗时：
    # 机器繁忙时 SQL 变慢不该把预算吃光（实测负载 57 时「FL Studio 破解」因此 0 条）。
    spent = 0.0
    try:
        for match, hits, check, need_all in tiers:
            want = limit - len(out)
            if want <= 0 or (check and spent > RECHECK_BUDGET_SECONDS):
                break
            big = (
                conn.execute(
                    "SELECT COUNT(*) FROM (SELECT 1 FROM tg_fts WHERE tg_fts MATCH ? LIMIT ?)",
                    (match, RANK_MAX_CANDIDATES + 1),
                ).fetchone()[0]
                > RANK_MAX_CANDIDATES
            )
            order = "tg_fts.rowid DESC" if big else "rank"
            # 游标惰性读取：不复核时读够 want 条就停；复核时最多检查 SCAN_CAP 条
            cur = conn.execute(
                "SELECT m.rowid, m.channel, m.msg_id, m.posted_at, m.text, m.links,"
                f" {'0' if big else 'bm25(tg_fts)'}"
                " FROM tg_fts JOIN tg_messages m ON m.rowid = tg_fts.rowid"
                f" WHERE tg_fts MATCH ? AND m.links != '[]' ORDER BY {order} LIMIT ?",
                (match, SCAN_CAP if check else want + len(seen)),
            )
            tier: list[dict] = []
            for rowid, channel, msg_id, posted_at, text, links, bm in cur:
                if rowid in seen:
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
                    "links": json.loads(links or "[]"),
                    "hits": hits,
                    "bm25": -float(bm or 0.0),  # 越大越好
                })
                if len(tier) >= want:
                    break
            # 同层内 bm25 高者优先、同分按时间新→旧（候选太多时 bm25 全为 0，即纯时间序）
            tier.sort(key=lambda d: d["posted_at"] or "", reverse=True)
            tier.sort(key=lambda d: -d["bm25"])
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
    "RANK_MAX_CANDIDATES",
    "RECHECK_BUDGET_SECONDS",
    "SCAN_CAP",
    "recheck",
    "search_fts",
    "search_like",
]
