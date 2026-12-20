"""CLI 系统健康诊断命令：pansearch doctor。"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import typer
from rich import box
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from .render import console, truncate

if TYPE_CHECKING:
    from ..ops.doctor import DoctorCheck


def __getattr__(name: str):
    if name == "run_doctor":
        from ..ops.doctor import run_doctor

        globals()["run_doctor"] = run_doctor
        return run_doctor
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

_STATUS_BADGE = {
    "ok": "[bold green]OK[/bold green]",
    "warn": "[bold yellow]WARN[/bold yellow]",
    "fail": "[bold red]FAIL[/bold red]",
}

_BORDER_STYLE = {
    "ok": "green",
    "warn": "yellow",
    "fail": "red",
}


def _format_detail(check: DoctorCheck) -> str:
    detail = check.detail
    if detail is None:
        return "-"
    if isinstance(detail, str):
        return truncate(detail, 72) or "-"
    if isinstance(detail, list):
        return truncate(", ".join(str(x) for x in detail[:5]), 72) or "-"
    if isinstance(detail, dict):
        parts: list[str] = []
        if detail.get("error"):
            parts.append(f"err={detail['error']}")
        if detail.get("errors"):
            errs = detail["errors"]
            if isinstance(errs, list) and errs:
                parts.append(f"errors={len(errs)} ({errs[0]})")
        if detail.get("broken"):
            broken = detail["broken"]
            if isinstance(broken, list) and broken:
                parts.append(f"broken={len(broken)}")
        if detail.get("size_mb") is not None and detail.get("exists"):
            parts.append(f"{detail['size_mb']}MB")
        if detail.get("journal_mode"):
            parts.append(f"mode={detail['journal_mode']}")
        if detail.get("latency_ms") is not None:
            parts.append(f"{detail['latency_ms']}ms")
        if detail.get("paused_valuable"):
            parts.append(f"paused_valuable={detail['paused_valuable']}")
        if detail.get("disabled") and isinstance(detail["disabled"], list):
            parts.append(f"disabled={len(detail['disabled'])}")
        if detail.get("case_duplicates"):
            parts.append(f"dup={detail['case_duplicates']}")
        if not parts and detail.get("path"):
            parts.append(str(detail["path"]))
        return truncate(" · ".join(parts), 72) or "-"
    return truncate(str(detail), 72) or "-"


def register(app: typer.Typer) -> None:
    @app.command()
    def doctor(
        live: bool = typer.Option(False, "--live", help="额外探测本地 PanSou / SearXNG 与 t.me/s/ 连通性"),
        integrity: bool = typer.Option(
            False,
            "--integrity",
            help="对 SQLite 数据库运行 PRAGMA quick_check（大库耗时较长）",
        ),
        json_out: bool = typer.Option(False, "--json", help="输出结构化 JSON 诊断报告"),
    ) -> None:
        """全面只读诊断数据库、配置、定时任务与资产健康状态。"""
        fn = globals().get("run_doctor")
        if fn is None:
            from ..ops.doctor import run_doctor as fn

            globals()["run_doctor"] = fn
        if json_out:
            report = fn(live=live, integrity=integrity)
            typer.echo(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
            if report.exit_code != 0:
                raise typer.Exit(report.exit_code)
            return

        report = fn(live=live, integrity=integrity)
        badge = _STATUS_BADGE.get(report.status, escape(report.status.upper()))
        border = _BORDER_STYLE.get(report.status, "cyan")
        console.print(
            Panel(
                f"总体状态：{badge}  {escape(report.summary)}\n"
                f"[dim]耗时 {report.duration_ms:.1f} ms ｜ 时间 {escape(report.checked_at)}[/dim]",
                title="pansearch doctor",
                border_style=border,
            )
        )

        table = Table(box=box.SIMPLE, header_style="bold cyan")
        table.add_column("状态", no_wrap=True)
        table.add_column("检查项", no_wrap=True)
        table.add_column("摘要")
        table.add_column("详情")
        for check in report.checks:
            table.add_row(
                _STATUS_BADGE.get(check.status, escape(check.status.upper())),
                escape(check.name),
                escape(check.summary),
                escape(_format_detail(check)),
            )
        console.print(table)

        if report.exit_code != 0:
            raise typer.Exit(report.exit_code)


__all__ = ["register"]
