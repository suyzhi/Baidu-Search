"""Telegram 频道清单读取、t.me/s/<channel> 页面解析与索引行→RawHit 转换。"""

from __future__ import annotations

import html as html_mod
import re
from bisect import bisect_left
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from ..core.config import CONFIG_DIR, config_dir
from ..core.models import RawHit
from ..parsing.extract import excerpt, extract_from_text, html_to_text, map_norm_offset
from ..parsing.normalize import BARE_PAN_RE, ED2K_RE, MAGNET_RE, URL_RE, detect_pan_type, pwd_from_url
from ..parsing.query import (
    matching_text,
    normalize_text,
    normalize_text_uncached,
    query_info,
    query_terms,
    subject_terms,
    term_present,
    term_present_norm,
)

DEFAULT_CHANNELS_FILE = CONFIG_DIR / "tg_channels.txt"
_INITIAL_CHANNELS_FILE = DEFAULT_CHANNELS_FILE


def _default_channels_file() -> Path:
    if DEFAULT_CHANNELS_FILE != _INITIAL_CHANNELS_FILE:
        return Path(DEFAULT_CHANNELS_FILE)
    return config_dir() / "tg_channels.txt"


_POST_RE = re.compile(r'data-post="([^"/]+)/(\d+)"')
_TEXT_RE = re.compile(
    r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>\s*(?:<div|<span|</div>)', re.S
)
_TIME_RE = re.compile(r'<time[^>]*datetime="([^"]+)"')

# 链接前文里常见、但不说明"这是什么资源"的词（含常见镜像/转存/防失联宣传语）
_FILLER_WORDS = re.compile(
    # 「提取码: abcd」连同码值一起去掉，码值不是标题内容
    r"(?:提取码|密码|访问码|(?<![a-z])(?:pwd|code))\s*[:：=]?\s*[a-z0-9]{4,6}(?![a-z0-9])|"
    r"手机转存防失联|转存防失联|防失联|失效不补|防和谐|先转存|请转存|尽快转存|保存后观看|"
    r"在线观看|原画观看|备用链接|备用地址|高速下载|免登录|不限速|点我下载|点击下载|点此下载|"
    r"长按复制|复制链接|扫码下载|群内获取|更多资源|关注频道|订阅频道|欢迎关注|投稿联系|"
    r"百度网盘|百度云|百度|夸克网盘|夸克|阿里云盘|阿里|迅雷云盘|迅雷|天翼云盘|天翼|移动云盘|光鸭云盘|蓝奏云|城通网盘|"
    r"123云盘|123网盘|115网盘|uc网盘|磁力链接|磁力|网盘|链接|地址|下载|提取码|"
    r"密码|访问码|分享|资源|备用|点击|打开|复制|转存|手机|主链|备链|镜像|通道|线路|补档|补链|防丢|"
    # 英文词要有词边界：不能把 Xcode、Lucky 拆成 x、lcky
    r"(?<![a-z])(?:uc|pikpak|pwd|code|link|download|app)(?![a-z])"
)
_PROMO_ONLY_CUE = re.compile(
    r"(?:防失联|转存|失效|防和谐|空间|会员|关注|频道|私信|免责|声明|"
    r"备用|线路|通道|手机|客户端|福利|新用户|点此|补档|不限速|免登录|防丢|扫码)",
    re.I,
)
_NON_ALNUM_RE = re.compile(r"[\W_\d]+")
_PWD_QUERY_RE = re.compile(r"[?&](?:pwd|password|code|public)=[^\s]+")
_CJK_CHAR_RE = re.compile(r"[\u3400-\u9fff]")
# 所有可能出现在 _FILLER_WORDS 里的汉字集合：任何落在此集合之外的汉字绝不可能被 _FILLER_WORDS 消掉；
# 只要段首前 48 字内出现 ≥2 个集合外汉字，即可在 O(1) 零正则下直接确认非填充（数学上 100% 等价）。
_FILLER_CJK_CHARS = frozenset(
    "提取码密码访问手机转存防失联效不补和谐先请尽快保存后观看在线原画备用链接地址高速下载免登录限速"
    "点我击此长按复制扫码群内获取更多资源关注频道订阅欢迎投稿联系百度网盘云夸克阿里迅雷天翼移动光鸭"
    "蓝奏城通磁力分享打开主链备镜像通道路档丢"
)
_EMBEDDED_LINK_RE = re.compile(
    r"(?:https?://\S+|magnet:\?\S+|ed2k://\S+)",
    re.I,
)
_URL_SPAN_RE = re.compile(URL_RE.pattern, re.I)
_TRAIL_EMPTY_LABEL_ONE_RE = re.compile(
    r"[\s✅🔗📌👉👇]*(?:链接|地址|百度网盘|夸克网盘|阿里云盘|迅雷云盘|天翼云盘|移动云盘|光鸭云盘|115网盘|123网盘|夸克|百度|阿里|迅雷|天翼)\s*[:：]?$"
)
_TRAIL_LABEL_LAST_CHARS = frozenset(":：接址盘克度里雷翼")


def _has_embedded_link(text: str) -> bool:
    if "://" not in text and ":?" not in text:
        return False
    low = text.lower()
    return "http://" in low or "https://" in low or "magnet:?" in low or "ed2k://" in low


def _strip_embedded_urls(text: str, *, already_flat: bool = False) -> str:
    """清理标题里残留的裸链接和末尾空网盘标签，防止原帖多链接直接漏进展示标题（O(1) 尾切片线性无回溯）。"""
    if not text:
        return ""
    has_link = _has_embedded_link(text)
    if not has_link and already_flat and text[-1] not in _TRAIL_LABEL_LAST_CHARS:
        return text
    if has_link:
        text = _EMBEDDED_LINK_RE.sub(" ", text)
        already_flat = False
    if not already_flat:
        text = " ".join(text.split())
    cleaned = text
    for _ in range(4):
        if not cleaned or cleaned[-1] not in _TRAIL_LABEL_LAST_CHARS:
            break
        tail = cleaned[-28:]
        new_tail = _TRAIL_EMPTY_LABEL_ONE_RE.sub("", tail)
        if new_tail == tail:
            break
        cleaned = (cleaned[:-28] + new_tail).strip(" \t\n:：-—|｜·,，、") if len(cleaned) > 28 else new_tail.strip(" \t\n:：-—|｜·,，、")
    return cleaned if len(cleaned) >= 4 else text


def _find_url_pos(text: str, url: str) -> int:
    pos = text.find(url)
    if pos >= 0:
        return pos
    low_url = url.lower()
    low_text = text.lower()
    if len(low_text) == len(text):
        pos = low_text.find(low_url)
        if pos >= 0:
            return pos
    else:
        m = re.search(re.escape(url), text, re.I)
        if m is not None:
            return m.start()
    if low_url.startswith(("https://", "http://")):
        bare = url.split("://", 1)[1]
        pos = text.find(bare)
        if pos < 0:
            if len(low_text) == len(text):
                pos = low_text.find(bare.lower())
            else:
                m = re.search(re.escape(bare), text, re.I)
                pos = m.start() if m is not None else -1
        if pos >= 0:
            if pos >= 8 and text[pos - 8 : pos].lower() == "https://":
                return pos - 8
            if pos >= 7 and text[pos - 7 : pos].lower() == "http://":
                return pos - 7
            return pos
    return -1


@dataclass
class TgMessage:
    channel: str
    msg_id: int
    posted_at: str | None
    text: str
    links: list[dict] = field(default_factory=list)


def _has_two_non_filler_cjk(head: str, head_low: str) -> bool:
    """段首前 48 字中，在任何可能触发 URL/参数剥离的标记之前，只要出现 ≥2 个非填充汉字即必非填充。"""
    cut = len(head)
    if "http" in head_low:
        p = head_low.find("http")
        if p < cut:
            cut = p
    if "magnet:" in head_low:
        p = head_low.find("magnet:")
        if p < cut:
            cut = p
    if "ed2k:" in head_low:
        p = head_low.find("ed2k:")
        if p < cut:
            cut = p
    # _PWD_QUERY_RE 仅匹配含 '=' 的 [?&](pwd|password|code|public)=...，不含 '=' 的 DV&HDR 绝不触发
    if "=" in head_low:
        for ch_m in ("?", "&"):
            p = head_low.find(ch_m)
            if 0 <= p < cut:
                cut = p
    if cut < 2:
        return False
    non_filler = 0
    for ch in head[:cut]:
        if "\u4e00" <= ch <= "\u9fff" and ch not in _FILLER_CJK_CHARS:
            non_filler += 1
            if non_filler >= 2:
                return True
    return False


@lru_cache(maxsize=4096)
def _is_filler_short(segment: str) -> bool:
    low = segment.lower()
    if _has_two_non_filler_cjk(segment, low):
        return False
    if "http" in low or "magnet:" in low or "ed2k:" in low:
        low = _EMBEDDED_LINK_RE.sub(" ", low)
    if "=" in low and ("?" in low or "&" in low):
        low = _PWD_QUERY_RE.sub(" ", low)
    rest = _FILLER_WORDS.sub(" ", low)
    rest = _NON_ALNUM_RE.sub("", rest)
    return len(rest) < 2


def _is_filler(segment: str) -> bool:
    """链接前文只有提取码/网盘名/镜像防失联宣传语这类填充时，不能当标题。"""
    if not segment:
        return True
    # 短分隔语（夸克网盘 / 百度网盘 / 链接 / 备用地址 / 提取码）直接命中 O(1) C 级 LRU 缓存
    if len(segment) <= 48:
        return _is_filler_short(segment)
    # 零正则 O(1) 快判：head 从索引 0 起，在首个链接/参数标记之前出现 ≥2 个非填充汉字必非填充。
    head = segment[:48]
    head_low = head.lower()
    if _has_two_non_filler_cjk(head, head_low):
        return False
    head64_low = segment[:64].lower()
    has_qparam64 = "=" in head64_low and ("?" in head64_low or "&" in head64_low)
    if "http" not in head64_low and "magnet:" not in head64_low and "ed2k:" not in head64_low and not has_qparam64:
        if len(_NON_ALNUM_RE.sub("", _FILLER_WORDS.sub(" ", head64_low))) >= 10:
            return False
    low = segment.lower()
    if "http" in low or "magnet:" in low or "ed2k:" in low:
        low = _EMBEDDED_LINK_RE.sub(" ", low)
    if "=" in low and ("?" in low or "&" in low):
        low = _PWD_QUERY_RE.sub(" ", low)
    rest = _FILLER_WORDS.sub(" ", low)
    rest = _NON_ALNUM_RE.sub("", rest)  # 标点、emoji、纯数字
    return len(rest) < 2


@lru_cache(maxsize=4096)
def _parse_posted_at_str(s: str) -> datetime | None:
    s = s.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def _parse_posted_at(value: object) -> datetime | None:
    if not value:
        return None
    if isinstance(value, str):
        return _parse_posted_at_str(value)
    if isinstance(value, datetime):
        return value
    return _parse_posted_at_str(str(value))


def _fast_excerpt(flat: str, norm_terms: tuple[str, ...], width: int = 300) -> str:
    """已压平空白的文本快速摘要：复用预解析的 norm_terms，同时保留文首主标题避免简介关键词把片名裁掉。"""
    if not flat or width <= 0:
        return ""
    if len(flat) <= width:
        return flat
    pos = -1
    head_limit = max(0, width - min(40, width // 3))
    if norm_terms:
        low_flat: str | None = None
        norm_flat: str | None = None
        for nt in norm_terms:
            if nt.isascii():
                if low_flat is None:
                    low_flat = flat.lower()
                found = low_flat.find(nt) if len(low_flat) == len(flat) else -1
            else:
                found = flat.find(nt)
                if found < 0 and any(ch.isascii() and ch.isalpha() for ch in nt):
                    if low_flat is None:
                        low_flat = flat.lower()
                    found = low_flat.find(nt) if len(low_flat) == len(flat) else -1
            if found >= 0:
                pos = found
                break
            # 标点隔开的中文标题（如「沙丘：预言」对应「沙丘预言」）：仅当首二字与剩余后缀紧邻出现在文首窗口内
            # 才直接保留文首摘要，免去长文繁简归一，同时防止合集首条「沙丘 (2021)」误截掉后段「沙丘預言」。
            if not nt.isascii() and len(nt) >= 3:
                p = flat.find(nt[:2], 0, head_limit)
                if p >= 0 and flat.find(nt[2:], p + 2, min(head_limit, p + len(nt) + 6)) >= 0:
                    return flat[:width] + "…"
            if norm_flat is None:
                norm_flat = normalize_text(flat) if len(flat) <= 512 else normalize_text_uncached(flat)
            found = norm_flat.find(nt)
            if found >= 0:
                pos = map_norm_offset(flat, norm_flat, found, nt)
                break
    if pos < 0 or pos < head_limit:
        return flat[:width] + "…"
    # 命中点在长正文深处：保留文首 96 字主标题 + 命中上下文窗口，避免丢掉「名称：... 描述：...」头信息
    head_len = min(96, width // 3)
    if head_len == 0:
        start = max(0, pos - width // 2)
        end = min(len(flat), start + width)
        start = max(0, end - width)
        return ("…" if start > 0 else "") + flat[start:end] + ("…" if end < len(flat) else "")
    tail_budget = max(1, width - head_len - 3)
    start = max(head_len, pos - tail_budget // 2)
    end = min(len(flat), start + tail_budget)
    start = max(head_len, end - tail_budget)
    if start <= head_len:
        return flat[:width] + "…"
    return flat[:head_len].rstrip() + " … " + flat[start:end] + ("…" if end < len(flat) else "")


def _all_link_spans(text: str, *, expected_links: int = 0) -> list[tuple[int, int]]:
    """单遍扫出正文内所有链接区间，避免多链接消息 O(M²) 重复正则扫描。

    若 URL + MAGNET + ED2K 已找齐全部链接，跳过昂贵的 50 分支裸域名正则 BARE_PAN_RE。
    """
    spans: list[tuple[int, int]] = []
    low_text: str | None = None
    if "://" in text:
        if "http" in text or "http" in (low_text := text.lower()):
            for m in _URL_SPAN_RE.finditer(text):
                if detect_pan_type(m.group(0)).value != "other":
                    spans.append((m.start(), m.end()))
    if "magnet:" in text or (
        ("t:" in text or "T:" in text)
        and "magnet:" in (low_text if low_text is not None else (low_text := text.lower()))
    ):
        for m in MAGNET_RE.finditer(text):
            spans.append((m.start(), m.end()))
    if "ed2k://" in text or (
        ("k://" in text or "K://" in text)
        and "ed2k://" in (low_text if low_text is not None else (low_text := text.lower()))
    ):
        for m in ED2K_RE.finditer(text):
            spans.append((m.start(), m.end()))
    if (expected_links <= 0 or len(spans) < expected_links) and "." in text and "/" in text:
        for m in BARE_PAN_RE.finditer(text):
            spans.append((m.start(1), m.end(1)))
    if len(spans) > 1:
        spans.sort()
    return spans


def _local_title_with_spans(
    text: str,
    url: str,
    req_terms: tuple[str, ...],
    norm_terms: tuple[str, ...],
    spans: list[tuple[int, int]],
    span_starts: list[int],
    prefix_max_end: list[int],
    span_pos_map: dict[str, int],
    header_matches_kw: bool | None,
    width: int = 300,
) -> str | None:
    pos = span_pos_map.get(url, -1)
    if pos < 0:
        pos = _find_url_pos(text, url)
        if pos < 0:
            return None
    idx = bisect_left(span_starts, pos)
    prev_end = 0
    if idx > 0:
        cand_end = prefix_max_end[idx - 1]
        if cand_end <= pos:
            prev_end = cand_end
        else:
            for _s, e in spans[:idx]:
                if e <= pos and e > prev_end:
                    prev_end = e
    segment = text[prev_end:pos].strip(" \t\n:：-—|｜·,，、")
    if not segment or _is_filler(segment):
        return None
    # 多镜像帖：第 2+ 条链接前只有短宣传提示且不含主题词，而消息头部包含全部主题词 → 回退消息头部
    if prev_end > 0 and len(segment) <= 45 and req_terms and _PROMO_ONLY_CUE.search(segment):
        norm_seg = matching_text(segment)
        if not any(term_present_norm(norm_seg, t) for t in req_terms):
            if header_matches_kw:
                return None
    if segment[-1] in _TRAIL_LABEL_LAST_CHARS or _has_embedded_link(segment):
        segment = _strip_embedded_urls(segment, already_flat=True)
        if not segment:
            return None
    return _fast_excerpt(segment, norm_terms, width) or None


def local_title(text: str, url: str, kw: str, width: int = 300) -> str | None:
    """取链接**紧邻的前文**作为它自己的标题，避免合集帖张冠李戴。"""
    pos = _find_url_pos(text, url)
    if pos < 0:
        return None
    spans = _all_link_spans(text[:pos])
    prev_end = max((e for _, e in spans if e <= pos), default=0)
    first_link_pos = spans[0][0] if spans else pos
    segment = text[prev_end:pos].strip(" \t\n:：-—|｜·,，、")
    if not segment or _is_filler(segment):
        return None
    if prev_end > 0 and len(segment) <= 45 and kw and _PROMO_ONLY_CUE.search(segment):
        required = query_info(kw).required
        if required and not any(term_present(segment, t) for t in required):
            header = text[:first_link_pos]
            if header and all(term_present(header, t) for t in required):
                return None
    if segment[-1] in _TRAIL_LABEL_LAST_CHARS or _has_embedded_link(segment):
        segment = _strip_embedded_urls(segment)
        if not segment:
            return None
    return excerpt(segment, kw, width) or None


def rows_to_hits(
    rows: list[dict],
    kw: str = "",
    local_title_fn: Callable[[str, str, str], str | None] | None = None,
) -> list[RawHit]:
    """将 TgIndex.search() 返回的行列表转为 RawHit 列表（供 adapters/ops/eval 共用）。

    优化：
      1. 默认路径对每条消息仅扫描一次链接位置（O(M) 而非 O(M²)），按需跳过 BARE_PAN_RE；
      2. 预解析查询词 + 惰性 fallback，避免每条消息重复 split / excerpt / OpenCC；
      3. 剥离回退标题中残留的裸链接与末尾空网盘标签，同时保持完整返回全部链接的纯契约。
    """
    use_fast = local_title_fn is None
    req_terms = query_info(kw).required if kw else ()
    has_cjk_req = bool(req_terms and any(_CJK_CHAR_RE.search(t) for t in req_terms))
    raw_terms = (subject_terms(kw) or query_terms(kw)) if kw else []
    norm_terms = tuple(nt for t in raw_terms if (nt := normalize_text(t)))
    hits: list[RawHit] = []
    hits_append = hits.append
    fast_construct = RawHit.fast_construct

    for row in rows:
        links = row.get("links") or []
        if not links:
            continue
        channel = row["channel"]
        origin = f"https://t.me/{channel}/{row['msg_id']}"
        raw_text = row.get("text") or ""
        full_text = " ".join(raw_text.split()) if raw_text else ""
        posted = _parse_posted_at(row.get("posted_at"))
        source = f"tg:{channel}"

        if use_fast:
            if len(links) == 1:
                link = links[0]
                url = (link or {}).get("url")
                if not url:
                    continue
                pos = _find_url_pos(full_text, url)
                title = None
                if pos > 0:
                    seg = full_text[:pos].strip(" \t\n:：-—|｜·,，、")
                    if seg and not _is_filler(seg):
                        # 中文查询遇到「纯英文短标题 + URL + 中文正文说明」（如 "Bayesian GAN https://arxiv... 本文讲采样"）：
                        # 保留全文回退标题，避免丢失中文上下文后被跨语言豁免误留。
                        if has_cjk_req and not _CJK_CHAR_RE.search(seg) and _CJK_CHAR_RE.search(full_text, pos):
                            title = None
                        else:
                            if seg[-1] in _TRAIL_LABEL_LAST_CHARS or _has_embedded_link(seg):
                                seg = _strip_embedded_urls(seg, already_flat=True)
                            title = _fast_excerpt(seg, norm_terms, 300) or None if seg else None
                if not title:
                    title = _fast_excerpt(_strip_embedded_urls(full_text, already_flat=True), norm_terms, 300) or None
                pwd = link.get("pwd")
                if not pwd and ("?" in url or "#" in url or "&" in url):
                    pwd = pwd_from_url(url)
                hits_append(
                    fast_construct(
                        source=source,
                        kind="tg",
                        url=url,
                        pwd=pwd,
                        title=title,
                        shared_at=posted,
                        origin=origin,
                    )
                )
                continue

            _fallback_done = False
            _fallback_val: str | None = None
            spans = _all_link_spans(full_text, expected_links=len(links))
            span_starts = [s for s, _ in spans]
            span_pos_map: dict[str, int] = {}
            prefix_max_end: list[int] = []
            cur_max = 0
            for s, e in spans:
                span_pos_map.setdefault(full_text[s:e], s)
                if e > cur_max:
                    cur_max = e
                prefix_max_end.append(cur_max)
            first_link_pos = spans[0][0] if spans else len(full_text)
            header_matches_kw: bool | None = None
            row_items: list[tuple[dict, str, str | None]] = []
            for link in links:
                url = (link or {}).get("url")
                if not url:
                    continue
                if header_matches_kw is None and req_terms:
                    header = full_text[:first_link_pos]
                    if header:
                        norm_header = matching_text(header)
                        header_matches_kw = all(term_present_norm(norm_header, t) for t in req_terms)
                    else:
                        header_matches_kw = False
                lt = _local_title_with_spans(
                    full_text, url, req_terms, norm_terms, spans, span_starts,
                    prefix_max_end, span_pos_map, header_matches_kw,
                )
                row_items.append((link, url, lt))

            # 中文查询在多链接合集帖中防串台：若同一帖里有 ≥2 个独立局部标题且帖子含中文条目，
            # 跳过同帖里其他纯英文无关条目的局部标题（如《刺客信条》合集混入 Raised.by.Wolves，
            # 或电商合集混入 python / PS+AE），防止其借跨语言豁免漏进最终结果。
            drop_ascii_siblings = False
            if has_cjk_req and len(row_items) >= 2:
                distinct_lt = {lt for _, _, lt in row_items if lt}
                if len(distinct_lt) >= 2:
                    drop_ascii_siblings = any(_CJK_CHAR_RE.search(lt) for lt in distinct_lt)

            for link, url, lt in row_items:
                if drop_ascii_siblings and lt and not _CJK_CHAR_RE.search(lt):
                    continue
                if lt:
                    title = lt
                else:
                    if not _fallback_done:
                        _fallback_val = _fast_excerpt(
                            _strip_embedded_urls(full_text, already_flat=True), norm_terms, 300
                        ) or None
                        _fallback_done = True
                    title = _fallback_val
                pwd = link.get("pwd")
                if not pwd and ("?" in url or "#" in url or "&" in url):
                    pwd = pwd_from_url(url)
                hits_append(
                    fast_construct(
                        source=source,
                        kind="tg",
                        url=url,
                        pwd=pwd,
                        title=title,
                        shared_at=posted,
                        origin=origin,
                    )
                )
            continue

        # 自定义 local_title_fn 兼容路径
        fallback = _fast_excerpt(_strip_embedded_urls(full_text, already_flat=True), norm_terms, 300) or None
        for link in links:
            try:
                url = (link or {}).get("url")
                if not url:
                    continue
                title = local_title_fn(full_text, url, kw) or fallback
                hits.append(
                    RawHit(
                        source=source,
                        kind="tg",
                        url=url,
                        pwd=(link.get("pwd") or pwd_from_url(url)),
                        title=title,
                        shared_at=posted,
                        origin=origin,
                    )
                )
            except Exception:  # noqa: BLE001
                continue
    return hits


_CHANNELS_CACHE: dict[str, tuple[int, int, tuple[str, ...]]] = {}


def invalidate_channels_cache(path: str | Path | None = None) -> None:
    if path is None:
        _CHANNELS_CACHE.clear()
    else:
        _CHANNELS_CACHE.pop(str(Path(path).resolve()), None)


def load_channels(path: str | Path | None = None) -> list[str]:
    """读取频道清单（# 注释、空行忽略），按小写去重、保留第一次出现的写法（按 mtime+size 缓存）。"""
    file = Path(path) if path is not None else _default_channels_file()
    try:
        st = file.stat()
    except OSError:
        return []
    key = str(file.resolve())
    cached = _CHANNELS_CACHE.get(key)
    if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return list(cached[2])
    out: list[str] = []
    seen: set[str] = set()
    for line in file.read_text(encoding="utf-8").splitlines():
        name = line.split("#", 1)[0].strip().lstrip("@")
        if name and name.lower() not in seen:
            seen.add(name.lower())
            out.append(name)
    if len(_CHANNELS_CACHE) > 8:
        _CHANNELS_CACHE.clear()
    _CHANNELS_CACHE[key] = (st.st_mtime_ns, st.st_size, tuple(out))
    return out


def parse_channel_page(html: str, channel: str) -> list[TgMessage]:
    """解析 t.me/s/<channel> 页面里的消息。"""
    marks = list(_POST_RE.finditer(html))
    if not marks:
        return []

    out: list[TgMessage] = []
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(html)
        slice_ = html[m.start():end]

        text_m = _TEXT_RE.search(slice_)
        raw_text = text_m.group(1) if text_m else ""
        plain = " ".join(html_to_text(raw_text).split())

        # 链接：正文 href 里和纯文本里都要抓
        links: list[dict] = []
        seen: set[str] = set()
        for hit in (
            extract_from_text(raw_text, source=f"tg:{channel}", kind="tg")
            + extract_from_text(plain, source=f"tg:{channel}", kind="tg")
        ):
            if hit.url in seen:
                continue
            seen.add(hit.url)
            links.append({"url": hit.url, "pwd": hit.pwd})
        if not links:
            # 兜底：消息里可能只有裸链接，没有 message_text 块
            for raw in URL_RE.findall(slice_):
                decoded = html_mod.unescape(raw).rstrip("。，、；;!！?？'\"")
                if detect_pan_type(decoded).value == "other" or decoded in seen:
                    continue
                seen.add(decoded)
                links.append({"url": decoded, "pwd": pwd_from_url(decoded)})

        if not plain and not links:
            continue

        time_m = _TIME_RE.search(slice_)
        out.append(
            TgMessage(
                channel=channel or m.group(1),
                msg_id=int(m.group(2)),
                posted_at=time_m.group(1) if time_m else None,
                text=plain[:4000],
                links=links,
            )
        )
    return out


__all__ = [
    "DEFAULT_CHANNELS_FILE",
    "TgMessage",
    "load_channels",
    "local_title",
    "parse_channel_page",
    "rows_to_hits",
]
