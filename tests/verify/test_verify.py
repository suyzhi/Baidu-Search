"""验活逻辑测试 —— 用 MockTransport，完全离线。

锁住三个关键结论：
  1. shorturlinfo 用【完整 token（带开头 1）】
  2. share/verify  用【去掉开头 1】的 token
  3. errno 映射：0=码对 / -9=码错 / 105=不存在 / 140=不存在 / -9(shorturlinfo)=需码
"""

from __future__ import annotations

import httpx
import pytest

from pansearch.parsing.dedupe import build_resources
from pansearch.core.models import RawHit, Status
from pansearch.verify.cache import VerifyCache
from pansearch.verify.baidu import BaiduVerifier

SURL = "1AbCdEfGhIjKlMnOpQrStUv"
BARE = "AbCdEfGhIjKlMnOpQrStUv"


def make_resource(pwd: str | None = None):
    res = build_resources(
        [RawHit(source="t", kind="t", url=f"https://pan.baidu.com/s/{SURL}", pwd=pwd)]
    )
    assert res, "链接应能解析为百度资源"
    return res[0]


def make_verifier(tmp_path, handler):
    verifier = BaiduVerifier(
        cfg={
            "cache_ttl_hours": 6,
            "rate_limit_qps": 0,   # 测试中不限速
            "concurrency": 4,
            "timeout": 5,
            "retries": 0,
        },
        cache=VerifyCache(tmp_path / "cache.sqlite3"),
    )
    verifier._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    verifier._warmed = True
    return verifier


def record(seen: dict, share_errno=0, short_errno=2):
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        params = dict(request.url.params)
        if "/share/verify" in url:
            seen["share_surl"] = params.get("surl")
            seen["share_pwd"] = request.content.decode().split("pwd=")[1].split("&")[0]
            return httpx.Response(200, json={"errno": share_errno})
        if "/api/shorturlinfo" in url:
            seen["short_surl"] = params.get("shorturl")
            return httpx.Response(200, json={"errno": short_errno})
        return httpx.Response(200, text="ok")

    return handler


async def test_share_verify_uses_stripped_token_and_detects_alive(tmp_path):
    seen: dict = {}
    verifier = make_verifier(tmp_path, record(seen, share_errno=0, short_errno=-9))
    out = await verifier.verify(make_resource("abcd"))
    assert out.status is Status.ALIVE
    assert out.errno == 0
    assert seen["share_surl"] == BARE          # 关键：去掉了开头 1
    assert seen["share_pwd"] == "abcd"


async def test_shorturlinfo_uses_full_token(tmp_path):
    """回归：用去掉 1 的 token 会让短链信息接口恒返回 2（假阳性）。"""
    seen: dict = {}
    verifier = make_verifier(tmp_path, record(seen, short_errno=-9))
    out = await verifier.verify(make_resource(None))
    assert out.status is Status.NEED_PWD
    assert seen["short_surl"] == SURL          # 关键：保留开头 1


async def test_wrong_password_falls_back_to_liveness(tmp_path):
    """-9 表示提取码错误；链接本身仍存活 -> wrong_pwd（不能判死）。"""
    seen: dict = {}
    verifier = make_verifier(tmp_path, record(seen, share_errno=-9, short_errno=-9))
    out = await verifier.verify(make_resource("zzzz"))
    assert out.status is Status.WRONG_PWD
    assert out.errno == -9
    assert "提取码" in (out.note or "")


async def test_share_not_found(tmp_path):
    seen: dict = {}
    verifier = make_verifier(tmp_path, record(seen, share_errno=105))
    out = await verifier.verify(make_resource("abcd"))
    assert out.status is Status.NOT_FOUND


async def test_shorturlinfo_140_is_not_found(tmp_path):
    seen: dict = {}
    verifier = make_verifier(tmp_path, record(seen, short_errno=140))
    out = await verifier.verify(make_resource(None))
    assert out.status is Status.NOT_FOUND


async def test_unknown_errno_is_not_claimed_dead(tmp_path):
    seen: dict = {}
    verifier = make_verifier(tmp_path, record(seen, share_errno=99999))
    out = await verifier.verify(make_resource("abcd"))
    assert out.status is Status.UNKNOWN


async def test_unmapped_code_falls_back_to_liveness(tmp_path):
    """回归：2026-09 起百度 share/verify 对所有链接恒返回 -62（含已验证存活的）。

    不能因此把百度结果全标成"未知" —— 应回退到 shorturlinfo 判定链接还在不在。
    """
    seen: dict = {}
    verifier = make_verifier(tmp_path, record(seen, share_errno=-62, short_errno=-9))
    out = await verifier.verify(make_resource("abcd"))
    assert out.status is Status.NEED_PWD
    assert out.errno == -62
    assert "未经验证" in (out.note or "")
    assert out.pwd_verified is False
    assert seen["short_surl"] == SURL      # 确实回退查了 shorturlinfo


async def test_unmapped_code_with_dead_link_still_marks_dead(tmp_path):
    seen: dict = {}
    verifier = make_verifier(tmp_path, record(seen, share_errno=-62, short_errno=140))
    out = await verifier.verify(make_resource("abcd"))
    assert out.status is Status.NOT_FOUND


async def test_verified_alive_still_requires_errno_zero(tmp_path):
    """-62 走回退路径后不能变成"码已验证"。"""
    seen: dict = {}
    verifier = make_verifier(tmp_path, record(seen, share_errno=-62, short_errno=-9))
    out = await verifier.verify(make_resource("abcd"))
    assert out.pwd_verified is False

    # 用独立的缓存目录，避免命中上一条的缓存
    seen2: dict = {}
    verifier2 = make_verifier(tmp_path / "second", record(seen2, share_errno=0, short_errno=-9))
    ok = await verifier2.verify(make_resource("abcd"))
    assert ok.status is Status.ALIVE
    assert ok.pwd_verified is True


async def test_cache_hit_writes_back_to_resource(tmp_path):
    """回归：缓存命中必须写回 res.verify，否则会被显示成"未校验"。"""
    seen: dict = {}
    verifier = make_verifier(tmp_path, record(seen, share_errno=0, short_errno=-9))
    res = make_resource("abcd")

    first = await verifier.verify(res)
    assert first.status is Status.ALIVE
    assert res.verify is first

    res2 = make_resource("abcd")
    second = await verifier.verify(res2)
    assert res2.verify is second
    assert second.status is Status.ALIVE
    assert (second.method or "").startswith("cache")


async def test_cache_key_includes_password(tmp_path):
    """同一链接、不同提取码必须分开缓存，否则会串味。"""
    seen: dict = {}
    verifier = make_verifier(tmp_path, record(seen, share_errno=0))

    ok = make_resource("abcd")
    await verifier.verify(ok)

    bad = make_resource("zzzz")
    out = await verifier.verify(bad)
    # 若缓存键没带 pwd，这里会错误地命中 alive 缓存
    assert out.method == "share_verify"


async def test_non_baidu_is_unsupported(tmp_path):
    seen: dict = {}
    verifier = make_verifier(tmp_path, record(seen))
    res = build_resources(
        [RawHit(source="t", kind="t", url="https://pan.quark.cn/s/251cd20497e6")]
    )[0]
    out = await verifier.verify(res)
    assert out.status is Status.UNSUPPORTED


@pytest.mark.parametrize(
    "short_errno,expected",
    [(0, Status.ALIVE),
     # errno=2 只会在"用去掉开头 1 的 token"时出现（对任何链接都返回 2），
     # 因此它是无区分度的假阳性信号 -> 保守判为 unknown，绝不宣称存活。
     (2, Status.UNKNOWN),
     (-9, Status.NEED_PWD),
     # 实测 errno=-21 为「来晚啦，该分享已被取消」，不是需码
     (-21, Status.DEAD),
     (140, Status.NOT_FOUND), (-3, Status.DEAD)],
)
async def test_shorturlinfo_errno_table(tmp_path, short_errno, expected):
    seen: dict = {}
    verifier = make_verifier(tmp_path, record(seen, short_errno=short_errno))
    out = await verifier.verify(make_resource(None))
    assert out.status is expected


# ---------------------------------------------------------------- shorturlinfo title_hint
async def test_shorturlinfo_extracts_title_hint(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/api/shorturlinfo" in url:
            surl = request.url.params.get("shorturl", "")
            if surl.endswith("A"):
                return httpx.Response(200, json={"errno": 0, "title": "  沙丘2 4K HDR  "})
            if surl.endswith("B"):
                return httpx.Response(200, json={"errno": -9, "title": "三体全集"})
            if surl.endswith("C"):
                return httpx.Response(200, json={"errno": 0, "title": "   "})
            return httpx.Response(200, json={"errno": 140, "title": "已删除不该用"})
        if "/share/verify" in url:
            return httpx.Response(200, json={"errno": -62})
        return httpx.Response(200, text="ok")

    verifier = make_verifier(tmp_path, handler)

    def _res(suffix: str, pwd: str | None = None):
        return build_resources(
            [RawHit(source="t", kind="t", url=f"https://pan.baidu.com/s/1AbCdEfGhIjKlMnOpQr{suffix}", pwd=pwd)]
        )[0]

    r_alive = await verifier.verify(_res("A"))
    assert r_alive.status is Status.ALIVE
    assert r_alive.title_hint == "沙丘2 4K HDR"
    assert r_alive.pwd_verified is False

    r_need = await verifier.verify(_res("B"))
    assert r_need.status is Status.NEED_PWD
    assert r_need.title_hint == "三体全集"
    assert r_need.pwd_verified is False

    r_blank = await verifier.verify(_res("C"))
    assert r_blank.status is Status.ALIVE
    assert r_blank.title_hint is None

    r_dead = await verifier.verify(_res("D"))
    assert r_dead.status is Status.NOT_FOUND
    assert r_dead.title_hint is None

    # -62 回退路径同样能带回 shorturlinfo 的 title_hint，且 pwd_verified 保持 False
    r_fb = await verifier.verify(_res("B", pwd="abcd"))
    assert r_fb.status is Status.NEED_PWD
    assert r_fb.title_hint == "三体全集"
    assert r_fb.pwd_verified is False


# ---------------------------------------------------------------- 自适应 -62 旁路
async def test_baidu_neg62_bypass_default_threshold_preserves_small_calls(tmp_path):
    """默认阈值 3：前 2 次 -62 不旁路，第 3 次触发旁路，后续直走 shorturlinfo。"""
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        calls.append(path)
        if "/share/verify" in path:
            return httpx.Response(200, json={"errno": -62})
        if "/api/shorturlinfo" in path:
            return httpx.Response(200, json={"errno": -9, "title": "演示标题"})
        return httpx.Response(200, text="ok")

    now = [100.0]
    verifier = BaiduVerifier(
        cfg={"cache_ttl_hours": 6, "rate_limit_qps": 0, "concurrency": 1, "timeout": 5, "retries": 0},
        cache=VerifyCache(tmp_path / "cache.sqlite3"),
        clock=lambda: now[0],
    )
    verifier._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    verifier._warmed = True

    def _link(i: int):
        return build_resources(
            [RawHit(source="t", kind="t", url=f"https://pan.baidu.com/s/1AbCdEfGhIjKlMnOp{i:04d}", pwd="abcd")]
        )[0]

    try:
        # 第 1、2 次：未达阈值 3，不进入旁路
        await verifier.verify(_link(1))
        await verifier.verify(_link(2))
        assert verifier.share_verify_bypassed is False
        assert calls.count("/share/verify") == 2

        # 第 3 次：达到阈值 3，进入旁路
        await verifier.verify(_link(3))
        assert verifier.share_verify_bypassed is True
        assert calls.count("/share/verify") == 3

        # 第 4~10 次：全部跳过 share/verify，只打 shorturlinfo（10 条共 13 次请求而非 20 次）
        for i in range(4, 11):
            out = await verifier.verify(_link(i))
            assert out.status is Status.NEED_PWD
            assert out.pwd_verified is False
            assert out.title_hint == "演示标题"
        assert calls.count("/share/verify") == 3
        assert calls.count("/api/shorturlinfo") == 10
        assert len(calls) == 13
    finally:
        await verifier.__aexit__()


async def test_baidu_neg62_bypass_five_links_six_requests_and_probe_recovery(tmp_path):
    """5 条链接触发 -62 旁路只需 6 次请求（而非 10 次），冷却到期后单条探测可自动恢复。"""
    calls: list[str] = []
    sv_errno = [-62]

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        calls.append(path)
        if "/share/verify" in path:
            return httpx.Response(200, json={"errno": sv_errno[0]})
        if "/api/shorturlinfo" in path:
            return httpx.Response(200, json={"errno": -9, "title": "恢复测试"})
        return httpx.Response(200, text="ok")

    now = [1000.0]
    verifier = BaiduVerifier(
        cfg={
            "cache_ttl_hours": 6,
            "rate_limit_qps": 0,
            "concurrency": 1,
            "timeout": 5,
            "retries": 0,
            "share_verify_bypass_threshold": 1,
            "share_verify_bypass_cooldown": 60.0,
        },
        cache=VerifyCache(tmp_path / "cache.sqlite3"),
        clock=lambda: now[0],
    )
    verifier._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    verifier._warmed = True

    def _link(i: int):
        return build_resources(
            [RawHit(source="t", kind="t", url=f"https://pan.baidu.com/s/1BypassLinkToken{i:04d}", pwd="abcd")]
        )[0]

    try:
        for i in range(5):
            out = await verifier.verify(_link(i))
            assert out.status is Status.NEED_PWD
            assert out.pwd_verified is False
            assert out.title_hint == "恢复测试"

        # 第 1 条走了 share/verify(-62) + shorturlinfo，后 4 条直走 shorturlinfo -> 总计 6 次而非 10 次
        assert len(calls) == 6
        assert calls.count("/share/verify") == 1
        assert calls.count("/api/shorturlinfo") == 5
        assert verifier.share_verify_bypassed is True

        # 冷却到期：探测仍返回 -62 -> 重新进入冷却，后续链接继续旁路
        now[0] += 61.0
        assert verifier.share_verify_bypassed is False
        out_probe_fail = await verifier.verify(_link(10))
        assert out_probe_fail.status is Status.NEED_PWD
        assert calls.count("/share/verify") == 2
        assert verifier.share_verify_bypassed is True

        await verifier.verify(_link(11))
        assert calls.count("/share/verify") == 2  # 冷却中跳过

        # 再次冷却到期：百度恢复返回 0 -> 探测成功，自动退出旁路并恢复码已验证
        now[0] += 61.0
        sv_errno[0] = 0
        out_recover = await verifier.verify(_link(12))
        assert out_recover.status is Status.ALIVE
        assert out_recover.pwd_verified is True
        assert verifier.share_verify_bypassed is False
        assert calls.count("/share/verify") == 3

        # 恢复后后续链接正常走 share/verify
        out_next = await verifier.verify(_link(13))
        assert out_next.status is Status.ALIVE
        assert out_next.pwd_verified is True
        assert calls.count("/share/verify") == 4
    finally:
        await verifier.__aexit__()


async def test_baidu_limiter_penalizes_429_403_and_rewards_normal(tmp_path):
    """429/403 联动 RateLimiter.penalize(retry_after)，正常响应联动 reward()。"""
    responses = [
        httpx.Response(429, headers={"Retry-After": "0"}, text="rate limited"),
        httpx.Response(403, headers={"Retry-After": "0"}, text="forbidden"),
        httpx.Response(200, json={"errno": 0, "title": "正常"}),
        httpx.Response(200, json={"errno": 0, "title": "正常"}),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return responses.pop(0) if responses else httpx.Response(200, json={"errno": 0})

    verifier = BaiduVerifier(
        cfg={"cache_ttl_hours": 6, "rate_limit_qps": 100.0, "concurrency": 1, "timeout": 5, "retries": 0},
        cache=VerifyCache(tmp_path / "cache.sqlite3"),
    )
    verifier._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    verifier._warmed = True
    base_interval = verifier.limiter.interval

    def _link(i: int):
        return build_resources(
            [RawHit(source="t", kind="t", url=f"https://pan.baidu.com/s/1LimitTokenTest{i:04d}")]
        )[0]

    try:
        r1 = await verifier.verify(_link(1))
        assert r1.status is Status.UNKNOWN
        assert verifier.limiter.interval == pytest.approx(base_interval * 2.0)

        r2 = await verifier.verify(_link(2))
        assert r2.status is Status.UNKNOWN
        assert verifier.limiter.interval == pytest.approx(base_interval * 4.0)

        penalized_interval = verifier.limiter.interval
        r3 = await verifier.verify(_link(3))
        assert r3.status is Status.ALIVE
        assert verifier.limiter.interval < penalized_interval
    finally:
        await verifier.__aexit__()


async def test_baidu_share_verify_zero_followed_by_share_list_catches_cancelled_and_empty(tmp_path):
    """回归：百度 share/verify 对已取消分享仍返回 errno=0 + randsk，必须走 share/list 二次确认。"""
    seen_cookies: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/share/verify" in url:
            surl = request.url.params.get("surl", "")
            return httpx.Response(200, json={"errno": 0, "randsk": f"sk_{surl}"})
        if "/share/list" in url:
            seen_cookies.append(request.headers.get("cookie", ""))
            su = request.url.params.get("shorturl", "")
            if su.endswith("DEAD21"):
                return httpx.Response(200, json={"errno": -21, "show_msg": "来晚啦，该分享已被取消"})
            if su.endswith("EMPTY0"):
                return httpx.Response(200, json={"errno": 0, "list": []})
            return httpx.Response(
                200,
                json={
                    "errno": 0,
                    "title": "真实资源包",
                    "list": [{"server_filename": "三体全集.epub", "size": 2097152, "isdir": 0}],
                },
            )
        return httpx.Response(200, json={"errno": 0})

    verifier = make_verifier(tmp_path, handler)

    def _res(suffix: str):
        return build_resources(
            [RawHit(source="t", kind="t", url=f"https://pan.baidu.com/s/1TestShare{suffix}", pwd="abcd")]
        )[0]

    try:
        r_dead = await verifier.verify(_res("DEAD21"))
        assert r_dead.status is Status.DEAD
        assert r_dead.errno == -21
        assert "取消" in (r_dead.note or "")

        r_empty = await verifier.verify(_res("EMPTY0"))
        assert r_empty.status is Status.DEAD
        assert "为空" in (r_empty.note or "")

        r_alive = await verifier.verify(_res("LIVE01"))
        assert r_alive.status is Status.ALIVE
        assert r_alive.pwd_verified is True
        assert r_alive.title_hint == "三体全集.epub"
        assert r_alive.size_hint == "2 MB"
        assert any("BDCLND=sk_TestShareLIVE01" in c for c in seen_cookies)
    finally:
        await verifier.__aexit__()


async def test_baidu_shorturlinfo_empty_list_and_show_msg_inference(tmp_path):
    """shorturlinfo 返回空 list 或未知错误码但 show_msg 明确写着「已被取消/不存在」时不得误判存活。"""
    def handler(request: httpx.Request) -> httpx.Response:
        su = request.url.params.get("shorturl", "")
        if su.endswith("EMPTY"):
            return httpx.Response(200, json={"errno": 0, "list": []})
        if su.endswith("MSG99"):
            return httpx.Response(200, json={"errno": 99999, "show_msg": "啊哦，你来晚了，分享的文件已经被取消了"})
        return httpx.Response(200, json={"errno": 0, "title": "正常文件", "list": [{"server_filename": "a.zip", "size": 1024}]})

    verifier = make_verifier(tmp_path, handler)

    def _res(suffix: str):
        return build_resources(
            [RawHit(source="t", kind="t", url=f"https://pan.baidu.com/s/1ShortTest{suffix}")]
        )[0]

    try:
        assert (await verifier.verify(_res("EMPTY"))).status is Status.DEAD
        assert (await verifier.verify(_res("MSG99"))).status is Status.DEAD
        r_ok = await verifier.verify(_res("OK001"))
        assert r_ok.status is Status.ALIVE and r_ok.title_hint == "正常文件"
    finally:
        await verifier.__aexit__()


async def test_baidu_no_randsk_unknown_shorturlinfo_does_not_claim_alive(tmp_path):
    """回归：share/verify=0 但未返回 randsk 且回退 shorturlinfo 返回 unknown(errno=2) 时绝不能判 ALIVE。"""
    seen: dict = {}
    verifier = make_verifier(tmp_path, record(seen, share_errno=0, short_errno=2))
    try:
        out = await verifier.verify(make_resource("abcd"))
        assert out.status is Status.UNKNOWN
        assert out.pwd_verified is False
    finally:
        await verifier.__aexit__()


async def test_baidu_concurrent_bdclnd_cookie_isolation(tmp_path):
    """并发压测：12 条混杂存活与 -21 取消分享的链接返回 Set-Cookie: BDCLND 时，绝不串味。"""
    import asyncio

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/share/verify" in url:
            su = request.url.params.get("surl", "")
            sk = f"sk_{su}"
            return httpx.Response(
                200,
                json={"errno": 0, "randsk": sk},
                headers={"Set-Cookie": f"BDCLND={sk}; Path=/; Domain=.pan.baidu.com"},
            )
        if "/share/list" in url:
            su = request.url.params.get("shorturl", "")
            cookie = request.headers.get("cookie", "")
            expected_sk = f"BDCLND=sk_{su}"
            # 严格校验每次 /share/list 请求携带的 BDCLND 恰好属于当前链接、未混入他人的 randsk
            assert expected_sk in cookie, f"cookie mismatch for {su}: {cookie!r}"
            assert cookie.count("BDCLND=") == 1, f"duplicate BDCLND leaked: {cookie!r}"
            if "DEAD" in su:
                return httpx.Response(200, json={"errno": -21, "show_msg": "来晚啦，该分享已被取消"})
            return httpx.Response(
                200,
                json={"errno": 0, "list": [{"server_filename": f"file_{su}.zip", "size": 1024, "isdir": 0}]},
            )
        return httpx.Response(200, json={"errno": 0})

    verifier = make_verifier(tmp_path, handler)
    verifier._client.cookies.set("BAIDUID", "base_id", domain=".baidu.com", path="/")
    items = [
        build_resources(
            [RawHit(source="t", kind="t", url=f"https://pan.baidu.com/s/1Conc{'DEAD' if i % 2 else 'LIVE'}{i:02d}", pwd="abcd")]
        )[0]
        for i in range(12)
    ]
    try:
        results = await asyncio.gather(*(verifier.verify(r) for r in items))
        for i, res in enumerate(results):
            if i % 2:
                assert res.status is Status.DEAD
            else:
                assert res.status is Status.ALIVE and res.pwd_verified is True
        # 共享 jar 上绝不残留 BDCLND，但基础 BAIDUID 仍在
        jar_names = {ck.name for ck in verifier._client.cookies.jar}
        assert "BDCLND" not in jar_names
        assert "BAIDUID" in jar_names
    finally:
        await verifier.__aexit__()


async def test_baidu_share_list_fail_closed_on_rejection_network_error_and_missing_list(tmp_path):
    """回归：share/list 返回 -9/118 拒绝、网络失败或 errno=0 缺少 list 时，回退 shorturlinfo=-9 绝不能把链接升级为 ALIVE。"""
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/share/verify" in url:
            su = request.url.params.get("surl", "")
            return httpx.Response(200, json={"errno": 0, "randsk": f"sk_{su}"})
        if "/share/list" in url:
            su = request.url.params.get("shorturl", "")
            if "REJ9" in su:
                return httpx.Response(200, json={"errno": -9, "show_msg": "提取码错误"})
            if "REJ118" in su:
                return httpx.Response(200, json={"errno": 118, "show_msg": "无权限查看"})
            if "NETERR" in su:
                return httpx.Response(503, text="service unavailable")
            if "NOLIST" in su:
                return httpx.Response(200, json={"errno": 0, "title": "缺列表"})
            if "DEADFB" in su:
                return httpx.Response(503, text="service unavailable")
        if "/api/shorturlinfo" in url:
            su = request.url.params.get("shorturl", "")
            if "DEADFB" in su:
                return httpx.Response(200, json={"errno": -21, "show_msg": "已取消"})
            return httpx.Response(200, json={"errno": -9, "title": "加密资源"})
        return httpx.Response(200, json={"errno": 0})

    verifier = make_verifier(tmp_path, handler)

    def _res(tag: str):
        return build_resources(
            [RawHit(source="t", kind="t", url=f"https://pan.baidu.com/s/1BaiduFC{tag}", pwd="abcd")]
        )[0]

    try:
        for tag in ("REJ9", "REJ118", "NETERR", "NOLIST"):
            out = await verifier.verify(_res(tag))
            assert out.status is Status.UNKNOWN, f"{tag} unexpectedly returned {out}"
            assert out.pwd_verified is False, tag
        # share/list 网络失败但 shorturlinfo 明确返回 -21 取消时仍可准确判 DEAD
        out_dead = await verifier.verify(_res("DEADFB"))
        assert out_dead.status is Status.DEAD
    finally:
        await verifier.__aexit__()


async def test_baidu_no_randsk_public_shorturlinfo_does_not_claim_pwd_verified(tmp_path):
    """share/verify=0 无 randsk 且 shorturlinfo=0（公开免密分享）时，绝不能宣称 pwd_verified=True。"""
    seen: dict = {}
    verifier = make_verifier(tmp_path, record(seen, share_errno=0, short_errno=0))
    try:
        out = await verifier.verify(make_resource("zzzz"))
        assert out.status is Status.ALIVE
        assert out.pwd_verified is False
    finally:
        await verifier.__aexit__()
