"""资源站自动探测：对照法搜索模板探测 + 详情页资源链接产出校验。"""

from __future__ import annotations

import asyncio
import random
import re
import string
import time
import urllib.parse
from dataclasses import dataclass, field

import httpx

from ..core.http import DEFAULT_UA, default_ssl_context
from .patterns import (
    SEARCH_PATTERNS,
    count_result_links,
    count_share_links,
    derive_result_candidates,
    detect_search_forms,
    extract_detail_urls,
)

UA = DEFAULT_UA


def _garbage(n: int = 10) -> str:
    return "".join(random.choices(string.ascii_lowercase, k=n))


def _is_cjk_domain(host: str) -> bool:
    return any(
        host.endswith(tld)
        for tld in (".cn", ".com.cn", ".net.cn", ".org.cn", ".cc", ".me", ".top", ".xyz")
    )


@dataclass
class ProbeResult:
    domain: str
    ok: bool
    search: str = ""
    template: str = ""
    real_hits: int = 0
    noise_hits: int = 0
    verticals: list[str] = field(default_factory=list)
    result_re: str = ""
    link_yield: int = 0  # 详情页里抽到多少条网盘/磁力链接（0 = 这站对我们没用）
    error: str = ""


async def _measure_link_yield(
    client: httpx.AsyncClient, result_re: str, search_html: str, *, sample: int = 4
) -> int:
    """跟进最多 sample 个详情页，统计里面的网盘/磁力链接数。"""
    # base 要从正则里推，但**必须去掉 re.escape 留下的反斜杠**：
    # 正则是 "https://share\.dmhy\.org/..."，直接拿 "share\.dmhy\.org" 去
    # urljoin 会拼出畸形 URL（反斜杠不是合法主机名），所有请求都失败、
    # 产出恒为 0 —— 实测这让所有用相对 href 的站被误判成"不分享网盘"。
    m = re.match(r"(https?://[^/]+)", result_re)
    base = m.group(1).replace("\\", "") if m else ""
    urls = extract_detail_urls(search_html, result_re, base)[:sample]
    total = 0
    for url in urls:
        try:
            resp = await client.get(url, timeout=15)
        except Exception:  # noqa: BLE001
            continue
        if resp.status_code == 200:
            total += count_share_links(resp.text)
    return total


async def probe_domain(
    client: httpx.AsyncClient,
    domain: str,
    *,
    terms: list[str] | None = None,
    patterns: tuple[str, ...] = SEARCH_PATTERNS,
    min_hits: int = 3,
    min_gain: int = 3,
    budget: float = 75.0,
) -> ProbeResult:
    """探测一个域名的可用搜索 URL 模板。

    判据是**对照法**：真词的结果条目要明显多于无意义串，也要明显多于首页
    —— 只看"页面里有没有关键词"会误判（很多站不回显关键词）。

    `budget` 是这个域名的墙钟预算（秒）。25 个模板 × 3 个探测词 × 2 次请求
    最多 150 次请求；碰上"首页能通、但每个搜索页都慢慢超时"的站，
    没有上限就会一个域名卡好几分钟。超预算就带着已有结果返回。
    """
    started = time.monotonic()
    base = domain if domain.startswith("http") else f"https://{domain}"
    base = base.rstrip("/")
    host = base.split("//", 1)[-1]
    probe_terms = terms or (
        ["微信", "电影", "教程"] if _is_cjk_domain(host) else ["download", "windows", "audio"]
    )

    try:
        home = await client.get(base, timeout=15)
    except Exception as exc:  # noqa: BLE001
        return ProbeResult(domain=domain, ok=False, error=type(exc).__name__)
    if home.status_code != 200:
        return ProbeResult(domain=domain, ok=False, error=f"http:{home.status_code}")

    # **先试站点自己搜索表单里的 URL** —— 那是准确的，比猜模板可靠得多。
    # 猜不到的站（Gutenberg /ebooks/search/?query=、libgen /index.php?req=）
    # 都能从表单里读出来。完整 URL 直接使用，后缀式模板才拼 base。
    form_templates = detect_search_forms(home.text, base)
    all_patterns: list[str] = form_templates + [base + p for p in patterns]

    best: ProbeResult | None = None
    saw_pattern = False  # 找到过可用搜索模板（只是可能没通过价值校验）
    noise = _garbage()
    for tpl in all_patterns:
        if time.monotonic() - started > budget:
            break  # 超墙钟预算就收手，别为一个域名卡几分钟
        for term in probe_terms:
            if time.monotonic() - started > budget:
                break
            real_url = tpl.format(q=urllib.parse.quote(term))
            noise_url = tpl.format(q=noise)
            try:
                real = await client.get(real_url, timeout=15)
                if real.status_code != 200:
                    continue
                r_hits = count_result_links(real.text)
                if r_hits < min_hits:
                    continue
                noisy = await client.get(noise_url, timeout=15)
                n_hits = count_result_links(noisy.text) if noisy.status_code == 200 else 0
            except Exception:  # noqa: BLE001
                continue
            # **只用对照法判定**（真词结果数 - 无意义串结果数）。
            # 不要再夹"与首页比较"的条件：JS 站无视查询参数、永远返回同一页，
            # gain 本来就是 0 已经被挡住；而与首页比长度/比条目数都太脆 ——
            # 实测 looptorrent 首页与搜索页的详情链接数恰好相同，就被误杀了。
            gain = r_hits - n_hits
            if gain >= min_gain:
                shapes = derive_result_candidates(real.text, base, top=3)
                if not shapes:
                    continue
                saw_pattern = True
                # 价值校验：跟进几个详情页，看里面到底有没有网盘/磁力链接。
                # 对**多个形状**分别取样，取产出最高的那个 —— 页面上最常见的形状
                # 未必是详情页（dmhy 的分类列表链接就比详情页多）。
                result_re, yield_ = "", 0
                for shape in shapes:
                    y = await _measure_link_yield(client, shape, real.text)
                    if y > yield_:
                        result_re, yield_ = shape, y
                    if yield_ >= 5:
                        break
                if yield_ <= 0:
                    continue
                cand = ProbeResult(
                    domain=host,
                    ok=True,
                    search=tpl,
                    template=tpl,
                    real_hits=r_hits,
                    noise_hits=n_hits,
                    result_re=result_re,
                    link_yield=yield_,
                )
                if best is None or cand.real_hits > best.real_hits:
                    best = cand
                    # 已经找到一个很可靠的模板就别再试剩下的
                    if cand.real_hits >= 20 and gain >= 10:
                        return best
    if best:
        return best
    # 区分两种失败：搜不出结果 vs 搜得出但详情页没有网盘链接（后者常是在线播放/字幕/教程站）
    return ProbeResult(
        domain=host,
        ok=False,
        error="no-share-links" if saw_pattern else "no-pattern",
    )


async def probe_many(
    domains: list[str],
    *,
    concurrency: int = 8,
    terms: list[str] | None = None,
    on_result=None,
) -> list[ProbeResult]:
    sem = asyncio.Semaphore(concurrency)
    async with httpx.AsyncClient(
        follow_redirects=True,
        http2=True,
        verify=default_ssl_context(),
        headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6"},
    ) as client:
        async def one(d: str) -> ProbeResult:
            async with sem:
                result = await probe_domain(client, d, terms=terms)
                if on_result:
                    on_result(result)
                return result

        return list(await asyncio.gather(*(one(d) for d in domains)))


__all__ = ["UA", "ProbeResult", "probe_domain", "probe_many"]
