"""BT / 磁力站适配器 —— 磁力链接的直接产地。

为什么单独一层（而不是塞进 sitesearch）：
    sitesearch 的模型是"搜索页只有标题 → 跟详情页才知道下载入口"，所以它必须
    按站点写 result_re 正则、再并发抓详情页。BT 站不是这个形状：
      · 搜索页**就是**结果页，magnet 直接写在行内（实测 nyaa 75 条、dmhy 46 条，
        关键词「三体」）；
      · 标题信息在 magnet 的 dn= 参数或**同一行的标题链接**里，而不是页面 title ——
        不取它，结果会因为"标题=站点名"在打分阶段被判低相关而沉底；
      · 磁力站按做种数/体积排序，语义和网盘站不同。
    所以单独实现：搜索页直抽 + dn=/行内标题 + 可选跟进详情页。

实测站点可用性（2026-09-21）：
    nyaa.si        200 时 75 条 magnet（偶发 504，所以带一次重试）           ✅
    share.dmhy.org 46 条 magnet；它同时在 sites.yaml 里（那里能拿到标题），
                   这里保留是为了"目录没配好"的部署也能用，去重在 dedupe 层  ✅
    acg.rip        搜索页与详情页都没有 magnet（只有 .torrent 跳转）          ❌ 不收
    1337x 403 / btdig 429 / torrentz 空页 / sukebei 成人站                    ❌ 不收

配置见 config/sources.yaml 的 sources.btsearch。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from functools import lru_cache
import html as html_mod
import json
import re
import urllib.parse

import httpx

from ..core.config import cfg_float, cfg_int
from ..parsing.extract import extract_from_text, html_to_text, page_title, parse_time
from ..core.models import RawHit
from ..parsing.query import query_info, term_present
from ..parsing.routing import classify
from ..core.http import DEFAULT_UA, RateLimiter
from .base import Adapter, publish_hits, register

UA = DEFAULT_UA


@lru_cache(maxsize=64)
def _compile_detail_re(pattern: str) -> re.Pattern[str] | None:
    try:
        return re.compile(pattern)
    except re.error:
        return None


_ZERO_BTIH = "0" * 40
_BTIH_HEX_RE = re.compile(r"^[A-Fa-f0-9]{40}$|^[A-Za-z2-7]{32}$")
_CDATA_RE = re.compile(r"<!\[CDATA\[(.*?)\]\]>", re.S)
_RSS_ITEM_RE = re.compile(r"<item\b[^>]*>(.*?)</item>", re.I | re.S)
_RSS_TITLE_RE = re.compile(r"<title\b[^>]*>(.*?)</title>", re.I | re.S)
_RSS_DESC_RE = re.compile(r"<description\b[^>]*>(.*?)</description>", re.I | re.S)
_RSS_PUBDATE_RE = re.compile(r"<pubDate\b[^>]*>(.*?)</pubDate>", re.I | re.S)
_RSS_CATEGORY_RE = re.compile(r"<category\b[^>]*>(.*?)</category>", re.I | re.S)
_RSS_ENCLOSURE_RE = re.compile(r"<enclosure\b[^>]*>", re.I)
_RSS_LINK_RE = re.compile(r"<link\b[^>]*>(.*?)</link>", re.I | re.S)
_RSS_LENGTH_RE = re.compile(r'\blength=["\'](\d+)["\']', re.I)
_RSS_SIZE_TAG_RE = re.compile(r"<size>(\d+)</size>", re.I)
_NYAA_SIZE_TAG_RE = re.compile(r"<nyaa:size>([^<]+)</nyaa:size>", re.I)
_NYAA_INFOHASH_RE = re.compile(r"<nyaa:infoHash>([A-Fa-f0-9]{40})</nyaa:infoHash>", re.I)
_NYAA_SEEDERS_RE = re.compile(r"<nyaa:seeders>(\d+)</nyaa:seeders>", re.I)
_DESC_SEEDERS_RE = re.compile(r"\bSeeds:\s*(\d+)", re.I)
_URL_HASH_RE = re.compile(r"(?:hash=|/torrent/|show-)([A-Fa-f0-9]{40})(?![A-Fa-f0-9])", re.I)
_PLACEHOLDER_DN = frozenset({"rutor.info", "nyaa.si", "bt4g", "btdig", "bitsearch.to"})
_MAGNET_SITE_PREFIX_RE = re.compile(r"^\[(?:bitsearch\.to|bt4g|btdig)\]\s*", re.I)
_DEFAULT_TRACKERS = (
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://open.stealth.si:80/announce",
    "udp://tracker.torrent.eu.org:451/announce",
)

# 垃圾/诈骗/恶意种子标题过滤（严格审查）
_BT_SPAM_RE = re.compile(
    r"(?:"
    r"1xbet|bet365|casino|pokerstars|slot\s*machine|"
    r"博彩|棋牌|澳门新葡京|澳门威尼斯|威尼斯人|新葡京|刷单|裸聊|约炮|同城约|招嫖|网赚|兼职日结|"
    r"read_?me_?for_?pass|password\.txt|pass\.txt|get_?password|survey_?free|"
    r"no\s+results\s+returned"
    r")",
    re.I,
)
_BT_ADULT_SPAM_RE = re.compile(
    r"(?:"
    r"在线成人影院|成人影院|色情影院|杏吧|口活|嫩穴|自慰|内射|乱伦|淫妻|操逼|裸体写真|SM调教|91k\.net"
    r")",
    re.I,
)
_BT_FAKE_EXEC_RE = re.compile(r"\.(?:exe|scr|bat|cmd|lnk|vbs|pif)(?:\b|$)", re.I)
_BT_KMS_SPAM_RE = re.compile(r"\bkms\b.*\b(?:activat|lifetime|windows\s*&\s*office)\b", re.I)
_EXEC_ALLOWED_VERTICALS = frozenset({"software", "game", "audio-tool"})


def _is_junk_bt_title(
    title: str | None, kw: str = "", *, raw_size: object = None, allow_adult: bool = False
) -> bool:
    """剔除 0 字节空种、赌博/色情引流广告、伪装 .exe 恶意种与无关 KMS 垃圾种。"""
    if raw_size in (0, "0"):
        return True
    if not title:
        return True
    clean = " ".join(title.split()).strip()
    if len(clean) < 2:
        return True
    if _BT_SPAM_RE.search(clean):
        return True
    if not allow_adult and _BT_ADULT_SPAM_RE.search(clean):
        return True
    q_low = (kw or "").lower()
    if _BT_KMS_SPAM_RE.search(clean) and "kms" not in q_low and "activate" not in q_low and "激活" not in q_low:
        return True
    if _BT_FAKE_EXEC_RE.search(clean):
        verticals = set(classify(kw))
        if verticals and not (verticals & _EXEC_ALLOWED_VERTICALS):
            return True
    return False


DEFAULT_SITES: list[dict] = [
    {
        # Nyaa RSS：直出 <nyaa:infoHash>/<nyaa:seeders>/<nyaa:size>，跳过 0 做种死种
        "name": "nyaa",
        "search": "https://nyaa.si/?page=rss&q={q}",
        "format": "rss",
        "min_seeders": 1,
        "timeout": 12,
        # audio-tool / asmr 也归进来：VST / 音源 / 采样包 / 音声的 BT 发布大量在 nyaa
        "verticals": ["anime", "movie", "music", "game", "software", "audio-tool", "asmr"],
    },
    {
        # 动漫花园 RSS：直出 magnet 并自动抽取帖子正文内嵌的百度/夸克网盘分享链
        "name": "dmhy",
        "search": "https://share.dmhy.org/topics/rss/rss.xml?keyword={q}",
        "format": "rss",
        "extract_pan_links": True,
        "max_items": 80,
        "timeout": 12,
        "verticals": ["anime", "movie", "music", "asmr"],
    },
    {
        # 蜜柑计划：动画 BT，搜索页直出 41 条 magnet（实测 2026-09-21），零 Header。
        # 以前它只在 sites.yaml 里走"两阶段"路径（搜索页→详情页），多绕一层还更慢。
        "name": "mikan",
        "search": "https://mikanani.me/Home/Search?searchstr={q}",
        "verticals": ["anime"],
    },
    {
        # 末日动漫资源库（ACGNX）：RSS XML 单次直出 50~100 条高质番剧/音乐/音声 magnet
        "name": "acgnx",
        "search": "https://www.acgnx.se/rss.xml?keyword={q}",
        "format": "rss",
        "timeout": 10,
        "verticals": ["anime", "comic", "music", "asmr", "game"],
    },
    {
        # 爱恋动漫（Kisssub）RSS：直出 infohash 磁力并抽取内嵌百度/夸克网盘链接
        "name": "kisssub",
        "search": "https://www.kisssub.org/rss-{q}.xml",
        "format": "rss",
        "extract_pan_links": True,
        "timeout": 10,
        "verticals": ["anime", "comic", "music", "movie", "game"],
    },
    {
        # 萌番组（Bangumi.moe）POST JSON API（其接口对所有种子固定报 seeders=0，勿设 min_seeders）
        "name": "bangumi_moe",
        "search": "https://bangumi.moe/api/v2/torrent/search",
        "method": "POST",
        "body": '{"query": "{q}"}',
        "format": "json",
        "items_key": "torrents",
        "hash_key": "infoHash",
        "magnet_key": "magnet",
        "title_key": "title",
        "size_key": "size",
        "date_key": "publish_time",
        "timeout": 10,
        "verticals": ["anime", "comic", "music", "movie"],
    },
    {
        # SubsPlease 英文生肉/熟肉动画 JSON API（直出 480/720/1080p 磁力）
        "name": "subsplease",
        "search": "https://subsplease.org/api/?f=search&tz=UTC&s={q}",
        "format": "subsplease",
        "timeout": 10,
        "verticals": ["anime", "movie"],
    },
    {
        # Torrents-CSV：开源 JSON 磁力索引（含 RuTracker 音源/音乐/软件/电子书/影视），强制 seeders >= 1
        "name": "torrents_csv",
        "search": "https://torrents-csv.com/service/search?q={q}&size=25",
        "format": "json",
        "items_key": "torrents",
        "hash_key": "infohash",
        "title_key": "name",
        "size_key": "size_bytes",
        "seeders_key": "seeders",
        "min_seeders": 1,
        "timeout": 10,
        "verticals": ["asmr", "audio-tool", "movie", "anime", "music", "game", "software", "ebook", "course", "general"],
    },
    {
        # Knaben 元磁力 JSON API（hide_unsafe/hide_xxx 过滤成人垃圾，强制标题相关性与做种数 >= 1）
        "name": "knaben",
        "search": "https://api.knaben.org/v1",
        "method": "POST",
        "body": '{"query": "{q}", "size": 30, "order_by": "seeders", "hide_unsafe": true, "hide_xxx": true}',
        "format": "json",
        "items_key": "hits",
        "hash_key": "hash",
        "magnet_key": "magnetUrl",
        "title_key": "title",
        "size_key": "bytes",
        "seeders_key": "seeders",
        "date_key": "date",
        "min_seeders": 1,
        "require_relevant": True,
        "timeout": 10,
        "verticals": ["asmr", "audio-tool", "movie", "anime", "music", "game", "software", "ebook", "course", "general"],
    },
    {
        # SolidTorrents 公开 JSON API（直出 infohash + 标题，强制过滤 0 做种死种）
        "name": "solidtorrents",
        "search": "https://solidtorrents.to/api/v1/search?q={q}&category=all",
        "format": "json",
        "items_key": "results",
        "hash_key": "infohash",
        "title_key": "title",
        "size_key": "size",
        "seeders_key": "seeders",
        "min_seeders": 1,
        "timeout": 10,
        "verticals": ["asmr", "audio-tool", "movie", "anime", "music", "game", "software", "ebook", "course", "general"],
    },
    {
        # APIBay (The Pirate Bay JSON API)：高召回磁力 JSON，强制过滤 0 做种死种；
        # 该接口会剥离非 ASCII 字符并回退到 TPB Top-100 英文热种，纯中文查询直接跳过并开启相关性闸门。
        "name": "apibay",
        "search": "https://apibay.org/q.php?q={q}",
        "format": "json",
        "items_key": "$",
        "hash_key": "info_hash",
        "title_key": "name",
        "size_key": "size",
        "seeders_key": "seeders",
        "min_seeders": 1,
        "require_relevant": True,
        "ascii_only": True,
        "timeout": 10,
        "verticals": ["asmr", "audio-tool", "movie", "anime", "music", "game", "software", "ebook", "course", "general"],
    },
    {
        # BTDig 全球 DHT 搜索：强制标题相关性闸门（过滤按包内文件误召回的噪音），下游走 MagnetVerifier 验活
        "name": "btdig",
        "search": "https://www.btdig.com/search?q={q}",
        "timeout": 8,
        "require_relevant": True,
        "verticals": ["asmr", "audio-tool", "movie", "anime", "music", "game", "software", "ebook", "general"],
    },
    {
        # LimeTorrents RSS：直出 itorrents 哈希、文件体积与做种数，过相关性闸门
        "name": "limetorrents",
        "search": "https://www.limetorrents.fun/searchrss/{q}/",
        "format": "rss",
        "min_seeders": 1,
        "require_relevant": True,
        "timeout": 10,
        "verticals": ["movie", "anime", "music", "game", "software", "audio-tool", "ebook", "general"],
    },
    {
        # YTS 电影种子 JSON API（新接口 movies-api.accel.li 优先，yts.lt 兜底）
        "name": "yts_bt",
        "search": "https://movies-api.accel.li/api/v2/list_movies.json?query_term={q}&limit=20",
        "fallback_urls": [
            "https://yts.lt/api/v2/list_movies.json?query_term={q}&limit=20",
        ],
        "format": "yts",
        "min_seeders": 1,
        "timeout": 10,
        "verticals": ["movie", "anime"],
    },
    {
        # RuTor 影视/软件/游戏磁力索引（忽略占位 dn=rutor.info，回退同行标题）
        "name": "rutor",
        "search": "https://rutor.info/search/0/0/000/0/{q}",
        "require_relevant": True,
        "timeout": 10,
        "verticals": ["movie", "anime", "music", "game", "software", "audio-tool", "general"],
    },
    {
        # BT4G RSS：中文/英文 DHT 磁力 RSS（强制标题相关性与成人垃圾词过滤）
        "name": "bt4g",
        "search": "https://bt4gprx.com/search?q={q}&page=rss",
        "format": "rss",
        "require_relevant": True,
        "timeout": 8,
        "verticals": ["movie", "anime", "music", "game", "software", "audio-tool", "ebook", "general"],
    },
    {
        # BitSearch 全球 DHT 聚合（搜索页直出 40 条 magnet，含 HTML 实体 &#x3D;）
        "name": "bitsearch",
        "search": "https://bitsearch.to/search?q={q}",
        "require_relevant": True,
        "timeout": 10,
        "verticals": ["movie", "anime", "music", "game", "software", "audio-tool", "ebook", "general"],
    },
    {
        # TokyoTosho RSS：动画/漫画/音乐/游戏/音声高召回磁力源（默认剔除 hentai 分类）
        "name": "tokyotosho",
        "search": "https://www.tokyotosho.info/rss.php?terms={q}",
        "format": "rss",
        "exclude_categories": ["hentai"],
        "require_relevant": True,
        "timeout": 10,
        "verticals": ["anime", "comic", "music", "game", "asmr", "movie"],
    },
    {
        # sukebei = nyaa 的成人分区（含大量 R18 同人音声/ASMR）。RSS 直出 infoHash/做种数，跳过 0 做种死种。
        # 默认**开启**；要过滤用 pansearch search --sfw（见 config/sources.yaml 的 adult_sources）。
        "name": "sukebei",
        "search": "https://sukebei.nyaa.si/?page=rss&q={q}",
        "format": "rss",
        "min_seeders": 1,
        "timeout": 12,
        "verticals": ["general", "anime", "movie", "asmr"],
        "adult": True,
    },
]

_MAGNET_ATTR_RE = re.compile(r"magnet:\?[^\"'\s<>]+")
_BTIH_RE = re.compile(r"btih:([A-Za-z0-9]+)", re.I)
# HTML 里的 & 会被写成 &amp;，magnet 从页面抽出来时带着实体，两种形态都要认
_DN_RE = re.compile(r"[?&](?:amp;)?dn=([^&]+)", re.I)
_ANCHOR_RE = re.compile(r"<a\b[^>]*>(.*?)</a>", re.I | re.S)
_TAG_RE = re.compile(r"<[^>]+>")
_ROW_SPLIT_RE = re.compile(r"</tr>", re.I)


def _magnet_btih(url: str) -> str | None:
    """提取磁力链接的小写 btih infohash（不依赖容易被截断的完整 URL 字符串）。"""
    m = _BTIH_RE.search(url)
    return m.group(1).lower() if m else None


def prepare_html(html: str) -> str:
    """抽出 magnet 之前先修两个坑，否则链接会被截断或丢掉标题参数。

    1. "&amp;dn=" 里的分号是抽取正则的中断字符 —— 不还原实体，链接只剩
       "magnet:?xt=urn:btih:HASH&"，dn/tr 全丢（实测 75 条 magnet 标题全空）。
    2. 裸的方括号同样会被当成"正文符号"排除，nyaa 的 dn=[字幕组] 就是这种。
    """
    def fix(m: re.Match) -> str:
        raw = html_mod.unescape(m.group(0))
        return raw.replace("[", "%5B").replace("]", "%5D")

    return _MAGNET_ATTR_RE.sub(fix, html)


def _magnet_title(url: str) -> str | None:
    """磁力的 dn= 就是发布名（发布组、分辨率、编码都在里面），比页面 title 有用。"""
    m = _DN_RE.search(html_mod.unescape(url))
    if not m:
        return None
    raw = m.group(1)
    for _ in range(2):                     # dn 可能被编码两层
        decoded = urllib.parse.unquote_plus(raw)
        if decoded == raw:
            break
        raw = decoded
    name = _MAGNET_SITE_PREFIX_RE.sub("", raw.replace("+", " ").strip()).strip()
    if not name or name.lower() in _PLACEHOLDER_DN:
        return None
    return name


def row_titles(html: str) -> dict[str, str]:
    """行内标题映射：以小写 btih infohash 为键，映射到同一行最长的链接文本。

    实测 dmhy 的 magnet 里 dn= 是空的（发布名只在行内 <a> 文本里），
    而且 MAGNET_RE 遇到括号/标点会截断磁力串尾部的参数 —— 按 btih 查表
    才能稳定命中同一行标题，不因原始 URL 形态差异返回 None。
    """
    out: dict[str, str] = {}
    for row in _ROW_SPLIT_RE.split(html):
        if "magnet:" not in row:
            continue
        magnets = _MAGNET_ATTR_RE.findall(row)
        if not magnets:
            continue
        best = ""
        for anchor in _ANCHOR_RE.finditer(row):
            text = html_mod.unescape(_TAG_RE.sub("", anchor.group(1))).strip()
            if len(text) > len(best):
                best = text
        if not best:
            continue
        for url in magnets:
            btih = _magnet_btih(url)
            if btih:
                out.setdefault(btih, best[:300])
    return out


@register
class BtSearchAdapter(Adapter):
    name = "btsearch"
    kind = "bt"
    # 注意：**不要**设 primary_only —— 实测多词查询（如 "Ayira Oba"）里
    # BT 站的结果恰恰来自补搜词那几遍（主查询太具体，nyaa/sukebei 一条不中）。
    # 关掉补搜会把 1075 条打成 0 条。慢的问题改用"放开限速、并行跑"解决（见 config）。

    def __init__(self, cfg: dict | None = None):
        super().__init__(cfg)
        self.sites = list(self.cfg.get("sites") or DEFAULT_SITES)
        # 并发数下限 1：Semaphore(0) 会让整个源永久挂起
        self.concurrency = max(1, cfg_int(self.cfg, "concurrency", 3))
        self.page_timeout = cfg_float(self.cfg, "page_timeout", 12)
        self.page_concurrency = max(1, cfg_int(self.cfg, "page_concurrency", 4))
        self.max_sites = cfg_int(self.cfg, "max_sites", 20)
        # retries: 0 是 sources.yaml 里**真的写着**的值（"不重试：nyaa 的 504 重试会让
        # 单站从 12s 变成 24s"），原来写成 cfg.get("retries") or 1，于是那句配置一直是假的。
        self.retries = max(0, cfg_int(self.cfg, "retries", 1))
        self.limiter = RateLimiter(cfg_float(self.cfg, "rate_limit_qps", 1.5))
        self.sem = asyncio.Semaphore(self.concurrency)
        self.page_sem = asyncio.Semaphore(self.page_concurrency)
        self.last_selected: list[str] = []

    # ------------------------------------------------------------------ 站点选择
    def select_sites(self, kw: str) -> list[dict]:
        """按查询的垂直领域挑站点；识别不出领域时全都打（BT 站对通用词也有货）。"""
        verticals = set(classify(kw))
        picked = []
        for site in self.sites:
            tags = set(site.get("verticals") or [])
            if not verticals or tags & verticals:
                picked.append(site)
        return picked[: self.max_sites]

    # ------------------------------------------------------------------ 抓取
    async def _request(
        self,
        client: httpx.AsyncClient,
        method: str,
        url: str,
        *,
        content: bytes | None = None,
        timeout: float | None = None,
    ) -> httpx.Response | None:
        """带重试的 HTTP 请求：支持 GET / POST JSON，隔离单站抖动。"""
        attempts = self.retries + 1
        last: httpx.Response | None = None
        headers = {"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6"}
        if method == "POST":
            headers["Content-Type"] = "application/json"
            headers["Accept"] = "application/json"
        for attempt in range(attempts):
            await self.limiter.acquire()
            try:
                if method == "POST":
                    resp = await client.post(url, content=content, timeout=timeout, headers=headers)
                else:
                    resp = await client.get(url, timeout=timeout, headers=headers)
            except httpx.HTTPError:
                if attempt + 1 < attempts:
                    await asyncio.sleep(1.5)
                continue
            if resp.status_code >= 500 or resp.status_code == 429:
                last = resp
                if attempt + 1 < attempts:
                    await asyncio.sleep(1.5)
                continue
            return resp
        return last

    async def _get(
        self, client: httpx.AsyncClient, url: str, *, timeout: float | None = None
    ) -> httpx.Response | None:
        """带一次重试的 GET：nyaa 偶发 504/429，直接放弃会白白丢掉 75 条 magnet。"""
        return await self._request(client, "GET", url, timeout=timeout)

    async def search(self, kw: str, client: httpx.AsyncClient) -> list[RawHit]:
        sites = self.select_sites(kw)
        self.last_selected = [s.get("name", "") for s in sites]
        if not sites:
            return []

        results = await asyncio.gather(
            *(self._one_site(site, kw, client) for site in sites),
            return_exceptions=True,
        )
        hits: list[RawHit] = []
        seen: set[str] = set()
        for result in results:
            if isinstance(result, BaseException):
                continue                    # 单站失败不影响其它站
            for hit in result:
                if hit.url in seen:
                    continue
                seen.add(hit.url)
                hits.append(hit)
        return hits

    # ------------------------------------------------------------------ 单站
    async def _one_site(self, site: dict, kw: str, client: httpx.AsyncClient) -> list[RawHit]:
        name = site.get("name") or "bt"
        if site.get("ascii_only") and not (kw.isascii() or any(ch.isascii() and ch.isalpha() for ch in kw)):
            return []
        method = str(site.get("method") or "GET").upper()
        encoded_kw = urllib.parse.quote(kw)
        url = str(site["search"]).format(q=encoded_kw)
        candidate_urls = [url] + [
            str(u).format(q=encoded_kw)
            for u in (site.get("fallback_urls") or [])
            if u
        ]
        payload: bytes | None = None
        if method == "POST":
            escaped_kw = json.dumps(kw, ensure_ascii=False)[1:-1]
            payload = str(site.get("body") or "{}").replace("{q}", escaped_kw).encode("utf-8")

        site_timeout = cfg_float(site, "timeout", self.page_timeout)
        resp: httpx.Response | None = None
        used_url = url
        for cand_url in candidate_urls:
            used_url = cand_url
            async with self.sem:
                resp = await self._request(
                    client, method, cand_url, content=payload, timeout=site_timeout
                )
            if resp is not None and resp.status_code == 200:
                break
            resp = None
        if resp is None:
            return []

        fmt = str(site.get("format") or "").lower()
        require_rel = bool(site.get("require_relevant"))
        allow_adult = bool(site.get("adult"))
        if fmt == "json":
            hits = self._extract_json(resp.text, site, name, used_url, kw)
        elif fmt == "subsplease":
            hits = self._extract_subsplease(resp.text, site, name, used_url, kw)
        elif fmt == "yts":
            hits = self._extract_yts(resp.text, site, name, used_url, kw)
        elif fmt == "rss":
            hits = self._extract_rss(resp.text, site, name, used_url, kw)
        else:
            hits = self._extract(resp.text, name, used_url, kw, allow_adult=allow_adult)

        if require_rel:
            hits = [h for h in hits if self._relevant(h.title, kw)]
        publish_hits(hits)
        if fmt in ("json", "subsplease", "yts", "rss"):
            return hits

        # 第二阶段（只有配了 detail_re 的 HTML 站需要）
        detail_re = site.get("detail_re")
        if detail_re:
            pages = self._detail_pages(resp.text, detail_re)[: max(0, cfg_int(site, "max_pages", 4))]
            if pages:
                deep = await asyncio.gather(
                    *(self._one_page(p, name, kw, client, allow_adult=allow_adult) for p in pages),
                    return_exceptions=True,
                )
                for batch in deep:
                    if isinstance(batch, BaseException):
                        continue
                    hits.extend(batch)
        return hits

    @staticmethod
    def _detail_pages(html: str, pattern: str) -> list[str]:
        rx = _compile_detail_re(pattern)
        if rx is None:
            return []
        out: list[str] = []
        for m in rx.finditer(html):
            value = m.group(0)
            if value not in out:
                out.append(value)
        return out

    async def _one_page(
        self,
        page: str,
        name: str,
        kw: str,
        client: httpx.AsyncClient,
        *,
        allow_adult: bool = False,
    ) -> list[RawHit]:
        async with self.page_sem:
            resp = await self._get(client, page, timeout=self.page_timeout)
        if resp is None or resp.status_code != 200:
            return []
        title = page_title(resp.text)
        text = html_to_text(resp.text)
        if not self._relevant(title or text, kw):
            return []
        return publish_hits(self._extract(resp.text, name, page, kw, allow_adult=allow_adult))

    @staticmethod
    def _relevant(text: str | None, kw: str) -> bool:
        """详情页至少要有核心主题词，避免站点回退到"最新发布"。"""
        if not text:
            return False
        info = query_info(kw)
        terms = info.required or info.terms
        if not terms:
            return False
        return any(term_present(text, t) for t in terms)

    def _extract(
        self,
        html: str,
        name: str,
        origin: str,
        kw: str = "",
        *,
        allow_adult: bool = False,
    ) -> list[RawHit]:
        prepared = prepare_html(html)
        rows = row_titles(prepared)
        hits = extract_from_text(prepared, source=f"bt:{name}", kind=self.kind, origin=origin)
        out: list[RawHit] = []
        seen: set[str] = set()
        for hit in hits:
            if hit.url in seen:
                continue
            seen.add(hit.url)
            if hit.url.startswith("magnet:"):
                btih = _magnet_btih(hit.url)
                title = _magnet_title(hit.url) or (rows.get(btih) if btih else None)
                if title:
                    hit = hit.model_copy(update={"title": title})
            if hit.title and _is_junk_bt_title(hit.title, kw, allow_adult=allow_adult):
                continue
            out.append(hit)
        return out

    def _extract_rss(
        self, xml_text: str, site: dict, name: str, origin: str, kw: str = ""
    ) -> list[RawHit]:
        """解析 RSS XML 磁力源（ACGNX / Nyaa / DMHY / Kisssub / LimeTorrents / BT4G），
        支持 infoHash/link/enclosure 提取、min_seeders 过滤与可选内嵌网盘链接抽取。
        """
        out: list[RawHit] = []
        seen_hashes: set[str] = set()
        seen_pan_urls: set[str] = set()
        min_seeders = cfg_int(site, "min_seeders", 0)
        max_items = max(1, cfg_int(site, "max_items", 100))
        extract_pan = bool(site.get("extract_pan_links"))
        allow_adult = bool(site.get("adult"))
        exclude_cats = [
            str(c).strip().lower()
            for c in (site.get("exclude_categories") or [])
            if str(c).strip()
        ]

        for idx, m_item in enumerate(_RSS_ITEM_RE.finditer(xml_text)):
            if idx >= max_items:
                break
            block = m_item.group(1)
            if exclude_cats and not allow_adult:
                cat_texts = [
                    html_mod.unescape(_TAG_RE.sub("", mc.group(1))).strip().lower()
                    for mc in _RSS_CATEGORY_RE.finditer(block)
                ]
                if any(needle in cat for cat in cat_texts for needle in exclude_cats):
                    continue
            m_title = _RSS_TITLE_RE.search(block)
            raw_title = m_title.group(1) if m_title else ""
            cd = _CDATA_RE.search(raw_title)
            if cd:
                raw_title = cd.group(1)
            title = html_mod.unescape(_TAG_RE.sub("", raw_title)).strip()[:300] or None

            m_desc = _RSS_DESC_RE.search(block)
            raw_desc = m_desc.group(1) if m_desc else ""
            cd_desc = _CDATA_RE.search(raw_desc)
            if cd_desc:
                raw_desc = cd_desc.group(1)
            else:
                raw_desc = html_mod.unescape(raw_desc)

            if min_seeders > 0:
                seeders: int | None = None
                ms = _NYAA_SEEDERS_RE.search(block)
                if ms:
                    seeders = int(ms.group(1))
                else:
                    ms2 = _DESC_SEEDERS_RE.search(raw_desc)
                    if ms2:
                        seeders = int(ms2.group(1))
                if seeders is not None and seeders < min_seeders:
                    continue

            m_pub = _RSS_PUBDATE_RE.search(block)
            shared_at = _parse_rss_date(m_pub.group(1)) if m_pub else None

            raw_size: object = None
            m_len = _RSS_LENGTH_RE.search(block)
            if m_len:
                raw_size = m_len.group(1)
            else:
                m_sz = _RSS_SIZE_TAG_RE.search(block)
                if m_sz:
                    raw_size = m_sz.group(1)
                else:
                    m_nsz = _NYAA_SIZE_TAG_RE.search(block)
                    if m_nsz:
                        raw_size = m_nsz.group(1).strip()

            prepared = prepare_html(block)
            magnets = _MAGNET_ATTR_RE.findall(prepared)
            magnet: str | None = None
            btih: str | None = None
            if magnets:
                cand_mag = html_mod.unescape(magnets[0])
                cand_btih = _magnet_btih(cand_mag)
                if cand_btih and cand_btih != _ZERO_BTIH and _BTIH_HEX_RE.fullmatch(cand_btih):
                    magnet = cand_mag
                    btih = cand_btih
            if magnet is None:
                ih: str | None = None
                m_ih = _NYAA_INFOHASH_RE.search(block)
                if m_ih:
                    ih = m_ih.group(1).lower()
                else:
                    for tag_rx in (_RSS_ENCLOSURE_RE, _RSS_LINK_RE):
                        m_tag = tag_rx.search(block)
                        if m_tag:
                            m_h = _URL_HASH_RE.search(m_tag.group(0))
                            if m_h:
                                ih = m_h.group(1).lower()
                                break
                if ih and ih != _ZERO_BTIH and _BTIH_HEX_RE.fullmatch(ih):
                    btih = ih
                    dn = f"&dn={urllib.parse.quote(title)}" if title else ""
                    magnet = f"magnet:?xt=urn:btih:{ih}{dn}"

            if magnet and btih and btih not in seen_hashes:
                eff_title = title or _magnet_title(magnet)
                if not _is_junk_bt_title(eff_title, kw, raw_size=raw_size, allow_adult=allow_adult):
                    seen_hashes.add(btih)
                    out.append(
                        RawHit.fast_construct(
                            source=f"bt:{name}",
                            kind=self.kind,
                            url=magnet,
                            title=eff_title,
                            size=_format_bt_size(raw_size),
                            shared_at=shared_at,
                            origin=origin,
                        )
                    )

            if extract_pan and raw_desc and not _is_junk_bt_title(title or "", kw, allow_adult=allow_adult):
                desc_plain = html_to_text(raw_desc)
                pan_candidates = extract_from_text(
                    desc_plain,
                    source=f"bt:{name}",
                    kind=self.kind,
                    origin=origin,
                    title=title,
                    shared_at=shared_at,
                ) + extract_from_text(
                    raw_desc,
                    source=f"bt:{name}",
                    kind=self.kind,
                    origin=origin,
                    title=title,
                    shared_at=shared_at,
                )
                for ph in pan_candidates:
                    if ph.url.startswith("magnet:") or ph.url in seen_pan_urls:
                        continue
                    seen_pan_urls.add(ph.url)
                    out.append(ph)
        return out

    def _extract_json(
        self, body: str, site: dict, name: str, origin: str, kw: str = ""
    ) -> list[RawHit]:
        try:
            payload = json.loads(body)
        except ValueError:
            return []
        items_key = str(site.get("items_key") or "$")
        if items_key == "$":
            items = payload if isinstance(payload, list) else []
        elif isinstance(payload, dict):
            items = payload.get(items_key) or []
        else:
            items = []
        hash_key = str(site.get("hash_key") or "infohash")
        magnet_key = str(site.get("magnet_key") or "")
        title_key = str(site.get("title_key") or "title")
        size_key = str(site.get("size_key") or "size")
        seeders_key = str(site.get("seeders_key") or "")
        date_key = str(site.get("date_key") or "")
        min_seeders = cfg_int(site, "min_seeders", 0)
        allow_adult = bool(site.get("adult"))
        out: list[RawHit] = []
        seen: set[str] = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            raw_magnet = str(item.get(magnet_key) or "").strip() if magnet_key else ""
            ih = str(item.get(hash_key) or "").strip()
            if not ih and raw_magnet.startswith("magnet:"):
                ih = _magnet_btih(raw_magnet) or ""
            if not ih or ih == _ZERO_BTIH or not _BTIH_HEX_RE.fullmatch(ih):
                continue
            ih_low = ih.lower()
            if ih_low in seen:
                continue
            if seeders_key and min_seeders > 0 and seeders_key in item and item[seeders_key] not in (None, ""):
                try:
                    if int(item[seeders_key]) < min_seeders:
                        continue
                except (TypeError, ValueError):
                    pass
            title = str(item.get(title_key) or "").strip()[:300] or None
            raw_size = item.get(size_key)
            if _is_junk_bt_title(title, kw, raw_size=raw_size, allow_adult=allow_adult):
                continue
            seen.add(ih_low)
            if raw_magnet.startswith("magnet:"):
                magnet = raw_magnet
            else:
                dn = f"&dn={urllib.parse.quote(title)}" if title else ""
                magnet = f"magnet:?xt=urn:btih:{ih_low}{dn}"
            size_str = _format_bt_size(raw_size)
            date_raw = (item.get(date_key) if date_key else None) or item.get("imported") or item.get("added") or item.get("created_unix")
            shared_at = _parse_bt_time(date_raw)
            out.append(
                RawHit.fast_construct(
                    source=f"bt:{name}",
                    kind=self.kind,
                    url=magnet,
                    title=title,
                    size=size_str,
                    shared_at=shared_at,
                    origin=origin,
                )
            )
        return out

    def _extract_subsplease(
        self, body: str, site: dict, name: str, origin: str, kw: str = ""
    ) -> list[RawHit]:
        """解析 SubsPlease 搜索 JSON（顶层字典 {key: {show, episode, release_date, downloads[]}}）。"""
        try:
            payload = json.loads(body)
        except ValueError:
            return []
        if not isinstance(payload, dict):
            return []
        allow_adult = bool(site.get("adult"))
        out: list[RawHit] = []
        seen: set[str] = set()
        for entry in payload.values():
            if not isinstance(entry, dict):
                continue
            show = str(entry.get("show") or "").strip()
            episode = str(entry.get("episode") or "").strip()
            shared_at = _parse_rss_date(entry.get("release_date"))
            for dl in entry.get("downloads") or []:
                if not isinstance(dl, dict):
                    continue
                magnet = str(dl.get("magnet") or "").strip()
                if not magnet.startswith("magnet:"):
                    continue
                btih = _magnet_btih(magnet)
                if not btih or btih == _ZERO_BTIH or not _BTIH_HEX_RE.fullmatch(btih) or btih in seen:
                    continue
                res = str(dl.get("res") or "").strip()
                if show and episode:
                    title = f"[SubsPlease] {show} - {episode}" + (f" ({res}p)" if res else "")
                else:
                    title = _magnet_title(magnet)
                if _is_junk_bt_title(title, kw, allow_adult=allow_adult):
                    continue
                seen.add(btih)
                out.append(
                    RawHit.fast_construct(
                        source=f"bt:{name}",
                        kind=self.kind,
                        url=magnet,
                        title=title[:300] if title else None,
                        shared_at=shared_at,
                        origin=origin,
                    )
                )
        return out

    def _extract_yts(
        self, body: str, site: dict, name: str, origin: str, kw: str = ""
    ) -> list[RawHit]:
        """解析 YTS JSON API（data.movies[].torrents[]），构造带公共 tracker 的磁力链。"""
        try:
            payload = json.loads(body)
        except ValueError:
            return []
        if not isinstance(payload, dict):
            return []
        movies = (payload.get("data") or {}).get("movies") or []
        if not isinstance(movies, list):
            return []
        min_seeders = cfg_int(site, "min_seeders", 0)
        allow_adult = bool(site.get("adult"))
        tr_suffix = "".join(f"&tr={urllib.parse.quote(tr, safe='')}" for tr in _DEFAULT_TRACKERS)
        out: list[RawHit] = []
        seen: set[str] = set()
        for mv in movies:
            if not isinstance(mv, dict):
                continue
            base_title = str(mv.get("title_long") or mv.get("title") or "").strip()
            if not base_title:
                continue
            for tor in mv.get("torrents") or []:
                if not isinstance(tor, dict):
                    continue
                ih = str(tor.get("hash") or "").strip()
                if not ih or ih == _ZERO_BTIH or not _BTIH_HEX_RE.fullmatch(ih):
                    continue
                ih_low = ih.lower()
                if ih_low in seen:
                    continue
                if min_seeders > 0 and tor.get("seeds") not in (None, ""):
                    try:
                        if int(tor["seeds"]) < min_seeders:
                            continue
                    except (TypeError, ValueError):
                        pass
                quality = str(tor.get("quality") or "").strip()
                ttype = str(tor.get("type") or "").strip()
                tag = " ".join(p for p in (quality, ttype) if p)
                title = f"{base_title} [{tag}]" if tag else base_title
                if _is_junk_bt_title(title, kw, raw_size=tor.get("size_bytes"), allow_adult=allow_adult):
                    continue
                seen.add(ih_low)
                dn = f"&dn={urllib.parse.quote(title)}"
                magnet = f"magnet:?xt=urn:btih:{ih_low}{dn}{tr_suffix}"
                size_str = str(tor.get("size") or "").strip() or _format_bt_size(tor.get("size_bytes"))
                shared_at = _parse_bt_time(tor.get("date_uploaded") or tor.get("date_uploaded_unix"))
                out.append(
                    RawHit.fast_construct(
                        source=f"bt:{name}",
                        kind=self.kind,
                        url=magnet,
                        title=title[:300],
                        size=size_str,
                        shared_at=shared_at,
                        origin=origin,
                    )
                )
        return out


def _ensure_tz(dt: datetime | None) -> datetime | None:
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _parse_bt_time(raw: object) -> datetime | None:
    if raw in (None, "", 0):
        return None
    if isinstance(raw, (int, float)):
        try:
            return datetime.fromtimestamp(float(raw), tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    return _ensure_tz(parse_time(raw))


def _parse_rss_date(raw: str | None):
    if not raw:
        return None
    from email.utils import parsedate_to_datetime

    s = html_mod.unescape(raw).strip()
    try:
        return _ensure_tz(parsedate_to_datetime(s))
    except (TypeError, ValueError, IndexError):
        return _ensure_tz(parse_time(s))


def _format_bt_size(raw: object) -> str | None:
    if raw in (None, "", 0, "0"):
        return None
    try:
        n = float(raw)
    except (TypeError, ValueError):
        return str(raw).strip() or None
    if n <= 0:
        return None
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024.0 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024.0
    return None


__all__ = ["BtSearchAdapter", "DEFAULT_SITES", "UA", "prepare_html", "row_titles"]
