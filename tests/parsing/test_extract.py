"""链接 / 提取码抽取测试（含两个已修复的真实 bug 的回归测试）。"""

from __future__ import annotations

from pansearch.parsing.extract import excerpt, extract_from_text, html_to_text, page_title


def _hits(text: str):
    return extract_from_text(text, source="t", kind="websearch")


def test_basic_link_and_pwd():
    hits = _hits("资源：三体 链接 https://pan.baidu.com/s/1etZdVXAv3tJBuk42BpmujA 提取码: hvdw")
    assert len(hits) == 1
    assert hits[0].url == "https://pan.baidu.com/s/1etZdVXAv3tJBuk42BpmujA"
    assert hits[0].pwd == "hvdw"


def test_pwd_left_of_link():
    hits = _hits("提取码 a1b2 链接 https://pan.baidu.com/s/1QqWwEeRrTtYy")
    assert hits[0].pwd == "a1b2"


def test_pwd_does_not_leak_across_links():
    """回归：第 1 个链接的提取码绝不能串到第 2 个链接上。"""
    text = (
        "https://pan.baidu.com/s/1AAAAAAAAAAAA 提取码: aaaa "
        "另一个 https://pan.baidu.com/s/1BBBBBBBBBBBB"
    )
    hits = {h.url.split("/")[-1]: h.pwd for h in _hits(text)}
    assert hits["1AAAAAAAAAAAA"] == "aaaa"
    assert hits["1BBBBBBBBBBBB"] is None


def test_fullwidth_paren_not_swallowed_into_url():
    """回归：全角括号不能被吃进 URL。"""
    hits = _hits("https://pan.quark.cn/s/251cd20497e6（密码 8x2k）")
    assert hits[0].url == "https://pan.quark.cn/s/251cd20497e6"
    assert hits[0].pwd == "8x2k"


def test_pwd_in_url_query():
    hits = _hits("看看 https://pan.baidu.com/s/1CCCCCCCCCCC?pwd=zz99 吧")
    assert hits[0].pwd == "zz99"


def test_multiple_links_each_get_own_pwd():
    text = "https://pan.baidu.com/s/1BBBBBBBBBBB?pwd=1111 和 https://pan.baidu.com/s/1CCCCCCCCCCC?pwd=2222"
    hits = _hits(text)
    assert len(hits) == 2
    assert [h.pwd for h in hits] == ["1111", "2222"]


def test_duplicate_link_keeps_code_from_later_occurrence():
    """同一链接先裸贴、后面补 ?pwd= 时，去重不能把后补的提取码一起丢掉；已有码则保留第一个。"""
    text = (
        "https://pan.baidu.com/s/1EEEEEEEEEEE 稍后补码\n"
        "补：https://pan.baidu.com/s/1EEEEEEEEEEE?pwd=e5e5\n"
        "https://pan.quark.cn/s/251cd20497e6 提取码 aaaa\n"
        "https://pan.quark.cn/s/251cd20497e6 提取码 bbbb"
    )
    hits = _hits(text)
    assert [(h.url.rsplit("/", 1)[-1], h.pwd) for h in hits] == [
        ("1EEEEEEEEEEE", "e5e5"),
        ("251cd20497e6", "aaaa"),
    ]


def test_skips_unparseable_baidu_link():
    # share/link?shareid= 无法解析出 surl，无法验活也无法去重 -> 丢弃
    assert _hits("https://pan.baidu.com/share/link?shareid=123&uk=456") == []


def test_url_stops_at_cjk_text():
    """回归：URL 后面的中文不能被吃进链接。

    实测抓到过 https://drive.uc.cn/s/0b0352b237034我用夸克 这种坏链接。
    """
    hits = _hits("链接：https://drive.uc.cn/s/0b0352b237034我用夸克网盘分享了")
    assert hits[0].url == "https://drive.uc.cn/s/0b0352b237034"


def test_url_with_cjk_punctuation_suffix():
    hits = _hits("下载：https://pan.quark.cn/s/251cd20497e6。")
    assert hits[0].url == "https://pan.quark.cn/s/251cd20497e6"


def test_pwd_hint_fallback():
    hits = extract_from_text(
        "https://pan.baidu.com/s/1DDDDDDDDDDD", source="s", kind="pansou", pwd_hint="kkkk"
    )
    assert hits[0].pwd == "kkkk"


def test_html_to_text_and_title():
    html = "<html><head><title>三体 资源帖</title></head><body><p>链接<br>https://pan.baidu.com/s/1EEEEEEEEEE</p></body></html>"
    assert page_title(html) == "三体 资源帖"
    hits = extract_from_text(html_to_text(html), source="s", kind="t")
    assert len(hits) == 1


# ---------------------------------------------------------------- 展示用片段
LONG = (
    "🗄 Re：从零开始的异世界生活 第四季(2026） 1080p CR S04E01 - E16 内封简繁 Hiv "
    "描述：本剧改编自长月达平创作的同名轻小说 链接：https://pan.quark.cn/s/xxx "
    "另外本频道也收录 沙丘 2部 4K HDR 中字外挂字幕"
)


def test_excerpt_centers_on_subject_term():
    """回归：标题取消息前 300 字时，匹配词可能在后段，看起来像不相关。

    实测「沙丘 2」排第一的标题显示成「Re：从零开始的异世界生活…」。
    """
    out = excerpt(LONG, "沙丘 2", 80)
    assert "沙丘 2部" in out
    assert out.startswith("…"), "片段来自中段时应标出省略"


def test_excerpt_prefers_subject_over_earlier_weak_term():
    """回归：不能取"最早出现"的词 —— 「沙丘 2」的 "2" 会在 "2026" 里先命中。"""
    out = excerpt(LONG, "沙丘 2", 80)
    assert "Re：从零开始" not in out, "不该被 2026 里的 2 拉回开头"


def test_excerpt_uses_earliest_term_when_subject_absent():
    out = excerpt(LONG, "1080p 不存在", 80)
    assert "1080p" in out


def test_excerpt_falls_back_to_head_when_no_term_matches():
    out = excerpt(LONG, "完全不相关", 40)
    assert out.startswith("🗄 Re")
    assert out.endswith("…")


def test_excerpt_short_text_untouched():
    assert excerpt("沙丘 2部 4K", "沙丘", 80) == "沙丘 2部 4K"


def test_excerpt_handles_empty_inputs():
    assert excerpt(None, "沙丘") == ""
    assert excerpt("", "沙丘") == ""
    assert excerpt("x", None) == "x"


# ---------------------------------------------------------------- 分享路径过滤
def test_rejects_netdisk_login_and_download_pages():
    """回归：B 环抓到的内容页里，网盘主站的登录/下载地址会被当成"资源"。

    实测「三体」一次查询带进 10 条假阿里云盘（auth./member./open./applink）。
    """
    t = ("https://auth.aliyundrive.com https://member.aliyundrive.com "
         "https://open.aliyundrive.com https://www.aliyundrive.com/applink "
         "https://pan.baidu.com/disk/home")
    assert _hits(t) == []


def test_keeps_real_share_paths():
    got = {h.url for h in _hits(
        "https://www.aliyundrive.com/s/abcd1234 "
        "https://pan.baidu.com/share/init?surl=1AbCdEf "
        "https://cloud.189.cn/t/abc123 "
        "https://drive.uc.cn/s/abc123")}
    assert "https://www.aliyundrive.com/s/abcd1234" in got
    assert "https://cloud.189.cn/t/abc123" in got
    assert "https://drive.uc.cn/s/abc123" in got


# ---------------------------------------------------------------- 磁力抽取
def test_extracts_magnet_links():
    """回归：URL_RE 只匹配 http(s)，磁力链接一个都抽不出来。

    VST 音源 / 软件 / 影视的分享大量走磁力，之前所有磁力都只来自 PanSou 的 JSON。
    """
    t = "资源 magnet:?xt=urn:btih:0F0F45F06F13C55DF3384E4253FA6F69E99B73DF&dn=serum 完"
    hits = _hits(t)
    assert len(hits) == 1
    assert hits[0].url.startswith("magnet:?xt=urn:btih:0F0F45F06F13C55DF3384E4253FA6F69E99B73DF")


def test_magnet_and_netdisk_in_same_text():
    t = ("磁力：magnet:?xt=urn:btih:0F0F45F06F13C55DF3384E4253FA6F69E99B73DF "
         "网盘：https://pan.quark.cn/s/251cd20497e6 提取码 8x2k")
    got = {h.url.split(":")[0]: h.pwd for h in _hits(t)}
    assert got["magnet"] is None
    assert got["https"] == "8x2k"


def test_bare_infohash_is_not_a_link():
    """裸的 40 位 hash 不算链接，别误收。"""
    assert _hits("哈希 0F0F45F06F13C55DF3384E4253FA6F69E99B73DF 单独出现") == []


# ---------------------------------------------------------------- 裸域名链接（无 http://）
def test_extracts_scheme_less_netdisk_link():
    """回归：B 站评论 / 贴吧楼中楼 / TG 消息里大量写 "pan.baidu.com/s/xxx 提取码:xxxx"，
    而 URL_RE 只认带协议的形态 —— 这部分链接此前一条都抽不出来。"""
    hits = _hits("置顶：链接 pan.baidu.com/s/1abcdefghij 提取码：k3m9")
    assert len(hits) == 1
    assert hits[0].url == "https://pan.baidu.com/s/1abcdefghij"
    assert hits[0].pwd == "k3m9"


def test_scheme_less_does_not_duplicate_full_url():
    """同一个链接带协议出现时，不能被裸域名规则再抽一遍。"""
    hits = _hits("https://pan.baidu.com/s/1abcdefghij 提取码：k3m9")
    assert len(hits) == 1


def test_scheme_less_ignores_non_netdisk_hosts():
    """只给已知网盘域名补 http://：普通域名不能被当成资源链接。"""
    assert _hits("看 www.bilibili.com/video/BV1xx 和 github.com/foo/bar") == []


def test_scheme_less_covers_other_pan_types():
    got = {h.url: h.pwd for h in _hits(
        "夸克 pan.quark.cn/s/251cd20497e6 提取码 8x2k；115 115.com/s/abcdefg 去广告")}
    assert got.get("https://pan.quark.cn/s/251cd20497e6") == "8x2k"
    assert "https://115.com/s/abcdefg" in got, "中文随后出现时不能把中文吃进 URL"


def test_scheme_less_in_comment_like_text():
    """评论常写成 "链接:pan.baidu.com/s/xxx 提取码: abcd"，冒号与空格混排。"""
    hits = _hits("链接:pan.baidu.com/s/1ZZZzzz999 提取码: abcd —— 自取")
    assert len(hits) == 1
    assert hits[0].pwd == "abcd"


# ---------------------------------------------------------------- 提取码抗误报与配对回归
def test_bare_year_and_format_tags_not_captured_as_pwd():
    """回归：(2024) / [FLAC] / [HEVC] 绝不能当提取码挂到链接上。"""
    assert _hits("沙丘2 (2024) https://pan.quark.cn/s/abc123")[0].pwd is None
    assert _hits("周杰伦 [FLAC] https://pan.baidu.com/s/1abcdef")[0].pwd is None
    assert _hits("https://pan.baidu.com/s/1abcdef [FLAC]")[0].pwd is None
    assert _hits("https://pan.quark.cn/s/abc123 (2024)")[0].pwd is None
    assert _hits("https://pan.quark.cn/s/abc123 [HEVC]")[0].pwd is None


def test_pwd_adjacent_to_cjk_extracted():
    """回归："提取码:abcd复制这段内容" 里末尾 \\b 会在中文处失效。"""
    hits = _hits("https://pan.baidu.com/s/1abcdef 提取码:abcd复制这段内容")
    assert len(hits) == 1
    assert hits[0].pwd == "abcd"


def test_english_code_words_do_not_false_trigger_pwd():
    """回归：LeetCode / VS Code / Source Code 后的数字绝不能被当提取码。"""
    for text in (
        "LeetCode 1024 刷题 https://pan.quark.cn/s/abc123",
        "VS Code 2024 安装包 https://pan.quark.cn/s/abc123",
        "Source Code 1024 https://pan.quark.cn/s/abc123",
    ):
        hits = _hits(text)
        assert len(hits) == 1
        assert hits[0].pwd is None, text


def test_overlapping_explicit_and_bare_pwd_does_not_leak():
    """回归："提取码(abcd)" 同时命中 PWD_RE 和 BARE_PWD_RE，旧实现会串给下一条链接。"""
    text = (
        "https://pan.baidu.com/s/1AAAAAAAAAAA 提取码(abcd) "
        "另一个 https://pan.baidu.com/s/1BBBBBBBBBBB"
    )
    by_surl = {h.url.rsplit("/", 1)[-1]: h.pwd for h in _hits(text)}
    assert by_surl["1AAAAAAAAAAA"] == "abcd"
    assert by_surl["1BBBBBBBBBBB"] is None


def test_explicit_pwd_beats_closer_bare_pwd():
    text = "https://pan.baidu.com/s/1AAAAAAAAAAA (z9x8) 提取码: k3m9"
    hits = _hits(text)
    assert len(hits) == 1
    assert hits[0].pwd == "k3m9"


def test_bare_pwd_requires_close_right_of_link_window():
    # 紧贴右侧（≤25 字符）有效
    assert _hits("https://pan.quark.cn/s/abc123 (k3m9)")[0].pwd == "k3m9"
    # 链接左侧的裸括号绝不配对（即使不是年份）
    assert _hits("沙丘2 (k3m9) https://pan.quark.cn/s/abc123")[0].pwd is None
    # 超过 25 字符的远距裸括号不配对
    far = "https://pan.quark.cn/s/abc123 " + "这是一段比较长的无关说明文字内容" * 2 + " (k3m9)"
    assert _hits(far)[0].pwd is None


def test_magnet_and_direct_excluded_from_pwd_pairing():
    """磁力与直链不参与提取码配对，也不会从相邻网盘链接偷走提取码。"""
    mag = "magnet:?xt=urn:btih:0F0F45F06F13C55DF3384E4253FA6F69E99B73DF"
    # 磁力夹在网盘链接与提取码之间时，提取码仍归网盘链接而非磁力
    text = f"https://pan.baidu.com/s/1AAAAAAAAAAA {mag} 提取码: k3m9"
    by_scheme = {h.url.split(":")[0]: h.pwd for h in _hits(text)}
    assert by_scheme["magnet"] is None
    assert by_scheme["https"] == "k3m9"

    # 直链与磁力即使传入 pwd_hint 也不挂提取码
    direct_hits = extract_from_text(
        f"https://arxiv.org/abs/2401.00001 {mag} (k3m9)",
        source="s", kind="forum", pwd_hint="abcd",
    )
    assert len(direct_hits) == 2
    assert all(h.pwd is None for h in direct_hits)


def test_parse_time_public_and_alias():
    from datetime import datetime, timezone

    from pansearch.parsing import parse_time
    from pansearch.parsing.extract import _parse_time

    assert _parse_time is parse_time
    dt = parse_time("2025-06-15T12:00:00Z")
    assert dt == datetime(2025, 6, 15, 12, 0, tzinfo=timezone.utc)
    assert parse_time("2025-06-15") == datetime(2025, 6, 15, 0, 0)
    assert parse_time("2025/06/15") == datetime(2025, 6, 15, 0, 0)
    assert parse_time(dt) is dt
    assert parse_time(None) is None
    assert parse_time("not-a-date") is None


def test_excerpt_traditional_simplified_parity():
    """回归：长帖里繁体「周傑倫」必须能被简体查询「周杰伦」定位到。"""
    trad_post = "頻道公告與置頂介紹文字 " * 15 + "周傑倫 無損音樂全集 FLAC 24bit"
    out = excerpt(trad_post, "周杰伦", 60)
    assert "周傑倫" in out
    assert out.startswith("…")

    simp_post = "频道公告与置顶介绍文字 " * 15 + "周杰伦 无损音乐全集 FLAC 24bit"
    out2 = excerpt(simp_post, "周傑倫", 60)
    assert "周杰伦" in out2

    # 含 NFKC 变长字符（如多个省略号 …）时也能准确定位
    nfkc_post = "前面有很多省略号………" * 12 + "周傑倫 精選輯"
    out3 = excerpt(nfkc_post, "周杰伦", 40)
    assert "周傑倫" in out3

