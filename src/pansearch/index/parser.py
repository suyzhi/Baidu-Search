"""Telegram 频道清单读取与 t.me/s/<channel> 页面解析。"""

from __future__ import annotations

import html as html_mod
import re
from dataclasses import dataclass, field
from pathlib import Path

from ..core.config import CONFIG_DIR
from ..parsing.extract import extract_from_text, html_to_text
from ..parsing.normalize import URL_RE, detect_pan_type, pwd_from_url

DEFAULT_CHANNELS_FILE = CONFIG_DIR / "tg_channels.txt"

_POST_RE = re.compile(r'data-post="([^"/]+)/(\d+)"')
_TEXT_RE = re.compile(
    r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>\s*(?:<div|<span|</div>)', re.S
)
_TIME_RE = re.compile(r'<time[^>]*datetime="([^"]+)"')


@dataclass
class TgMessage:
    channel: str
    msg_id: int
    posted_at: str | None
    text: str
    links: list[dict] = field(default_factory=list)


def load_channels(path: str | Path | None = None) -> list[str]:
    """读取频道清单（# 注释、空行忽略）。

    t.me 频道名不区分大小写，按小写去重、保留第一次出现的写法。原来只做精确去重，
    清单里 `Quark_Movies` / `quark_movies` 这类 9 对重复会被当成两个频道各抓一遍；
    归并频道键时两行互相覆盖深挖游标，每轮都从最新页重翻 100 页（09-28 起每小时
    3600 多次请求、索引几乎不增长）。
    """
    file = Path(path or DEFAULT_CHANNELS_FILE)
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
    """解析 t.me/s/<channel> 页面里的消息。

    频道名一律用**我们请求的那个**（`channel` 参数），不用 `data-post` 里的：
      * 页面里的 data-post 大小写/别名可能与配置不一致
        （实测 data-post 是 `Baidu_Netdisk`，配置写的是 `Baidu_netdisk`），
        照抄会让消息存到另一个键下、频道统计显示 0 条；
      * 转发消息的 data-post 指向**原频道**，照抄会把归属搞乱。
    """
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


__all__ = ["DEFAULT_CHANNELS_FILE", "TgMessage", "load_channels", "parse_channel_page"]
