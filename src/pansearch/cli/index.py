"""CLI 索引管理子命令组：pansearch index {crawl|sweep|dead|compact|build-fts|stats}。"""

from __future__ import annotations

import asyncio
from typing import Optional

import typer
from rich import box
from rich.panel import Panel
from rich.table import Table

from ..index.crawler import ensure_index
from ..index.parser import load_channels
from ..index.store import TgIndex
from ..ops.sweep import run_sweep
from ..verify.cache import VerifyCache
from .render import console

index_app = typer.Typer(help="Telegram 频道索引：越挖越全，之后检索毫秒级")


@index_app.command("crawl")
def index_crawl(
    pages: int = typer.Option(1, "--pages", "-p", help="每个频道抓多少页（每页约 20 条）"),
    deepen: bool = typer.Option(False, "--deepen", help="从上次挖到的位置继续向历史深挖"),
    concurrency: int = typer.Option(12, "--concurrency", "-c", help="并发抓取数"),
) -> None:
    """抓取 TG 频道消息进本地索引。"""
    channels = load_channels()
    if not channels:
        console.print("[red]config/tg_channels.txt 为空[/red]")
        raise typer.Exit(1)

    mode = "向历史深挖" if deepen else "抓取最新"
    console.print(f"[cyan]{mode}：{len(channels)} 个频道 × {pages} 页…[/cyan]")
    with console.status("[cyan]抓取中…[/cyan]"):
        stats = asyncio.run(ensure_index(pages=pages, deepen=deepen, concurrency=concurrency))

    if "error" in stats:
        console.print(f"[red]{stats['error']}[/red]")
        raise typer.Exit(1)
    console.print(
        f"[green]完成[/green]：频道 {stats['channels']} 个 ｜ 页面 {stats['pages']} ｜ "
        f"消息 {stats['messages']} 条 ｜ 新增 {stats['new']} 条 ｜ 失败 {stats['errors']} 个"
        + (f" ｜ 频道名归并 {stats['rekeyed']} 处" if stats.get("rekeyed") else "")
        + (f" ｜ 追平到已有位置 {stats['caught_up']} 个" if stats.get("caught_up") else "")
        + (
            f" ｜ 已挖到底跳过 {stats['skipped_exhausted']} 个"
            if stats.get("skipped_exhausted")
            else ""
        )
        + (f" ｜ 连续为空暂停 {stats['skipped_empty']} 个" if stats.get("skipped_empty") else "")
        + (f" ｜ 未追平留缺口 {stats['gaps_opened']} 个" if stats.get("gaps_opened") else "")
        + (f" ｜ 补齐缺口 {stats['gaps_closed']} 个" if stats.get("gaps_closed") else "")
    )


@index_app.command("sweep")
def index_sweep(
    limit: int = typer.Option(150, "--limit", help="本轮最多联网验多少条"),
    daily_cap: int = typer.Option(3000, "--daily-cap", help="每天最多验多少条（防风控）"),
    budget: float = typer.Option(240.0, "--budget", help="本轮墙钟预算（秒）"),
) -> None:
    """死链巡检：热门搜索词在本地索引里排前面的链接，没验过的先验，失效的永久记下。"""
    with console.status("[cyan]巡检中…[/cyan]"):
        rep = asyncio.run(run_sweep(limit=limit, daily_cap=daily_cap, budget=budget))
    if rep.get("skipped"):
        console.print(f"[yellow]跳过：{rep['skipped']}[/yellow]")
        return
    console.print(
        f"[green]巡检[/green]：热门词 {rep.get('keywords', 0)} 个 ｜ 候选 {rep.get('candidates', 0)} ｜ "
        f"联网验 {rep.get('checked', 0)} ｜ 存活 [green]{rep.get('alive', 0)}[/green] ｜ "
        f"失效 [red]{rep.get('dead', 0)}[/red] ｜ 今日已用 {rep['used_today']}/{rep['daily_cap']} ｜ "
        f"耗时 {rep.get('seconds', 0):.1f}s"
    )
    if rep.get("timeout"):
        console.print(f"[yellow]{rep['timeout']}[/yellow]")


@index_app.command("dead")
def index_dead(
    clear: bool = typer.Option(False, "--clear", help="清空永久死链表（验活规则出错时用）"),
    key: Optional[str] = typer.Option(None, "--key", help="只撤销这一条（资源键，如 baidu:1AbC）"),
) -> None:
    """查看 / 撤销永久死链标记。"""
    cache = VerifyCache()
    try:
        if clear or key:
            n = cache.clear_dead(key)
            console.print(f"[green]已撤销 {n} 条死链标记[/green]")
        rows = cache.conn.execute("SELECT status, COUNT(*) FROM dead_links GROUP BY status").fetchall()
        total = sum(n for _, n in rows)
        detail = "，".join(f"{s} {n}" for s, n in rows)
        console.print(f"永久死链 {total} 条" + (f"（{detail}）" if detail else ""))
    finally:
        cache.close()


@index_app.command("compact")
def index_compact(
    vacuum: bool = typer.Option(
        False,
        "--vacuum",
        help="随后 VACUUM 回收磁盘（需约等于库大小的空闲空间，耗时数分钟）",
    ),
) -> None:
    """清空无链接消息的正文（检索不读它们），可选 VACUUM 回收磁盘。

    注意：清空后无法再从这些消息里反查 t.me/xxx 频道提及（频道扩容的候选来源）。
    """
    index = TgIndex()
    try:
        with console.status("[cyan]清理无链接消息正文…[/cyan]"):
            info = index.compact(vacuum=vacuum)
    finally:
        index.close()
    console.print(
        f"[green]完成[/green]：清空 {info['cleared']} 条无链接消息的正文"
        + ("，已 VACUUM" if info["vacuumed"] else "（未 VACUUM，文件大小暂不变）")
    )


@index_app.command("build-fts")
def index_build_fts() -> None:
    """建立/重建 FTS5 全文索引（CJK bigram）。"""
    index = TgIndex()
    try:
        if index.fts_ready():
            console.print("[cyan]FTS 索引已存在，将重建以纳入全部历史消息…[/cyan]")
        with console.status("[cyan]正在回填 tokens 并重建倒排索引（需要一两分钟）…[/cyan]"):
            info = index.build_fts()
    finally:
        index.close()
    console.print(
        f"[green]完成[/green]：已索引 {info['fts_docs']} 条含链接的消息；"
        f"检索现在走 BM25（可用 pansearch index stats 复核）"
    )


@index_app.command("stats")
def index_stats() -> None:
    """查看 TG 索引覆盖情况。"""
    index = TgIndex()
    try:
        info = index.stats()
        rows = index.channel_rows()
        fts_ready = index.fts_ready()
    finally:
        index.close()

    total_channels = len(load_channels())
    console.print(
        Panel(
            f"已索引消息 [bold]{info['messages']}[/bold] 条"
            f"（其中 [bold]{info['messages_with_links']}[/bold] 条含网盘链接）\n"
            f"有数据的频道 [bold]{info['channels_indexed']}[/bold] / {total_channels}\n"
            f"FTS5 全文索引：{'[green]已建[/green]' if fts_ready else '[yellow]未建[/yellow]（运行 pansearch index build-fts）'}\n"
            f"数据库：{info['db']}",
            title="TG 索引",
            border_style="cyan",
        )
    )
    if rows:
        table = Table(box=box.SIMPLE, header_style="bold cyan")
        table.add_column("频道")
        table.add_column("消息数", justify="right")
        table.add_column("最新 ID", justify="right")
        table.add_column("最旧 ID", justify="right")
        table.add_column("状态")
        for channel, count, newest, oldest, status in rows[:25]:
            table.add_row(
                channel, str(count), str(newest or "-"), str(oldest or "-"), str(status or "-")
            )
        console.print(table)
