"""查询词标点规范化回归测试（离线）。

用户经常把标题原样粘进来：「三体」、「“三体”」、《三体》全集、三体!。
这些标点若留在检索词里，`LIKE '%"三体"%'` 与各源的子串匹配都会 0 命中 ——
表现为"搜什么都搜不到"。这些用例锁住"标点必须被当分隔符丢掉"。
"""

from __future__ import annotations

import pytest

from pansearch.search import pipeline
from pansearch.adapters.base import Adapter
from pansearch.parsing.dedupe import build_resources
from pansearch.parsing.extract import excerpt
from pansearch.core.models import RawHit
from pansearch.parsing.query import analyze, query_terms, split_query, subject_terms
from pansearch.search.score import _relevance, confidently_irrelevant
from pansearch.index import TgIndex, TgMessage


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("三体", ["三体"]),
        ('"三体"', ["三体"]),
        ("'三体'", ["三体"]),
        ("“三体”", ["三体"]),
        ("「三体」", ["三体"]),
        ("『三体』", ["三体"]),
        ("〈三体〉", ["三体"]),
        ("《三体》", ["三体"]),
        ("《三体》全集", ["三体", "全集"]),
        ("三体!", ["三体"]),
        ("三体?", ["三体"]),
        ("三体。", ["三体"]),
        ("（三体）", ["三体"]),
        ("【三体】", ["三体"]),
        ('"沙丘" 4K', ["沙丘", "4k"]),
        ("\u200b三体\ufeff", ["三体"]),          # 零宽字符 / BOM
        ("  三体  ", ["三体"]),
    ],
)
def test_query_terms_strip_wrapping_punctuation(raw, expected):
    assert query_terms(raw) == expected


def test_query_terms_keep_meaningful_symbols():
    """C++ / C# / node.js 是完整词，不能被切碎。"""
    assert query_terms("C++") == ["c++"]
    assert query_terms("C#") == ["c#"]
    assert query_terms("node.js") == ["node", "js"]


def test_split_query_preserves_case():
    assert split_query("Dune 4K") == ["Dune", "4K"]


def test_relaxed_queries_normalize_punctuation():
    assert pipeline.relaxed_queries('"沙丘" 4K') == ["沙丘"]
    assert pipeline.relaxed_queries("《沙丘》 4K HDR") == ["沙丘"]


def test_alias_queries_normalize_punctuation():
    assert pipeline.alias_queries("《大气合成器》") == ["omnisphere"]
    assert pipeline.alias_queries("「血清」 4K") == ["serum 4k"]


def test_excerpt_locates_term_inside_quoted_query():
    text = "频道介绍 " * 20 + "三体 全集 4K"
    assert "三体" in excerpt(text, '"三体"', 40)


def test_tg_index_finds_quoted_query(tmp_path):
    """核心回归：`pansearch search '"三体"'` 原来 0 条。"""
    index = TgIndex(tmp_path / "tg.sqlite3")
    try:
        index.upsert([
            TgMessage("ch", 1, None, "三体 全集",
                      [{"url": "https://pan.quark.cn/s/abc", "pwd": None}]),
        ])
        for raw in ['"三体"', "「三体」", "《三体》", "三体!"]:
            assert [r["msg_id"] for r in index.search(raw)] == [1], raw
    finally:
        index.close()


class _Recording(Adapter):
    name = "recording"
    kind = "pansou"

    def __init__(self):
        super().__init__({})
        self.calls: list[str] = []

    async def search(self, kw, client):
        self.calls.append(kw)
        return [RawHit(source="s", kind="pansou",
                       url="https://pan.quark.cn/s/recorded0001", title="三体 全集")]


async def test_pipeline_sends_clean_query_but_keeps_original_keyword(monkeypatch):
    adapter = _Recording()
    monkeypatch.setattr(pipeline, "build_adapters", lambda names=None: [adapter])

    out = await pipeline.search('"三体"', do_verify=False, alive_only=False, relax=False)

    assert adapter.calls == ["三体"], "发到各源的检索词必须去掉引号"
    assert out.keyword == '"三体"', "展示仍用用户原词"
    assert out.resources, "去标点后必须能搜到结果"


# ---------------------------------------------------------------- 检索词角色分层
@pytest.mark.parametrize(
    "raw,subjects",
    [
        # 通用动作词不能当主题词 —— BM25 里它们的 IDF≈0
        ("MATLAB 破解", ["matlab"]),
        ("AutoCAD 破解版", ["autocad"]),
        ("AutoCAD破解版", ["autocad"]),
        ("SolidWorks 破解", ["solidworks"]),
        ("Photoshop 激活", ["photoshop"]),
        ("PS教程", ["ps"]),
        ("三体全集", ["三体"]),
        ("沙丘 4K HDR", ["沙丘"]),
        ("机器学习 课程 视频", ["机器学习"]),
        ("Notepad++ 中文", ["notepad++"]),
        ("我的世界整合包", ["我的世界"]),
        ("周杰伦 专辑 flac", ["周杰伦", "专辑"]),
    ],
)
def test_subject_role_classification(raw, subjects):
    assert subject_terms(raw) == subjects


@pytest.mark.parametrize(
    "raw,terms",
    [
        ("HDMI 线", ["hdmi", "线"]),      # 不能被 hd 前缀误切
        ("115", ["115"]),
        ("4K", ["4k"]),
        ("HDR", ["hdr"]),
        ("C++", ["c++"]),
        ("C#", ["c#"]),
        ("epub电子书", ["epub", "电子书"]),
        ("AutoCAD破解版", ["autocad", "破解版"]),
        ("三体全集", ["三体", "全集"]),
    ],
)
def test_segmentation_does_not_over_split(raw, terms):
    assert query_terms(raw) == terms


def test_analyze_exposes_roles():
    info = analyze("MATLAB 破解 4K")
    assert info["subjects"] == ["matlab"]
    assert info["generic"] == ["破解"]
    assert info["qualifiers"] == ["4k"]


def test_generic_only_match_is_not_relevant():
    """回归：「MATLAB 破解」的第一条曾是电视剧《河神之渡阴》——只因正文里有"破解"。

    旧算法把"破解"也当主题词命中 → relevance 0.725，直接排第一。
    """
    res = build_resources([RawHit(
        source="s", kind="tg", url="https://pan.quark.cn/s/noise000001",
        title="河神之渡阴 (2026) 剧情 4K HQ 破解版资源",
    )])[0]
    assert _relevance(res, "MATLAB 破解") < 0.45
    assert _relevance(
        build_resources([RawHit(source="s", kind="tg",
                                url="https://pan.quark.cn/s/real0000001",
                                title="MATLAB R2024b 破解版")])[0],
        "MATLAB 破解",
    ) >= 0.5


class _MixedSource(Adapter):
    name = "mixed"
    kind = "pansou"

    def __init__(self):
        super().__init__({})

    async def search(self, kw, client):
        return [
            RawHit(source="s", kind="pansou", url="https://pan.quark.cn/s/matlab000001",
                   title="MATLAB R2024b 破解版"),
            RawHit(source="s", kind="pansou", url="https://pan.quark.cn/s/noise0000001",
                   title="河神之渡阴 (2026) HMAX 破解版"),
        ]


async def test_pipeline_filters_generic_word_only_results(monkeypatch):
    monkeypatch.setattr(pipeline, "build_adapters", lambda names=None: [_MixedSource()])
    out = await pipeline.search("MATLAB 破解", do_verify=False, alive_only=True, relax=False)
    titles = [r.title for r in out.resources]
    assert any("MATLAB" in (t or "") for t in titles)
    assert not any("河神" in (t or "") for t in titles), "只命中通用词的结果必须被丢弃"
    assert out.irrelevant_pruned >= 1


# ---------------------------------------------------------------- 垂直路由边界与繁简归一
def test_routing_no_ascii_substring_false_triggers():
    from pansearch.parsing.routing import classify, keyword_hints

    assert classify("machine learning paper") == ["academic"]
    assert classify("Google Chrome") == []
    assert classify("Ghost in the Shell") == []
    assert classify("Guitar Guide") == []
    assert classify("Dawn of the Dead") == []
    assert classify("Nova Launcher") == []
    assert keyword_hints("Google Chrome") == []
    assert keyword_hints("Ghost in the Shell") == []


def test_routing_traditional_chinese_and_compound_4k():
    from pansearch.parsing.routing import classify, keyword_hints

    assert "music" in classify("周杰倫 無損")
    assert "comic" in classify("海賊王 漫畫")
    assert "ebook" in classify("三體 電子書")
    assert "movie" in classify("沙丘 4KHDR")
    # sci-hub 里的嵌套词 sci 不重复计分也不重复输出
    hints = keyword_hints("论文 sci-hub")
    assert "sci-hub" in hints and "sci" not in hints


# ---------------------------------------------------------------- 分词扩充、修饰词边界、季数归一
@pytest.mark.parametrize(
    "raw,expected_terms,expected_subjects",
    [
        ("周杰伦无损", ["周杰伦", "无损"], ["周杰伦"]),
        ("三体小说", ["三体", "小说"], ["三体", "小说"]),
        ("海贼王漫画", ["海贼王", "漫画"], ["海贼王", "漫画"]),
        ("沙丘电影", ["沙丘", "电影"], ["沙丘", "电影"]),
        ("三体电视剧", ["三体", "电视剧"], ["三体", "电视剧"]),
        ("周杰伦专辑", ["周杰伦", "专辑"], ["周杰伦", "专辑"]),
        ("沙丘原声", ["沙丘", "原声"], ["沙丘", "原声"]),
        ("周杰伦歌曲", ["周杰伦", "歌曲"], ["周杰伦", "歌曲"]),
        ("沙丘4K", ["沙丘", "4k"], ["沙丘"]),
        ("三体1080p", ["三体", "1080p"], ["三体"]),
        ("三体2160p", ["三体", "2160p"], ["三体"]),
        ("庆余年第二季", ["庆余年", "第二季"], ["庆余年", "第二季"]),
        ("庆余年第2季4K", ["庆余年", "第2季", "4k"], ["庆余年", "第2季"]),
        # 保守护栏：不拆坏短主干或非中文前置
        ("轻小说", ["轻小说"], ["轻小说"]),
        ("微电影", ["微电影"], ["微电影"]),
        ("24K纯金", ["24k纯金"], ["24k纯金"]),
    ],
)
def test_expanded_cjk_segmentation(raw, expected_terms, expected_subjects):
    assert query_terms(raw) == expected_terms
    assert subject_terms(raw) == expected_subjects


def test_modifier_word_boundaries_in_term_present():
    from pansearch.parsing.query import term_present

    assert not term_present("沙丘 DVD 版", "dv")
    assert term_present("沙丘 4K DV", "dv")
    assert term_present("沙丘 4KDV", "dv")

    assert not term_present("HDMI 线", "hd")
    assert not term_present("沙丘 4K HDR", "hd")
    assert term_present("沙丘 HD", "hd")

    assert not term_present("machine learning paper", "ape")
    assert term_present("周杰伦 APE 无损", "ape")

    assert not term_present("Waves 混音插件", "wav")
    assert term_present("周杰伦 WAV 分轨", "wav")

    assert not term_present("Episode 01", "iso")
    assert term_present("Windows 11 ISO", "iso")

    # 4kHDR / 2160pHDR 连写依然命中，64k 不误命中 4k
    assert term_present("沙丘 4kHDR 原盘", "4k")
    assert term_present("沙丘 4kHDR 原盘", "hdr")
    assert term_present("沙丘 2160pHDR", "2160p")
    assert term_present("沙丘 2160pHDR", "hdr")
    assert not term_present("64k 音频", "4k")


@pytest.mark.parametrize(
    "token,expected",
    [
        ("第一季", 1),
        ("第二季", 2),
        ("第两季", 2),
        ("第2季", 2),
        ("第02季", 2),
        ("S02", 2),
        ("s2", 2),
        ("S10", 10),
        ("第十季", 10),
        ("第十二季", 12),
        ("第二十三季", 23),
        ("s0", None),
        ("s00", None),
        ("s02e01", None),
        ("最终季", None),
        ("沙丘", None),
        ("", None),
    ],
)
def test_season_number_canonicalization(token, expected):
    from pansearch.parsing import season_number

    assert season_number(token) == expected


# ---------------------------------------------------------------- 内联查询操作符
@pytest.mark.parametrize(
    "raw,expected_positive",
    [
        ("三体", "三体"),
        ('"三体"', "三体"),
        ('"沙丘" 4K', "沙丘 4K"),
        ("sci-hub", "sci-hub"),
        ("hi-res", "hi-res"),
        ("web-dl", "web-dl"),
        ("C++", "C++"),
        ("C#", "C#"),
        ("《三体》", "《三体》"),
        ("Re：从零开始", "Re：从零开始"),
        ("三体 - 4K", "三体 - 4K"),
        ('"sci-hub"', "sci-hub"),
    ],
)
def test_parse_query_plain_parity(raw, expected_positive):
    from pansearch.parsing import ParsedQuery, parse_query

    pq = parse_query(raw)
    assert isinstance(pq, ParsedQuery)
    assert pq.raw == raw
    assert pq.positive == expected_positive
    assert pq.excludes == ()
    assert pq.exact_phrases == ()
    assert pq.include_pans == ()
    assert pq.exclude_pans == ()
    assert pq.required_formats == ()
    assert pq.after_date is None


def test_parse_query_excludes_and_quoted_phrases():
    from pansearch.parsing import parse_query

    pq = parse_query("沙丘 -沙丘鹤 -手游")
    assert pq.positive == "沙丘"
    assert pq.excludes == ("沙丘鹤", "手游")

    pq_start = parse_query("-广告 -無損 三体")
    assert pq_start.positive == "三体"
    assert pq_start.excludes == ("广告", "无损")

    pq_phrase = parse_query('"Machine Learning" pdf -"War Machine"')
    assert pq_phrase.positive == "Machine Learning pdf"
    assert pq_phrase.exact_phrases == ("machine learning",)
    assert pq_phrase.excludes == ("war machine",)

    # 未闭合引号退化为普通查询，不丢字
    pq_unclosed = parse_query('"沙丘 4K')
    assert pq_unclosed.positive == '"沙丘 4K'
    assert pq_unclosed.exact_phrases == ()


def test_parse_query_pan_fmt_and_after_operators():
    from datetime import datetime, timezone

    from pansearch.core.models import PanType
    from pansearch.parsing import parse_query

    pq = parse_query("三体 pan:baidu,quark -pan:magnet fmt:4k ext:.EPUB after:2025-06")
    assert pq.positive == "三体"
    assert pq.include_pans == (PanType.BAIDU, PanType.QUARK)
    assert pq.exclude_pans == (PanType.MAGNET,)
    assert pq.required_formats == ("4k", "epub")
    assert pq.after_date == datetime(2025, 6, 1, tzinfo=timezone.utc)

    # 中文/繁体网盘别名 + 全角冒号
    pq_cn = parse_query("沙丘 pan：百度，誇克,阿里 -pan:磁力,迅雷 fmt:無損 after:2024")
    assert pq_cn.positive == "沙丘"
    assert pq_cn.include_pans == (PanType.BAIDU, PanType.QUARK, PanType.ALIYUN)
    assert pq_cn.exclude_pans == (PanType.MAGNET, PanType.XUNLEI)
    assert pq_cn.required_formats == ("无损",)
    assert pq_cn.after_date == datetime(2024, 1, 1, tzinfo=timezone.utc)

    # 日期精确到天；多个 after 取更严格下限
    pq_day = parse_query("三体 after:2024-01-01 after:2025-06-15")
    assert pq_day.after_date == datetime(2025, 6, 15, tzinfo=timezone.utc)


def test_parse_query_invalid_operators_kept_in_positive():
    from pansearch.parsing import parse_query

    pq = parse_query("三体 pan:bogus pan:baidu,bogus -pan:bogus fmt: after:2025-13 after:2025-02-30")
    assert pq.include_pans == ()
    assert pq.exclude_pans == ()
    assert pq.required_formats == ()
    assert pq.after_date is None
    assert pq.excludes == ()
    assert "pan:bogus" in pq.positive
    assert "pan:baidu,bogus" in pq.positive
    assert "-pan:bogus" in pq.positive
    assert "after:2025-13" in pq.positive
    assert "after:2025-02-30" in pq.positive
