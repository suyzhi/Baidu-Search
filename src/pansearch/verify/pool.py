"""统一验活调度池与失效链接剔除。"""

from __future__ import annotations

import asyncio

import httpx

from ..core.config import cfg_float, cfg_int, pan_errno_config, verify_cfg
from ..core.http import DEFAULT_UA, RateLimiter
from ..core.models import PanType, Resource, Status, VerifyResult
from .baidu import BaiduVerifier
from .base import ServiceVerifier
from .cache import VerifyCache
from .services import SERVICE_VERIFIERS

UA = DEFAULT_UA


class VerifierPool:
    """统一验活入口：按网盘类型分发到对应验活器，共享限速与缓存。

    * 百度 -> 复用 BaiduVerifier（自带客户端与 Cookie 预热）
    * 其它已支持网盘 -> 本池的共享客户端
    * 未支持网盘 -> unsupported（**注意 unsupported ≠ 有效**）
    """

    def __init__(self, cfg: dict | None = None, cache: VerifyCache | None = None):
        vcfg = cfg or verify_cfg()
        self.cfg = vcfg
        ttl = cfg_float(vcfg, "cache_ttl_hours", 6)
        self.cache = cache if cache is not None else VerifyCache(ttl_hours=ttl)
        self._owns_cache = cache is None
        self.timeout = cfg_float(vcfg, "timeout", 20)
        self.retries = max(0, cfg_int(vcfg, "retries", 2))
        # 并发数下限 1：Semaphore(0) 会让所有验活永久挂起
        self.sem = asyncio.Semaphore(max(1, cfg_int(vcfg, "concurrency", 8)))
        self.baidu = BaiduVerifier(cfg=vcfg, cache=self.cache)

        services_cfg = (pan_errno_config().get("services") or {})
        self.verifiers: list[ServiceVerifier] = []
        for cls in SERVICE_VERIFIERS:
            merged = dict(services_cfg.get(cls.name) or {})
            override = (vcfg.get("services") or {}).get(cls.name) or {}
            merged.update(override)
            verifier = cls(merged)
            if verifier.enabled:
                self.verifiers.append(verifier)
        self.limiters = {v.name: RateLimiter(v.qps) for v in self.verifiers}
        self._client: httpx.AsyncClient | None = None
        self._early: dict[tuple[str, str | None], asyncio.Task] = {}
        self._early_used = 0
        self.stats: dict = {
            "checked": 0, "cache_hit": 0, "alive": 0, "dead": 0, "error": 0,
            "need_pwd": 0, "wrong_pwd": 0, "unsupported": 0, "pruned": 0,
            "by_service": {},
        }

    # ---- 生命周期 ----
    async def __aenter__(self) -> VerifierPool:
        self._client = httpx.AsyncClient(
            timeout=self.timeout,
            follow_redirects=True,
            http2=True,
            headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"},
        )
        await self.baidu.__aenter__()
        return self

    async def __aexit__(self, *exc) -> None:
        await self._cancel_early()
        await self.baidu.__aexit__(*exc)
        if self._client is not None:
            await self._client.aclose()
            self._client = None
        if self._owns_cache:
            self.cache.close()

    # ---- 能力查询 ----
    def supports(self, pan_type: PanType) -> bool:
        if pan_type is PanType.BAIDU:
            return True
        return any(v.supports(pan_type) for v in self.verifiers)

    def _service_for(self, pan_type: PanType) -> ServiceVerifier | None:
        for v in self.verifiers:
            if v.supports(pan_type):
                return v
        return None

    def _bump(self, service: str, status: Status) -> None:
        """只统计**按网盘**的分布；全局计数由 _tally 负责，避免重复计数。"""
        bucket = self.stats["by_service"].setdefault(
            service, {"checked": 0, "alive": 0, "dead": 0, "other": 0}
        )
        bucket["checked"] += 1
        if status.alive:
            bucket["alive"] += 1
        elif status in (Status.DEAD, Status.NOT_FOUND):
            bucket["dead"] += 1
        else:
            bucket["other"] += 1

    def _tally(self, status: Status, *, cached: bool = False) -> None:
        if cached:
            self.stats["cache_hit"] += 1
        else:
            self.stats["checked"] += 1
        if status.alive:
            self.stats["alive"] += 1
        if status is Status.NEED_PWD:
            self.stats["need_pwd"] += 1
        if status is Status.WRONG_PWD:
            self.stats["wrong_pwd"] += 1
        if status in (Status.DEAD, Status.NOT_FOUND):
            self.stats["dead"] += 1
        if status in (Status.UNKNOWN, Status.UNSUPPORTED):
            self.stats["error"] += 1

    @staticmethod
    def _was_cached(result: VerifyResult) -> bool:
        return bool(result.method and result.method.startswith("cache"))

    def _mark_dead(self, res: Resource, result: VerifyResult) -> None:
        """联网确认失效的分享进永久死链表，之后检索直接跳过（见 cache.dead_links）。"""
        mark = getattr(self.cache, "mark_dead", None)
        if mark is not None and result.status in (Status.DEAD, Status.NOT_FOUND):
            mark(res.key, result)

    # ---- 单个资源 ----
    def cached_result(self, res: Resource) -> VerifyResult | None:
        key = res.surl if res.pan_type is PanType.BAIDU else res.key
        return self.cache.get(key, res.pwd) if key else None

    def _apply_cached(self, res: Resource, result: VerifyResult) -> None:
        res.verify = result
        if result.title_hint and not res.title:
            res.title = result.title_hint
        self._tally(result.status, cached=True)
        self._bump(res.pan_type.value, result.status)

    async def verify(self, res: Resource, *, use_cache: bool = True) -> VerifyResult:
        if res.pan_type is PanType.DIRECT:
            # API 直链（arXiv / Crossref / OpenAlex / MangaDex 等）是接口**直接返回**的，
            # 本身就代表资源存在，没有什么可"验活"的。
            # 若按"不支持验活"处理，它们会被排到所有网盘链接后面 ——
            # 实测学术查询里 12 条直链全沉在 200 条之后。
            result = VerifyResult(status=Status.ALIVE, method="api", note="API 直链，无需验活")
            res.verify = result
            self._tally(result.status)
            self._bump("api", result.status)
            return result

        if res.pan_type is PanType.BAIDU:
            result = await self.baidu.verify(res, use_cache=use_cache)
            cached = self._was_cached(result)
            if not cached:
                self._mark_dead(res, result)
            self._tally(result.status, cached=cached)
            self._bump("baidu", result.status)
            return result

        service = self._service_for(res.pan_type)
        if service is None:
            res.verify = VerifyResult(
                status=Status.UNSUPPORTED,
                note=f"{res.pan_type.label} 暂不支持验活",
            )
            self.stats["unsupported"] += 1
            return res.verify

        if use_cache:
            hit = self.cache.get(res.key, res.pwd)
            if hit is not None:
                self._apply_cached(res, hit)
                return hit

        assert self._client is not None, "VerifierPool 必须在 async with 中使用"
        result = VerifyResult(status=Status.UNKNOWN, method=service.name)
        for attempt in range(self.retries + 1):
            await self.limiters[service.name].acquire()
            try:
                async with self.sem:
                    result = await service.check(res, self._client)
                break
            except httpx.HTTPError as exc:
                result = VerifyResult(
                    status=Status.UNKNOWN, method=service.name, note=str(exc)[:80]
                )
                if attempt < self.retries:
                    await asyncio.sleep(0.6 * (attempt + 1))

        if result.status is not Status.UNKNOWN:
            self.cache.put(res.key, result, res.pwd)
            self._mark_dead(res, result)
        # 验活接口顺带给的真实资源名，用来补全空标题（不覆盖已有的更好标题）
        if result.title_hint and not res.title:
            res.title = result.title_hint
        res.verify = result
        self._tally(result.status)
        self._bump(service.name, result.status)
        return result

    # ---- 边抓边验 ----
    # 原来验活要等**所有**数据源抓完才开始：TG 本地结果 0.02 s 就到了，却要陪 PanSou
    # 等满 30 s，再额外花 8 s 验活。prefetch 在结果到达时就把高相关的链接送去验活，
    # 结果按 (资源键, 提取码) 记下；verify_all 收尾时直接取用，并计入同一个预算。
    @staticmethod
    def _early_key(res: Resource) -> tuple[str, str | None]:
        return res.key, res.pwd

    def prefetch(self, resources: list[Resource], *, limit: int = 0) -> int:
        """为（已按相关性排好的）资源提前发起联网验活，返回新发起的数量。

        limit>0 时整个搜索里提前验活的总数不超过 limit，剩余预算留给慢源的结果。
        """
        started = 0
        for res in resources:
            if limit > 0 and self._early_used >= limit:
                break
            key = self._early_key(res)
            if key in self._early or not self.supports(res.pan_type):
                continue
            if self.cached_result(res) is not None:
                continue
            self._early_used += 1
            # 在副本上验：各帧/收尾的 Resource 是重新构建的对象，结果按键回填
            self._early[key] = asyncio.create_task(self.verify(res.model_copy(), use_cache=False))
            started += 1
        return started

    def peek(self, res: Resource) -> VerifyResult | None:
        """已完成的提前验活结果（没有或未完成返回 None），供流式预览使用。"""
        task = self._early.get(self._early_key(res))
        if task is None or not task.done() or task.cancelled() or task.exception():
            return None
        return task.result()

    def _apply_early(self, res: Resource, result: VerifyResult) -> None:
        # 统计已在副本验活时计过，这里只回填
        res.verify = result
        if result.title_hint and not res.title:
            res.title = result.title_hint

    async def _cancel_early(self) -> None:
        for task in self._early.values():
            if not task.done():
                task.cancel()
        if self._early:
            await asyncio.gather(*self._early.values(), return_exceptions=True)

    # ---- 批量 ----
    async def verify_all(self, resources: list[Resource], *, budget: int = 0) -> None:
        """预算只计未缓存的联网校验；先恢复全部缓存，再处理按相关性排好的候选。

        prefetch 已发起的验活计入预算；还没完成的和新发起的共用同一个 deadline。
        """
        pending: list[Resource] = []
        awaiting: list[tuple[Resource, asyncio.Task]] = []
        for res in resources:
            if not self.supports(res.pan_type):
                await self.verify(res)  # API 直链与不支持验活的类型无需网络。
                continue
            early = self._early.get(self._early_key(res))
            if early is not None:
                awaiting.append((res, early))
                continue
            cached = self.cached_result(res)
            if cached is not None:
                self._apply_cached(res, cached)
            else:
                pending.append(res)
        self.stats["budget_skipped"] = 0
        self.stats["timeout_skipped"] = 0
        self.stats["early"] = self._early_used
        if budget > 0:
            room = max(0, budget - self._early_used)
            skipped, pending = pending[room:], pending[:room]
            self.stats["budget_skipped"] = len(skipped)
            for res in skipped:
                res.verify = VerifyResult(
                    status=Status.UNCHECKED,
                    note=f"超出验活预算（最多新增 {budget} 次联网校验）",
                )
        deadline = float(self.cfg.get("deadline", 8.0)) if budget > 0 else 0
        waiting = [task for _, task in awaiting if not task.done()]
        jobs = asyncio.gather(
            *(self.verify(r, use_cache=False) for r in pending),
            *waiting,
            return_exceptions=True,
        )
        timed_out = False
        try:
            if deadline > 0:
                await asyncio.wait_for(jobs, timeout=deadline)
            else:
                await jobs
        except asyncio.TimeoutError:
            timed_out = True
        for res, task in awaiting:
            if task.done() and not task.cancelled() and not task.exception():
                self._apply_early(res, task.result())
        if timed_out:
            for res in [*pending, *(r for r, _ in awaiting)]:
                if res.verify is not None:
                    continue
                self.stats["timeout_skipped"] += 1
                res.verify = VerifyResult(
                    status=Status.UNCHECKED,
                    note=f"验活等待超过 {deadline:g} 秒，保留结果供后续校验",
                )
        for res in resources:
            if res.verify is None:
                res.verify = VerifyResult(
                    status=Status.UNKNOWN,
                    method="error",
                    note="校验异常，未取得结果",
                )


def prune(
    resources: list[Resource],
    *,
    strict: bool = False,
    keep_unsupported: bool = True,
) -> tuple[list[Resource], int]:
    """剔除失效链接。

    strict=False（默认）：保留 存活/需码/码错 + 未校验(不支持的网盘)
    strict=True：只保留 存活/需码 —— 码错的、未知的、不支持验活的一律剔除
    """
    kept: list[Resource] = []
    for res in resources:
        st = res.status
        if st in (Status.ALIVE, Status.NEED_PWD):
            kept.append(res)
        elif st is Status.WRONG_PWD:
            if not strict:
                kept.append(res)
        elif st in (Status.UNSUPPORTED, Status.UNCHECKED, Status.UNKNOWN):
            if keep_unsupported and not strict:
                kept.append(res)
    return kept, len(resources) - len(kept)


__all__ = ["UA", "VerifierPool", "prune"]
