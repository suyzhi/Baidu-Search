"""技术社区 / 开源 Issue / 博客网盘直采适配器。

覆盖传统网盘聚合站与 TG 频道之外的真实网盘分享产地：
  * GitHub Issues Search API（开源项目/教程/资料共享 Issue，含百度/夸克/阿里/GDrive）
  * Gitee Issues Search API（国内开源社区资料共享 Issue）
  * V2EX（SoV2EX 检索 + 热门相关帖回复直采，回复区常附真实网盘分享）
  * CSDN 博客搜索 API + 相关性闸门正文抓取（软件/教程/电子书网盘主力产地）
  * 掘金文章搜索 API + 相关性闸门正文抓取（前端/后端/AI/设计教程网盘产地）

安全与性能边界：
  * 仅保留真正的网盘 / 磁力 / 电驴链接（剔除 PanType.DIRECT 防止把普通仓库/主页当网盘）；
  * 博客文章抓正文前必须通过标题相关性闸门，单次查询每站最多抓 max_articles 篇；
  * GitHub 未认证 Search API 限频 10 次/分钟，内置间隔控制与 403/429 自动冷却；
  * 各子源并发独立执行，单个子源超时或失败不影响其余子源。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import html as html_mod
import os
import re
import time

import httpx

from ..core.config import cfg_bool, cfg_float, cfg_int
from ..core.http import DEFAULT_UA
from ..core.models import PanType, RawHit
from ..parsing.extract import extract_from_text, html_to_text, page_title, parse_time
from ..parsing.normalize import detect_pan_type
from ..parsing.query import query_info, term_present
from .base import Adapter, publish_hits, register

UA = DEFAULT_UA
_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")
_EXCLUDED_TYPES = frozenset({PanType.OTHER, PanType.DIRECT})
_PAN_STRONG_CUES = (
    "pan.baidu", "pan.quark", "alipan", "aliyundrive", "123pan", "123684",
    "115.com", "cloud.189", "drive.uc", "提取码", "访问码", "密码:", "密码：",
)
_PAN_MEDIUM_CUES = ("百度网盘", "百度云", "夸克网盘", "夸克", "阿里云盘", "天翼云盘", "123云盘", "网盘", "云盘")
_PAN_WEAK_CUES = ("下载", "分享", "合集", "安装包", "电子书", "pdf", "epub", "资源")

# 进程级 GitHub / Gitee 未认证 Search 限频状态（pipeline 每次搜索都会新建适配器实例，
# 实例级状态无法跨搜索生效，因此提升为模块级；测试可调 reset_github_state() 复位）
_GITHUB_LAST_CALL: float = 0.0
_GITHUB_COOLDOWN_UNTIL: float = 0.0
_GITEE_COOLDOWN_UNTIL: float = 0.0


def reset_github_state() -> None:
    """复位进程级 GitHub / Gitee 限频与冷却状态（供测试隔离使用）。"""
    global _GITHUB_LAST_CALL, _GITHUB_COOLDOWN_UNTIL, _GITEE_COOLDOWN_UNTIL
    _GITHUB_LAST_CALL = 0.0
    _GITHUB_COOLDOWN_UNTIL = 0.0
    _GITEE_COOLDOWN_UNTIL = 0.0


def _pan_signal_score(title: str | None, desc: str | None = None) -> int:
    """估计帖子/文章携带真实网盘链接的概率，优先把带网盘/提取码线索的页面排进抓页预算。"""
    text = f"{title or ''} {desc or ''}".lower()
    if not text.strip():
        return 0
    if any(k in text for k in _PAN_STRONG_CUES):
        return 3
    if any(k in text for k in _PAN_MEDIUM_CUES):
        return 2
    if any(k in text for k in _PAN_WEAK_CUES):
        return 1
    return 0


def _build_github_query(kw: str, domain: str = "pan.baidu.com") -> str:
    """构造安全的 GitHub Issues 搜索串：
    1. 绝不使用括号 OR 组（实测 GitHub Issues API 不支持，会退化成全站 OR 返回 3 万条噪音）；
    2. 纯数字词（如 2024）必须加引号，防止 GitHub 把它当成 issue #2024 编号匹配。
    """
    tokens = []
    for tok in (kw or "").split():
        clean = tok.strip('"')
        if not clean:
            continue
        if clean.isdigit():
            tokens.append(f'"{clean}"')
        else:
            tokens.append(clean)
    core = " ".join(tokens) if tokens else kw
    return f'{core} "{domain}"'


def _strip_tags(text: str | None) -> str:
    if not text:
        return ""
    cleaned = html_mod.unescape(_TAG_RE.sub("", str(text)))
    return _SPACE_RE.sub(" ", cleaned).strip()


def _parse_epoch_or_time(raw: object) -> datetime | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)) or (isinstance(raw, str) and raw.strip().isdigit()):
        try:
            ts = float(raw)
        except ValueError:
            return None
        if ts <= 0:
            return None
        if ts > 1e11:
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    return parse_time(raw)


def _relevant(text: str | None, kw: str) -> bool:
    """至少命中查询的核心主题词，避免把无关热榜/模板帖拉进来。"""
    if not text:
        return False
    info = query_info(kw)
    terms = info.required or info.terms
    if not terms:
        return False
    return any(term_present(text, t) for t in terms)


def _extract_pan_hits(
    text: str,
    *,
    source: str,
    kind: str,
    origin: str | None = None,
    title: str | None = None,
    shared_at: object = None,
) -> list[RawHit]:
    if not text:
        return []
    raw_hits = extract_from_text(
        text,
        source=source,
        kind=kind,
        origin=origin,
        title=title,
        shared_at=shared_at,
    )
    out: list[RawHit] = []
    seen: set[str] = set()
    for hit in raw_hits:
        if hit.url in seen:
            continue
        if detect_pan_type(hit.url) in _EXCLUDED_TYPES:
            continue
        seen.add(hit.url)
        out.append(hit)
    return out


def _extract_from_html_page(
    html: str,
    *,
    source: str,
    kind: str,
    origin: str,
    title: str | None = None,
    shared_at: object = None,
) -> list[RawHit]:
    """同时扫描可见正文与原始 HTML（含 SSR 转义斜杠），保留 href 链接并尽量配对正文里的提取码。"""
    effective_title = title or page_title(html)
    plain = html_to_text(html)
    # 兼容 Nuxt/Next SSR JSON 里的 https:\/\/pan.baidu.com\/s\/... 与 \u002F
    unescaped_html = html.replace("\\u002F", "/").replace("\\u002f", "/").replace("\\/", "/")
    hits_plain = _extract_pan_hits(
        plain,
        source=source,
        kind=kind,
        origin=origin,
        title=effective_title,
        shared_at=shared_at,
    )
    hits_raw = _extract_pan_hits(
        unescaped_html,
        source=source,
        kind=kind,
        origin=origin,
        title=effective_title,
        shared_at=shared_at,
    )
    merged: dict[str, RawHit] = {}
    for h in hits_plain:
        merged[h.url] = h
    for h in hits_raw:
        existing = merged.get(h.url)
        if existing is None:
            merged[h.url] = h
        elif not existing.pwd and h.pwd:
            merged[h.url] = existing.model_copy(update={"pwd": h.pwd})
    return list(merged.values())


@register
class CommunityAdapter(Adapter):
    """技术社区网盘分享直采适配器（GitHub / Gitee / V2EX / CSDN / 掘金）。"""

    name = "community"
    kind = "community"
    primary_only = True

    def __init__(self, cfg: dict | None = None) -> None:
        super().__init__(cfg)
        self.enable_github = cfg_bool(self.cfg, "github", True)
        self.enable_gitee = cfg_bool(self.cfg, "gitee", True)
        self.enable_v2ex = cfg_bool(self.cfg, "v2ex", True)
        self.enable_csdn = cfg_bool(self.cfg, "csdn", True)
        self.enable_juejin = cfg_bool(self.cfg, "juejin", True)
        self.api_timeout = cfg_float(self.cfg, "api_timeout", 8.0)
        self.page_timeout = cfg_float(self.cfg, "page_timeout", 8.0)
        self.max_articles = max(0, cfg_int(self.cfg, "max_articles", 5))
        self.max_v2ex_replies = max(0, cfg_int(self.cfg, "max_v2ex_replies", 5))
        self.max_gitee_comments = max(0, cfg_int(self.cfg, "max_gitee_comments", 3))
        self.page_concurrency = max(1, cfg_int(self.cfg, "page_concurrency", 6))
        self.github_min_interval = max(0.0, cfg_float(self.cfg, "github_min_interval", 6.0))
        self.github_cooldown = max(5.0, cfg_float(self.cfg, "github_cooldown", 60.0))
        self.gitee_cooldown = max(5.0, cfg_float(self.cfg, "gitee_cooldown", 120.0))
        raw_domains = self.cfg.get("github_domains")
        if isinstance(raw_domains, (list, tuple)) and raw_domains:
            self.github_domains: tuple[str, ...] = tuple(str(d).strip() for d in raw_domains if str(d).strip())
        elif os.environ.get("GITHUB_TOKEN"):
            self.github_domains = ("pan.baidu.com", "pan.quark.cn", "alipan.com")
        else:
            self.github_domains = ("pan.baidu.com", "pan.quark.cn")
        self._page_sem = asyncio.Semaphore(self.page_concurrency)
        self.rate_limited: set[str] = set()

    async def search(self, kw: str, client: httpx.AsyncClient) -> list[RawHit]:
        kw = (kw or "").strip()
        if not kw:
            return []
        self.rate_limited.clear()

        tasks = []
        if self.enable_github:
            tasks.append(self._search_github(kw, client))
        if self.enable_gitee:
            tasks.append(self._search_gitee(kw, client))
        if self.enable_v2ex:
            tasks.append(self._search_v2ex(kw, client))
        if self.enable_csdn:
            tasks.append(self._search_csdn(kw, client))
        if self.enable_juejin:
            tasks.append(self._search_juejin(kw, client))
        if not tasks:
            return []

        results = await asyncio.gather(*tasks, return_exceptions=True)
        merged: dict[str, RawHit] = {}
        for batch in results:
            if isinstance(batch, BaseException):
                continue
            for hit in batch:
                existing = merged.get(hit.url)
                if existing is None:
                    merged[hit.url] = hit
                elif not existing.pwd and hit.pwd:
                    merged[hit.url] = existing.model_copy(update={"pwd": hit.pwd})
        return list(merged.values())

    # ------------------------------------------------------------------ GitHub Issues
    async def _search_github(self, kw: str, client: httpx.AsyncClient) -> list[RawHit]:
        global _GITHUB_LAST_CALL, _GITHUB_COOLDOWN_UNTIL

        now = time.monotonic()
        if now < _GITHUB_COOLDOWN_UNTIL:
            self.rate_limited.add("github")
            return []

        if self.github_min_interval > 0 and _GITHUB_LAST_CALL > 0:
            target = _GITHUB_LAST_CALL + self.github_min_interval
            if target > now:
                _GITHUB_LAST_CALL = target
                await asyncio.sleep(min(target - now, self.github_min_interval))
            else:
                _GITHUB_LAST_CALL = now
        else:
            _GITHUB_LAST_CALL = now

        if time.monotonic() < _GITHUB_COOLDOWN_UNTIL:
            self.rate_limited.add("github")
            return []

        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "pansearch/1.0",
        }
        gh_token = os.environ.get("GITHUB_TOKEN", "").strip()
        if gh_token:
            headers["Authorization"] = f"Bearer {gh_token}"

        hits: list[RawHit] = []
        seen_issues: set[str] = set()
        seen_urls: set[str] = set()
        for domain in self.github_domains:
            if time.monotonic() < _GITHUB_COOLDOWN_UNTIL:
                self.rate_limited.add("github")
                break
            try:
                resp = await client.get(
                    "https://api.github.com/search/issues",
                    params={
                        "q": _build_github_query(kw, domain=domain),
                        "per_page": 15,
                    },
                    headers=headers,
                    timeout=self.api_timeout,
                )
            except httpx.HTTPError:
                continue

            if resp.status_code in (403, 429):
                self.rate_limited.add("github")
                cooldown = self.github_cooldown
                ra = resp.headers.get("retry-after")
                if ra and ra.strip().isdigit():
                    cooldown = max(10.0, min(180.0, float(ra.strip())))
                _GITHUB_COOLDOWN_UNTIL = time.monotonic() + cooldown
                break
            if resp.status_code != 200:
                continue
            _GITHUB_LAST_CALL = time.monotonic()
            rem = resp.headers.get("x-ratelimit-remaining")
            if rem is not None and rem.strip() == "0":
                reset_hdr = resp.headers.get("x-ratelimit-reset")
                wait = self.github_cooldown
                if reset_hdr and reset_hdr.strip().isdigit():
                    wait = max(5.0, min(180.0, float(int(reset_hdr.strip()) - time.time())))
                _GITHUB_COOLDOWN_UNTIL = max(_GITHUB_COOLDOWN_UNTIL, time.monotonic() + wait)
            try:
                payload = resp.json()
            except ValueError:
                continue
            items = payload.get("items") if isinstance(payload, dict) else None
            if not isinstance(items, list):
                continue

            for item in items:
                if not isinstance(item, dict):
                    continue
                origin = str(item.get("html_url") or "") or None
                if origin and origin in seen_issues:
                    continue
                if origin:
                    seen_issues.add(origin)
                title = str(item.get("title") or "").strip()[:300] or None
                body = str(item.get("body") or "")
                title_ok = _relevant(title, kw)
                if not title_ok and not _relevant(body[:800], kw):
                    continue
                shared_at = parse_time(item.get("created_at"))
                extracted = _extract_pan_hits(
                    f"{title or ''}\n{body}",
                    source="community:github",
                    kind=self.kind,
                    origin=origin,
                    title=title,
                    shared_at=shared_at,
                )
                for h in extracted:
                    # Google Drive 常被用于与主题无关的账单/报错截图附件：标题未命中关键词时跳过 GDrive
                    if not title_ok and detect_pan_type(h.url) is PanType.GDRIVE:
                        continue
                    if h.url in seen_urls:
                        continue
                    seen_urls.add(h.url)
                    hits.append(h)
        return publish_hits(hits)

    # ------------------------------------------------------------------ Gitee Issues
    async def _search_gitee(self, kw: str, client: httpx.AsyncClient) -> list[RawHit]:
        global _GITEE_COOLDOWN_UNTIL
        if time.monotonic() < _GITEE_COOLDOWN_UNTIL:
            self.rate_limited.add("gitee")
            return []
        # 实测 Gitee Issues Search API 将空格视为 OR 检索且对单次 per_page>=20 偶发 500；
        # 并发检索「百度网盘」与「网盘/pan.baidu.com」并跟进相关 Issue 的评论区以提高召回。
        queries = (f"{kw} 百度网盘", f"{kw} pan.baidu.com")
        gitee_token = os.environ.get("GITEE_TOKEN", "").strip()
        items: list[dict] = []
        seen_ids: set[str] = set()
        for q in queries:
            params: dict[str, object] = {"q": q, "per_page": 15}
            if gitee_token:
                params["access_token"] = gitee_token
            try:
                resp = await client.get(
                    "https://gitee.com/api/v5/search/issues",
                    params=params,
                    headers={"User-Agent": UA, "Accept": "application/json"},
                    timeout=self.api_timeout,
                )
            except httpx.HTTPError:
                continue
            if resp.status_code in (403, 429):
                self.rate_limited.add("gitee")
                _GITEE_COOLDOWN_UNTIL = max(_GITEE_COOLDOWN_UNTIL, time.monotonic() + self.gitee_cooldown)
                break
            if resp.status_code != 200:
                continue
            _GITHUB_LAST_CALL = time.monotonic()
            rem = resp.headers.get("x-ratelimit-remaining")
            if rem is not None and rem.strip() == "0":
                reset_hdr = resp.headers.get("x-ratelimit-reset")
                wait = self.github_cooldown
                if reset_hdr and reset_hdr.strip().isdigit():
                    wait = max(5.0, min(180.0, float(int(reset_hdr.strip()) - time.time())))
                _GITHUB_COOLDOWN_UNTIL = max(_GITHUB_COOLDOWN_UNTIL, time.monotonic() + wait)
            try:
                batch = resp.json()
            except ValueError:
                continue
            if not isinstance(batch, list):
                continue
            for item in batch:
                if not isinstance(item, dict):
                    continue
                uid = str(item.get("html_url") or item.get("id") or "")
                if uid and uid in seen_ids:
                    continue
                if uid:
                    seen_ids.add(uid)
                items.append(item)

        if not items:
            return []

        hits: list[RawHit] = []
        comment_candidates: list[tuple[int, int, str, str | None, str | None, datetime | None]] = []
        for idx, item in enumerate(items):
            title = str(item.get("title") or "").strip()[:300] or None
            body = str(item.get("body") or "")
            if not _relevant(f"{title or ''} {body[:800]}", kw):
                continue
            origin = str(item.get("html_url") or "") or None
            shared_at = parse_time(item.get("created_at"))
            body_hits = _extract_pan_hits(
                f"{title or ''}\n{body}",
                source="community:gitee",
                kind=self.kind,
                origin=origin,
                title=title,
                shared_at=shared_at,
            )
            hits.extend(body_hits)
            comments_url = str(item.get("comments_url") or "").strip()
            comments_cnt = item.get("comments")
            if (
                comments_url
                and self.max_gitee_comments > 0
                and (comments_cnt is None or (isinstance(comments_cnt, int) and comments_cnt > 0))
            ):
                comment_candidates.append(
                    (-_pan_signal_score(title, body[:400]), idx, comments_url, origin, title, shared_at)
                )

        if comment_candidates:
            comment_candidates.sort(key=lambda c: (c[0], c[1]))
            picked = comment_candidates[: self.max_gitee_comments]
            batches = await asyncio.gather(
                *(
                    self._fetch_gitee_comments(curl, origin, title, ts, client)
                    for _, _, curl, origin, title, ts in picked
                ),
                return_exceptions=True,
            )
            for batch in batches:
                if not isinstance(batch, BaseException):
                    hits.extend(batch)
        return publish_hits(hits)

    async def _fetch_gitee_comments(
        self,
        comments_url: str,
        origin: str | None,
        title: str | None,
        fallback_time: datetime | None,
        client: httpx.AsyncClient,
    ) -> list[RawHit]:
        async with self._page_sem:
            try:
                resp = await client.get(
                    comments_url,
                    headers={"User-Agent": UA, "Accept": "application/json"},
                    timeout=self.page_timeout,
                )
            except httpx.HTTPError:
                return []
        if resp.status_code != 200:
            return []
        try:
            comments = resp.json()
        except ValueError:
            return []
        if not isinstance(comments, list):
            return []
        out: list[RawHit] = []
        for cm in comments:
            if not isinstance(cm, dict):
                continue
            body = str(cm.get("body") or "")
            if not body:
                continue
            ts = parse_time(cm.get("created_at")) or fallback_time
            out.extend(
                _extract_pan_hits(
                    body,
                    source="community:gitee",
                    kind=self.kind,
                    origin=origin,
                    title=title,
                    shared_at=ts,
                )
            )
        return out

    # ------------------------------------------------------------------ V2EX (SoV2EX + 回复)
    async def _search_v2ex(self, kw: str, client: httpx.AsyncClient) -> list[RawHit]:
        # 实测 SoV2EX 仅搜「{kw} 网盘」常命中泛讨论帖（如“百度网盘 API SDK”），
        # 并发加上「{kw} pan.baidu.com」与「{kw} 提取码」可直击真实资源分享帖与回复楼。
        queries = (f"{kw} pan.baidu.com", f"{kw} 提取码", f"{kw} 网盘")

        async def _query_one(q: str) -> list[dict]:
            try:
                resp = await client.get(
                    "https://www.sov2ex.com/api/search",
                    params={"q": q, "size": 15},
                    headers={"User-Agent": UA, "Accept": "application/json"},
                    timeout=self.api_timeout,
                )
            except httpx.HTTPError:
                return []
            if resp.status_code != 200:
                return []
            try:
                payload = resp.json()
            except ValueError:
                return []
            raw_hits = payload.get("hits") if isinstance(payload, dict) else None
            return raw_hits if isinstance(raw_hits, list) else []

        query_batches = await asyncio.gather(*(_query_one(q) for q in queries), return_exceptions=True)
        raw_hits: list[dict] = []
        seen_tids: set[int] = set()
        for batch in query_batches:
            if isinstance(batch, BaseException):
                continue
            for entry in batch:
                if not isinstance(entry, dict):
                    continue
                src = entry.get("_source")
                if not isinstance(src, dict):
                    continue
                tid = src.get("id")
                if isinstance(tid, int):
                    if tid in seen_tids:
                        continue
                    seen_tids.add(tid)
                raw_hits.append(entry)

        if not raw_hits:
            return []

        hits: list[RawHit] = []
        reply_candidates: list[tuple[int, int, int, str, str | None, datetime | None]] = []
        for idx, entry in enumerate(raw_hits):
            src = entry.get("_source")
            if not isinstance(src, dict):
                continue
            tid = src.get("id")
            title = _strip_tags(src.get("title"))[:300] or None
            content = str(src.get("content") or "")
            if not _relevant(f"{title or ''} {content[:800]}", kw):
                continue
            origin = f"https://www.v2ex.com/t/{tid}" if tid else None
            shared_at = _parse_epoch_or_time(src.get("created"))
            hits.extend(
                _extract_pan_hits(
                    f"{title or ''}\n{content}",
                    source="community:v2ex",
                    kind=self.kind,
                    origin=origin,
                    title=title,
                    shared_at=shared_at,
                )
            )
            replies_cnt = src.get("replies")
            if (
                tid
                and origin
                and self.max_v2ex_replies > 0
                and (replies_cnt is None or (isinstance(replies_cnt, int) and replies_cnt > 0))
            ):
                reply_candidates.append(
                    (-_pan_signal_score(title, content[:400]), idx, int(tid), origin, title, shared_at)
                )

        if reply_candidates:
            reply_candidates.sort(key=lambda item: (item[0], item[1]))
            picked_replies = reply_candidates[: self.max_v2ex_replies]
            reply_batches = await asyncio.gather(
                *(
                    self._fetch_v2ex_replies(tid, origin, title, shared_at, client)
                    for _, _, tid, origin, title, shared_at in picked_replies
                ),
                return_exceptions=True,
            )
            for batch in reply_batches:
                if not isinstance(batch, BaseException):
                    hits.extend(batch)
        return publish_hits(hits)

    async def _fetch_v2ex_replies(
        self,
        topic_id: int,
        origin: str,
        title: str | None,
        fallback_time: datetime | None,
        client: httpx.AsyncClient,
    ) -> list[RawHit]:
        async with self._page_sem:
            try:
                resp = await client.get(
                    "https://www.v2ex.com/api/replies/show.json",
                    params={"topic_id": topic_id},
                    headers={"User-Agent": UA, "Accept": "application/json"},
                    timeout=self.page_timeout,
                )
            except httpx.HTTPError:
                return []
        if resp.status_code != 200:
            return []
        try:
            replies = resp.json()
        except ValueError:
            return []
        if not isinstance(replies, list):
            return []
        out: list[RawHit] = []
        for rep in replies:
            if not isinstance(rep, dict):
                continue
            body = str(rep.get("content") or "")
            if not body:
                continue
            ts = _parse_epoch_or_time(rep.get("created")) or fallback_time
            out.extend(
                _extract_pan_hits(
                    body,
                    source="community:v2ex",
                    kind=self.kind,
                    origin=origin,
                    title=title,
                    shared_at=ts,
                )
            )
        return out

    # ------------------------------------------------------------------ CSDN 博客
    async def _search_csdn(self, kw: str, client: httpx.AsyncClient) -> list[RawHit]:
        queries = (f"{kw} 百度网盘", f"{kw} 夸克网盘")

        async def _query_one(q: str) -> list[dict]:
            try:
                resp = await client.get(
                    "https://so.csdn.net/api/v3/search",
                    params={"q": q, "t": "blog", "p": 1, "s": 0, "platform": "pc"},
                    headers={"User-Agent": UA, "Referer": "https://so.csdn.net/", "Accept": "application/json"},
                    timeout=self.api_timeout,
                )
            except httpx.HTTPError:
                return []
            if resp.status_code != 200:
                return []
            try:
                payload = resp.json()
            except ValueError:
                return []
            res = payload.get("result_vos") if isinstance(payload, dict) else None
            return res if isinstance(res, list) else []

        q_batches = await asyncio.gather(*(_query_one(q) for q in queries), return_exceptions=True)
        items: list[dict] = []
        for batch in q_batches:
            if not isinstance(batch, BaseException):
                items.extend(batch)
        if not items:
            return []

        hits: list[RawHit] = []
        pages: list[tuple[int, int, str, str | None, datetime | None]] = []
        seen_urls: set[str] = set()
        for idx, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            title = _strip_tags(item.get("title"))[:300] or None
            desc = _strip_tags(item.get("description") or item.get("body"))
            url = str(item.get("url") or "").strip()
            shared_at = _parse_epoch_or_time(item.get("create_time_str") or item.get("create_time"))
            if _relevant(f"{title or ''} {desc}", kw):
                hits.extend(
                    _extract_pan_hits(
                        f"{title or ''}\n{desc}",
                        source="community:csdn",
                        kind=self.kind,
                        origin=url or None,
                        title=title,
                        shared_at=shared_at,
                    )
                )
            if (
                url
                and url.startswith(("https://blog.csdn.net/", "http://blog.csdn.net/"))
                and url not in seen_urls
                and _relevant(title, kw)
                and self.max_articles > 0
            ):
                seen_urls.add(url)
                pages.append((-_pan_signal_score(title, desc), idx, url, title, shared_at))

        if pages:
            pages.sort(key=lambda item: (item[0], item[1]))
            picked_pages = pages[: self.max_articles]
            batches = await asyncio.gather(
                *(
                    self._fetch_article_page(
                        url, source="community:csdn", title=title, shared_at=ts, client=client
                    )
                    for _, _, url, title, ts in picked_pages
                ),
                return_exceptions=True,
            )
            for batch in batches:
                if not isinstance(batch, BaseException):
                    hits.extend(batch)
        return publish_hits(hits)

    # ------------------------------------------------------------------ 掘金文章
    async def _search_juejin(self, kw: str, client: httpx.AsyncClient) -> list[RawHit]:
        # 并发检索「百度网盘」与「夸克网盘」，覆盖多网盘教程/电子书分享
        queries = (f"{kw} 百度网盘", f"{kw} 夸克网盘")

        async def _query_one(q: str) -> list[dict]:
            try:
                resp = await client.post(
                    "https://api.juejin.cn/search_api/v1/search",
                    json={
                        "key_word": q,
                        "id_type": 2,
                        "limit": 10,
                        "cursor": "0",
                        "search_type": 0,
                    },
                    headers={
                        "User-Agent": UA,
                        "Referer": "https://juejin.cn/",
                        "Origin": "https://juejin.cn",
                        "Accept": "application/json",
                    },
                    timeout=self.api_timeout,
                )
            except httpx.HTTPError:
                return []
            if resp.status_code != 200:
                return []
            try:
                payload = resp.json()
            except ValueError:
                return []
            data = payload.get("data") if isinstance(payload, dict) else None
            return data if isinstance(data, list) else []

        q_batches = await asyncio.gather(*(_query_one(q) for q in queries), return_exceptions=True)
        items: list[dict] = []
        for batch in q_batches:
            if not isinstance(batch, BaseException):
                items.extend(batch)
        if not items:
            return []

        hits: list[RawHit] = []
        pages: list[tuple[int, int, str, str, str | None, datetime | None]] = []
        seen_ids: set[str] = set()
        for idx, entry in enumerate(items):
            if not isinstance(entry, dict):
                continue
            model = entry.get("result_model")
            info = model.get("article_info") if isinstance(model, dict) else None
            if not isinstance(info, dict):
                continue
            aid = str(info.get("article_id") or "").strip()
            if not aid or aid in seen_ids:
                continue
            seen_ids.add(aid)
            title = _strip_tags(info.get("title"))[:300] or None
            brief = _strip_tags(info.get("brief_content"))
            post_url = f"https://juejin.cn/post/{aid}"
            shared_at = _parse_epoch_or_time(info.get("ctime"))
            if _relevant(f"{title or ''} {brief}", kw):
                hits.extend(
                    _extract_pan_hits(
                        f"{title or ''}\n{brief}",
                        source="community:juejin",
                        kind=self.kind,
                        origin=post_url,
                        title=title,
                        shared_at=shared_at,
                    )
                )
            if _relevant(title, kw) and self.max_articles > 0:
                pages.append((-_pan_signal_score(title, brief), idx, aid, post_url, title, shared_at))

        if pages:
            pages.sort(key=lambda item: (item[0], item[1]))
            picked_pages = pages[: self.max_articles]
            batches = await asyncio.gather(
                *(
                    self._fetch_juejin_article(
                        aid, post_url, title=title, shared_at=ts, client=client
                    )
                    for _, _, aid, post_url, title, ts in picked_pages
                ),
                return_exceptions=True,
            )
            for batch in batches:
                if not isinstance(batch, BaseException):
                    hits.extend(batch)
        return publish_hits(hits)

    async def _fetch_juejin_article(
        self,
        article_id: str,
        post_url: str,
        *,
        title: str | None,
        shared_at: datetime | None,
        client: httpx.AsyncClient,
    ) -> list[RawHit]:
        """优先调用掘金官方正文 JSON API（绕过网页端 argus JS WAF 壳），失败时回退 HTML 抓取。"""
        async with self._page_sem:
            try:
                resp = await client.post(
                    "https://api.juejin.cn/content_api/v1/article/detail",
                    json={"article_id": article_id, "client_type": 2608},
                    headers={
                        "User-Agent": UA,
                        "Referer": post_url,
                        "Origin": "https://juejin.cn",
                        "Accept": "application/json",
                    },
                    timeout=self.page_timeout,
                )
            except httpx.HTTPError:
                resp = None
        if resp is not None and resp.status_code == 200:
            try:
                payload = resp.json()
            except ValueError:
                payload = None
            if isinstance(payload, dict) and payload.get("err_no") == 0:
                data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
                info = data.get("article_info") if isinstance(data.get("article_info"), dict) else {}
                md = str(info.get("mark_content") or "")
                html_body = str(info.get("content") or "")
                eff_title = title or _strip_tags(info.get("title"))[:300] or None
                combined = "\n".join(part for part in (eff_title or "", md, html_body) if part)
                if md or html_body:
                    return _extract_pan_hits(
                        combined,
                        source="community:juejin",
                        kind=self.kind,
                        origin=post_url,
                        title=eff_title,
                        shared_at=shared_at,
                    )
        return await self._fetch_article_page(
            post_url,
            source="community:juejin",
            title=title,
            shared_at=shared_at,
            client=client,
        )

    # ------------------------------------------------------------------ 正文页抓取
    async def _fetch_article_page(
        self,
        url: str,
        *,
        source: str,
        title: str | None,
        shared_at: datetime | None,
        client: httpx.AsyncClient,
    ) -> list[RawHit]:
        async with self._page_sem:
            try:
                resp = await client.get(
                    url,
                    headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"},
                    timeout=self.page_timeout,
                )
            except httpx.HTTPError:
                return []
        if resp.status_code != 200 or not resp.text:
            return []
        return _extract_from_html_page(
            resp.text,
            source=source,
            kind=self.kind,
            origin=url,
            title=title,
            shared_at=shared_at,
        )


__all__ = ["CommunityAdapter", "UA", "reset_github_state"]
