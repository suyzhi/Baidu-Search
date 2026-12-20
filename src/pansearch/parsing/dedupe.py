"""去重：把多源命中的同一分享合并成一条 Resource。"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timezone

from ..core.models import PanType, RawHit, Resource
from .normalize import (
    fast_classify_url,
    normalize_url,
    parse_baidu,
    pwd_from_url,
    resource_key,
    safe_urlsplit,
)


_NO_PWD_TYPES = frozenset({
    PanType.MAGNET, PanType.ED2K, PanType.DIRECT,
    PanType.GDRIVE, PanType.ONEDRIVE, PanType.MEGA,
})


def _pick_longer(a: str | None, b: str | None) -> str | None:
    if not a:
        return b
    if not b:
        return a
    return a if len(a) >= len(b) else b


def _norm_dt(dt: datetime | None) -> datetime | None:
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _rrf(rank: int | None) -> float:
    """Reciprocal Rank Fusion 的单路贡献；无名次（来源不提供排序）时不计。"""
    if rank is None or rank < 0:
        return 0.0
    return 1.0 / (60.0 + rank)


def build_resources(hits: Iterable[RawHit]) -> list[Resource]:
    """按分享指纹合并，保留全部来源信息（单次 URL 拆解快路径）。"""
    buckets: dict[str, Resource] = {}
    ranks: dict[str, dict[str, float]] = {}
    _fast_classify = fast_classify_url
    _fast_construct = Resource.fast_construct
    _OTHER = PanType.OTHER
    _BAIDU = PanType.BAIDU
    _DIRECT = PanType.DIRECT
    _NO_PWD = _NO_PWD_TYPES
    _UTC = timezone.utc

    for hit in hits:
        url = hit.url
        pan_type, surl, key, norm_url = _fast_classify(url)
        if pan_type is _OTHER:
            parsed = safe_urlsplit(url)
            if hit.kind == "api" and parsed.scheme.lower() in ("http", "https") and parsed.netloc:
                pan_type = _DIRECT
            else:
                continue
        pwd = hit.pwd
        if key is None:
            if not pwd and pan_type not in _NO_PWD:
                if "?" in url or "#" in url or "&" in url or "%" in url or not url.isascii():
                    pwd = pwd_from_url(url)
            if pan_type is _BAIDU:
                surl, _ = parse_baidu(url)
            key = resource_key(pan_type, url, surl)

        # 同一来源转发/补搜命中只取最佳名次，不能伪装成独立来源叠加。
        rank = hit.rank
        rrf_val = 0.0 if (rank is None or rank < 0) else 1.0 / (60.0 + rank)
        source = hit.source
        res = buckets.get(key)

        if res is None:
            ranks[key] = {source: rrf_val}
            title = hit.title
            query = hit.query
            relaxed = hit.relaxed
            origin = hit.origin
            shared_at = hit.shared_at
            if shared_at is not None and shared_at.tzinfo is None:
                shared_at = shared_at.replace(tzinfo=_UTC)
            buckets[key] = _fast_construct(
                key=key,
                pan_type=pan_type,
                url=norm_url if norm_url is not None else normalize_url(pan_type, url, surl, pwd),
                surl=surl,
                pwd=pwd,
                title=title,
                titles=[title] if title else [],
                size=hit.size,
                shared_at=shared_at,
                sources=[source],
                kinds=[hit.kind],
                origins=[origin] if origin else [],
                hit_count=1,
                from_primary=not relaxed,
                # 只记**非补搜**的命中词（主查询 / 别名）。
                queries=[query] if (query and not relaxed) else [],
                rrf=rrf_val,
            )
            continue

        # 合并（直接写 __dict__ 避免 Pydantic __setattr__ 热循环开销 + O(1) 增量 RRF）
        d = res.__dict__
        d["hit_count"] += 1
        contributions = ranks[key]
        prev_rrf = contributions.get(source)
        if prev_rrf is None:
            contributions[source] = rrf_val
            if rrf_val:
                d["rrf"] += rrf_val
        elif rrf_val > prev_rrf:
            contributions[source] = rrf_val
            d["rrf"] += rrf_val - prev_rrf
        query = hit.query
        relaxed = hit.relaxed
        if query and not relaxed:
            queries = d["queries"]
            if query not in queries:
                queries.append(query)
        if not relaxed:
            d["from_primary"] = True
        if pwd and not d["pwd"]:
            d["pwd"] = pwd
            d["url"] = normalize_url(pan_type, url, surl, pwd)
        title = hit.title
        if title:
            titles = d["titles"]
            if title not in titles:
                titles.append(title)
            cur_title = d["title"]
            if not cur_title or len(title) > len(cur_title):
                d["title"] = title
        if hit.size and not d["size"]:
            d["size"] = hit.size
        shared_at = hit.shared_at
        if shared_at is not None:
            if shared_at.tzinfo is None:
                shared_at = shared_at.replace(tzinfo=_UTC)
            cur_at = d["shared_at"]
            if cur_at is None or shared_at < cur_at:
                d["shared_at"] = shared_at
        sources = d["sources"]
        if source not in sources:
            sources.append(source)
        kinds = d["kinds"]
        kind = hit.kind
        if kind not in kinds:
            kinds.append(kind)
        origin = hit.origin
        if origin:
            origins = d["origins"]
            if len(origins) < 8 and origin not in origins:
                origins.append(origin)

    return list(buckets.values())
