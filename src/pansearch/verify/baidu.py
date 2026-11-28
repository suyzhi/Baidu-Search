"""百度网盘分享链接验活。

核心（实测校准于 2026-09-12）：
  * surl 参数必须去掉开头那个 '1'，否则恒返回 105。
  * 有提取码 → POST /share/verify（权威）：0=码正确 / -12=码错 / 105=不存在
  * 无提取码 → GET /api/shorturlinfo：2=需提取码 / 0=无需码 / 140=不存在 / -3=失效
  * 自适应 -62 旁路：share/verify 连续返回 -62 达阈值后，在冷却期内直接走 shorturlinfo，
    冷却到期放行 1 条探测，若接口恢复自动退出旁路。

全部免登录、无验证码。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable

import httpx

from ..core.config import cfg_float, cfg_int, errno_default, errno_map, verify_cfg
from ..core.http import DEFAULT_UA, RateLimiter
from ..core.models import PanType, Resource, Status, VerifyResult
from ..parsing.normalize import strip_leading_one
from .base import observe_http_response
from .cache import VerifyCache

UA = DEFAULT_UA
PAN_ORIGIN = "https://pan.baidu.com"
_NON_CACHEABLE = (Status.UNKNOWN, Status.UNCHECKED, Status.UNSUPPORTED)


class BaiduVerifier:
    def __init__(
        self,
        cfg: dict | None = None,
        cache: VerifyCache | None = None,
        *,
        bypass_threshold: int | None = None,
        bypass_cooldown: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.cfg = cfg or verify_cfg()
        self.sv_map = errno_map("share_verify")
        self.su_map = errno_map("shorturlinfo")
        self.default = errno_default()
        # 数值配置统一走 cfg_float/cfg_int：0 是合法值（retries: 0 = 关掉重试），
        # 不能被 "or 默认值" 吃掉。
        self.timeout = cfg_float(self.cfg, "timeout", 20)
        self.retries = max(0, cfg_int(self.cfg, "retries", 2))
        self._owns_cache = cache is None
        self.cache = cache if cache is not None else VerifyCache(
            ttl_hours=cfg_float(self.cfg, "cache_ttl_hours", 6)
        )
        self.limiter = RateLimiter(cfg_float(self.cfg, "rate_limit_qps", 3.0))
        # 并发数下限 1：Semaphore(0) 会让所有验活永久挂起
        self.sem = asyncio.Semaphore(max(1, cfg_int(self.cfg, "concurrency", 4)))
        self._client: httpx.AsyncClient | None = None
        self._warmed = False
        self._warmup_lock = asyncio.Lock()

        # 自适应 share/verify -62 旁路（进程内状态，0 = 关闭旁路）
        if bypass_threshold is not None:
            self.bypass_threshold = max(0, int(bypass_threshold))
        elif "share_verify_bypass_threshold" in self.cfg:
            self.bypass_threshold = max(0, cfg_int(self.cfg, "share_verify_bypass_threshold", 3))
        else:
            self.bypass_threshold = max(0, cfg_int(self.cfg, "bypass_threshold", 3))

        if bypass_cooldown is not None:
            self.bypass_cooldown = max(0.0, float(bypass_cooldown))
        elif "share_verify_bypass_cooldown" in self.cfg:
            self.bypass_cooldown = max(0.0, cfg_float(self.cfg, "share_verify_bypass_cooldown", 1800.0))
        else:
            self.bypass_cooldown = max(0.0, cfg_float(self.cfg, "bypass_cooldown", 1800.0))

        self._clock = clock
        self._sv_neg62_streak = 0
        self._sv_bypass_until = 0.0
        self._sv_probe_in_flight = False
        self.stats = {"checked": 0, "cache_hit": 0, "alive": 0, "dead": 0, "error": 0}

    @property
    def share_verify_bypassed(self) -> bool:
        """当前是否处于 share/verify -62 冷却旁路窗口内。"""
        return self._sv_bypass_until > 0.0 and self._clock() < self._sv_bypass_until

    def _should_skip_share_verify(self) -> tuple[bool, bool]:
        """返回 (是否跳过 share_verify, 是否为冷却到期后的单条探测请求)。"""
        if self.bypass_threshold <= 0 or self.bypass_cooldown <= 0:
            return False, False
        if self._sv_bypass_until <= 0.0:
            return False, False
        if self._clock() < self._sv_bypass_until:
            return True, False
        # 冷却到期：仅放行 1 条探测请求，若在途则其余并发请求继续直走 shorturlinfo
        if self._sv_probe_in_flight:
            return True, False
        self._sv_probe_in_flight = True
        return False, True

    async def __aenter__(self) -> BaiduVerifier:
        self._client = httpx.AsyncClient(
            timeout=self.timeout,
            follow_redirects=True,
            http2=True,
            headers={
                "User-Agent": UA,
                "Accept-Language": "zh-CN,zh;q=0.9",
                "Referer": PAN_ORIGIN + "/",
            },
        )
        return self

    async def __aexit__(self, *exc) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
        if self._owns_cache:
            self.cache.close()

    async def _warmup(self) -> None:
        """取一次 BAIDUID 等 Cookie，share/verify 依赖它。"""
        if self._warmed or self._client is None:
            return
        async with self._warmup_lock:
            if self._warmed:
                return
            try:
                await self._client.get(PAN_ORIGIN + "/")
            except httpx.HTTPError:
                pass
            self._warmed = True

    @staticmethod
    def _status_from(value: str) -> Status:
        try:
            return Status(value)
        except ValueError:
            return Status.UNKNOWN

    async def _request(self, method: str, url: str, **kw) -> httpx.Response | None:
        assert self._client is not None
        last: Exception | None = None
        for attempt in range(self.retries + 1):
            await self.limiter.acquire()
            try:
                resp = await self._client.request(method, url, **kw)
                observe_http_response(resp, self.limiter)
                return resp
            except httpx.HTTPError as exc:  # 网络抖动 → 退避重试
                last = exc
                if attempt < self.retries:
                    await asyncio.sleep(0.6 * (attempt + 1))
        if last is not None:
            return None
        return None

    async def _share_verify(self, bare: str, pwd: str) -> tuple[int | None, str | None]:
        ts = int(time.time() * 1000)
        url = (
            f"{PAN_ORIGIN}/share/verify?surl={bare}&t={ts}"
            "&channel=chunlei&web=1&app_id=250528&clienttype=0"
        )
        resp = await self._request(
            "POST",
            url,
            data={"pwd": pwd, "vcode": "", "vcode_str": ""},
            headers={
                "Referer": f"{PAN_ORIGIN}/share/init?surl={bare}",
                "Origin": PAN_ORIGIN,
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        if resp is None or resp.status_code != 200:
            return None, f"http={getattr(resp, 'status_code', 'err')}"
        try:
            payload = resp.json()
        except ValueError:
            return None, "非 JSON 响应"
        if not isinstance(payload, dict):
            return None, "非 JSON 响应"
        return payload.get("errno"), None

    async def _shorturlinfo(self, bare: str) -> tuple[int | None, str | None, str | None]:
        ts = int(time.time() * 1000)
        url = (
            f"{PAN_ORIGIN}/api/shorturlinfo?shorturl={bare}&web=1"
            f"&app_id=250528&channel=chunlei&clienttype=0&t={ts}"
        )
        resp = await self._request("GET", url)
        if resp is None or resp.status_code != 200:
            return None, f"http={getattr(resp, 'status_code', 'err')}", None
        try:
            payload = resp.json()
        except ValueError:
            return None, "非 JSON 响应", None
        if not isinstance(payload, dict):
            return None, "非 JSON 响应", None
        raw_title = payload.get("title")
        title_hint = (
            str(raw_title).strip() or None
            if isinstance(raw_title, str) and raw_title.strip()
            else None
        )
        return payload.get("errno"), None, title_hint

    async def verify(self, res: Resource, *, use_cache: bool = True) -> VerifyResult:
        """对一个 Resource 验活；非百度资源标记 unsupported。"""
        if res.pan_type is not PanType.BAIDU or not res.surl:
            return VerifyResult(status=Status.UNSUPPORTED, note="仅校验百度网盘")

        if use_cache:
            hit = self.cache.get(res.surl, res.pwd)
            if hit is not None:
                self.stats["cache_hit"] += 1
                if hit.status.alive:
                    self.stats["alive"] += 1
                elif hit.status in (Status.DEAD, Status.NOT_FOUND):
                    self.stats["dead"] += 1
                res.verify = hit          # 必须写回，否则会被当成"未校验"
                return hit

        async with self.sem:
            await self._warmup()

            if res.pwd:
                skip_sv, is_probe = self._should_skip_share_verify()
                if skip_sv:
                    # 连续 -62 冷却中：直接走 shorturlinfo 省去一半请求（不宣称码已验证）
                    alt_errno, alt_err, title_hint = await self._shorturlinfo(res.surl)
                    if alt_errno is None:
                        result = VerifyResult(
                            status=Status.UNKNOWN,
                            method="shorturlinfo",
                            note=alt_err,
                        )
                    else:
                        alt = self._status_from(str(self.su_map.get(alt_errno, self.default)))
                        if alt in (Status.ALIVE, Status.NEED_PWD):
                            note = "链接存活，但提取码未经验证（share/verify -62 旁路直查 shorturlinfo）"
                        else:
                            note = f"链接不可用（shorturlinfo {alt_errno}）"
                        result = VerifyResult(
                            status=alt,
                            errno=alt_errno if isinstance(alt_errno, int) else None,
                            method="shorturlinfo",
                            note=note,
                            pwd_verified=False,
                            title_hint=title_hint if alt.alive else None,
                        )
                else:
                    # share/verify 必须用「去掉开头 1」的 surl
                    bare = strip_leading_one(res.surl)
                    try:
                        errno, err = await self._share_verify(bare, res.pwd)
                    except BaseException:
                        if is_probe:
                            self._sv_probe_in_flight = False
                        raise

                    if errno == -62:
                        self._sv_neg62_streak += 1
                        if is_probe or (
                            self.bypass_threshold > 0
                            and self.bypass_cooldown > 0
                            and self._sv_neg62_streak >= self.bypass_threshold
                        ):
                            self._sv_bypass_until = self._clock() + self.bypass_cooldown
                        self._sv_probe_in_flight = False
                    elif errno is not None:
                        # 收到非 -62 正常业务码：自动退出旁路并清空计数
                        self._sv_neg62_streak = 0
                        self._sv_bypass_until = 0.0
                        self._sv_probe_in_flight = False
                    elif is_probe:
                        self._sv_probe_in_flight = False

                    if errno is None:
                        result = VerifyResult(status=Status.UNKNOWN, method="share_verify", note=err)
                    else:
                        status = self._status_from(str(self.sv_map.get(errno, self.default)))
                        note = None
                        title_hint: str | None = None
                        if status is Status.WRONG_PWD:
                            # 码不对 ≠ 链接失效：用 shorturlinfo 查链接本身是否还在。
                            # 状态保持 wrong_pwd（"码错"是我们已知的信息，不该丢掉）
                            alt_errno, _, su_title = await self._shorturlinfo(res.surl)
                            alt = self._status_from(str(self.su_map.get(alt_errno, self.default)))
                            if alt in (Status.ALIVE, Status.NEED_PWD):
                                note = "链接存活，但提取码不正确"
                                title_hint = su_title
                            else:
                                status = alt
                                note = "提取码错误且链接不可用"
                        elif status is Status.UNKNOWN:
                            # 接口返回了没见过的码 —— 实测 2026-09 起 share/verify 对**所有**
                            # 链接（含已验证存活的）恒返回 -62。这时回退到 shorturlinfo，
                            # 至少判定"链接还在不在"，而不是把百度结果一律标成"未知"。
                            alt_errno, _, su_title = await self._shorturlinfo(res.surl)
                            alt = self._status_from(str(self.su_map.get(alt_errno, self.default)))
                            if alt in (Status.ALIVE, Status.NEED_PWD):
                                status = alt
                                title_hint = su_title
                                note = f"链接存活，但提取码未经验证（share/verify 返回 {errno}）"
                            else:
                                status = alt
                                note = (
                                    f"链接不可用（share/verify {errno}，"
                                    f"shorturlinfo {alt_errno}）"
                                )
                        result = VerifyResult(
                            status=status,
                            errno=errno if isinstance(errno, int) else None,
                            method="share_verify",
                            note=note,
                            title_hint=title_hint,
                            # share/verify 返回 0 说明提取码确实被服务端校验通过
                            pwd_verified=status is Status.ALIVE and errno == 0,
                        )
            else:
                # shorturlinfo 必须用「完整 token（带开头 1）」，否则恒返回 2（假阳性）
                errno, err, title_hint = await self._shorturlinfo(res.surl)
                if errno is None:
                    result = VerifyResult(status=Status.UNKNOWN, method="shorturlinfo", note=err)
                else:
                    status = self._status_from(str(self.su_map.get(errno, self.default)))
                    result = VerifyResult(
                        status=status,
                        errno=errno if isinstance(errno, int) else None,
                        method="shorturlinfo",
                        title_hint=title_hint if status.alive else None,
                        pwd_verified=False,
                    )

        self.stats["checked"] += 1
        if result.status.alive:
            self.stats["alive"] += 1
        elif result.status in (Status.DEAD, Status.NOT_FOUND):
            self.stats["dead"] += 1
        else:
            self.stats["error"] += 1

        if result.status not in _NON_CACHEABLE:
            self.cache.put(res.surl, result, res.pwd)
        res.verify = result
        return result


async def verify_all(resources: list[Resource], verifier: BaiduVerifier) -> None:
    targets = [r for r in resources if r.pan_type is PanType.BAIDU and r.surl]
    target_ids = {id(r) for r in targets}
    for r in resources:
        if id(r) not in target_ids:
            r.verify = VerifyResult(status=Status.UNSUPPORTED, note="仅校验百度网盘")
    if not targets:
        return
    results = await asyncio.gather(
        *(verifier.verify(r) for r in targets), return_exceptions=True
    )
    # 兜底：任何未被写入结果的（异常等）标记为未知，避免静默漏校验
    for res, result in zip(targets, results):
        if isinstance(result, BaseException):
            res.verify = VerifyResult(
                status=Status.UNKNOWN, method="error", note=f"{type(result).__name__}: {result}"
            )
        elif res.verify is None:
            res.verify = result
