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
    handler = static_handler({
        "sharepage/token": (200, {"status": 200, "code": 0, "data": {"stoken": "x", "share_type": 0}}, "json"),
        "sharepage/detail": (
            200,
            {"status": 200, "code": 0, "data": {"share": {"status": 1, "title": "演示"}, "list": [{"fid": "1"}]}, "metadata": {"_total": 1}},
            "json",
        ),
    })
    out = await run_with(pool, handler, make_resource("https://pan.quark.cn/s/cc1cb432f2cf", "abcd"))
    assert out.status is Status.ALIVE
    assert out.method == "quark"
    # 公开分享（share_type=0）不校验提取码 -> 不能宣称"码已验证"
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
    handler = static_handler({
        "getShareInfoByCodeV2": (200, "<shareVO><fileName>沙丘2</fileName><shareId>101</shareId><fileId>202</fileId></shareVO>", "text"),
        "listShareDir": (200, {"res_code": 0, "fileListAO": {"count": 1, "fileList": [{"name": "沙丘2.mkv"}], "folderList": []}}, "json"),
    })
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
        "https://mypikpak.com/s/VNotRealPikPak01",
        "https://url95.ctfile.com/d/22064395-46866447-cfcb44",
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
    assert pool.supports(PanType.UC)
    assert pool.supports(PanType.ALIYUN)
    assert pool.supports(PanType.P115)
    assert pool.supports(PanType.TIANYI)
    assert pool.supports(PanType.P123)
    assert pool.supports(PanType.MOBILE)
    assert pool.supports(PanType.LANZOU)
    assert pool.supports(PanType.DOC)
    assert pool.supports(PanType.MEGA)
    assert pool.supports(PanType.GDRIVE)
    assert pool.supports(PanType.MAGNET)
    assert not pool.supports(PanType.XUNLEI)
    assert not pool.supports(PanType.PIKPAK)
    assert not pool.supports(PanType.CTFILE)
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
    xml = "<shareVO><fileName>沙丘2（2024）4K原盘REMUX</fileName><shareId>101</shareId><fileId>202</fileId></shareVO>"
    handler = static_handler({
        "getShareInfoByCodeV2": (200, xml, "text"),
        "listShareDir": (200, {"res_code": 0, "fileListAO": {"count": 1, "fileList": [{"name": "沙丘2.mkv"}], "folderList": []}}, "json"),
    })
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
    handler = static_handler({
        "sharepage/token": (200, {"status": 200, "code": 0, "data": {"stoken": "st1"}}, "json"),
        "sharepage/detail": (200, {"status": 200, "code": 0, "data": {"share": {"status": 1}, "list": [{"fid": "1"}]}, "metadata": {"_total": 1}}, "json"),
    })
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
        if "sharepage/detail" in str(request.url):
            return httpx.Response(200, json={"status": 200, "code": 0, "data": {"share": {"status": 1}, "list": [{"fid": "1"}]}, "metadata": {"_total": 1}})
        requests.append(request)
        return httpx.Response(200, json={"status": 200, "code": 0, "data": {"stoken": "st1"}})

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
        (41007, Status.WRONG_PWD),
        (41008, Status.NEED_PWD),
        (41010, Status.DEAD),
        (41011, Status.DEAD),
        (41012, Status.DEAD),
        (41031, Status.DEAD),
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
        "<fileId>888</fileId>"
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

    # 带提取码 -> 必须实测 checkAccessCode.action + listShareDir，绝不静默穿透判活
    handler_ok = static_handler({
        "getShareInfoByCodeV2": (200, xml, "text"),
        "checkAccessCode": (200, {"res_code": 0, "shareId": "123456"}, "json"),
        "listShareDir": (200, {"res_code": 0, "fileListAO": {"count": 1, "fileList": [{"name": "沙丘2.mkv"}], "folderList": []}}, "json"),
    })
    pool2 = make_pool(tmp_path / "b", None)
    res_with_pwd = make_resource("https://cloud.189.cn/t/Vba2UbQ3myMv", "abcd")
    out2 = await run_with(pool2, handler_ok, res_with_pwd)
    assert out2.status is Status.ALIVE
    assert out2.pwd_verified is True
    assert res_with_pwd.usable is True
    assert res_with_pwd.status_label == "有效(码已验证)"
    assert res_with_pwd.size == "1.25 GB"

    # 若 checkAccessCode 失败/未返回 shareId，绝不穿透判 ALIVE
    pool3 = make_pool(tmp_path / "c", None)
    out3 = await run_with(pool3, handler, make_resource("https://cloud.189.cn/t/Vba2UbQ3myMv", "abcd"))
    assert out3.status is Status.UNKNOWN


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
            if "sharepage/detail" in url:
                return httpx.Response(200, json={"status": 200, "code": 0, "data": {"share": {"status": 1, "title": "恢复成功"}, "list": [{"fid": "1"}]}, "metadata": {"_total": 1}})
            quark_calls += 1
            if quark_status[0] == 429:
                return httpx.Response(429, headers={"Retry-After": "0"}, text="too many requests")
            return httpx.Response(200, json={"status": 200, "code": 0, "data": {"stoken": "st_ok", "title": "恢复成功"}})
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
    handler = static_handler({
        "sharepage/token": (200, {"status": 200, "code": 0, "data": {"stoken": "st1"}}, "json"),
        "sharepage/detail": (200, {"status": 200, "code": 0, "data": {"share": {"status": 1}, "list": [{"fid": "1"}]}, "metadata": {"_total": 1}}, "json"),
    })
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
        if "sharepage/detail" in str(request.url):
            return httpx.Response(200, json={"status": 200, "code": 0, "data": {"share": {"status": 1, "title": "已复活"}, "list": [{"fid": "1"}]}, "metadata": {"_total": 1}})
        calls += 1
        if alive_now[0]:
            return httpx.Response(200, json={"status": 200, "code": 0, "data": {"stoken": "st1", "title": "已复活"}})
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
        if "sharepage/detail" in url:
            return httpx.Response(200, json={"status": 200, "code": 0, "data": {"share": {"status": 1, "title": "夸克片"}, "list": [{"fid": "1"}]}, "metadata": {"_total": 1}})
        calls.append(url)
        if "quark.cn" in url:
            return httpx.Response(200, json={"status": 200, "code": 0, "data": {"stoken": "st_q", "title": "夸克片"}})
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
            "services": {"quark": {"qps": 0}, "115": {"qps": 0}},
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
        if "sharepage/detail" in url:
            return httpx.Response(200, json={"status": 200, "code": 0, "data": {"share": {"status": 1, "title": "夸克预览"}, "list": [{"fid": "1"}]}, "metadata": {"_total": 1}})
        if "quark.cn" in url:
            return httpx.Response(200, json={"status": 200, "code": 0, "data": {"stoken": "st_peek", "title": "夸克预览"}})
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
            "services": {"quark": {"qps": 0}, "115": {"qps": 0}, "tianyi": {"qps": 0}},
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

        # 无码预检已确认公开存活的夸克：后续补齐提取码时 peek 直接复用
        q_hit = pool.peek(make_resource("https://pan.quark.cn/s/qpeekdedupe01", "abcd"))
        assert q_hit is not None and q_hit.status is Status.ALIVE

        # 天翼无码预检返回 NEED_PWD：同无码命中 NEED_PWD，但后续补齐访问码时绝不盲判 ALIVE（必须实测验码）
        ty_same = pool.peek(make_resource("https://cloud.189.cn/t/typeekdedupe1"))
        assert ty_same is not None and ty_same.status is Status.NEED_PWD
        assert pool.peek(make_resource("https://cloud.189.cn/t/typeekdedupe1", "efgh")) is None

        bd_hit = pool.peek(make_resource("https://pan.baidu.com/s/1BaiduPeekDedupe01", "wxyz"))
        assert bd_hit is not None and bd_hit.status is Status.NEED_PWD

        # 校验提取码的 115：同 pwd 命中，不同 pwd 绝不误复用
        p115_same = pool.peek(make_resource("https://115cdn.com/s/p115peek00001"))
        assert p115_same is not None and p115_same.status is Status.NEED_PWD
        assert pool.peek(make_resource("https://115cdn.com/s/p115peek00001", "p9f2")) is None
    finally:
        await pool.__aexit__()
        cache.close()


# ---------------------------------------------------------------- 2026-12-19 假阳性彻底修复 & 新网盘验活器回归测试
async def test_quark_and_uc_two_stage_detail_catches_status3_empty_and_expired(tmp_path):
    """夸克与 UC token=0 后必须走 detail 二段校验，拦截 share.status=3 / list=[] / 已过期，并校验密码。"""
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "sharepage/token" in url:
            body = request.read().decode()
            if "deadstatus3" in body:
                return httpx.Response(200, json={"status": 200, "code": 0, "data": {"stoken": "st_s3"}})
            if "emptylist0" in body:
                return httpx.Response(200, json={"status": 200, "code": 0, "data": {"stoken": "st_empty"}})
            if "expired001" in body:
                return httpx.Response(200, json={"status": 200, "code": 0, "data": {"stoken": "st_exp", "expired_at": 1600000000000}})
            if "pwdcheck01" in body:
                if '"good"' in body:
                    # 实测夸克加密分享 token 返 share_type=0，真实标记在 detail.share.passcode / url_type=2
                    return httpx.Response(200, json={"status": 200, "code": 0, "data": {"stoken": "st_pwd_ok", "share_type": 0}})
                return httpx.Response(400, json={"status": 400, "code": 41007, "message": "提取码错误"})
            if "pubtype100" in body:
                # 实测夸克公开免密分享也可返回 share_type=1（passcode 为空），带误配提取码绝不能判 pwd_verified=True
                return httpx.Response(200, json={"status": 200, "code": 0, "data": {"stoken": "st_pub1", "share_type": 1}})
            if "allbanned1" in body:
                return httpx.Response(200, json={"status": 200, "code": 0, "data": {"stoken": "st_ban"}})
            if "emptydir01" in body:
                return httpx.Response(200, json={"status": 200, "code": 0, "data": {"stoken": "st_edir"}})
            return httpx.Response(200, json={"status": 200, "code": 0, "data": {"stoken": "st_ok", "share_type": 0}})
        if "sharepage/detail" in url:
            st = request.url.params.get("stoken", "")
            if st == "st_s3":
                return httpx.Response(200, json={"status": 200, "code": 0, "data": {"share": {"status": 3}, "list": []}, "metadata": {"_total": 0}})
            if st == "st_empty":
                return httpx.Response(200, json={"status": 200, "code": 0, "data": {"share": {"status": 1}, "list": []}, "metadata": {"_total": 0}})
            if st == "st_ban":
                return httpx.Response(200, json={"status": 200, "code": 0, "data": {"share": {"status": 1}, "list": [{"fid": "1", "ban": True}]}, "metadata": {"_total": 1}})
            if st == "st_edir":
                return httpx.Response(200, json={"status": 200, "code": 0, "data": {"share": {"status": 1}, "list": [{"fid": "1", "dir": True, "include_items": 0}]}, "metadata": {"_total": 1}})
            if st == "st_pwd_ok":
                return httpx.Response(
                    200,
                    json={"status": 200, "code": 0, "data": {"share": {"status": 1, "title": "加密资源", "passcode": "good", "url_type": 2, "size": 5242880}, "list": [{"fid": "1"}]}, "metadata": {"_total": 1}},
                )
            return httpx.Response(
                200,
                json={"status": 200, "code": 0, "data": {"share": {"status": 1, "title": "UC实测资源", "size": 5242880}, "list": [{"fid": "1"}]}, "metadata": {"_total": 1}},
            )
        return httpx.Response(404)

    cache = VerifyCache(tmp_path / "quc.sqlite3")
    pool = VerifierPool(cfg={"retries": 0, "timeout": 5, "services": {"quark": {"qps": 0}, "uc": {"qps": 0}}}, cache=cache)
    try:
        assert (await run_with(pool, handler, make_resource("https://pan.quark.cn/s/deadstatus3"))).status is Status.DEAD
        assert (await run_with(pool, handler, make_resource("https://pan.quark.cn/s/emptylist0"))).status is Status.DEAD
        assert (await run_with(pool, handler, make_resource("https://pan.quark.cn/s/expired001"))).status is Status.DEAD
        assert (await run_with(pool, handler, make_resource("https://pan.quark.cn/s/allbanned1"))).status is Status.DEAD
        assert (await run_with(pool, handler, make_resource("https://pan.quark.cn/s/emptydir01"))).status is Status.DEAD
        assert (await run_with(pool, handler, make_resource("https://pan.quark.cn/s/pwdcheck01", "bad1"))).status is Status.WRONG_PWD
        ok_pwd = await run_with(pool, handler, make_resource("https://pan.quark.cn/s/pwdcheck01", "good"))
        assert ok_pwd.status is Status.ALIVE and ok_pwd.pwd_verified is True
        # 公开 share_type=1（无 passcode）即便附带提取码也不能宣称 pwd_verified=True
        pub1 = await run_with(pool, handler, make_resource("https://pan.quark.cn/s/pubtype100", "2015"))
        assert pub1.status is Status.ALIVE and pub1.pwd_verified is False

        # UC 网盘走 pc-api.uc.cn 同源二段校验
        uc_res = make_resource("https://drive.uc.cn/s/ucalive00001")
        out_uc = await run_with(pool, handler, uc_res)
        assert out_uc.status is Status.ALIVE and out_uc.method == "uc"
        assert uc_res.title == "UC实测资源" and uc_res.size == "5 MB"
    finally:
        cache.close()


async def test_aliyun_empty_file_infos_and_has_pwd_token_verification(tmp_path):
    """阿里云盘公开空目录判 DEAD；加密分享实测校验提取码与文件列表。"""
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        body = request.read().decode()
        if "get_share_by_anonymous" in url:
            if "EmptyPublic" in body:
                return httpx.Response(200, json={"share_name": "已违规清空", "file_infos": []})
            if "HasPwd00001" in body:
                return httpx.Response(200, json={"share_name": "加密分享", "has_pwd": True})
            return httpx.Response(200, json={"share_name": "正常公开", "file_infos": [{"file_id": "1"}]})
        if "get_share_token" in url:
            if '"good"' in body:
                return httpx.Response(200, json={"share_token": "tok_ok"})
            if '"empt"' in body:
                return httpx.Response(200, json={"share_token": "tok_empty"})
            return httpx.Response(400, json={"code": "InvalidResource.SharePwd", "message": "share_pwd is not valid"})
        if "list_by_share" in url:
            if request.headers.get("x-share-token") == "tok_empty":
                return httpx.Response(200, json={"items": []})
            return httpx.Response(200, json={"items": [{"name": "book.pdf", "size": 1048576}]})
        return httpx.Response(404)

    cache = VerifyCache(tmp_path / "ali.sqlite3")
    pool = VerifierPool(cfg={"retries": 0, "timeout": 5, "services": {"aliyun": {"qps": 0}}}, cache=cache)
    try:
        assert (await run_with(pool, handler, make_resource("https://www.alipan.com/s/EmptyPublic"))).status is Status.DEAD
        assert (await run_with(pool, handler, make_resource("https://www.alipan.com/s/HasPwd00001"))).status is Status.NEED_PWD
        assert (await run_with(pool, handler, make_resource("https://www.alipan.com/s/HasPwd00001", "bad1"))).status is Status.WRONG_PWD
        assert (await run_with(pool, handler, make_resource("https://www.alipan.com/s/HasPwd00001", "empt"))).status is Status.DEAD
        ok = await run_with(pool, handler, make_resource("https://www.alipan.com/s/HasPwd00001", "good"))
        assert ok.status is Status.ALIVE and ok.pwd_verified is True and ok.size_hint == "1 MB"
    finally:
        cache.close()


async def test_115_share_state_forbid_reason_expire_and_405_waf(tmp_path):
    """115 state=true&errno=0 时必须拦截 share_state!=1 / forbid_reason / 已过期 / 空目录；HTTP 405 判 UNKNOWN 不进死链。"""
    def handler(request: httpx.Request) -> httpx.Response:
        code = request.url.params.get("share_code", "")
        if code == "swexpired01":
            return httpx.Response(200, json={"state": True, "errno": 0, "data": {"shareinfo": {"share_state": 7, "forbid_reason": "链接已过期", "expire_time": 1700000000}}})
        if code == "swstate9999":
            return httpx.Response(200, json={"state": True, "errno": 0, "data": {"shareinfo": {"share_state": 3}}})
        if code == "swempty0001":
            return httpx.Response(200, json={"state": True, "errno": 0, "data": {"shareinfo": {"share_state": 1}, "count": 0, "list": []}})
        if code == "swerr410009":
            return httpx.Response(200, json={"state": False, "errno": 4100009, "error": "链接已失效"})
        if code == "swwaf405001":
            return httpx.Response(405, text="<html>Alibaba WAF</html>")
        return httpx.Response(200, json={"state": True, "errno": 0, "data": {"shareinfo": {"share_state": 1, "share_title": "正常资源"}, "count": 1, "list": [{"n": "a.mkv"}]}})

    cache = VerifyCache(tmp_path / "p115.sqlite3")
    pool = VerifierPool(cfg={"retries": 0, "timeout": 5, "services": {"115": {"qps": 0}}}, cache=cache)
    try:
        assert (await run_with(pool, handler, make_resource("https://115cdn.com/s/swexpired01"))).status is Status.DEAD
        assert (await run_with(pool, handler, make_resource("https://115cdn.com/s/swstate9999"))).status is Status.DEAD
        assert (await run_with(pool, handler, make_resource("https://115cdn.com/s/swempty0001"))).status is Status.DEAD
        assert (await run_with(pool, handler, make_resource("https://115cdn.com/s/swerr410009"))).status is Status.DEAD
        waf_res = make_resource("https://115cdn.com/s/swwaf405001")
        out_waf = await run_with(pool, handler, waf_res)
        assert out_waf.status is Status.UNKNOWN and cache.is_dead(waf_res.key) is False
        assert (await run_with(pool, handler, make_resource("https://115cdn.com/s/swlive00001"))).status is Status.ALIVE
    finally:
        cache.close()


async def test_tianyi_json_pwd_check_empty_dir_and_audit_fail(tmp_path):
    """天翼 JSON 协议实测校验访问码（shareMode=1）、空目录、ShareAuditNotPass 与 reviewStatus!=1。"""
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        sc = request.url.params.get("shareCode", "")
        if "getShareInfoByCodeV2" in url:
            if sc == "AuditFail01":
                return httpx.Response(400, json={"res_code": "ShareAuditNotPass", "res_message": "审核未通过"})
            if sc == "RevBad00001":
                return httpx.Response(200, json={"res_code": 0, "fileName": "x", "reviewStatus": 0})
            if sc == "Mode1Pwd001":
                return httpx.Response(200, json={"res_code": 0, "fileName": "私密包", "needAccessCode": 1, "shareMode": 1, "fileId": "101", "reviewStatus": 1})
            if sc == "Mode3Empty1":
                return httpx.Response(200, json={"res_code": 0, "fileName": "空包", "needAccessCode": 1, "shareMode": 3, "shareId": "900", "fileId": "102", "reviewStatus": 1})
            return httpx.Response(200, json={"res_code": 0, "fileName": "公开包", "needAccessCode": 1, "shareMode": 3, "shareId": "901", "fileId": "103", "reviewStatus": 1})
        if "checkAccessCode" in url:
            if request.url.params.get("accessCode") == "good":
                return httpx.Response(200, json={"res_code": 0, "shareId": "888"})
            return httpx.Response(200, json={"res_code": 0, "success": False})
        if "listShareDir" in url:
            if request.url.params.get("shareId") == "900":
                return httpx.Response(200, json={"res_code": 0, "fileListAO": {"count": 0, "fileListSize": 0, "fileList": [], "folderList": []}})
            return httpx.Response(200, json={"res_code": 0, "fileListAO": {"count": 0, "fileListSize": 1, "fileList": [{"name": "a.zip", "size": 3145728}], "folderList": []}})
        return httpx.Response(404)

    cache = VerifyCache(tmp_path / "ty.sqlite3")
    pool = VerifierPool(cfg={"retries": 0, "timeout": 5, "services": {"tianyi": {"qps": 0}}}, cache=cache)
    try:
        assert (await run_with(pool, handler, make_resource("https://cloud.189.cn/t/AuditFail01"))).status is Status.DEAD
        assert (await run_with(pool, handler, make_resource("https://cloud.189.cn/t/RevBad00001"))).status is Status.DEAD
        assert (await run_with(pool, handler, make_resource("https://cloud.189.cn/t/Mode1Pwd001"))).status is Status.NEED_PWD
        assert (await run_with(pool, handler, make_resource("https://cloud.189.cn/t/Mode1Pwd001", "bad1"))).status is Status.WRONG_PWD
        ok_pwd = await run_with(pool, handler, make_resource("https://cloud.189.cn/t/Mode1Pwd001", "good"))
        assert ok_pwd.status is Status.ALIVE and ok_pwd.pwd_verified is True and ok_pwd.size_hint == "3 MB"
        assert (await run_with(pool, handler, make_resource("https://cloud.189.cn/t/Mode3Empty1"))).status is Status.DEAD
        assert (await run_with(pool, handler, make_resource("https://cloud.189.cn/t/Mode3Live01"))).status is Status.ALIVE
    finally:
        cache.close()


async def test_123pan_and_mobile139_and_mega_gdrive_fixes(tmp_path):
    """新增 123云盘 / 移动139 验活器 + Mega 裸整数 -9 / 空文件夹 + GDrive 401/200错误页修复。"""
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "123684.com/b/api/share/get" in url:
            sk = request.url.params.get("shareKey", "")
            pwd = request.url.params.get("SharePwd", "")
            if sk == "live1234":
                return httpx.Response(200, json={"code": 0, "data": {"Expired": False, "InfoList": [{"FileName": "工具.7z", "Size": 4194304, "Type": 0}]}})
            if sk == "exp12345":
                return httpx.Response(200, json={"code": 0, "data": {"Expired": True, "InfoList": [{"FileName": "x"}]}})
            if sk == "empty123":
                return httpx.Response(200, json={"code": 0, "data": {"Expired": False, "InfoList": []}})
            if sk == "pwd12345":
                if pwd == "ok88":
                    return httpx.Response(200, json={"code": 0, "data": {"Expired": False, "InfoList": [{"FileName": "私密.zip", "Type": 1}]}})
                return httpx.Response(200, json={"code": 5103, "message": "提取码错误"})
            return httpx.Response(200, json={"code": 5103, "message": "此分享不存在"})
        if "getOutLinkInfoV6" in url:
            body = request.read().decode()
            if "MOBLIVE01" in body:
                return httpx.Response(200, json={"resultCode": "0", "data": {"nodNum": 1, "caLst": [{"caName": "移动合集"}], "coLst": []}})
            if "MOBEMPTY1" in body:
                return httpx.Response(200, json={"resultCode": "0", "data": {"nodNum": 0, "caLst": [], "coLst": []}})
            if "MOBPWD001" in body:
                return httpx.Response(200, json={"resultCode": "200000105", "desc": "请输入提取码"})
            return httpx.Response(200, json={"resultCode": "200000727", "desc": "外链已取消或过期"})
        if "g.api.mega.co.nz" in url:
            if "n=BAREINT9" in url:
                return httpx.Response(200, json=-9)  # 真实死链文件夹返回裸整数 -9
            if "n=EMPTYFLD" in url:
                return httpx.Response(200, json=[{"f": []}])
            return httpx.Response(200, json=-16)
        if "drive.google.com" in url:
            if "1Auth401Id00001" in url:
                return httpx.Response(401, text="<html>Unauthorized</html>")
            if "1NeedAccess0001" in url:
                return httpx.Response(200, text="<html><title>Google Drive: Sign-in</title>You need access</html>")
            if "1Violation00001" in url:
                return httpx.Response(200, text="<html><title>Google Drive</title>We're sorry. You can't access this item because it is in violation of our Terms of Service.</html>")
            if "1GenericPage001" in url:
                return httpx.Response(200, text="<html><title>Google Drive</title><body>Something else</body></html>")
        return httpx.Response(404)

    cache = VerifyCache(tmp_path / "ext.sqlite3")
    pool = VerifierPool(
        cfg={
            "retries": 0,
            "timeout": 5,
            "services": {"123": {"qps": 0}, "mobile": {"qps": 0}, "mega": {"qps": 0}, "gdrive": {"qps": 0}},
        },
        cache=cache,
    )
    try:
        # 123云盘
        r123 = make_resource("https://www.123865.com/s/live1234")
        out123 = await run_with(pool, handler, r123)
        assert out123.status is Status.ALIVE and r123.title == "工具.7z" and r123.size == "4 MB"
        assert (await run_with(pool, handler, make_resource("https://www.123pan.com/s/exp12345"))).status is Status.DEAD
        assert (await run_with(pool, handler, make_resource("https://www.123912.com/s/empty123"))).status is Status.DEAD
        assert (await run_with(pool, handler, make_resource("https://www.123684.com/s/pwd12345"))).status is Status.NEED_PWD
        assert (await run_with(pool, handler, make_resource("https://www.123684.com/s/pwd12345", "bad1"))).status is Status.WRONG_PWD
        ok123 = await run_with(pool, handler, make_resource("https://www.123684.com/s/pwd12345", "ok88"))
        assert ok123.status is Status.ALIVE and ok123.pwd_verified is True
        assert (await run_with(pool, handler, make_resource("https://www.123684.com/s/gone1234"))).status is Status.NOT_FOUND

        # 移动139
        rmob = make_resource("https://yun.139.com/shareweb/#/w/i/MOBLIVE01")
        outmob = await run_with(pool, handler, rmob)
        assert outmob.status is Status.ALIVE and rmob.title == "移动合集"
        assert (await run_with(pool, handler, make_resource("https://yun.139.com/shareweb/#/w/i/MOBEMPTY1"))).status is Status.DEAD
        assert (await run_with(pool, handler, make_resource("https://yun.139.com/shareweb/#/w/i/MOBPWD001"))).status is Status.NEED_PWD
        assert (await run_with(pool, handler, make_resource("https://yun.139.com/shareweb/#/w/i/MOBPWD001", "1234"))).status is Status.WRONG_PWD
        assert (await run_with(pool, handler, make_resource("https://yun.139.com/shareweb/#/w/i/MOBDEAD01"))).status is Status.NOT_FOUND

        # Mega 裸整数与空文件夹
        assert (await run_with(pool, handler, make_resource("https://mega.nz/folder/BAREINT9#key123"))).status is Status.NOT_FOUND
        assert (await run_with(pool, handler, make_resource("https://mega.nz/folder/EMPTYFLD#key123"))).status is Status.DEAD

        # GDrive 401 / 权限申请 / 违规页 / 泛型页不再盲判 ALIVE
        assert (await run_with(pool, handler, make_resource("https://drive.google.com/file/d/1Auth401Id00001/view"))).status is Status.NEED_PWD
        assert (await run_with(pool, handler, make_resource("https://drive.google.com/file/d/1NeedAccess0001/view"))).status is Status.NEED_PWD
        assert (await run_with(pool, handler, make_resource("https://drive.google.com/file/d/1Violation00001/view"))).status is Status.DEAD
        assert (await run_with(pool, handler, make_resource("https://drive.google.com/file/d/1GenericPage001/view"))).status is Status.UNKNOWN
    finally:
        cache.close()


def test_cache_v3_migration_clears_false_quark_41008_dead_links(tmp_path):
    """升级到 CACHE_VERSION=3 时，自动清理历史误把夸克 41008（需码）写进 dead_links 的记录。"""
    import sqlite3
    from pansearch.verify.cache import CACHE_VERSION

    assert CACHE_VERSION >= 3
    db = tmp_path / "migrate.sqlite3"
    conn = sqlite3.connect(str(db))
    conn.execute(
        "CREATE TABLE dead_links (key TEXT PRIMARY KEY, status TEXT NOT NULL, errno INTEGER, note TEXT, marked_at REAL NOT NULL)"
    )
    conn.execute(
        "INSERT INTO dead_links VALUES ('quark:pan.quark.cn/s/livepwd01', 'dead', 41008, '需要提取码', 1.0)"
    )
    conn.execute(
        "INSERT INTO dead_links VALUES ('quark:pan.quark.cn/s/realdead1', 'not_found', 41006, '不存在', 1.0)"
    )
    conn.commit()
    conn.close()

    cache = VerifyCache(db)
    try:
        assert cache.is_dead("quark:pan.quark.cn/s/livepwd01") is False
        assert cache.is_dead("quark:pan.quark.cn/s/realdead1") is True
    finally:
        cache.close()


def test_maintain_rebuild_url_extended_pans():
    from pansearch.ops.maintain import rebuild_url

    assert rebuild_url("baidu:1AbCdEf") == "https://pan.baidu.com/s/1AbCdEf"
    assert rebuild_url("mobile:2i5hQ3A9zXY") == "https://yun.139.com/shareweb/#/w/i/2i5hQ3A9zXY"
    assert rebuild_url("magnet:0123456789abcdef0123456789abcdef01234567") == "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567"
    assert rebuild_url("gdrive:1BxiMVs0XRA5nFMd") == "https://drive.google.com/file/d/1BxiMVs0XRA5nFMd/view"
    assert rebuild_url("mega:FOLDER01") is None
    assert rebuild_url("ed2k:0123456789abcdef0123456789abcdef") is None


async def test_early_prefetch_no_cross_password_contamination(tmp_path):
    """回归：加密夸克/天翼/阿里预检到「有效码 ALIVE」后，绝不能跨密码复用给「错码」或「无码」。"""
    import asyncio

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "sharepage/token" in url:
            import json as _json
            req_data = _json.loads(request.read().decode() or "{}")
            pc = req_data.get("passcode") or ""
            if pc == "good":
                return httpx.Response(200, json={"status": 200, "code": 0, "data": {"stoken": "st_ok"}})
            if pc == "":
                return httpx.Response(200, json={"status": 404, "code": 41008, "message": "需要提取码"})
            return httpx.Response(200, json={"status": 404, "code": 41007, "message": "提取码错误"})
        if "sharepage/detail" in url:
            return httpx.Response(
                200,
                json={"status": 200, "code": 0, "data": {"share": {"status": 1, "passcode": "good", "url_type": 2}, "list": [{"fid": "1"}]}, "metadata": {"_total": 1}},
            )
        return httpx.Response(404)

    cache = VerifyCache(tmp_path / "x.sqlite3")
    pool = VerifierPool(cfg={"retries": 0, "timeout": 5, "services": {"quark": {"qps": 0}}}, cache=cache)
    await pool.__aenter__()
    await pool._client.aclose()
    pool._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        good_res = make_resource("https://pan.quark.cn/s/encshare0001", "good")
        assert pool.prefetch([good_res], limit=10) == 1
        await asyncio.sleep(0.05)

        # 同密码命中 ALIVE(pwd_verified=True)
        same = pool.peek(make_resource("https://pan.quark.cn/s/encshare0001", "good"))
        assert same is not None and same.status is Status.ALIVE and same.pwd_verified is True

        # 错码与无码绝不能复用 good 的 ALIVE 结果
        bad_res = make_resource("https://pan.quark.cn/s/encshare0001", "bad1")
        no_pwd_res = make_resource("https://pan.quark.cn/s/encshare0001", None)
        assert pool.peek(bad_res) is None
        assert pool.peek(no_pwd_res) is None

        # verify_all 会独立实测错码 -> WRONG_PWD、无码 -> NEED_PWD
        await pool.verify_all([bad_res, no_pwd_res], budget=10)
        assert bad_res.status is Status.WRONG_PWD
        assert no_pwd_res.status is Status.NEED_PWD
    finally:
        await pool.__aexit__()
        cache.close()


async def test_115_405_trips_circuit_and_lanzou_css_and_gdrive_error_titles(tmp_path):
    """回归：115 HTTP 405 触发限流统计与熔断；蓝奏公开文件夹 CSS 不误判 need_pwd；GDrive 异常标题不误判 alive。"""
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "115.com/share/snap" in url:
            sc = request.url.params.get("share_code", "")
            if sc.startswith("waf"):
                return httpx.Response(405, text="<html>WAF Blocked</html>")
            if sc == "strempty01":
                return httpx.Response(200, json={"state": True, "errno": 0, "data": {"count": "0", "list": [], "shareinfo": {"share_state": 1}}})
            if sc == "pubnopwd01":
                return httpx.Response(200, json={"state": True, "errno": 0, "data": {"count": 1, "list": [{"n": "a"}], "shareinfo": {"share_state": 1, "has_receive_code": 0}}})
        if "lanzoub.com" in url:
            if "pubdir001" in url:
                return httpx.Response(
                    200,
                    text="<html><head><style>.passwddiv-user{font-size:16px}</style><title>公开合集</title></head>"
                         "<body><div>文件列表</div><script>url:'/filemoreajax.php?file=1'</script></body></html>",
                )
            return httpx.Response(
                200,
                text='<html><head><title>加密包</title></head><body><div class="passwddiv">请输入密码</div></body></html>',
            )
        if "drive.google.com" in url:
            return httpx.Response(200, text="<html><title>403. That’s an error.</title><body>Denied</body></html>")
        if "cloud.189.cn" in url:
            if "getShareInfoByCodeV2" in url:
                return httpx.Response(200, json={"res_code": 0, "fileName": "web分享", "shareMode": 3, "shareId": "77", "fileId": "88", "reviewStatus": 1})
            if "listShareDir" in url:
                return httpx.Response(400, text="<html>Bad Request</html>")
        if "api.aliyundrive.com" in url:
            if "get_share_by_anonymous" in url:
                return httpx.Response(200, json={"share_name": "加密盘", "has_pwd": True})
            if "get_share_token" in url:
                return httpx.Response(200, json={"share_token": "tok1"})
            if "list_by_share" in url:
                return httpx.Response(400, text="<html>Bad Request</html>")
        return httpx.Response(404)

    cache = VerifyCache(tmp_path / "hardening.sqlite3")
    pool = VerifierPool(
        cfg={
            "retries": 0,
            "timeout": 5,
            "circuit_threshold": 2,
            "services": {"115": {"qps": 0}, "lanzou": {"qps": 0}, "gdrive": {"qps": 0}, "tianyi": {"qps": 0}, "aliyun": {"qps": 0}},
        },
        cache=cache,
    )
    try:
        # 115 字符串 count="0" 判 DEAD；公开分享 has_receive_code=0 不宣称 pwd_verified=True
        assert (await run_with(pool, handler, make_resource("https://115cdn.com/s/strempty01"))).status is Status.DEAD
        r_pub115 = await run_with(pool, handler, make_resource("https://115cdn.com/s/pubnopwd01", "abcd"))
        assert r_pub115.status is Status.ALIVE and r_pub115.pwd_verified is False

        # 115 连续 2 次 HTTP 405 必须触发熔断并记入 throttled
        assert (await run_with(pool, handler, make_resource("https://115cdn.com/s/waf000001"))).status is Status.UNKNOWN
        assert (await run_with(pool, handler, make_resource("https://115cdn.com/s/waf000002"))).status is Status.UNKNOWN
        assert pool.circuits["115"].state == "open"
        assert pool.stats["by_service"]["115"]["throttled"] >= 2

        # 蓝奏云公开文件夹（CSS 含 .passwddiv-user）必须判 ALIVE，真密码 div 判 NEED_PWD
        assert (await run_with(pool, handler, make_resource("https://wwbtq.lanzoub.com/pubdir001"))).status is Status.ALIVE
        assert (await run_with(pool, handler, make_resource("https://wwbtq.lanzoub.com/pwddir001"))).status is Status.NEED_PWD

        # GDrive 403/400 错误页标题绝不判 ALIVE
        assert (await run_with(pool, handler, make_resource("https://drive.google.com/file/d/1ErrTitle000001/view"))).status is Status.UNKNOWN

        # 天翼 listShareDir 返回非 JSON 400、阿里 list_by_share 返回非 JSON 400，均绝不穿透判 ALIVE
        assert (await run_with(pool, handler, make_resource("https://cloud.189.cn/web/share?code=WebShare001"))).status is Status.UNKNOWN
        assert (await run_with(pool, handler, make_resource("https://www.alipan.com/s/AliBadList1", "abcd"))).status is Status.UNKNOWN
    finally:
        cache.close()


async def test_quark_second_stage_acquires_rate_limiter(tmp_path):
    """回归：夸克二段验活（token + detail）两次 HTTP 请求都必须过限速器，避免真实 QPS 翻倍触发 429。"""
    acquire_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        if "sharepage/detail" in str(request.url):
            return httpx.Response(200, json={"code": 0, "data": {"share": {"status": 1}, "list": [{"fid": "1"}]}, "metadata": {"_total": 1}})
        return httpx.Response(200, json={"code": 0, "data": {"stoken": "st1"}})

    cache = VerifyCache(tmp_path / "lim.sqlite3")
    pool = VerifierPool(cfg={"retries": 0, "timeout": 5, "services": {"quark": {"qps": 0}}}, cache=cache)
    orig_acquire = pool.limiters["quark"].acquire

    async def counting_acquire():
        nonlocal acquire_count
        acquire_count += 1
        return await orig_acquire()

    pool.limiters["quark"].acquire = counting_acquire
    try:
        out = await run_with(pool, handler, make_resource("https://pan.quark.cn/s/limitcheck01"))
        assert out.status is Status.ALIVE
        assert acquire_count == 2
    finally:
        cache.close()


# ---------------------------------------------------------------- Round 2 假阳性 / 假阴性彻底修复回归测试
def test_is_past_timestamp_ignores_day_counts_and_parses_compact_14digit():
    """_is_past_timestamp 不得把天翼有效天数（1/7/30/2100）误当 1970 Unix 秒，并能解析 14 位紧凑时间串。"""
    from pansearch.verify.services import _is_past_timestamp

    # 天翼有效天数（0/1/7/30/2100）绝不是过期时间戳
    for day_count in (0, 1, 7, 30, 365, 2100, "7", "2100", -1):
        assert _is_past_timestamp(day_count) is False, day_count

    # 真实 Unix 秒 / 毫秒
    assert _is_past_timestamp(1600000000) is True
    assert _is_past_timestamp(1600000000000) is True
    assert _is_past_timestamp(4102444800) is False       # 2100-01-01
    assert _is_past_timestamp(4102444800000) is False

    # 移动云盘 14 位紧凑时间串 YYYYMMDDHHMMSS
    assert _is_past_timestamp("20200101000000") is True
    assert _is_past_timestamp("20991231235959") is False
    assert _is_past_timestamp("2020-01-01 00:00:00") is True
    assert _is_past_timestamp("2099-12-31 23:59:59") is False


async def test_tianyi_day_count_expire_time_single_file_and_fail_closed(tmp_path):
    """天翼：非零天数 expireTime=7/2100 不误判 DEAD；单文件 isFolder=False 传参正确；缺字段/缺 fileListAO 严格 fail-closed。"""
    seen_is_folder: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        sc = request.url.params.get("shareCode", "")
        if "getShareInfoByCodeV2" in url:
            if sc == "DayCount7001":
                return httpx.Response(200, json={"res_code": 0, "fileName": "7天有效包", "shareMode": 3, "shareId": "101", "fileId": "201", "expireTime": 7, "isFolder": True, "reviewStatus": 1})
            if sc == "SingleFile01":
                return httpx.Response(200, json={"res_code": 0, "fileName": "单文件.mkv", "shareMode": 3, "shareId": "102", "fileId": "202", "expireTime": 2100, "isFolder": False, "reviewStatus": 1})
            if sc == "NoShareId001":
                return httpx.Response(200, json={"res_code": 0, "fileName": "缺ID包", "shareMode": 3, "reviewStatus": 1})
            if sc == "NoFileListAO":
                return httpx.Response(200, json={"res_code": 0, "fileName": "无AO包", "shareMode": 3, "shareId": "104", "fileId": "204", "reviewStatus": 1})
        if "listShareDir" in url:
            sid = request.url.params.get("shareId", "")
            seen_is_folder.append(f"{sid}:{request.url.params.get('isFolder')}")
            if sid == "102":
                # 仅当 isFolder=false 时返回单文件，与线上实测一致
                if request.url.params.get("isFolder") == "false":
                    return httpx.Response(200, json={"res_code": 0, "fileListAO": {"count": 1, "fileListSize": 1, "fileList": [{"name": "单文件.mkv", "size": 2097152}], "folderList": []}})
                return httpx.Response(200, json={"res_code": 0, "fileListAO": {"count": 0, "fileListSize": 0, "fileList": [], "folderList": []}})
            if sid == "104":
                return httpx.Response(200, json={"res_code": 0})  # 缺少 fileListAO
            return httpx.Response(200, json={"res_code": 0, "fileListAO": {"count": 1, "fileListSize": 1, "fileList": [{"name": "a.zip", "size": 1024}], "folderList": []}})
        return httpx.Response(404)

    cache = VerifyCache(tmp_path / "ty_r2.sqlite3")
    pool = VerifierPool(cfg={"retries": 0, "timeout": 5, "services": {"tianyi": {"qps": 0}}}, cache=cache)
    try:
        r_days = await run_with(pool, handler, make_resource("https://cloud.189.cn/t/DayCount7001"))
        assert r_days.status is Status.ALIVE
        assert cache.is_dead("tianyi:cloud.189.cn/t/DayCount7001") is False

        r_single = await run_with(pool, handler, make_resource("https://cloud.189.cn/t/SingleFile01"))
        assert r_single.status is Status.ALIVE and r_single.size_hint == "2 MB"
        assert "102:false" in seen_is_folder

        assert (await run_with(pool, handler, make_resource("https://cloud.189.cn/t/NoShareId001"))).status is Status.UNKNOWN
        assert (await run_with(pool, handler, make_resource("https://cloud.189.cn/t/NoFileListAO"))).status is Status.UNKNOWN
    finally:
        cache.close()


async def test_pan123_pwd_verified_share_info_fallback_and_item_violation_flags(tmp_path):
    """123云盘：公开链接附误配密码绝不宣称 pwd_verified=True；Status=2 正常文件存活；PunishFlag/Trashed/负Status 判 DEAD；IsPaidPreview 标提示。"""
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        sk = request.url.params.get("shareKey", "")
        pwd = request.url.params.get("SharePwd", "")
        if "/b/api/share/info" in url:
            if sk == "PubInfo001":
                return httpx.Response(200, json={"code": 0, "data": {"HasPwd": False, "Expired": False, "ShareName": "公开软件"}})
            if sk == "EncInfo001":
                return httpx.Response(200, json={"code": 0, "data": {"HasPwd": True, "Expired": False, "ShareName": "加密软件"}})
            if sk == "Fallback01":
                return httpx.Response(500, text="info down")  # 触发空密码探测回退
            return httpx.Response(200, json={"code": 0, "data": {"HasPwd": False, "Expired": False}})
        if "/b/api/share/get" in url:
            if sk == "PubInfo001":
                return httpx.Response(200, json={"code": 0, "data": {"Expired": False, "InfoList": [{"FileName": "normal.apk", "Size": 1048576, "Status": 2, "PunishFlag": 0}]}})
            if sk == "EncInfo001":
                if pwd == "good":
                    return httpx.Response(200, json={"code": 0, "data": {"Expired": False, "InfoList": [{"FileName": "secret.zip", "Size": 1024, "Status": 2, "PunishFlag": 0}]}})
                return httpx.Response(200, json={"code": 5103, "message": "提取码错误"})
            if sk == "Fallback01":
                # 空密码也返 code=0 -> 说明是公开分享，不应宣称 pwd_verified=True
                return httpx.Response(200, json={"code": 0, "data": {"Expired": False, "InfoList": [{"FileName": "pub.rar", "Size": 1024, "Status": 2}]}})
            if sk == "Punished01":
                return httpx.Response(200, json={"code": 0, "data": {"Expired": False, "InfoList": [{"FileName": "bad.mp4", "Size": 1024, "Status": 2, "PunishFlag": 1}]}})
            if sk == "Trashed001":
                return httpx.Response(200, json={"code": 0, "data": {"Expired": False, "InfoList": [{"FileName": "del.zip", "Size": 1024, "Trashed": 1}]}})
            if sk == "NegStat001":
                return httpx.Response(200, json={"code": 0, "data": {"Expired": False, "InfoList": [{"FileName": "ban.zip", "Size": 1024, "Status": -1}]}})
            if sk == "PaidPrev01":
                return httpx.Response(200, json={"code": 0, "data": {"Expired": False, "IsPaidPreview": True, "InfoList": [{"FileName": "paid.pdf", "Size": 1024, "Status": 2}]}})
        return httpx.Response(404)

    cache = VerifyCache(tmp_path / "p123_r2.sqlite3")
    pool = VerifierPool(cfg={"retries": 0, "timeout": 5, "services": {"123": {"qps": 0}}}, cache=cache)
    try:
        r_pub = await run_with(pool, handler, make_resource("https://www.123684.com/s/PubInfo001", "zzzz"))
        assert r_pub.status is Status.ALIVE and r_pub.pwd_verified is False

        r_enc = await run_with(pool, handler, make_resource("https://www.123684.com/s/EncInfo001", "good"))
        assert r_enc.status is Status.ALIVE and r_enc.pwd_verified is True

        r_fb = await run_with(pool, handler, make_resource("https://www.123684.com/s/Fallback01", "zzzz"))
        assert r_fb.status is Status.ALIVE and r_fb.pwd_verified is False

        assert (await run_with(pool, handler, make_resource("https://www.123684.com/s/Punished01"))).status is Status.DEAD
        assert (await run_with(pool, handler, make_resource("https://www.123684.com/s/Trashed001"))).status is Status.DEAD
        assert (await run_with(pool, handler, make_resource("https://www.123684.com/s/NegStat001"))).status is Status.DEAD

        r_paid = await run_with(pool, handler, make_resource("https://www.123684.com/s/PaidPrev01"))
        assert r_paid.status is Status.ALIVE and "付费" in (r_paid.note or "")
    finally:
        cache.close()


async def test_lanzou_405_dead_ajax_pwd_verify_waf_unknown_and_iframe_check(tmp_path):
    """蓝奏云：HTTP 405 死链标记判 NOT_FOUND；带码走 AJAX 实测验码（绝不盲判 ALIVE）；WAF/泛型 200 页判 UNKNOWN；单文件 /fn? iframe 二段检测。"""
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/tp/dead405" in url:
            return httpx.Response(405, text='<html><div class="off">文件不存在，或者已被删除</div></html>')
        if "/pwdfolder1" in url:
            return httpx.Response(
                200,
                text=(
                    "<html><title>密码文件夹 - 蓝奏云</title>"
                    "<div id='pwdload'>请输入密码</div><script>"
                    "var t='170000';var k='sign_k';"
                    "$.ajax({url:'/filemoreajax.php?file=12345',data:{'lx':2,'fid':12345,'uid':'99','pg':1,'rep':'0','t':t,'k':k,'up':1,'ls':1,'pwd':pwd}});"
                    "</script></html>"
                ),
            )
        if "filemoreajax.php" in url:
            body = request.read().decode()
            if "pwd=good" in body:
                return httpx.Response(200, json={"zt": 1, "info": "sucess", "text": [{"name_all": "tool.zip"}]})
            return httpx.Response(200, json={"zt": 3, "info": "密码不正确"})
        if "/pwdfile1" in url:
            return httpx.Response(
                200,
                text=(
                    "<html><title>密码单文件 - 蓝奏云</title>"
                    "<div class='passwddiv'>请输入提取码</div><script>"
                    "$.ajax({url:'/ajaxm.php?file=67890',data:{'action':'downprocess','sign':'sig_ok','p':pwd}});"
                    "</script></html>"
                ),
            )
        if "ajaxm.php" in url:
            body = request.read().decode()
            if "p=good" in body:
                return httpx.Response(200, json={"zt": 1, "dom": "https://dl.lanzou.com", "url": "file123", "inf": 0})
            return httpx.Response(200, json={"zt": 0, "inf": "密码不正确"})
        if "/unparsepwd" in url:
            return httpx.Response(200, text="<html><title>加密页</title><div id='pwdload'>请输入密码</div></html>")
        if "/wafblock1" in url:
            return httpx.Response(200, text="<html><title>安全验证</title><script>var arg1='abc';var md5='xyz';</script></html>")
        if "/iframedead" in url:
            return httpx.Response(200, text='<html><title>老文件 - 蓝奏云</title><iframe class="ifr2" src="/fn?deadfn01"></iframe></html>')
        if "/fn?deadfn01" in url:
            return httpx.Response(200, text="<html>文件取消分享了</html>")
        if "/iframelive" in url:
            return httpx.Response(200, text='<html><title>好文件 - 蓝奏云</title><iframe class="ifr2" src="/fn?livefn01"></iframe></html>')
        if "/fn?livefn01" in url:
            return httpx.Response(200, text="<html><script>url:'/ajaxm.php?file=1'</script></html>")
        return httpx.Response(404)

    cache = VerifyCache(tmp_path / "lz_r2.sqlite3")
    pool = VerifierPool(cfg={"retries": 0, "timeout": 5, "services": {"lanzou": {"qps": 0}}}, cache=cache)
    try:
        assert (await run_with(pool, handler, make_resource("https://wwu.lanzoub.com/tp/dead405"))).status is Status.NOT_FOUND

        # 文件夹密码校验：无码 / 错码 / 正确码
        assert (await run_with(pool, handler, make_resource("https://wwu.lanzoub.com/pwdfolder1"))).status is Status.NEED_PWD
        assert (await run_with(pool, handler, make_resource("https://wwu.lanzoub.com/pwdfolder1", "bad1"))).status is Status.WRONG_PWD
        ok_f = await run_with(pool, handler, make_resource("https://wwu.lanzoub.com/pwdfolder1", "good"))
        assert ok_f.status is Status.ALIVE and ok_f.pwd_verified is True

        # 单文件密码校验：错码 / 正确码
        assert (await run_with(pool, handler, make_resource("https://wwu.lanzoub.com/pwdfile1", "bad1"))).status is Status.WRONG_PWD
        ok_s = await run_with(pool, handler, make_resource("https://wwu.lanzoub.com/pwdfile1", "good"))
        assert ok_s.status is Status.ALIVE and ok_s.pwd_verified is True

        # 无法解析 AJAX 参数的加密页：即使给了 pwd 也只能判 NEED_PWD（绝不假报 ALIVE）
        unp = await run_with(pool, handler, make_resource("https://wwu.lanzoub.com/unparsepwd", "bad1"))
        assert unp.status is Status.NEED_PWD and unp.pwd_verified is False

        # WAF / 泛型 200 页（含 title 和 md5 但无蓝奏内容特征）必须判 UNKNOWN
        assert (await run_with(pool, handler, make_resource("https://wwu.lanzoub.com/wafblock1"))).status is Status.UNKNOWN

        # 单文件 iframe /fn? 二段检测：死 iframe 判 NOT_FOUND，真 iframe 判 ALIVE
        assert (await run_with(pool, handler, make_resource("https://wwu.lanzoub.com/iframedead"))).status is Status.NOT_FOUND
        assert (await run_with(pool, handler, make_resource("https://wwu.lanzoub.com/iframelive"))).status is Status.ALIVE
    finally:
        cache.close()


async def test_mobile139_pwd_verified_200000733_expire_and_normal_illegal_flags(tmp_path):
    """移动139：200000733 判 DEAD；过期 expireTime 判 DEAD；正常 illegalType=1/illegalResult=1 判 ALIVE；准确区分 pwd_verified。"""
    import json as _json

    def handler(request: httpx.Request) -> httpx.Response:
        raw_body = _json.loads(request.read().decode() or "{}")
        body = raw_body.get("getOutLinkInfoReq") or raw_body
        lid = body.get("linkID", "")
        pwd = body.get("passwd", "")
        if lid == "MOBEXP733":
            return httpx.Response(200, json={"resultCode": "200000733", "desc": "外链已过期"})
        if lid == "MOBPASTTM":
            return httpx.Response(200, json={"resultCode": "0", "data": {"expireTime": "20200101000000", "caLst": [{"caName": "旧包"}], "coLst": []}})
        if lid == "MOBMATCH1":
            return httpx.Response(200, json={"resultCode": "0", "data": {"password": "ab12", "illegalType": 1, "illegalResult": 1, "caLst": [{"caName": "正常资源"}], "coLst": []}})
        if lid == "MOBENC001":
            if pwd == "good":
                return httpx.Response(200, json={"resultCode": "0", "data": {"caLst": [{"caName": "真加密"}], "coLst": []}})
            return httpx.Response(200, json={"resultCode": "200000105", "desc": "请输入提取码"})
        if lid == "MOBPUB001":
            return httpx.Response(200, json={"resultCode": "0", "data": {"caLst": [{"caName": "无码公开"}], "coLst": []}})
        return httpx.Response(404)

    cache = VerifyCache(tmp_path / "m139_r2.sqlite3")
    pool = VerifierPool(cfg={"retries": 0, "timeout": 5, "services": {"mobile": {"qps": 0}}}, cache=cache)
    try:
        assert (await run_with(pool, handler, make_resource("https://yun.139.com/shareweb/#/w/i/MOBEXP733"))).status is Status.DEAD
        assert (await run_with(pool, handler, make_resource("https://yun.139.com/shareweb/#/w/i/MOBPASTTM"))).status is Status.DEAD

        # data.password 匹配 -> pwd_verified=True；不匹配（如公开链接误配码） -> pwd_verified=False；illegalType=1/Result=1 正常存活
        r_match = await run_with(pool, handler, make_resource("https://yun.139.com/shareweb/#/w/i/MOBMATCH1", "AB12"))
        assert r_match.status is Status.ALIVE and r_match.pwd_verified is True
        r_bogus = await run_with(pool, handler, make_resource("https://yun.139.com/shareweb/#/w/i/MOBMATCH1", "zzzz"))
        assert r_bogus.status is Status.ALIVE and r_bogus.pwd_verified is False

        # 无 password 字段时走空码回退探测：真加密返 True，公开返 False
        r_enc = await run_with(pool, handler, make_resource("https://yun.139.com/shareweb/#/w/i/MOBENC001", "good"))
        assert r_enc.status is Status.ALIVE and r_enc.pwd_verified is True
        r_pub = await run_with(pool, handler, make_resource("https://yun.139.com/shareweb/#/w/i/MOBPUB001", "zzzz"))
        assert r_pub.status is Status.ALIVE and r_pub.pwd_verified is False
    finally:
        cache.close()


async def test_quark_uc_fail_closed_missing_stoken_and_missing_list(tmp_path):
    """夸克 / UC：token=0 缺少 stoken 或 detail=0 缺少 list 字段时严格 fail-closed 判 UNKNOWN。"""
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "sharepage/token" in url:
            body = request.read().decode()
            if "nostoken01" in body:
                return httpx.Response(200, json={"status": 200, "code": 0, "data": {"title": "缺stoken"}})
            return httpx.Response(200, json={"status": 200, "code": 0, "data": {"stoken": "st_nolist"}})
        if "sharepage/detail" in url:
            return httpx.Response(200, json={"status": 200, "code": 0, "data": {"share": {"status": 1}}})
        return httpx.Response(404)

    cache = VerifyCache(tmp_path / "quc_fc.sqlite3")
    pool = VerifierPool(cfg={"retries": 0, "timeout": 5, "services": {"quark": {"qps": 0}, "uc": {"qps": 0}}}, cache=cache)
    try:
        assert (await run_with(pool, handler, make_resource("https://pan.quark.cn/s/nostoken01"))).status is Status.UNKNOWN
        assert (await run_with(pool, handler, make_resource("https://pan.quark.cn/s/nolist0001"))).status is Status.UNKNOWN
        assert (await run_with(pool, handler, make_resource("https://drive.uc.cn/s/nostoken01"))).status is Status.UNKNOWN
        assert (await run_with(pool, handler, make_resource("https://drive.uc.cn/s/nolist0001"))).status is Status.UNKNOWN
    finally:
        cache.close()


async def test_pan115_item_violation_flags_and_doc_need_pwd_never_false_alive(tmp_path):
    """115：全部条目违规(check_code/check_msg/vio)判 DEAD，部分违规标提示；金山文档需密码页带 pwd 时仍判 NEED_PWD 绝不假报 ALIVE。"""
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "webapi.115.com" in url:
            sc = request.url.params.get("share_code", "")
            if sc == "allvio0001":
                return httpx.Response(200, json={"state": True, "errno": 0, "data": {"shareinfo": {"share_state": 1, "have_vio_file": 1}, "count": 1, "list": [{"n": "x.mp4", "check_code": 1, "check_msg": "文件涉嫌违规"}]}})
            if sc == "partvio001":
                return httpx.Response(200, json={"state": True, "errno": 0, "data": {"shareinfo": {"share_state": 1, "have_vio_file": 1}, "count": 2, "list": [{"n": "ok.mkv", "check_code": 0}, {"n": "bad.mkv", "vio": 1}]}})
        if "drive.kdocs.cn/api/v5/links/" in url:
            return httpx.Response(200, json={"fileinfo": {"fname": "加密表格.xlsx", "fsize": 2048}, "need_password": True})
        return httpx.Response(404)

    cache = VerifyCache(tmp_path / "p115_doc.sqlite3")
    pool = VerifierPool(cfg={"retries": 0, "timeout": 5, "services": {"115": {"qps": 0}, "doc": {"qps": 0}}}, cache=cache)
    try:
        assert (await run_with(pool, handler, make_resource("https://115cdn.com/s/allvio0001"))).status is Status.DEAD
        part = await run_with(pool, handler, make_resource("https://115cdn.com/s/partvio001"))
        assert part.status is Status.ALIVE and "违规" in (part.note or "")

        # 金山文档加密链接即使传入了未验证的 pwd，也不得误判 ALIVE
        kdoc = await run_with(pool, handler, make_resource("https://www.kdocs.cn/l/pwdlocked001", "wrong"))
        assert kdoc.status is Status.NEED_PWD and kdoc.pwd_verified is False
    finally:
        cache.close()


def test_cache_v4_migration_clears_false_dead_tianyi_and_dirty_mobile_keys(tmp_path):
    """升级到 CACHE_VERSION>=4 时自动清理历史天翼误判过期死链与未清理中文尾巴的移动云盘死链。"""
    import sqlite3
    from pansearch.verify.cache import CACHE_VERSION

    assert CACHE_VERSION >= 4
    db = tmp_path / "migrate_v4.sqlite3"
    conn = sqlite3.connect(str(db))
    conn.execute(
        "CREATE TABLE dead_links (key TEXT PRIMARY KEY, status TEXT NOT NULL, errno INTEGER, note TEXT, marked_at REAL NOT NULL)"
    )
    conn.execute("INSERT INTO dead_links VALUES ('tianyi:cloud.189.cn/t/Live7Day1', 'dead', 200, '分享链接已过期', 1.0)")
    conn.execute("INSERT INTO dead_links VALUES ('tianyi:cloud.189.cn/t/RealDead1', 'not_found', 400, '分享不存在', 1.0)")
    conn.execute("INSERT INTO dead_links VALUES ('mobile:abc123%EF%BC%88提取码%EF%BC%9A1234', 'not_found', 200, '不存在', 1.0)")
    conn.commit()
    conn.close()

    cache = VerifyCache(db)
    try:
        assert cache.is_dead("tianyi:cloud.189.cn/t/Live7Day1") is False
        assert cache.is_dead("tianyi:cloud.189.cn/t/RealDead1") is True
        assert cache.is_dead("mobile:abc123%EF%BC%88提取码%EF%BC%9A1234") is False
        # 升级完成后新写入的真实过期天翼死链，再次打开缓存库时绝不能被误删
        from pansearch.core.models import VerifyResult

        cache.mark_dead(
            "tianyi:cloud.189.cn/t/GenuineExpired99",
            VerifyResult(status=Status.DEAD, errno=200, note="分享链接已过期", method="tianyi"),
        )
    finally:
        cache.close()

    cache2 = VerifyCache(db)
    try:
        assert cache2.is_dead("tianyi:cloud.189.cn/t/GenuineExpired99") is True
    finally:
        cache2.close()


async def test_lanzou_real_woozooo_ajaxfile_comments_public_empty_and_off_div(tmp_path):
    """蓝奏云：实测 woozooo 绝对路径 ajaxfile.php + 注释假数据干扰 + 拼接 data + iframe Referer + 公开空目录 + .off 空页。"""
    seen_referers: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/iRealPwd1" in url:
            return httpx.Response(
                200,
                text=(
                    "<html><title>文件 - 蓝奏云</title>"
                    "<div id='passwddiv'>请输入密码</div><script>"
                    "var kdns =1;\n"
                    "var isngis = '';\n"
                    "var isngis = 'REAL_SIGN_TOKEN';\n"
                    "//data : { 'action':'downprocess','sign':v,'kd':kdns,'p':pwd, },\n"
                    "$.ajax({\n"
                    "  url : 'https://apifile2.woozooo.com/ajaxfile.php?file=123511188',////\n"
                    "  //data : { 'action':'downprocess','sign':wrong_v,'kd':kdns,'p':pwd, },/////data\n"
                    "  data : { 'action':'downprocess','sign':isngis,'kd':kdns,'p':pwd, },//\n"
                    "  //data : { 'action':'downprocess','sign':v,'kd':kdns,'p':pwd, },//\n"
                    "});</script></html>"
                ),
            )
        if "apifile2.woozooo.com/ajaxfile.php" in url:
            body = request.read().decode()
            assert "sign=REAL_SIGN_TOKEN" in body and "kd=1" in body
            if "p=1444" in body:
                return httpx.Response(200, json={"zt": 1, "dom": "https://dl.dmp.com", "url": "?ok", "inf": "工具箱v2.zip"})
            return httpx.Response(200, json={"zt": 0, "url": 0, "inf": "密码错误"})
        if "/iConcat1" in url:
            return httpx.Response(
                200,
                text=(
                    "<html><title>拼接单文件 - 蓝奏云</title><div id='pwdload'>请输入密码</div><script>"
                    "var skdkvip = 'CONCAT_SIG';"
                    "$.ajax({url:'/ajaxfiles.php?file=777', data: 'action=downprocess&sign='+skdkvip+'&p='+pwd});"
                    "</script></html>"
                ),
            )
        if "/iIfrPwd1" in url:
            return httpx.Response(200, text='<html><title>外层标题 - 蓝奏云</title><iframe src="/fn?subpwd01"></iframe></html>')
        if "/fn?subpwd01" in url:
            return httpx.Response(
                200,
                text=(
                    "<html><div id='pwdload'>请输入密码</div><script>"
                    "var sk = 'IFR_SIG';"
                    "$.ajax({url:'/ajaxfiles.php?file=888', data:{action:'downprocess', sign:sk, p:pwd}});"
                    "</script></html>"
                ),
            )
        if "ajaxfiles.php" in url:
            seen_referers.append(request.headers.get("referer", ""))
            body = request.read().decode()
            if ("sign=CONCAT_SIG" in body or "sign=IFR_SIG" in body) and "p=ok88" in body:
                return httpx.Response(200, json={"zt": 1, "dom": "https://dl.dmp.com", "url": "dl_ok", "inf": "真实文件.apk"})
            return httpx.Response(200, json={"zt": 0, "inf": "密码不正确"})
        if "/bPubEmpty1" in url:
            return httpx.Response(
                200,
                text=(
                    "<html><title>空公开目录 - 蓝奏云</title><script>"
                    "var t1 = '170000'; var k1 = 'abc';"
                    "$.ajax({url:'/filemoreajax.php?file=999', data:{'lx':2,'fid':999,'uid':'12','pg':pgs,'t':t1,'k':k1}});"
                    "</script></html>"
                ),
            )
        if "filemoreajax.php?file=999" in url:
            return httpx.Response(200, json={"zt": 2, "info": "没有了", "text": None})
        if "/s/swee" in url:
            return httpx.Response(
                200,
                text='<html><title> </title><body><div class="off"><div class="off0"><div class="off1"></div></div></div></body></html>',
            )
        return httpx.Response(404)

    cache = VerifyCache(tmp_path / "lz_real.sqlite3")
    pool = VerifierPool(cfg={"retries": 0, "timeout": 5, "services": {"lanzou": {"qps": 0}}}, cache=cache)
    try:
        # 1. woozooo 绝对 URL + JS 注释假数据干扰：正确码 ALIVE+真文件名，错码 WRONG_PWD，无码 NEED_PWD 且不把泛型 "文件" 当标题
        ok_r = await run_with(pool, handler, make_resource("https://wwbr.lanzouw.com/iRealPwd1", "1444"))
        assert ok_r.status is Status.ALIVE and ok_r.pwd_verified is True and ok_r.title_hint == "工具箱v2.zip"
        bad_r = await run_with(pool, handler, make_resource("https://wwbr.lanzouw.com/iRealPwd1", "zzzz"))
        assert bad_r.status is Status.WRONG_PWD
        none_r = await run_with(pool, handler, make_resource("https://wwbr.lanzouw.com/iRealPwd1"))
        assert none_r.status is Status.NEED_PWD and none_r.title_hint is None

        # 2. 字符串拼接 data + iframe 内嵌密码页（必须以 iframe URL 作为 Referer）
        ok_c = await run_with(pool, handler, make_resource("https://wwbr.lanzouw.com/iConcat1", "ok88"))
        assert ok_c.status is Status.ALIVE and ok_c.pwd_verified is True
        ok_i = await run_with(pool, handler, make_resource("https://wwbr.lanzouw.com/iIfrPwd1", "ok88"))
        assert ok_i.status is Status.ALIVE and ok_i.pwd_verified is True
        assert any(ref.endswith("/fn?subpwd01") for ref in seen_referers)

        # 3. 公开目录 filemoreajax 返回 zt=2("没有了") 判 DEAD；.off 空页判 NOT_FOUND
        assert (await run_with(pool, handler, make_resource("https://yq7.lanzout.com/bPubEmpty1"))).status is Status.DEAD
        assert (await run_with(pool, handler, make_resource("https://yq7.lanzout.com/s/swee"))).status is Status.NOT_FOUND
    finally:
        cache.close()


async def test_kdocs_403_business_json_no_circuit_trip_and_linkinfo_checks(tmp_path):
    """金山文档：HTTP 403 业务 JSON 精准判 NOT_FOUND/DEAD 且绝不触发熔断；linkinfo.status/expire_time/need_password 完整校验。"""
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "notexist" in url:
            return httpx.Response(403, json={"result": "lightLinkNotExist", "msg": "轻地址不存在"})
        if "forbid" in url:
            return httpx.Response(403, json={"result": "lightlinkForbid", "msg": "链接文档禁止访问"})
        if "waf403" in url:
            return httpx.Response(403, text="<html>Access Denied</html>")
        if "closed1" in url:
            return httpx.Response(200, json={"fileinfo": {"fname": "已关闭.xlsx"}, "linkinfo": {"status": "closed"}})
        if "expired1" in url:
            return httpx.Response(200, json={"fileinfo": {"fname": "已过期.xlsx"}, "linkinfo": {"status": "open", "expire_time": 1600000000}})
        if "lipwd01" in url:
            return httpx.Response(200, json={"fileinfo": {"fname": "需密.xlsx"}, "linkinfo": {"status": "open", "need_password": True}})
        return httpx.Response(200, json={"fileinfo": {"fname": "正常.ksheet", "fsize": 1024}, "linkinfo": {"status": "open", "expire_time": 0}})

    cache = VerifyCache(tmp_path / "kdocs_r3.sqlite3")
    pool = VerifierPool(cfg={"retries": 0, "timeout": 5, "circuit_threshold": 2, "services": {"doc": {"qps": 0}}}, cache=cache)
    try:
        # 连续 3 次 403 业务 JSON（超过 circuit_threshold=2）绝不能打开熔断器，且精准判 NOT_FOUND / DEAD
        assert (await run_with(pool, handler, make_resource("https://kdocs.cn/l/notexist01"))).status is Status.NOT_FOUND
        assert (await run_with(pool, handler, make_resource("https://kdocs.cn/l/notexist02"))).status is Status.NOT_FOUND
        assert (await run_with(pool, handler, make_resource("https://kdocs.cn/l/forbid0001"))).status is Status.DEAD
        assert pool.circuits["doc"].state == "closed"

        # 随后正常链接仍可正常验活
        assert (await run_with(pool, handler, make_resource("https://kdocs.cn/l/gooddoc001"))).status is Status.ALIVE

        # linkinfo.status=closed / expire_time 过期 / need_password 均精准拦截
        assert (await run_with(pool, handler, make_resource("https://kdocs.cn/l/closed1001"))).status is Status.DEAD
        assert (await run_with(pool, handler, make_resource("https://kdocs.cn/l/expired101"))).status is Status.DEAD
        assert (await run_with(pool, handler, make_resource("https://kdocs.cn/l/lipwd01001", "wrong"))).status is Status.NEED_PWD

        # 非 JSON 403 WAF 仍正常判 UNKNOWN 并计入失败
        assert (await run_with(pool, handler, make_resource("https://kdocs.cn/l/waf4030001"))).status is Status.UNKNOWN
    finally:
        cache.close()


async def test_fail_closed_missing_list_123_mobile_and_aliyun_encrypted(tmp_path):
    """123 缺 InfoList、移动 139 空 data、阿里 list_by_share 缺 items 均严格 fail-closed 判 UNKNOWN（绝不判活也不永久拉黑）。"""
    mob_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal mob_calls
        url = str(request.url)
        if "123684.com/b/api/share/get" in url:
            return httpx.Response(200, json={"code": 0, "data": {"Expired": False}})
        if "yun.139.com" in url:
            mob_calls += 1
            body = request.read().decode()
            if "MOBEMPTYDATA" in body:
                return httpx.Response(200, json={"resultCode": "0", "data": {}})
            return httpx.Response(200, json={"resultCode": "0", "data": {"isPasswd": 0, "caLst": [{"caName": "公开目录"}], "coLst": []}})
        if "api.aliyundrive.com" in url:
            if "get_share_by_anonymous" in url:
                return httpx.Response(200, json={"share_name": "加密盘", "has_pwd": True})
            if "get_share_token" in url:
                return httpx.Response(200, json={"share_token": "tok_ok"})
            if "list_by_share" in url:
                return httpx.Response(200, json={"next_marker": ""})
        return httpx.Response(404)

    cache = VerifyCache(tmp_path / "fc_r3.sqlite3")
    pool = VerifierPool(cfg={"retries": 0, "timeout": 5, "services": {"123": {"qps": 0}, "mobile": {"qps": 0}, "aliyun": {"qps": 0}}}, cache=cache)
    try:
        r123 = await run_with(pool, handler, make_resource("https://www.123684.com/s/NoInfoList1"))
        assert r123.status is Status.UNKNOWN
        assert cache.is_dead("123:www.123684.com/s/NoInfoList1") is False

        rmob_empty = await run_with(pool, handler, make_resource("https://yun.139.com/shareweb/#/w/i/MOBEMPTYDATA"))
        assert rmob_empty.status is Status.UNKNOWN
        assert cache.is_dead("mobile:MOBEMPTYDATA") is False

        mob_calls = 0
        rmob_pub = await run_with(pool, handler, make_resource("https://yun.139.com/shareweb/#/w/i/MOBISPASS0", "zzzz"))
        assert rmob_pub.status is Status.ALIVE and rmob_pub.pwd_verified is False
        assert mob_calls == 1  # isPasswd=0 时无需发第二次空码探测

        rali = await run_with(pool, handler, make_resource("https://www.alipan.com/s/AliNoItems1", "good"))
        assert rali.status is Status.UNKNOWN
    finally:
        cache.close()
