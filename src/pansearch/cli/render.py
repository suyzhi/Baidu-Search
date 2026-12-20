"""CLI 终端渲染、摘要面板、类型解析、剪贴板与结果导出。"""

from __future__ import annotations

import csv
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import typer
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel

if TYPE_CHECKING:
    from ..core.models import PanType, Resource

console = Console()
# 提示 / 进度 / 汇总走 stderr 的场景（verify --alive-only / --json -：stdout 只留纯净输出，方便管道）
err_console = Console(stderr=True)

# Status 是 str Enum，字符串键与 Status 枚举值哈希和相等性完全等价，免去启动时导入 pydantic
STATUS_STYLE = {
    "alive": "bold green",
    "need_pwd": "green",
    "wrong_pwd": "yellow",
    "unknown": "yellow",
    "unchecked": "dim",
    "unsupported": "dim",
    "dead": "red",
    "not_found": "red",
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
    "移动": "mobile",
    "光鸭": "guangya",
    "蓝奏": "lanzou",
    "城通": "ctfile",
    "kdocs": "doc",
    "文档": "doc",
    "在线文档": "doc",
    "金山文档": "doc",
    "腾讯文档": "doc",
    "谷歌网盘": "gdrive",
    "电驴": "ed2k",
    "磁力": "magnet",
}

CSV_FIELDS: tuple[str, ...] = (
    "标题",
    "网盘",
    "链接",
    "提取码",
    "状态",
    "来源",
    "命中次数",
    "大小",
    "分享时间",
    "来源页面",
)


def parse_types(value: str | None) -> list[PanType] | None:
    if not value:
        return None
    from ..core.models import PanType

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


def copy_to_clipboard(text: str) -> tuple[bool, str]:
    """跨平台复制到系统剪贴板（pbcopy / wl-copy / xclip / xsel / clip）。"""
    candidates: list[list[str]]
    if sys.platform == "darwin":
        candidates = [["pbcopy"]]
    elif sys.platform.startswith("win"):
        candidates = [["clip"]]
    else:
        candidates = [
            ["wl-copy"],
            ["xclip", "-selection", "clipboard"],
            ["xsel", "--clipboard", "--input"],
            ["pbcopy"],
        ]

    for cmd in candidates:
        exe = shutil.which(cmd[0])
        if not exe:
            continue
        try:
            subprocess.run(
                [exe, *cmd[1:]],
                input=text,
                text=True,
                check=True,
                timeout=5,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            return True, cmd[0]
        except (OSError, subprocess.SubprocessError) as exc:
            return False, f"{cmd[0]} 执行失败: {exc}"
    return False, "未找到可用的剪贴板工具（pbcopy / wl-copy / xclip / xsel / clip）"


def render_resources(resources: list[Resource], outcome, *, show_origins: bool) -> None:
    """列表式输出：一行状态、一行标题、一行链接、一行提取码，方便直接复制。"""
    from ..parsing.extract import excerpt

    for i, res in enumerate(resources, 1):
        style = STATUS_STYLE.get(res.status, "")
        status_text = escape(res.status_label)
        head = f"[{style}]{status_text}[/{style}]" if style else status_text
        meta = [res.pan_type.label]
        if res.hit_count > 1:
            meta.append(f"命中{res.hit_count}次")
        if res.sources:
            meta.append(truncate("、".join(res.sources[:2]), 40))
        if res.size:
            meta.append(res.size)
        if res.shared_at:
            meta.append(res.shared_at.strftime("%Y-%m-%d"))

        console.print(
            f"[bold cyan]{i:>2}.[/bold cyan] {head} [dim]· {escape(' · '.join(meta))}[/dim]"
        )
        if res.title:
            title_snippet = excerpt(res.title, outcome.keyword, 100)
            console.print(f"    [white]{escape(title_snippet)}[/white]")
        console.print(f"    {escape(res.open_url())}")
        if res.pwd:
            console.print(f"    [bold yellow]提取码: {escape(res.pwd)}[/bold yellow]")
        if show_origins and res.origins:
            console.print(f"    [dim]来源页: {escape(res.origins[0])}[/dim]")
        console.print()


def build_summary(outcome, resources: list[Resource]) -> Panel:
    by_type: dict[str, int] = {}
    for res in resources:
        by_type[res.pan_type.label] = by_type.get(res.pan_type.label, 0) + 1
    parts = [f"{k} {v}" for k, v in sorted(by_type.items(), key=lambda kv: -kv[1])]
    vstats = outcome.verify_stats or {}
    total_matched = len(outcome.resources)
    shown = len(resources)
    if shown < total_matched:
        count_seg = f"匹配 [bold]{total_matched}[/bold]（本次显示 [bold]{shown}[/bold]）"
    else:
        count_seg = f"本次显示 [bold]{shown}[/bold]（共 [bold]{total_matched}[/bold]）"

    lines = [
        f"关键词 [bold]{escape(str(outcome.keyword))}[/bold] ｜ "
        f"数据源 {escape(', '.join(outcome.used_sources) or '-')}",
        f"原始命中 [bold]{outcome.raw_hits}[/bold] → 去重 [bold]{outcome.dedup_count}[/bold] → "
        + count_seg
        + (f"（{escape('、'.join(parts))}）" if parts else ""),
    ]
    if len(outcome.queries_used) > 1:
        extra_q = escape("、".join(outcome.queries_used[1:]))
        lines.append(f"[dim]原始查询召回不足，已自动补搜：{extra_q}[/dim]")
    dead_skipped = getattr(outcome, "dead_skipped", 0)
    if dead_skipped:
        lines.append(f"已跳过永久死链 [bold]{dead_skipped}[/bold] 条")
    adult_pruned = getattr(outcome, "adult_pruned", 0)
    nsfw_pruned = getattr(outcome, "nsfw_pruned", 0)
    if adult_pruned or nsfw_pruned:
        segs = []
        if adult_pruned:
            segs.append(f"命中 [bold]{adult_pruned}[/bold] 条")
        if nsfw_pruned:
            segs.append(f"资源 [bold]{nsfw_pruned}[/bold] 条")
        lines.append(
            f"已按 --sfw 过滤成人来源：{' / '.join(segs)}"
            f"[dim]（javdb / sukebei，可在 sources.yaml 的 adult_sources 调整）[/dim]"
        )
    excluded_pruned = getattr(outcome, "excluded_pruned", 0)
    if excluded_pruned:
        lines.append(f"已按查询操作符过滤 [bold]{excluded_pruned}[/bold] 条")
    if outcome.irrelevant_pruned:
        lines.append(f"已过滤明确无关结果 {outcome.irrelevant_pruned} 条")
    budget_skipped = getattr(outcome, "verify_budget_skipped", 0)
    if budget_skipped:
        lines.append(f"超出验活预算，保留 [bold]{budget_skipped}[/bold] 条未校验结果")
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
                    f"{escape(str(name))} {s['alive']}活/{s['dead']}死"
                    + (f"/{s['other']}其他" if s.get("other") else "")
                )
            lines.append("[dim]按网盘：" + " ｜ ".join(seg) + "[/dim]")
        unsupported = vstats.get("unsupported", 0)
        if unsupported and outcome.strict:
            lines.append(
                f"[dim]已按严格模式剔除 {unsupported} 条不支持验活的网盘"
                f"（迅雷/PikPak/城通/电驴等）[/dim]"
            )
        elif unsupported:
            lines.append(
                f"[yellow]⚠ 保留 {unsupported} 条不支持验活的网盘结果"
                f"（迅雷/PikPak/城通/电驴等），它们[bold]未经验证[/bold]，可能已失效；"
                f"加 --strict 可一并剔除[/yellow]"
            )
    timings = getattr(outcome, "timings", None) or {}
    if timings:
        t_parts: list[str] = []
        if "total" in timings:
            t_parts.append(f"总计 {float(timings['total']):.2f}s")
        for key, label in (
            ("fetch", "抓取"),
            ("prepare", "整理"),
            ("verify", "验活"),
            ("rank", "排序"),
        ):
            if key in timings:
                val = float(timings[key])
                if key in ("fetch", "verify") or val >= 0.01:
                    t_parts.append(f"{label} {val:.2f}s")
        if t_parts:
            lines.append(f"[dim]耗时：{' ｜ '.join(t_parts)}[/dim]")
    if outcome.degraded:
        lines.append(
            f"[bold yellow]⚠ 召回降级：{escape('、'.join(outcome.degraded))} 失败/超时，"
            f"本次结果可能不全[/bold yellow]"
        )
    if getattr(outcome, "from_cache", False):
        lines.append("[dim]（来自查询缓存，结果与上一次同词搜索一致）[/dim]")
    if outcome.errors:
        for name, err in outcome.errors.items():
            lines.append(
                f"[yellow]⚠ {escape(str(name))} 失败：{escape(truncate(str(err), 120))}[/yellow]"
            )
    return Panel("\n".join(lines), title="pansearch", border_style="cyan")


def build_json_payload(outcome, resources: list[Resource]) -> dict:
    return {
        "keyword": outcome.keyword,
        "raw_hits": outcome.raw_hits,
        "dedup_count": outcome.dedup_count,
        "total": len(outcome.resources),
        "shown": len(resources),
        "used_sources": outcome.used_sources,
        "errors": outcome.errors,
        "verify_stats": outcome.verify_stats,
        "dead_skipped": getattr(outcome, "dead_skipped", 0),
        "nsfw_pruned": getattr(outcome, "nsfw_pruned", 0),
        "excluded_pruned": getattr(outcome, "excluded_pruned", 0),
        "verify_budget_skipped": getattr(outcome, "verify_budget_skipped", 0),
        "timings": getattr(outcome, "timings", {}) or {},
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


def export_json(path: Path, outcome, resources: list[Resource]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = build_json_payload(outcome, resources)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def csv_safe(value: object) -> object:
    """防 CSV 公式注入（Excel/WPS）：= + - @ 或前导制表符/回车统一加单引号前缀。"""
    if isinstance(value, str) and value.startswith(_CSV_FORMULA_PREFIXES):
        return "'" + value
    return value


_csv_cell = csv_safe


def export_csv(path: Path, resources: list[Resource]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        {k: csv_safe(v) for k, v in res.to_row().items()}
        for res in resources
    ]
    fieldnames = list(rows[0].keys()) if rows else list(CSV_FIELDS)
    with path.open("w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def _md_cell(value: object) -> str:
    text = str(value if value is not None else "")
    return text.replace("\r", " ").replace("\n", " ").replace("|", "\\|").strip()


def format_markdown(outcome, resources: list[Resource]) -> str:
    """将搜索结果格式化为 Markdown 文档（便于导入 Obsidian / Notion / 笔记）。"""
    lines = [
        f"# pansearch: {_md_cell(outcome.keyword)}",
        "",
        f"- 原始命中：{outcome.raw_hits} ｜ 去重：{outcome.dedup_count} ｜ "
        f"匹配：{len(outcome.resources)} ｜ 导出：{len(resources)}",
        f"- 数据源：{', '.join(outcome.used_sources) or '-'}",
        "",
    ]
    if not resources:
        lines.append("_暂无匹配结果_")
        return "\n".join(lines) + "\n"

    lines.append("| # | 标题 | 网盘 | 链接 | 提取码 | 状态 | 大小 | 分享时间 |")
    lines.append("|---:|---|---|---|---|---|---|---|")
    for idx, res in enumerate(resources, 1):
        row = res.to_row()
        title = _md_cell(truncate(row["标题"], 100) or "-")
        pan = _md_cell(row["网盘"])
        url = _md_cell(row["链接"])
        pwd = f"`{_md_cell(row['提取码'])}`" if row["提取码"] else ""
        status = _md_cell(row["状态"])
        size = _md_cell(row["大小"])
        shared_at = _md_cell(row["分享时间"])
        lines.append(
            f"| {idx} | {title} | {pan} | {url} | {pwd} | {status} | {size} | {shared_at} |"
        )
    return "\n".join(lines) + "\n"


def export_markdown(path: Path, outcome, resources: list[Resource]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(format_markdown(outcome, resources), encoding="utf-8")


__all__ = [
    "CSV_FIELDS",
    "STATUS_STYLE",
    "TYPE_ALIASES",
    "build_json_payload",
    "build_summary",
    "console",
    "copy_to_clipboard",
    "csv_safe",
    "err_console",
    "export_csv",
    "export_json",
    "export_markdown",
    "format_markdown",
    "parse_types",
    "render_resources",
    "truncate",
]
