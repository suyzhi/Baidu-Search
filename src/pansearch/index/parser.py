"""Telegram 频道清单读取、t.me/s/<channel> 页面解析与索引行→RawHit 转换。"""

from __future__ import annotations

import html as html_mod
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from ..core.config import CONFIG_DIR, config_dir
from ..core.models import RawHit
from ..parsing.extract import excerpt, extract_from_text, html_to_text
from ..parsing.normalize import URL_RE, detect_pan_type, pwd_from_url
from ..parsing.query import matching_text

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

# 链接前文里常见、但不说明"这是什么资源"的词
_FILLER_WORDS = re.compile(
    # 「提取码: abcd」连同码值一起去掉，码值不是标题内容
    r"(?:提取码|密码|访问码|(?<![a-z])(?:pwd|code))\s*[:：=]?\s*[a-z0-9]{4,6}(?![a-z0-9])|"
    r"百度网盘|百度云|百度|夸克网盘|夸克|阿里云盘|阿里|迅雷云盘|迅雷|天翼云盘|天翼|移动云盘|"
    r"123云盘|123网盘|115网盘|uc网盘|磁力链接|磁力|网盘|链接|地址|下载|提取码|"
    r"密码|访问码|分享|资源|备用|点击|打开|复制|"
    # 英文词要有词边界：不能把 Xcode、Lucky 拆成 x、lcky
    r"(?<![a-z])(?:uc|pikpak|pwd|code|link|download)(?![a-z])"
)


@dataclass
class TgMessage:
    channel: str
    msg_id: int
    posted_at: str | None
    text: str
    links: list[dict] = field(default_factory=list)


def _is_filler(segment: str) -> bool:
    """链接前文只有提取码/网盘名这类填充时，不能当标题。"""
    rest = _FILLER_WORDS.sub(" ", matching_text(segment))
    rest = re.sub(r"[\W_\d]+", "", rest)  # 标点、emoji、纯数字
    return len(rest) < 2


def _parse_posted_at(value: object) -> datetime | None:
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


def local_title(text: str, url: str, kw: str, width: int = 300) -> str | None:
    """取链接**紧邻的前文**作为它自己的标题，避免合集帖张冠李戴。"""
    pos = text.find(url)
    if pos < 0:
        return None
    prev_end = 0
    for m in URL_RE.finditer(text, 0, pos):
        prev_end = m.end()
    segment = text[prev_end:pos].strip(" \t\n:：-—|｜·,，、")
    if not segment or _is_filler(segment):
        return None
    return excerpt(segment, kw, width) or None


def rows_to_hits(
    rows: list[dict],
    kw: str = "",
    local_title_fn: Callable[[str, str, str], str | None] | None = None,
) -> list[RawHit]:
    """将 TgIndex.search() 返回的行列表转为 RawHit 列表（供 adapters/ops/eval 共用）。

    优先使用 `local_title_fn`（默认 `local_title`）提取链接紧邻前文；前文为空或全为
    填充词时回退到围绕查询词的消息摘要。
    """
    title_fn = local_title_fn or local_title
    hits: list[RawHit] = []
    for row in rows:
        origin = f"https://t.me/{row['channel']}/{row['msg_id']}"
        full_text = " ".join((row.get("text") or "").split())
        fallback = excerpt(full_text, kw, 300) or None
        posted = _parse_posted_at(row.get("posted_at"))
        links = row.get("links") or []
        if not links:
            continue
        for link in links:
            try:
                url = (link or {}).get("url")
                if not url:
                    continue
                title = title_fn(full_text, url, kw) or fallback
                hits.append(
                    RawHit(
                        source=f"tg:{row['channel']}",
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


def load_channels(path: str | Path | None = None) -> list[str]:
    """读取频道清单（# 注释、空行忽略），按小写去重、保留第一次出现的写法。"""
    file = Path(path) if path is not None else _default_channels_file()
    if not file.exists():
        return []
    out: list[str] = []
    seen: set[str] = set()
    for line in file.read_text(encoding="utf-8").splitlines():
        name = line.split("#", 1)[0].strip().lstrip("@")
        if name and name.lower() not in seen:
            seen.add(name.lower())
            out.append(name)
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
