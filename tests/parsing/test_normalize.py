"""链接解析 / 提取码 / 归一化 的单元测试。"""

from __future__ import annotations

import pytest

from pansearch.core.models import PanType
from pansearch.parsing.normalize import (
    detect_pan_type,
    normalize_url,
    parse_baidu,
    pwd_from_url,
    resource_key,
    strip_leading_one,
)


def test_parse_baidu_query_pwd():
    assert parse_baidu("https://pan.baidu.com/s/1AbCdEf?pwd=1234") == ("1AbCdEf", "1234")


def test_parse_baidu_fragment_pwd():
    assert parse_baidu("https://pan.baidu.com/s/1AbCdEf#1234") == ("1AbCdEf", "1234")


def test_parse_baidu_share_init():
    surl, pwd = parse_baidu("https://pan.baidu.com/share/init?surl=1XyZ_ab")
    assert surl == "1XyZ_ab"
    assert pwd is None


def test_parse_baidu_url_encoded():
    surl, _ = parse_baidu("https://pan.baidu.com%2Fs%2F1AbCdEf")
    assert surl == "1AbCdEf"


def test_parse_baidu_no_pwd():
    assert parse_baidu("https://pan.baidu.com/s/1AbCdEf") == ("1AbCdEf", None)


def test_strip_leading_one():
    # 百度 API 的 surl 要去掉开头那个 1（用错会得到恒为 2 的假阳性）
    assert strip_leading_one("1etZdVXAv3tJBuk42BpmujA") == "etZdVXAv3tJBuk42BpmujA"
    assert strip_leading_one("abc") == "abc"
    assert strip_leading_one("1") == "1"  # 不能变成空串


def test_detect_pan_type():
    cases = {
        "https://pan.baidu.com/s/1abc": PanType.BAIDU,
        "https://yun.baidu.com/s/1abc": PanType.BAIDU,
        "https://pan.quark.cn/s/deadbeef": PanType.QUARK,
        "https://www.alipan.com/s/xyz": PanType.ALIYUN,
        "https://115cdn.com/s/swwybvp3zs4?password=g2b0": PanType.P115,
        "https://pan.xunlei.com/s/VO0wkjS2": PanType.XUNLEI,
        "https://cloud.189.cn/t/UVfMFje2IRRn": PanType.TIANYI,
        "https://123pan.com/s/7Tx1jv-JwP7v?pwd=xoxo": PanType.P123,
        "https://drive.uc.cn/s/8355afb5e73f4": PanType.UC,
        "magnet:?xt=urn:btih:abc": PanType.MAGNET,
        "https://example.com/x": PanType.OTHER,
    }
    for url, expected in cases.items():
        assert detect_pan_type(url) is expected, url


def test_detect_pan_type_no_substring_false_positive():
    # 不能把 "notpan.baidu.com.evil.com" 当成百度网盘
    assert detect_pan_type("https://pan.baidu.com.evil.com/s/1abc") is PanType.OTHER


def test_pwd_from_url():
    assert pwd_from_url("https://115cdn.com/s/x?password=g2b0") == "g2b0"
    assert pwd_from_url("https://pan.baidu.com/s/1abc?pwd=9z8y") == "9z8y"
    assert pwd_from_url("https://pan.baidu.com/s/1abc#9z8y") == "9z8y"
    assert pwd_from_url("https://pan.baidu.com/s/1abc") is None
    # 太短/太长的都不是提取码
    assert pwd_from_url("https://pan.baidu.com/s/1abc?pwd=abc") is None


def test_normalize_url_strips_query():
    assert normalize_url(PanType.BAIDU, "https://pan.baidu.com/s/1abc?pwd=1234", "1abc", "1234") == (
        "https://pan.baidu.com/s/1abc"
    )
    assert normalize_url(PanType.QUARK, "https://pan.quark.cn/s/abc?x=1", None, None) == (
        "https://pan.quark.cn/s/abc"
    )


def test_resource_key_magnet_case_insensitive():
    a = resource_key(PanType.MAGNET, "magnet:?xt=urn:btih:ABC123&dn=x", None)
    b = resource_key(PanType.MAGNET, "magnet:?xt=urn:btih:abc123&dn=y", None)
    assert a == b


def test_resource_key_baidu_uses_surl():
    assert resource_key(PanType.BAIDU, "https://pan.baidu.com/s/1abc?pwd=1", "1abc") == "baidu:1abc"


# ---------------------------------------------------------------- 畸形 URL 稳健性
# urlsplit 对 netloc 里带全角字符的 URL 会抛
#   ValueError: netloc '...' contains invalid characters under NFKC normalization
# 这些 URL 来自外部数据（聚合引擎 JSON / 抓到的页面），一个坏链接就能把整个
# 数据源的结果带走 —— 所以所有解析函数都必须不抛异常。
NFKC_BAD_URLS = [
    "http://|file|电影：2026.mkv|2260",       # 全角冒号
    "http://a：b/x",
    "magnet://|file|测试：片名|123",
    "http://a＠b/x",                          # 全角 @
    "http://a／b/x",                          # 全角斜杠
]


@pytest.mark.parametrize("url", NFKC_BAD_URLS)
def test_detect_pan_type_never_raises(url):
    assert detect_pan_type(url) in set(PanType)


@pytest.mark.parametrize("url", NFKC_BAD_URLS)
def test_all_parsers_survive_malformed_urls(url):
    from pansearch.verify.base import path_id

    pwd_from_url(url)                       # 不抛即通过
    parse_baidu(url)
    path_id(url)
    normalize_url(PanType.OTHER, url, None, None)
    resource_key(PanType.OTHER, url, None)


def test_safe_urlsplit_falls_back_gracefully():
    from pansearch.parsing.normalize import safe_hostname, safe_urlsplit

    assert safe_hostname("http://a：b/x") == ""
    split = safe_urlsplit("http://a：b/x")
    assert split.path                      # 退化成 path，但拿到了内容
    assert safe_urlsplit(None).path == ""  # type: ignore[arg-type]


def test_safe_hostname_normal_case():
    from pansearch.parsing.normalize import safe_hostname

    assert safe_hostname("https://Pan.Baidu.com/s/1abc") == "pan.baidu.com"


# ---------------------------------------------------------------- 公开 API 直链与去重
@pytest.mark.parametrize(
    "url",
    [
        "https://directory.doabooks.org/handle/20.500.12854/136739",
        "https://library.oapen.org/handle/20.500.12657/12345",
        "https://figshare.com/articles/dataset/demo/123456",
        "https://zenodo.org/records/123456",
        "https://commons.datacite.org/doi.org/10.1234/demo",
        "https://archive.org/details/some_book",
        "https://europepmc.org/article/MED/123456",
        "https://zh.wikisource.org/wiki/%E8%AB%96%E8%AA%9E",
        "https://journals.plos.org/plosone/article?id=10.1371/journal.pone.0001",
        "https://osf.io/abcde/",
        "https://doaj.org/article/abcdef123456",
        "https://yts.mx/movies/dune-2021",
        "https://yts.lt/movies/dune-2021",
    ],
)
def test_detect_pan_type_active_api_hosts(url):
    assert detect_pan_type(url) is PanType.DIRECT


def test_every_enabled_api_entry_survives_build_resources():
    """配置完整性回归：config/apis.yaml 里每一条 enabled API 都必须进入结果（PanType.DIRECT），
    不能在 dedupe.build_resources 里被当成 PanType.OTHER 静默丢弃。"""
    import re
    from pathlib import Path
    from urllib.parse import urlsplit

    import yaml

    from pansearch.core.models import RawHit
    from pansearch.parsing.dedupe import build_resources

    cfg_path = Path(__file__).resolve().parents[2] / "config" / "apis.yaml"
    data = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    enabled = [api for api in data.get("apis", []) if api.get("enabled", True)]
    assert enabled

    for api in enabled:
        tpl = api.get("link_template")
        if tpl:
            sample_url = re.sub(r"\{[^}]+\}", "sample123", tpl)
        else:
            sp = urlsplit(api["url"])
            sample_url = f"{sp.scheme}://{sp.netloc}/item/sample123"
        hit = RawHit(
            source=f"api:{api['name']}",
            kind="api",
            url=sample_url,
            title=f"Sample result from {api['name']}",
        )
        resources = build_resources([hit])
        assert len(resources) == 1, f"API {api['name']} ({sample_url}) was dropped!"
        assert resources[0].pan_type is PanType.DIRECT, api["name"]


def test_build_resources_api_fallback_rules():
    from pansearch.core.models import RawHit
    from pansearch.parsing.dedupe import build_resources

    # 未知域名的 http(s) API 命中升级为 PanType.DIRECT（例如 datacite 指向任意出版商）
    ok = build_resources([
        RawHit(source="api:datacite", kind="api", url="https://publisher.example.org/paper/42", title="Paper"),
    ])
    assert len(ok) == 1
    assert ok[0].pan_type is PanType.DIRECT

    # 非 http(s)、畸形 URL、或非 api 来源的未知域名依然丢弃
    dropped = build_resources([
        RawHit(source="api:bad", kind="api", url="ftp://publisher.example.org/paper/42", title="FTP"),
        RawHit(source="api:bad2", kind="api", url="http://a：b/x", title="Malformed"),
        RawHit(source="web", kind="websearch", url="https://publisher.example.org/paper/42", title="Web"),
    ])
    assert dropped == []


def test_direct_url_preserves_query_identity():
    """PLOS / libgen 等直链用 query 参数区分条目，归一化和去重键不能把 query 截掉。"""
    u1 = "https://journals.plos.org/plosone/article?id=10.1371/journal.pone.0001"
    u2 = "https://journals.plos.org/plosone/article?id=10.1371/journal.pone.0002"
    assert normalize_url(PanType.DIRECT, u1, None, None) == u1
    assert resource_key(PanType.DIRECT, u1, None) != resource_key(PanType.DIRECT, u2, None)


# ---------------------------------------------------------------- 提取码正则与过滤
def test_pwd_extraction_cjk_boundary_and_ascii_guards():
    from pansearch.parsing.normalize import find_pwd, is_bare_pwd

    # 中文紧贴在 4 位码后面时也能抽出
    assert find_pwd("提取码:abcd复制这段内容") == "abcd"
    assert find_pwd("密码：k3m9请尽快保存") == "k3m9"
    assert pwd_from_url("https://pan.baidu.com/s/1abc?pwd=abcd复制") == "abcd"

    # 英文词尾含 code 或裸 code 后无分隔符绝不误抓
    assert find_pwd("LeetCode 1024 刷题指南") is None
    assert find_pwd("LeetCode: 1024 刷题指南") is None
    assert find_pwd("VS Code 2024 安装包") is None
    assert find_pwd("Source Code 1024") is None
    assert find_pwd("password1234") is None

    # 显式分隔符的 code / pwd 正常命中
    assert find_pwd("access code: a1b2") == "a1b2"
    assert find_pwd("code=9z8y") == "9z8y"
    assert find_pwd("pwd: k3m9") == "k3m9"
    assert find_pwd("passcode=8x2k") == "8x2k"

    # 裸括号里的年份 / 常见 4 字符媒体标签拦截，显式提取码不受影响
    for non_pwd in ("1999", "2024", "2030", "FLAC", "x264", "x265", "HEVC",
                    "1080", "2160", "720p", "epub", "mobi", "azw3", "BDMV",
                    "H264", "H265", "mp4a", "ALAC", "Opus", "hdr1", "webd", "ac30"):
        assert not is_bare_pwd(non_pwd), non_pwd
        assert find_pwd(f"资源 ({non_pwd})") is None
        assert find_pwd(f"资源 [{non_pwd}]") is None

    assert is_bare_pwd("k3m9")
    assert find_pwd("资源 (k3m9)") == "k3m9"
    assert find_pwd("提取码: 2024") == "2024"


def test_parsing_layer_is_pure_python():
    """红线：src/pansearch/parsing/ 必须 100% 纯 Python（零 sqlite3 / httpx 导入）。"""
    import ast
    from pathlib import Path

    parsing_dir = Path(__file__).resolve().parents[2] / "src" / "pansearch" / "parsing"
    forbidden = {"sqlite3", "httpx"}
    for py_file in parsing_dir.glob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in forbidden, f"{py_file.name} imports {alias.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] not in forbidden, f"{py_file.name} imports {node.module}"


def test_new_pan_types_and_asmr_direct_hosts():
    from pansearch.parsing.normalize import fast_classify_url, looks_like_share
    from pansearch.parsing.query import parse_query

    pan_cases = [
        ("https://yun.139.com/shareweb/#/w/i/2i5c7ABC", PanType.MOBILE, True),
        ("https://caiyun.139.com/m/i?1A5Cxyz", PanType.MOBILE, True),
        ("https://guangyapan.com/box/share/abc123", PanType.GUANGYA, True),
        ("https://wwi.lanzout.com/iAbCd1234", PanType.LANZOU, True),
        ("https://pan.lanzouq.com/b0123abcd", PanType.LANZOU, True),
        ("https://url12.ctfile.com/f/123456-789012-abcd", PanType.CTFILE, True),
        ("https://www.123pan.cn/s/abc-xyz", PanType.P123, True),
        ("https://1840976528.share.123pan.cn/123pan/cHCOTd-3dzP", PanType.P123, True),
        ("https://www.123592.com/s/abc-xyz", PanType.P123, True),
        ("https://115vod.com/s/sw12345", PanType.P115, True),
        ("https://asmr.one/work/RJ254160", PanType.DIRECT, True),
        ("https://asmr-200.com/work/RJ01012345", PanType.DIRECT, True),
        ("https://www.dlsite.com/home/work/=/product_id/RJ254160.html", PanType.DIRECT, True),
        ("https://freesound.org/s/12345/", PanType.DIRECT, True),
        ("https://librivox.org/search?title=dune", PanType.DIRECT, True),
        ("https://hal.science/hal-01234567", PanType.DIRECT, True),
    ]
    for url, expected, share_ok in pan_cases:
        assert detect_pan_type(url) is expected, url
        assert looks_like_share(expected, url) is share_ok, url
        # fast_classify_url 必须与 detect_pan_type / resource_key / normalize_url 保持一致
        pan, _surl, key, norm_url = fast_classify_url(url)
        assert pan is expected, url
        if key is not None:
            assert key == resource_key(pan, url, None), url
            assert norm_url == normalize_url(pan, url, None, None), url

    # 蓝奏云非分享页不误判为分享链接
    assert looks_like_share(PanType.LANZOU, "https://www.lanzoux.com/account.php") is False

    # 内联 pan: 操作符覆盖全部新增网盘别名
    pq = parse_query("ASMR pan:mobile,guangya,lanzou,ctfile")
    assert set(pq.include_pans) == {PanType.MOBILE, PanType.GUANGYA, PanType.LANZOU, PanType.CTFILE}
    pq_cn = parse_query("软件 pan:移动,蓝奏,城通,光鸭")
    assert set(pq_cn.include_pans) == {PanType.MOBILE, PanType.LANZOU, PanType.CTFILE, PanType.GUANGYA}


def test_lanzou_bare_domain_and_doc_overseas_ed2k_types():
    from pansearch.parsing.extract import extract_from_text
    from pansearch.parsing.normalize import fast_classify_url, looks_like_share
    from pansearch.parsing.query import parse_query

    cases = [
        ("https://pan.lanzou.com/b44314", PanType.LANZOU, True),
        ("https://www.kdocs.cn/l/souw8gzz7L5t", PanType.DOC, True),
        ("https://docs.qq.com/sheet/DWFFJYWRkaVhScVhx", PanType.DOC, True),
        ("https://docs.qq.com/form/page/DWFxxx", PanType.DOC, False),
        ("https://drive.google.com/drive/folders/1GEtOZF9vtB_53w1PKn5Y7vaXDlt1z6AY", PanType.GDRIVE, True),
        ("https://drive.google.com/file/d/1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs/view", PanType.GDRIVE, True),
        ("https://1drv.ms/u/s!Apkr97o6RyTXoETk7O3s6MIA-qs6", PanType.ONEDRIVE, True),
        ("https://mega.nz/#F!UWJlgAIB!9FkN8nYV-d2yET1VE6HhUA", PanType.MEGA, True),
        ("https://mega.nz/file/AbCdEfGh#SecretKey1234", PanType.MEGA, True),
        ("ed2k://|file|Dune.2024.mkv|12345678|0123456789ABCDEF0123456789ABCDEF|/", PanType.ED2K, True),
    ]
    for url, expected, share_ok in cases:
        assert detect_pan_type(url) is expected, url
        assert looks_like_share(expected, url) is share_ok, url
        pan, _surl, key, norm_url = fast_classify_url(url)
        assert pan is expected, url
        if key is not None:
            assert key == resource_key(pan, url, None)
            assert norm_url == normalize_url(pan, url, None, None)

    # Mega 必须保留 #fragment 解密密钥
    mega_u = "https://mega.nz/file/AbCdEfGh#SecretKey1234"
    assert normalize_url(PanType.MEGA, mega_u, None, None) == mega_u
    assert resource_key(PanType.MEGA, mega_u, None) == "mega:AbCdEfGh"

    # ed2k 抽取与 MD4 去重键
    txt = "老资源 ed2k://|file|Movie.mkv|999|0123456789ABCDEF0123456789ABCDEF|/ 和 pan.lanzou.com/b44314"
    hits = extract_from_text(txt, source="test", kind="tg")
    assert {detect_pan_type(h.url) for h in hits} == {PanType.ED2K, PanType.LANZOU}
    assert resource_key(PanType.ED2K, hits[0].url, None) == "ed2k:0123456789abcdef0123456789abcdef"

    pq = parse_query("资源 pan:doc,gdrive,onedrive,mega,ed2k")
    assert set(pq.include_pans) == {PanType.DOC, PanType.GDRIVE, PanType.ONEDRIVE, PanType.MEGA, PanType.ED2K}


def test_mobile139_fragment_mega_bang_and_encoded_cjk_cleanup():
    """回归：移动139 #fragment 保留不折叠、Mega/OneDrive 叹号不被截断、URL 编码中文访问码自动清理。"""
    from pansearch.parsing.extract import extract_from_text
    from pansearch.parsing.normalize import fast_classify_url, pwd_from_url

    # 1. 移动云盘两条不同 #/w/i/<id> 绝不能折叠成同一个 mobile:yun.139.com/shareweb
    u1 = "https://yun.139.com/shareweb/#/w/i/2i5hQ3A9zXY"
    u2 = "https://yun.139.com/shareweb/#/w/i/2i5hQ3B8kMN"
    assert normalize_url(PanType.MOBILE, u1, None, None) == u1
    assert normalize_url(PanType.MOBILE, u2, None, None) == u2
    assert resource_key(PanType.MOBILE, u1, None) == "mobile:2i5hQ3A9zXY"
    assert resource_key(PanType.MOBILE, u2, None) == "mobile:2i5hQ3B8kMN"
    assert fast_classify_url(u1)[2] is None  # 走完整归一化路径而非快路径

    # 2. Mega #F!id!key 与 OneDrive 1drv.ms/u/s!xxx 在正文抽取时保留 !
    text = (
        "资料1: https://mega.nz/#F!UWJlgAIB!9FkN8nYV-d2yET1VE6HhUA! "
        "资料2: https://1drv.ms/u/s!Apkr97o6RyTXoETk7O3s6MIA-qs6"
    )
    hits = extract_from_text(text, source="test", kind="tg")
    urls = {h.url for h in hits}
    assert "https://mega.nz/#F!UWJlgAIB!9FkN8nYV-d2yET1VE6HhUA" in urls
    assert "https://1drv.ms/u/s!Apkr97o6RyTXoETk7O3s6MIA-qs6" in urls

    # 3. URL 编码或裸 Unicode 中文尾巴自动剥离并抽取访问码
    dirty = "https://cloud.189.cn/t/NzQrA33y2Yf2%EF%BC%88%E8%AE%BF%E9%97%AE%E7%A0%81%EF%BC%9A7cf6%EF%BC%89"
    assert normalize_url(PanType.TIANYI, dirty, None, None) == "https://cloud.189.cn/t/NzQrA33y2Yf2"
    assert resource_key(PanType.TIANYI, dirty, None) == "tianyi:cloud.189.cn/t/NzQrA33y2Yf2"
    assert pwd_from_url(dirty) == "7cf6"

    dirty_raw = "https://cloud.189.cn/t/ZFFRj2YNNZRr（访问码：69ln）"
    assert normalize_url(PanType.TIANYI, dirty_raw, None, None) == "https://cloud.189.cn/t/ZFFRj2YNNZRr"
    assert resource_key(PanType.TIANYI, dirty_raw, None) == "tianyi:cloud.189.cn/t/ZFFRj2YNNZRr"
    assert pwd_from_url(dirty_raw) == "69ln"
    assert fast_classify_url(dirty_raw)[2] is None

    # 4. 新增公开 API 直链域名
    for direct_u in (
        "https://huggingface.co/datasets/rajpurkar/squad",
        "https://modelscope.cn/models/Qwen/Qwen4-35B-A3B",
        "https://civitai.com/models/16014",
        "https://www.npmjs.com/package/react",
        "https://crates.io/crates/tokio",
    ):
        assert detect_pan_type(direct_u) is PanType.DIRECT

    # 5. build_resources 端到端必须从 % 编码 / 原始中文后缀中抽回密码，绝不静默丢码
    from pansearch.core.models import RawHit
    from pansearch.parsing.dedupe import build_resources
    from pansearch.parsing.normalize import looks_like_share

    (r_enc,) = build_resources([RawHit(source="t", kind="tg", url=dirty)])
    assert r_enc.url == "https://cloud.189.cn/t/NzQrA33y2Yf2"
    assert r_enc.pwd == "7cf6"
    (r_raw,) = build_resources([RawHit(source="t", kind="tg", url=dirty_raw)])
    assert r_raw.url == "https://cloud.189.cn/t/ZFFRj2YNNZRr"
    assert r_raw.pwd == "69ln"

    # 6. 百度 /share/init?surl=<bare> 自动补回开头 '1'；yun.baidu.com/s/ 正常识别；零宽空格 %E2%80%8B 被剥离
    assert parse_baidu("https://pan.baidu.com/share/init?surl=Xy0iU5C7L2849cPm0NUldg") == ("1Xy0iU5C7L2849cPm0NUldg", None)
    assert parse_baidu("http://yun.baidu.com/s/1kUSTZkr") == ("1kUSTZkr", None)
    assert normalize_url(PanType.QUARK, "https://pan.quark.cn/s/abc123456%E2%80%8B", None, None) == "https://pan.quark.cn/s/abc123456"

    # 7. 天翼 /web/share?code= 归一为 /t/<code>；截断无 ID 的空入口被 looks_like_share 拦截
    ty_web = "https://cloud.189.cn/web/share?code=NzQrA33y2Yf2"
    assert looks_like_share(PanType.TIANYI, ty_web) is True
    assert normalize_url(PanType.TIANYI, ty_web, None, None) == "https://cloud.189.cn/t/NzQrA33y2Yf2"
    assert resource_key(PanType.TIANYI, ty_web, None) == "tianyi:cloud.189.cn/t/NzQrA33y2Yf2"
    assert looks_like_share(PanType.TIANYI, "https://cloud.189.cn/web/share") is False
    assert looks_like_share(PanType.MOBILE, "https://yun.139.com/shareweb/") is False
    assert looks_like_share(PanType.QUARK, "https://pan.quark.cn/s/") is False
    assert resource_key(PanType.MOBILE, "https://caiyun.139.com/m/i?1A5Cxyz", None) == "mobile:1A5Cxyz"

    # 8. looks_like_share 拦截裸 /share 与 /share/home 等非分享入口；移动云盘剥离 URL 编码/裸中文提取码尾巴
    for non_share_pan, non_share_u in (
        (PanType.BAIDU, "https://pan.baidu.com/share/home"),
        (PanType.BAIDU, "https://pan.baidu.com/share"),
        (PanType.QUARK, "https://pan.quark.cn/share"),
        (PanType.ALIYUN, "https://www.alipan.com/share"),
        (PanType.GUANGYA, "https://guangyapan.com/share"),
    ):
        assert looks_like_share(non_share_pan, non_share_u) is False, non_share_u
    assert looks_like_share(PanType.GUANGYA, "https://guangyapan.com/box/share/abc12345") is True
    assert looks_like_share(PanType.GUANGYA, "https://guangyapan.com/share/abc12345") is True

    mob_dirty_raw = "https://yun.139.com/shareweb/#/w/i/2i5hQ3A9zXY（提取码：ab12）"
    mob_dirty_enc = "https://yun.139.com/shareweb/#/w/i/2i5hQ3A9zXY%EF%BC%88%E6%8F%90%E5%8F%96%E7%A0%81%EF%BC%9Acd34%EF%BC%89"
    assert normalize_url(PanType.MOBILE, mob_dirty_raw, None, None) == "https://yun.139.com/shareweb/#/w/i/2i5hQ3A9zXY"
    assert normalize_url(PanType.MOBILE, mob_dirty_enc, None, None) == "https://yun.139.com/shareweb/#/w/i/2i5hQ3A9zXY"
    assert pwd_from_url(mob_dirty_raw) == "ab12"
    assert pwd_from_url(mob_dirty_enc) == "cd34"
    (mob_res,) = build_resources([RawHit(source="t", kind="tg", url=mob_dirty_enc)])
    assert mob_res.url == "https://yun.139.com/shareweb/#/w/i/2i5hQ3A9zXY"
    assert mob_res.pwd == "cd34"
    assert mob_res.key == "mobile:2i5hQ3A9zXY"

    # 9. 移动139 / 天翼含 %20 空格或英文括号 '(' 的中文尾巴也要干净剥离，不残留 %20 或 '('
    mob_space_enc = "https://yun.139.com/shareweb/#/w/i/2i5hQ3A9zXY%20%EF%BC%88%E6%8F%90%E5%8F%96%E7%A0%81%EF%BC%9Aef56%EF%BC%89"
    mob_ascii_paren = "https://yun.139.com/shareweb/#/w/i/2i5hQ3A9zXY(提取码:gh78)"
    ty_ascii_paren = "https://cloud.189.cn/t/AbCdEfGhIjKl(访问码:1234)"
    assert normalize_url(PanType.MOBILE, mob_space_enc, None, None) == "https://yun.139.com/shareweb/#/w/i/2i5hQ3A9zXY"
    assert normalize_url(PanType.MOBILE, mob_ascii_paren, None, None) == "https://yun.139.com/shareweb/#/w/i/2i5hQ3A9zXY"
    assert normalize_url(PanType.TIANYI, ty_ascii_paren, None, None) == "https://cloud.189.cn/t/AbCdEfGhIjKl"
    assert pwd_from_url(mob_space_enc) == "ef56"
    assert pwd_from_url(mob_ascii_paren) == "gh78"
    assert pwd_from_url(ty_ascii_paren) == "1234"

    # 10. 站点摘要中被省略号截断的残缺链接（... / …）必须拦截，单英文句点正常剥离
    assert looks_like_share(PanType.BAIDU, "https://pan.baidu.com/s/1bjvY...") is False
    assert looks_like_share(PanType.QUARK, "https://pan.quark.cn/s/4b9db942bd9b...") is False
    assert looks_like_share(PanType.BAIDU, "https://pan.baidu.com/s/1bjvY…") is False
    snippet = (
        "残缺1 https://pan.baidu.com/s/1bjvY... "
        "残缺2 https://pan.quark.cn/s/4b9db942bd9b… "
        "完整 https://pan.quark.cn/s/9445de02f924."
    )
    extracted_urls = [h.url for h in extract_from_text(snippet, source="dyyjpro", kind="forum")]
    assert extracted_urls == ["https://pan.quark.cn/s/9445de02f924"]
