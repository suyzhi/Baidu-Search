"""核心 CLI 命令：search / verify / stats / sources / web。"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from datetime import datetime
from pathlib import Path
from typing import Optional

import typer
from rich import box
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from ..core.models import RawHit, Resource, Status
from ..parsing.dedupe import build_resources
from ..search.pipeline import build_adapters, search as run_search
from ..verify.cache import VerifyCache
from ..verify.pool import VerifierPool
from .render import (
    STATUS_STYLE,
    build_json_payload,
    build_summary,
    console,
    copy_to_clipboard,
    export_csv,
    export_json,
    export_markdown,
    parse_types,
    render_resources,
    truncate,
)

_DEAD_STATUSES = frozenset({Status.DEAD, Status.NOT_FOUND})
_UNKNOWN_STATUSES = frozenset({Status.UNSUPPORTED, Status.UNKNOWN, Status.UNCHECKED})


def browser_url(host: str, port: int) -> str:
    """将监听地址映射为本机浏览器可访问的 URL（0.0.0.0 / :: → 127.0.0.1）。"""
    clean = (host or "").strip()
    if clean in ("", "0.0.0.0", "::", "[::]"):
        target = "127.0.0.1"
    elif ":" in clean and not clean.startswith("["):
        target = f"[{clean}]"
    else:
        target = clean
    return f"http://{target}:{port}"


def _wait_and_open_browser(
    url: str,
    stop_event: threading.Event,
    *,
    timeout: float = 15.0,
    interval: float = 0.2,
) -> None:
    """轮询 /api/health 就绪后再打开浏览器；服务提前退出则立刻停止。"""
    health_url = f"{url.rstrip('/')}/api/health"
    deadline = time.monotonic() + max(0.5, timeout)
    while not stop_event.is_set() and time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(health_url, timeout=0.5) as resp:
                if getattr(resp, "status", 200) == 200:
                    if not stop_event.is_set():
                        webbrowser.open(url)
                    return
        except (OSError, urllib.error.URLError, ValueError):
            pass
        stop_event.wait(interval)


def _parse_verify_line(line: str) -> tuple[str, str | None] | None:
    """解析批量校验文件的单行：`URL` 或 `URL [提取码]`，忽略空行与注释。"""
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    parts = stripped.split()
    if len(parts) >= 2 and len(parts[1]) == 4 and parts[1].isalnum():
        return parts[0], parts[1]
    return stripped, None


def _compute_verify_exit_code(entries: list[tuple[str, str | None, Resource | None]]) -> int:
    """脚本友好退出码：0=全活，3=任一失效/不存在，1=无法识别/空输入，2=不支持/未知。"""
    if not entries:
        return 1
    has_dead = False
    has_unrecognized = False
    has_unknown = False
    for _, _, res in entries:
        if res is None:
            has_unrecognized = True
            continue
        if res.status in _DEAD_STATUSES:
            has_dead = True
        elif res.status in _UNKNOWN_STATUSES:
            has_unknown = True
    if has_dead:
        return 3
    if has_unrecognized:
        return 1
    if has_unknown:
        return 2
    return 0


def _verify_record(raw_url: str, item_pwd: str | None, res: Resource | None) -> dict:
    if res is None:
        return {
            "input_url": raw_url,
            "url": raw_url,
            "pan_type": None,
            "pan_label": None,
            "pwd": item_pwd,
            "status": "unrecognized",
            "status_label": "无法识别",
            "alive": False,
            "pwd_verified": False,
            "method": None,
            "errno": None,
            "note": None,
            "title_hint": None,
            "size_hint": None,
        }
    vr = res.verify
    return {
        "input_url": raw_url,
        "url": res.open_url(),
        "pan_type": res.pan_type.value,
        "pan_label": res.pan_type.label,
        "pwd": res.pwd,
        "status": res.status.value,
        "status_label": res.status_label,
        "alive": res.status.alive,
        "pwd_verified": res.pwd_verified,
        "method": vr.method if vr else None,
        "errno": vr.errno if vr else None,
        "note": vr.note if vr else None,
        "title_hint": vr.title_hint if vr else None,
        "size_hint": vr.size_hint if vr else None,
    }


def _db_size_mb(path_str: str) -> float | None:
    try:
        path = Path(path_str)
        if not path.exists():
            return None
        total = path.stat().st_size
        wal = path.with_name(path.name + "-wal")
        if wal.exists():
            total += wal.stat().st_size
        return round(total / (1024 * 1024), 2)
    except OSError:
        return None


def register(app: typer.Typer) -> None:
    @app.command()
    def search(
        keyword: str = typer.Argument(..., help="搜索关键词（支持 -排除 / pan: / fmt: / after:）"),
        type: Optional[str] = typer.Option(
            None,
            "--type",
            "-t",
            help="限定网盘类型，逗号分隔（baidu,quark,aliyun,115,xunlei,tianyi,123,uc,pikpak,magnet）",
        ),
        source: Optional[str] = typer.Option(None, "--source", "-s", help="限定数据源（如 pansou）"),
        limit: int = typer.Option(
            30,
            "--limit",
            "-n",
            min=0,
            help="最多显示多少条（0 = 显示全部）",
        ),
        show_all: bool = typer.Option(False, "--all", "-a", help="包含已失效的结果"),
        strict: bool = typer.Option(False, "--strict", help="严格模式：连码错的、无法验活的也一并剔除"),
        relax: bool = typer.Option(True, "--relax/--no-relax", help="多词查询时自动补搜主词（默认开，大幅提升召回）"),
        verify_budget: Optional[int] = typer.Option(None, "--verify-budget", help="最多验活多少条（默认取配置，0=不限制）"),
        no_verify: bool = typer.Option(False, "--no-verify", help="跳过有效性校验（快很多，但不知道链接死活）"),
        show_origins: bool = typer.Option(False, "--origins", help="额外打印来源页面"),
        sfw: bool = typer.Option(False, "--sfw", help="过滤成人来源（javdb / sukebei），见 sources.yaml 的 adult_sources"),
        json_out: Optional[str] = typer.Option(None, "--json", help="结果导出为 JSON（传 - 输出纯净 JSON 到 stdout）"),
        csv_out: Optional[Path] = typer.Option(None, "--csv", help="结果导出为 CSV"),
        md_out: Optional[Path] = typer.Option(None, "--md", help="结果导出为 Markdown"),
        copy_index: Optional[int] = typer.Option(
            None,
            "--copy",
            "--copy-index",
            min=1,
            help="复制第 N 条结果的链接与提取码到剪贴板（1 起算）",
        ),
    ) -> None:
        """搜索全网网盘资源（默认只显示存活链接）。"""
        types = parse_types(type)
        sources_list = [s.strip() for s in source.split(",") if s.strip()] if source else None
        json_stdout = json_out == "-"

        async def _do_search():
            return await run_search(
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

        if json_stdout:
            outcome = asyncio.run(_do_search())
        else:
            with console.status("[cyan]正在并发检索全网数据源并校验链接有效性…[/cyan]"):
                outcome = asyncio.run(_do_search())

        resources = outcome.resources[:limit] if limit > 0 else list(outcome.resources)

        cache = VerifyCache()
        try:
            cache.log_search(keyword, len(outcome.resources), outcome.alive_count)
        finally:
            cache.close()

        if json_stdout:
            payload = build_json_payload(outcome, resources)
            typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
            if csv_out is not None:
                export_csv(csv_out, resources)
            if md_out is not None:
                export_markdown(md_out, outcome, resources)
            return

        if not resources:
            console.print(build_summary(outcome, resources))
            console.print(
                "[yellow]没有找到结果。可以尝试：换关键词 / 去掉 --type 限制 / 加 --all 看失效链接。[/yellow]"
            )
        else:
            render_resources(resources, outcome, show_origins=show_origins)
            console.print(build_summary(outcome, resources))

        if json_out is not None:
            json_path = Path(json_out)
            export_json(json_path, outcome, resources)
            console.print(f"[green]已导出 JSON → {escape(str(json_path))}[/green]")

        if csv_out is not None:
            export_csv(csv_out, resources)
            console.print(f"[green]已导出 CSV → {escape(str(csv_out))}[/green]")

        if md_out is not None:
            export_markdown(md_out, outcome, resources)
            console.print(f"[green]已导出 Markdown → {escape(str(md_out))}[/green]")

        if copy_index is not None:
            if not resources or copy_index > len(resources):
                console.print(
                    f"[yellow]无法复制：共 {len(resources)} 条结果，序号 {copy_index} 超出范围[/yellow]"
                )
            else:
                text = resources[copy_index - 1].copy_text()
                ok, info = copy_to_clipboard(text)
                if ok:
                    console.print(
                        f"[green]已复制第 {copy_index} 条到剪贴板（{escape(info)}）：[/green]"
                        f"{escape(text)}"
                    )
                else:
                    console.print(
                        f"[yellow]剪贴板复制失败（{escape(info)}），请手动复制：[/yellow]"
                        f"{escape(text)}"
                    )

    @app.command()
    def verify(
        urls: Optional[list[str]] = typer.Argument(None, help="网盘分享链接（支持传入多条批量校验）"),
        pwd: Optional[str] = typer.Option(None, "--pwd", "-p", help="提取码"),
        file: Optional[str] = typer.Option(
            None,
            "--file",
            "-f",
            help="从文件逐行读取链接（传 - 从 stdin 读取）",
        ),
        no_cache: bool = typer.Option(False, "--no-cache", help="忽略缓存重新校验"),
        json_out: bool = typer.Option(False, "--json", help="以 JSON 格式输出校验结果"),
    ) -> None:
        """校验单条或批量网盘链接是否有效（支持百度/夸克/阿里/115/天翼）。"""
        raw_inputs: list[tuple[str, str | None]] = []
        for raw in urls or []:
            raw_inputs.append((raw, pwd))

        if file is not None:
            if file == "-":
                raw_text = sys.stdin.read()
            else:
                fpath = Path(file)
                if not fpath.exists():
                    if json_out:
                        typer.echo(
                            json.dumps(
                                {"exit_code": 1, "error": f"文件不存在：{fpath}", "results": []},
                                ensure_ascii=False,
                                indent=2,
                            )
                        )
                    else:
                        console.print(f"[red]文件不存在：{escape(str(fpath))}[/red]")
                    raise typer.Exit(1)
                raw_text = fpath.read_text(encoding="utf-8", errors="replace")
            for line in raw_text.splitlines():
                parsed = _parse_verify_line(line)
                if parsed is not None:
                    u, line_pwd = parsed
                    raw_inputs.append((u, line_pwd or pwd))

        if not raw_inputs:
            if json_out:
                typer.echo(
                    json.dumps(
                        {"exit_code": 1, "error": "未提供待校验链接", "results": []},
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                console.print("[red]请提供至少一条网盘分享链接，或使用 --file <路径|->[/red]")
            raise typer.Exit(1)

        entries: list[tuple[str, str | None, Resource | None]] = []
        for raw_url, item_pwd in raw_inputs:
            if not raw_url.strip():
                entries.append((raw_url, item_pwd, None))
                continue
            built = build_resources(
                [RawHit(source="cli", kind="manual", url=raw_url, pwd=item_pwd)]
            )
            entries.append((raw_url, item_pwd, built[0] if built else None))

        targets = [res for _, _, res in entries if res is not None]

        async def _run() -> None:
            if not targets:
                return
            async with VerifierPool() as pool:
                await pool.verify_all(targets, budget=0, no_cache=no_cache)

        asyncio.run(_run())

        exit_code = _compute_verify_exit_code(entries)
        records = [_verify_record(u, p, r) for u, p, r in entries]

        if json_out:
            summary = {
                "total": len(records),
                "alive": sum(1 for r in records if r["alive"]),
                "dead": sum(1 for r in records if r["status"] in ("dead", "not_found")),
                "unsupported": sum(1 for r in records if r["status"] == "unsupported"),
                "unknown": sum(1 for r in records if r["status"] in ("unknown", "unchecked")),
                "unrecognized": sum(1 for r in records if r["status"] == "unrecognized"),
            }
            typer.echo(
                json.dumps(
                    {"exit_code": exit_code, "summary": summary, "results": records},
                    ensure_ascii=False,
                    indent=2,
                )
            )
            if exit_code != 0:
                raise typer.Exit(exit_code)
            return

        if len(entries) == 1:
            raw_url, _, target = entries[0]
            if target is None:
                console.print(
                    "[red]无法识别的链接（支持百度网盘 / 夸克 / 阿里云盘 / 115 / 天翼189）[/red]"
                )
                raise typer.Exit(1)
            result = target.verify
            if result is None or result.status is Status.UNSUPPORTED:
                console.print(
                    f"[yellow]{escape(target.pan_type.label)} 暂不支持验活（接口需要验证码或已变更）[/yellow]"
                )
                raise typer.Exit(2)

            style = STATUS_STYLE.get(result.status, "")
            detail = f"method={result.method or '-'}"
            if result.errno is not None:
                detail += f"  errno={result.errno}"
            label = target.status_label
            head = f"[{style}]{escape(label)}[/{style}]" if style else escape(label)
            note_seg = f"  [dim]{escape(result.note)}[/dim]" if result.note else ""
            console.print(f"{head}  {escape(target.pan_type.label)}  {escape(detail)}{note_seg}")
            hints = []
            if result.title_hint:
                hints.append(f"标题: {escape(result.title_hint)}")
            if result.size_hint:
                hints.append(f"大小: {escape(result.size_hint)}")
            if hints:
                console.print(f"  [cyan]{'  ｜  '.join(hints)}[/cyan]")
        else:
            table = Table(box=box.SIMPLE, header_style="bold cyan")
            table.add_column("#", justify="right")
            table.add_column("状态")
            table.add_column("网盘")
            table.add_column("链接")
            table.add_column("标题 / 大小")
            table.add_column("详情")
            for idx, (raw_url, _, res) in enumerate(entries, 1):
                if res is None:
                    table.add_row(
                        str(idx),
                        "[red]无法识别[/red]",
                        "-",
                        escape(truncate(raw_url, 56)),
                        "-",
                        "-",
                    )
                    continue
                style = STATUS_STYLE.get(res.status, "")
                status_text = escape(res.status_label)
                badge = f"[{style}]{status_text}[/{style}]" if style else status_text
                vr = res.verify
                hint_parts = []
                if vr and vr.title_hint:
                    hint_parts.append(truncate(vr.title_hint, 40))
                if vr and vr.size_hint:
                    hint_parts.append(vr.size_hint)
                detail_parts = []
                if vr and vr.method:
                    detail_parts.append(vr.method)
                if vr and vr.errno is not None:
                    detail_parts.append(f"errno={vr.errno}")
                if vr and vr.note:
                    detail_parts.append(truncate(vr.note, 40))
                table.add_row(
                    str(idx),
                    badge,
                    escape(res.pan_type.label),
                    escape(truncate(res.open_url(), 56)),
                    escape(" · ".join(hint_parts)) if hint_parts else "-",
                    escape(" ".join(detail_parts)) if detail_parts else "-",
                )
            console.print(table)
            n_alive = sum(1 for r in records if r["alive"])
            n_dead = sum(1 for r in records if r["status"] in ("dead", "not_found"))
            n_other = sum(
                1 for r in records if r["status"] in ("unsupported", "unknown", "unchecked")
            )
            n_bad = sum(1 for r in records if r["status"] == "unrecognized")
            console.print(
                f"共 [bold]{len(records)}[/bold] 条："
                f"存活 [green]{n_alive}[/green] ｜ "
                f"失效 [red]{n_dead}[/red] ｜ "
                f"不支持/未知 [yellow]{n_other}[/yellow]"
                + (f" ｜ 无法识别 [red]{n_bad}[/red]" if n_bad else "")
            )

        if exit_code != 0:
            raise typer.Exit(exit_code)

    @app.command()
    def stats() -> None:
        """查看本地缓存与历史搜索统计。"""
        with VerifyCache() as cache:
            info = cache.stats()
            recent = cache.recent_searches(limit=20)

        size_mb = _db_size_mb(info["db"])
        size_note = f"（{size_mb:.2f} MB）" if size_mb is not None else ""
        console.print(
            Panel(
                f"已缓存验活结果：[bold]{info['cached_links']}[/bold] 条\n"
                f"永久死链记录：[bold]{info['dead_links']}[/bold] 条\n"
                f"缓存数据库：{escape(str(info['db']))}{size_note}",
                title="本地索引",
                border_style="cyan",
            )
        )
        if recent:
            table = Table(box=box.SIMPLE, header_style="bold cyan")
            table.add_column("关键词")
            table.add_column("搜索次数", justify="right")
            table.add_column("最近命中", justify="right")
            table.add_column("最近存活", justify="right")
            table.add_column("最近搜索时间")
            for item in recent:
                ts_str = (
                    datetime.fromtimestamp(item["last_ts"]).strftime("%Y-%m-%d %H:%M")
                    if item.get("last_ts")
                    else "-"
                )
                table.add_row(
                    escape(item["kw"]),
                    str(item["count"]),
                    str(item.get("hits", 0)),
                    str(item.get("alive", 0)),
                    ts_str,
                )
            console.print(table)
        else:
            console.print("[dim]暂无历史搜索记录[/dim]")

    @app.command()
    def web(
        host: str = typer.Option("127.0.0.1", help="监听地址"),
        port: int = typer.Option(8765, help="监听端口"),
        no_browser: bool = typer.Option(False, "--no-browser", help="不自动打开浏览器"),
        reload: bool = typer.Option(False, "--reload", help="代码变更时自动重载（开发模式）"),
    ) -> None:
        """启动本地网页版搜索器。"""
        from ..web.server import serve

        open_url = browser_url(host, port)
        listen_url = f"http://{host}:{port}"
        display = (
            f"[bold green]pansearch Web UI[/bold green] → [link={open_url}]{open_url}[/link]"
            + (f"  [dim](监听 {escape(listen_url)})[/dim]" if open_url != listen_url else "")
            + "\n[dim]Ctrl+C 退出[/dim]"
        )
        console.print(Panel(display, border_style="cyan"))

        stop_event = threading.Event()
        if not no_browser:
            watcher = threading.Thread(
                target=_wait_and_open_browser,
                args=(open_url, stop_event),
                name="pansearch-open-browser",
                daemon=True,
            )
            watcher.start()
        try:
            serve(host, port, reload=reload)
        finally:
            stop_event.set()

    @app.command()
    def sources() -> None:
        """列出当前启用的数据源。"""
        table = Table(box=box.SIMPLE, header_style="bold cyan")
        table.add_column("数据源")
        table.add_column("类型")
        table.add_column("权重", justify="right")
        for adapter in build_adapters():
            table.add_row(escape(adapter.name), escape(adapter.kind), f"{adapter.weight:g}")
        console.print(table)


__all__ = ["browser_url", "register"]
