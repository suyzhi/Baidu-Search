"""统一验活调度池与失效链接剔除。"""

from __future__ import annotations

import asyncio

import httpx

from ..core.config import cfg_float, cfg_int, pan_errno_config, verify_cfg
from ..core.http import DEFAULT_UA, RateLimiter, default_ssl_context
from ..core.models import PanType, Resource, Status, VerifyResult
from .baidu import BaiduVerifier
from .base import HttpSignal, ServiceCircuit, ServiceVerifier, capture_http_signals
from .cache import VerifyCache
from .services import SERVICE_VERIFIERS

UA = DEFAULT_UA
_NON_CACHEABLE = (Status.UNKNOWN, Status.UNCHECKED, Status.UNSUPPORTED)


class VerifierPool:
    """统一验活入口：按网盘类型分发到对应验活器，共享限速、熔断与缓存。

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
        for v in self.verifiers:
            v.limiter = self.limiters[v.name]
        # O(1) 网盘类型 → 验活器映射，避免对每条资源线性扫描全部验活器
        self._by_pan: dict[PanType, ServiceVerifier] = {}
        for pt in PanType:
            if pt is PanType.BAIDU:
                continue
            for v in self.verifiers:
                if v.supports(pt):
                    self._by_pan[pt] = v
                    break

        circuit_threshold = max(1, cfg_int(vcfg, "circuit_threshold", 5))
        raw_cds = vcfg.get("circuit_cooldowns")
        circuit_cooldowns = (
            tuple(float(x) for x in raw_cds)
            if isinstance(raw_cds, (list, tuple)) and raw_cds
            else (30.0, 120.0, 300.0)
        )
        self.circuits: dict[str, ServiceCircuit] = {
            "baidu": ServiceCircuit(threshold=circuit_threshold, cooldowns=circuit_cooldowns),
            **{
                v.name: ServiceCircuit(threshold=circuit_threshold, cooldowns=circuit_cooldowns)
                for v in self.verifiers
            },
        }

        self._client: httpx.AsyncClient | None = None
        self._early: dict[tuple[str, str | None], asyncio.Task] = {}
        self._early_by_key: dict[str, asyncio.Task] = {}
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
            verify=default_ssl_context(),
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
        return pan_type is PanType.BAIDU or pan_type in self._by_pan

    def _service_for(self, pan_type: PanType) -> ServiceVerifier | None:
        return self._by_pan.get(pan_type)

    def _service_name(self, pan_type: PanType) -> str | None:
        if pan_type is PanType.BAIDU:
            return "baidu"
        svc = self._service_for(pan_type)
        return svc.name if svc is not None else None

    def _validates_password(self, res: Resource) -> bool:
        """当前网盘验活器是否会校验提取码（不校验的网盘可按 res.key 复用 early 结果）。"""
        if res.pan_type is PanType.BAIDU:
            return not self.baidu.share_verify_bypassed
        svc = self._service_for(res.pan_type)
        return bool(getattr(svc, "validates_password", False)) if svc is not None else False

    def _is_circuit_open(self, res: Resource) -> bool:
        name = self._service_name(res.pan_type)
        if name is None:
            return False
        circuit = self.circuits.get(name)
        if circuit is None:
            return False
        return circuit.state == "open" or (
            circuit.state == "half_open" and circuit.probe_in_flight
        )

    def _service_bucket(self, service: str) -> dict:
        return self.stats["by_service"].setdefault(
            service,
            {
                "checked": 0,
                "alive": 0,
                "dead": 0,
                "other": 0,
                "throttled": 0,
                "circuit_open": 0,
            },
        )

    def _bump(self, service: str, status: Status) -> None:
        """只统计**按网盘**的分布；全局计数由 _tally 负责，避免重复计数。"""
        bucket = self._service_bucket(service)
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
        """联网确认失效的分享进永久死链表，之后检索直接跳过（见 cache.dead_links）。

        注意：磁力链接 0 做种属于临时无人做种（做种者随时可能恢复上线），仅写入 TTL 缓存，
        不进入永久 dead_links，避免把偶发断种的资源永久拉黑。
        """
        mark = getattr(self.cache, "mark_dead", None)
        if mark is not None and result.status in (Status.DEAD, Status.NOT_FOUND):
            if res.pan_type is not PanType.MAGNET:
                mark(res.key, result)
        elif result.status.alive:
            is_dead = getattr(self.cache, "is_dead", None)
            clear_dead = getattr(self.cache, "clear_dead", None)
            if is_dead is not None and clear_dead is not None and is_dead(res.key):
                clear_dead(res.key)

    @staticmethod
    def _apply_hints(res: Resource, result: VerifyResult) -> None:
        """把验活接口附带的真实标题/大小回填到资源：
        * 非空 title_hint 始终追加到 res.titles（供后续重打分），但不覆盖已有的 res.title；
        * 非空 size_hint 在 res.size 为空时补全。
        """
        title_hint = (result.title_hint or "").strip()
        if title_hint:
            if title_hint not in res.titles:
                res.titles.append(title_hint)
            if not res.title:
                res.title = title_hint
        size_hint = (result.size_hint or "").strip()
        if size_hint and not res.size:
            res.size = size_hint

    def _circuit_open_result(self, res: Resource, service: str) -> VerifyResult:
        """熔断开启时立刻返回 UNCHECKED：绝不判死、绝不缓存、绝不入 dead_links。"""
        result = VerifyResult(
            status=Status.UNCHECKED,
            note=f"{res.pan_type.label} 触发限流冷却，稍后重试",
            method="circuit_open",
        )
        res.verify = result
        self._service_bucket(service)["circuit_open"] += 1
        return result

    def _record_circuit_signals(
        self,
        service: str,
        circuit: ServiceCircuit,
        signals: list[HttpSignal],
        *,
        is_probe: bool,
    ) -> None:
        throttled_hits = sum(1 for s in signals if s.throttled)
        if throttled_hits:
            self._service_bucket(service)["throttled"] += throttled_hits
        failed = [s for s in signals if s.circuit_failure]
        if failed:
            retry_afters = [s.retry_after for s in failed if s.retry_after is not None]
            circuit.record_failure(retry_after=max(retry_afters) if retry_afters else None)
        elif signals:
            circuit.record_success()
        elif is_probe:
            circuit.record_failure()

    # ---- 单个资源 ----
    def cached_result(self, res: Resource) -> VerifyResult | None:
        key = res.surl if res.pan_type is PanType.BAIDU else res.key
        return self.cache.get(key, res.pwd) if key else None

    def _apply_cached(self, res: Resource, result: VerifyResult) -> None:
        res.verify = result
        self._apply_hints(res, result)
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
            if not res.surl:
                result = await self.baidu.verify(res, use_cache=use_cache)
                self._tally(result.status)
                self._bump("baidu", result.status)
                return result
            if use_cache:
                hit = self.cache.get(res.surl, res.pwd)
                if hit is not None:
                    self._apply_cached(res, hit)
                    return hit
            circuit = self.circuits["baidu"]
            prev_state = circuit.state
            if not circuit.allow_request():
                return self._circuit_open_result(res, "baidu")
            is_probe = prev_state != "closed"
            finished = False
            short_circuited = False
            with capture_http_signals() as signals:
                try:
                    async with self.sem:
                        if not is_probe and circuit.state == "open":
                            short_circuited = True
                        else:
                            result = await self.baidu.verify(res, use_cache=False)
                    finished = True
                finally:
                    if not finished and is_probe:
                        circuit.release_probe()
            if short_circuited:
                return self._circuit_open_result(res, "baidu")
            self._record_circuit_signals("baidu", circuit, signals, is_probe=is_probe)
            self._mark_dead(res, result)
            self._apply_hints(res, result)
            self._tally(result.status, cached=False)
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
        circuit = self.circuits[service.name]
        prev_state = circuit.state
        if not circuit.allow_request():
            return self._circuit_open_result(res, service.name)
        is_probe = prev_state != "closed"

        result = VerifyResult(status=Status.UNKNOWN, method=service.name)
        finished = False
        short_circuited = False
        with capture_http_signals() as signals:
            try:
                for attempt in range(self.retries + 1):
                    await self.limiters[service.name].acquire()
                    # 等待限速期间若熔断已打开，立刻短路，不再发出多余请求
                    if not is_probe and circuit.state == "open":
                        short_circuited = True
                        break
                    try:
                        async with self.sem:
                            if not is_probe and circuit.state == "open":
                                short_circuited = True
                                break
                            result = await service.check(res, self._client)
                        break
                    except httpx.HTTPError as exc:
                        result = VerifyResult(
                            status=Status.UNKNOWN, method=service.name, note=str(exc)[:80]
                        )
                        if attempt < self.retries:
                            await asyncio.sleep(0.6 * (attempt + 1))
                finished = True
            finally:
                if not finished and is_probe:
                    circuit.release_probe()

        if short_circuited:
            return self._circuit_open_result(res, service.name)

        self._record_circuit_signals(service.name, circuit, signals, is_probe=is_probe)

        if result.status not in _NON_CACHEABLE:
            self.cache.put(res.key, result, res.pwd)
            self._mark_dead(res, result)
        self._apply_hints(res, result)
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

    def _lookup_early(self, res: Resource) -> asyncio.Task | None:
        task = self._early.get(self._early_key(res))
        if task is not None:
            return task
        fallback = self._early_by_key.get(res.key)
        if not self._validates_password(res):
            return fallback
        # 会校验提取码的网盘（百度非旁路 / 夸克 / UC / 阿里 / 115 / 天翼 / 123 / 移动）：
        # 1) 绝不把带码校验的结果跨密码/无码复用（避免把「有效码」污染给「错码」或「无码」）；
        # 2) 仅当「无码预检」已完成且确认无需提取码（公开 ALIVE）时，可复用到带码命中；
        # 3) 或任一已完成的同 key 预检已确认分享本身失效（DEAD / NOT_FOUND）时，可复用。
        no_pwd = self._early.get((res.key, None))
        if (
            no_pwd is not None
            and no_pwd.done()
            and not no_pwd.cancelled()
            and no_pwd.exception() is None
            and no_pwd.result().status is Status.ALIVE
        ):
            return no_pwd
        if (
            fallback is not None
            and fallback.done()
            and not fallback.cancelled()
            and fallback.exception() is None
            and fallback.result().status in (Status.DEAD, Status.NOT_FOUND)
        ):
            return fallback
        return None

    def _can_batch_cache(self) -> bool:
        """仅当缓存支持批量查询、cached_result 未被覆写/monkeypatch，且 VerifyCache 子类未仅覆写 get() 时启用批量查询。"""
        if not callable(getattr(self.cache, "get_many", None)):
            return False
        if (
            type(self).cached_result is not _DEFAULT_CACHED_RESULT
            or "cached_result" in self.__dict__
        ):
            return False
        if (
            isinstance(self.cache, VerifyCache)
            and type(self.cache).get is not _DEFAULT_CACHE_GET
            and type(self.cache).get_many is _DEFAULT_CACHE_GET_MANY
        ):
            return False
        return True

    def prefetch(self, resources: list[Resource], *, limit: int = 0) -> int:
        """为（已按相关性排好的）资源提前发起联网验活，返回新发起的数量。

        limit>0 时整个搜索里提前验活的总数不超过 limit，剩余预算留给慢源的结果。
        """
        if limit > 0 and self._early_used >= limit:
            return 0
        candidates: list[Resource] = []
        seen_early_keys: set[tuple[str, str | None]] = set()
        for res in resources:
            key = self._early_key(res)
            if key in self._early or key in seen_early_keys or not self.supports(res.pan_type):
                continue
            if self._lookup_early(res) is not None:
                continue
            if self._is_circuit_open(res):
                continue
            seen_early_keys.add(key)
            candidates.append(res)
        if not candidates:
            return 0
        # 批量一次 SQLite 查询跳过已缓存条目，避免循环逐条查库（若 cached_result 被覆写/monkeypatch 则走原方法）
        batch_cached: dict[tuple[str, str | None], VerifyResult] = {}
        use_batch = self._can_batch_cache()
        if use_batch:
            pairs = [
                (cache_key, res.pwd)
                for res in candidates
                if (cache_key := (res.surl if res.pan_type is PanType.BAIDU else res.key))
            ]
            if pairs:
                batch_cached = self.cache.get_many(pairs)

        started = 0
        for res in candidates:
            if limit > 0 and self._early_used >= limit:
                break
            key = self._early_key(res)
            if key in self._early or self._lookup_early(res) is not None:
                continue
            if use_batch:
                pair = (res.surl if res.pan_type is PanType.BAIDU else res.key, res.pwd)
                if pair in batch_cached:
                    continue
            elif self.cached_result(res) is not None:
                continue
            self._early_used += 1
            # 在副本上验：各帧/收尾的 Resource 是重新构建的对象，结果按键回填
            task = asyncio.create_task(self.verify(res.fast_clone(), use_cache=False))
            self._early[key] = task
            self._early_by_key.setdefault(res.key, task)
            started += 1
        return started

    @staticmethod
    def _adjust_early_result(res: Resource, result: VerifyResult) -> VerifyResult:
        return result

    def peek(self, res: Resource) -> VerifyResult | None:
        """已完成的提前验活结果（没有或未完成返回 None），供流式预览使用。"""
        task = self._lookup_early(res)
        if task is None or not task.done() or task.cancelled() or task.exception():
            return None
        early_res = task.result()
        if isinstance(early_res, VerifyResult):
            early_res = early_res.fast_clone()
        return self._adjust_early_result(res, early_res)

    def _apply_early(self, res: Resource, result: VerifyResult) -> None:
        # 统计已在副本验活时计过，这里只回填
        result = self._adjust_early_result(res, result)
        res.verify = result
        self._apply_hints(res, result)

    async def _cancel_early(self) -> None:
        for task in self._early.values():
            if not task.done():
                task.cancel()
        if self._early:
            await asyncio.gather(*self._early.values(), return_exceptions=True)

    # ---- 批量 ----
    async def verify_all(
        self,
        resources: list[Resource],
        *,
        budget: int = 0,
        use_cache: bool = True,
        no_cache: bool = False,
    ) -> None:
        """预算只计未缓存的联网校验；先恢复全部缓存，再处理按相关性排好的候选。

        prefetch 已发起的验活计入预算；还没完成的和新发起的共用同一个 deadline。
        no_cache=True 或 use_cache=False 时跳过缓存与 early 复用，强制发起实时校验
        （新结论照常写回缓存，供 verify --no-cache 与手动单卡复验使用）。
        """
        bypass_cache = no_cache or (not use_cache)
        use_batch = not bypass_cache and self._can_batch_cache()
        batch_cached: dict[tuple[str, str | None], VerifyResult] = {}
        if use_batch:
            pairs = [
                (cache_key, res.pwd)
                for res in resources
                if self.supports(res.pan_type)
                and self._lookup_early(res) is None
                and (cache_key := (res.surl if res.pan_type is PanType.BAIDU else res.key))
            ]
            if pairs:
                batch_cached = self.cache.get_many(pairs)

        pending: list[Resource] = []
        awaiting: list[tuple[Resource, asyncio.Task]] = []
        for res in resources:
            if not self.supports(res.pan_type):
                await self.verify(res, use_cache=not bypass_cache)  # API 直链与不支持验活的类型无需网络。
                continue
            if not bypass_cache:
                early = self._lookup_early(res)
                if early is not None:
                    awaiting.append((res, early))
                    continue
                if use_batch:
                    cache_key = res.surl if res.pan_type is PanType.BAIDU else res.key
                    cached = batch_cached.get((cache_key, res.pwd)) if cache_key else None
                    if cached is not None and isinstance(cached, VerifyResult):
                        cached = cached.fast_clone()
                else:
                    cached = self.cached_result(res)
                if cached is not None:
                    self._apply_cached(res, cached)
                    continue
            if self._is_circuit_open(res):
                svc_name = self._service_name(res.pan_type)
                if svc_name is not None:
                    self._circuit_open_result(res, svc_name)
                    continue
            pending.append(res)
        self.stats["budget_skipped"] = 0
        self.stats["timeout_skipped"] = 0
        self.stats["early"] = self._early_used
        if budget > 0:
            room = max(0, budget - (0 if bypass_cache else self._early_used))
            skipped, pending = pending[room:], pending[:room]
            self.stats["budget_skipped"] = len(skipped)
            for res in skipped:
                res.verify = VerifyResult(
                    status=Status.UNCHECKED,
                    note=f"超出验活预算（最多新增 {budget} 次联网校验）",
                )
        deadline = cfg_float(self.cfg, "deadline", 8.0) if budget > 0 else 0.0
        waiting = list(dict.fromkeys(task for _, task in awaiting if not task.done()))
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
                early_res = task.result()
                if isinstance(early_res, VerifyResult):
                    early_res = early_res.fast_clone()
                self._apply_early(res, early_res)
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


_DEFAULT_CACHED_RESULT = VerifierPool.cached_result
_DEFAULT_CACHE_GET = VerifyCache.get
_DEFAULT_CACHE_GET_MANY = VerifyCache.get_many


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
