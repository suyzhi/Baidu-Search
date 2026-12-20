"""CLI 索引管理子命令组：pansearch index {crawl|sweep|dead|compact|build-fts|stats}。"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Optional

import typer
from rich import box
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from .render import console


def __getattr__(name: str):
    if name == "ensure_index":
        from ..index.crawler import ensure_index

        globals()["ensure_index"] = ensure_index
        return ensure_index
    if name == "load_channels":
        from ..index.parser import load_channels

        globals()["load_channels"] = load_channels
        return load_channels
    if name == "TgIndex":
        from ..index.store import TgIndex

        globals()["TgIndex"] = TgIndex
        return TgIndex
    if name == "run_sweep":
        from ..ops.sweep import run_sweep

        globals()["run_sweep"] = run_sweep
        return run_sweep
    if name == "VerifyCache":
        from ..verify.cache import VerifyCache

        globals()["VerifyCache"] = VerifyCache
        return VerifyCache
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _resolve(name: str):
    val = globals().get(name)
    if val is None:
        val = __getattr__(name)
    return val

index_app = typer.Typer(help="Telegram 频道索引：越挖越全，之后检索毫秒级")


def _confirm_destructive(prompt: str, *, yes: bool) -> None:
    if yes:
        return
    if not sys.stdin.isatty():
        console.print("[red]当前为非交互终端，危险操作需要显式传入 --yes / -y 确认[/red]")
        raise typer.Exit(1)
    if not typer.confirm(prompt, default=False):
        console.print("[yellow]已取消操作[/yellow]")
        raise typer.Exit(0)


def _db_size_mb(path_str: str) -> float:
    try:
        path = Path(path_str)
        if not path.exists():
            return 0.0
        total = path.stat().st_size
        wal = path.with_name(path.name + "-wal")
        if wal.exists():
            total += wal.stat().st_size
        return round(total / (1024 * 1024), 2)
    except OSError:
        return 0.0


@index_app.command("crawl")
def index_crawl(
    pages: int = typer.Option(1, "--pages", "-p", help="每个频道抓多少页（每页约 20 条）"),
    deepen: bool = typer.Option(False, "--deepen", help="从上次挖到的位置继续向历史深挖"),
    concurrency: int = typer.Option(12, "--concurrency", "-c", help="并发抓取数"),
) -> None:
    """抓取 TG 频道消息进本地索引。"""
    channels = _resolve("load_channels")()
    if not channels:
        console.print("[red]config/tg_channels.txt 为空[/red]")
        raise typer.Exit(1)

    mode = "向历史深挖" if deepen else "抓取最新"
    console.print(f"[cyan]{mode}：{len(channels)} 个频道 × {pages} 页…[/cyan]")
    with console.status("[cyan]抓取中…[/cyan]"):
        stats = asyncio.run(_resolve("ensure_index")(pages=pages, deepen=deepen, concurrency=concurrency))

    if "error" in stats:
        console.print(f"[red]{escape(str(stats['error']))}[/red]")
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
        rep = asyncio.run(_resolve("run_sweep")(limit=limit, daily_cap=daily_cap, budget=budget))
    if rep.get("skipped"):
        console.print(f"[yellow]跳过：{escape(str(rep['skipped']))}[/yellow]")
        return
    console.print(
        f"[green]巡检[/green]：热门词 {rep.get('keywords', 0)} 个 ｜ 候选 {rep.get('candidates', 0)} ｜ "
        f"联网验 {rep.get('checked', 0)} ｜ 存活 [green]{rep.get('alive', 0)}[/green] ｜ "
        f"失效 [red]{rep.get('dead', 0)}[/red] ｜ 今日已用 {rep['used_today']}/{rep['daily_cap']} ｜ "
        f"耗时 {rep.get('seconds', 0):.1f}s"
    )
    if rep.get("timeout"):
        console.print(f"[yellow]{escape(str(rep['timeout']))}[/yellow]")


@index_app.command("dead")
def index_dead(
    clear: bool = typer.Option(False, "--clear", help="清空永久死链表（验活规则出错时用）"),
    key: Optional[str] = typer.Option(None, "--key", help="只撤销这一条（资源键，如 baidu:1AbC）"),
    yes: bool = typer.Option(False, "--yes", "-y", help="跳过清空确认提示"),
) -> None:
    """查看 / 撤销永久死链标记。"""
    if clear and not key:
        _confirm_destructive("将清空全部永久死链记录，确认继续？", yes=yes)

    with _resolve("VerifyCache")() as cache:
        if clear or key:
            n = cache.clear_dead(key)
            console.print(f"[green]已撤销 {n} 条死链标记[/green]")
        summary = cache.dead_summary()

    total = summary["total"]
    by_status = summary["by_status"]
    detail = "，".join(f"{escape(s)} {n}" for s, n in by_status.items())
    console.print(f"永久死链 [bold]{total}[/bold] 条" + (f"（{detail}）" if detail else ""))


@index_app.command("compact")
def index_compact(
    vacuum: bool = typer.Option(
        False,
        "--vacuum",
        help="随后 VACUUM 回收磁盘（需约等于库大小的空闲空间，耗时数分钟）",
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="跳过危险操作确认提示"),
) -> None:
    """清空无链接消息的正文（检索不读它们），可选 VACUUM 回收磁盘。

    注意：清空后无法再从这些消息里反查 t.me/xxx 频道提及（频道扩容的候选来源）。
    """
    prompt = "将不可逆地清空无链接消息的正文"
    if vacuum:
        prompt += "并执行 VACUUM 回收磁盘"
    prompt += "，确认继续？"
    _confirm_destructive(prompt, yes=yes)

    with _resolve("TgIndex")() as index:
        with console.status("[cyan]清理无链接消息正文…[/cyan]"):
            info = index.compact(vacuum=vacuum)
    console.print(
        f"[green]完成[/green]：清空 {info['cleared']} 条无链接消息的正文"
        + ("，已 VACUUM" if info["vacuumed"] else "（未 VACUUM，文件大小暂不变）")
    )


@index_app.command("build-fts")
def index_build_fts() -> None:
    """建立/重建 FTS5 全文索引（CJK bigram）。"""
    with _resolve("TgIndex")() as index:
        if index.fts_ready():
            console.print("[cyan]FTS 索引已存在，将重建以纳入全部历史消息…[/cyan]")
        with console.status("[cyan]正在回填 tokens 并重建倒排索引（需要一两分钟）…[/cyan]"):
            info = index.build_fts()
    console.print(
        f"[green]完成[/green]：已索引 {info['fts_docs']} 条含链接的消息；"
        f"检索现在走 BM25（可用 pansearch index stats 复核）"
    )


@index_app.command("optimize")
def index_optimize(
    rebuild: bool = typer.Option(False, "--rebuild", help="强制从现有 tokens 重建 FTS5（消除全部幽灵文档）"),
) -> None:
    """清理 FTS5 幽灵文档并合并倒排分片（纯 SQLite 内部操作，大幅提速）。"""
    with _resolve("TgIndex")() as index:
        with console.status("[cyan]正在优化 FTS5 倒排索引…[/cyan]"):
            info = index.optimize_fts(rebuild=True if rebuild else None)
    b, a = info["before"], info["after"]
    console.print(
        f"[green]完成[/green]（{info['seconds']:.1f}s，{'已重建+合并' if info['rebuilt'] else '已合并分片'}）："
        f"FTS 文档 {b['fts_docs']} → {a['fts_docs']} ｜ "
        f"幽灵文档 {b['orphan_docs']} → {a['orphan_docs']} ｜ "
        f"分片 {b['segments']} → {a['segments']}"
    )


@index_app.command("backfill-links")
def index_backfill_links() -> None:
    """按最新网盘/在线文档/海外云盘/电驴识别规则回填存量消息链接（不重建 FTS5）。"""
    with _resolve("TgIndex")() as index:
        with console.status("[cyan]正在回填历史消息链接…[/cyan]"):
            info = index.backfill_links()
    console.print(
        f"[green]完成[/green]（{info['seconds']:.1f}s）：扫描 {info['scanned']} 条 ｜ "
        f"更新 {info['updated']} 条消息（新激活 {info['activated']} 条原无链消息）｜ "
        f"新增链接 [bold]{info['added_links']}[/bold] 条"
    )


@index_app.command("stats")
def index_stats(
    fast: bool = typer.Option(False, "--fast", help="走 O(channels) 快速统计，跳过全表扫描"),
    summary: bool = typer.Option(False, "--summary", help="仅显示概览面板，不输出频道明细表"),
    limit: int = typer.Option(25, "--limit", "-n", min=0, help="频道明细最多显示多少行（0 = 全部）"),
) -> None:
    """查看 TG 索引覆盖情况（只读模式，不阻塞后台写入）。"""
    total_channels = len(_resolve("load_channels")())
    try:
        index = _resolve("TgIndex")(read_only=True)
    except FileNotFoundError:
        console.print(
            "[yellow]TG 索引库尚未初始化（运行 pansearch index crawl 建立索引）[/yellow]"
        )
        return

    try:
        info = index.stats(fast=fast)
        fts_ready = index.fts_ready()
        rows: list[tuple] = []
        if not summary:
            if fast:
                state = index.channel_state()
                rows = sorted(
                    (
                        (
                            ch,
                            int(st.get("msg_count") or 0),
                            st.get("newest_id"),
                            st.get("oldest_id"),
                            "已挖到底"
                            if st.get("exhausted")
                            else (f"连空{st.get('empty_streak')}轮" if st.get("empty_streak") else "正常"),
                        )
                        for ch, st in state.items()
                    ),
                    key=lambda r: r[1],
                    reverse=True,
                )
            else:
                rows = index.channel_rows()
    finally:
        index.close()

    size_mb = _db_size_mb(info["db"])
    mode_tag = "（快速统计）" if fast else ""
    console.print(
        Panel(
            f"已索引消息 [bold]{info['messages']}[/bold] 条"
            f"（其中 [bold]{info['messages_with_links']}[/bold] 条含网盘链接）{mode_tag}\n"
            f"有数据的频道 [bold]{info['channels_indexed']}[/bold] / {total_channels}\n"
            f"FTS5 全文索引：{'[green]已建[/green]' if fts_ready else '[yellow]未建[/yellow]（运行 pansearch index build-fts）'}\n"
            f"数据库：{escape(str(info['db']))}（[bold]{size_mb:.2f} MB[/bold]）",
            title="TG 索引",
            border_style="cyan",
        )
    )
    if not summary and rows:
        shown_rows = rows[:limit] if limit > 0 else rows
        table = Table(box=box.SIMPLE, header_style="bold cyan")
        table.add_column("频道")
        table.add_column("消息数", justify="right")
        table.add_column("最新 ID", justify="right")
        table.add_column("最旧 ID", justify="right")
        table.add_column("状态")
        for channel, count, newest, oldest, status in shown_rows:
            table.add_row(
                escape(str(channel)),
                str(count),
                str(newest or "-"),
                str(oldest or "-"),
                escape(str(status or "-")),
            )
        console.print(table)
        if limit > 0 and len(rows) > len(shown_rows):
            console.print(
                f"[dim]已显示前 {len(shown_rows)} / 共 {len(rows)} 个频道（--limit 0 查看全部）[/dim]"
            )


__all__ = ["index_app"]
