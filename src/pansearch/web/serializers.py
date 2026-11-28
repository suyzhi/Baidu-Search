"""Web API 请求模型、参数解析与结果序列化。"""

from __future__ import annotations

from typing import Optional

from fastapi import HTTPException
from pydantic import BaseModel, Field

from ..core.models import PanType
from ..parsing.extract import excerpt
from ..search.pipeline import SearchOutcome

# 一次按需验活最多多少条：前端每次"显示更多"露出 30 条
VERIFY_MAX_ITEMS = 60


class VerifyItem(BaseModel):
    url: str = Field(..., max_length=2000)
    pwd: Optional[str] = Field(None, max_length=32)


class VerifyRequest(BaseModel):
    items: list[VerifyItem] = Field(..., max_length=VERIFY_MAX_ITEMS)


def parse_types(types: str | None) -> list[PanType] | None:
    type_list: list[PanType] | None = None
    if types:
        type_list = []
        for token in types.split(","):
            token = token.strip()
            if not token:
                continue
            try:
                type_list.append(PanType(token))
            except ValueError:
                # 不能静默跳过：一个都不认识时会退化成 types=None（= 不过滤），
                # 调用方以为限定了类型，实际拿到全部网盘的结果。
                raise HTTPException(status_code=422, detail=f"未知网盘类型: {token!r}")
        type_list = type_list or None
    return type_list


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
                "origins": res.origins,
                "hit_count": res.hit_count,
                "size": res.size,
                "shared_at": res.shared_at.strftime("%Y-%m-%d") if res.shared_at else None,
                "score": res.score,
            }
            for res in results
        ],
    }


__all__ = [
    "VERIFY_MAX_ITEMS",
    "VerifyItem",
    "VerifyRequest",
    "parse_types",
    "serialize_outcome",
    "status_fields",
]
