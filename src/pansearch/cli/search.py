"""核心 CLI 命令：search / verify / stats / sources / web。"""

from __future__ import annotations

import asyncio
import csv
import json
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Optional

import click
import typer
from rich import box
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .render import (
    STATUS_STYLE,
    build_json_payload,
    build_summary,
    console,
    copy_to_clipboard,
    csv_safe,
    err_console,
    export_csv,
    export_json,
    export_markdown,
    parse_types,
    render_resources,
    truncate,
)

if TYPE_CHECKING:
    from ..core.models import Resource
    from ..verify.batch import BatchReport

_DEAD_STATUSES = frozenset({"dead", "not_found"})
_UNKNOWN_STATUSES = frozenset({"unsupported", "unknown", "unchecked"})


def __getattr__(name: str):
    if name == "run_search":
        from ..search.pipeline import search as run_search

        globals()["run_search"] = run_search
        return run_search
    if name == "build_adapters":
        from ..search.pipeline import build_adapters

        globals()["build_adapters"] = build_adapters
        return build_adapters
    if name == "VerifyCache":
        from ..verify.cache import VerifyCache

        globals()["VerifyCache"] = VerifyCache
        return VerifyCache
    if name == "verify_pool":
        from ..verify import pool as verify_pool

        globals()["verify_pool"] = verify_pool
        return verify_pool
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _resolve(name: str):
    val = globals().get(name)
    if val is None:
        val = __getattr__(name)
    return val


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


def _looks_like_url_arg(token: str) -> bool:
    """判断命令行参数是不是 URL（用于区分 `--json <文件路径>` 与 `--json <网盘链接>`）。"""
    low = token.lower()
    if low.startswith(("http://", "https://", "magnet:", "ed2k://")):
        return True
    if "/" not in token:
        return False
    from ..core.models import PanType
    from ..parsing.normalize import detect_pan_type, looks_like_share

    probe = f"https://{token}"
    pan_type = detect_pan_type(probe)
    return pan_type is not PanType.OTHER and looks_like_share(pan_type, probe)


class _VerifyCommand(typer.core.TyperCommand):
    """允许 `verify --json` 既可作无值开关（输出纯净 JSON 到 stdout），也可接路径 `--json out.json`。"""

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        rewritten: list[str] = []
        i = 0
        while i < len(args):
            tok = args[i]
            if tok == "--":
                rewritten.extend(args[i:])
                break
            if tok == "--json":
                nxt = args[i + 1] if i + 1 < len(args) else None
                if nxt is None or nxt == "--":
                    rewritten.append("--json=-")
                    i += 1
                    continue
                if nxt == "-":
                    rewritten.append("--json=-")
                    i += 2
                    continue
                if nxt.startswith("-") or _looks_like_url_arg(nxt):
                    rewritten.append("--json=-")
                    i += 1
                    continue
            rewritten.append(tok)
            i += 1
        return super().parse_args(ctx, rewritten)


def _decode_input(data: bytes) -> str:
    """先按 UTF-8（含 BOM）解码，失败再按 GB18030（Windows 记事本 / cmd 管道的 GBK 文本）。"""
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("gb18030", errors="replace")


def _read_verify_input(spec: str, *, json_stdout: bool = False) -> tuple[str, str]:
    """读 -f 指定的输入，返回 (文本, 来源名)；- 为标准输入，与文件按同一套规则解码。"""
    if spec == "-":
        stream = getattr(sys.stdin, "buffer", None)
        return (_decode_input(stream.read()) if stream is not None else sys.stdin.read()), "stdin"
    path = Path(spec)
    try:
        data = path.read_bytes()
    except OSError as exc:
        msg = f"无法读取 {path}：{exc.strerror or exc}"
        if json_stdout:
            typer.echo(
                json.dumps(
                    {"exit_code": 1, "error": msg, "results": []},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            err_console.print(f"[red]{escape(msg)}[/red]")
        raise typer.Exit(1)
    return _decode_input(data), path.name


def _compute_batch_exit_code(resources: list[Resource], unrecognised: list[str]) -> int:
    """脚本友好退出码：0=全活，3=任一失效/不存在，1=无法识别/空输入，2=不支持/未知。"""
    if not resources:
        return 1
    has_dead = False
    has_unknown = False
    for res in resources:
        if res.status in _DEAD_STATUSES:
            has_dead = True
        elif res.status in _UNKNOWN_STATUSES:
            has_unknown = True
    if has_dead:
        return 3
    if unrecognised:
        return 1
    if has_unknown:
        return 2
    return 0


def _write_verify_csv(path: Path, resources: list[Resource]) -> None:
    from ..verify.batch import to_export_row

    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [{k: csv_safe(v) for k, v in to_export_row(res).items()} for res in resources]
    fieldnames = (
        list(rows[0].keys())
        if rows
        else ["状态", "网盘", "链接", "提取码", "标题", "备注"]
    )
    with path.open("w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def _verify_single(url: str, pwd: Optional[str], no_cache: bool) -> None:
    """单条校验：保持输出格式、title_hint/size_hint 提示与退出码（0/1/2/3）。"""
    from ..core.models import Status
    from ..verify.batch import build_batch, collect_hits, verify_batch

    got = collect_hits(url, source_name="cli")
    if pwd:
        for hit in got.hits:
            hit.pwd = pwd
    built = build_batch(got)
    if not built:
        console.print(
            "[red]无法识别的链接（支持百度网盘 / 夸克 / 阿里云盘 / 115 / 天翼189）[/red]"
        )
        raise typer.Exit(1)

    target = built[0]
    pool_mod = _resolve("verify_pool")

    async def _run() -> BatchReport:
        async with pool_mod.VerifierPool() as pool:
            return await verify_batch([target], pool, use_cache=not no_cache)

    asyncio.run(_run())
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

    exit_code = _compute_batch_exit_code([target], [])
    if exit_code != 0:
        raise typer.Exit(exit_code)


def _verify_batch_cli(
    urls: list[str],
    *,
    pwd: Optional[str],
    file: Optional[str],
    no_cache: bool,
    alive_only: bool,
    json_stdout: bool,
    json_path: Optional[Path],
    csv_out: Optional[Path],
) -> None:
    """批量校验：表格 + 汇总；--alive-only 时 stdout 只留存活链接，--json(无路径/-) 时输出纯净 JSON。"""
    from ..verify.batch import (
        Collected,
        build_batch,
        collect_hits,
        remark,
        summarize,
        to_export_item,
        verify_batch,
        was_cached,
    )

    out = err_console if (alive_only or json_stdout) else console
    collected = Collected()
    for raw in urls:
        got = collect_hits(raw, source_name="cli")
        if pwd:  # 只可能是"单条链接 + 导出/管道参数"
            for hit in got.hits:
                hit.pwd = pwd
        if not got.hits and not got.unrecognised:
            got.unrecognised.append(raw)
        collected.extend(got)
    if file is not None:
        text, name = _read_verify_input(file, json_stdout=json_stdout)
        collected.extend(collect_hits(text, source_name=name))

    resources = build_batch(collected)
    unrecognised = collected.unrecognised
    if not resources:
        if json_stdout:
            typer.echo(
                json.dumps(
                    {
                        "exit_code": 1,
                        "error": "没有识别到可校验的网盘链接",
                        "summary": {
                            **summarize([]),
                            "inputs": 0,
                            "duplicates": 0,
                            "unrecognised": len(unrecognised),
                        },
                        "unrecognised": unrecognised,
                        "results": [],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            out.print(
                "[red]没有识别到可校验的网盘链接[/red]"
                "（支持百度网盘 / 夸克 / 阿里云盘 / 115 / 天翼189 / 蓝奏云 / 金山文档 / Google Drive / Mega / 磁力；其余类型会标为不支持）"
            )
            if unrecognised:
                out.print(
                    f"[dim]无法识别 {len(unrecognised)} 条："
                    f"{escape(truncate('、'.join(unrecognised[:5]), 120))}[/dim]"
                )
        raise typer.Exit(1)

    pool_mod = _resolve("verify_pool")

    async def _run(on_progress=None) -> BatchReport:
        async with pool_mod.VerifierPool() as pool:
            return await verify_batch(
                resources,
                pool,
                use_cache=not no_cache,
                on_progress=on_progress,
            )

    if json_stdout:
        report = asyncio.run(_run())
    else:
        with out.status(f"[cyan]正在校验 {len(resources)} 条链接…[/cyan]") as spinner:
            def progress(done: int, total: int) -> None:
                spinner.update(f"[cyan]正在校验链接 {done}/{total}…[/cyan]")

            report = asyncio.run(_run(on_progress=progress))

    counts = report.counts
    duplicates = len(collected.hits) - len(resources)
    exit_code = _compute_batch_exit_code(resources, unrecognised)

    payload = {
        "exit_code": exit_code,
        "summary": {
            **counts,
            "inputs": len(collected.hits),
            "duplicates": duplicates,
            "unrecognised": len(unrecognised),
        },
        "unrecognised": unrecognised,
        "results": [to_export_item(res) for res in resources],
    }

    if json_stdout:
        typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        if csv_out is not None:
            _write_verify_csv(csv_out, resources)
        if exit_code != 0:
            raise typer.Exit(exit_code)
        return

    if alive_only:
        for res in report.alive:
            typer.echo(res.copy_text())
    else:
        table = Table(box=box.SIMPLE, header_style="bold cyan")
        table.add_column("#", justify="right", no_wrap=True)
        table.add_column("状态", no_wrap=True)
        table.add_column("网盘", no_wrap=True)
        table.add_column("链接", overflow="fold")
        table.add_column("提取码", no_wrap=True)
        # 备注限宽：终端不够宽时 Rich 先压最宽的可折行列，不限的话被折断的是链接
        table.add_column("备注", overflow="fold", max_width=32)
        for i, res in enumerate(resources, 1):
            note = Text(truncate(remark(res), 60))
            if was_cached(res):
                note.append(" (缓存)" if note.plain else "(缓存)", style="dim")
            table.add_row(
                str(i),
                Text(res.status_label, style=STATUS_STYLE.get(res.status, "")),
                res.pan_type.label,
                Text(res.open_url()),
                Text(res.pwd or ""),
                note,
            )
        console.print(table)

    out.print(
        f"共 [bold]{counts['total']}[/bold] 条"
        + (f"（去重合并 {duplicates} 条）" if duplicates else "")
        + f" ｜ 存活 [green]{counts['alive']}[/green]"
        f" ｜ 码不对 [yellow]{counts['wrong_pwd']}[/yellow]"
        f" ｜ 失效 [red]{counts['dead']}[/red]"
        f" ｜ 不支持 {counts['unsupported']} ｜ 未知 {counts['unknown']}"
        f" ｜ 缓存命中 {counts['cache_hit']}"
        + (f" ｜ [yellow]无法识别 {len(unrecognised)}[/yellow]" if unrecognised else "")
    )
    if counts["unsupported"]:
        out.print(
            f"[dim]不支持验活的 {counts['unsupported']} 条（迅雷/PikPak/城通/电驴等）"
            f"未经验证，不代表有效[/dim]"
        )
    if unrecognised:
        out.print(
            f"[dim]无法识别：{escape(truncate('、'.join(unrecognised[:5]), 120))}"
            + (f" 等 {len(unrecognised)} 条" if len(unrecognised) > 5 else "")
            + "[/dim]"
        )

    if json_path is not None:
        json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        out.print(f"[green]已导出 JSON → {escape(str(json_path))}[/green]")

    if csv_out is not None:
        _write_verify_csv(csv_out, resources)
        out.print(f"[green]已导出 CSV → {escape(str(csv_out))}[/green]")

    if exit_code != 0:
        raise typer.Exit(exit_code)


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

        search_fn = _resolve("run_search")

        async def _do_search():
            return await search_fn(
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

        cache = _resolve("VerifyCache")()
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

    @app.command(cls=_VerifyCommand)
    def verify(
        urls: Optional[list[str]] = typer.Argument(
            None,
            help="网盘分享链接，可给多个（只给一条且不带 -f/导出参数 时即单条校验）",
            show_default=False,
        ),
        pwd: Optional[str] = typer.Option(None, "--pwd", "-p", help="提取码（仅限单条链接）"),
        file: Optional[str] = typer.Option(
            None,
            "--file",
            "-f",
            help="批量：从文件读取（- 表示标准输入）；任意文本，或 search/verify 导出的 CSV / JSON",
        ),
        no_cache: bool = typer.Option(False, "--no-cache", help="忽略缓存重新校验"),
        alive_only: bool = typer.Option(
            False,
            "--alive-only",
            help="批量：stdout 只输出存活链接（一行一条，便于管道），汇总走 stderr；导出文件仍含全部结果",
        ),
        json_out: Optional[str] = typer.Option(
            None,
            "--json",
            help="导出为 JSON（不传路径或传 - 输出纯净 JSON 到 stdout，传文件路径则写入文件）",
        ),
        csv_out: Optional[Path] = typer.Option(None, "--csv", help="批量结果导出为 CSV"),
    ) -> None:
        """校验单条或批量网盘链接是否有效（支持百度/夸克/UC/阿里/115/天翼/123/移动139/蓝奏/金山文档/Mega/GDrive/磁力）。

        只给一条链接、且不带 -f / --alive-only / --json / --csv 时为单条校验；
        其余情况按批量处理：按分享指纹去重、表格 + 汇总，迅雷/PikPak/城通/电驴/直链标"不支持"且不算存活。
        退出码：0=全活 / 3=含失效 / 1=无法识别或空输入 / 2=不支持或未知或非法参数。
        """
        url_list = list(urls or [])
        json_stdout = json_out == "-"
        json_path = Path(json_out) if (json_out is not None and not json_stdout) else None

        if pwd is not None and (len(url_list) != 1 or file is not None):
            raise typer.BadParameter(
                "只能配合单条链接使用；批量时请把提取码写进链接（?pwd=xxxx）或输入文本里",
                param_hint="'--pwd' / '-p'",
            )

        if not url_list and file is None:
            if json_stdout:
                typer.echo(
                    json.dumps(
                        {"exit_code": 1, "error": "未提供待校验链接", "results": []},
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                err_console.print(
                    "[red]请给出至少一条网盘分享链接，或使用 -f/--file <路径|->（- 表示标准输入）[/red]"
                )
            raise typer.Exit(1)

        if (
            len(url_list) == 1
            and file is None
            and not alive_only
            and json_out is None
            and csv_out is None
        ):
            _verify_single(url_list[0], pwd, no_cache)
            return

        _verify_batch_cli(
            url_list,
            pwd=pwd,
            file=file,
            no_cache=no_cache,
            alive_only=alive_only,
            json_stdout=json_stdout,
            json_path=json_path,
            csv_out=csv_out,
        )

    @app.command()
    def stats() -> None:
        """查看本地缓存与历史搜索统计。"""
        with _resolve("VerifyCache")() as cache:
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
        for adapter in _resolve("build_adapters")():
            table.add_row(escape(adapter.name), escape(adapter.kind), f"{adapter.weight:g}")
        console.print(table)


__all__ = ["browser_url", "register"]
