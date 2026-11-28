"""CLI 终端渲染、摘要面板、类型解析与结果导出。"""

from __future__ import annotations

import csv
import json
from pathlib import Path

import typer
from rich.console import Console
from rich.panel import Panel

from ..core.models import PanType, Resource, Status
from ..parsing.extract import excerpt

console = Console()

STATUS_STYLE = {
    Status.ALIVE: "bold green",
    Status.NEED_PWD: "green",
    Status.WRONG_PWD: "yellow",
    Status.UNKNOWN: "yellow",
    Status.UNCHECKED: "dim",
    Status.UNSUPPORTED: "dim",
    Status.DEAD: "red",
    Status.NOT_FOUND: "red",
}

TYPE_ALIASES = {
    "bd": "baidu",
    "baidupan": "baidu",
    "百度": "baidu",
    "百度网盘": "baidu",
    "夸克": "quark",
    "阿里": "aliyun",
    "阿里云盘": "aliyun",
    "迅雷": "xunlei",
    "天翼": "tianyi",
    "磁力": "magnet",
}


def parse_types(value: str | None) -> list[PanType] | None:
    if not value:
        return None
    out: list[PanType] = []
    for part in value.replace("，", ",").split(","):
        token = part.strip().lower()
        if not token:
            continue
        token = TYPE_ALIASES.get(token, token)
        try:
            out.append(PanType(token))
        except ValueError:
            valid = ", ".join(t.value for t in PanType)
            raise typer.BadParameter(f"未知网盘类型 {part!r}；可选：{valid}")
    return out or None


def truncate(text: str | None, width: int) -> str:
    if not text:
        return ""
    text = " ".join(text.split())
    return text if len(text) <= width else text[: width - 1] + "…"


def render_resources(resources: list[Resource], outcome, *, show_origins: bool) -> None:
    """列表式输出：一行状态、一行标题、一行链接、一行提取码，方便直接复制。"""
    for i, res in enumerate(resources, 1):
        style = STATUS_STYLE.get(res.status, "")
        head = f"[{style}]{res.status_label}[/{style}]" if style else res.status_label
        meta = [res.pan_type.label]
        if res.hit_count > 1:
            meta.append(f"命中{res.hit_count}次")
        if res.sources:
            meta.append(truncate("、".join(res.sources[:2]), 40))
        if res.size:
            meta.append(res.size)
        if res.shared_at:
            meta.append(res.shared_at.strftime("%Y-%m-%d"))

        console.print(f"[bold cyan]{i:>2}.[/bold cyan] {head} [dim]· {' · '.join(meta)}[/dim]")
        if res.title:
            console.print(f"    [white]{excerpt(res.title, outcome.keyword, 100)}[/white]")
        console.print(f"    {res.open_url()}")
        if res.pwd:
            console.print(f"    [bold yellow]提取码: {res.pwd}[/bold yellow]")
        if show_origins and res.origins:
            console.print(f"    [dim]来源页: {res.origins[0]}[/dim]")
        console.print()


def build_summary(outcome, resources: list[Resource]) -> Panel:
    by_type: dict[str, int] = {}
    for res in resources:
        by_type[res.pan_type.label] = by_type.get(res.pan_type.label, 0) + 1
    parts = [f"{k} {v}" for k, v in sorted(by_type.items(), key=lambda kv: -kv[1])]
    vstats = outcome.verify_stats or {}
    lines = [
        f"关键词 [bold]{outcome.keyword}[/bold] ｜ 数据源 {', '.join(outcome.used_sources) or '-'}",
        f"原始命中 [bold]{outcome.raw_hits}[/bold] → 去重 [bold]{outcome.dedup_count}[/bold] → 本次显示 [bold]{len(resources)}[/bold]"
        + (f"（{'、'.join(parts)}）" if parts else ""),
    ]
    if len(outcome.queries_used) > 1:
        lines.append(
            f"[dim]原始查询召回不足，已自动补搜：{'、'.join(outcome.queries_used[1:])}[/dim]"
        )
    if getattr(outcome, "adult_pruned", 0):
        lines.append(
            f"已按 --sfw 过滤成人来源命中 [bold]{outcome.adult_pruned}[/bold] 条"
            f"[dim]（javdb / sukebei，可在 sources.yaml 的 adult_sources 调整）[/dim]"
        )
    if outcome.irrelevant_pruned:
        lines.append(f"已过滤明确无关结果 {outcome.irrelevant_pruned} 条")
    if outcome.verify_timeout_skipped:
        lines.append(f"验活等待已结束，保留 {outcome.verify_timeout_skipped} 条未校验结果")
    if vstats:
        pruned = outcome.pruned
        lines.append(
            f"验活：存活 [green]{vstats.get('alive', 0)}[/green] ｜ "
            f"失效 [red]{vstats.get('dead', 0)}[/red] ｜ "
            f"剔除 [bold]{pruned}[/bold] ｜ "
            f"缓存命中 {vstats.get('cache_hit', 0)} ｜ "
            f"实际请求 {vstats.get('checked', 0)}"
        )
        by_service = vstats.get("by_service") or {}
        if by_service:
            seg = []
            for name, s in sorted(by_service.items(), key=lambda kv: -kv[1]["checked"]):
                seg.append(
                    f"{name} {s['alive']}活/{s['dead']}死"
                    + (f"/{s['other']}其他" if s.get("other") else "")
                )
            lines.append("[dim]按网盘：" + " ｜ ".join(seg) + "[/dim]")
        unsupported = vstats.get("unsupported", 0)
        if unsupported and outcome.strict:
            lines.append(
                f"[dim]已按严格模式剔除 {unsupported} 条不支持验活的网盘"
                f"（迅雷/UC/123/PikPak/磁力）[/dim]"
            )
        elif unsupported:
            lines.append(
                f"[yellow]⚠ 保留 {unsupported} 条不支持验活的网盘结果"
                f"（迅雷/UC/123/PikPak/磁力），它们**未经验证**，可能已失效；"
                f"加 --strict 可一并剔除[/yellow]"
            )
    if outcome.degraded:
        lines.append(
            f"[bold yellow]⚠ 召回降级：{'、'.join(outcome.degraded)} 失败/超时，"
            f"本次结果可能不全[/bold yellow]"
        )
    if getattr(outcome, "from_cache", False):
        lines.append("[dim]（来自查询缓存，结果与上一次同词搜索一致）[/dim]")
    if outcome.errors:
        for name, err in outcome.errors.items():
            lines.append(f"[yellow]⚠ {name} 失败：{truncate(err, 120)}[/yellow]")
    return Panel("\n".join(lines), title="pansearch", border_style="cyan")


def export_json(path: Path, outcome, resources: list[Resource]) -> None:
    payload = {
        "keyword": outcome.keyword,
        "raw_hits": outcome.raw_hits,
        "used_sources": outcome.used_sources,
        "errors": outcome.errors,
        "verify_stats": outcome.verify_stats,
        "results": [
            {
                **res.to_row(),
                "score": res.score,
                "key": res.key,
                "surl": res.surl,
                "pwd": res.pwd,
                "status": res.status.value,
                "errno": (res.verify.errno if res.verify else None),
                "sources": res.sources,
                "origins": res.origins,
                "hit_count": res.hit_count,
            }
            for res in resources
        ],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def export_csv(path: Path, resources: list[Resource]) -> None:
    rows = [res.to_row() for res in resources]
    with path.open("w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


__all__ = [
    "STATUS_STYLE",
    "TYPE_ALIASES",
    "build_summary",
    "console",
    "export_csv",
    "export_json",
    "parse_types",
    "render_resources",
    "truncate",
]
