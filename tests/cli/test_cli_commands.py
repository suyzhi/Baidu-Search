"""CLI 命令离线集成测试（typer.testing.CliRunner，零网络、零 .cache/ 污染）。"""

from __future__ import annotations

import csv
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
from rich.console import Console
from typer.testing import CliRunner

from pansearch import __version__
from pansearch.catalog.health import SiteHealth
from pansearch.catalog.probe import ProbeResult
from pansearch.catalog.store import SiteEntry, load_catalog, save_catalog
from pansearch.cli import app
from pansearch.cli import channels as cli_channels
from pansearch.cli import doctor as cli_doctor
from pansearch.cli import maintain as cli_maintain
from pansearch.cli import render as cli_render
from pansearch.cli import search as cli_search
from pansearch.cli import sites as cli_sites
from pansearch.core.models import PanType, Resource, Status, VerifyResult
from pansearch.index.harvest import ChannelHit, HarvestResult
from pansearch.index.parser import TgMessage
from pansearch.index.store import TgIndex
from pansearch.ops.doctor import DoctorCheck, DoctorReport
from pansearch.ops.maintain import MaintainReport
from pansearch.search.pipeline import SearchOutcome
from pansearch.verify.cache import VerifyCache
from pansearch.verify.pool import VerifierPool

runner = CliRunner()


def _make_resource(
    *,
    key: str = "baidu:1AbCdEfGh",
    pan_type: PanType = PanType.BAIDU,
    url: str = "https://pan.baidu.com/s/1AbCdEfGh",
    surl: str | None = "1AbCdEfGh",
    pwd: str | None = "1234",
    title: str = "三体 4K HDR",
    status: Status = Status.ALIVE,
    pwd_verified: bool = True,
    title_hint: str | None = None,
    size_hint: str | None = None,
    origins: list[str] | None = None,
    sources: list[str] | None = None,
    size: str | None = "12.3GB",
    shared_at: datetime | None = None,
) -> Resource:
    return Resource(
        key=key,
        pan_type=pan_type,
        url=url,
        surl=surl,
        pwd=pwd,
        title=title,
        size=size,
        shared_at=shared_at or datetime(2026, 5, 1, tzinfo=timezone.utc),
        sources=sources or ["tg:demo"],
        origins=origins or ["https://t.me/demo/42"],
        hit_count=2,
        verify=VerifyResult(
            status=status,
            method=pan_type.value,
            pwd_verified=pwd_verified,
            title_hint=title_hint,
            size_hint=size_hint,
        ),
        score=0.95,
    )


def _make_outcome(
    keyword: str = "三体",
    resources: list[Resource] | None = None,
    **extra,
) -> SearchOutcome:
    res = list(resources) if resources is not None else [_make_resource()]
    base = dict(
        keyword=keyword,
        resources=res,
        raw_hits=10,
        dedup_count=5,
        pruned=1,
        used_sources=["telegram", "pansou"],
        queries_used=[keyword],
        verify_stats={
            "alive": 1,
            "dead": 1,
            "cache_hit": 1,
            "checked": 1,
            "unsupported": 1,
            "by_service": {"baidu": {"checked": 1, "alive": 1, "dead": 0, "other": 0}},
        },
        dead_skipped=2,
        nsfw_pruned=3,
        excluded_pruned=4,
        verify_budget_skipped=5,
        timings={"total": 1.25, "fetch": 0.45, "prepare": 0.05, "verify": 0.70, "rank": 0.05},
    )
    base.update(extra)
    return SearchOutcome(**base)


# ------------------------------------------------------------------ root & __main__
def test_root_banner_lists_all_commands():
    result = runner.invoke(app, [])
    assert result.exit_code == 0
    for cmd in (
        "search",
        "verify",
        "web",
        "doctor",
        "stats",
        "sources",
        "index",
        "sites",
        "channels",
        "maintain",
    ):
        assert cmd in result.stdout


def test_python_m_cli_version():
    repo_root = Path(__file__).resolve().parents[2]
    env = dict(os.environ)
    env["PYTHONPATH"] = f"{repo_root / 'src'}:{repo_root}"
    proc = subprocess.run(
        [sys.executable, "-m", "pansearch.cli", "--version"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0
    assert f"pansearch {__version__}" in proc.stdout


# ------------------------------------------------------------------ search & render
def test_search_escapes_rich_markup_and_preserves_brackets(monkeypatch):
    tricky = _make_resource(
        title="[SubsPlease] [i]Test[/i] Bad [/white] tag [bold]raw[/bold]",
        origins=["https://example.com/post?a=[/dim]&b=[i]"],
        sources=["tg:[broken]"],
    )
    outcome = _make_outcome(
        keyword="[/bold] [i]query[/i]",
        resources=[tricky],
        errors={"pansou": "HTTP [/yellow] error [red]raw[/red]"},
    )

    async def fake_search(*args, **kwargs):
        return outcome

    monkeypatch.setattr(cli_search, "run_search", fake_search)

    result = runner.invoke(app, ["search", "[/bold] [i]query[/i]"])
    assert result.exit_code == 0, result.stdout
    assert "[i]Test[/i]" in result.stdout
    assert "[/white]" in result.stdout
    assert "**未经验证**" not in result.stdout
    assert "未经验证" in result.stdout
    # Enriched summary fields
    assert "永久死链" in result.stdout
    assert "查询操作符" in result.stdout
    assert "验活预算" in result.stdout
    assert "总计 1.25s" in result.stdout


def test_search_forwards_flags_and_validates_limit(monkeypatch):
    captured: dict = {}
    items = [
        _make_resource(key=f"quark:id{i}", pan_type=PanType.QUARK, url=f"https://pan.quark.cn/s/id{i}", surl=None, pwd="abcd")
        for i in range(5)
    ]

    async def fake_search(kw, **kwargs):
        captured["kw"] = kw
        captured.update(kwargs)
        return _make_outcome(keyword=kw, resources=items)

    monkeypatch.setattr(cli_search, "run_search", fake_search)

    # --limit -1 must be rejected
    bad = runner.invoke(app, ["search", "三体", "--limit", "-1"])
    assert bad.exit_code != 0

    # Invalid --type rejected
    bad_type = runner.invoke(app, ["search", "三体", "--type", "not_a_pan"])
    assert bad_type.exit_code != 0

    # Valid flags + --limit 0 (all) + Chinese type alias
    ok = runner.invoke(
        app,
        ["search", "三体", "--type", "百度,quark", "--sfw", "--strict", "--limit", "0"],
    )
    assert ok.exit_code == 0, ok.stdout
    assert captured["types"] == [PanType.BAIDU, PanType.QUARK]
    assert captured["sfw"] is True
    assert captured["strict"] is True
    assert "5." in ok.stdout

    # Search history logs total len(outcome.resources) even when --limit truncates display
    lim = runner.invoke(app, ["search", "限制词", "--limit", "2"])
    assert lim.exit_code == 0
    with VerifyCache() as cache:
        recent = cache.recent_searches(limit=10)
    rec = next(r for r in recent if r["kw"] == "限制词")
    assert rec["hits"] == 5


def test_search_exports_json_csv_md_and_empty_results(tmp_path, monkeypatch):
    item = _make_resource(
        title="Line1\nLine2 | Pipe",
        pan_type=PanType.QUARK,
        key="quark:abc123",
        url="https://pan.quark.cn/s/abc123",
        surl=None,
        pwd="qwer",
    )

    async def fake_search(kw, **kwargs):
        if kw == "空词":
            return _make_outcome(keyword=kw, resources=[], verify_stats={})
        return _make_outcome(keyword=kw, resources=[item])

    monkeypatch.setattr(cli_search, "run_search", fake_search)

    # Non-empty exports to nested non-existent dirs
    j_path = tmp_path / "nested" / "out.json"
    c_path = tmp_path / "nested" / "out.csv"
    m_path = tmp_path / "nested" / "out.md"
    res = runner.invoke(
        app,
        ["search", "三体", "--json", str(j_path), "--csv", str(c_path), "--md", str(m_path)],
    )
    assert res.exit_code == 0, res.stdout
    data = json.loads(j_path.read_text(encoding="utf-8"))
    assert data["keyword"] == "三体"
    assert data["total"] == 1
    assert data["shown"] == 1
    assert len(data["results"]) == 1

    with c_path.open("r", encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 1
    assert rows[0]["提取码"] == "qwer"

    md_text = m_path.read_text(encoding="utf-8")
    assert "# pansearch: 三体" in md_text
    assert "Line1 Line2 \\| Pipe" in md_text
    assert "`qwer`" in md_text

    # Empty results STILL write valid JSON, CSV (with header, no IndexError!), and Markdown
    ej = tmp_path / "empty" / "out.json"
    ec = tmp_path / "empty" / "out.csv"
    em = tmp_path / "empty" / "out.md"
    eres = runner.invoke(
        app,
        ["search", "空词", "--json", str(ej), "--csv", str(ec), "--md", str(em)],
    )
    assert eres.exit_code == 0, eres.stdout
    edata = json.loads(ej.read_text(encoding="utf-8"))
    assert edata["results"] == []
    assert edata["total"] == 0

    with ec.open("r", encoding="utf-8-sig", newline="") as fh:
        header = next(csv.reader(fh))
    assert tuple(header) == cli_render.CSV_FIELDS

    assert "暂无匹配结果" in em.read_text(encoding="utf-8")


def test_export_csv_neutralizes_formula_injection_prefixes(tmp_path):
    """CLI export_csv 与 Web 导出保持一致，对 = + - @ \\t \\r 前导单元格加单引号中和。"""
    items = [
        _make_resource(
            key="quark:f1",
            pan_type=PanType.QUARK,
            url="https://pan.quark.cn/s/f1",
            surl=None,
            title="=HYPERLINK(\"http://evil\",\"click\")",
            pwd="+1234",
            sources=["-tg:bad"],
            origins=["@SUM(A1:A2)"],
            size="\t10GB",
        ),
        _make_resource(
            key="quark:f2",
            pan_type=PanType.QUARK,
            url="https://pan.quark.cn/s/f2",
            surl=None,
            title="\r=1+1",
            pwd="abcd",
            sources=["tg:normal"],
            origins=["https://t.me/demo/1"],
            size="12.3GB",
        ),
    ]
    out = tmp_path / "safe.csv"
    cli_render.export_csv(out, items)

    with out.open("r", encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 2
    assert rows[0]["标题"] == "'=HYPERLINK(\"http://evil\",\"click\")"
    assert rows[0]["提取码"] == "'+1234"
    assert rows[0]["来源"] == "'-tg:bad"
    assert rows[0]["来源页面"] == "'@SUM(A1:A2)"
    assert rows[0]["大小"] == "'\t10GB"
    # 正常值不受影响；\r 前导也被中和
    assert rows[1]["标题"] == "'\r=1+1"
    assert rows[1]["提取码"] == "abcd"
    assert rows[1]["来源"] == "tg:normal"
    assert rows[1]["来源页面"] == "https://t.me/demo/1"
    assert rows[1]["大小"] == "12.3GB"


def test_search_json_stdout_clean_and_copy(monkeypatch):
    item = _make_resource(
        pan_type=PanType.QUARK,
        key="quark:xyz",
        url="https://pan.quark.cn/s/xyz",
        surl=None,
        pwd="9876",
    )

    async def fake_search(kw, **kwargs):
        return _make_outcome(keyword=kw, resources=[item])

    monkeypatch.setattr(cli_search, "run_search", fake_search)

    # --json - emits clean JSON on stdout with zero Rich noise
    res = runner.invoke(app, ["search", "三体", "--json", "-"])
    assert res.exit_code == 0
    parsed = json.loads(res.stdout)
    assert parsed["keyword"] == "三体"
    assert len(parsed["results"]) == 1
    assert parsed["results"][0]["pwd"] == "9876"

    # --copy 1 copies Resource.copy_text() via clipboard helper
    copied: list[str] = []

    def fake_copy(text: str) -> tuple[bool, str]:
        copied.append(text)
        return True, "pbcopy"

    monkeypatch.setattr(cli_search, "copy_to_clipboard", fake_copy)
    cres = runner.invoke(app, ["search", "三体", "--copy", "1"])
    assert cres.exit_code == 0, cres.stdout
    assert copied == ["https://pan.quark.cn/s/xyz 提取码: 9876"]
    assert "已复制第 1 条" in cres.stdout

    # Out-of-range --copy warns cleanly without crashing
    ores = runner.invoke(app, ["search", "三体", "--copy", "9"])
    assert ores.exit_code == 0
    assert "超出范围" in ores.stdout


def test_build_summary_panel_renders_without_markup_error():
    outcome = _make_outcome(keyword="[/red]test[b]", resources=[_make_resource()])
    panel = cli_render.build_summary(outcome, outcome.resources)
    buf = Console(record=True, width=120)
    buf.print(panel)
    rendered = buf.export_text()
    assert "[/red]test[b]" in rendered
    assert "**未经验证**" not in rendered
    assert "永久死链" in rendered


# ------------------------------------------------------------------ verify (single + batch)
def test_verify_single_and_batch_exit_codes_file_json(tmp_path, monkeypatch):
    status_by_url = {
        "https://pan.baidu.com/s/1alive0001": VerifyResult(
            status=Status.ALIVE,
            method="baidu",
            pwd_verified=True,
            title_hint="三体全集 [4K]",
            size_hint="24.5GB",
        ),
        "https://pan.quark.cn/s/dead000001": VerifyResult(
            status=Status.DEAD,
            method="quark",
            errno=41006,
            note="分享已取消 [/dim]",
        ),
        "https://pan.xunlei.com/s/unsup00001": VerifyResult(
            status=Status.UNSUPPORTED,
            note="迅雷云盘 暂不支持验活",
        ),
    }

    async def fake_verify_all(self, resources, *, budget=0, no_cache=False):
        for res in resources:
            res.verify = status_by_url.get(
                res.url,
                VerifyResult(status=Status.UNKNOWN, method="mock", note="unknown"),
            )

    monkeypatch.setattr(VerifierPool, "verify_all", fake_verify_all)

    # 0 = alive, displays title_hint & size_hint, backward-compat -p/--pwd
    r0 = runner.invoke(app, ["verify", "https://pan.baidu.com/s/1alive0001", "-p", "abcd"])
    assert r0.exit_code == 0, r0.stdout
    assert "三体全集 [4K]" in r0.stdout
    assert "24.5GB" in r0.stdout

    # 3 = dead
    r3 = runner.invoke(app, ["verify", "https://pan.quark.cn/s/dead000001"])
    assert r3.exit_code == 3, r3.stdout

    # 2 = unsupported
    r2 = runner.invoke(app, ["verify", "https://pan.xunlei.com/s/unsup00001"])
    assert r2.exit_code == 2, r2.stdout

    # 1 = unrecognized / empty
    r1 = runner.invoke(app, ["verify", "not-a-valid-pan-link"])
    assert r1.exit_code == 1
    rempty = runner.invoke(app, ["verify"])
    assert rempty.exit_code == 1

    # Batch positional with --json (alive + dead -> exit 3)
    rbatch = runner.invoke(
        app,
        [
            "verify",
            "https://pan.baidu.com/s/1alive0001",
            "https://pan.quark.cn/s/dead000001",
            "--json",
        ],
    )
    assert rbatch.exit_code == 3
    payload = json.loads(rbatch.stdout)
    assert payload["exit_code"] == 3
    assert payload["summary"]["alive"] == 1
    assert payload["summary"]["dead"] == 1
    assert payload["results"][0]["title_hint"] == "三体全集 [4K]"
    assert payload["results"][0]["size_hint"] == "24.5GB"

    # Batch via --file (comments + blank lines + inline pwd)
    url_file = tmp_path / "urls.txt"
    url_file.write_text(
        "# comment line\n\nhttps://pan.baidu.com/s/1alive0001 abcd\nhttps://pan.xunlei.com/s/unsup00001\n",
        encoding="utf-8",
    )
    rfile = runner.invoke(
        app,
        ["verify", "--file", str(url_file)],
        env={"COLUMNS": "160"},
    )
    assert rfile.exit_code == 2, rfile.stdout
    assert "三体全集 [4K]" in rfile.stdout
    assert "24.5GB" in rfile.stdout

    # Batch via stdin --file -
    rstdin = runner.invoke(
        app,
        ["verify", "--file", "-", "--json"],
        input="https://pan.baidu.com/s/1alive0001\n",
    )
    assert rstdin.exit_code == 0, rstdin.stdout
    sp = json.loads(rstdin.stdout)
    assert sp["summary"]["alive"] == 1
    assert sp["exit_code"] == 0


# ------------------------------------------------------------------ doctor
def test_doctor_json_table_and_exit_codes(monkeypatch):
    calls: list[tuple[bool, bool]] = []

    def make_fake(status: str):
        def _fake(live: bool = False, integrity: bool = False):
            calls.append((live, integrity))
            return DoctorReport(
                status=status,  # type: ignore[arg-type]
                checks=[
                    DoctorCheck(
                        name="db.tg_index",
                        status="ok",
                        summary="TG 索引库正常",
                        detail={"exists": True, "size_mb": 12.5, "journal_mode": "wal"},
                    ),
                    DoctorCheck(
                        name="config.sites",
                        status=status,  # type: ignore[arg-type]
                        summary="含特殊字符 [/red] 检查项",
                        detail={"errors": ["bad [/bold] regex"]} if status == "fail" else None,
                    ),
                ],
                checked_at="2026-11-28T12:00:00+00:00",
                duration_ms=12.3,
                summary=f"status={status}",
            )

        return _fake

    monkeypatch.setattr(cli_doctor, "run_doctor", make_fake("ok"))
    r_ok = runner.invoke(app, ["doctor", "--live", "--integrity"])
    assert r_ok.exit_code == 0, r_ok.stdout
    assert "OK" in r_ok.stdout
    assert calls[-1] == (True, True)

    monkeypatch.setattr(cli_doctor, "run_doctor", make_fake("warn"))
    r_warn = runner.invoke(app, ["doctor", "--json"])
    assert r_warn.exit_code == 2
    j_warn = json.loads(r_warn.stdout)
    assert j_warn["status"] == "warn"
    assert j_warn["exit_code"] == 2
    assert len(j_warn["checks"]) == 2

    monkeypatch.setattr(cli_doctor, "run_doctor", make_fake("fail"))
    r_fail = runner.invoke(app, ["doctor"])
    assert r_fail.exit_code == 1, r_fail.stdout
    assert "FAIL" in r_fail.stdout


# ------------------------------------------------------------------ stats / sources / maintain
def test_stats_sources_and_maintain(tmp_path, monkeypatch):
    with VerifyCache() as cache:
        cache.log_search("沙丘 [4K]", 12, 9)
        cache.mark_dead("baidu:1dead", VerifyResult(status=Status.DEAD, method="baidu"))

    r_stats = runner.invoke(app, ["stats"])
    assert r_stats.exit_code == 0, r_stats.stdout
    assert "沙丘 [4K]" in r_stats.stdout
    assert "永久死链记录" in r_stats.stdout

    r_sources = runner.invoke(app, ["sources"])
    assert r_sources.exit_code == 0, r_sources.stdout
    assert "数据源" in r_sources.stdout

    async def fake_maintain(**kwargs):
        return MaintainReport(
            started_at="2026-11-28T10:00:00+00:00",
            finished_at="2026-11-28T10:00:05+00:00",
            elapsed=5.0,
            index={"channels": 10, "pages": 30, "new": 42, "seconds": 3.0},
            verify={"candidates": 5, "alive": 4, "dead": 1, "unsupported": 0, "seconds": 2.0, "expired_after": 0},
            cache={"cached_links": 20, "expired_before": 5},
        )

    monkeypatch.setattr(cli_maintain, "run_maintenance", fake_maintain)
    rep_path = tmp_path / "maint" / "report.json"
    r_maint = runner.invoke(app, ["maintain", "--json", str(rep_path)])
    assert r_maint.exit_code == 0, r_maint.stdout
    assert rep_path.exists()
    assert json.loads(rep_path.read_text(encoding="utf-8"))["elapsed"] == 5.0


# ------------------------------------------------------------------ index commands
def test_index_stats_dead_and_compact():
    # Missing DB handled cleanly by read-only stats
    r_missing = runner.invoke(app, ["index", "stats"])
    assert r_missing.exit_code == 0
    assert "尚未初始化" in r_missing.stdout

    # Populate temp TgIndex
    with TgIndex() as idx:
        idx.upsert([
            TgMessage(
                channel="chan_a",
                msg_id=10,
                posted_at="2026-05-01T00:00:00Z",
                text="三体 4K",
                links=[{"url": "https://pan.quark.cn/s/aaa"}],
            ),
            TgMessage(
                channel="chan_a",
                msg_id=11,
                posted_at="2026-05-02T00:00:00Z",
                text="无链接闲聊正文",
                links=[],
            ),
            TgMessage(
                channel="chan_b",
                msg_id=20,
                posted_at="2026-05-03T00:00:00Z",
                text="沙丘 4K",
                links=[{"url": "https://pan.quark.cn/s/bbb"}],
            ),
        ])
        idx.mark_channel("chan_a", newest=11, oldest=10, status="ok")
        idx.mark_channel("chan_b", newest=20, oldest=20, status="ok")

    r_fast = runner.invoke(app, ["index", "stats", "--fast", "--limit", "1"])
    assert r_fast.exit_code == 0, r_fast.stdout
    assert "MB" in r_fast.stdout
    assert "chan_a" in r_fast.stdout
    assert "已显示前 1 / 共 2 个频道" in r_fast.stdout

    r_summary = runner.invoke(app, ["index", "stats", "--fast", "--summary"])
    assert r_summary.exit_code == 0, r_summary.stdout
    assert "chan_a" not in r_summary.stdout

    # index dead --clear requires --yes in non-TTY
    with VerifyCache() as cache:
        cache.mark_dead("baidu:1dead1", VerifyResult(status=Status.DEAD, method="baidu"))
        cache.mark_dead("quark:dead2", VerifyResult(status=Status.NOT_FOUND, method="quark"))

    r_dead_view = runner.invoke(app, ["index", "dead"])
    assert r_dead_view.exit_code == 0
    assert "2" in r_dead_view.stdout

    r_dead_refused = runner.invoke(app, ["index", "dead", "--clear"])
    assert r_dead_refused.exit_code == 1
    with VerifyCache() as cache:
        assert cache.dead_summary()["total"] == 2

    r_dead_yes = runner.invoke(app, ["index", "dead", "--clear", "--yes"])
    assert r_dead_yes.exit_code == 0
    with VerifyCache() as cache:
        assert cache.dead_summary()["total"] == 0

    # index compact requires --yes in non-TTY
    r_compact_refused = runner.invoke(app, ["index", "compact"])
    assert r_compact_refused.exit_code == 1

    r_compact_yes = runner.invoke(app, ["index", "compact", "--yes"])
    assert r_compact_yes.exit_code == 0
    assert "清空 1 条" in r_compact_yes.stdout


# ------------------------------------------------------------------ sites commands
def test_sites_list_health_route_coverage_and_probe_merge(tmp_path, monkeypatch):
    r_list = runner.invoke(app, ["sites", "list"])
    assert r_list.exit_code == 0

    with SiteHealth() as sh:
        sh.record("broken.example.com", 0, error="HTTP 503 [/red]")
        sh.record("good.example.com", 5)

    r_health = runner.invoke(app, ["sites", "health"])
    assert r_health.exit_code == 0, r_health.stdout
    assert "HTTP 503 [/red]" in r_health.stdout

    r_reset = runner.invoke(app, ["sites", "health", "--reset"])
    assert r_reset.exit_code == 0
    with SiteHealth() as sh:
        assert sh.stats() == []

    r_route = runner.invoke(app, ["sites", "route", "沙丘 4K [HDR]"])
    assert r_route.exit_code == 0, r_route.stdout

    r_cov = runner.invoke(app, ["sites", "coverage"])
    assert r_cov.exit_code == 0, r_cov.stdout
    assert "general" in r_cov.stdout

    # sites probe merges verticals on re-probe and uses derive_site_name()
    cat_path = tmp_path / "sites.yaml"
    save_catalog(
        [
            SiteEntry(
                name="",
                domain="www.demo.com.cn",
                search="https://www.demo.com.cn/?s={q}",
                result_re=r"https://www\.demo\.com\.cn/post/\d+",
                verticals=["movie"],
                verified=True,
            )
        ],
        cat_path,
    )
    monkeypatch.setattr("pansearch.catalog.store.CATALOG_PATH", cat_path)

    async def fake_probe_many(domains, concurrency=6, on_result=None):
        res = [
            ProbeResult(
                domain="www.demo.com.cn",
                ok=True,
                search="https://www.demo.com.cn/?s={q}",
                template="/?s={q}",
                result_re=r"https://www\.demo\.com\.cn/post/\d+",
                real_hits=10,
                noise_hits=0,
                link_yield=8,
            ),
            ProbeResult(
                domain="www.fresh.co.uk",
                ok=True,
                search="https://www.fresh.co.uk/?s={q}",
                template="/?s={q}",
                result_re=r"https://www\.fresh\.co\.uk/item/\d+",
                real_hits=9,
                noise_hits=0,
                link_yield=6,
            ),
        ]
        if on_result:
            for item in res:
                on_result(item)
        return res

    monkeypatch.setattr(cli_sites, "probe_many", fake_probe_many)
    r_probe = runner.invoke(
        app,
        ["sites", "probe", "www.demo.com.cn", "www.fresh.co.uk", "-v", "ebook"],
    )
    assert r_probe.exit_code == 0, r_probe.stdout
    saved = {e.domain: e for e in load_catalog(cat_path)}
    assert saved["www.demo.com.cn"].verticals == ["movie", "ebook"]
    assert saved["www.fresh.co.uk"].name == "fresh"
    assert saved["www.fresh.co.uk"].verticals == ["ebook"]


# ------------------------------------------------------------------ channels commands
def test_channels_stats_and_harvest_validation(tmp_path, monkeypatch):
    r_stats = runner.invoke(app, ["channels", "stats"])
    assert r_stats.exit_code == 0, r_stats.stdout
    assert "频道清单" in r_stats.stdout

    # Invalid --source fails non-zero (does not silently fall back to tgnav)
    r_bad = runner.invoke(app, ["channels", "harvest", "--source", "bogus"])
    assert r_bad.exit_code == 1
    assert "无效的 --source" in r_bad.stdout

    # --source file without --file fails non-zero
    r_no_file = runner.invoke(app, ["channels", "harvest", "--source", "file"])
    assert r_no_file.exit_code == 1

    # Valid --source file passes skip=set(load_channels()) to verify_many
    cand_file = tmp_path / "cands.txt"
    cand_file.write_text("chan_new_1\nchan_existing\n", encoding="utf-8")
    monkeypatch.setattr(cli_channels, "load_channels", lambda: ["chan_existing"])

    captured_skip: dict = {}

    async def fake_verify_many(cands, *, concurrency=24, min_links=1, skip=None, on_hit=None):
        captured_skip["skip"] = skip
        hit = ChannelHit(channel="chan_new_1", links=5, vertical="movie")
        if on_hit:
            on_hit(hit)
        return HarvestResult(checked=1, kept=[hit])

    monkeypatch.setattr(cli_channels, "verify_many", fake_verify_many)
    r_harv = runner.invoke(
        app,
        ["channels", "harvest", "--source", "file", "--file", str(cand_file), "--no-save"],
    )
    assert r_harv.exit_code == 0, r_harv.stdout
    assert captured_skip["skip"] == {"chan_existing"}


# ------------------------------------------------------------------ web helpers
def test_web_browser_url_mapping_and_reload_passthrough(monkeypatch):
    assert cli_search.browser_url("0.0.0.0", 8765) == "http://127.0.0.1:8765"
    assert cli_search.browser_url("::", 8765) == "http://127.0.0.1:8765"
    assert cli_search.browser_url("[::]", 8765) == "http://127.0.0.1:8765"
    assert cli_search.browser_url("127.0.0.1", 9000) == "http://127.0.0.1:9000"
    assert cli_search.browser_url("::1", 8765) == "http://[::1]:8765"

    called: dict = {}

    def fake_serve(host: str = "127.0.0.1", port: int = 8765, reload: bool = False) -> None:
        called["host"] = host
        called["port"] = port
        called["reload"] = reload

    monkeypatch.setattr("pansearch.web.server.serve", fake_serve)
    r_web = runner.invoke(
        app,
        ["web", "--host", "0.0.0.0", "--port", "9123", "--no-browser", "--reload"],
    )
    assert r_web.exit_code == 0, r_web.stdout
    assert called == {"host": "0.0.0.0", "port": 9123, "reload": True}
    assert "http://127.0.0.1:9123" in r_web.stdout
