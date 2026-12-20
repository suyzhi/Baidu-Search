"""从任意文本（HTML / JSON / 帖子正文 / 视频简介 / 评论）里抽取网盘链接。"""

from __future__ import annotations

import html as html_mod
import re
from bisect import bisect_right
from datetime import datetime
from functools import lru_cache

from ..core.models import PanType, RawHit
from .query import normalize_text, normalize_text_uncached, query_terms, subject_terms
from .normalize import (
    BARE_PAN_RE,
    BARE_PWD_RE,
    ED2K_RE,
    MAGNET_RE,
    PWD_RE,
    URL_RE,
    detect_pan_type,
    is_bare_pwd,
    looks_like_share,
    parse_baidu,
    pwd_from_url,
)

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"[ \t\u00a0]+")
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
# 磁力/电驴/直链/海外云盘不存在 4 位网盘提取码，不得参与提取码配对
_NO_PWD_TYPES = frozenset({
    PanType.MAGNET, PanType.ED2K, PanType.DIRECT,
    PanType.GDRIVE, PanType.ONEDRIVE, PanType.MEGA,
})
# 裸括号候选只允许紧贴链接右侧出现，绝不往前去吃电影年份 / 格式标签
_BARE_PWD_MAX_DIST = 25


@lru_cache(maxsize=1024)
def _excerpt_norm_terms(keyword: str) -> tuple[str, ...]:
    if not keyword:
        return ()
    terms = subject_terms(keyword) or query_terms(keyword)
    return tuple(nt for t in terms if (nt := normalize_text(t)))


def map_norm_offset(flat: str, norm_flat: str, found: int, norm_term: str) -> int:
    """将 normalize_text(flat) 中的命中下标 found 精确映射回 flat 中的原串下标。

    全程绕过全局 normalize_text/_t2s LRU 缓存避免污染；既处理不可见字符删减与 NFKC 膨胀，
    也防止前膨胀+后删减导致的等长错位及重复词误命中。
    """
    if not flat:
        return 0
    end_idx = found + len(norm_term)
    if len(norm_flat) == len(flat) and 0 <= found < len(flat) and end_idx <= len(flat):
        if (
            normalize_text_uncached(flat[found:end_idx]) == norm_term
            and len(normalize_text_uncached(flat[:end_idx])) == end_idx
        ):
            return found
    lo, hi = 0, len(flat)
    while lo < hi:
        mid = (lo + hi) // 2
        if len(normalize_text_uncached(flat[:mid])) <= found:
            lo = mid + 1
        else:
            hi = mid
    return min(max(0, lo - 1), len(flat) - 1)


def excerpt(text: str | None, keyword: str | None, width: int = 90) -> str:
    """截取**包含关键词的那一段**，而不是永远取开头。

    Telegram 一条消息常常列了好几个资源，标题又取的是消息前若干字，
    于是搜索结果看起来像是不相关（实测「沙丘 2」排第一的标题显示成
    「Re：从零开始的异世界生活…」，而匹配词其实在消息后段）。
    这里围绕第一个命中词取片段，让人一眼看出"为什么这条相关"。
    """
    if not text or width <= 0:
        return ""
    flat = " ".join(str(text).split())
    if len(flat) <= width:
        return flat

    norm_terms = _excerpt_norm_terms(keyword or "")
    # 按查询顺序找：第一个词是主题词，优先用它定位。
    # 不能取"最早出现"的那个词 —— 「沙丘 2」的 "2" 会在 "2026" 里就命中，
    # 结果又把片段拉回开头，等于没修。
    flat_low: str | None = None
    norm_flat: str | None = None
    pos = -1
    for norm_term in norm_terms:
        if norm_term.isascii():
            if flat_low is None:
                flat_low = flat.lower()
            found = flat_low.find(norm_term) if len(flat_low) == len(flat) else -1
        else:
            found = flat.find(norm_term)
            if found < 0 and any(ch.isascii() and ch.isalpha() for ch in norm_term):
                if flat_low is None:
                    flat_low = flat.lower()
                found = flat_low.find(norm_term) if len(flat_low) == len(flat) else -1
        if found >= 0:
            pos = found
            break
        if norm_flat is None:
            norm_flat = normalize_text(flat) if len(flat) <= 512 else normalize_text_uncached(flat)
        found = norm_flat.find(norm_term)
        if found >= 0:
            pos = map_norm_offset(flat, norm_flat, found, norm_term)
            break

    if pos < 0:
        return flat[:width] + "…"

    half = width // 2
    start = max(0, pos - half)
    end = min(len(flat), start + width)
    start = max(0, end - width)
    return ("…" if start > 0 else "") + flat[start:end] + ("…" if end < len(flat) else "")


def html_to_text(raw: str) -> str:
    """粗暴但够用的 HTML → 文本（保留链接与提取码的邻近关系）。"""
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw, flags=re.I | re.S)
    text = re.sub(r"<br\s*/?>|</p>|</div>|</li>|</h[1-6]>", "\n", text, flags=re.I)
    text = _TAG_RE.sub(" ", text)
    text = html_mod.unescape(text)
    return _WS_RE.sub(" ", text)


def page_title(raw: str) -> str | None:
    m = _TITLE_RE.search(raw)
    if not m:
        return None
    t = html_mod.unescape(_TAG_RE.sub("", m.group(1))).strip()
    return t or None


def parse_time(value: object) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    s = str(value).strip().replace("Z", "+00:00")
    for fmt in (None, "%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d"):
        try:
            return datetime.fromisoformat(s) if fmt is None else datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


# 向后兼容别名（待调用方统一迁到公开的 parse_time）
_parse_time = parse_time


def extract_from_text(
    text: str,
    *,
    source: str,
    kind: str,
    origin: str | None = None,
    title: str | None = None,
    size: str | None = None,
    shared_at: object = None,
    pwd_hint: str | None = None,
    window: int = 120,
) -> list[RawHit]:
    """从一段文本里抽出所有网盘链接，并把提取码配给"最近的那个链接"。

    提取码归属采用两遍扫描（这是必需的，否则相邻链接的提取码会互相串味）：
      第 1 遍 找出所有链接、所有提取码候选（显式提取码优先并压制重叠裸括号）
      第 2 遍 按 (优先级, 距离) 全局贪心配对（排除磁力/直链；裸括号只配右侧近邻）
    """
    when = parse_time(shared_at)

    # ---- 第 1 遍：找链接 ----
    links: list[dict] = []
    spans: list[tuple[int, int]] = []

    def add_link(start: int, end: int, url: str) -> None:
        # 拒绝搜索摘要 / 帖子摘录中被省略号截断的残缺链接（如 https://pan.baidu.com/s/1bjvY...）
        if url.endswith(("..", "…")) or "…" in url or text[end : end + 1] == "…":
            return
        if url.endswith("."):
            url = url[:-1]
        pan_type = detect_pan_type(url)
        if pan_type is PanType.OTHER:
            return
        if not looks_like_share(pan_type, url):
            return
        if "/share/init" in url and "surl=" not in url:
            return
        if pan_type is PanType.BAIDU:
            surl, _ = parse_baidu(url)
            if not surl:
                # 解析不出 surl 的百度链接（如 share/link?shareid=）无法验活也无法去重
                return
        links.append(
            {
                "start": start,
                "end": end,
                "url": url,
                "pan_type": pan_type,
                "pwd": None if pan_type in _NO_PWD_TYPES else pwd_from_url(url),
            }
        )
        spans.append((start, end))

    if not text:
        return []
    # http(s) 链接（URL_RE 仅匹配小写 http/https）
    if "http" in text:
        for m in URL_RE.finditer(text):
            add_link(m.start(), m.end(), html_mod.unescape(m.group(0).rstrip("。，、；;!！?？'\"")))

    low_text: str | None = None
    # 磁力链接（VST 音源 / 软件 / 影视大量走磁力，且它没有 http:// 前缀）
    if "magnet:" in text or (("t:" in text or "T:" in text) and "magnet:" in (low_text := text.lower())):
        for m in MAGNET_RE.finditer(text):
            add_link(m.start(), m.end(), html_mod.unescape(m.group(0)))

    # 电驴链接（ed2k://|file|...|size|hash|/）
    if "ed2k://" in text or (
        ("k://" in text or "K://" in text)
        and "ed2k://" in (low_text if low_text is not None else (low_text := text.lower()))
    ):
        for m in ED2K_RE.finditer(text):
            add_link(m.start(), m.end(), html_mod.unescape(m.group(0)))

    # 裸域名形态的网盘链接（"pan.baidu.com/s/xxx"）—— 补上 http:// 再走同一条路。
    # 跳过已被上面 http 链接覆盖的区间，避免同一条链接被抽两次。
    if "." in text and "/" in text:
        def _covered(pos: int) -> bool:
            return any(s <= pos < e for s, e in spans)

        for m in BARE_PAN_RE.finditer(text):
            if _covered(m.start(1)):
                continue
            raw = html_mod.unescape(m.group(1)).rstrip("。，、；;!！?？'\"")
            add_link(m.start(1), m.start(1) + len(raw), "https://" + raw)

    if not links:
        return []

    links.sort(key=lambda lk: lk["start"])
    occupied = sorted(spans)          # 链接占用的区间（提取码落在其中 = URL 自带的，跳过）
    if len(occupied) > 8:
        occ_starts = [s for s, _ in occupied]
        occ_max_end: list[int] = []
        cur_max = -1
        for _, e in occupied:
            if e > cur_max:
                cur_max = e
            occ_max_end.append(cur_max)

        def inside_link(pos: int) -> bool:
            idx = bisect_right(occ_starts, pos) - 1
            return idx >= 0 and pos < occ_max_end[idx]
    else:
        def inside_link(pos: int) -> bool:
            return any(s <= pos < e for s, e in occupied)

    # ---- 第 1 遍（续）：找提取码候选，显式关键词优先级 0，裸括号优先级 1 ----
    # 排除落在链接内部的（URL 自带），并按值区间去重：显式 "提取码(abcd)" 压制同位置的裸 "(abcd)"，
    # 防止同一个提取码被塞进候选两次并泄漏给下一条链接。
    candidates: list[tuple[int, int, str]] = []       # (priority, pos, value)
    explicit_val_spans: list[tuple[int, int]] = []

    for pm in PWD_RE.finditer(text):
        if inside_link(pm.start()) or inside_link(pm.start(1)):
            continue
        candidates.append((0, pm.start(), pm.group(1)))
        explicit_val_spans.append((pm.start(1), pm.end(1)))

    for pm in BARE_PWD_RE.finditer(text):
        if inside_link(pm.start()) or inside_link(pm.start(1)):
            continue
        val = pm.group(1)
        if not is_bare_pwd(val):
            continue
        vs, ve = pm.start(1), pm.end(1)
        if any(s < ve and vs < e for s, e in explicit_val_spans):
            continue
        candidates.append((1, pm.start(), val))

    # ---- 第 2 遍：全局贪心配对 —— 显式提取码优先，每个提取码只归给最近的网盘链接 ----
    # （每个链接独立找"最近的码"是不够的：同一个码会被相邻链接重复认领）
    left_penalty = 20   # "提取码 xxxx 链接 ..." 比 "链接 ... 提取码 xxxx" 少见
    bare_window = min(window, _BARE_PWD_MAX_DIST)
    pairs: list[tuple[int, int, int, int]] = []       # (priority, 距离, 码下标, 链接下标)
    for pi, (priority, pos, _value) in enumerate(candidates):
        for li, lk in enumerate(links):
            if lk["pan_type"] in _NO_PWD_TYPES:
                continue
            if priority == 1:
                if pos < lk["end"]:
                    continue
                dist = pos - lk["end"]
                if dist <= bare_window:
                    pairs.append((priority, dist, pi, li))
                continue
            if pos >= lk["end"]:
                dist = pos - lk["end"]
            elif pos < lk["start"]:
                dist = (lk["start"] - pos) + left_penalty
            else:
                continue
            if dist <= window:
                pairs.append((priority, dist, pi, li))

    pairs.sort()
    used_pwd: set[int] = set()
    for _priority, _dist, pi, li in pairs:
        if pi in used_pwd or links[li]["pwd"]:
            continue
        links[li]["pwd"] = candidates[pi][2]
        used_pwd.add(pi)

    for lk in links:
        if not lk["pwd"] and lk["pan_type"] not in _NO_PWD_TYPES:
            lk["pwd"] = pwd_hint or None

    seen: dict[str, RawHit] = {}
    hits: list[RawHit] = []
    for lk in links:
        first = seen.get(lk["url"])
        if first is not None:
            # 同一链接出现多次只留第一次；但第一次没带码、后面那次带了（先贴裸链接、
            # 后面再补 ?pwd=xxxx）时，码不能跟着重复项一起丢 —— 与 build_resources 合并口径一致
            if lk["pwd"] and not first.pwd:
                first.pwd = lk["pwd"]
            continue
        hit = RawHit.fast_construct(
            source=source,
            kind=kind,
            url=lk["url"],
            pwd=lk["pwd"],
            title=title,
            size=size,
            shared_at=when,
            origin=origin or lk["url"],
        )
        hits.append(hit)
        seen[lk["url"]] = hit
    return hits
