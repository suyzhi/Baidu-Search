"""核心 CLI 命令：search / verify / stats / sources / web。"""

from __future__ import annotations

import asyncio
import json
import threading
import webbrowser
from pathlib import Path
from typing import Optional

import typer
from rich import box
from rich.panel import Panel
from rich.table import Table

from ..core.models import RawHit, Status
from ..parsing.dedupe import build_resources
from ..search.pipeline import build_adapters, search as run_search
from ..verify.cache import VerifyCache
from ..verify.pool import VerifierPool
from .render import (
    STATUS_STYLE,
    build_summary,
    console,
    export_csv,
    export_json,
    parse_types,
    render_resources,
)


def register(app: typer.Typer) -> None:
    @app.command()
    def search(
        keyword: str = typer.Argument(..., help="搜索关键词"),
        type: Optional[str] = typer.Option(
            None,
            "--type",
            "-t",
            help="限定网盘类型，逗号分隔（baidu,quark,aliyun,115,xunlei,tianyi,123,uc,pikpak,magnet）",
        ),
        source: Optional[str] = typer.Option(None, "--source", "-s", help="限定数据源（如 pansou）"),
        limit: int = typer.Option(30, "--limit", "-n", help="最多显示多少条"),
        show_all: bool = typer.Option(False, "--all", "-a", help="包含已失效的结果"),
        strict: bool = typer.Option(False, "--strict", help="严格模式：连码错的、无法验活的也一并剔除"),
        relax: bool = typer.Option(True, "--relax/--no-relax", help="多词查询时自动补搜主词（默认开，大幅提升召回）"),
        verify_budget: int = typer.Option(None, "--verify-budget", help="最多验活多少条（默认取配置，0=不限制）"),
        no_verify: bool = typer.Option(False, "--no-verify", help="跳过有效性校验（快很多，但不知道链接死活）"),
        show_origins: bool = typer.Option(False, "--origins", help="额外打印来源页面"),
        sfw: bool = typer.Option(False, "--sfw", help="过滤成人来源（javdb / sukebei），见 sources.yaml 的 adult_sources"),
        json_out: Optional[Path] = typer.Option(None, "--json", help="结果导出为 JSON"),
        csv_out: Optional[Path] = typer.Option(None, "--csv", help="结果导出为 CSV"),
    ) -> None:
        """搜索全网网盘资源（默认只显示存活链接）。"""
        types = parse_types(type)
        sources_list = [s.strip() for s in source.split(",")] if source else None

        with console.status("[cyan]正在并发检索全网数据源并校验链接有效性…[/cyan]"):
            outcome = asyncio.run(
                run_search(
                    keyword,
                    types=types,
                    source_names=sources_list,
                    do_verify=not no_verify,
                    alive_only=not show_all,
                    strict=strict,
                    relax=relax,
                    sfw=sfw,
                    verify_budget=verify_budget,
                    limit=None,
                )
            )

        resources = outcome.resources[:limit] if limit else outcome.resources

        if not resources:
            console.print(build_summary(outcome, resources))
            console.print("[yellow]没有找到结果。可以尝试：换关键词 / 去掉 --type 限制 / 加 --all 看失效链接。[/yellow]")
            return

        render_resources(resources, outcome, show_origins=show_origins)
        console.print(build_summary(outcome, resources))

        cache = VerifyCache()
        cache.log_search(keyword, len(resources), outcome.alive_count)
        cache.close()

        if json_out:
            export_json(json_out, outcome, resources)
            console.print(f"[green]已导出 JSON → {json_out}[/green]")

        if csv_out:
            export_csv(csv_out, resources)
            console.print(f"[green]已导出 CSV → {csv_out}[/green]")

    @app.command()
    def verify(
        url: str = typer.Argument(..., help="网盘分享链接"),
        pwd: Optional[str] = typer.Option(None, "--pwd", "-p", help="提取码"),
        no_cache: bool = typer.Option(False, "--no-cache", help="忽略缓存重新校验"),
    ) -> None:
        """校验单条网盘链接是否有效（支持百度/夸克/阿里/115/天翼）。"""
        resources = build_resources([RawHit(source="cli", kind="manual", url=url, pwd=pwd)])
        if not resources:
            console.print("[red]无法识别的链接（支持百度网盘 / 夸克 / 阿里云盘 / 115 / 天翼189）[/red]")
            raise typer.Exit(1)

        target = resources[0]

        async def _run():
            async with VerifierPool() as pool:
                if not pool.supports(target.pan_type):
                    return None
                return await pool.verify(target, use_cache=not no_cache)

        result = asyncio.run(_run())
        if result is None:
            console.print(
                f"[yellow]{target.pan_type.label} 暂不支持验活（接口需要验证码或已变更）[/yellow]"
            )
            raise typer.Exit(2)

        style = STATUS_STYLE.get(result.status, "")
        detail = f"method={result.method}"
        if result.errno is not None:
            detail += f"  errno={result.errno}"
        if result.status is Status.ALIVE:
            label = (
                "有效(码已验证)"
                if result.pwd_verified
                else ("有效(码未验证)" if target.pwd else "有效")
            )
        else:
            label = result.status.label
        console.print(
            f"[{style}]{label}[/{style}]  {target.pan_type.label}  {detail}"
            + (f"  [dim]{result.note}[/dim]" if result.note else "")
        )

    @app.command()
    def stats() -> None:
        """查看本地缓存与历史搜索统计。"""
        cache = VerifyCache()
        info = cache.stats()
        console.print(Panel(json.dumps(info, ensure_ascii=False, indent=2), title="本地索引"))
        rows = cache.conn.execute(
            "SELECT kw, COUNT(*), MAX(ts) FROM search_log GROUP BY kw ORDER BY MAX(ts) DESC LIMIT 20"
        ).fetchall()
        if rows:
            table = Table(box=box.SIMPLE, header_style="bold cyan")
            table.add_column("关键词")
            table.add_column("搜索次数", justify="right")
            for kw, cnt, _ in rows:
                table.add_row(kw, str(cnt))
            console.print(table)
        cache.close()

    @app.command()
    def web(
        host: str = typer.Option("127.0.0.1", help="监听地址"),
        port: int = typer.Option(8765, help="监听端口"),
        no_browser: bool = typer.Option(False, "--no-browser", help="不自动打开浏览器"),
    ) -> None:
        """启动本地网页版搜索器。"""
        from ..web.server import serve

        url = f"http://{host}:{port}"
        console.print(
            Panel(
                f"[bold green]pansearch Web UI[/bold green] → [link={url}]{url}[/link]\n[dim]Ctrl+C 退出[/dim]",
                border_style="cyan",
            )
        )
        if not no_browser:
            threading.Timer(1.0, lambda: webbrowser.open(url)).start()
        serve(host, port)

    @app.command()
    def sources() -> None:
        """列出当前启用的数据源。"""
        table = Table(box=box.SIMPLE, header_style="bold cyan")
        table.add_column("数据源")
        table.add_column("类型")
        table.add_column("权重", justify="right")
        for adapter in build_adapters():
            table.add_row(adapter.name, adapter.kind, f"{adapter.weight:g}")
        console.print(table)
