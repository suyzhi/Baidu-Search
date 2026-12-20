"""公开免鉴权网盘搜索聚合 API 适配器（影盘社 Melost / NASPT Open PanSou / QuarkRes / Quark4K）。

为什么需要它：
    许多用户未在本地启动 Docker PanSou，仅靠公共 PanSou 实例（so.252035.xyz）时
    经常遭遇 400 / 超时 / 结果稀少；即使启用了自建 PanSou，补充直连公开网盘 JSON API
    也能在 <1.5 秒内为每次查询额外召回百度、夸克、阿里、UC、迅雷多网盘结构化资源。

子源列表（全部免 Key、实测对照有效、并发隔离）：
  * melost  — 影盘社 POST https://www.melost.cn/v1/search/disk
              支持按网盘类型并发召回（默认综合 + BDY 百度 + ALY 阿里 + UC + XUNLEI 迅雷）
  * naspt   — Open PanSou GET https://api.naspt.vip/api/open/pansou/search?kw={q}
  * squark  — QuarkRes GET https://squark.cc.cd/api/search?kw={q}
  * quark4k — Quark4K Flarum JSON:API GET https://quark4k.com/api/discussions（带严格标题相关性闸门）
"""

from __future__ import annotations

import asyncio
import html as html_mod
import re
import time

import httpx

from ..core.config import cfg_bool, cfg_float, cfg_int
from ..core.http import DEFAULT_UA
from ..core.models import PanType, RawHit
from ..parsing.extract import extract_from_text, html_to_text, parse_time
from ..parsing.normalize import detect_pan_type, find_pwd, looks_like_share, parse_baidu, pwd_from_url
from ..parsing.query import query_info, term_present
from .base import Adapter, publish_hits, register

UA = DEFAULT_UA
_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")
_EXCLUDED_TYPES = frozenset({PanType.OTHER, PanType.DIRECT})
_NO_PWD_TYPES = frozenset({
    PanType.MAGNET, PanType.ED2K, PanType.DIRECT,
    PanType.GDRIVE, PanType.ONEDRIVE, PanType.MEGA,
})
_BOGUS_PWD = frozenset({"none", "null", "true", "false"})
_RAW_PWD_RE = re.compile(r"^[A-Za-z0-9]{4,8}$")

DEFAULT_MELOST_TYPES: tuple[str, ...] = ("", "BDY", "ALY", "UC", "XUNLEI")

# 进程级 Melost 403/429 冷却（避免上游限流时连续搜索继续打 5 路并发 POST）
_MELOST_COOLDOWN_UNTIL: float = 0.0


def reset_panagg_state() -> None:
    """复位进程级 PanAgg 限流冷却状态（供测试隔离使用）。"""
    global _MELOST_COOLDOWN_UNTIL
    _MELOST_COOLDOWN_UNTIL = 0.0


def _merge_hit(merged: dict[str, RawHit], hit: RawHit) -> None:
    existing = merged.get(hit.url)
    if existing is None:
        merged[hit.url] = hit
    elif not existing.pwd and hit.pwd:
        merged[hit.url] = existing.model_copy(update={"pwd": hit.pwd})


def _clean_text(raw: object, *, limit: int = 300) -> str | None:
    if not raw:
        return None
    txt = html_mod.unescape(_TAG_RE.sub("", str(raw)))
    txt = _SPACE_RE.sub(" ", txt).strip()
    return txt[:limit] or None


def _clean_pwd(raw: object, url: str, pan_type: PanType) -> str | None:
    if pan_type in _NO_PWD_TYPES:
        return None
    if raw is not None:
        s = str(raw).strip()
        if s:
            extracted = find_pwd(s)
            if extracted:
                return extracted
            if _RAW_PWD_RE.fullmatch(s) and s.lower() not in _BOGUS_PWD:
                return s
    return pwd_from_url(url)


def _relevant(text: str | None, kw: str) -> bool:
    if not text:
        return False
    info = query_info(kw)
    terms = info.required or info.terms
    if not terms:
        return False
    return any(term_present(text, t) for t in terms)


def _build_hit(
    *,
    url: str,
    raw_pwd: object,
    source: str,
    kind: str,
    title: str | None,
    shared_at: object,
    origin: str | None = None,
) -> RawHit | None:
    url = (url or "").strip()
    if not url:
        return None
    try:
        pan_type = detect_pan_type(url)
        if pan_type in _EXCLUDED_TYPES:
            return None
        if not looks_like_share(pan_type, url):
            return None
        if pan_type is PanType.BAIDU:
            surl, _ = parse_baidu(url)
            if not surl:
                return None
        pwd = _clean_pwd(raw_pwd, url, pan_type)
    except Exception:
        return None
    return RawHit.fast_construct(
        source=source,
        kind=kind,
        url=url,
        pwd=pwd,
        title=title,
        shared_at=parse_time(shared_at),
        origin=origin,
    )


@register
class PanAggAdapter(Adapter):
    """免鉴权公开网盘搜索聚合 API 适配器。"""

    name = "panagg"
    kind = "panagg"
    primary_only = True

    def __init__(self, cfg: dict | None = None) -> None:
        super().__init__(cfg)
        self.enable_melost = cfg_bool(self.cfg, "melost", True)
        self.enable_naspt = cfg_bool(self.cfg, "naspt", True)
        self.enable_squark = cfg_bool(self.cfg, "squark", True)
        self.enable_quark4k = cfg_bool(self.cfg, "quark4k", True)
        self.api_timeout = cfg_float(self.cfg, "api_timeout", 8.0)
        self.melost_cooldown = max(5.0, cfg_float(self.cfg, "melost_cooldown", 60.0))
        self.melost_size = max(5, min(30, cfg_int(self.cfg, "melost_size", 15)))
        raw_types = self.cfg.get("melost_types")
        if isinstance(raw_types, (list, tuple)) and raw_types:
            self.melost_types: tuple[str, ...] = tuple(str(t) for t in raw_types)
        else:
            self.melost_types = DEFAULT_MELOST_TYPES

    async def search(self, kw: str, client: httpx.AsyncClient) -> list[RawHit]:
        kw = (kw or "").strip()
        if not kw:
            return []

        tasks = []
        if self.enable_melost:
            tasks.append(self._search_melost(kw, client))
        if self.enable_naspt:
            tasks.append(self._search_open_pansou(
                kw,
                client,
                url="https://api.naspt.vip/api/open/pansou/search",
                source="panagg:naspt",
            ))
        if self.enable_squark:
            tasks.append(self._search_open_pansou(
                kw,
                client,
                url="https://squark.cc.cd/api/search",
                source="panagg:squark",
            ))
        if self.enable_quark4k:
            tasks.append(self._search_quark4k(kw, client))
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

    # ------------------------------------------------------------------ 影盘社 Melost
    async def _search_melost(self, kw: str, client: httpx.AsyncClient) -> list[RawHit]:
        global _MELOST_COOLDOWN_UNTIL
        if time.monotonic() < _MELOST_COOLDOWN_UNTIL:
            return []
        headers = {
            "User-Agent": UA,
            "Accept": "application/json",
            "Referer": "https://www.melost.cn/",
            "Origin": "https://www.melost.cn",
        }

        async def _one_type(dtype: str) -> list[RawHit]:
            global _MELOST_COOLDOWN_UNTIL
            if time.monotonic() < _MELOST_COOLDOWN_UNTIL:
                return []
            body: dict[str, object] = {"q": kw, "page": 1, "size": self.melost_size}
            if dtype:
                body["type"] = dtype
            try:
                resp = await client.post(
                    "https://www.melost.cn/v1/search/disk",
                    json=body,
                    headers=headers,
                    timeout=self.api_timeout,
                )
            except httpx.HTTPError:
                return []
            if resp.status_code in (403, 429):
                cd = self.melost_cooldown
                ra = resp.headers.get("retry-after")
                if ra and ra.strip().isdigit():
                    cd = max(10.0, min(180.0, float(ra.strip())))
                _MELOST_COOLDOWN_UNTIL = max(_MELOST_COOLDOWN_UNTIL, time.monotonic() + cd)
                return []
            if resp.status_code != 200:
                return []
            try:
                payload = resp.json()
            except ValueError:
                return []
            data = payload.get("data") if isinstance(payload, dict) else None
            items = data.get("list") if isinstance(data, dict) else None
            if not isinstance(items, list):
                return []

            out: list[RawHit] = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                title = _clean_text(item.get("disk_name"))
                files_txt = _clean_text(item.get("files"), limit=500) or ""
                if not _relevant(f"{title or ''} {files_txt}", kw):
                    continue
                url = str(item.get("link") or item.get("url") or "").strip()
                hit = _build_hit(
                    url=url,
                    raw_pwd=item.get("disk_pass") or item.get("password"),
                    source="panagg:melost",
                    kind=self.kind,
                    title=title,
                    shared_at=item.get("shared_time") or item.get("update_time"),
                )
                if hit is not None:
                    out.append(hit)
            return out

        batches = await asyncio.gather(*(_one_type(t) for t in self.melost_types), return_exceptions=True)
        merged: dict[str, RawHit] = {}
        for batch in batches:
            if isinstance(batch, BaseException):
                continue
            for hit in batch:
                _merge_hit(merged, hit)
        return publish_hits(list(merged.values()))

    # ------------------------------------------------------------------ Open PanSou JSON (naspt / squark)
    async def _search_open_pansou(
        self,
        kw: str,
        client: httpx.AsyncClient,
        *,
        url: str,
        source: str,
    ) -> list[RawHit]:
        try:
            resp = await client.get(
                url,
                params={"kw": kw},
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
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, list):
            return []

        merged: dict[str, RawHit] = {}
        for entry in data:
            if not isinstance(entry, dict):
                continue
            entry_title = _clean_text(entry.get("title"))
            content = _clean_text(entry.get("content"), limit=500) or ""
            entry_time = entry.get("datetime")
            links = entry.get("links")
            if isinstance(links, list) and links:
                fallback_pwd = find_pwd(content) if (len(links) == 1 and content) else None
                for lk in links:
                    if not isinstance(lk, dict):
                        continue
                    title = _clean_text(lk.get("work_title")) or entry_title
                    if not _relevant(f"{title or ''} {entry_title or ''} {content}", kw):
                        continue
                    hit = _build_hit(
                        url=str(lk.get("url") or ""),
                        raw_pwd=lk.get("password") or fallback_pwd,
                        source=source,
                        kind=self.kind,
                        title=title,
                        shared_at=lk.get("datetime") or entry_time,
                    )
                    if hit is not None:
                        _merge_hit(merged, hit)
            elif content and _relevant(f"{entry_title or ''} {content}", kw):
                for h in extract_from_text(
                    f"{entry_title or ''}\n{content}",
                    source=source,
                    kind=self.kind,
                    title=entry_title,
                    shared_at=entry_time,
                ):
                    if detect_pan_type(h.url) in _EXCLUDED_TYPES:
                        continue
                    _merge_hit(merged, h)
        return publish_hits(list(merged.values()))

    # ------------------------------------------------------------------ Quark4K Flarum JSON:API
    async def _search_quark4k(self, kw: str, client: httpx.AsyncClient) -> list[RawHit]:
        try:
            resp = await client.get(
                "https://quark4k.com/api/discussions",
                params={"filter[q]": kw, "include": "firstPost", "page[limit]": 12},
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
        discussions = payload.get("data") if isinstance(payload, dict) else None
        included = payload.get("included") if isinstance(payload, dict) else None
        if not isinstance(discussions, list):
            return []

        posts_by_id: dict[str, str] = {}
        if isinstance(included, list):
            for inc in included:
                if isinstance(inc, dict) and inc.get("type") == "posts":
                    pid = str(inc.get("id") or "")
                    attrs = inc.get("attributes")
                    if pid and isinstance(attrs, dict):
                        posts_by_id[pid] = str(attrs.get("contentHtml") or "")

        hits: list[RawHit] = []
        seen: set[str] = set()
        for disc in discussions:
            if not isinstance(disc, dict):
                continue
            did = str(disc.get("id") or "")
            attrs = disc.get("attributes")
            if not isinstance(attrs, dict):
                continue
            title = _clean_text(attrs.get("title"))
            # Flarum MySQL 全文检索会把中文拆字（搜「三体」会匹配「第三季」），
            # 因此必须过严格标题相关性闸门，避免误收无关影视贴。
            if not _relevant(title, kw):
                continue
            rels = disc.get("relationships")
            fp = rels.get("firstPost") if isinstance(rels, dict) else None
            fp_data = fp.get("data") if isinstance(fp, dict) else None
            fp_id = str(fp_data.get("id") or "") if isinstance(fp_data, dict) else ""
            raw_html = posts_by_id.get(fp_id, "")
            if not raw_html:
                continue
            origin = f"https://quark4k.com/d/{did}" if did else "https://quark4k.com/"
            shared_at = parse_time(attrs.get("createdAt"))
            plain = html_to_text(raw_html)
            for txt in (plain, raw_html):
                for h in extract_from_text(
                    txt,
                    source="panagg:quark4k",
                    kind=self.kind,
                    origin=origin,
                    title=title,
                    shared_at=shared_at,
                ):
                    if detect_pan_type(h.url) in _EXCLUDED_TYPES:
                        continue
                    if h.url not in seen:
                        seen.add(h.url)
                        hits.append(h)
        return publish_hits(hits)


__all__ = ["DEFAULT_MELOST_TYPES", "PanAggAdapter", "reset_panagg_state"]
