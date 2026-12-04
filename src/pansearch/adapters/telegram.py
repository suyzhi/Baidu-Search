"""C 环：Telegram 频道（本地索引直连）。

不经过任何第三方聚合引擎 —— 直接把频道消息抓进本地 SQLite，再按关键词检索。
好处：不受公共实例限流、可向历史翻页、二次检索毫秒级。

索引是"越用越全"的：每次 crawl 都往历史深处挖，覆盖只增不减。
"""

from __future__ import annotations

import asyncio
import re
import sqlite3

import httpx

from ..core.config import cfg_bool, cfg_float, cfg_int
from ..parsing.extract import excerpt
from ..core.models import RawHit
from ..parsing.normalize import BARE_PAN_RE, MAGNET_RE, URL_RE
from ..parsing.query import matching_text, query_info, term_present
from ..index import (
    TgCrawler,
    TgIndex,
    acquire_readonly,
    load_channels,
    release_readonly,
    rows_to_hits,
)
from .base import Adapter, register


# 链接前文里常见、但不说明"这是什么资源"的词（含常见镜像/转存/防失联宣传语）
_FILLER_WORDS = re.compile(
    # 「提取码: abcd」连同码值一起去掉，码值不是标题内容
    r"(?:提取码|密码|访问码|(?<![a-z])(?:pwd|code))\s*[:：=]?\s*[a-z0-9]{4,6}(?![a-z0-9])|"
    r"手机转存防失联|转存防失联|防失联|失效不补|防和谐|先转存|请转存|尽快转存|保存后观看|"
    r"在线观看|原画观看|备用链接|备用地址|高速下载|免登录|不限速|点我下载|点击下载|点此下载|"
    r"长按复制|复制链接|扫码下载|群内获取|更多资源|关注频道|订阅频道|欢迎关注|投稿联系|"
    r"百度网盘|百度云|百度|夸克网盘|夸克|阿里云盘|阿里|迅雷云盘|迅雷|天翼云盘|天翼|移动云盘|"
    r"123云盘|123网盘|115网盘|uc网盘|磁力链接|磁力|网盘|链接|地址|下载|提取码|"
    r"密码|访问码|分享|资源|备用|点击|打开|复制|转存|手机|主链|备链|镜像|通道|线路|补档|补链|防丢|"
    # 英文词要有词边界：不能把 Xcode、Lucky 拆成 x、lcky
    r"(?<![a-z])(?:uc|pikpak|pwd|code|link|download|app)(?![a-z])"
)
# 多镜像帖里夹在两个网盘链接之间的短宣传/提示文案特征
_PROMO_ONLY_CUE = re.compile(
    r"(?:防失联|转存|失效|防和谐|空间|会员|关注|频道|私信|免责|声明|"
    r"备用|线路|通道|手机|客户端|福利|新用户|点此|补档|不限速|免登录|防丢|扫码)",
    re.I,
)


def _is_filler(segment: str) -> bool:
    """链接前文只有提取码/网盘名/镜像防失联宣传语这类填充时，不能当标题。

    合集帖里常见「夸克 https://… UC https://…」「…?pwd=8888 https://…」
    以及多镜像帖里的「(手机转存防失联) 百度」：前文取出来不含实质片名，
    返回 True 时调用方回退到围绕查询词的消息摘要/消息头部。
    """
    rest = _FILLER_WORDS.sub(" ", matching_text(segment))
    rest = re.sub(r"[\W_\d]+", "", rest)       # 标点、emoji、纯数字
    return len(rest) < 2


@register
class TelegramAdapter(Adapter):
    name = "telegram"
    kind = "tg"
    primary_only = True  # 本地检索已经按主题词 OR 召回，无须重复扫描大索引。

    def __init__(self, cfg=None):
        super().__init__(cfg)
        self._seed_lock = asyncio.Lock()
        self._seed_attempted = False

    @property
    def db_path(self) -> str | None:
        return self.cfg.get("index_path") or None

    def _lookup(self, kw: str) -> tuple[list[dict], bool]:
        try:
            index, ident = acquire_readonly(self.db_path)
        except FileNotFoundError:
            return [], True
        discard = False
        try:
            empty = index.is_empty()
            if empty:
                return [], True
            return index.search(kw, limit=max(1, cfg_int(self.cfg, "max_hits", 400))), False
        except sqlite3.OperationalError:
            discard = True
            return [], index.is_empty()
        finally:
            release_readonly(index, ident, discard=discard)

    async def _lookup_async(self, kw: str) -> tuple[list[dict], bool]:
        """在只读线程里检索本地索引（复用只读连接池热页缓存）；取消/超时立刻中断 SQLite。"""
        active: list[TgIndex] = []
        cancelled = False

        def run() -> tuple[list[dict], bool]:
            if cancelled:
                return [], False
            try:
                idx, ident = acquire_readonly(self.db_path)
            except FileNotFoundError:
                return [], True
            active.append(idx)
            discard = False
            try:
                if cancelled:
                    idx.interrupt()
                    discard = True
                    return [], False
                empty = idx.is_empty()
                if empty:
                    return [], True
                rows = idx.search(kw, limit=max(1, cfg_int(self.cfg, "max_hits", 400)))
                return rows, False
            except sqlite3.OperationalError:
                discard = True
                return [], idx.is_empty()
            finally:
                release_readonly(idx, ident, discard=discard or cancelled)

        task = asyncio.create_task(asyncio.to_thread(run))
        try:
            return await task
        except asyncio.CancelledError:
            cancelled = True
            if active:
                active[0].interrupt()
            raise

    @property
    def auto_index(self) -> bool:
        """索引为空时自动抓一轮最新消息，避免首次使用没有结果。"""
        return cfg_bool(self.cfg, "auto_index", True)

    async def search(self, kw: str, client: httpx.AsyncClient) -> list[RawHit]:
        rows, empty = await self._lookup_async(kw)
        if empty and self.auto_index:
            async with self._seed_lock:
                if not self._seed_attempted:
                    self._seed_attempted = True
                    await self._seed()
            rows, _ = await self._lookup_async(kw)
        return self._to_hits(rows, kw)

    async def _seed(self):
        index = TgIndex(self.db_path)
        try:
            if index.is_empty():
                channels = load_channels(self.cfg.get("channels_file") or None)
                if channels:
                    crawler = TgCrawler(
                        concurrency=max(1, cfg_int(self.cfg, "crawl_concurrency", 12)),
                        timeout=cfg_float(self.cfg, "timeout", 20),
                        index=index,
                    )
                    await crawler.crawl(channels, pages=1)
        finally:
            index.close()

    @staticmethod
    def _find_url_pos(text: str, url: str) -> int:
        pos = text.find(url)
        if pos >= 0:
            return pos
        # 裸域名链接被抽取器补上了 https://（如 "pan.baidu.com/s/1abc"）
        if url.startswith(("https://", "http://")):
            bare = url.split("://", 1)[1]
            pos = text.find(bare)
            if pos >= 0:
                return pos
            pos = text.lower().find(bare.lower())
            if pos >= 0:
                return pos
        return -1

    @staticmethod
    def _local_title(text: str, url: str, kw: str, width: int = 300) -> str | None:
        """取链接**紧邻的前文**作为它自己的标题，而不是整条消息。

        频道里大量是"合集帖"：一条消息列出十几个资源、每个资源名后面跟一个链接。
        前文取到**上一个链接（含 http / magnet / 裸网盘域名）的结尾**为止；
        若前文为空、纯网盘/提取码/镜像宣传填充、或属于多镜像帖里的短宣传提示而消息头部
        明确包含查询主题词，则返回 None，由调用方回退到整条消息摘要/头部。
        """
        pos = TelegramAdapter._find_url_pos(text, url)
        if pos < 0:
            return None
        prev_end = 0
        first_link_pos = pos
        for rx in (URL_RE, MAGNET_RE, BARE_PAN_RE):
            for m in rx.finditer(text, 0, pos):
                if m.start() < first_link_pos:
                    first_link_pos = m.start()
                if m.end() > prev_end:
                    prev_end = m.end()
        segment = text[prev_end:pos].strip(" \t\n:：-—|｜·,，、")
        if not segment or _is_filler(segment):
            return None
        # 多镜像帖：第 2+ 条链接前只有短宣传提示（如 "新用户领1T空间 百度"）且不含主题词，
        # 而消息头部（第 1 条链接前）包含查询的全部主题词 → 回退到消息头部/摘要，避免误删镜像。
        if prev_end > 0 and len(segment) <= 45 and kw and _PROMO_ONLY_CUE.search(segment):
            required = query_info(kw).required
            if required and not any(term_present(segment, t) for t in required):
                header = text[:first_link_pos]
                if header and all(term_present(header, t) for t in required):
                    return None
        return excerpt(segment, kw, width) or None

    @staticmethod
    def _to_hits(rows: list[dict], kw: str = "") -> list[RawHit]:
        """委托 `index.parser.rows_to_hits` 的 O(M) 单遍快速路径（支持多镜像回退与合集隔离）。"""
        return rows_to_hits(rows, kw)


__all__ = ["TelegramAdapter"]
