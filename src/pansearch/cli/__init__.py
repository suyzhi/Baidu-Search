"""命令行入口：组装 pansearch 根命令与各功能子命令组。"""

from __future__ import annotations

import typer
from rich.panel import Panel

from .. import __version__
from . import maintain as _maintain
from . import search as _search
from .channels import channels_app
from .index import index_app
from .render import console
from .sites import sites_app

app = typer.Typer(add_completion=False, help="全网网盘资源搜索器（百度优先 + 全类型兜底）")

_search.register(app)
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
                "  pansearch web                  启动本地网页版搜索器\n"
                '  pansearch search "关键词"      命令行搜索（默认只显示存活链接）\n'
                "  pansearch verify <链接> -p 提取码   校验单条链接\n"
                "  pansearch sources              列出启用的数据源\n"
                "  pansearch stats                本地缓存统计\n\n"
                "[dim]加 --help 查看完整参数[/dim]",
                border_style="cyan",
            )
        )


def main() -> None:
    app()


__all__ = ["app", "main"]
