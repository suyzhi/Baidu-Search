"""CLI 资源站目录子命令组：pansearch sites {list|probe|probe-all|health|route|coverage}。"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import TYPE_CHECKING, Optional

import typer
from rich import box
from rich.markup import escape
from rich.table import Table

from .render import console, truncate

if TYPE_CHECKING:
    from ..catalog.store import SiteEntry

sites_app = typer.Typer(help="资源站目录：探测 / 列表 / 健康度 / 垂直路由")


def __getattr__(name: str):
    if name == "probe_many":
        from ..catalog.probe import probe_many

        globals()["probe_many"] = probe_many
        return probe_many
    if name == "probe_domain":
        from ..catalog.probe import probe_domain

        globals()["probe_domain"] = probe_domain
        return probe_domain
    if name == "load_catalog":
        from ..catalog.store import load_catalog

        globals()["load_catalog"] = load_catalog
        return load_catalog
    if name == "save_catalog":
        from ..catalog.store import save_catalog

        globals()["save_catalog"] = save_catalog
        return save_catalog
    if name == "load_apis":
        from ..adapters.apisources import load_apis

        globals()["load_apis"] = load_apis
        return load_apis
    if name == "load_channels":
        from ..index.parser import load_channels

        globals()["load_channels"] = load_channels
        return load_channels
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _resolve(name: str):
    val = globals().get(name)
    if val is None:
        val = __getattr__(name)
    return val


def _merge_verticals(prev: SiteEntry | None, incoming: list[str]) -> list[str]:
    merged: list[str] = []
    for v in [*(prev.verticals if prev else []), *incoming]:
        clean = str(v or "").strip()
        if clean and clean not in merged:
            merged.append(clean)
    return merged or ["general"]


@sites_app.command("list")
def sites_list(
    vertical: Optional[str] = typer.Option(None, "--vertical", "-v", help="只看某个垂直领域"),
) -> None:
    """列出资源站目录。"""
    catalog = _resolve("load_catalog")()
    if not catalog:
        console.print("[yellow]目录为空。用 pansearch sites probe <域名...> 探测并写入。[/yellow]")
        return
    rows = [s for s in catalog if not vertical or vertical in s.verticals]
    table = Table(box=box.SIMPLE, header_style="bold cyan")
    table.add_column("站点")
    table.add_column("垂直领域")
    table.add_column("搜索模板")
    table.add_column("已验证")
    for entry in sorted(rows, key=lambda x: (x.verticals[:1], x.host)):
        table.add_row(
            escape(entry.name),
            escape(",".join(entry.verticals) or "-"),
            escape(entry.search or "-"),
            "✓" if entry.verified else "✗",
        )
    console.print(table)
    console.print(f"[dim]共 {len(rows)} 个站点[/dim]")


@sites_app.command("probe")
def sites_probe(
    domains: list[str] = typer.Argument(..., help="要探测的域名"),
    vertical: str = typer.Option("general", "--vertical", "-v", help="写入目录时标注的垂直领域"),
    concurrency: int = typer.Option(6, "--concurrency", "-c"),
    save: bool = typer.Option(True, "--save/--no-save", help="把探到的结果写进 config/sites.yaml"),
) -> None:
    """探测域名可用的搜索 URL 模板，并可选写入目录。

    判据是「真词 vs 无意义串」对照：真词的结果条目要明显多于噪声。
    只看页面里有没有关键词会误判（很多站不回显关键词）。
    """
    console.print(f"[cyan]探测 {len(domains)} 个域名（每个最多试 21 种搜索模板）…[/cyan]")

    def show(r) -> None:
        if r.ok:
            console.print(
                f"  [green]✓[/green] {escape(f'{r.domain:<26}')} {escape(f'{r.template:<46}')} "
                f"真={r.real_hits} 噪={r.noise_hits}"
            )
        else:
            console.print(f"  [dim]✗ {escape(f'{r.domain:<26}')} {escape(str(r.error or ''))}[/dim]")

    results = asyncio.run(_resolve("probe_many")(domains, concurrency=concurrency, on_result=show))
    good = [r for r in results if r.ok]

    if save and good:
        from ..catalog.store import SiteEntry, derive_site_name

        existing = {e.host: e for e in _resolve("load_catalog")()}
        for r in good:
            prev = existing.get(r.domain)
            existing[r.domain] = SiteEntry(
                name=(prev.name if prev and prev.name else derive_site_name(r.domain)),
                domain=r.domain,
                search=r.search,
                result_re=r.result_re or (prev.result_re if prev else ""),
                verticals=_merge_verticals(prev, [vertical]),
                verified=True,
                note=f"probe {r.template} yield={r.link_yield}",
            )
        path = _resolve("save_catalog")(list(existing.values()))
        console.print(f"[green]已写入 {escape(str(path))}[/green]（{len(good)} 个可用）")
    elif save:
        console.print("[yellow]没有探到可用模板，目录未改动。[/yellow]")


@sites_app.command("probe-all")
def sites_probe_all(
    cand_file: str = typer.Option(
        "config/sites_candidates.txt",
        "--file",
        "-f",
        help="候选清单（每行：域名 [垂直领域,领域]）",
    ),
    concurrency: int = typer.Option(8, "--concurrency", "-c"),
    budget: float = typer.Option(75.0, "--budget", help="每个域名的探测墙钟预算（秒）"),
) -> None:
    """批量探测候选域名并**合并**进目录。"""
    path = Path(cand_file)
    if not path.exists():
        console.print(f"[red]候选清单不存在：{escape(str(path))}[/red]")
        raise typer.Exit(1)

    cands: list[tuple[str, list[str]]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        verticals = [v for v in parts[1].split(",") if v] if len(parts) > 1 else ["general"]
        cands.append((parts[0], verticals or ["general"]))

    import httpx
    from ..catalog.probe import UA
    from ..catalog.store import SiteEntry, derive_site_name
    from ..core.http import default_ssl_context

    existing = {e.host: e for e in _resolve("load_catalog")()}
    known = len(existing)
    console.print(f"[cyan]探测 {len(cands)} 个候选（并发 {concurrency}，每域名预算 {budget:.0f}s）…[/cyan]")

    async def _run() -> None:
        sem = asyncio.Semaphore(concurrency)
        lock = asyncio.Lock()
        ok = 0
        done = 0
        probe_dom = _resolve("probe_domain")

        async with httpx.AsyncClient(
            follow_redirects=True,
            http2=True,
            timeout=20,
            verify=default_ssl_context(),
            headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6"},
        ) as client:
            async def one(domain: str, verticals: list[str]) -> None:
                nonlocal ok, done
                async with sem:
                    result = await probe_dom(client, domain, budget=budget)
                async with lock:
                    done += 1
                    if result.ok and result.result_re and result.link_yield > 0:
                        ok += 1
                        prev = existing.get(result.domain)
                        existing[result.domain] = SiteEntry(
                            name=(
                                prev.name
                                if prev and prev.name
                                else derive_site_name(result.domain)
                            ),
                            domain=result.domain,
                            search=result.search,
                            result_re=result.result_re,
                            verticals=_merge_verticals(prev, verticals),
                            verified=True,
                            note=f"probe {result.template} yield={result.link_yield}",
                        )
                        console.print(
                            f"[{done:>3}/{len(cands)}] [green]OK[/green] "
                            f"{escape(f'{result.domain:<28}')} y={result.link_yield:<4} "
                            f"{escape(f'{result.template:<40}')} {escape(result.result_re[:44])}"
                        )
                    else:
                        console.print(
                            f"[{done:>3}/{len(cands)}] [dim]--  {escape(f'{domain:<28}')} "
                            f"{escape(str(result.error or 'yield=0'))}[/dim]"
                        )

            await asyncio.gather(*(one(d, v) for d, v in cands))

        saved = _resolve("save_catalog")(list(existing.values()))
        kept = [e for e in existing.values() if e.verified]
        console.print(
            f"\n本轮通过 [bold green]{ok}[/bold green]/{len(cands)}"
            f"；目录 [bold]{len(kept)}[/bold] 个站（原有 {known} 个保留）"
        )
        console.print(f"[green]已写入 {escape(str(saved))}[/green]")

    asyncio.run(_run())


@sites_app.command("health")
def sites_health(
    reset: bool = typer.Option(False, "--reset", help="清空健康度记录"),
) -> None:
    """查看/重置站点健康度（连续失败的站会被自动跳过）。"""
    from ..catalog.health import SiteHealth

    with SiteHealth() as health:
        if reset:
            removed = health.clear()
            console.print(f"[green]已清空 {removed} 条站点健康度记录[/green]")
            return
        rows = health.stats()
        disabled = health.disabled()

    if not rows:
        console.print("[dim]还没有记录（跑几次搜索就有了）[/dim]")
        return
    table = Table(box=box.SIMPLE, header_style="bold cyan")
    table.add_column("站点")
    table.add_column("尝试", justify="right")
    table.add_column("累计命中", justify="right")
    table.add_column("连续失败", justify="right")
    table.add_column("状态")
    table.add_column("最近错误")
    for domain, attempts, hits, ok_runs, fails, last_hits, last_error in rows:
        table.add_row(
            escape(str(domain)),
            str(attempts),
            str(hits),
            str(fails),
            "[red]已跳过[/red]" if domain in disabled else "[green]正常[/green]",
            escape(truncate(str(last_error), 60)) if last_error else "-",
        )
    console.print(table)


@sites_app.command("route")
def sites_route(
    keyword: str = typer.Argument(..., help="查询词，看它会走哪些垂直领域和站点"),
) -> None:
    """预览一次查询的垂直路由结果（不实际发请求）。"""
    from ..adapters.sitesearch import SiteSearchAdapter
    from ..parsing.routing import classify

    verticals = classify(keyword)
    console.print(
        f"查询 [bold]{escape(keyword)}[/bold] -> 垂直领域 "
        f"[cyan]{escape(', '.join(verticals) or '(无特征词，只用通用站)')}[/cyan]"
    )
    adapter = SiteSearchAdapter({"health_tracking": False})
    sites = adapter.select_sites(keyword)
    if not sites:
        console.print("[yellow]没有匹配的站点[/yellow]")
        return
    for entry in sites:
        v_str = ",".join(entry.verticals) or "-"
        console.print(f"  {escape(f'{entry.name:<18}')} {escape(f'[{v_str}]')} {escape(entry.search)}")


@sites_app.command("coverage")
def sites_coverage() -> None:
    """看各垂直领域的覆盖情况：资源站 + TG 频道。"""
    from ..index.parser import DEFAULT_CHANNELS_FILE
    from ..index.store import TgIndex
    from ..parsing.routing import VERTICAL_KEYWORDS

    catalog = _resolve("load_catalog")()
    sites_by_v: dict[str, int] = {}
    for entry in catalog:
        for v in entry.verticals or ["general"]:
            sites_by_v[v] = sites_by_v.get(v, 0) + 1

    # tg_channels.txt 里采收的频道按 "# 垂直领域: xxx（N 个）" 分组标注
    tagged: dict[str, int] = {}
    current: str | None = None
    tag_re = re.compile(r"^#\s*垂直领域:\s*([a-z-]+)")
    try:
        lines = DEFAULT_CHANNELS_FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    for line in lines:
        text = line.strip()
        m = tag_re.match(text)
        if m:
            current = m.group(1)
            tagged.setdefault(current, 0)
            continue
        if text and not text.startswith("#") and current:
            tagged[current] = tagged.get(current, 0) + 1

    total_msgs = 0
    try:
        with TgIndex(read_only=True) as index:
            total_msgs = index.stats(fast=True)["messages"]
    except FileNotFoundError:
        total_msgs = 0

    apis_by_v: dict[str, int] = {}
    for api in _resolve("load_apis")():
        for v in str(api.get("vertical") or "").split(","):
            v = v.strip()
            if v:
                apis_by_v[v] = apis_by_v.get(v, 0) + 1

    table = Table(box=box.SIMPLE, header_style="bold cyan")
    table.add_column("垂直领域")
    table.add_column("资源站", justify="right")
    table.add_column("API", justify="right")
    table.add_column("TG 频道", justify="right")
    table.add_column("状态")
    for v in list(VERTICAL_KEYWORDS) + ["general"]:
        n_sites = sites_by_v.get(v, 0)
        n_api = apis_by_v.get(v, 0)
        n_ch = tagged.get(v, 0)
        kinds = sum(1 for n in (n_sites, n_api, n_ch) if n)
        state = (
            "[green]✓[/green]"
            if kinds >= 2
            else ("[yellow]偏薄[/yellow]" if kinds == 1 else "[red]缺[/red]")
        )
        table.add_row(
            escape(v),
            str(n_sites) if n_sites else "-",
            str(n_api) if n_api else "-",
            str(n_ch) if n_ch else "-",
            state,
        )
    console.print(table)
    console.print(
        f"[dim]资源站 {len(catalog)} 个 ｜ API {sum(apis_by_v.values())} 个 ｜ "
        f"TG 频道 {len(_resolve('load_channels')())} 个 ｜ 索引 {total_msgs} 条消息[/dim]"
    )
    console.print("[dim]注：TG 频道只有采收来的那部分带垂直标注，其余按影视/通用计。[/dim]")


__all__ = ["sites_app"]
