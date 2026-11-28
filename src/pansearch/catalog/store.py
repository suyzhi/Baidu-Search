"""资源站目录模型与 YAML 持久化（config/sites.yaml）。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from ..core.config import CONFIG_DIR
from ..parsing.normalize import safe_hostname

CATALOG_PATH = CONFIG_DIR / "sites.yaml"

# 垂直领域标签
VERTICALS: tuple[str, ...] = (
    "movie", "tv", "anime", "music", "ebook", "course", "software",
    "game", "design", "academic", "comic", "audio-tool", "general",
)


@dataclass
class SiteEntry:
    name: str
    domain: str
    search: str = ""
    result_re: str = ""
    verticals: list[str] = field(default_factory=list)
    verified: bool = False
    note: str = ""

    @property
    def host(self) -> str:
        return self.domain.split("//")[-1].strip("/")

    @property
    def link_yield(self) -> int:
        """探测时实测到的"详情页链接产出"（写在 note 里，如 "yield=16"）。

        站点选择要靠它排序：目录从 20 个站扩到 50 多个之后，如果只按文件顺序取
        前 N 个，新增的通用站会把垂直站挤出去 —— 实测「Omnisphere」的百度链
        因此从 17 条掉到 5 条。
        """
        m = re.search(r"yield=(\d+)", self.note or "")
        return int(m.group(1)) if m else 0

    def to_dict(self) -> dict:
        out = {"name": self.name, "domain": self.domain}
        if self.verticals:
            out["verticals"] = self.verticals
        if self.search:
            out["search"] = self.search
        if self.result_re:
            out["result_re"] = self.result_re
        out["verified"] = self.verified
        if self.note:
            out["note"] = self.note
        return out

    @classmethod
    def from_dict(cls, d: dict) -> SiteEntry:
        search = str(d.get("search") or "")
        domain = str(d.get("domain") or "")
        if not domain and search:
            # 目录条目历来都带 domain，但内置兜底清单 / 临时配置只写 search 模板。
            # 不补 domain 的话 host 会是空串：站点健康度全部记到同一个空键上，
            # 连续失败后 disabled() 返回 {""}，永远匹配不到任何真实站点。
            domain = safe_hostname(search) or ""
        return cls(
            name=str(d.get("name") or domain or ""),
            domain=domain,
            search=search,
            result_re=str(d.get("result_re") or ""),
            verticals=[str(v) for v in (d.get("verticals") or [])],
            verified=bool(d.get("verified")),
            note=str(d.get("note") or ""),
        )


def load_catalog(path: str | Path | None = None) -> list[SiteEntry]:
    file = Path(path or CATALOG_PATH)
    if not file.exists():
        return []
    data = yaml.safe_load(file.read_text(encoding="utf-8")) or {}
    return [SiteEntry.from_dict(d) for d in (data.get("sites") or [])]


def save_catalog(sites: list[SiteEntry], path: str | Path | None = None) -> Path:
    file = Path(path or CATALOG_PATH)
    payload = {
        "sites": [s.to_dict() for s in sorted(sites, key=lambda x: (x.verticals[:1], x.domain))],
    }
    file.write_text(
        "# 资源站目录（由 pansearch sites probe 生成/更新）\n"
        "# verticals 决定查询时是否命中该站；search 里的 {q} 会被替换成 URL 编码后的关键词。\n"
        + yaml.safe_dump(payload, allow_unicode=True, sort_keys=False, width=200),
        encoding="utf-8",
    )
    return file


__all__ = ["CATALOG_PATH", "VERTICALS", "SiteEntry", "load_catalog", "save_catalog"]
