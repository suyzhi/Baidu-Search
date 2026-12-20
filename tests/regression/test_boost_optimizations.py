"""性能与轻量化优化的专项边界与防回归测试（全离线，不触碰真实 .cache/）。"""

from __future__ import annotations

import copy
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from pansearch.adapters import apisources, btsearch, panagg, pansou
from pansearch.catalog import store as catalog_store
from pansearch.core import config as core_config
from pansearch.core.http import default_ssl_context
from pansearch.core.models import PanType, RawHit, Resource, Status, VerifyResult
from pansearch.index import parser as index_parser, search as index_search
from pansearch.index.store import TgIndex, TgMessage
from pansearch.ops import doctor as doctor_mod, sweep as sweep_mod
from pansearch.parsing import extract as extract_mod, normalize as norm_mod, query as query_mod
from pansearch.parsing.dedupe import build_resources
from pansearch.parsing.t2s import t2s
from pansearch.search import filters as filters_mod, pipeline, score as score_mod
from pansearch.verify.cache import VerifyCache, dead_subset
from pansearch.verify.pool import VerifierPool
from pansearch.web import server as webapp


def _msg(i: int, text: str, *, channel: str = "ch", posted: str | None = None, links: bool = True) -> TgMessage:
    return TgMessage(
        channel=channel,
        msg_id=i,
        posted_at=posted,
        text=text,
        links=[{"url": f"https://pan.quark.cn/s/boost{i:08d}"}] if links else [],
    )


# ------------------------------------------------------------------ 1. 内置 T2S 与 NFKC
def test_builtin_t2s_handles_empty_ascii_simplified_and_phrases():
    assert t2s("") == ""
    assert t2s("C# C++ 4K HDR 2026") == "C# C++ 4K HDR 2026"
    assert t2s("沙丘 4K 蓝光原盘 简体中文") == "沙丘 4K 蓝光原盘 简体中文"
    assert t2s("周傑倫 無損 專輯 4K HDR") == "周杰伦 无损 专辑 4K HDR"
    assert t2s("沙丘預言 機器學習 海賊王 漫畫") == "沙丘预言 机器学习 海贼王 漫画"
    # 短语覆盖单字（乾元不转干元，射覆信中射覆优先于覆信，原著不转原着）
    assert t2s("乾乾淨淨 乾元 乾卦 一目瞭然 不瞭解 原著 射覆信") == "干干净净 乾元 乾卦 一目了然 不了解 原著 射覆信"


def test_builtin_t2s_matches_opencc_if_installed():
    try:
        import opencc_purepy
    except ImportError:
        pytest.skip("opencc_purepy not installed")
    cc = opencc_purepy.OpenCC("t2s")
    samples = [
        "周傑倫 無損 專輯 4K HDR 沙丘預言",
        "乾乾淨淨 乾元 乾卦 一目瞭然 不瞭解 頭髮 發財 皇后 後面 台灣 臺灣",
        "射覆信 覆信 覆命 慰藉着 彷徨 想像 么麼 么麽 一坏 不可貲計",
        *list(cc.dictionary.ts_phrases[0].keys()),
        *list(cc.dictionary.ts_characters[0].keys())[:500],
    ]
    for s in samples:
        assert t2s(s) == cc.convert(s), f"mismatch on {s!r}"


def test_fast_nfkc_matches_unicodedata_for_fullwidth_and_combining():
    import unicodedata

    cases = [
        "資源名稱：沙丘（2024）４Ｋ…",
        "ＡＢＣ　１２３！＃＋",
        "Ａ\u0301 ｅ\u0301",
        "normal ascii 123",
    ]
    for text in cases:
        got = query_mod._fast_nfkc(text)
        assert got == unicodedata.normalize("NFKC", text)


# ------------------------------------------------------------------ 2. SQLite 索引轻量化与大库快路径
def test_new_tgindex_uses_incremental_vacuum_and_no_redundant_index(tmp_path):
    idx = TgIndex(tmp_path / "new.sqlite3")
    try:
        assert idx.conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
        indexes = {
            r[0]
            for r in idx.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='tg_messages'"
            )
        }
        assert "idx_tg_channel" not in indexes
        plan = " ".join(
            str(r[3])
            for r in idx.conn.execute(
                "EXPLAIN QUERY PLAN SELECT channel, msg_id, posted_at, text, links"
                " FROM tg_messages WHERE channel = 'a' AND links != '[]'"
                " ORDER BY msg_id DESC LIMIT 25"
            )
        )
        assert "TEMP B-TREE" not in plan.upper()
        assert "sqlite_autoindex_tg_messages_1" in plan
    finally:
        idx.close()


def test_compact_drops_legacy_redundant_index(tmp_path):
    idx = TgIndex(tmp_path / "legacy.sqlite3")
    try:
        idx.conn.execute("CREATE INDEX idx_tg_channel ON tg_messages(channel, msg_id DESC)")
        idx.conn.commit()
        idx.upsert([_msg(1, "闲聊无链", links=False), _msg(2, "沙丘 4K")])
        rep = idx.compact()
        assert rep["cleared"] == 1
        assert rep["dropped_redundant_index"] is True
        has_idx = idx.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_tg_channel'"
        ).fetchone()
        assert has_idx is None
    finally:
        idx.close()


def test_large_db_rowid_first_forward_scan_returns_newest_and_dedupes_tiers(tmp_path, monkeypatch):
    monkeypatch.setattr(index_search, "SMALL_DB_DOCS", 0)
    monkeypatch.setattr(index_search, "RANK_MAX_CANDIDATES", 0)
    idx = TgIndex(tmp_path / "large.sqlite3")
    try:
        msgs = [
            _msg(i, f"沙丘 电影 第{i}版", posted=f"2026-01-{i:02d}")
            for i in range(1, 16)
        ] + [
            _msg(20, "沙丘 4K HDR 特别版", posted="2025-05-01"),
            _msg(21, "沙丘 4K HDR 典藏版", posted="2026-06-01"),
        ]
        idx.upsert(msgs)
        rows = idx.search("沙丘 4K HDR", limit=5)
        ids = [r["msg_id"] for r in rows]
        # Tier 1（全部词）按 posted_at DESC 在前：21, 20；Tier 2 取最新 3 条：15, 14, 13；绝不重复
        assert ids[:2] == [21, 20]
        assert ids[2:] == [15, 14, 13]
        assert len(set(ids)) == len(ids) == 5
    finally:
        idx.close()


def test_large_db_rowid_first_recovers_from_ghost_rowids(tmp_path, monkeypatch):
    monkeypatch.setattr(index_search, "SMALL_DB_DOCS", 0)
    monkeypatch.setattr(index_search, "RANK_MAX_CANDIDATES", 0)
    monkeypatch.setattr(index_search, "_FWD_ROWID_MAX_DF", 0)  # 强制走 DESC 分批路径
    idx = TgIndex(tmp_path / "ghost.sqlite3")
    try:
        idx.upsert([_msg(i, f"三体 4K 第{i}集", posted=f"2026-01-{i:02d}") for i in range(1, 31)])
        # 制造幽灵 FTS 行：删触发器后删除最新 20 行 tg_messages，tg_fts 仍保留这些 rowid
        idx.conn.execute("DROP TRIGGER tg_messages_ad")
        idx.conn.execute("DELETE FROM tg_messages WHERE msg_id > 10")
        idx.conn.commit()
        rows = idx.search("三体 4K", limit=5)
        assert [r["msg_id"] for r in rows] == [10, 9, 8, 7, 6]
    finally:
        idx.close()


def test_large_db_recheck_and_symbol_queries(tmp_path, monkeypatch):
    monkeypatch.setattr(index_search, "SMALL_DB_DOCS", 0)
    monkeypatch.setattr(index_search, "RANK_MAX_CANDIDATES", 0)
    idx = TgIndex(tmp_path / "sym.sqlite3")
    try:
        idx.upsert([
            _msg(1, "Serum 2 合成器 完整版", posted="2026-01-01"),
            _msg(2, "Serumology 伪匹配", posted="2026-01-02"),
            _msg(3, "C# 入门教程 2026", posted="2026-01-03"),
            _msg(4, "C语言 入门教程", posted="2026-01-04"),
        ])
        assert [r["msg_id"] for r in idx.search("Serum", limit=10)] == [1]
        assert [r["msg_id"] for r in idx.search("C# 教程", limit=10)] == [3]
    finally:
        idx.close()


# ------------------------------------------------------------------ 3. 模型 fast_clone 与查询缓存隔离
def test_fast_clone_matches_deepcopy_and_isolates_mutations():
    orig = Resource(
        key="baidu:1AbCdEfGh",
        pan_type=PanType.BAIDU,
        url="https://pan.baidu.com/s/1AbCdEfGh",
        surl="1AbCdEfGh",
        pwd="1234",
        title="沙丘 4K",
        titles=["沙丘 4K", "Dune 4K"],
        sources=["tg:a", "pansou"],
        kinds=["tg", "pansou"],
        origins=["https://t.me/a/1"],
        queries=["沙丘 4K"],
        shared_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        verify=VerifyResult(status=Status.ALIVE, errno=0, method="baidu", pwd_verified=True, note="ok"),
        score=0.98,
    )
    cloned = orig.fast_clone()
    assert cloned.model_dump() == copy.deepcopy(orig).model_dump()
    cloned.sources.append("mutated")
    cloned.titles.append("mutated")
    cloned.verify.note = "changed"
    assert orig.sources == ["tg:a", "pansou"]
    assert orig.titles == ["沙丘 4K", "Dune 4K"]
    assert orig.verify.note == "ok"


def test_pipeline_clone_outcome_isolates_nested_dicts_and_resources():
    res = build_resources([RawHit(source="tg:a", kind="tg", url="https://pan.quark.cn/s/aaaa00000001", title="沙丘")])[0]
    res.verify = VerifyResult(status=Status.ALIVE, method="quark")
    out = pipeline.SearchOutcome(
        keyword="沙丘",
        resources=[res],
        used_sources=["telegram"],
        source_report={"telegram": {"status": "ok", "hits": 1, "seconds": 0.01}},
        verify_stats={"alive": 1, "by_service": {"quark": {"alive": 1}}},
        timings={"total": 0.05},
    )
    cloned = pipeline._clone_outcome(out)
    cloned.resources[0].title = "MUTATED"
    cloned.source_report["telegram"]["hits"] = 999
    cloned.verify_stats["by_service"]["quark"]["alive"] = 999
    assert out.resources[0].title == "沙丘"
    assert out.source_report["telegram"]["hits"] == 1
    assert out.verify_stats["by_service"]["quark"]["alive"] == 1


# ------------------------------------------------------------------ 4. 缓存失效与防污染
def test_catalog_apis_channels_caches_isolate_mutation_and_invalidate_on_change(tmp_path, monkeypatch):
    cat_file = tmp_path / "sites.yaml"
    cat_file.write_text(
        "sites:\n  - name: demo\n    domain: demo.example\n    verticals: [movie]\n"
        "    search: https://demo.example/?s={q}\n    result_re: https://demo.example/p/\\d+\n    verified: true\n",
        encoding="utf-8",
    )
    first = catalog_store.load_catalog(cat_file)
    first[0].verticals.append("mutated")
    second = catalog_store.load_catalog(cat_file)
    assert second[0].verticals == ["movie"]

    cat_file.write_text(
        "sites:\n  - name: demo2\n    domain: demo2.example\n    verticals: [anime]\n"
        "    search: https://demo2.example/?s={q}\n    result_re: https://demo2.example/p/\\d+\n    verified: true\n",
        encoding="utf-8",
    )
    third = catalog_store.load_catalog(cat_file)
    assert [s.name for s in third] == ["demo2"]

    ch_file = tmp_path / "tg_channels.txt"
    ch_file.write_text("chanA\nchanB\n", encoding="utf-8")
    c1 = index_parser.load_channels(ch_file)
    c1.append("mutated")
    assert index_parser.load_channels(ch_file) == ["chanA", "chanB"]
    ch_file.write_text("chanA\nchanB\nchanC\n", encoding="utf-8")
    assert index_parser.load_channels(ch_file) == ["chanA", "chanB", "chanC"]


def test_dead_subset_and_dead_keys_invalidate_immediately(tmp_path):
    db_path = tmp_path / "verify.sqlite3"
    cache = VerifyCache(db_path)
    try:
        key = "quark:pan.quark.cn/s/dead00000001"
        assert dead_subset([key], db_path) == set()
        assert cache.dead_keys([key]) == set()

        cache.mark_dead(key, VerifyResult(status=Status.DEAD))
        assert dead_subset([key], db_path) == {key}
        assert cache.dead_keys([key]) == {key}

        cache.clear_dead(key)
        assert dead_subset([key], db_path) == set()
        assert cache.dead_keys([key]) == set()
    finally:
        cache.close()


# ------------------------------------------------------------------ 5. 评分与归一化边界等价性
def test_fast_classify_url_clean_baidu_and_uppercase_schemes():
    pan, surl, key, norm = norm_mod.fast_classify_url("https://pan.baidu.com/s/1AbCdEfGh")
    assert (pan, surl, key, norm) == (
        PanType.BAIDU,
        "1AbCdEfGh",
        "baidu:1AbCdEfGh",
        "https://pan.baidu.com/s/1AbCdEfGh",
    )
    # 大写 /S/ 走通用回退路径，build_resources 仍正确提取 surl
    built = build_resources([RawHit(source="t", kind="t", url="https://pan.baidu.com/S/1AbCdEfGh", title="x")])
    assert built[0].surl == "1AbCdEfGh" and built[0].key == "baidu:1AbCdEfGh"


def test_extract_handles_mixed_case_magnet_and_ed2k():
    text = (
        "MaGnEt:?xt=urn:btih:0F0F45F06F13C55DF3384E4253FA6F69E99B73DF "
        "ED2K://|file|demo.mkv|1024|0123456789ABCDEF0123456789ABCDEF|/"
    )
    hits = extract_mod.extract_from_text(text, source="t", kind="tg")
    types = {norm_mod.detect_pan_type(h.url) for h in hits}
    assert types == {PanType.MAGNET, PanType.ED2K}


def test_is_filler_head_slice_respects_uppercase_url():
    assert index_parser._is_filler("HTTPS://pan.quark.cn/s/abc中文尾巴") is True
    assert index_parser._is_filler("沙丘：预言 4K HDR " + "x" * 100 + " https://t.me/demo?pwd=1234") is False


def test_confidently_irrelevant_short_circuit_edge_cases():
    def _res(title, *, titles=None, from_primary=True):
        return Resource(
            key="quark:pan.quark.cn/s/x1",
            pan_type=PanType.QUARK,
            url="https://pan.quark.cn/s/x1",
            title=title,
            titles=titles if titles is not None else ([title] if title else []),
            from_primary=from_primary,
        )

    assert score_mod.confidently_irrelevant(_res(""), "沙丘 4K") is False
    assert score_mod.confidently_irrelevant(_res("文件"), "文件 教程") is False
    assert score_mod.confidently_irrelevant(_res("4K HDR"), "沙丘 4K") is False
    assert score_mod.confidently_irrelevant(_res("完全无关的电影"), "沙丘 4K") is True
    assert score_mod.confidently_irrelevant(_res("沙丘 4K 蓝光"), "沙丘 4K") is False
    assert score_mod.confidently_irrelevant(_res("Dune Part Two 2024", from_primary=True), "沙丘 2") is False
    assert score_mod.confidently_irrelevant(_res("Dune Part Two 2024", from_primary=False), "沙丘 2") is True
    assert score_mod.confidently_irrelevant(_res("任意电影"), "4K") is False


def test_alias_index_rebuilds_on_reload_and_custom_map():
    got_custom = filters_mod.alias_queries("测试俗称", aliases={"测试俗称": ["real target"]})
    assert got_custom == ["real target"]
    core_config.reload_config()
    assert filters_mod.alias_queries("大气合成器") == ["omnisphere"]


# ------------------------------------------------------------------ 6. Web GZip 与流式不缓冲 + 共享 SSL
def test_web_gzip_compresses_static_and_bypasses_ndjson_stream(monkeypatch):
    async def fake_search(kw, **kwargs):
        return pipeline.SearchOutcome(keyword=kw, resources=[])

    monkeypatch.setattr(webapp, "run_search", fake_search)
    monkeypatch.setattr(webapp, "shared_cache", lambda: None)
    with TestClient(webapp.app) as client:
        js_resp = client.get("/static/app.js", headers={"Accept-Encoding": "gzip"})
        assert js_resp.status_code == 200
        assert js_resp.headers.get("content-encoding") == "gzip"
        assert "max-age=" in (js_resp.headers.get("cache-control") or "")

        stream_resp = client.get(
            "/api/search/stream",
            params={"kw": "沙丘"},
            headers={"Accept-Encoding": "gzip"},
        )
        assert stream_resp.status_code == 200
        assert stream_resp.headers.get("content-encoding") is None
        lines = [line for line in stream_resp.text.splitlines() if line.strip()]
        assert len(lines) >= 2


def test_default_ssl_context_returns_singleton():
    assert default_ssl_context() is default_ssl_context()
    assert default_ssl_context(http2=True) is not default_ssl_context(http2=False)


# ------------------------------------------------------------------ 7. CLI 懒加载轻量化守卫
def test_cli_import_does_not_eagerly_load_heavy_modules():
    repo_root = Path(__file__).resolve().parents[2]
    env = dict(os.environ)
    env["PYTHONPATH"] = f"{repo_root / 'src'}:{repo_root}"
    code = (
        "import json, sys, pansearch.cli; "
        "heavy = ['httpx', 'pydantic', 'yaml', 'opencc_purepy', 'fastapi', 'uvicorn', "
        "'pansearch.search.pipeline', 'pansearch.adapters', 'pansearch.ops.doctor', "
        "'pansearch.verify.services', 'pansearch.index.store']; "
        "print(json.dumps([m for m in heavy if m in sys.modules]))"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, check=True)
    assert proc.stdout.strip() == "[]"


# ------------------------------------------------------------------ 8. 深度复核发现的边界与防回归测试
def test_phrase_present_handles_whitespace_and_tabs():
    assert pipeline._phrase_present("hello world", "   ") is False
    assert pipeline._phrase_present("三·体 4K", " 三体 ") is True
    assert pipeline._phrase_present("hello - world", "hello\tworld") is True


def test_excerpt_handles_fullwidth_spaces_and_skewed_invisible_or_ellipsis_runs():
    assert extract_mod.excerpt("三体\u3000\u3000全集", "三体", width=90) == "三体 全集"
    adv_invis = "前缀" * 15 + "\u200b" * 200 + "沙丘預言 4K 蓝光" + "尾巴" * 30
    assert "沙丘預言" in extract_mod.excerpt(adv_invis, "沙丘预言", width=60)
    adv_lead_invis = "\u200b" * 200 + "沙丘預言 4K 蓝光" + "尾巴" * 30
    assert "沙丘預言" in extract_mod.excerpt(adv_lead_invis, "沙丘预言", width=60)
    adv_ellip = "…" * 80 + "沙丘預言 4K 蓝光" + "尾巴" * 30
    assert "沙丘預言" in extract_mod.excerpt(adv_ellip, "沙丘预言", width=60)
    adv_mixed = "前导文字" * 20 + "PS教程完全版" + "后缀文字" * 20
    assert "PS教程" in extract_mod.excerpt(adv_mixed, "ps教程", width=40)


def test_confidently_irrelevant_multititle_does_not_rescue_via_modifier_substring():
    for kw, mod_title in (
        ("文字", "中文字幕"),
        ("导演", "导演剪辑版"),
        ("阿里", "阿里云盘"),
        ("清版", "高清版"),
    ):
        res = Resource(
            key="quark:pan.quark.cn/s/mod01",
            pan_type=PanType.QUARK,
            url="https://pan.quark.cn/s/mod01",
            title=mod_title,
            titles=[mod_title, "完全无关的电影"],
        )
        assert score_mod.confidently_irrelevant(res, kw) is True


def test_unicode_dingbat_digits_still_stripped_in_work_title_and_clean_headline():
    assert score_mod._normalize_work_title("❶沙丘 4K") == "沙丘 4k"
    assert score_mod._normalize_work_title("➁三体 4K") == "三体 4k"
    assert query_mod.clean_headline("❶沙丘 4K") == "沙丘 4K"


def test_alias_index_immune_to_dict_id_reuse():
    filters_mod._ALIAS_INDEX_CACHE = None

    def _run(target: str) -> tuple[str, ...]:
        d = {"临时别名": [target]}
        return filters_mod._get_alias_index(d, cacheable=True)["临时别名"][0][1]

    assert _run("first_target") == ("first_target",)
    assert _run("second_target") == ("second_target",)


def test_verify_cache_get_many_returns_both_none_and_empty_pwd(tmp_path):
    cache = VerifyCache(tmp_path / "v.sqlite3")
    try:
        cache.put("1abc", VerifyResult(status=Status.ALIVE, method="baidu"), pwd=None)
        got = cache.get_many([("1abc", None), ("1abc", "")])
        assert ("1abc", None) in got
        assert ("1abc", "") in got
        assert got[("1abc", "")].status is Status.ALIVE
    finally:
        cache.close()


def test_fast_clone_preserves_exclude_unset():
    vr = VerifyResult(status=Status.ALIVE)
    assert vr.fast_clone().model_dump(exclude_unset=True) == vr.model_dump(exclude_unset=True)
    res = Resource(key="quark:pan.quark.cn/s/abc", pan_type=PanType.QUARK, url="https://pan.quark.cn/s/abc")
    assert res.fast_clone().model_dump(exclude_unset=True) == res.model_dump(exclude_unset=True)


def test_parser_is_filler_and_strip_urls_handle_ampersand_and_ed2k():
    assert index_parser._is_filler("名称：沙丘：预言（2024）4K DV&HDR S01全 内封简繁 " + "描述" * 30) is False
    assert index_parser._is_filler("ed2k://|file|a.mkv|1|0123456789ABCDEF0123456789ABCDEF|/") is True
    stripped = index_parser._strip_embedded_urls(
        "沙丘 4K ed2k://|file|a.mkv|1|0123456789ABCDEF0123456789ABCDEF|/", already_flat=True
    )
    assert "ed2k://" not in stripped and "沙丘" in stripped


def test_large_db_streaming_fts_handles_stale_vocab_empty_links_and_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(index_search, "SMALL_DB_DOCS", 0)
    monkeypatch.setattr(index_search, "RANK_MAX_CANDIDATES", 0)
    monkeypatch.setattr(index_search, "_FWD_ROWID_MAX_DF", 0)
    idx = TgIndex(tmp_path / "stream.sqlite3")
    try:
        # 20 条有链接 + 25 条在 FTS 中但无链接（links='[]'），流式游标须自动跳过全部无链接行找满 10 条
        msgs = [
            _msg(i, f"星际穿越 4K 第{i}版", posted=f"2026-01-{i:02d}", links=True)
            for i in range(1, 21)
        ] + [
            _msg(20 + i, f"星际穿越 4K 闲聊{i}", posted=f"2026-02-{i:02d}", links=False)
            for i in range(1, 26)
        ]
        idx.upsert(msgs)
        rows = idx.search("星际穿越 4K", limit=10)
        assert [r["msg_id"] for r in rows] == list(range(20, 10, -1))
    finally:
        idx.close()

    # 检验 recheck 预算耗尽时流式路径立即中止
    monkeypatch.setattr(index_search, "RECHECK_BUDGET_SECONDS", 0.0)
    idx2 = TgIndex(tmp_path / "budget.sqlite3")
    try:
        idx2.upsert([_msg(i, f"Serum 合成器 第{i}版", posted=f"2026-01-{i:02d}") for i in range(1, 30)])
        rows = idx2.search("Serum", limit=20)
        assert len(rows) <= 1
    finally:
        idx2.close()


def test_web_static_revalidates_etag_and_does_not_cache_404(monkeypatch):
    monkeypatch.setattr(webapp, "shared_cache", lambda: None)
    with TestClient(webapp.app) as client:
        resp = client.get("/static/app.js", headers={"Accept-Encoding": "gzip"})
        assert resp.status_code == 200
        assert resp.headers.get("cache-control") == "public, max-age=0, must-revalidate"
        etag = resp.headers.get("etag")
        assert etag
        resp304 = client.get("/static/app.js", headers={"If-None-Match": etag})
        assert resp304.status_code == 304
        resp404 = client.get("/static/does_not_exist_12345.js")
        assert resp404.status_code == 404
        assert resp404.headers.get("cache-control") is None


def test_load_apis_isolates_nested_mutations_and_save_catalog_invalidates(tmp_path, monkeypatch):
    api_yaml = tmp_path / "apis.yaml"
    api_yaml.write_text(
        "apis:\n  - name: demo\n    enabled: true\n    headers:\n      X-Test: one\n    verticals: [book]\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(apisources, "CONFIG_DIR", tmp_path)
    a1 = apisources.load_apis()
    a1[0]["headers"]["X-Test"] = "mutated"
    a1[0]["verticals"].append("mutated")
    a2 = apisources.load_apis()
    assert a2[0]["headers"]["X-Test"] == "one"
    assert a2[0]["verticals"] == ["book"]

    cat_file = tmp_path / "sites.yaml"
    entry1 = catalog_store.SiteEntry(
        name="a", domain="a.example", search="https://a.example/?q={q}",
        result_re=r"https://a\.example/p/\d+", verticals=["movie"], verified=True,
    )
    catalog_store.save_catalog([entry1], cat_file)
    assert [e.name for e in catalog_store.load_catalog(cat_file)] == ["a"]
    entry2 = catalog_store.SiteEntry(
        name="b", domain="b.example", search="https://b.example/?q={q}",
        result_re=r"https://b\.example/p/\d+", verticals=["movie"], verified=True,
    )
    catalog_store.save_catalog([entry2], cat_file)
    assert [e.name for e in catalog_store.load_catalog(cat_file)] == ["b"]


# ------------------------------------------------------------------ 9. VerifierPool 批量缓存、覆写与可变对象隔离
async def test_verify_all_zero_cache_hits_does_not_fallback_to_per_item_get(tmp_path, monkeypatch):
    cache = VerifyCache(tmp_path / "empty.sqlite3")
    pool = VerifierPool(cache=cache)
    get_calls = 0
    get_many_calls = 0
    orig_get = cache.get
    orig_get_many = cache.get_many

    def spy_get(*args, **kwargs):
        nonlocal get_calls
        get_calls += 1
        return orig_get(*args, **kwargs)

    def spy_get_many(*args, **kwargs):
        nonlocal get_many_calls
        get_many_calls += 1
        return orig_get_many(*args, **kwargs)

    async def fake_verify(res, *, use_cache=True):
        res.verify = VerifyResult(status=Status.ALIVE, method="stub")
        return res.verify

    monkeypatch.setattr(cache, "get", spy_get)
    monkeypatch.setattr(cache, "get_many", spy_get_many)
    monkeypatch.setattr(pool, "verify", fake_verify)

    r1 = Resource(key="quark:pan.quark.cn/s/miss0001", pan_type=PanType.QUARK, url="https://pan.quark.cn/s/miss0001")
    r2 = Resource(key="baidu:1Miss0002", pan_type=PanType.BAIDU, url="https://pan.baidu.com/s/1Miss0002", surl="1Miss0002")
    try:
        await pool.verify_all([r1, r2])
        assert get_many_calls == 1
        assert get_calls == 0
        assert r1.verify and r1.verify.status is Status.ALIVE
        assert r2.verify and r2.verify.status is Status.ALIVE
    finally:
        cache.close()


async def test_verify_all_and_prefetch_respect_overridden_or_monkeypatched_cached_result(tmp_path, monkeypatch):
    cache = VerifyCache(tmp_path / "override.sqlite3")
    cache.put("quark:pan.quark.cn/s/hit0001", VerifyResult(status=Status.ALIVE, method="quark", note="from_db"))
    get_many_calls = 0
    orig_get_many = cache.get_many

    def spy_get_many(*args, **kwargs):
        nonlocal get_many_calls
        get_many_calls += 1
        return orig_get_many(*args, **kwargs)

    monkeypatch.setattr(cache, "get_many", spy_get_many)

    def _res():
        return Resource(key="quark:pan.quark.cn/s/hit0001", pan_type=PanType.QUARK, url="https://pan.quark.cn/s/hit0001")

    try:
        # 1. 实例级 monkeypatch
        pool1 = VerifierPool(cache=cache)
        inst_calls = 0

        def inst_cached(res):
            nonlocal inst_calls
            inst_calls += 1
            return VerifyResult(status=Status.NEED_PWD, method="cache:custom_inst", note="inst")

        monkeypatch.setattr(pool1, "cached_result", inst_cached)
        r1 = _res()
        await pool1.verify_all([r1])
        assert inst_calls == 1
        assert get_many_calls == 0
        assert r1.verify and r1.verify.note == "inst"

        # 2. 子类覆写
        sub_calls = 0

        class SubPool(VerifierPool):
            def cached_result(self, res):
                nonlocal sub_calls
                sub_calls += 1
                return VerifyResult(status=Status.NEED_PWD, method="cache:custom_sub", note="sub")

        pool2 = SubPool(cache=cache)
        r2 = _res()
        await pool2.verify_all([r2])
        assert sub_calls == 1
        assert get_many_calls == 0
        assert r2.verify and r2.verify.note == "sub"

        # 3. 类级 monkeypatch（VerifierPool.cached_result 本身被替换）
        cls_calls = 0

        def cls_cached(self, res):
            nonlocal cls_calls
            cls_calls += 1
            return VerifyResult(status=Status.NEED_PWD, method="cache:custom_cls", note="cls")

        monkeypatch.setattr(VerifierPool, "cached_result", cls_cached)
        pool3 = VerifierPool(cache=cache)
        r3 = _res()
        assert pool3.prefetch([r3]) == 0
        assert cls_calls == 1
        assert get_many_calls == 0
        await pool3.verify_all([r3])
        assert cls_calls == 2
        assert get_many_calls == 0
        assert r3.verify and r3.verify.note == "cls"
    finally:
        cache.close()


async def test_verify_cache_get_many_and_verify_all_isolate_verify_result_instances(tmp_path, monkeypatch):
    cache = VerifyCache(tmp_path / "iso.sqlite3")
    try:
        cache.put("1iso", VerifyResult(status=Status.ALIVE, method="baidu", note="orig"), pwd=None)
        got = cache.get_many([("1iso", None), ("1iso", "")])
        assert got[("1iso", None)] is not got[("1iso", "")]
        got[("1iso", None)].note = "mutated"
        assert got[("1iso", "")].note == "orig"

        # verify_all 命中同一缓存键的多条 Resource 必须拥有独立 VerifyResult 实例
        pool = VerifierPool(cache=cache)
        a = Resource(key="baidu:1iso", pan_type=PanType.BAIDU, url="https://pan.baidu.com/s/1iso", surl="1iso")
        b = Resource(key="baidu:1iso", pan_type=PanType.BAIDU, url="https://pan.baidu.com/s/1iso", surl="1iso")
        await pool.verify_all([a, b])
        assert a.verify is not None and b.verify is not None
        assert a.verify is not b.verify
        a.verify.note = "changed_a"
        assert b.verify.note == "orig"

        # verify_all 复用同一 early prefetch 任务的多条 Resource 也必须拥有独立 VerifyResult 实例
        pool2 = VerifierPool(cache=cache)

        async def fake_verify(res, *, use_cache=True):
            res.verify = VerifyResult(status=Status.ALIVE, method="stub", note="early_orig")
            return res.verify

        monkeypatch.setattr(pool2, "verify", fake_verify)
        c1 = Resource(key="quark:pan.quark.cn/s/early001", pan_type=PanType.QUARK, url="https://pan.quark.cn/s/early001")
        c2 = Resource(key="quark:pan.quark.cn/s/early001", pan_type=PanType.QUARK, url="https://pan.quark.cn/s/early001")
        assert pool2.prefetch([c1]) == 1
        await pool2.verify_all([c1, c2])
        assert c1.verify is not None and c2.verify is not None
        assert c1.verify is not c2.verify
        c1.verify.note = "changed_c1"
        assert c2.verify.note == "early_orig"
    finally:
        cache.close()


# ------------------------------------------------------------------ 10. parser 空白折叠、内嵌链接剥离与摘要偏移映射
def test_rows_to_hits_collapses_unicode_whitespace_and_strips_ed2k_and_mixed_case_links():
    # 非 ASCII 空白与 \v/\f 完整折叠
    row_ws = {
        "channel": "ch",
        "msg_id": 1,
        "text": "三体\u3000\u3000全集\xa04K\v\fhttps://pan.quark.cn/s/ws000001",
        "links": [{"url": "https://pan.quark.cn/s/ws000001"}],
    }
    hits_ws = index_parser.rows_to_hits([row_ws], "三体")
    assert len(hits_ws) == 1
    assert hits_ws[0].title == "三体 全集 4K"

    # 单链前文含 ed2k:// 与大写 ED2K:// / HTTPS:// / MAGNET:? 均须剥离
    for embedded in (
        "ed2k://|file|demo.mkv|1024|0123456789ABCDEF0123456789ABCDEF|/",
        "ED2K://|file|demo.mkv|1024|0123456789ABCDEF0123456789ABCDEF|/",
        "HTTPS://example.com/poster.jpg",
        "MAGNET:?xt=urn:btih:0F0F45F06F13C55DF3384E4253FA6F69E99B73DF",
    ):
        row = {
            "channel": "ch",
            "msg_id": 2,
            "text": f"沙丘 4K 蓝光 {embedded} 夸克网盘：https://pan.quark.cn/s/s0000002",
            "links": [{"url": "https://pan.quark.cn/s/s0000002"}],
        }
        hits = index_parser.rows_to_hits([row], "沙丘")
        assert len(hits) == 1
        title = hits[0].title or ""
        assert "ed2k://" not in title.lower()
        assert "https://" not in title.lower()
        assert "magnet:?" not in title.lower()
        assert not title.endswith("夸克网盘")
        assert "沙丘" in title

    # 多链路径与 local_title 对大写/残缺内嵌链接与尾标签保持一致
    multi_text = (
        "片A 4K ED2K://|file|bad|1|short|/ 夸克网盘：https://pan.quark.cn/s/m0000001 "
        "片B 4K HTTPS://example.com/p.jpg 百度网盘：https://pan.baidu.com/s/1m000002"
    )
    row_multi = {
        "channel": "ch",
        "msg_id": 3,
        "text": multi_text,
        "links": [
            {"url": "https://pan.quark.cn/s/m0000001"},
            {"url": "https://pan.baidu.com/s/1m000002"},
        ],
    }
    hits_multi = index_parser.rows_to_hits([row_multi], "片B")
    assert len(hits_multi) == 2
    for h in hits_multi:
        t = h.title or ""
        assert "ed2k://" not in t.lower()
        assert "https://" not in t.lower()
        assert not t.endswith(("夸克网盘", "百度网盘"))
    lt = index_parser.local_title(multi_text, "https://pan.baidu.com/s/1m000002", "片B")
    assert lt is not None and "https://" not in lt.lower() and "片B" in lt


def test_fast_excerpt_maps_norm_offsets_for_invisible_nfkc_and_canceling_shifts():
    # 1. 前导与中段不可见字符
    lead_invis = "\u200b" * 350 + "沙丘預言 4K 蓝光" + "尾巴" * 30
    assert "沙丘預言" in index_parser._fast_excerpt(lead_invis, ("沙丘预言",), width=300)
    mid_invis = "前缀" * 15 + "\u200b" * 300 + "沙丘預言 4K 蓝光" + "尾巴" * 30
    assert "沙丘預言" in index_parser._fast_excerpt(mid_invis, ("沙丘预言",), width=300)

    # 2. NFKC 膨胀（… -> ...）
    ellip_300 = "…" * 180 + "沙丘預言 4K 蓝光" + "尾巴" * 100
    assert "沙丘預言" in index_parser._fast_excerpt(ellip_300, ("沙丘预言",), width=300)
    ellip_60 = "…" * 50 + "沙丘預言 4K 蓝光" + "尾巴" * 100
    assert "沙丘預言" in index_parser._fast_excerpt(ellip_60, ("沙丘预言",), width=60)

    # 3. 组合音标收缩（e\u0301 -> é）
    comb = "e\u0301" * 160 + "沙丘預言 4K" + "尾巴" * 100
    assert "沙丘預言" in index_parser._fast_excerpt(comb, ("沙丘预言",), width=120)

    # 4. 前膨胀 + 后删减抵消总长度（len(norm_flat) == len(flat) 但偏移错位 200 字）
    canceling = "…" * 100 + "沙丘預言 4K" + "\u200b" * 200 + "尾巴" * 100
    assert len(query_mod.normalize_text(canceling)) == len(canceling)
    assert "沙丘預言" in index_parser._fast_excerpt(canceling, ("沙丘预言",), width=120)
    assert "沙丘預言" in extract_mod.excerpt(canceling, "沙丘预言", width=120)

    # 5. 全角 ASCII 与混合大小写中英词
    fullwidth = "前" * 200 + "…" * 50 + "ＰＳ教程" + "尾" * 200
    assert "ＰＳ" in index_parser._fast_excerpt(fullwidth, ("ps",), width=300)
    mixed = "前" * 200 + "PS教程完全版" + "尾" * 200
    assert "PS教程" in index_parser._fast_excerpt(mixed, ("ps教程",), width=120)


# ------------------------------------------------------------------ 11. LRU 缓存边界、Doctor SSL 复用与适配器热路径
def test_query_and_score_lru_caches_are_not_double_wrapped_and_bounded():
    assert hasattr(query_mod.has_informative_subject, "cache_info")
    assert not hasattr(query_mod.has_informative_subject.__wrapped__, "cache_info")

    for mod in (query_mod, score_mod):
        for name, obj in vars(mod).items():
            if callable(obj) and hasattr(obj, "cache_info"):
                info = obj.cache_info()
                assert info.maxsize is not None and info.maxsize <= 8192, f"{mod.__name__}.{name} maxsize={info.maxsize}"
                wrapped = getattr(obj, "__wrapped__", None)
                assert not hasattr(wrapped, "cache_info"), f"{mod.__name__}.{name} has stacked lru_cache"


def test_doctor_live_probes_reuse_shared_ssl_context_and_adapter_caches(monkeypatch):
    seen_verifies = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "/api/search" in str(request.url):
            return httpx.Response(200, json={"data": []})
        if "searx" in str(request.url):
            return httpx.Response(200, json={"results": []})
        return httpx.Response(200, text="ok")

    transport = httpx.MockTransport(handler)
    real_client = httpx.Client

    def fake_client(*args, **kwargs):
        seen_verifies.append(kwargs.get("verify"))
        kwargs["transport"] = transport
        return real_client(*args, **kwargs)

    monkeypatch.setattr(doctor_mod.httpx, "Client", fake_client)
    expected_ctx = default_ssl_context(http2=False)
    assert doctor_mod._probe_live_pansou("http://127.0.0.1:8888", 1.0).status == "ok"
    assert doctor_mod._probe_live_searxng("http://127.0.0.1:8889/searx?q={q}", 1.0).status == "ok"
    assert doctor_mod._probe_live_telegram(1.0).status == "ok"
    assert len(seen_verifies) == 3
    assert all(v is expected_ctx for v in seen_verifies)

    # 适配器动态正则缓存与坏正则防御
    pat = r"https://example\.com/d/\d+"
    assert btsearch._compile_detail_re(pat) is btsearch._compile_detail_re(pat)
    assert btsearch._compile_detail_re("[invalid") is None
    assert btsearch.BtSearchAdapter._detail_pages("https://example.com/d/1", "[invalid") == []
    assert apisources._compile_html_link_re(pat) is apisources._compile_html_link_re(pat)
    assert apisources._compile_html_link_re("[invalid") is None
    assert apisources._html_items("<a href='/x'>t</a>", {"link_re": "[invalid"}) == []

    # fast_construct 产出的 RawHit 与标准构造等价并支持 model_copy
    adapter = pansou.PansouAdapter()
    parsed = adapter._parse(
        {"data": {"merged_by_type": {"quark": [{"url": "https://pan.quark.cn/s/abcd1234", "note": "沙丘 4K", "source": "plugin:x"}]}}},
        "沙丘",
    )
    assert len(parsed) == 1
    assert parsed[0].model_copy(update={"pwd": "1234"}).pwd == "1234"


# ------------------------------------------------------------------ 12. 复审深度边界修复验证
async def test_verify_pool_and_sweep_respect_cache_subclass_get_and_class_monkeypatch(tmp_path, monkeypatch):
    class CustomCache(VerifyCache):
        def __init__(self, path):
            super().__init__(path)
            self.get_calls = 0
            self.is_dead_calls = 0

        def get(self, surl, pwd=None):
            self.get_calls += 1
            return VerifyResult(status=Status.NEED_PWD, method="cache:sub_get", note="from_sub")

        def is_dead(self, key):
            self.is_dead_calls += 1
            return key.endswith("deadsub")

    cache = CustomCache(tmp_path / "sub.sqlite3")
    pool = VerifierPool(cache=cache)
    r = Resource(key="quark:pan.quark.cn/s/sub00001", pan_type=PanType.QUARK, url="https://pan.quark.cn/s/sub00001")
    try:
        assert pool.prefetch([r]) == 0
        assert cache.get_calls == 1
        await pool.verify_all([r])
        assert cache.get_calls == 2
        assert r.verify is not None and r.verify.note == "from_sub"

        # peek 须返回克隆副本，避免外部修改污染 early task.result()
        pool2 = VerifierPool(cache=VerifyCache(tmp_path / "peek.sqlite3"))
        try:
            async def fake_verify(res, *, use_cache=True):
                res.verify = VerifyResult(status=Status.ALIVE, method="stub", note="orig")
                return res.verify

            monkeypatch.setattr(pool2, "verify", fake_verify)
            r_early = Resource(key="quark:pan.quark.cn/s/peek0001", pan_type=PanType.QUARK, url="https://pan.quark.cn/s/peek0001")
            assert pool2.prefetch([r_early]) == 1
            await pool2._early[pool2._early_key(r_early)]
            peeked = pool2.peek(r_early)
            assert peeked is not None
            peeked.note = "mutated_peek"
            await pool2.verify_all([r_early])
            assert r_early.verify is not None and r_early.verify.note == "orig"
        finally:
            pool2.cache.close()

        # Resource.fast_clone 对非 VerifyResult mock verify 对象不得抛 AttributeError
        class FakeVerify:
            status = Status.ALIVE
            pwd_verified = False

        r_mock = Resource.model_construct(
            key="quark:pan.quark.cn/s/mock0001",
            pan_type=PanType.QUARK,
            url="https://pan.quark.cn/s/mock0001",
            verify=FakeVerify(),
        )
        cloned_mock = r_mock.fast_clone()
        assert isinstance(cloned_mock.verify, FakeVerify)

        # sweep_candidates 与 _recent_high_yield_tg_candidates 须同时尊重 VerifyCache 子类覆写与类级 monkeypatch
        idx = TgIndex(tmp_path / "sw.sqlite3")
        try:
            idx.upsert([
                TgMessage(
                    channel="ch",
                    msg_id=1,
                    posted_at="2026-01-01",
                    text="沙丘 4K https://pan.quark.cn/s/deadsub https://pan.quark.cn/s/alive001",
                    links=[
                        {"url": "https://pan.quark.cn/s/deadsub"},
                        {"url": "https://pan.quark.cn/s/alive001"},
                    ],
                )
            ])
            picked_sub = sweep_mod.sweep_candidates(pool, ["沙丘"], limit=5, index=idx)
            assert picked_sub == []
            assert cache.is_dead_calls >= 1

            plain_cache = VerifyCache(tmp_path / "sw_plain.sqlite3")
            try:
                cls_calls = 0

                def cls_cached(self, res):
                    nonlocal cls_calls
                    cls_calls += 1
                    return VerifyResult(status=Status.ALIVE, method="cache:cls")

                monkeypatch.setattr(VerifierPool, "cached_result", cls_cached)
                plain_pool = VerifierPool(cache=plain_cache)
                assert sweep_mod.sweep_candidates(plain_pool, ["沙丘"], limit=5, index=idx) == []
                assert sweep_mod._recent_high_yield_tg_candidates(plain_pool, limit=5, index=idx) == []
                assert cls_calls >= 2
            finally:
                plain_cache.close()
        finally:
            idx.close()
    finally:
        cache.close()


def test_excerpt_and_fast_excerpt_unicode_case_expansion_head_shortcut_and_cache_hygiene():
    # 1. 土耳其大写 İ (.lower() 膨胀为 2 字符) 不得导致偏移错位丢失目标词
    flat_i = "İ" * 200 + " target " + "x" * 200
    assert "target" in extract_mod.excerpt(flat_i, "target", width=60)
    assert "target" in index_parser._fast_excerpt(flat_i, ("target",), width=60)

    # 2. 等长抵消偏移且含重复词时，map_norm_offset 必须命中首处而非误落到后处
    dup_cancel = "㈱目标目标\u200b\u200b" + "尾" * 200
    nf = query_mod.normalize_text(dup_cancel)
    assert len(nf) == len(dup_cancel)
    assert extract_mod.map_norm_offset(dup_cancel, nf, nf.find("目标"), "目标") == 1

    # 3. 组合字符 / 连字跨越 found + len(norm_term) 边界且总长相等
    lig_boundary = "a" * 50 + "ﬁ" + "\u200b" + "b" * 50
    nf_lig = query_mod.normalize_text(lig_boundary)
    assert len(nf_lig) == len(lig_boundary)
    assert extract_mod.map_norm_offset(lig_boundary, nf_lig, nf_lig.find("af"), "af") == 49
    lig_word = "a" * 50 + "ﬁle" + "\u200b" + "b" * 50
    assert "ﬁle" in extract_mod.excerpt(lig_word, "file", width=20)

    # 4. _fast_excerpt 首部 2 字快判不得误截后段「沙丘預言」，同时保留「沙丘：预言」首部展示
    comp = "沙丘 (2021) 4K 蓝光原盘 " + "其他无关电影合集" * 50 + " 沙丘預言 全集"
    assert "沙丘預言" in index_parser._fast_excerpt(comp, ("沙丘预言",), width=300)
    head_punct = "沙丘：预言 4K 蓝光原盘 " + "详细介绍" * 100
    assert index_parser._fast_excerpt(head_punct, ("沙丘预言",), width=300).startswith("沙丘：预言")

    # 5. 极小 width (0..5) 不得产出非法前导空格或崩溃
    assert index_parser._fast_excerpt("前缀" * 20 + "目标词" + "后缀" * 20, ("目标词",), width=0) == ""
    assert extract_mod.excerpt("前缀" * 20 + "目标词" + "后缀" * 20, "目标词", width=0) == ""
    for w in (1, 2, 3, 5):
        out = index_parser._fast_excerpt("前缀" * 20 + "目标词" + "后缀" * 20, ("目标词",), width=w)
        assert not out.startswith(" "), f"width={w} produced leading space: {out!r}"

    # 6. 超过 512 字的长正文摘要不得污染 normalize_text / _t2s 全局 LRU 缓存
    query_mod.normalize_text.cache_clear()
    query_mod._t2s.cache_clear()
    huge = "前導說明" * 180 + " 沙丘預言 全集 " + "後綴說明" * 80
    assert "沙丘預言" in index_parser._fast_excerpt(huge, ("沙丘预言",), width=120)
    assert "沙丘預言" in extract_mod.excerpt(huge, "沙丘预言", width=120)
    assert query_mod.normalize_text.cache_info().currsize == 0
    assert query_mod._t2s.cache_info().currsize == 0


def test_rows_to_hits_scheme_mismatch_and_uppercase_multilink_isolation():
    # http:// 原文 + https:// 归一化链接 / 大写 HTTPS:// 不得在标题尾部残留裸协议
    for text in (
        "沙丘 4K http://pan.quark.cn/s/abc12345",
        "沙丘 4K HTTPS://pan.quark.cn/s/abc12345",
    ):
        row = {
            "channel": "ch",
            "msg_id": 10,
            "text": text,
            "links": [{"url": "https://pan.quark.cn/s/abc12345"}],
        }
        hits = index_parser.rows_to_hits([row], "沙丘")
        assert len(hits) == 1
        assert hits[0].title == "沙丘 4K"

    # 多链中首链为大写 HTTPS:// 或 ED2K:// 时，两条链局部标题须严格隔离
    multi_row = {
        "channel": "ch",
        "msg_id": 11,
        "text": (
            "片A 4K HTTPS://pan.baidu.com/s/1aaa0001 "
            "片B 4K https://pan.quark.cn/s/bbb00002"
        ),
        "links": [
            {"url": "https://pan.baidu.com/s/1aaa0001"},
            {"url": "https://pan.quark.cn/s/bbb00002"},
        ],
    }
    hits_multi = index_parser.rows_to_hits([multi_row], "片B")
    assert [h.title for h in hits_multi] == ["片A 4K", "片B 4K"]

    multi_ed2k = {
        "channel": "ch",
        "msg_id": 12,
        "text": (
            "片A 4K ED2K://|file|a.mkv|10|0123456789ABCDEF0123456789ABCDEF|/ "
            "片B 4K https://pan.quark.cn/s/ccc00003"
        ),
        "links": [
            {"url": "ed2k://|file|a.mkv|10|0123456789ABCDEF0123456789ABCDEF|/"},
            {"url": "https://pan.quark.cn/s/ccc00003"},
        ],
    }
    hits_ed2k = index_parser.rows_to_hits([multi_ed2k], "片A")
    assert [h.title for h in hits_ed2k] == ["片A 4K", "片B 4K"]


def test_fast_classify_url_ampersand_pwd_and_safe_hostname_parity():
    from urllib.parse import urlsplit

    # 无 '?' 仅含 '&pwd=' 的链接不得跳过 pwd_from_url 丢密码
    built = build_resources([
        RawHit(source="tg:a", kind="tg", url="https://pan.quark.cn/s/abc12345&pwd=1234", title="沙丘")
    ])
    assert len(built) == 1
    assert built[0].pwd == "1234"

    # safe_hostname 对畸形主机字符须与 urlsplit().hostname 严格一致
    for u in (
        "https://pan.baidu.com/s/1abc",
        "https://a]b/s/1",
        "https://[bad]/s/1",
        "https://pan.baidu.com\n/s/1abc",
        "https://pan.baidu.com\n",
        "https://pan.baidu.com /s/1abc",
    ):
        try:
            ref = (urlsplit(u).hostname or "").lower()
        except ValueError:
            ref = ""
        assert norm_mod.safe_hostname(u) == ref, f"mismatch on {u!r}"


def test_adapter_fast_construct_paths_produce_valid_rawhits():
    bt = btsearch.BtSearchAdapter()
    rss_xml = (
        "<rss><channel><item>"
        "<title>Dune 2024 4K</title>"
        "<link>https://example.org/t/1</link>"
        "<pubDate>Mon, 01 Jan 2026 00:00:00 +0000</pubDate>"
        "<nyaa:infoHash>0123456789ABCDEF0123456789ABCDEF01234567</nyaa:infoHash>"
        "<contentLength>1073741824</contentLength>"
        "</item></channel></rss>"
    )
    rss_hits = bt._extract_rss(rss_xml, {"name": "demo_rss"}, "demo_rss", "https://example.org/rss", kw="Dune")
    assert len(rss_hits) == 1
    assert rss_hits[0].model_dump()["source"] == "bt:demo_rss"

    sp_json = (
        '{"1": {"show": "Dune", "episode": "01", "release_date": "01/01/26", '
        '"downloads": [{"res": "1080", "magnet": "magnet:?xt=urn:btih:0123456789ABCDEF0123456789ABCDEF01234567"}]}}'
    )
    sp_hits = bt._extract_subsplease(sp_json, {"name": "sp"}, "sp", "https://subsplease.org", kw="Dune")
    assert len(sp_hits) == 1
    assert sp_hits[0].model_dump()["title"] == "[SubsPlease] Dune - 01 (1080p)"

    yts_json = (
        '{"data": {"movies": [{"title_long": "Dune (2024)", '
        '"torrents": [{"hash": "0123456789ABCDEF0123456789ABCDEF01234567", '
        '"quality": "2160p", "type": "bluray", "size": "4 GB", "seeds": 50}]}]}}'
    )
    yts_hits = bt._extract_yts(yts_json, {"name": "yts"}, "yts", "https://yts.mx", kw="Dune")
    assert len(yts_hits) == 1
    assert yts_hits[0].model_dump()["size"] == "4 GB"

    hit_panagg = panagg._build_hit(
        url="https://pan.quark.cn/s/panagg0001",
        raw_pwd="1234",
        source="panagg:test",
        kind="panagg",
        title="沙丘 4K",
        shared_at="2026-01-01T00:00:00Z",
        origin="https://panagg.example",
    )
    assert hit_panagg is not None
    assert hit_panagg.model_dump()["pwd"] == "1234"
