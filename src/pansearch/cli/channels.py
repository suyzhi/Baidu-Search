"""CLI TG 频道采收子命令组：pansearch channels {harvest|stats}。"""

from __future__ import annotations

import asyncio
from typing import Optional

import typer
from rich.markup import escape

from .render import console

channels_app = typer.Typer(help="TG 频道采收：从导航站找候选 → 价值校验 → 追加进清单")

_VALID_SOURCES = ("tgnav", "file")


def __getattr__(name: str):
    if name == "load_channels":
        from ..index.parser import load_channels

        globals()["load_channels"] = load_channels
        return load_channels
    if name == "verify_many":
        from ..index.harvest import verify_many

        globals()["verify_many"] = verify_many
        return verify_many
    if name == "harvest_tgnav":
        from ..index.harvest import harvest_tgnav

        globals()["harvest_tgnav"] = harvest_tgnav
        return harvest_tgnav
    if name == "append_channels":
        from ..index.harvest import append_channels

        globals()["append_channels"] = append_channels
        return append_channels
    if name == "load_candidate_file":
        from ..index.harvest import load_candidate_file

        globals()["load_candidate_file"] = load_candidate_file
        return load_candidate_file
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _resolve(name: str):
    val = globals().get(name)
    if val is None:
        val = __getattr__(name)
    return val


@channels_app.command("harvest")
def channels_harvest(
    source: str = typer.Option("tgnav", "--source", "-s", help="tgnav（导航站分类）或 file（本地候选文件）"),
    cand_file: Optional[str] = typer.Option(None, "--file", "-f", help="--source file 时的候选清单路径"),
    min_links: int = typer.Option(1, "--min-links", help="最近一页至少要有几条资源链接"),
    concurrency: int = typer.Option(24, "--concurrency", "-c"),
    save: bool = typer.Option(True, "--save/--no-save"),
) -> None:
    """采收 TG 频道：只有最近一页真含网盘/磁力链接的才收。"""
    source_norm = source.strip().lower()
    if source_norm not in _VALID_SOURCES:
        console.print(
            f"[red]无效的 --source 参数：{escape(source)}（可选：{', '.join(_VALID_SOURCES)}）[/red]"
        )
        raise typer.Exit(1)

    if source_norm == "file" and not cand_file:
        console.print("[red]--source file 需要同时给 --file[/red]")
        raise typer.Exit(1)

    existing_channels = set(_resolve("load_channels")())

    async def _run() -> None:
        if source_norm == "file":
            assert cand_file is not None
            cands = _resolve("load_candidate_file")(cand_file)
        else:
            import httpx
            from ..core.http import default_ssl_context
            from ..index.harvest import UA

            async with httpx.AsyncClient(
                follow_redirects=True,
                http2=True,
                timeout=20,
                verify=default_ssl_context(),
                headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"},
            ) as client:
                by_v = await _resolve("harvest_tgnav")(client)
            cands = [c for chans in by_v.values() for c in chans]
            console.print(
                f"[dim]tgnav 采收 {len(cands)} 个候选："
                f"{escape(str({k: len(v) for k, v in by_v.items()}))}[/dim]"
            )

        console.print(f"[cyan]对 {len(cands)} 个候选做价值校验（并发 {concurrency}）…[/cyan]")

        def show(hit) -> None:
            console.print(
                f"  [green]✓[/green] {escape(f'{hit.channel:<32}')} "
                f"链接={hit.links:<4} {escape(hit.vertical)}"
            )

        result = await _resolve("verify_many")(
            cands,
            concurrency=concurrency,
            min_links=min_links,
            skip=existing_channels,
            on_hit=show,
        )
        console.print(
            f"\n检查 [bold]{result.checked}[/bold] 个，收下 "
            f"[bold green]{len(result.kept)}[/bold green] 个"
        )
        console.print(f"按垂直领域：{escape(str(result.by_vertical))}")
        if save and result.kept:
            path = _resolve("append_channels")(result.kept)
            console.print(
                f"[green]已追加到 {escape(str(path))}[/green]；接着跑 pansearch index crawl --pages 3 入库"
            )

    asyncio.run(_run())


@channels_app.command("stats")
def channels_stats() -> None:
    """频道清单与索引的概况（只读模式）。"""
    from ..index.store import TgIndex
    from ..parsing.routing import VERTICAL_KEYWORDS

    channels = _resolve("load_channels")()
    try:
        with TgIndex(read_only=True) as index:
            info = index.stats(fast=True)
    except FileNotFoundError:
        info = {"messages": 0, "messages_with_links": 0, "channels_indexed": 0}

    console.print(
        f"频道清单 [bold]{len(channels)}[/bold] 个 ｜ "
        f"已索引消息 [bold]{info['messages']}[/bold] 条"
        f"（{info['messages_with_links']} 条含链接）｜ "
        f"有数据的频道 {info['channels_indexed']}"
    )
    console.print(
        f"[dim]垂直领域标签共 {len(VERTICAL_KEYWORDS)} 种；"
        f"用 pansearch sites coverage 看逐领域的覆盖情况[/dim]"
    )


__all__ = ["channels_app"]
