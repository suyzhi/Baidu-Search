"""命令行入口：组装 pansearch 根命令与各功能子命令组。"""

from __future__ import annotations

import typer
from rich.panel import Panel

from .. import __version__
from . import doctor as _doctor
from . import maintain as _maintain
from . import search as _search
from .channels import channels_app
from .index import index_app
from .render import console
from .sites import sites_app

app = typer.Typer(add_completion=False, help="全网网盘资源搜索器（百度优先 + 全类型兜底）")

_search.register(app)
_doctor.register(app)
_maintain.register(app)
app.add_typer(index_app, name="index")
app.add_typer(sites_app, name="sites")
app.add_typer(channels_app, name="channels")


@app.callback(invoke_without_command=True)
def _root(
    version: bool = typer.Option(False, "--version", "-V", help="显示版本"),
    ctx: typer.Context = None,
) -> None:
    if version:
        console.print(f"pansearch {__version__}")
        raise typer.Exit()
    if ctx is not None and ctx.invoked_subcommand is None:
        console.print(
            Panel(
                "[bold]pansearch[/bold] —— 全网网盘资源搜索器\n\n"
                "  pansearch search \"关键词\"      命令行搜索（默认只显示存活链接，支持 -排除/pan:/fmt:/after:）\n"
                "  pansearch verify <链接...>     校验单条或批量链接（支持 -f 文件/stdin、--alive-only、--json、--csv）\n"
                "  pansearch web                  启动本地网页版搜索器\n"
                "  pansearch doctor               只读诊断数据库、配置、定时任务与资产健康\n"
                "  pansearch stats                本地缓存与历史搜索统计\n"
                "  pansearch sources              列出启用的数据源\n"
                "  pansearch index <子命令>       TG 索引管理（crawl / sweep / dead / compact / build-fts / stats）\n"
                "  pansearch sites <子命令>       资源站目录（list / probe / probe-all / health / route / coverage）\n"
                "  pansearch channels <子命令>    TG 频道采收（harvest / stats）\n"
                "  pansearch maintain             定时维护（加深索引 + 复验过期链接）\n\n"
                "[dim]加 --help 查看完整参数[/dim]",
                border_style="cyan",
            )
        )


def main() -> None:
    app()


__all__ = ["app", "main"]
