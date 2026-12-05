"""多网盘验活器 + 失效剔除 的测试（MockTransport，完全离线）。

锁住的实测结论：
  夸克     code 0=存活 / 41006=不存在 / HTTP 404=不存在（**不校验提取码**）
  阿里     200 无 code=存活 / code NotFound.ShareLink=不存在
  115      state true=存活 / 4100012=需码 / 4100008=码错 / 990002=不存在（**校验提取码**）
  天翼     <shareVO>=存活 / ShareInfoNotFound=不存在
  迅雷/UC/123/PikPay/磁力 -> unsupported（**≠ 有效**）
"""

from __future__ import annotations

import httpx
import pytest

from pansearch.parsing.dedupe import build_resources
from pansearch.core.models import RawHit, Status
from pansearch.verify.cache import VerifyCache
from pansearch.verify import VerifierPool, path_id, prune


def make_resource(url: str, pwd: str | None = None):
    res = build_resources([RawHit(source="t", kind="t", url=url, pwd=pwd)])
    assert res, f"链接未被识别: {url}"
    return res[0]


# ---------------------------------------------------------------- path_id
@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://pan.quark.cn/s/cc1cb432f2cf", "cc1cb432f2cf"),
        ("https://www.alipan.com/s/BxHcDJNyfA3", "BxHcDJNyfA3"),
        ("https://www.aliyundrive.com/s/LFQNsMHnisJ", "LFQNsMHnisJ"),
        # 阿里链接可能带子路径，必须取 /s/ 之后那一段而不是最后一段
        ("https://www.alipan.com/s/KsnHinF22tu/folder/6604c6b87bfa", "KsnHinF22tu"),
        ("https://115cdn.com/s/swwfcbh3wrb", "swwfcbh3wrb"),
        ("https://115.com/s/swzjt593ztd", "swzjt593ztd"),
        ("https://cloud.189.cn/t/Vba2UbQ3myMv", "Vba2UbQ3myMv"),
    ],
)
def test_path_id(url, expected):
    assert path_id(url) == expected


# ---------------------------------------------------------------- pool 搭建
def make_pool(tmp_path, handler):
    pool = VerifierPool(
        cfg={"cache_ttl_hours": 6, "retries": 0, "concurrency": 4, "timeout": 5},
        cache=VerifyCache(tmp_path / "c.sqlite3"),
    )
    return pool


async def run_with(pool, request_handler, resource):
    await pool.__aenter__()
    await pool._client.aclose()
    await pool.baidu._client.aclose()
    pool._client = httpx.AsyncClient(transport=httpx.MockTransport(request_handler))
    pool.baidu._client = httpx.AsyncClient(transport=httpx.MockTransport(request_handler))
    pool.baidu._warmed = True
    try:
        return await pool.verify(resource)
    finally:
        await pool.__aexit__()


def static_handler(payload: dict):
    """按 URL 子串匹配返回预设响应。"""
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        for key, (status_code, body, kind) in payload.items():
            if key in url:
                if kind == "json":
                    return httpx.Response(status_code, json=body)
                return httpx.Response(status_code, text=body)
        return httpx.Response(404, json={"code": "NotFound"})
    return handler


# ---------------------------------------------------------------- 夸克
async def test_quark_alive(tmp_path):
    pool = make_pool(tmp_path, None)
    handler = static_handler({"sharepage/token": (200, {"status": 200, "code": 0, "data": {"stoken": "x"}}, "json")})
    out = await run_with(pool, handler, make_resource("https://pan.quark.cn/s/cc1cb432f2cf", "abcd"))
    assert out.status is Status.ALIVE
    assert out.method == "quark"
    # 夸克接口不校验提取码 -> 不能宣称"码已验证"
    assert out.pwd_verified is False


async def test_quark_not_found(tmp_path):
    pool = make_pool(tmp_path, None)
    handler = static_handler({"sharepage/token": (404, {"status": 404, "code": 41006, "message": "分享不存在"}, "json")})
    out = await run_with(pool, handler, make_resource("https://pan.quark.cn/s/ZZZZnotexist999"))
    assert out.status is Status.NOT_FOUND


async def test_quark_business_code_not_found(tmp_path):
    pool = make_pool(tmp_path, None)
    handler = static_handler({"sharepage/token": (200, {"status": 200, "code": 41006, "message": "分享不存在"}, "json")})
    out = await run_with(pool, handler, make_resource("https://pan.quark.cn/s/ZZZZnotexist999"))
    assert out.status is Status.NOT_FOUND


# ---------------------------------------------------------------- 阿里云盘
async def test_aliyun_alive(tmp_path):
    pool = make_pool(tmp_path, None)
    handler = static_handler({"get_share_by_anonymous": (200, {"share_name": "沙丘", "expiration": ""}, "json")})
    out = await run_with(pool, handler, make_resource("https://www.alipan.com/s/BxHcDJNyfA3"))
    assert out.status is Status.ALIVE
    assert out.method == "aliyun"


async def test_aliyun_not_found(tmp_path):
    pool = make_pool(tmp_path, None)
    handler = static_handler({"get_share_by_anonymous": (404, {"code": "NotFound.ShareLink", "message": "…"}, "json")})
    out = await run_with(pool, handler, make_resource("https://www.alipan.com/s/ZZZZnotexist99"))
    assert out.status is Status.NOT_FOUND


async def test_aliyun_expired_share_is_dead(tmp_path):
    pool = make_pool(tmp_path, None)
    handler = static_handler({"get_share_by_anonymous": (200, {"share_name": "x", "expiration": "2020-01-01T00:00:00Z"}, "json")})
    out = await run_with(pool, handler, make_resource("https://www.alipan.com/s/BxHcDJNyfA3"))
    assert out.status is Status.DEAD


@pytest.mark.parametrize(
    "code,expected",
    [
        # 实测 aliyun 返回的是带点号的 ShareLink.Cancelled（HTTP 400）
        ("ShareLink.Cancelled", Status.DEAD),
        ("NotFound.ShareLink", Status.NOT_FOUND),
        ("ShareLink.Expired", Status.DEAD),
    ],
)
async def test_aliyun_code_contains_fallback(tmp_path, code, expected):
    pool = make_pool(tmp_path, None)
    handler = static_handler({"get_share_by_anonymous": (400, {"code": code, "message": "x"}, "json")})
    out = await run_with(pool, handler, make_resource("https://www.alipan.com/s/zLHZL1RK4vg"))
    assert out.status is expected


async def test_aliyun_unknown_code_is_not_claimed_dead(tmp_path):
    pool = make_pool(tmp_path, None)
    handler = static_handler({"get_share_by_anonymous": (400, {"code": "SomethingBrandNew"}, "json")})
    out = await run_with(pool, handler, make_resource("https://www.alipan.com/s/zLHZL1RK4vg"))
    assert out.status is Status.UNKNOWN


# ---------------------------------------------------------------- 115
async def test_115_alive_with_verified_password(tmp_path):
    pool = make_pool(tmp_path, None)
    handler = static_handler({"share/snap": (200, {"state": True, "errno": 0, "data": {}}, "json")})
    out = await run_with(pool, handler, make_resource("https://115cdn.com/s/swwfcbh3wrb", "p9f2"))
    assert out.status is Status.ALIVE
    assert out.pwd_verified is True      # 115 会真正校验 receive_code


@pytest.mark.parametrize(
    "errno,expected",
    [(4100012, Status.NEED_PWD), (4100008, Status.WRONG_PWD), (990002, Status.NOT_FOUND)],
)
async def test_115_errno_table(tmp_path, errno, expected):
    pool = make_pool(tmp_path, None)
    handler = static_handler({"share/snap": (200, {"state": False, "errno": errno}, "json")})
    out = await run_with(pool, handler, make_resource("https://115cdn.com/s/swwfcbh3wrb", "abcd"))
    assert out.status is expected


# ---------------------------------------------------------------- 天翼
async def test_tianyi_alive(tmp_path):
    pool = make_pool(tmp_path, None)
    handler = static_handler({"getShareInfoByCodeV2": (200, "<shareVO><fileName>沙丘2</fileName></shareVO>", "text")})
    out = await run_with(pool, handler, make_resource("https://cloud.189.cn/t/Vba2UbQ3myMv"))
    assert out.status is Status.ALIVE


async def test_tianyi_not_found(tmp_path):
    pool = make_pool(tmp_path, None)
    handler = static_handler({"getShareInfoByCodeV2": (400, '<?xml version="1.0"?><error><code>ShareInfoNotFound</code></error>', "text")})
    out = await run_with(pool, handler, make_resource("https://cloud.189.cn/t/ZZZZnotexist"))
    assert out.status is Status.NOT_FOUND


# ---------------------------------------------------------------- 不支持的网盘
@pytest.mark.parametrize(
    "url",
    [
        "https://pan.xunlei.com/s/VNshhdg5bL3QO86-DzVEgWRmA1",
        "https://drive.uc.cn/s/2a34f32e45584",
        "https://123pan.com/s/dU7jjv-obUHA",
        "ed2k://|file|Demo.mkv|123456|0123456789abcdef0123456789abcdef|/",
    ],
)
async def test_unsupported_pans_are_not_claimed_alive(tmp_path, url):
    pool = make_pool(tmp_path, None)

    async def handler(request):
        raise AssertionError("不支持验活的网盘不应该发起网络请求")

    out = await run_with(pool, handler, make_resource(url))
    assert out.status is Status.UNSUPPORTED
    assert "暂不支持" in (out.note or "")


def test_supports_matrix(tmp_path):
    pool = make_pool(tmp_path, None)
    from pansearch.core.models import PanType

    assert pool.supports(PanType.BAIDU)
    assert pool.supports(PanType.QUARK)
    assert pool.supports(PanType.ALIYUN)
    assert pool.supports(PanType.P115)
    assert pool.supports(PanType.TIANYI)
    assert pool.supports(PanType.LANZOU)
    assert pool.supports(PanType.DOC)
    assert pool.supports(PanType.MEGA)
    assert pool.supports(PanType.GDRIVE)
    assert pool.supports(PanType.MAGNET)
    assert not pool.supports(PanType.XUNLEI)
    assert not pool.supports(PanType.UC)
    assert not pool.supports(PanType.P123)
    assert not pool.supports(PanType.ED2K)


async def test_new_verifiers_magnet_lanzou_doc_mega_gdrive(tmp_path):
    """新增 5 个验活器：磁力 BEP-48 HTTP scrape / 蓝奏云 / 金山文档 / Mega / Google Drive。"""
    live_hash = bytes.fromhex("2770fe270845674966e184be60ed1be0fe494f3a")
    dead_hash = bytes.fromhex("1111111111111111111111111111111111111111")
    bencode_live = b"d5:filesd20:" + live_hash + b"d8:completei42e10:downloadedi100e10:incompletei7eeee"
    bencode_empty = b"d5:filesdee"

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/scrape" in url:
            if "2770" in url.lower() or "%27p%fe" in url.lower():
                return httpx.Response(200, content=bencode_live)
            return httpx.Response(200, content=bencode_empty)
        if "lanzou" in url:
            if "dead999" in url:
                return httpx.Response(200, text="<html><body>文件取消分享了</body></html>")
            return httpx.Response(200, text="<html><title>工具包.zip - 蓝奏云</title><body>fn?</body></html>")
        if "drive.kdocs.cn/api/v5/links/" in url:
            if "alive123" in url:
                return httpx.Response(200, json={"fileinfo": {"fname": "合集目录.ksheet", "fsize": 2048}})
            return httpx.Response(404, json={"result": "ok"})
        if "g.api.mega.co.nz" in url:
            if "n=FOLDEROK" in url:
                return httpx.Response(200, json=[{"f": [{"h": "abc"}]}])
            return httpx.Response(200, json=[-9])
        if "drive.google.com" in url:
            if "1GoodDriveId00001" in url:
                return httpx.Response(200, text="<html><title>Paper.pdf - Google Drive</title>_DRIVE_VIEWER</html>")
            return httpx.Response(404, text="<html><title>Page Not Found</title></html>")
        return httpx.Response(404)

    cache = VerifyCache(tmp_path / "new_v.sqlite3")
    pool = VerifierPool(
        cfg={
            "cache_ttl_hours": 6,
            "retries": 0,
            "concurrency": 4,
            "timeout": 5,
            "services": {
                "magnet": {"qps": 0, "min_trackers": 2},
                "lanzou": {"qps": 0},
                "doc": {"qps": 0},
                "mega": {"qps": 0},
                "gdrive": {"qps": 0},
            },
        },
        cache=cache,
    )
    try:
        # 1. Magnet live -> ALIVE with seeder note; dead -> DEAD (NOT in permanent dead_links!)
        m_live = make_resource("magnet:?xt=urn:btih:2770fe270845674966e184be60ed1be0fe494f3a")
        out_ml = await run_with(pool, handler, m_live)
        assert out_ml.status is Status.ALIVE and "做种 42" in (out_ml.note or "")

        m_dead = make_resource("magnet:?xt=urn:btih:1111111111111111111111111111111111111111")
        out_md = await run_with(pool, handler, m_dead)
        assert out_md.status is Status.DEAD
        assert cache.is_dead(m_dead.key) is False  # 0 做种磁力绝不写永久 dead_links

        # 2. Lanzou live / dead
        lz_ok = make_resource("https://pan.lanzou.com/b44314")
        assert (await run_with(pool, handler, lz_ok)).status is Status.ALIVE
        assert lz_ok.title == "工具包.zip"
        assert (await run_with(pool, handler, make_resource("https://wwi.lanzout.com/dead999"))).status is Status.NOT_FOUND

        # 3. KDocs live / dead + Docs.QQ unsupported
        kd_ok = make_resource("https://www.kdocs.cn/l/alive123")
        out_kd = await run_with(pool, handler, kd_ok)
        assert out_kd.status is Status.ALIVE and kd_ok.title == "合集目录.ksheet" and kd_ok.size == "2 KB"
        assert (await run_with(pool, handler, make_resource("https://www.kdocs.cn/l/dead9999"))).status is Status.NOT_FOUND
        assert (await run_with(pool, handler, make_resource("https://docs.qq.com/sheet/DWFFJYWRkaVhScVhx"))).status is Status.UNSUPPORTED

        # 4. Mega folder live / file not found
        assert (await run_with(pool, handler, make_resource("https://mega.nz/#F!FOLDEROK!secretkey"))).status is Status.ALIVE
        assert (await run_with(pool, handler, make_resource("https://mega.nz/file/BADFILE1#secretkey"))).status is Status.NOT_FOUND

        # 5. Google Drive live / not found
        gd_ok = make_resource("https://drive.google.com/file/d/1GoodDriveId00001/view")
        assert (await run_with(pool, handler, gd_ok)).status is Status.ALIVE
        assert gd_ok.title == "Paper.pdf"
        assert (await run_with(pool, handler, make_resource("https://drive.google.com/file/d/1BadDriveId99999/view"))).status is Status.NOT_FOUND
    finally:
        cache.close()


# ---------------------------------------------------------------- 剔除失效
def _res(url, status, pwd=None):
    res = make_resource(url, pwd)
    from pansearch.core.models import VerifyResult

    res.verify = VerifyResult(status=status)
    return res


def test_prune_default_keeps_usable_and_unknown():
    items = [
        _res("https://pan.quark.cn/s/aaaaaaaaaaaa", Status.ALIVE),
        _res("https://pan.quark.cn/s/bbbbbbbbbbbb", Status.NEED_PWD),
        _res("https://pan.quark.cn/s/cccccccccccc", Status.WRONG_PWD),
        _res("https://pan.quark.cn/s/dddddddddddd", Status.UNSUPPORTED),
        _res("https://pan.quark.cn/s/eeeeeeeeeeee", Status.DEAD),
        _res("https://pan.quark.cn/s/ffffffffffff", Status.NOT_FOUND),
    ]
    kept, pruned = prune(items, strict=False)
    assert pruned == 2                                  # 只剔掉 DEAD / NOT_FOUND
    assert [r.status for r in kept] == [
        Status.ALIVE, Status.NEED_PWD, Status.WRONG_PWD, Status.UNSUPPORTED
    ]


def test_prune_strict_drops_everything_unverified():
    items = [
        _res("https://pan.quark.cn/s/aaaaaaaaaaaa", Status.ALIVE),
        _res("https://pan.quark.cn/s/bbbbbbbbbbbb", Status.NEED_PWD),
        _res("https://pan.quark.cn/s/cccccccccccc", Status.WRONG_PWD),
        _res("https://pan.quark.cn/s/dddddddddddd", Status.UNSUPPORTED),
        _res("https://pan.quark.cn/s/eeeeeeeeeeee", Status.UNKNOWN),
        _res("https://pan.quark.cn/s/ffffffffffff", Status.DEAD),
    ]
    kept, pruned = prune(items, strict=True)
    assert [r.status for r in kept] == [Status.ALIVE, Status.NEED_PWD]
    assert pruned == 4


# ---------------------------------------------------------------- 标题补全
async def test_verify_fills_missing_title_from_share_name(tmp_path):
    pool = make_pool(tmp_path, None)
    handler = static_handler(
        {"get_share_by_anonymous": (200, {"share_name": "沙丘2.2160p.DV.HDR (2024)"}, "json")}
    )
    res = make_resource("https://www.alipan.com/s/BxHcDJNyfA3")
    assert not res.title
    await run_with(pool, handler, res)
    assert res.title == "沙丘2.2160p.DV.HDR (2024)"


async def test_verify_does_not_overwrite_existing_title(tmp_path):
    pool = make_pool(tmp_path, None)
    handler = static_handler({"get_share_by_anonymous": (200, {"share_name": "网盘里的名字"}, "json")})
    res = make_resource("https://www.alipan.com/s/BxHcDJNyfA3")
    res.title = "索引里的标题"
    await run_with(pool, handler, res)
    assert res.title == "索引里的标题"


async def test_tianyi_extracts_filename_as_title_hint(tmp_path):
    pool = make_pool(tmp_path, None)
    xml = "<shareVO><fileName>沙丘2（2024）4K原盘REMUX</fileName></shareVO>"
    handler = static_handler({"getShareInfoByCodeV2": (200, xml, "text")})
    res = make_resource("https://cloud.189.cn/t/Vba2UbQ3myMv")
    out = await run_with(pool, handler, res)
    assert out.title_hint == "沙丘2（2024）4K原盘REMUX"
    assert res.title == "沙丘2（2024）4K原盘REMUX"


# ---------------------------------------------------------------- 统计聚合
async def test_stats_dead_counted_once(tmp_path):
    """回归：_bump 与 _tally 都加 dead 会导致失效数翻倍（摘要里 132 vs 实际 66）。"""
    pool = make_pool(tmp_path, None)
    handler = static_handler({"sharepage/token": (404, {"code": 41006}, "json")})
    await run_with(pool, handler, make_resource("https://pan.quark.cn/s/ZZZZnotexist999"))
    assert pool.stats["dead"] == 1
    assert pool.stats["checked"] == 1
    assert pool.stats["by_service"]["quark"]["dead"] == 1


async def test_stats_cache_hit_not_counted_as_request(tmp_path):
    pool = make_pool(tmp_path, None)
    handler = static_handler({"sharepage/token": (200, {"status": 200, "code": 0}, "json")})
    await run_with(pool, handler, make_resource("https://pan.quark.cn/s/cc1cb432f2cf"))
    assert pool.stats["checked"] == 1
    assert pool.stats["cache_hit"] == 0

    await run_with(pool, handler, make_resource("https://pan.quark.cn/s/cc1cb432f2cf"))
    assert pool.stats["checked"] == 1          # 没有增加
    assert pool.stats["cache_hit"] == 1
    assert pool.stats["alive"] == 2            # 但存活计数两次都算


async def test_verify_all_use_cache_false_ignores_cache_but_refreshes_it(tmp_path):
    """verify --no-cache 走 verify_all(use_cache=False)：不读缓存、全部联网，新结论照常写回缓存。"""
    from pansearch.core.models import VerifyResult

    url = "https://pan.quark.cn/s/cc1cb432f2cf"
    pool = make_pool(tmp_path, None)
    pool.cache.put(make_resource(url).key, VerifyResult(status=Status.DEAD, method="quark"))
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"status": 200, "code": 0})

    try:
        async with pool:
            await pool._client.aclose()
            pool._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            cached = make_resource(url)
            await pool.verify_all([cached])  # 默认：命中缓存，不联网
            assert cached.status is Status.DEAD and requests == []

            fresh = make_resource(url)
            await pool.verify_all([fresh], use_cache=False)
            assert fresh.status is Status.ALIVE and len(requests) == 1
            assert pool.stats["cache_hit"] == 1 and pool.stats["checked"] == 1
        assert pool.cache.get(fresh.key, None).status is Status.ALIVE
    finally:
        pool.cache.close()


# ---------------------------------------------------------------- 状态文案
def test_status_label_reflects_pwd_verification():
    from pansearch.core.models import VerifyResult

    res = make_resource("https://pan.quark.cn/s/cc1cb432f2cf", "abcd")
    res.verify = VerifyResult(status=Status.ALIVE, pwd_verified=False)
    assert res.status_label == "有效(码未验证)"

    res.verify = VerifyResult(status=Status.ALIVE, pwd_verified=True)
    assert res.status_label == "有效(码已验证)"

    res.verify = VerifyResult(status=Status.ALIVE)
    res.pwd = None
    assert res.status_label == "有效"


# ---------------------------------------------------------------- 115 安全与大小提示
async def test_115_unknown_or_rate_limit_errno_stays_unknown_and_not_dead(tmp_path):
    """回归：115 未知/限流错误码（如 990009）绝不能判 not_found 或进入永久 dead_links。"""
    cache = VerifyCache(tmp_path / "c.sqlite3")
    pool = VerifierPool(cfg={"cache_ttl_hours": 6, "retries": 0, "timeout": 5}, cache=cache)
    handler = static_handler({
        "share/snap": (200, {"state": False, "errno": 990009, "error": "操作过于频繁，请稍后再试"}, "json"),
    })
    res = make_resource("https://115cdn.com/s/swwfcbh3wrb", "p9f2")
    out = await run_with(pool, handler, res)
    assert out.status is Status.UNKNOWN
    assert cache.is_dead(res.key) is False
    assert cache.get(res.key, res.pwd) is None

    # 明确已知的 990002 仍然判 not_found 并进死链
    pool2 = VerifierPool(cfg={"cache_ttl_hours": 6, "retries": 0, "timeout": 5}, cache=cache)
    handler_dead = static_handler({
        "share/snap": (200, {"state": False, "errno": 990002, "error": "参数错误"}, "json"),
    })
    res_dead = make_resource("https://115cdn.com/s/swdead00001")
    out_dead = await run_with(pool2, handler_dead, res_dead)
    assert out_dead.status is Status.NOT_FOUND
    assert cache.is_dead(res_dead.key) is True
    cache.close()


async def test_115_extracts_file_size_as_size_hint(tmp_path):
    cache = VerifyCache(tmp_path / "c.sqlite3")
    pool = VerifierPool(cfg={"cache_ttl_hours": 6, "retries": 0, "timeout": 5}, cache=cache)
    handler = static_handler({
        "share/snap": (
            200,
            {
                "state": True,
                "errno": 0,
                "data": {"shareinfo": {"share_title": "沙丘2.4K", "file_size": 2147483648}},
            },
            "json",
        ),
    })
    res = make_resource("https://115cdn.com/s/swwfcbh3wrb", "p9f2")
    out = await run_with(pool, handler, res)
    assert out.status is Status.ALIVE
    assert out.size_hint == "2 GB"
    assert res.size == "2 GB"
    assert res.title == "沙丘2.4K"
    assert "沙丘2.4K" in res.titles

    # 命中缓存时也恢复 size_hint，但已有 size 不被覆盖
    res_cached = make_resource("https://115cdn.com/s/swwfcbh3wrb", "p9f2")
    res_cached.size = "2.1 GB"
    pool2 = VerifierPool(cfg={"cache_ttl_hours": 6, "retries": 0, "timeout": 5}, cache=cache)
    out2 = await run_with(pool2, handler, res_cached)
    assert (out2.method or "").startswith("cache")
    assert out2.size_hint == "2 GB"
    assert res_cached.size == "2.1 GB"
    cache.close()


# ---------------------------------------------------------------- 夸克 JSON 优先 & 码表/模糊匹配
@pytest.mark.parametrize(
    "code,expected",
    [
        (41004, Status.NOT_FOUND),
        (41006, Status.NOT_FOUND),
        (41008, Status.DEAD),
        (41010, Status.DEAD),
        (41011, Status.DEAD),
    ],
)
async def test_quark_expanded_dead_errnos(tmp_path, code, expected):
    pool = make_pool(tmp_path, None)
    handler = static_handler({"sharepage/token": (200, {"status": 400, "code": code, "message": "x"}, "json")})
    out = await run_with(pool, handler, make_resource("https://pan.quark.cn/s/cc1cb432f2cf"))
    assert out.status is expected


@pytest.mark.parametrize(
    "msg,expected",
    [
        ("分享不存在", Status.NOT_FOUND),
        ("该分享已失效", Status.DEAD),
        ("文件已被删除", Status.DEAD),
        ("内容涉嫌违规", Status.DEAD),
        ("分享已取消", Status.DEAD),
    ],
)
async def test_quark_code_contains_matches_message(tmp_path, msg, expected):
    pool = make_pool(tmp_path, None)
    handler = static_handler(
        {"sharepage/token": (200, {"status": 400, "code": 41999, "message": msg}, "json")}
    )
    out = await run_with(pool, handler, make_resource("https://pan.quark.cn/s/cc1cb432f2cf"))
    assert out.status is expected


async def test_quark_json_first_prevents_waf_404_false_blacklisting(tmp_path):
    """WAF/CDN 返回非 JSON 404 或未知 JSON code 时绝不误拉入永久死链。"""
    cache = VerifyCache(tmp_path / "c.sqlite3")

    pool1 = VerifierPool(cfg={"cache_ttl_hours": 6, "retries": 0, "timeout": 5}, cache=cache)
    res_html = make_resource("https://pan.quark.cn/s/waf404html001")
    out_html = await run_with(
        pool1,
        static_handler({"sharepage/token": (404, "<html><body>404 Not Found</body></html>", "text")}),
        res_html,
    )
    assert out_html.status is Status.UNKNOWN
    assert cache.is_dead(res_html.key) is False

    pool2 = VerifierPool(cfg={"cache_ttl_hours": 6, "retries": 0, "timeout": 5}, cache=cache)
    res_unknown_code = make_resource("https://pan.quark.cn/s/waf404json002")
    out_uc = await run_with(
        pool2,
        static_handler({"sharepage/token": (404, {"status": 404, "code": 99999, "message": "系统繁忙"}, "json")}),
        res_unknown_code,
    )
    assert out_uc.status is Status.UNKNOWN
    assert cache.is_dead(res_unknown_code.key) is False
    cache.close()


# ---------------------------------------------------------------- 天翼 needAccessCode / fileSize / XML 400
async def test_tianyi_need_access_code_and_file_size(tmp_path):
    xml = (
        "<shareVO><fileName>沙丘2 4K</fileName>"
        "<fileSize>1342177280</fileSize>"
        "<needAccessCode>1</needAccessCode></shareVO>"
    )
    handler = static_handler({"getShareInfoByCodeV2": (200, xml, "text")})

    # 无提取码 -> Status.NEED_PWD（绝不误标成 usable=True）
    pool1 = make_pool(tmp_path / "a", None)
    res_no_pwd = make_resource("https://cloud.189.cn/t/Vba2UbQ3myMv")
    out1 = await run_with(pool1, handler, res_no_pwd)
    assert out1.status is Status.NEED_PWD
    assert res_no_pwd.usable is False
    assert out1.size_hint == "1.25 GB"
    assert res_no_pwd.size == "1.25 GB"
    assert res_no_pwd.title == "沙丘2 4K"

    # 带提取码 -> ALIVE 但 pwd_verified=False（usable 仍为 False）
    pool2 = make_pool(tmp_path / "b", None)
    res_with_pwd = make_resource("https://cloud.189.cn/t/Vba2UbQ3myMv", "abcd")
    out2 = await run_with(pool2, handler, res_with_pwd)
    assert out2.status is Status.ALIVE
    assert out2.pwd_verified is False
    assert res_with_pwd.usable is False
    assert res_with_pwd.status_label == "有效(码未验证)"
    assert res_with_pwd.size == "1.25 GB"


async def test_tianyi_400_requires_error_xml(tmp_path):
    """只有确认返回 <error> XML 时才把 HTTP 400 判成 not_found，避免网关 400 误杀。"""
    cache = VerifyCache(tmp_path / "c.sqlite3")

    pool1 = VerifierPool(cfg={"cache_ttl_hours": 6, "retries": 0, "timeout": 5}, cache=cache)
    res_html = make_resource("https://cloud.189.cn/t/BadGateway400")
    out_html = await run_with(
        pool1,
        static_handler({"getShareInfoByCodeV2": (400, "<html>400 Bad Request</html>", "text")}),
        res_html,
    )
    assert out_html.status is Status.UNKNOWN
    assert cache.is_dead(res_html.key) is False

    pool2 = VerifierPool(cfg={"cache_ttl_hours": 6, "retries": 0, "timeout": 5}, cache=cache)
    res_xml = make_resource("https://cloud.189.cn/t/ConfirmedXmlErr")
    out_xml = await run_with(
        pool2,
        static_handler({"getShareInfoByCodeV2": (400, "<error><code>ShareUnknownErr</code></error>", "text")}),
        res_xml,
    )
    assert out_xml.status is Status.NOT_FOUND
    assert cache.is_dead(res_xml.key) is True
    cache.close()


# ---------------------------------------------------------------- ServiceCircuit & VerifierPool 熔断
def test_service_circuit_open_half_open_close_transitions():
    from pansearch.verify import ServiceCircuit

    now = [100.0]
    circuit = ServiceCircuit(threshold=5, cooldowns=(30.0, 120.0, 300.0), clock=lambda: now[0])
    assert circuit.state == "closed"

    # 前 4 次失败保持关闭
    for _ in range(4):
        assert circuit.allow_request() is True
        assert circuit.record_failure() is False
        assert circuit.state == "closed"

    # 第 5 次失败触发熔断（第一阶 30s）
    assert circuit.allow_request() is True
    assert circuit.record_failure() is True
    assert circuit.state == "open"
    assert circuit.remaining_seconds() == pytest.approx(30.0)
    assert circuit.allow_request() is False

    # 冷却到期进入 half_open：仅放行 1 条探测
    now[0] += 30.0
    assert circuit.state == "half_open"
    assert circuit.allow_request() is True
    assert circuit.allow_request() is False  # 在途探测期间拦截其余并发

    # 探测失败 -> 立刻重新熔断并升级至 120s
    assert circuit.record_failure() is True
    assert circuit.state == "open"
    assert circuit.remaining_seconds() == pytest.approx(120.0)

    # 第二次探测仍失败 -> 升级至 300s
    now[0] += 120.0
    assert circuit.allow_request() is True
    assert circuit.record_failure() is True
    assert circuit.remaining_seconds() == pytest.approx(300.0)

    # 第三次探测成功 -> 关闭并重置冷却阶梯（下次熔断重新从 30s 开始）
    now[0] += 300.0
    assert circuit.allow_request() is True
    circuit.record_success()
    assert circuit.state == "closed"
    assert circuit.consecutive_failures == 0
    for _ in range(5):
        circuit.record_failure()
    assert circuit.state == "open"
    assert circuit.remaining_seconds() == pytest.approx(30.0)


async def test_pool_circuit_breaker_skips_throttled_service_and_recovers(tmp_path):
    """连续 429/5xx 熔断后立即返回 UNCHECKED（绝不缓存/死链），并将预算留给健康网盘。"""
    from pansearch.verify import ServiceCircuit

    now = [1000.0]
    quark_calls = 0
    aliyun_calls = 0
    quark_status = [429]

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal quark_calls, aliyun_calls
        url = str(request.url)
        if "quark.cn" in url:
            quark_calls += 1
            if quark_status[0] == 429:
                return httpx.Response(429, headers={"Retry-After": "0"}, text="too many requests")
            return httpx.Response(200, json={"status": 200, "code": 0, "data": {"title": "恢复成功"}})
        if "aliyundrive.com" in url:
            aliyun_calls += 1
            return httpx.Response(200, json={"share_name": "健康阿里资源"})
        return httpx.Response(200, json={})

    cache = VerifyCache(tmp_path / "c.sqlite3")
    pool = VerifierPool(
        cfg={
            "cache_ttl_hours": 6,
            "retries": 0,
            "concurrency": 1,
            "timeout": 5,
            "services": {"quark": {"qps": 1000.0}, "aliyun": {"qps": 1000.0}},
        },
        cache=cache,
    )
    pool.circuits["quark"] = ServiceCircuit(
        threshold=5, cooldowns=(30.0, 120.0, 300.0), clock=lambda: now[0]
    )

    await pool.__aenter__()
    await pool._client.aclose()
    await pool.baidu._client.aclose()
    pool._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    pool.baidu._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    pool.baidu._warmed = True

    try:
        # 前 5 条夸克连续 429 -> 触发熔断 + 限速器降速
        base_interval = pool.limiters["quark"].interval
        for i in range(5):
            r = make_resource(f"https://pan.quark.cn/s/qthrottle{i:04d}")
            out = await pool.verify(r)
            assert out.status is Status.UNKNOWN
            assert cache.is_dead(r.key) is False
            assert cache.get(r.key, r.pwd) is None
        assert quark_calls == 5
        assert pool.circuits["quark"].state == "open"
        assert pool.limiters["quark"].interval > base_interval
        assert pool.stats["by_service"]["quark"]["throttled"] == 5

        # 熔断开启期间：3 条夸克直接返回 UNCHECKED（不占预算、不发请求），2 条健康阿里全部走完
        batch = [
            make_resource("https://pan.quark.cn/s/qskip000001"),
            make_resource("https://pan.quark.cn/s/qskip000002"),
            make_resource("https://pan.quark.cn/s/qskip000003"),
            make_resource("https://www.alipan.com/s/AliHealthy01"),
            make_resource("https://www.alipan.com/s/AliHealthy02"),
        ]
        await pool.verify_all(batch, budget=2)
        assert quark_calls == 5  # 熔断中的夸克未发出任何网络请求
        assert aliyun_calls == 2  # 剩余预算全部留给健康网盘
        for r in batch[:3]:
            assert r.status is Status.UNCHECKED
            assert r.verify is not None and r.verify.method == "circuit_open"
            assert "触发限流冷却，稍后重试" in (r.verify.note or "")
            assert cache.is_dead(r.key) is False
            assert cache.get(r.key, r.pwd) is None
        for r in batch[3:]:
            assert r.status is Status.ALIVE
        assert pool.stats["by_service"]["quark"]["circuit_open"] == 3

        # 冷却到期：单条半开探测成功 -> 熔断关闭，恢复正常
        now[0] += 30.0
        quark_status[0] = 200
        probe_res = make_resource("https://pan.quark.cn/s/qprobe000001")
        out_probe = await pool.verify(probe_res)
        assert out_probe.status is Status.ALIVE
        assert probe_res.title == "恢复成功"
        assert pool.circuits["quark"].state == "closed"
        assert quark_calls == 6
    finally:
        await pool.__aexit__()
        cache.close()


# ---------------------------------------------------------------- Pool 健壮性 / hints / no_cache / early 去重
async def test_pool_deadline_none_does_not_raise(tmp_path):
    """回归：verify.deadline: null 时不能抛 TypeError。"""
    cache = VerifyCache(tmp_path / "c.sqlite3")
    pool = VerifierPool(cfg={"deadline": None, "retries": 0, "timeout": 5}, cache=cache)
    handler = static_handler({"sharepage/token": (200, {"status": 200, "code": 0}, "json")})
    await pool.__aenter__()
    await pool._client.aclose()
    pool._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        items = [make_resource("https://pan.quark.cn/s/qnull000001")]
        await pool.verify_all(items, budget=5)
        assert items[0].status is Status.ALIVE
    finally:
        await pool.__aexit__()
        cache.close()


async def test_title_hint_appended_to_res_titles_and_baidu_applied(tmp_path):
    """title_hint 始终追加到 res.titles（去重），但不覆盖已有的 res.title；百度同样生效。"""
    cache = VerifyCache(tmp_path / "c.sqlite3")
    pool = VerifierPool(cfg={"retries": 0, "timeout": 5, "rate_limit_qps": 0}, cache=cache)
    handler = static_handler({
        "get_share_by_anonymous": (200, {"share_name": "网盘里的真实标题"}, "json"),
        "/api/shorturlinfo": (200, {"errno": 0, "title": "百度真实资源名"}, "json"),
    })
    await pool.__aenter__()
    await pool._client.aclose()
    await pool.baidu._client.aclose()
    pool._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    pool.baidu._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    pool.baidu._warmed = True
    try:
        ali = make_resource("https://www.alipan.com/s/BxHcDJNyfA3")
        ali.title = "索引里的标题"
        ali.titles = ["索引里的标题"]
        await pool.verify(ali)
        assert ali.title == "索引里的标题"
        assert ali.titles == ["索引里的标题", "网盘里的真实标题"]

        # 命中缓存时也追加到 res.titles，且不重复
        ali2 = make_resource("https://www.alipan.com/s/BxHcDJNyfA3")
        ali2.title = "索引里的标题"
        ali2.titles = ["索引里的标题"]
        await pool.verify(ali2)
        assert ali2.title == "索引里的标题"
        assert ali2.titles == ["索引里的标题", "网盘里的真实标题"]

        bd = make_resource("https://pan.baidu.com/s/1AbCdEfGhIjKlMnOpQrStUv")
        await pool.verify(bd)
        assert bd.status is Status.ALIVE
        assert bd.title == "百度真实资源名"
        assert "百度真实资源名" in bd.titles
    finally:
        await pool.__aexit__()
        cache.close()


async def test_verify_all_no_cache_forces_live_check_and_clears_resurrected_dead(tmp_path):
    """no_cache=True 绕过缓存与 early 复用，重新联网校验并在复活时清除 dead_links。"""
    calls = 0
    alive_now = [False]

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if alive_now[0]:
            return httpx.Response(200, json={"status": 200, "code": 0, "data": {"title": "已复活"}})
        return httpx.Response(404, json={"status": 404, "code": 41006, "message": "分享不存在"})

    cache = VerifyCache(tmp_path / "c.sqlite3")
    pool = VerifierPool(cfg={"retries": 0, "timeout": 5}, cache=cache)
    await pool.__aenter__()
    await pool._client.aclose()
    pool._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        r1 = make_resource("https://pan.quark.cn/s/qrecheck0001")
        await pool.verify_all([r1], budget=5)
        assert r1.status is Status.NOT_FOUND
        assert cache.is_dead(r1.key) is True
        assert calls == 1

        # 默认 no_cache=False 命中缓存（0 新增请求）
        alive_now[0] = True
        r2 = make_resource("https://pan.quark.cn/s/qrecheck0001")
        await pool.verify_all([r2], budget=5)
        assert r2.status is Status.NOT_FOUND
        assert calls == 1

        # no_cache=True 强制实时复验 -> 确认复活并撤销 dead_links 标记
        r3 = make_resource("https://pan.quark.cn/s/qrecheck0001")
        await pool.verify_all([r3], budget=5, no_cache=True)
        assert r3.status is Status.ALIVE
        assert r3.title == "已复活"
        assert calls == 2
        assert cache.is_dead(r3.key) is False
    finally:
        await pool.__aexit__()
        cache.close()


async def test_early_prefetch_dedupes_by_key_for_non_pwd_verifiers_only(tmp_path):
    """不验密码的网盘（夸克/阿里/天翼/百度旁路）按 res.key 复用 early 结果；115 仍按 (key, pwd) 重验。"""
    import asyncio

    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append(url)
        if "quark.cn" in url:
            return httpx.Response(200, json={"status": 200, "code": 0, "data": {"title": "夸克片"}})
        if "115.com" in url:
            pwd = request.url.params.get("receive_code", "")
            if not pwd:
                return httpx.Response(200, json={"state": False, "errno": 4100012})
            return httpx.Response(200, json={"state": True, "errno": 0, "data": {}})
        if "/share/verify" in url:
            return httpx.Response(200, json={"errno": -62})
        if "/api/shorturlinfo" in url:
            return httpx.Response(200, json={"errno": -9, "title": "百度片"})
        return httpx.Response(200, json={})

    cache = VerifyCache(tmp_path / "c.sqlite3")
    pool = VerifierPool(
        cfg={
            "retries": 0,
            "timeout": 5,
            "rate_limit_qps": 0,
            "share_verify_bypass_threshold": 1,
            "share_verify_bypass_cooldown": 600.0,
        },
        cache=cache,
    )
    await pool.__aenter__()
    await pool._client.aclose()
    await pool.baidu._client.aclose()
    pool._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    pool.baidu._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    pool.baidu._warmed = True

    try:
        # 触发百度 -62 旁路
        await pool.verify(make_resource("https://pan.baidu.com/s/1TriggerBypass0001", "1234"))
        assert pool.baidu.share_verify_bypassed is True
        calls.clear()

        # 提前验活均无提取码
        q_early = make_resource("https://pan.quark.cn/s/qearlydedupe01")
        p115_early = make_resource("https://115cdn.com/s/p115dedupe001")
        bd_early = make_resource("https://pan.baidu.com/s/1BaiduEarlyDedupe01")
        assert pool.prefetch([q_early, p115_early, bd_early], limit=10) == 3
        await asyncio.sleep(0.05)
        assert len(calls) == 3

        # 收尾阶段慢源补全了提取码
        q_final = make_resource("https://pan.quark.cn/s/qearlydedupe01", "abcd")
        p115_final = make_resource("https://115cdn.com/s/p115dedupe001", "p9f2")
        bd_final = make_resource("https://pan.baidu.com/s/1BaiduEarlyDedupe01", "wxyz")
        await pool.verify_all([q_final, p115_final, bd_final], budget=10)

        # 夸克和百度旁路直接复用 early（0 新增请求），115 因校验提取码发起 1 次带码新请求
        assert len(calls) == 4
        assert q_final.status is Status.ALIVE and q_final.title == "夸克片"
        assert bd_final.status is Status.NEED_PWD and bd_final.title == "百度片"
        assert p115_final.status is Status.ALIVE and p115_final.pwd_verified is True
    finally:
        await pool.__aexit__()
        cache.close()


async def test_peek_uses_lookup_early_for_non_pwd_verifiers_and_respects_pwd_verifiers(tmp_path):
    """peek() 走 _lookup_early：不验码网盘（夸克/天翼/百度旁路）可跨提取码预览复用，115 仍按 (key, pwd) 隔离。"""
    import asyncio

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "quark.cn" in url:
            return httpx.Response(200, json={"status": 200, "code": 0, "data": {"title": "夸克预览"}})
        if "getShareInfoByCodeV2" in url:
            return httpx.Response(
                200,
                text="<shareVO><fileName>天翼预览</fileName><needAccessCode>1</needAccessCode></shareVO>",
            )
        if "115.com" in url:
            return httpx.Response(200, json={"state": False, "errno": 4100012})
        if "/share/verify" in url:
            return httpx.Response(200, json={"errno": -62})
        if "/api/shorturlinfo" in url:
            return httpx.Response(200, json={"errno": -9, "title": "百度预览"})
        return httpx.Response(200, json={})

    cache = VerifyCache(tmp_path / "c.sqlite3")
    pool = VerifierPool(
        cfg={
            "retries": 0,
            "timeout": 5,
            "rate_limit_qps": 0,
            "share_verify_bypass_threshold": 1,
            "share_verify_bypass_cooldown": 600.0,
        },
        cache=cache,
    )
    await pool.__aenter__()
    await pool._client.aclose()
    await pool.baidu._client.aclose()
    pool._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    pool.baidu._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    pool.baidu._warmed = True

    try:
        await pool.verify(make_resource("https://pan.baidu.com/s/1PeekBypass00001", "1234"))
        assert pool.baidu.share_verify_bypassed is True

        q_no_pwd = make_resource("https://pan.quark.cn/s/qpeekdedupe01")
        ty_no_pwd = make_resource("https://cloud.189.cn/t/typeekdedupe1")
        bd_no_pwd = make_resource("https://pan.baidu.com/s/1BaiduPeekDedupe01")
        p115_no_pwd = make_resource("https://115cdn.com/s/p115peek00001")
        assert pool.prefetch([q_no_pwd, ty_no_pwd, bd_no_pwd, p115_no_pwd], limit=10) == 4
        await asyncio.sleep(0.05)

        # 不校验提取码的网盘：即使后续预览帧补齐了提取码，peek 仍能命中
        q_hit = pool.peek(make_resource("https://pan.quark.cn/s/qpeekdedupe01", "abcd"))
        assert q_hit is not None and q_hit.status is Status.ALIVE

        ty_hit = pool.peek(make_resource("https://cloud.189.cn/t/typeekdedupe1", "efgh"))
        assert ty_hit is not None and ty_hit.status is Status.ALIVE and ty_hit.pwd_verified is False

        bd_hit = pool.peek(make_resource("https://pan.baidu.com/s/1BaiduPeekDedupe01", "wxyz"))
        assert bd_hit is not None and bd_hit.status is Status.NEED_PWD

        # 校验提取码的 115：同 pwd 命中，不同 pwd 绝不误复用
        p115_same = pool.peek(make_resource("https://115cdn.com/s/p115peek00001"))
        assert p115_same is not None and p115_same.status is Status.NEED_PWD
        assert pool.peek(make_resource("https://115cdn.com/s/p115peek00001", "p9f2")) is None
    finally:
        await pool.__aexit__()
        cache.close()
