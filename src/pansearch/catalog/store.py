"""资源站目录模型与 YAML 持久化（config/sites.yaml）。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from ..core.config import CONFIG_DIR, config_dir, yaml_load
from ..parsing.normalize import safe_hostname

CATALOG_PATH = CONFIG_DIR / "sites.yaml"
_INITIAL_CATALOG_PATH = CATALOG_PATH
_YIELD_RE = re.compile(r"yield=(\d+)")
_CATALOG_CACHE: dict[str, tuple[int, int, tuple[SiteEntry, ...]]] = {}

# 常见二级公共后缀：推导简短站点名时整段剥离，避免把 example.com.cn 算成 "com"
_MULTI_TLDS = frozenset({
    "com.cn", "net.cn", "org.cn", "gov.cn", "edu.cn", "ac.cn",
    "co.uk", "org.uk", "ac.uk", "gov.uk",
    "co.jp", "ne.jp", "or.jp",
    "com.tw", "org.tw", "edu.tw",
    "com.hk", "org.hk", "edu.hk",
    "com.au", "net.au", "org.au",
    "co.kr", "com.sg", "com.br", "co.nz",
})

# 垂直领域标签
VERTICALS: tuple[str, ...] = (
    "movie", "tv", "anime", "music", "ebook", "course", "software",
    "game", "design", "academic", "comic", "audio-tool", "general",
)


def _default_catalog_path() -> Path:
    if CATALOG_PATH != _INITIAL_CATALOG_PATH:
        return Path(CATALOG_PATH)
    return config_dir() / "sites.yaml"


def derive_site_name(domain: str) -> str:
    """从域名推导简短站点名（正确处理 www./m. 前缀与 .com.cn/.co.uk 等多段后缀）。"""
    host = str(domain or "").strip().lower()
    if "://" in host:
        host = host.split("://", 1)[1]
    host = host.split("/", 1)[0].split(":", 1)[0].strip(".")
    if not host:
        return ""
    parts = [p for p in host.split(".") if p]
    if len(parts) <= 1:
        return host
    if len(parts) >= 3 and ".".join(parts[-2:]) in _MULTI_TLDS:
        base = parts[:-2]
    else:
        base = parts[:-1]
    while len(base) > 1 and base[0] in ("www", "m"):
        base = base[1:]
    return base[-1] if base else host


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
        """探测时实测到的"详情页链接产出"（写在 note 里，如 "yield=16"）。"""
        m = _YIELD_RE.search(self.note or "")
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
            name=str(d.get("name") or derive_site_name(domain) or domain or ""),
            domain=domain,
            search=search,
            result_re=str(d.get("result_re") or ""),
            verticals=[str(v) for v in (d.get("verticals") or [])],
            verified=bool(d.get("verified")),
            note=str(d.get("note") or ""),
        )


def validate_entry(entry: SiteEntry) -> list[str]:
    """校验单条资源站目录记录，返回错误列表（空列表表示合法）。"""
    errors: list[str] = []
    label = entry.domain or entry.name or "(unnamed)"
    if not entry.host:
        errors.append(f"{label}: 缺少 domain")
    if entry.verified and not entry.search:
        errors.append(f"{label}: verified 条目缺少 search 模板")
    if entry.search and "{q}" not in entry.search:
        errors.append(f"{label}: search 模板缺少 {{q}} 占位符: {entry.search!r}")
    if entry.verified and not entry.result_re:
        errors.append(f"{label}: verified 条目缺少 result_re")
    if entry.result_re:
        try:
            re.compile(entry.result_re)
        except re.error as exc:
            errors.append(f"{label}: result_re 正则编译失败 ({exc}): {entry.result_re!r}")
        else:
            path_part = re.sub(r"^https?://[^/]+", "", entry.result_re)
            if "//" in path_part or "/+/" in path_part or r"\-+/" in path_part:
                errors.append(f"{label}: result_re 含畸形路径模式: {entry.result_re!r}")
    return errors


def _clone_entry(entry: SiteEntry) -> SiteEntry:
    return SiteEntry(
        name=entry.name,
        domain=entry.domain,
        search=entry.search,
        result_re=entry.result_re,
        verticals=list(entry.verticals),
        verified=entry.verified,
        note=entry.note,
    )


def load_catalog(path: str | Path | None = None) -> list[SiteEntry]:
    file = Path(path) if path is not None else _default_catalog_path()
    try:
        st = file.stat()
    except OSError:
        return []
    key = str(file.resolve())
    cached = _CATALOG_CACHE.get(key)
    if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return [_clone_entry(e) for e in cached[2]]
    data = yaml_load(file.read_text(encoding="utf-8")) or {}
    entries = tuple(SiteEntry.from_dict(d) for d in (data.get("sites") or []))
    if len(_CATALOG_CACHE) > 8:
        _CATALOG_CACHE.clear()
    _CATALOG_CACHE[key] = (st.st_mtime_ns, st.st_size, entries)
    return [_clone_entry(e) for e in entries]


def save_catalog(sites: list[SiteEntry], path: str | Path | None = None) -> Path:
    errors: list[str] = []
    for entry in sites:
        errors.extend(validate_entry(entry))
    if errors:
        raise ValueError("资源站目录校验失败：" + "; ".join(errors))

    file = Path(path) if path is not None else _default_catalog_path()
    payload = {
        "sites": [s.to_dict() for s in sorted(sites, key=lambda x: (x.verticals[:1], x.domain))],
    }
    file.write_text(
        "# 资源站目录（由 pansearch sites probe 生成/更新）\n"
        "# verticals 决定查询时是否命中该站；search 里的 {q} 会被替换成 URL 编码后的关键词。\n"
        + yaml.safe_dump(payload, allow_unicode=True, sort_keys=False, width=200),
        encoding="utf-8",
    )
    _CATALOG_CACHE.pop(str(file.resolve()), None)
    return file


__all__ = [
    "CATALOG_PATH",
    "VERTICALS",
    "SiteEntry",
    "derive_site_name",
    "load_catalog",
    "save_catalog",
    "validate_entry",
]
