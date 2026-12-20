"""公开 API 数据源适配器（学术 / 漫画 / 公版书）。

为什么需要它：
    学术与漫画这两个垂直领域，用 HTTP 爬页面基本爬不到 —— 实测
    Gutenberg / libgen.li / manhuagui / dm5 / manhuaren 的搜索页只返回
    导航链接（JS 渲染），抽不到任何条目；值不值得收录的价值校验也因此判它们"无产出"。
    但这些站点都有公开 API：结构化、稳定、不用解析 HTML。

    所以这一层不猜模板、不抽链接，直接按配置读 JSON/XML。

配置见 config/apis.yaml。
"""

from __future__ import annotations

import asyncio
import html as html_mod
import json
import re
import time
import urllib.parse
from functools import lru_cache
from typing import Any

import httpx

from ..core.http import DEFAULT_UA
from ..core.config import CONFIG_DIR, cfg_float, cfg_int, config_dir, yaml_load
from ..core.models import RawHit
from ..parsing.extract import parse_time
from ..parsing.routing import classify
from .base import Adapter, publish_hits, register

UA = DEFAULT_UA
_INITIAL_CONFIG_DIR = CONFIG_DIR
_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z0-9_.$]+)\}")
_HTML_TAG_RE = re.compile(r"<[^>]+>")


@lru_cache(maxsize=64)
def _compile_html_link_re(pattern: str) -> re.Pattern[str] | None:
    try:
        return re.compile(pattern, re.I | re.S)
    except re.error:
        return None


@lru_cache(maxsize=64)
def _xml_tag_re(tag: str) -> re.Pattern[str]:
    esc = re.escape(tag)
    return re.compile(rf"<{esc}\b[^>]*>(.*?)</{esc}>", re.I | re.S)


_APIS_CACHE: dict[str, tuple[int, int, tuple[dict, ...]]] = {}


def _clone_api_value(val: Any) -> Any:
    if isinstance(val, dict):
        return {k: _clone_api_value(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_clone_api_value(v) for v in val]
    return val


def load_apis() -> list[dict]:
    """读取 config/apis.yaml 中启用的公开 API 定义（按 mtime+size 缓存，免重复 YAML 解析）。"""
    base = CONFIG_DIR if CONFIG_DIR != _INITIAL_CONFIG_DIR else config_dir()
    path = base / "apis.yaml"
    try:
        st = path.stat()
    except OSError:
        return []
    key = str(path.resolve())
    cached = _APIS_CACHE.get(key)
    if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return [_clone_api_value(a) for a in cached[2]]
    data = yaml_load(path.read_text(encoding="utf-8")) or {}
    apis = tuple(a for a in (data.get("apis") or []) if a.get("enabled", True))
    if len(_APIS_CACHE) > 8:
        _APIS_CACHE.clear()
    _APIS_CACHE[key] = (st.st_mtime_ns, st.st_size, apis)
    return [_clone_api_value(a) for a in apis]


# 向后兼容别名（供历史调用方平滑迁移到公开的 load_apis）
_load_apis = load_apis


def dig(obj: Any, path: str | None) -> Any:
    """按点路径取**单个值**，支持 dict 与 list：
        dig(item, "attributes.title.en")
        dig(item, "message.items")   -> 若是列表，返回第一个非空元素
    """
    if not path:
        return None
    cur = obj
    for part in str(path).split("."):
        if cur is None:
            return None
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list):
            if part.isdigit():
                idx = int(part)
                cur = cur[idx] if idx < len(cur) else None
            else:
                # 数组里逐项取该字段，返回第一个非空（crossref 的 title 就是数组）
                vals = [dig(x, part) for x in cur]
                cur = next((v for v in vals if v), None)
        else:
            return None
    if isinstance(cur, list):
        return next((x for x in cur if x not in (None, "")), None)
    return cur


def _html_items(text: str, cfg: dict) -> list[tuple[str, str]]:
    """HTML 搜索页：用配置里的 link_re 抽链接（顺带用锚文本当标题）。

    为什么需要：Standard Ebooks / Project Gutenberg 这类站点只有 HTML 搜索页，
    没有 JSON API，但搜索页结构极稳（全是 <a href="/ebooks/...">标题</a>）。
    与其为每个站写适配器，不如给 API 层加一个"正则取链接"的格式。
    """
    pattern = str(cfg.get("link_re") or "")
    if not pattern:
        return []
    rx = _compile_html_link_re(pattern)
    if rx is None:
        return []
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for m in rx.finditer(text):
        groups = [g for g in m.groups() if g is not None]
        href = groups[0] if groups else m.group(0)
        base = str(cfg.get("base") or "")
        link = href if href.startswith(("http://", "https://")) else base + href
        if link in seen:
            continue
        raw_title = groups[1] if len(groups) >= 2 else m.group(0)
        title = _HTML_TAG_RE.sub(" ", raw_title)
        title = html_mod.unescape(" ".join(title.split()))[:300]
        if len(groups) >= 2 and not title:
            continue
        seen.add(link)
        out.append((link, title))
    return out


def dig_list(obj: Any, path: str | None) -> list[Any]:
    """按点路径取**列表**。

    必须和 dig() 分开：dig() 会把列表展开成第一个元素（那是"取字段"的语义），
    用它取 items 只会拿到 1 条 —— 实测 crossref/openalex 各返回 20 条却只出 1 条。
    """
    cur = obj
    # "$" = 响应本身就是数组（tvmaze / figshare 这种）
    if path is not None and str(path).strip() in ("$", "*"):
        return cur if isinstance(cur, list) else []
    if not path:
        return []
    for part in str(path).split("."):
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list) and part.isdigit():
            idx = int(part)
            cur = cur[idx] if idx < len(cur) else None
        else:
            return []
    if isinstance(cur, list):
        return cur
    return [cur] if cur else []


def _xml_items(text: str, tag: str) -> list[str]:
    """抽出所有 <tag>...</tag> 块的内容（arxiv 的 feed 用这个）。"""
    if not tag:
        return []
    return [m.group(1) for m in _xml_tag_re(tag).finditer(text)]


def _xml_field(block: str, tag: str) -> str | None:
    if not tag:
        return None
    m = _xml_tag_re(tag).search(block)
    if not m:
        return None
    return html_mod.unescape(_HTML_TAG_RE.sub("", m.group(1))).strip() or None


def parse_items(text: str, cfg: dict) -> list[Any]:
    """把响应解析成条目列表。XML 走简单的标签抽取，JSON 走点路径。"""
    fmt = str(cfg.get("format") or "json").lower()
    items_path = str(cfg.get("items") or "")
    if fmt == "xml":
        return _xml_items(text, items_path)

    try:
        data = json.loads(text, strict=False)
    except ValueError:
        return []
    return dig_list(data, items_path)


def build_link(item: Any, cfg: dict) -> str | None:
    """从条目里取/拼出资源链接。"""
    fmt = str(cfg.get("format") or "json").lower()
    # XML 条目是**字符串块**，字段要用标签名再抽一次；JSON 标量字符串条目支持 {$} 占位符
    if isinstance(item, str) and (fmt == "xml" or (not cfg.get("link_template") and "<" in item)):
        link = _xml_field(item, cfg.get("link") or "")
        return link if link and link.startswith(("http://", "https://")) else None

    template = cfg.get("link_template")
    if template:
        missing = False

        def sub(m: re.Match) -> str:
            nonlocal missing
            key = m.group(1)
            val = item if (key == "$" and isinstance(item, (str, int, float))) else dig(item, key)
            if val in (None, ""):
                missing = True
                return ""
            return urllib.parse.quote(str(val))

        url = _PLACEHOLDER_RE.sub(sub, str(template))
        # 缺字段就当作拿不到链接，而不是产出一个残缺 URL
        return None if (missing or "{" in url) else url
    link = dig(item, cfg.get("link"))
    if isinstance(link, str) and link.startswith(("http://", "https://")):
        return link
    return None


def build_title(item: Any, cfg: dict) -> str | None:
    fmt = str(cfg.get("format") or "json").lower()
    if isinstance(item, str):
        if fmt == "xml" or (cfg.get("title") != "$" and "<" in item):
            return _xml_field(item, cfg.get("title") or "")
        return item.strip()[:300] or None
    paths: list[str] = []
    primary = cfg.get("title")
    if isinstance(primary, list):
        paths.extend(str(p) for p in primary if p)
    elif primary:
        paths.append(str(primary))
    for fb in (cfg.get("title_fallbacks") or []):
        if fb:
            paths.append(str(fb))
    title = None
    for path in paths:
        cand = dig(item, path)
        if isinstance(cand, list):
            cand = next((t for t in cand if t), None)
        if cand not in (None, ""):
            title = str(cand).strip()
            if title:
                break
    if not title:
        return None
    prefix_field = cfg.get("title_prefix_field")
    if prefix_field:
        prefix = dig(item, str(prefix_field))
        if prefix and str(prefix).strip() and str(prefix).strip() not in title:
            title = f"[{str(prefix).strip()}] {title}"
    return title[:300] or None


@register
class ApiSourcesAdapter(Adapter):
    name = "apisources"
    kind = "api"
    primary_only = True        # 走垂直路由，补搜词没必要再打一遍

    def __init__(self, cfg: dict | None = None) -> None:
        super().__init__(cfg)
        self._last_call: dict[str, float] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self.rate_limited: set[str] = set()      # 本轮被 429 的 API（排查用）

    def _rate_lock(self, name: str) -> asyncio.Lock:
        lock = self._locks.get(name)
        if lock is None:
            lock = self._locks[name] = asyncio.Lock()
        return lock

    @property
    def apis(self) -> list[dict]:
        return self.cfg.get("apis") or load_apis()

    def select_apis(self, kw: str) -> list[dict]:
        verticals = set(classify(kw))
        if not verticals:
            return []
        picked = []
        for api in self.apis:
            tags = {str(v).strip() for v in str(api.get("vertical") or "").split(",") if v.strip()}
            if tags & verticals:
                picked.append(api)
        return picked

    async def search(self, kw: str, client: httpx.AsyncClient) -> list[RawHit]:
        apis = self.select_apis(kw)
        if not apis:
            return []
        results = await asyncio.gather(
            *(self._one(api, kw, client) for api in apis), return_exceptions=True
        )
        hits: list[RawHit] = []
        seen: set[str] = set()
        for result in results:
            if isinstance(result, BaseException):
                continue
            for hit in result:
                if hit.url in seen:
                    continue
                seen.add(hit.url)
                hits.append(hit)
        return hits

    async def _one(self, api: dict, kw: str, client: httpx.AsyncClient) -> list[RawHit]:
        name = str(api.get("name") or "api")
        url = str(api.get("url") or "").format(q=urllib.parse.quote(kw))
        if not url:
            return []

        # 限流：arXiv 明确要求每次请求间隔 ≥3 秒，连发会被 429。
        # 实测被限流时那一发要等 16 秒还返回 0 条 —— 既慢又白等。
        interval = cfg_float(api, "min_interval", 0.0)
        if interval > 0:
            async with self._rate_lock(name):
                wait = interval - (time.monotonic() - self._last_call.get(name, 0.0))
                if wait > 0:
                    await asyncio.sleep(min(wait, interval))
                self._last_call[name] = time.monotonic()

        # 个别 API 对 Accept 敏感：Kitsu（JSON:API）不带 vnd.api+json 直接 406。
        # 所以 config 里可以给单个 API 覆盖请求头，而不用为它写一个适配器。
        headers = {"User-Agent": UA, "Accept": "application/json, text/xml, */*"}
        headers.update({str(k): str(v) for k, v in (api.get("headers") or {}).items()})
        # POST 型 API（figshare 这类检索接口只收 POST body）：
        # body 里同样支持 {q}，与 url 模板保持一致的写法。
        method = str(api.get("method") or "get").upper()
        timeout = cfg_float(api, "timeout", 15)
        candidate_urls = [url] + [
            str(u).format(q=urllib.parse.quote(kw))
            for u in (api.get("fallback_urls") or [])
            if u
        ]
        resp = None
        used_url = url
        for cand_url in candidate_urls:
            used_url = cand_url
            try:
                if method in ("POST", "PUT"):
                    # 对 kw 做 JSON 字符串转义，避免查询含引号/反斜杠时破坏 JSON body
                    escaped_kw = json.dumps(kw, ensure_ascii=False)[1:-1]
                    payload = str(api.get("body") or "{}").replace("{q}", escaped_kw)
                    headers.setdefault("Content-Type", "application/json")
                    resp = await client.request(
                        method,
                        cand_url,
                        content=payload.encode("utf-8"),
                        timeout=timeout,
                        headers=headers,
                    )
                else:
                    resp = await client.get(cand_url, timeout=timeout, headers=headers)
            except httpx.HTTPError:
                resp = None
                continue
            if resp.status_code == 200:
                break
            if resp.status_code == 429:
                self.rate_limited.add(name)      # 记下来，便于排查"为什么这个 API 没结果"
                resp = None
                continue
            resp = None
        if resp is None:
            return []

        hits: list[RawHit] = []
        base_source = f"api:{name}"
        nsfw_field = api.get("nsfw_field")
        date_field = api.get("date")
        max_items = max(1, cfg_int(api, "max_items", 30))
        if str(api.get("format") or "").lower() == "html":
            for link, title in _html_items(resp.text, api)[:max_items]:
                if not link.startswith(("http://", "https://")):
                    continue
                hits.append(RawHit.fast_construct(source=base_source, kind="api", url=link,
                                                  title=title or None, origin=used_url))
            return publish_hits(hits)

        for item in parse_items(resp.text, api)[:max_items]:
            link = build_link(item, api)
            if not link:
                continue
            source = base_source
            if nsfw_field and not isinstance(item, str) and bool(dig(item, str(nsfw_field))):
                source = f"{base_source}:nsfw"
            shared_at = None
            if date_field and not isinstance(item, str):
                shared_at = parse_time(dig(item, str(date_field)))
            hits.append(
                RawHit.fast_construct(
                    source=source,
                    kind="api",
                    url=link,
                    title=build_title(item, api),
                    shared_at=shared_at,
                    origin=used_url,
                )
            )
        return publish_hits(hits)


__all__ = [
    "ApiSourcesAdapter",
    "UA",
    "build_link",
    "build_title",
    "dig",
    "dig_list",
    "load_apis",
    "parse_items",
]
