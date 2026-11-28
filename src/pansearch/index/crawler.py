"""Telegram 频道异步抓取器：抓最新（含缺口续补）与向历史深挖。

网页预览分页（实测可用）：
    https://t.me/s/<channel>                        最新一页（约 20 条）
    https://t.me/s/<channel>?before=<oldest_msg_id> 继续往前翻
"""

from __future__ import annotations

import asyncio
import time

import httpx

from ..core.http import DEFAULT_UA
from .parser import TgMessage, load_channels, parse_channel_page
from .store import _KEEP, TgIndex

UA = DEFAULT_UA

# 最新页连续这么多轮为空（频道失效 / 关闭了网页预览）就暂停抓取，每天再试一次
EMPTY_SKIP_STREAK = 3
EMPTY_RETRY_SECONDS = 24 * 3600


class TgCrawler:
    """并发抓取 TG 频道页面并写入索引。"""

    def __init__(
        self,
        *,
        concurrency: int = 12,
        timeout: float = 20.0,
        index: TgIndex | None = None,
        pages_delay: float = 0.15,
    ):
        self.concurrency = concurrency
        self.timeout = timeout
        self.index = index or TgIndex()
        self.sem = asyncio.Semaphore(concurrency)
        self.pages_delay = pages_delay
        self.stats = {"channels": 0, "pages": 0, "messages": 0, "new": 0, "errors": 0}

    async def _page(
        self, client: httpx.AsyncClient, channel: str, before: int | None
    ) -> tuple[list[TgMessage], str]:
        url = f"https://t.me/s/{channel}" + (f"?before={before}" if before else "")
        last = "ok"
        for attempt in range(2):  # 实测偶发 RemoteProtocolError，重试一次
            async with self.sem:
                try:
                    resp = await client.get(
                        url,
                        headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"},
                    )
                except httpx.HTTPError as exc:
                    last = f"err:{type(exc).__name__}"
                    await asyncio.sleep(0.5 * (attempt + 1))
                    continue
            if resp.status_code != 200:
                last = f"http:{resp.status_code}"
                await asyncio.sleep(0.5 * (attempt + 1))
                continue
            msgs = parse_channel_page(resp.text, channel)
            return msgs, "ok" if msgs else "empty"
        return [], last

    async def _walk(
        self,
        client: httpx.AsyncClient,
        channel: str,
        before: int | None,
        stop_at: int | None,
        pages: int,
    ):
        """从 before（None = 最新页）往历史翻，最多 pages 页；翻到 ≤ stop_at 的消息即停。

        返回 (消息, 用掉的页数, 是否追平 stop_at, 最后一页的状态, 是否已到频道开头)。
        """
        got: list[TgMessage] = []
        used, status, reached, bottom = 0, "ok", False, False
        while used < pages:
            msgs, status = await self._page(client, channel, before)
            used += 1
            self.stats["pages"] += 1
            if not msgs:
                bottom = status == "empty" and before is not None  # 翻过了频道第一条消息
                break
            oldest = min(m.msg_id for m in msgs)
            if before is not None and oldest >= before:
                # t.me 对越界的 before 会回落到最新页：没往前走就说明已到底
                bottom = True
                break
            got.extend(msgs)
            before = oldest
            if stop_at is not None and oldest <= stop_at:
                reached = True
                break
            if self.pages_delay:
                await asyncio.sleep(self.pages_delay)
        return got, used, reached, status, bottom

    def _bump(self, key: str) -> None:
        self.stats[key] = self.stats.get(key, 0) + 1

    async def crawl_channel(
        self,
        client: httpx.AsyncClient,
        channel: str,
        pages: int,
        *,
        deepen: bool = False,
        state: dict | None = None,
    ) -> None:
        if state is None:
            state = self.index.channel_state().get(channel) or {}
        exhausted = None
        top_empty = None  # 频道最新页是否为空（只在请求了最新页时有意义）
        gap = _KEEP
        if deepen:
            before = state.get("oldest_id")
            got, _, _, status, bottom = await self._walk(client, channel, before, None, pages)
            if bottom:
                exhausted = True
            if before is None and status in ("ok", "empty"):
                top_empty = not got
        else:
            got, status, left = [], "ok", pages
            # 抓最新：先补上一轮没追平留下的缺口，补齐后再从最新页翻到已有位置。
            # 原来翻满 N 页还没追平时 newest_id 直接跳到最新，中间那段永远不会再抓。
            gap = (state["gap_hi"], state["gap_lo"]) if state.get("gap_hi") else None
            if gap:
                part, used, reached, status, bottom = await self._walk(
                    client, channel, gap[0], gap[1], pages
                )
                left -= used
                got += part
                if reached or bottom or (not part and status == "empty"):
                    gap = None
                    self._bump("gaps_closed")
                elif part:
                    gap = (min(m.msg_id for m in part), gap[1])
            if gap is None and left > 0:
                known = state.get("newest_id")
                top, _, reached, status, _ = await self._walk(client, channel, None, known, left)
                got += top
                if status in ("ok", "empty"):
                    top_empty = not top
                if reached:
                    self._bump("caught_up")
                elif top and known is not None:
                    gap = (min(m.msg_id for m in top), known)  # 下一轮先补这一段
                    self._bump("gaps_opened")

        new = (0, 0)
        if got:
            new = self.index.upsert_counted(got)
            self.stats["new"] += new[0]
            self.stats["messages"] += len(got)
        elif status.startswith(("err:", "http:")):
            self.stats["errors"] += 1
        self.index.mark_channel(
            channel,
            newest=max((m.msg_id for m in got), default=None),
            oldest=min((m.msg_id for m in got), default=None),
            status=status,
            exhausted=exhausted,
            added=new,
            gap=gap,
            empty=top_empty,
        )
        self.stats["channels"] += 1

    async def crawl(
        self, channels: list[str], pages: int = 1, *, deepen: bool = False
    ) -> dict:
        plan = {ch: pages for ch in channels}
        state = self.index.channel_state()
        now = time.time()
        skipped_empty = 0
        for ch in channels:
            st = state.get(ch) or {}
            if (
                int(st.get("empty_streak") or 0) >= EMPTY_SKIP_STREAK
                and now - float(st.get("last_crawl") or 0) < EMPTY_RETRY_SECONDS
            ):
                plan[ch] = 0
                skipped_empty += 1
        if skipped_empty:
            self.stats["skipped_empty"] = skipped_empty
        if deepen:
            # 深挖按频道产出率分配页数；已挖到底的频道跳过
            skipped = 0
            for ch in channels:
                st = state.get(ch) or {}
                if plan[ch] == 0:
                    continue
                if st.get("exhausted"):
                    plan[ch] = 0
                    skipped += 1
                else:
                    plan[ch] = deepen_pages(
                        pages, int(st.get("msg_count") or 0), st.get("link_count")
                    )
            self.stats["skipped_exhausted"] = skipped
            self.stats["pages_planned"] = sum(plan.values())
        async with httpx.AsyncClient(
            timeout=self.timeout,
            follow_redirects=True,
            http2=True,
            headers={"User-Agent": UA},
        ) as client:
            await asyncio.gather(
                *(
                    self.crawl_channel(client, ch, n, deepen=deepen, state=state.get(ch) or {})
                    for ch, n in plan.items()
                    if n > 0
                ),
                return_exceptions=True,
            )
        return dict(self.stats)


def deepen_pages(pages: int, msg_count: int, link_count: int | None) -> int:
    """按"含链接消息占比"给深挖分配页数。

    频道清单里混着大量闲聊/资讯频道，平均分页数等于把一半预算花在不产出链接的
    历史上。样本太少（<200 条）或旧库还没统计时给满额，避免误杀新频道。
    """
    if pages <= 0:
        return 0
    if link_count is None or msg_count < 200:
        return pages
    ratio = link_count / msg_count
    if ratio >= 0.3:
        return pages
    if ratio >= 0.1:
        return max(1, pages // 2)
    if ratio >= 0.02:
        return max(1, pages // 5)
    return 1


async def ensure_index(
    pages: int = 1, *, deepen: bool = False, concurrency: int = 12
) -> dict:
    """供 CLI / 定时维护调用的抓取便捷入口。"""
    index = TgIndex()
    try:
        channels = load_channels()
        if not channels:
            return {"error": "频道清单为空，请检查 config/tg_channels.txt"}
        moved = index.normalize_channel_keys(channels)
        crawler = TgCrawler(concurrency=concurrency, index=index)
        stats = await crawler.crawl(channels, pages=pages, deepen=deepen)
        if moved:
            stats["rekeyed"] = moved
        return stats
    finally:
        index.close()


__all__ = [
    "EMPTY_RETRY_SECONDS",
    "EMPTY_SKIP_STREAK",
    "TgCrawler",
    "UA",
    "deepen_pages",
    "ensure_index",
]
