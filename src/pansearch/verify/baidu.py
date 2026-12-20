"""百度网盘分享链接验活。

核心（实测校准于 2026-12-19）：
  * surl 形态相反：
      - shorturlinfo 用【完整 token（带开头 1）】：-9=存活需码 / 0=存活免码 / -21=已取消 / -3=已删除 / 140=不存在
      - share/verify 与 share/list 必须用【去掉开头 1】
  * 关键防假阳：share/verify 对「已取消分享（-21）」也会返回 errno=0 和 randsk！
    因此拿到 randsk 后必须紧接着用 BDCLND 调 /share/list（失败时回退 shorturlinfo）
    二次确认分享未取消、未删除、未过期且文件列表非空，同时拿回真实文件名与大小。
  * 并发隔离：BDCLND 只以单次请求 Cookie 传给 /share/list，不在共享 client cookie jar 中串味。
  * 自适应 -62 旁路：share/verify 连续返回 -62 达阈值后，冷却期内直走 shorturlinfo，
    冷却到期放行 1 条探测，若恢复则自动退出旁路。

全部免登录、无验证码。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable

import httpx

from ..core.config import cfg_float, cfg_int, errno_default, errno_map, verify_cfg
from ..core.http import DEFAULT_UA, RateLimiter, default_ssl_context
from ..core.models import PanType, Resource, Status, VerifyResult
from ..parsing.normalize import strip_leading_one
from .base import format_size_bytes, observe_http_response
from .cache import VerifyCache

UA = DEFAULT_UA
PAN_ORIGIN = "https://pan.baidu.com"
_NON_CACHEABLE = (Status.UNKNOWN, Status.UNCHECKED, Status.UNSUPPORTED)
_DEAD_MSG_MARKERS: tuple[str, ...] = (
    "已被取消",
    "被取消",
    "已取消",
    "已经被删除",
    "已被删除",
    "被删除",
    "已删除",
    "已过期",
    "已失效",
    "违规",
    "侵权",
    "禁止访问",
)
_NOT_FOUND_MSG_MARKERS: tuple[str, ...] = (
    "不存在",
    "链接出错",
    "链接无效",
)


def _infer_status_from_msg(show_msg: str | None) -> Status | None:
    if not show_msg:
        return None
    for marker in _DEAD_MSG_MARKERS:
        if marker in show_msg:
            return Status.DEAD
    for marker in _NOT_FOUND_MSG_MARKERS:
        if marker in show_msg:
            return Status.NOT_FOUND
    return None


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
            verify=default_ssl_context(),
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

    def _clear_bdclnd_cookie(self) -> None:
        """清理共享客户端上的 BDCLND，避免并发任务间 randsk 串味。"""
        if self._client is None:
            return
        try:
            self._client.cookies.delete("BDCLND")
        except Exception:  # noqa: BLE001
            pass

    def _cookie_header(self, extra: dict[str, str] | None = None) -> str | None:
        """构造单次请求 Cookie 头：复用 BAIDUID 等基础 Cookie，绝不带入脏 BDCLND。"""
        if self._client is None:
            return None
        pairs: dict[str, str] = {}
        try:
            for k, v in self._client.cookies.items():
                if k != "BDCLND":
                    pairs[k] = v
        except Exception:  # noqa: BLE001
            pass
        if extra:
            pairs.update(extra)
        if not pairs:
            return None
        return "; ".join(f"{k}={v}" for k, v in pairs.items())

    @staticmethod
    def _status_from(value: str) -> Status:
        try:
            return Status(value)
        except ValueError:
            return Status.UNKNOWN

    def _map_su_status(self, errno: object, show_msg: str | None = None) -> Status:
        status = self._status_from(str(self.su_map.get(errno, self.default)))
        if status is Status.UNKNOWN and errno not in (None, 0):
            inferred = _infer_status_from_msg(show_msg)
            if inferred is not None:
                return inferred
        return status

    async def _request(self, method: str, url: str, **kw) -> httpx.Response | None:
        assert self._client is not None
        last: Exception | None = None
        for attempt in range(self.retries + 1):
            await self.limiter.acquire()
            try:
                resp = await self._client.request(method, url, **kw)
                observe_http_response(resp, self.limiter)
                self._clear_bdclnd_cookie()
                return resp
            except httpx.HTTPError as exc:  # 网络抖动 → 退避重试
                last = exc
                if attempt < self.retries:
                    await asyncio.sleep(0.6 * (attempt + 1))
        if last is not None:
            return None
        return None

    async def _share_verify(self, bare: str, pwd: str) -> tuple[int | None, str | None, str | None]:
        ts = int(time.time() * 1000)
        url = (
            f"{PAN_ORIGIN}/share/verify?surl={bare}&t={ts}"
            "&channel=chunlei&web=1&app_id=250528&clienttype=0"
        )
        headers = {
            "Referer": f"{PAN_ORIGIN}/share/init?surl={bare}",
            "Origin": PAN_ORIGIN,
            "Content-Type": "application/x-www-form-urlencoded",
        }
        cookie_hdr = self._cookie_header()
        if cookie_hdr:
            headers["Cookie"] = cookie_hdr
        resp = await self._request(
            "POST",
            url,
            data={"pwd": pwd, "vcode": "", "vcode_str": ""},
            headers=headers,
        )
        if resp is None or resp.status_code != 200:
            return None, f"http={getattr(resp, 'status_code', 'err')}", None
        try:
            payload = resp.json()
        except ValueError:
            return None, "非 JSON 响应", None
        if not isinstance(payload, dict):
            return None, "非 JSON 响应", None
        raw_randsk = payload.get("randsk")
        randsk = str(raw_randsk).strip() if isinstance(raw_randsk, str) and raw_randsk.strip() else None
        return payload.get("errno"), None, randsk

    async def _shorturlinfo(
        self, full_surl: str
    ) -> tuple[int | None, str | None, str | None, str | None, bool]:
        # shorturlinfo 必须传带开头 '1' 的完整 token（去掉 '1' 恒返回 errno=2 假阳）
        req_surl = full_surl if full_surl.startswith("1") else f"1{full_surl}"
        ts = int(time.time() * 1000)
        url = (
            f"{PAN_ORIGIN}/api/shorturlinfo?shorturl={req_surl}&web=1"
            f"&app_id=250528&channel=chunlei&clienttype=0&t={ts}"
        )
        headers = {"Referer": PAN_ORIGIN + "/"}
        cookie_hdr = self._cookie_header()
        if cookie_hdr:
            headers["Cookie"] = cookie_hdr
        resp = await self._request("GET", url, headers=headers)
        if resp is None or resp.status_code != 200:
            return None, f"http={getattr(resp, 'status_code', 'err')}", None, None, False
        try:
            payload = resp.json()
        except ValueError:
            return None, "非 JSON 响应", None, None, False
        if not isinstance(payload, dict):
            return None, "非 JSON 响应", None, None, False
        raw_title = payload.get("title")
        title_hint = (
            str(raw_title).strip() or None
            if isinstance(raw_title, str) and raw_title.strip()
            else None
        )
        raw_msg = payload.get("show_msg")
        show_msg = str(raw_msg).strip()[:60] if isinstance(raw_msg, str) and raw_msg.strip() else None
        items = payload.get("list")
        is_empty_list = isinstance(items, list) and len(items) == 0
        return payload.get("errno"), None, title_hint, show_msg, is_empty_list

    async def _share_list(
        self, bare: str, randsk: str
    ) -> tuple[int | None, str | None, str | None, str | None, str | None, bool, bool]:
        """携带 randsk 校验分享文件列表，彻底剔除「share/verify=0 但已取消(-21)/已删除(-3)/空目录」假阳。

        返回 (errno, err, title_hint, size_hint, show_msg, is_empty_list, list_missing)。
        """
        url = (
            f"{PAN_ORIGIN}/share/list?shorturl={bare}&root=1&web=1"
            "&app_id=250528&channel=chunlei&clienttype=0&page=1&num=5"
        )
        headers = {"Referer": f"{PAN_ORIGIN}/s/1{bare}"}
        cookie_hdr = self._cookie_header({"BDCLND": randsk})
        if cookie_hdr:
            headers["Cookie"] = cookie_hdr
        resp = await self._request("GET", url, headers=headers)
        if resp is None or resp.status_code != 200:
            return None, f"http={getattr(resp, 'status_code', 'err')}", None, None, None, False, True
        try:
            payload = resp.json()
        except ValueError:
            return None, "非 JSON 响应", None, None, None, False, True
        if not isinstance(payload, dict):
            return None, "非 JSON 响应", None, None, None, False, True
        raw_msg = payload.get("show_msg")
        show_msg = str(raw_msg).strip()[:60] if isinstance(raw_msg, str) and raw_msg.strip() else None
        items = payload.get("list")
        list_missing = not isinstance(items, list)
        is_empty_list = isinstance(items, list) and len(items) == 0
        title_hint: str | None = None
        size_hint: str | None = None
        if isinstance(items, list) and items and isinstance(items[0], dict):
            fn = items[0].get("server_filename")
            if isinstance(fn, str) and fn.strip():
                title_hint = fn.strip()
            if len(items) == 1 and str(items[0].get("isdir") or "0") == "0":
                size_hint = format_size_bytes(items[0].get("size"))
        if not title_hint:
            raw_title = payload.get("title")
            if isinstance(raw_title, str) and raw_title.strip():
                title_hint = raw_title.strip().rsplit("/", 1)[-1].strip() or raw_title.strip()
        return payload.get("errno"), None, title_hint, size_hint, show_msg, is_empty_list, list_missing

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
                    alt_errno, alt_err, title_hint, su_msg, su_empty = await self._shorturlinfo(res.surl)
                    if alt_errno is None:
                        result = VerifyResult(
                            status=Status.UNKNOWN,
                            method="shorturlinfo",
                            note=alt_err,
                        )
                    else:
                        alt = self._map_su_status(alt_errno, su_msg)
                        if alt is Status.ALIVE and su_empty:
                            alt = Status.DEAD
                            note = "分享目录为空或文件已被删除"
                        elif alt in (Status.ALIVE, Status.NEED_PWD):
                            note = "链接存活，但提取码未经验证（share/verify -62 旁路直查 shorturlinfo）"
                        else:
                            note = su_msg or f"链接不可用（shorturlinfo {alt_errno}）"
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
                        errno, err, randsk = await self._share_verify(bare, res.pwd)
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
                        note: str | None = None
                        title_hint: str | None = None
                        size_hint: str | None = None
                        out_errno: int | None = errno if isinstance(errno, int) else None
                        pwd_ok = False

                        if status is Status.ALIVE and errno == 0:
                            # ⚠️ 关键二次确认：share/verify 对已取消(-21)分享也会返回 0 + randsk！
                            if randsk:
                                l_errno, l_err, l_title, l_size, l_msg, l_empty, l_missing = await self._share_list(bare, randsk)
                                if l_errno == 0:
                                    if l_missing:
                                        status = Status.UNKNOWN
                                        pwd_ok = False
                                        note = "share/list 缺少文件列表，无法确认可用"
                                    elif l_empty:
                                        status = Status.DEAD
                                        note = "分享目录为空或文件已被删除"
                                    else:
                                        status = Status.ALIVE
                                        pwd_ok = True
                                        title_hint = l_title
                                        size_hint = l_size
                                elif l_errno is not None:
                                    l_status = self._map_su_status(l_errno, l_msg)
                                    if l_status in (Status.DEAD, Status.NOT_FOUND):
                                        status = l_status
                                        out_errno = l_errno if isinstance(l_errno, int) else out_errno
                                        note = l_msg or f"分享不可用（share/list {l_errno}）"
                                    else:
                                        # share/list 返回拒绝/权限错误（如 -9 / 118）或未映射码：
                                        # 仅借 shorturlinfo 拦截死链/不存在，绝不能将 shorturlinfo=-9 提升为 ALIVE+pwd_ok=True！
                                        alt_errno, _, su_title, su_msg, su_empty = await self._shorturlinfo(res.surl)
                                        alt = self._map_su_status(alt_errno, su_msg)
                                        if alt in (Status.DEAD, Status.NOT_FOUND):
                                            status = alt
                                            out_errno = alt_errno if isinstance(alt_errno, int) else out_errno
                                            note = su_msg or f"分享不可用（shorturlinfo {alt_errno}）"
                                        elif alt is Status.ALIVE and su_empty:
                                            status = Status.DEAD
                                            note = "分享目录为空或文件已被删除"
                                        else:
                                            status = Status.UNKNOWN
                                            pwd_ok = False
                                            out_errno = l_errno if isinstance(l_errno, int) else out_errno
                                            title_hint = su_title
                                            note = l_msg or f"share/list 返回 {l_errno}，无法确认分享内容可用"
                                else:
                                    # share/list 网络/非 JSON 异常：同样仅借 shorturlinfo 拦截死链，fail-closed 不盲判 ALIVE
                                    alt_errno, _, su_title, su_msg, su_empty = await self._shorturlinfo(res.surl)
                                    alt = self._map_su_status(alt_errno, su_msg)
                                    if alt in (Status.DEAD, Status.NOT_FOUND):
                                        status = alt
                                        out_errno = alt_errno if isinstance(alt_errno, int) else out_errno
                                        note = su_msg or f"分享不可用（shorturlinfo {alt_errno}）"
                                    elif alt is Status.ALIVE and su_empty:
                                        status = Status.DEAD
                                        note = "分享目录为空或文件已被删除"
                                    else:
                                        status = Status.UNKNOWN
                                        pwd_ok = False
                                        title_hint = su_title
                                        note = f"share/list 校验异常 ({l_err or 'err'})，无法确认分享状态"
                            else:
                                # 无 randsk（极少数异常或精简响应）：仍查 shorturlinfo 拦截已取消/已删除
                                alt_errno, _, su_title, su_msg, su_empty = await self._shorturlinfo(res.surl)
                                alt = self._map_su_status(alt_errno, su_msg)
                                if alt in (Status.DEAD, Status.NOT_FOUND):
                                    status = alt
                                    out_errno = alt_errno if isinstance(alt_errno, int) else out_errno
                                    note = su_msg or f"分享不可用（shorturlinfo {alt_errno}）"
                                elif alt is Status.ALIVE and su_empty:
                                    status = Status.DEAD
                                    note = "分享目录为空或文件已被删除"
                                elif alt in (Status.ALIVE, Status.NEED_PWD):
                                    status = Status.ALIVE
                                    # 仅当 shorturlinfo=-9（明确需提取码）时才宣称码已验证；公开分享(alt=ALIVE)不假报 pwd_ok
                                    pwd_ok = alt is Status.NEED_PWD
                                    title_hint = su_title
                                else:
                                    status = Status.UNKNOWN
                                    note = su_msg or "无法确认分享状态"
                        elif status is Status.WRONG_PWD:
                            # 码不对 ≠ 链接失效：用 shorturlinfo 查链接本身是否还在。
                            alt_errno, _, su_title, su_msg, su_empty = await self._shorturlinfo(res.surl)
                            alt = self._map_su_status(alt_errno, su_msg)
                            if alt is Status.ALIVE and su_empty:
                                status = Status.DEAD
                                note = "分享目录为空或文件已被删除"
                            elif alt in (Status.ALIVE, Status.NEED_PWD):
                                note = "链接存活，但提取码不正确"
                                title_hint = su_title
                            else:
                                status = alt
                                note = su_msg or "提取码错误且链接不可用"
                        elif status is Status.UNKNOWN:
                            # 回退到 shorturlinfo 判定链接生死
                            alt_errno, _, su_title, su_msg, su_empty = await self._shorturlinfo(res.surl)
                            alt = self._map_su_status(alt_errno, su_msg)
                            if alt is Status.ALIVE and su_empty:
                                status = Status.DEAD
                                note = "分享目录为空或文件已被删除"
                            elif alt in (Status.ALIVE, Status.NEED_PWD):
                                status = alt
                                title_hint = su_title
                                note = f"链接存活，但提取码未经验证（share/verify 返回 {errno}）"
                            else:
                                status = alt
                                note = su_msg or (
                                    f"链接不可用（share/verify {errno}，"
                                    f"shorturlinfo {alt_errno}）"
                                )
                        result = VerifyResult(
                            status=status,
                            errno=out_errno,
                            method="share_verify",
                            note=note,
                            title_hint=title_hint,
                            size_hint=size_hint,
                            pwd_verified=pwd_ok,
                        )
            else:
                # shorturlinfo 必须用「完整 token（带开头 1）」，否则恒返回 2（假阳性）
                errno, err, title_hint, show_msg, is_empty_list = await self._shorturlinfo(res.surl)
                if errno is None:
                    result = VerifyResult(status=Status.UNKNOWN, method="shorturlinfo", note=err)
                else:
                    status = self._map_su_status(errno, show_msg)
                    note = None
                    if status is Status.ALIVE and is_empty_list:
                        status = Status.DEAD
                        note = "分享目录为空或文件已被删除"
                    elif status in (Status.DEAD, Status.NOT_FOUND) and show_msg:
                        note = show_msg
                    result = VerifyResult(
                        status=status,
                        errno=errno if isinstance(errno, int) else None,
                        method="shorturlinfo",
                        note=note,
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
