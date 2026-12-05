"""Web API 请求模型、参数解析与结果序列化。"""

from __future__ import annotations

from typing import Optional

from fastapi import HTTPException
from pydantic import BaseModel, Field

from ..adapters import REGISTRY
from ..core.models import PanType
from ..parsing.extract import excerpt
from ..search.pipeline import SearchOutcome

# 一次按需验活最多多少条：前端每次"显示更多"露出 30 条
VERIFY_MAX_ITEMS = 60

# 与 CLI / 内联查询操作符保持一致的网盘别名表（小写简体）
TYPE_ALIASES: dict[str, str] = {
    "bd": "baidu",
    "baidupan": "baidu",
    "百度": "baidu",
    "百度网盘": "baidu",
    "度盘": "baidu",
    "qk": "quark",
    "夸克": "quark",
    "夸克网盘": "quark",
    "ali": "aliyun",
    "alipan": "aliyun",
    "阿里": "aliyun",
    "阿里云": "aliyun",
    "阿里云盘": "aliyun",
    "xl": "xunlei",
    "迅雷": "xunlei",
    "迅雷云盘": "xunlei",
    "迅雷网盘": "xunlei",
    "189": "tianyi",
    "天翼": "tianyi",
    "天翼云": "tianyi",
    "天翼云盘": "tianyi",
    "uc网盘": "uc",
    "123pan": "123",
    "p123": "123",
    "123网盘": "123",
    "123云盘": "123",
    "115pan": "115",
    "p115": "115",
    "115网盘": "115",
    "139": "mobile",
    "移动": "mobile",
    "移动云盘": "mobile",
    "和彩云": "mobile",
    "光鸭": "guangya",
    "光鸭云盘": "guangya",
    "蓝奏": "lanzou",
    "蓝奏云": "lanzou",
    "城通": "ctfile",
    "城通网盘": "ctfile",
    "kdocs": "doc",
    "文档": "doc",
    "在线文档": "doc",
    "金山文档": "doc",
    "腾讯文档": "doc",
    "google": "gdrive",
    "谷歌网盘": "gdrive",
    "谷歌云盘": "gdrive",
    "gd": "gdrive",
    "1drv": "onedrive",
    "微软网盘": "onedrive",
    "电驴": "ed2k",
    "bt": "magnet",
    "磁力": "magnet",
    "磁力链接": "magnet",
    "直链": "direct",
    "直链资源": "direct",
}


class VerifyItem(BaseModel):
    url: str = Field(..., max_length=2000)
    pwd: Optional[str] = Field(None, max_length=32)


class VerifyRequest(BaseModel):
    items: list[VerifyItem] = Field(..., max_length=VERIFY_MAX_ITEMS)
    no_cache: bool = False


def parse_types(types: str | None) -> list[PanType] | None:
    """解析逗号（含中文逗号）分隔的网盘类型，支持大小写与中英文别名；未知值抛 422。"""
    if not types or not isinstance(types, str):
        return None
    type_list: list[PanType] = []
    for raw in types.replace("，", ",").split(","):
        token = raw.strip().lower()
        if not token:
            continue
        mapped = TYPE_ALIASES.get(token, token)
        try:
            pan = PanType(mapped)
        except ValueError:
            # 不能静默跳过：一个都不认识时会退化成 types=None（= 不过滤），
            # 调用方以为限定了类型，实际拿到全部网盘的结果。
            raise HTTPException(status_code=422, detail=f"未知网盘类型: {raw.strip()!r}")
        if pan not in type_list:
            type_list.append(pan)
    return type_list or None


def parse_sources(sources: str | None) -> list[str] | None:
    """解析逗号（含中文逗号）分隔的数据源名称并校验是否在 REGISTRY 中；未知值抛 422。"""
    if not sources or not isinstance(sources, str):
        return None
    out: list[str] = []
    for raw in sources.replace("，", ",").split(","):
        token = raw.strip().lower()
        if not token:
            continue
        if token not in REGISTRY:
            valid = ", ".join(sorted(REGISTRY))
            raise HTTPException(
                status_code=422,
                detail=f"未知数据源: {raw.strip()!r}；可选: {valid}",
            )
        if token not in out:
            out.append(token)
    return out or None


def status_fields(res) -> dict:
    """结果卡片上与验活有关的字段（搜索结果和按需验活共用，保证两边口径一致）。"""
    return {
        "status": res.status.value,
        "status_label": res.status_label,
        "alive": res.status.alive,
        "pwd_verified": res.pwd_verified,
        "errno": res.verify.errno if res.verify else None,
        "note": res.verify.note if res.verify else None,
        "method": res.verify.method if res.verify else None,
    }


def verify_response_item(item: VerifyItem, res) -> dict:
    """序列化 `/api/verify` 单条响应，回填验活接口发现的 title_hint / size_hint。"""
    if res is None:
        return {
            "url": item.url,
            "status": "unchecked",
            "status_label": "未校验",
            "alive": False,
        }
    out = {"url": item.url, **status_fields(res)}
    title = res.title or (res.verify.title_hint if res.verify else None)
    size = res.size or (res.verify.size_hint if res.verify else None)
    if title:
        out["title"] = title
        out["display_title"] = excerpt(title, "", 110)
    if size:
        out["size"] = size
    return out


def serialize_outcome(outcome: SearchOutcome, limit: int) -> dict:
    results = outcome.resources[:limit]
    # 全量结果（不止 limit 条）里每种网盘有多少条：前端据此在筛选芯片上显示数量，
    # 并在本地切换类型，不必为换个网盘类型把整次搜索重跑一遍。
    type_counts: dict[str, int] = {}
    for res in outcome.resources:
        type_counts[res.pan_type.value] = type_counts.get(res.pan_type.value, 0) + 1

    return {
        "type_counts": type_counts,
        "total": len(outcome.resources),
        "keyword": outcome.keyword,
        "raw_hits": outcome.raw_hits,
        "dedup_count": outcome.dedup_count,
        "pruned": outcome.pruned,
        "irrelevant_pruned": outcome.irrelevant_pruned,
        "excluded_pruned": outcome.excluded_pruned,
        "verify_budget_skipped": outcome.verify_budget_skipped,
        "verify_timeout_skipped": outcome.verify_timeout_skipped,
        "timings": outcome.timings,
        "strict": outcome.strict,
        "shown": len(results),
        "alive_count": outcome.alive_count,
        "used_sources": outcome.used_sources,
        "queries_used": outcome.queries_used,
        "errors": outcome.errors,
        "degraded": outcome.degraded,
        "source_report": outcome.source_report,
        "from_cache": outcome.from_cache,
        # 过滤掉多少条要如实说，否则用户只会看到"结果变少了但不知道为什么"
        "nsfw_pruned": outcome.nsfw_pruned,
        "adult_pruned": outcome.adult_pruned,
        "dead_skipped": outcome.dead_skipped,
        "verify_stats": outcome.verify_stats,
        "results": [
            {
                "title": res.title,
                "display_title": excerpt(res.title, outcome.keyword, 110),
                "pan_type": res.pan_type.value,
                "pan_label": res.pan_type.label,
                "url": res.open_url(),
                "copy_text": res.copy_text(),
                "pwd": res.pwd,
                **status_fields(res),
                "sources": res.sources,
                "kinds": res.kinds,
                "origins": res.origins,
                "hit_count": res.hit_count,
                "size": res.size,
                "shared_at": res.shared_at.strftime("%Y-%m-%d") if res.shared_at else None,
                "score": res.score,
                "work_group": res.work_group,
                "group_size": res.group_size,
            }
            for res in results
        ],
    }


__all__ = [
    "TYPE_ALIASES",
    "VERIFY_MAX_ITEMS",
    "VerifyItem",
    "VerifyRequest",
    "parse_sources",
    "parse_types",
    "serialize_outcome",
    "status_fields",
    "verify_response_item",
]
