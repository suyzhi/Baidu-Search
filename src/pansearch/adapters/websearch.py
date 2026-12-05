"""B 环：通用搜索引擎定向检索 —— 捞聚合站索引不到的"野链接"。

两阶段策略（关键）：
  阶段 1  用搜索引擎找到「讨论这个资源的页面」（论坛帖 / 博客 / 资源站）
  阶段 2  抓取这些页面，从中抽取 pan.baidu.com 链接

为什么要两阶段：实测绝大多数搜索引擎**并不索引** `pan.baidu.com/s/xxx` 本身
（Google / Bing / DDG / Mojeek / Startpage / Baidu 对 `site:pan.baidu.com/s`
一律返回 0 条），但它们索引"资源讨论页"，链接就藏在那些页面里。

⚠️ 实测（2026-09-12，关键词「周杰伦」「三体」）：
    brave   直接命中 20 条 ✅ 主力，但频繁 429，需长间隔
    so(360) 偶有直接命中
    google / bing / ddg / mojeek / startpage / baidu -> 0 条，已默认关闭
"""

from __future__ import annotations

import asyncio
import re
import time
import urllib.parse
from urllib.parse import urlparse

import httpx

from ..core.config import cfg_bool, cfg_float, cfg_int
from ..parsing.extract import extract_from_text, html_to_text, page_title
from ..core.models import RawHit
from ..parsing.normalize import URL_RE
from ..parsing.query import query_info, term_present
from ..parsing.routing import classify
from ..core.http import DEFAULT_UA, RateLimiter
from .base import Adapter, publish_hits, register

DEFAULT_ENGINES = {
    # 实测（2026-09）可用性：
    #   bing / duckduckgo-html  200，结果页里直接含 pan.baidu 链接 ✅
    #   brave                   429（长期限流）
    #   so.com                  200 但只有 9.8KB 的反爬空壳页 ❌
    #   startpage/marginalia/searx/yandex/ecosia  200 但零网盘结果或 403 ❌
    "bing": "https://cn.bing.com/search?q={q}",
    "ddg": "https://html.duckduckgo.com/html/?q={q}",
}

DEFAULT_TEMPLATES = [
    "{kw} 百度网盘 OR 夸克网盘",
    "{kw} 网盘 提取码 分享",
]

DEFAULT_ENGLISH_TEMPLATES = [
    "{kw} download OR torrent OR magnet",
    "{kw} 百度网盘 OR 夸克网盘 OR drive",
]

_CJK_RE = re.compile(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]")


def _searxng_categories(kw: str) -> str:
    """按查询垂类为自建 SearXNG 附带专用引擎分类（files/science/music/it）。"""
    verticals = set(classify(kw))
    cats = ["general", "files"]
    if verticals & {"academic"}:
        cats.append("science")
    if verticals & {"music", "audio-tool", "asmr"}:
        cats.append("music")
    if verticals & {"software", "course"}:
        cats.append("it")
    return ",".join(cats)

UA = DEFAULT_UA

# 阶段 2 不该去抓的域名（搜索引擎自身 / 自家 CDN / 统计 / 导航站）
# 注意：不要排除整个 baidu.com —— 贴吧(tieba.baidu.com)正是高价值内容源
_NOISE_HOSTS = (
    "google.", "gstatic.com", "googleapis.com", "googlesyndication",
    "bing.com", "bing.net", "brave.com", "search.brave",
    "so.com", "360.cn", "360.com", "360kan.com", "qhimg.com", "qhmsg.com",
    "www.baidu.com", "baidustatic.com", "bdstatic.com", "hao123.com",
    "duckduckgo.com", "mojeek.com", "startpage.com", "yandex.", "yimg.com",
    "w3.org", "schema.org", "cloudflare.com", "cloudflareinsights",
    "facebook.com", "twitter.com", "x.com", "youtube.com", "doubleclick.net",
    "wikipedia.org", "creativecommons.org", "mozilla.org", "apple.com",
    "alicdn.com", "aliyun.com", "gtimg.com", "qq.com", "sina.com.cn",
    "googletagmanager.com", "google-analytics.com", "cnzz.com", "umeng.com",
)
_NOISE_EXT = (
    ".css", ".js", ".mjs", ".json", ".png", ".jpg", ".jpeg", ".gif", ".svg",
    ".ico", ".woff", ".woff2", ".ttf", ".mp4", ".webp", ".xml", ".txt",
)


# 噪声域名里也要留出口子：这些是**内容页**，正是阶段 2 要抓的东西。
# 实测 mp.weixin.qq.com（公众号文章）与 tieba / zhidao 是"资源贴"的常见落点，
# 但它们挂在 qq.com / baidu.com 这类被整域排除的域名下。
_CONTENT_EXCEPTIONS = ("mp.weixin.qq.com",)


def _is_noise_host(host: str) -> bool:
    if host in _CONTENT_EXCEPTIONS or host.endswith("." + _CONTENT_EXCEPTIONS[0]):
        return False
    """搜索引擎自身 / CDN / 统计站，不该作为"资源讨论页"去抓。

    带点的条目（bing.com / x.com / qq.com）必须按**域名边界**匹配：
    原来的子串匹配会把 "x.com" 匹配到 box.com / netflix.com / linux.com，
    把大量正常内容页当噪声排除 —— 而阶段 2 抓内容页正是召回主力。
    以 "." 结尾或根本没有点的条目（google. / googlesyndication）才按子串。
    """
    for noise in _NOISE_HOSTS:
        if noise.endswith(".") or "." not in noise:
            if noise in host:
                return True
        elif host == noise or host.endswith("." + noise):
            return True
    return False


@register
class WebSearchAdapter(Adapter):
    name = "websearch"
    kind = "websearch"
    primary_only = True        # 8 引擎 × 2 模板并发量大，仅对主查询/等价别名运行

    @property
    def engines(self) -> dict[str, str]:
        return self.cfg.get("engines") or DEFAULT_ENGINES

    @property
    def templates(self) -> list[str]:
        return self.cfg.get("templates") or DEFAULT_TEMPLATES

    @property
    def english_templates(self) -> list[str]:
        return self.cfg.get("english_templates") or []

    def select_templates(self, kw: str) -> list[str]:
        """纯英文/ASCII 查询优先走英文资源模板，中文查询走中文网盘模板。"""
        if kw and not _CJK_RE.search(kw):
            if self.english_templates:
                return self.english_templates
            if "templates" not in self.cfg:
                return DEFAULT_ENGLISH_TEMPLATES
        return self.templates

    def __init__(self, cfg: dict | None = None):
        super().__init__(cfg)
        qps = cfg_float(self.cfg, "rate_limit_qps", 0.5)
        self.limiters = {name: RateLimiter(qps) for name in self.engines}
        self.sem = asyncio.Semaphore(max(1, cfg_int(self.cfg, "concurrency", 2)))
        self.fetch_pages = cfg_bool(self.cfg, "fetch_result_pages", True)
        self.max_pages = max(0, cfg_int(self.cfg, "max_pages", 6))
        self.page_timeout = cfg_float(self.cfg, "page_timeout", 12)
        self.page_sem = asyncio.Semaphore(max(1, cfg_int(self.cfg, "page_concurrency", 4)))
        # 被限流/封禁的引擎按单调时间戳冷却，并发别名查询共享且无清空竞态
        self._cooldown_seconds = max(0.0, cfg_float(self.cfg, "cooldown_seconds", 60.0))
        self._cooldown_until: dict[str, float] = {}

    async def search(self, kw: str, client: httpx.AsyncClient) -> list[RawHit]:
        active_templates = self.select_templates(kw)
        jobs = [
            self._one(engine, url_tmpl, template, kw, client)
            for engine, url_tmpl in self.engines.items()
            for template in active_templates
        ]
        results = await asyncio.gather(*jobs, return_exceptions=True)

        direct: list[RawHit] = []
        candidate_pages: list[str] = []
        seen_urls: set[str] = set()
        seen_pages: set[str] = set()

        for result in results:
            if isinstance(result, BaseException) or not result:
                continue
            hits, pages = result
            for hit in hits:
                if hit.url in seen_urls:
                    continue
                seen_urls.add(hit.url)
                direct.append(hit)
            for page in pages:
                if page in seen_pages:
                    continue
                seen_pages.add(page)
                candidate_pages.append(page)

        # 阶段 2：抓内容页
        if self.fetch_pages and candidate_pages:
            deep = await self._fetch_pages(candidate_pages[: self.max_pages], client, kw)
            for hit in deep:
                if hit.url in seen_urls:
                    continue
                seen_urls.add(hit.url)
                direct.append(hit)

        return direct

    async def _one(
        self,
        engine: str,
        url_tmpl: str,
        template: str,
        kw: str,
        client: httpx.AsyncClient,
    ) -> tuple[list[RawHit], list[str]]:
        if self._cooldown_until.get(engine, 0.0) > time.monotonic():
            return [], []

        query = template.format(kw=kw)
        url = url_tmpl.format(q=urllib.parse.quote(query))
        wants_json = "format=json" in url.lower()
        if wants_json and "categories=" not in url.lower():
            cats = _searxng_categories(kw)
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}categories={urllib.parse.quote(cats)}"

        async with self.sem:
            await self.limiters[engine].acquire()
            try:
                resp = await client.get(
                    url,
                    headers={
                        "User-Agent": UA,
                        "Accept": (
                            "application/json, text/html;q=0.8"
                            if wants_json
                            else "text/html,application/xhtml+xml,application/json;q=0.8"
                        ),
                        "Accept-Language": "zh-CN,zh;q=0.9",
                    },
                )
            except httpx.HTTPError:
                return [], []
        if resp.status_code in (429, 403):
            self._cooldown_until[engine] = time.monotonic() + self._cooldown_seconds
            return [], []
        if resp.status_code != 200:
            return [], []

        ctype = (resp.headers.get("content-type") or "").lower()
        if wants_json or "application/json" in ctype:
            try:
                payload = resp.json()
            except ValueError:
                payload = None
            if isinstance(payload, dict) and isinstance(payload.get("results"), list):
                hits, pages = self._parse_json_results(payload, engine, url)
                publish_hits(hits)
                return hits, pages

        hits = extract_from_text(html_to_text(resp.text), source=engine, kind="websearch", origin=url)
        hits += extract_from_text(resp.text, source=engine, kind="websearch", origin=url)
        publish_hits(hits)
        pages = self._candidate_pages(resp.text)
        return hits, pages

    @staticmethod
    def _accept_candidate_url(raw: str, per_host: dict[str, int]) -> str | None:
        url = raw.rstrip("。，、；;!！?？'\"")
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if not host or parsed.scheme not in ("http", "https"):
            return None
        if _is_noise_host(host):
            return None
        if parsed.path.lower().endswith(_NOISE_EXT):
            return None
        if "pan.baidu.com" in host:
            return None          # 直接命中已由 extract_from_text 处理
        # 只抓有具体路径的页面：首页/栏目页几乎不会是资源帖
        if parsed.path.strip("/") == "":
            return None
        if per_host.get(host, 0) >= 2:      # 同一站点最多 2 个页面，保证多样性
            return None
        per_host[host] = per_host.get(host, 0) + 1
        return url

    def _parse_json_results(
        self, payload: dict, engine: str, origin: str
    ) -> tuple[list[RawHit], list[str]]:
        """解析 SearXNG JSON 结果，保留结构化 title/url/content。"""
        hits: list[RawHit] = []
        pages: list[str] = []
        per_host: dict[str, int] = {}
        seen_pages: set[str] = set()
        for item in payload.get("results") or []:
            if not isinstance(item, dict):
                continue
            r_title = str(item.get("title") or "").strip()[:300] or None
            r_url = str(item.get("url") or "").strip()
            r_content = str(item.get("content") or "").strip()
            blob = "\n".join(part for part in (r_url, r_content) if part)
            if blob:
                hits.extend(
                    extract_from_text(
                        blob,
                        source=engine,
                        kind="websearch",
                        origin=r_url or origin,
                        title=r_title,
                    )
                )
            if r_url:
                cand = self._accept_candidate_url(r_url, per_host)
                if cand and cand not in seen_pages:
                    seen_pages.add(cand)
                    pages.append(cand)
        return hits, pages

    def _candidate_pages(self, html: str) -> list[str]:
        """从搜索结果页里挑出值得进一步抓取的内容页 URL。"""
        out: list[str] = []
        per_host: dict[str, int] = {}
        for raw in URL_RE.findall(html):
            cand = self._accept_candidate_url(raw, per_host)
            if cand:
                out.append(cand)
        return out

    @staticmethod
    def _relevant(text: str | None, kw: str) -> bool:
        """内容页标题/正文至少要命中一个核心主题词，避免抓回不相关帖子的网盘链接。"""
        if not text:
            return False
        info = query_info(kw)
        terms = info.required or info.terms
        if not terms:
            return True
        return any(term_present(text, t) for t in terms)

    async def _fetch_pages(
        self, pages: list[str], client: httpx.AsyncClient, kw: str = ""
    ) -> list[RawHit]:
        async def one(page: str) -> list[RawHit]:
            async with self.page_sem:
                try:
                    resp = await client.get(
                        page,
                        timeout=self.page_timeout,
                        headers={
                            "User-Agent": UA,
                            "Accept": "text/html,application/xhtml+xml",
                            "Accept-Language": "zh-CN,zh;q=0.9",
                        },
                    )
                except httpx.HTTPError:
                    return []
            if resp.status_code != 200:
                return []
            text = html_to_text(resp.text)
            title = page_title(resp.text)
            if kw and not self._relevant(title or text, kw):
                return []
            return publish_hits(
                extract_from_text(text, source="page", kind="forum", origin=page, title=title)
                + extract_from_text(resp.text, source="page", kind="forum", origin=page, title=title)
            )

        results = await asyncio.gather(*(one(p) for p in pages), return_exceptions=True)
        out: list[RawHit] = []
        for result in results:
            if isinstance(result, BaseException):
                continue
            out.extend(result)
        return out


__all__ = ["DEFAULT_ENGINES", "DEFAULT_TEMPLATES", "UA", "WebSearchAdapter"]
