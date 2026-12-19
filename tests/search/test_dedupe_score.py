"""去重合并与排序打分测试。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from pansearch.parsing.dedupe import build_resources
from pansearch.core.models import PanType, RawHit, Status, VerifyResult
from pansearch.search.score import score_all, sort_resources


def hit(url, **kw):
    return RawHit(source=kw.pop("source", "s"), kind=kw.pop("kind", "pansou"), url=url, **kw)


def test_merges_same_share_from_multiple_sources():
    resources = build_resources(
        [
            hit("https://pan.baidu.com/s/1AAA?pwd=1111", source="plugin:a", title="短", pwd="1111"),
            hit("https://pan.baidu.com/s/1AAA?pwd=1111", source="tg:b", title="更长的标题名称", pwd="1111"),
            hit("https://pan.baidu.com/s/1AAA", source="brave"),
        ]
    )
    assert len(resources) == 1
    res = resources[0]
    assert res.hit_count == 3
    assert set(res.sources) == {"plugin:a", "tg:b", "brave"}
    assert res.title == "更长的标题名称"      # 保留信息量最大的标题
    assert res.pwd == "1111"


def test_keeps_different_shares_separate():
    resources = build_resources(
        [
            hit("https://pan.baidu.com/s/1AAA"),
            hit("https://pan.baidu.com/s/1BBB"),
        ]
    )
    assert len(resources) == 2


def test_merges_magnet_by_infohash():
    resources = build_resources(
        [
            hit("magnet:?xt=urn:btih:ABC111&dn=a"),
            hit("magnet:?xt=urn:btih:abc111&dn=b"),
        ]
    )
    assert len(resources) == 1
    assert resources[0].pan_type is PanType.MAGNET


def test_skips_unknown_hosts():
    assert build_resources([hit("https://example.com/whatever")]) == []


def test_earliest_share_time_wins():
    early = datetime(2016, 1, 1, tzinfo=timezone.utc)
    late = datetime(2024, 1, 1, tzinfo=timezone.utc)
    resources = build_resources(
        [
            hit("https://pan.baidu.com/s/1AAA", shared_at=late),
            hit("https://pan.baidu.com/s/1AAA", shared_at=early),
        ]
    )
    assert resources[0].shared_at == early


def _make(surl, status, pwd="abcd", kind="pansou", title="三体 全集"):
    res = build_resources([hit(f"https://pan.baidu.com/s/{surl}", pwd=pwd, title=title, kind=kind)])[0]
    res.verify = VerifyResult(status=status)
    return res


def test_alive_beats_dead():
    alive = _make("1AAA", Status.ALIVE)
    dead = _make("1BBB", Status.DEAD)
    scored = sort_resources(score_all([dead, alive], "三体"))
    assert scored[0] is alive
    assert scored[-1] is dead


def test_baidu_ranks_before_other_pans():
    baidu = _make("1AAA", Status.ALIVE)
    quark = build_resources(
        [hit("https://pan.quark.cn/s/xyz", pwd=None, title="三体 全集")]
    )[0]
    quark.verify = VerifyResult(status=Status.UNSUPPORTED)
    scored = sort_resources(score_all([quark, baidu], "三体"))
    assert scored[0].pan_type is PanType.BAIDU


def test_baidu_priority_only_for_usable_links():
    """回归：百度 share/verify 被锁（恒返回 -62）时，一堆"确定不了"的百度链接
    光靠域名就能压过已验证可用的夸克链接 —— 实测「漂流少年」前排全是不对版的
    百度结果、真资源在夸克却排在后面。
    """
    from pansearch.core.models import VerifyResult

    # 百度：存活但提取码没验证过（回退路径的典型结果）
    baidu_unverified = _make("1AAA", Status.ALIVE, pwd="abcd")
    baidu_unverified.verify = VerifyResult(status=Status.ALIVE, pwd_verified=False)

    # 夸克：确认存活
    quark_ok = build_resources(
        [hit("https://pan.quark.cn/s/xyz", pwd=None, title="三体 全集")]
    )[0]
    quark_ok.verify = VerifyResult(status=Status.ALIVE)

    scored = sort_resources(score_all([baidu_unverified, quark_ok], "三体"))
    assert scored[0] is quark_ok, "没能确认可用的百度链接不该拿'百度优先'"

    # 反例：百度码验证通过时，仍然享优先
    baidu_ok = _make("1BBB", Status.ALIVE, pwd="abcd")
    baidu_ok.verify = VerifyResult(status=Status.ALIVE, pwd_verified=True)
    scored2 = sort_resources(score_all([baidu_ok, quark_ok], "三体"))
    assert scored2[0] is baidu_ok


def test_usable_property():
    from pansearch.core.models import VerifyResult

    no_pwd = _make("1AAA", Status.ALIVE, pwd=None)
    no_pwd.verify = VerifyResult(status=Status.ALIVE)
    assert no_pwd.usable is True                 # 公开分享，无需提取码

    unverified = _make("1BBB", Status.ALIVE, pwd="abcd")
    unverified.verify = VerifyResult(status=Status.ALIVE, pwd_verified=False)
    assert unverified.usable is False

    verified = _make("1CCC", Status.ALIVE, pwd="abcd")
    verified.verify = VerifyResult(status=Status.ALIVE, pwd_verified=True)
    assert verified.usable is True

    dead = _make("1DDD", Status.DEAD)
    assert dead.usable is False


def test_dead_links_get_near_zero_status_weight():
    alive = _make("1AAA", Status.ALIVE)
    dead = _make("1BBB", Status.DEAD)
    score_all([alive, dead], "三体")
    assert dead.score < alive.score / 5


def test_keyword_relevance_affects_score():
    on_topic = _make("1AAA", Status.ALIVE, title="三体 全集 1080P")
    off_topic = _make("1BBB", Status.ALIVE, title="完全无关的东西")
    score_all([on_topic, off_topic], "三体")
    assert on_topic.score > off_topic.score


def test_multiterm_query_scores_partial_matches():
    """回归：「沙丘 4K HDR」这种多词查询，标题里三个词都出现的必须排最前。

    旧实现把整串拿去匹配（含空格），结果这类标题反而被判成不相关。
    """
    from pansearch.search.score import _relevance

    full = _make("1AAA", Status.ALIVE, title="沙丘：预言 (2024) 4K DV＆HDR 内封简中")
    partial = _make("1BBB", Status.ALIVE, title="沙丘 全集 1080P")
    none = _make("1CCC", Status.ALIVE, title="完全无关")
    kw = "沙丘 4K HDR"
    assert _relevance(full, kw) > _relevance(partial, kw) > _relevance(none, kw)
    assert _relevance(full, kw) >= 0.95


def test_multiterm_query_ranks_full_match_first():
    from pansearch.search.score import _relevance

    assert _relevance(_make("1AAA", Status.ALIVE, title="沙丘 4K HDR 原盘"), "沙丘 4K HDR") == 1.0


def test_digit_term_must_be_adjacent_to_subject():
    """回归：「沙丘 2」里的 "2" 会在 "2026"/"1080p" 里到处命中，
    让「奥古利亚沙丘」「沙丘鹤」和真正的「沙丘2部合集」全都算全词命中。"""
    from pansearch.search.score import _relevance

    real = _make("1AAA", Status.ALIVE, title="名称：沙丘2部合集 (2024) 4K 科幻剧情")
    real_spaced = _make("1AAB", Status.ALIVE, title="沙丘 2 部合集 4K")
    place = _make("1BBB", Status.ALIVE, title="奥古利亚沙丘深处的巨塔 (2026) 1080p")
    bird = _make("1CCC", Status.ALIVE, title="沙丘鹤的迁徙 (2026) 1080p 纪录片")

    kw = "沙丘 2"
    assert _relevance(real, kw) == 0.95
    assert _relevance(real_spaced, kw) >= 0.9
    assert _relevance(place, kw) < _relevance(real, kw)
    assert _relevance(bird, kw) < _relevance(real, kw)


def test_digit_term_alone_is_still_matched():
    """只有数字词时按普通子串处理，不要把它彻底忽略。"""
    from pansearch.search.score import _relevance

    assert _relevance(_make("1AAA", Status.ALIVE, title="沙丘 2 部合集"), "2") == 0.95


def test_sort_puts_verified_above_unverified():
    """勾了"剔除失效"后，已验证可用的链接必须浮到未验活的上面。"""
    from pansearch.core.models import VerifyResult

    verified = _make("1AAA", Status.ALIVE)
    unverified = build_resources(
        [hit("https://pan.xunlei.com/s/VNshhdg5bL3QO86-DzVEgWRmA1", kind="pansou")]
    )[0]
    unverified.verify = VerifyResult(status=Status.UNSUPPORTED)
    # 迅雷在网盘优先级里比百度高也没用，未验活必须靠后
    scored = sort_resources(score_all([unverified, verified], "三体"))
    assert scored[0] is verified
    assert scored[-1] is unverified


def test_relevance_dominates_pan_priority():
    """回归：不相关的百度结果**不能**压过高度相关的夸克结果。

    旧实现把网盘优先级当独立排序层级排在做分数前面，导致
    「沙丘 4K HDR」的头几条是「地狱占星师 4K HDR」这种不相关结果。
    """
    irrelevant_baidu = _make("1AAA", Status.ALIVE, title="地狱占星师 (2026) 4K HDR 全9集")
    relevant_quark = build_resources(
        [hit("https://pan.quark.cn/s/aaaaaaaaaaaa", title="沙丘2 4K HDR 杜比视界")]
    )[0]
    from pansearch.core.models import VerifyResult

    relevant_quark.verify = VerifyResult(status=Status.ALIVE)

    scored = sort_resources(score_all([irrelevant_baidu, relevant_quark], "沙丘 4K HDR"))
    assert scored[0] is relevant_quark, "高度相关的结果必须排在前面，即使它不是百度网盘"


def test_relaxed_partial_hits_are_downweighted():
    primary = _make("1AAA", Status.ALIVE, title="三体")
    primary.from_primary = True
    relaxed = _make("1BBB", Status.ALIVE, title="三体")
    relaxed.from_primary = False
    score_all([primary, relaxed], "三体 4K HDR")
    assert relaxed.score < primary.score


def test_missing_subject_term_is_heavily_penalized():
    """查询第一个词是主题词（片名），它缺失时必须重罚。"""
    from pansearch.search.score import _relevance

    subject = _make("1AAA", Status.ALIVE, title="沙丘 4K HDR 原盘")
    qualifier_only = _make("1BBB", Status.ALIVE, title="黑夏 4K HDR 中文字幕")
    assert _relevance(subject, "沙丘 4K HDR") == 1.0
    assert _relevance(qualifier_only, "沙丘 4K HDR") <= 0.4


def test_bonuses_cannot_overturn_missing_subject():
    """回归：只命中"4K HDR"的结果曾靠百度优先+提取码+多源命中反超真正相关的「沙丘」。

    这类结果（如「黑夏 4K HDR」「冬城猎凶 4K HDR」）实测占据过前排。
    """
    from pansearch.core.models import VerifyResult

    # 真正相关：夸克、单源、无提取码
    relevant = build_resources(
        [hit("https://pan.quark.cn/s/aaaaaaaaaaaa", title="沙丘2 4K HDR 杜比视界")]
    )[0]
    relevant.verify = VerifyResult(status=Status.ALIVE)

    # 不相关但"条件很好"：百度 + 有提取码 + 三个 TG 频道都命中
    irrelevant = build_resources(
        [
            hit("https://pan.baidu.com/s/1BBB?pwd=1111", pwd="1111", title="黑夏 4K HDR 中文字幕", kind="tg"),
            hit("https://pan.baidu.com/s/1BBB?pwd=1111", pwd="1111", title="黑夏 4K HDR 中文字幕", kind="tg"),
            hit("https://pan.baidu.com/s/1BBB?pwd=1111", pwd="1111", title="黑夏 4K HDR 中文字幕", kind="tg"),
        ]
    )[0]
    irrelevant.verify = VerifyResult(status=Status.ALIVE, pwd_verified=True)

    scored = sort_resources(score_all([irrelevant, relevant], "沙丘 4K HDR"))
    assert scored[0] is relevant, (
        f"主题词缺失的结果不该排第一（relevant={relevant.score}, irrelevant={irrelevant.score}）"
    )


def test_resource_merging_prefers_primary_hit():
    resources = build_resources(
        [
            hit("https://pan.baidu.com/s/1AAA", relaxed=True),
            hit("https://pan.baidu.com/s/1AAA", relaxed=False),
        ]
    )
    assert len(resources) == 1
    assert resources[0].from_primary is True

    only_relaxed = build_resources([hit("https://pan.baidu.com/s/1BBB", relaxed=True)])[0]
    assert only_relaxed.from_primary is False


def test_multi_source_bonus():
    one = _make("1AAA", Status.ALIVE)
    many = build_resources(
        [
            hit("https://pan.baidu.com/s/1BBB", pwd="abcd", title="三体 全集", source="pansou", kind="pansou"),
            hit("https://pan.baidu.com/s/1BBB", pwd="abcd", title="三体 全集", source="tg:a", kind="tg"),
            hit("https://pan.baidu.com/s/1BBB", pwd="abcd", title="三体 全集", source="web", kind="websearch"),
        ]
    )[0]
    many.verify = VerifyResult(status=Status.ALIVE)
    score_all([one, many], "三体")
    assert many.score > one.score


def test_freshness_decay():
    fresh = _make("1AAA", Status.ALIVE)
    fresh.shared_at = datetime.now(timezone.utc) - timedelta(days=1)
    old = _make("1BBB", Status.ALIVE)
    old.shared_at = datetime.now(timezone.utc) - timedelta(days=3000)
    score_all([fresh, old], "三体")
    assert fresh.score > old.score


def test_resource_open_url_and_copy_text():
    res = _make("1AAA", Status.ALIVE, pwd="abcd")
    assert res.open_url() == "https://pan.baidu.com/s/1AAA?pwd=abcd"
    assert res.copy_text() == "https://pan.baidu.com/s/1AAA 提取码: abcd"


def test_four_digit_year_and_season_canonical_matching():
    from pansearch.search.score import _relevance

    # 4 位年份/版本号无需紧贴前词：Office 2021 命中 Microsoft Office LTSC 2021
    office_ltsc = _make("1AAA", Status.ALIVE, title="Microsoft Office LTSC 2021 激活版")
    office_old = _make("1AAB", Status.ALIVE, title="Microsoft Office LTSC 2019 激活版")
    assert _relevance(office_ltsc, "Office 2021 激活") >= 0.95
    assert _relevance(office_old, "Office 2021 激活") < 0.85

    # 季数等价：第二季 ≡ 第2季 ≡ S02 ≡ S2 ≡ S02E01
    for title in ("庆余年 S02 4K", "庆余年 第2季 全集", "庆余年 S2 蓝光", "庆余年 S02E01 4K"):
        assert _relevance(_make("1AAC", Status.ALIVE, title=title), "庆余年 第二季") >= 0.95
    assert _relevance(_make("1AAD", Status.ALIVE, title="庆余年 第一季 4K"), "庆余年 第二季") < 0.85


def test_missing_sequel_or_season_is_capped_below_tier_zero():
    from pansearch.search.score import _relevance

    part2 = _make("1AAA", Status.ALIVE, title="流浪地球 2 4K HDR")
    part1 = _make("1BBB", Status.ALIVE, title="流浪地球 4K HDR")
    assert _relevance(part2, "流浪地球 2 4K HDR") == 1.0
    assert _relevance(part1, "流浪地球 2 4K HDR") < 0.85

    s2 = _make("1CCC", Status.ALIVE, title="庆余年 S02 4K HDR")
    s1 = _make("1DDD", Status.ALIVE, title="庆余年 4K HDR")
    assert _relevance(s2, "庆余年 第二季 4K HDR") >= 0.95
    assert _relevance(s1, "庆余年 第二季 4K HDR") < 0.85


def test_cjk_compound_continuation_guard():
    from pansearch.search.score import _relevance, confidently_irrelevant

    # 粘连复合词假命中应被压低并判无关
    crane = _make("1AAA", Status.ALIVE, title="沙丘鹤 自然纪录片")
    globe = _make("1BBB", Status.ALIVE, title="流浪地球仪 安装教程")
    globe_4k = _make("1BBC", Status.ALIVE, title="流浪地球仪 4K 安装指南")
    assert _relevance(crane, "沙丘 4K HDR") < 0.45
    assert confidently_irrelevant(crane, "沙丘 4K HDR") is True
    assert _relevance(globe, "流浪地球 2") < 0.45
    assert confidently_irrelevant(globe, "流浪地球 2") is True
    assert _relevance(globe_4k, "流浪地球 2 4K HDR") < 0.45
    assert confidently_irrelevant(globe_4k, "流浪地球 2 4K HDR") is True

    # 合法续接（数字/通用后缀/无空格中文作品续接）不得误伤
    for title, kw, min_rel in [
        ("沙丘2 4K HDR", "沙丘 4K HDR", 0.85),
        ("沙丘预言 全集", "沙丘", 0.85),
        ("三体全集 4K", "三体", 0.85),
        ("三体电视剧 全30集", "三体", 0.85),
        ("龙珠完全版漫画", "龙珠", 0.85),
        ("《黑神话悟空》V1.0.21.23831 PC豪华版", "黑神话 悟空", 0.95),
        ("金庸作品全集（新修版）（全36册）", "金庸 全集 电子书", 0.80),
        ("古龙作品全集（精装72册）.epub", "古龙 全集", 0.95),
        ("文献管理工具 Zotero 实用指南", "文献 管理 工具", 0.95),
        ("《文献检索与管理实用教程》工具包", "文献 管理 工具", 0.95),
        ("蝙蝠侠：黑暗骑士崛起 The Dark Knight Rises (2012)", "蝙蝠侠 黑暗骑士 三部曲", 0.80),
        ("《深度学习必修课》视频教程", "深度学习 课程", 0.70),
        ("《2026考研英语词汇》红宝书", "考研英语 网课", 0.70),
        ("《英语30天英语口语训练营》", "英语口语 网课", 0.70),
        ("《刘慈欣三体全集》epub", "刘慈欣 全集 epub", 0.95),
        ("自然语言处理领域顶会论文合集", "自然语言处理 论文", 0.95),
        ("计算机视觉领域经典论文合集", "计算机视觉 论文", 0.95),
        # 当查询本身包含以该后缀开头的词时（如「汽车 仪表」），粘连写法同样不应误杀
        ("汽车仪表盘故障维修手册", "汽车 仪表", 0.95),
    ]:
        res = _make("1CCC", Status.ALIVE, title=title)
        assert confidently_irrelevant(res, kw) is False, f"误杀: {kw!r} -> {title!r}"
        assert _relevance(res, kw) >= min_rel, f"相关度偏低: {kw!r} -> {title!r} ({_relevance(res, kw)})"


def test_canonical_work_key_strips_tg_noise_and_normalizes_quality_season():
    from pansearch.search.score import work_key

    variants = [
        "沙丘2 (2024) 4K HDR 杜比视界",
        "【电影】沙丘2 (2024) 4K HDR 杜比视界",
        "名称：沙丘2 (2024) 4K HDR 杜比视界",
        "#电影 #科幻 沙丘2 (2024) 4K HDR 杜比视界",
        "🔥强烈推荐🔥 沙丘2 (2024) 2160p HDR 杜比视界 夸克网盘分享 @movie_chan",
        "1. 沙丘2 (2024) 4K HDR 杜比视界",
    ]
    keys = {work_key(_make(f"1AA{i}", Status.ALIVE, title=t)) for i, t in enumerate(variants)}
    assert len(keys) == 1 and None not in keys

    # 季数与 2160p 归一，但保留集数与 4K/1080p 区分
    assert work_key(_make("1B1", Status.ALIVE, title="庆余年 第二季 2160p")) == work_key(
        _make("1B2", Status.ALIVE, title="庆余年 S02 4K")
    )
    assert work_key(_make("1B3", Status.ALIVE, title="庆余年 第二季 4K")) != work_key(
        _make("1B4", Status.ALIVE, title="庆余年 第二季 1080p")
    )
    assert work_key(_make("1B5", Status.ALIVE, title="【4K】沙丘2 (2024)")) != work_key(
        _make("1B6", Status.ALIVE, title="【1080p】沙丘2 (2024)")
    )


def test_sort_resources_round_robin_pan_diversity_and_cluster_metadata():
    def mk(url: str, title: str, score: float):
        res = build_resources([hit(url, title=title)])[0]
        res.verify = VerifyResult(status=Status.ALIVE)
        res.relevance = 1.0
        res.score = score
        return res

    a_q1 = mk("https://pan.quark.cn/s/aq1", "沙丘2 (2024) 4K HDR", 1.00)
    a_q2 = mk("https://pan.quark.cn/s/aq2", "【电影】沙丘2 (2024) 4K HDR", 0.99)
    a_bd = mk("https://pan.baidu.com/s/1ABD", "名称：沙丘2 (2024) 4K HDR", 0.98)
    a_al = mk("https://www.alipan.com/s/aali", "#电影 沙丘2 (2024) 4K HDR", 0.97)
    b_q1 = mk("https://pan.quark.cn/s/bq1", "沙丘2 (2024) 1080P", 0.95)
    b_bd = mk("https://pan.baidu.com/s/1BBD", "沙丘2 (2024) 1080P", 0.94)
    short = mk("https://pan.quark.cn/s/sh1", "夸克", 0.50)

    out = sort_resources([a_q1, a_q2, a_bd, a_al, b_q1, b_bd, short])

    # 轮询与同簇跨网盘多样性：
    # 第 0 轮：A(quark1), B(quark1), short(无 work_group 视为独立项)
    # 第 1 轮：A(baidu 优先于 A 第 2 条 quark!), B(baidu)
    # 第 2 轮：A(aliyun)
    # 第 3 轮：A(quark2)
    assert out == [a_q1, b_q1, short, a_bd, b_bd, a_al, a_q2]
    assert a_q1.work_group == a_q2.work_group == a_bd.work_group == a_al.work_group
    assert a_q1.group_size == 4 and a_bd.group_size == 4
    assert b_q1.group_size == 2 and b_bd.group_size == 2
    assert short.work_group is None and short.group_size == 1

    # diversify=False 仍填充聚类元数据且保持原始分数顺序
    plain = sort_resources([a_q1, a_q2, a_bd, b_q1], diversify=False)
    assert plain == [a_q1, a_q2, a_bd, b_q1]
    assert a_q1.group_size == 3 and b_q1.group_size == 1


def test_headline_hijack_catalog_dump_and_ascii_proximity():
    """核心准确度防线：描述劫持、编号大合集串项、英文短语跨百字误配与媒体/同人/伪资源降权。"""
    from pansearch.search.score import _relevance, confidently_irrelevant

    # 1. 描述正文劫持：上古卷轴5 说明里提到刺客信条英灵殿 -> 必须判无关
    hijack = _make("1HJ1", Status.ALIVE, title="名称：上古卷轴5 天际重制版 简介：新增类似刺客信条英灵殿机制")
    real_game = _make("1RL1", Status.ALIVE, title="名称：刺客信条：英灵殿 完全版 全DLC")
    assert confidently_irrelevant(hijack, "刺客信条 英灵殿") is True
    assert confidently_irrelevant(real_game, "刺客信条 英灵殿") is False
    assert _relevance(hijack, "刺客信条 英灵殿") < 0.35

    # 标签/豆瓣分割后的正文劫持（斗破苍穹 #电视剧 #古装 ... 豆瓣: 4.4 提及庆余年）
    tag_hijack = _make("1HJ2", Status.ALIVE, title="斗破苍穹 (2018) #电视剧 #古装 #奇幻 豆瓣: 4.4 庆余年第二季主演同款")
    assert confidently_irrelevant(tag_hijack, "庆余年 第二季") is True

    # 演员/作者查询不得被误判为劫持
    actor_ok = _make("1AC1", Status.ALIVE, title="名称：庆余年 第二季 主演：张若昀 简介：范闲归来")
    assert confidently_irrelevant(actor_ok, "张若昀 庆余年") is False

    # 2. 编号大合集清单：跨项拼凑判无关；同项命中保留但排在专享资源之后
    cross_item = _make("1CT1", Status.ALIVE, title="合集 1. 刺客信条：黑旗 2. 维京英灵殿纪录片 3. 战神4 4. 只狼")
    same_item = _make("1CT2", Status.ALIVE, title="合集 1. 沙丘 2. 流浪地球2 4K 3. 三体 4. 星际穿越")
    dedicated = _make("1DD1", Status.ALIVE, title="名称：流浪地球2 4K HDR")
    assert confidently_irrelevant(cross_item, "刺客信条 英灵殿") is True
    assert confidently_irrelevant(same_item, "流浪地球 2") is False
    scored_cat = sort_resources(score_all([same_item, dedicated], "流浪地球 2"))
    assert scored_cat[0] is dedicated

    # 3. 纯英文多词短语跨度检查（Pink Floyd 曲目表误中 machine learning）
    pink_floyd = _make(
        "1PF1", Status.ALIVE,
        title="Pink Floyd Anthology: 01 Learning To Fly - 02 Comfortably Numb - 03 Time - 04 Money - 05 Welcome to the Machine",
    )
    ml_book = _make("1ML1", Status.ALIVE, title="Statistical Machine Learning Textbook PDF")
    assert confidently_irrelevant(pink_floyd, "machine learning") is True
    assert confidently_irrelevant(ml_book, "machine learning") is False

    # 4. 质量乘子：原著小说高于同人与动画，正经课程高于求资源广告
    novel = _make("1NV1", Status.ALIVE, title="名称：《三体》全三册 EPUB 小说")
    fanfic = _make("1FF1", Status.ALIVE, title="三体入侵：我编造了聊斋 小说")
    anime = _make("1AN1", Status.ALIVE, title="名称：我的三体 1-4季 简介：动画还原刘慈欣原著《三体》")
    scored_nov = sort_resources(score_all([fanfic, anime, novel], "三体 小说"))
    assert scored_nov[0] is novel

    course = _make("1CS1", Status.ALIVE, title="C# 教程 零基础到精通完整视频")
    spam = _make("1SP1", Status.ALIVE, title="求资源 C# 教程 扫码进群免费领")
    scored_cs = sort_resources(score_all([spam, course], "C# 教程"))
    assert scored_cs[0] is course

    # 5. fast_construct 产出合法 Pydantic 对象（可正常序列化）
    dumped = novel.model_dump()
    assert dumped["pan_type"] is PanType.BAIDU and dumped["key"] == novel.key


def test_regional_translation_partial_subtitle_match_and_ordinal_guard():
    """多子句中文标题缺失单一地区译名差异子句时放行；序数分部词（第一章/第二章）绝不放行。"""
    from pansearch.search.score import _relevance, confidently_irrelevant

    kw = "蜡笔小新：奇奇怪怪！ 我的妖怪假期"
    exact = _make("1EX1", Status.ALIVE, title="蜡笔小新：奇奇怪怪！我的妖怪假期 (2026) 1080P")
    mainland = _make("1ML1", Status.ALIVE, title="电影蜡笔小新 离奇古怪！我的妖怪假期")
    mainland_desc = _make(
        "1ML2",
        Status.ALIVE,
        title="电影蜡笔小新 离奇古怪！我的妖怪假期 描述：2026剧场版",
    )
    tv_2026 = _make("1TV1", Status.ALIVE, title="蜡笔小新 (2026) 1080P 台配国语版")
    other_movie = _make("1OT1", Status.ALIVE, title="蜡笔小新：超华丽！灼热的春日部舞者们 (2025)")

    assert _relevance(exact, kw) >= 0.95
    assert 0.45 <= _relevance(mainland, kw) < 0.85
    assert 0.45 <= _relevance(mainland_desc, kw) < 0.85
    assert confidently_irrelevant(mainland, kw) is False
    assert confidently_irrelevant(mainland_desc, kw) is False
    assert confidently_irrelevant(tv_2026, kw) is True
    assert confidently_irrelevant(other_movie, kw) is True

    # 序数分部防线：第一章 vs 第二章 绝不能互相放行
    ch_kw = "鬼灭之刃 无限城篇 第一章 猗窝座再袭"
    ch2 = _make("1CH2", Status.ALIVE, title="鬼灭之刃 无限城篇 第二章 猗窝座再袭")
    assert _relevance(ch2, ch_kw) < 0.45
    assert confidently_irrelevant(ch2, ch_kw) is True


def test_build_resources_normalizes_naive_and_aware_shared_at():
    """跨源合并 naive 与 aware shared_at 不得抛出 TypeError，且保留更早的 UTC 时间。"""
    from datetime import datetime, timezone

    naive_dt = datetime(2026, 8, 1, 12, 0, 0)
    aware_earlier = datetime(2026, 7, 31, 8, 0, 0, tzinfo=timezone.utc)
    url = "https://pan.quark.cn/s/abc123456789"

    h_naive = hit(url, title="测试资源", source="bt:bt4g", shared_at=naive_dt)
    h_aware = hit(url, title="测试资源", source="bt:dmhy", shared_at=aware_earlier)

    merged_a = build_resources([h_naive, h_aware])
    merged_b = build_resources([h_aware, h_naive])
    assert len(merged_a) == 1 and len(merged_b) == 1
    assert merged_a[0].shared_at == aware_earlier
    assert merged_b[0].shared_at == aware_earlier
