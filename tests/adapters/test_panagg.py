"""PanAggAdapter 离线单元测试（MockTransport）。

覆盖 4 个免鉴权公开网盘聚合子源（影盘社 Melost / NASPT / QuarkRes / Quark4K）：
  * Melost 按网盘类型并发召回百度/夸克/阿里/UC/迅雷链接，正确清理 <em> 标签与提取码；
  * NASPT / QuarkRes Open PanSou JSON 解析 links[] 与 content 文本回退；
  * Quark4K Flarum JSON:API 严格标题相关性闸门（拦截 Flarum 中文拆字误匹配如「第三季」）；
  * 跨子源按 URL 去重并补齐密码、过滤 PanType.DIRECT / 非分享页；
  * 单子源超时/报错完全隔离。
"""

from __future__ import annotations

import json

import httpx

from pansearch.adapters import REGISTRY
from pansearch.adapters.panagg import PanAggAdapter, reset_panagg_state


async def test_panagg_extracts_all_four_subsources_and_filters_noise():
    reset_panagg_state()
    melost_types_seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "melost.cn/v1/search/disk" in url:
            body = json.loads(request.content.decode("utf-8"))
            dtype = str(body.get("type") or "")
            melost_types_seen.append(dtype)
            if dtype == "BDY":
                return httpx.Response(
                    200,
                    json={
                        "code": 200,
                        "data": {
                            "total": 2,
                            "list": [
                                {
                                    "disk_name": "<em>三体</em>全集 4K HDR",
                                    "disk_pass": "3b4k",
                                    "disk_type": "BDY",
                                    "files": "file:三体S01E01.mkv",
                                    "shared_time": "2026-11-18 08:47:13",
                                    "link": "https://pan.baidu.com/s/1MelostThreeBody01?pwd=3b4k",
                                },
                                {
                                    "disk_name": "无关广告合集",
                                    "disk_pass": "",
                                    "disk_type": "BDY",
                                    "files": "file:unrelated.txt",
                                    "link": "https://pan.baidu.com/s/1UnrelatedMelost01",
                                },
                            ],
                        },
                    },
                )
            if dtype == "ALY":
                return httpx.Response(
                    200,
                    json={
                        "code": 200,
                        "data": {
                            "list": [
                                {
                                    "disk_name": "三体 阿里云盘收藏版",
                                    "disk_pass": "",
                                    "disk_type": "ALY",
                                    "link": "https://www.alipan.com/s/MelostAliThree1",
                                },
                                {
                                    # 非分享页（根路径 /share）应被 looks_like_share 拦截
                                    "disk_name": "三体 主页",
                                    "disk_type": "ALY",
                                    "link": "https://www.alipan.com/share",
                                },
                            ]
                        },
                    },
                )
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": {
                        "list": [
                            {
                                "disk_name": "<em>三体</em> 夸克 4K",
                                "disk_pass": "",
                                "disk_type": "QUARK",
                                "link": "https://pan.quark.cn/s/melostqk0001",
                            }
                        ]
                    },
                },
            )
        if "api.naspt.vip/api/open/pansou/search" in url:
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": [
                        {
                            "title": "三体4K「合集」",
                            "content": "三体4K",
                            "datetime": "2026-12-19T23:20:48+08:00",
                            "links": [
                                {
                                    "type": "xunlei",
                                    "url": "https://pan.xunlei.com/s/VNasptThreeBodyXunlei01?pwd=9kcv",
                                    "password": "9kcv",
                                    "work_title": "三体4K迅雷版",
                                },
                                {
                                    # 与 melost 同 URL 但补齐了提取码：去重后应保留密码
                                    "type": "quark",
                                    "url": "https://pan.quark.cn/s/melostqk0001",
                                    "password": "qk88",
                                    "work_title": "三体夸克",
                                },
                            ],
                        }
                    ],
                },
            )
        if "squark.cc.cd/api/search" in url:
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": [
                        {
                            "title": "三体 动画全集",
                            "content": "三体动画全集资源",
                            "datetime": "2026-12-18T02:48:06.995Z",
                            "links": [
                                {
                                    "type": "quark",
                                    "url": "https://pan.quark.cn/s/squarktb0002",
                                    "password": "",
                                }
                            ],
                        }
                    ],
                },
            )
        if "quark4k.com/api/discussions" in url:
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "101",
                            "attributes": {
                                "title": "音乐缘计划 第三季 4K 夸克网盘下载",
                                "createdAt": "2026-12-18T00:00:00Z",
                            },
                            "relationships": {"firstPost": {"data": {"id": "p101"}}},
                        },
                        {
                            "id": "102",
                            "attributes": {
                                "title": "[国产剧] 三体 (2023) 4K HDR 夸克网盘",
                                "createdAt": "2026-12-19T00:00:00Z",
                            },
                            "relationships": {"firstPost": {"data": {"id": "p102"}}},
                        },
                    ],
                    "included": [
                        {
                            "type": "posts",
                            "id": "p101",
                            "attributes": {
                                "contentHtml": '<p><a href="https://pan.quark.cn/s/noise3rdseason">link</a></p>'
                            },
                        },
                        {
                            "type": "posts",
                            "id": "p102",
                            "attributes": {
                                "contentHtml": (
                                    '<p>夸克链接：<a href="https://pan.quark.cn/s/qk4kthreebody">'
                                    "https://pan.quark.cn/s/qk4kthreebody</a> 提取码：q4k9</p>"
                                )
                            },
                        },
                    ],
                },
            )
        return httpx.Response(404)

    assert "panagg" in REGISTRY
    adapter = PanAggAdapter({"melost_types": ["", "BDY", "ALY"]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        hits = await adapter.search("三体", client)

    assert set(melost_types_seen) == {"", "BDY", "ALY"}
    by_url = {h.url: h for h in hits}

    # 4 个子源均成功命中
    assert "https://pan.baidu.com/s/1MelostThreeBody01?pwd=3b4k" in by_url
    bdy = by_url["https://pan.baidu.com/s/1MelostThreeBody01?pwd=3b4k"]
    assert bdy.pwd == "3b4k"
    assert bdy.title == "三体全集 4K HDR"  # <em> 标签已清洗

    assert "https://www.alipan.com/s/MelostAliThree1" in by_url
    assert "https://pan.xunlei.com/s/VNasptThreeBodyXunlei01?pwd=9kcv" in by_url
    assert by_url["https://pan.xunlei.com/s/VNasptThreeBodyXunlei01?pwd=9kcv"].pwd == "9kcv"
    assert "https://pan.quark.cn/s/squarktb0002" in by_url
    assert "https://pan.quark.cn/s/qk4kthreebody" in by_url
    assert by_url["https://pan.quark.cn/s/qk4kthreebody"].pwd == "q4k9"
    assert by_url["https://pan.quark.cn/s/qk4kthreebody"].origin == "https://quark4k.com/d/102"

    # 同 URL 跨子源去重时自动补齐缺失提取码
    assert by_url["https://pan.quark.cn/s/melostqk0001"].pwd == "qk88"

    # 无关项、Flarum 拆字误匹配（第三季）、非分享页 /share 均被过滤
    assert "https://pan.baidu.com/s/1UnrelatedMelost01" not in by_url
    assert "https://pan.quark.cn/s/noise3rdseason" not in by_url
    assert "https://www.alipan.com/share" not in by_url


async def test_panagg_subsource_error_isolation_and_empty_query():
    reset_panagg_state()
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "melost.cn" in url:
            raise httpx.ConnectTimeout("melost timeout")
        if "naspt.vip" in url:
            return httpx.Response(502, text="bad gateway")
        if "squark.cc.cd" in url:
            return httpx.Response(200, text="not-json")
        if "quark4k.com" in url:
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "201",
                            "attributes": {"title": "沙丘2 4K 夸克网盘"},
                            "relationships": {"firstPost": {"data": {"id": "p201"}}},
                        }
                    ],
                    "included": [
                        {
                            "type": "posts",
                            "id": "p201",
                            "attributes": {"contentHtml": "https://pan.quark.cn/s/dune2qk4k001"},
                        }
                    ],
                },
            )
        return httpx.Response(404)

    adapter = PanAggAdapter({"melost_types": [""]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await adapter.search("   ", client) == []
        hits = await adapter.search("沙丘", client)

    assert len(hits) == 1
    assert hits[0].url == "https://pan.quark.cn/s/dune2qk4k001"
    assert hits[0].source == "panagg:quark4k"


async def test_panagg_melost_429_cooldown_and_pwd_merge():
    """Melost 返回 429 后进入冷却不再浪费后续搜索请求；同子源重复 URL 保留密码且从 content 回退抽码。"""
    reset_panagg_state()
    melost_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal melost_calls
        url = str(request.url)
        if "melost.cn/v1/search/disk" in url:
            melost_calls += 1
            body = json.loads(request.content.decode("utf-8"))
            dtype = str(body.get("type") or "")
            if dtype == "RATE":
                return httpx.Response(429, headers={"Retry-After": "30"}, text="too many requests")
            if dtype == "BDY":
                return httpx.Response(
                    200,
                    json={"code": 200, "data": {"list": [{"disk_name": "Python 教程", "disk_pass": "py88", "link": "https://pan.baidu.com/s/1DupMelost001"}]}},
                )
            return httpx.Response(
                200,
                json={"code": 200, "data": {"list": [{"disk_name": "Python 教程", "disk_pass": "", "link": "https://pan.baidu.com/s/1DupMelost001"}]}},
            )
        if "api.naspt.vip" in url:
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": [
                        {
                            "title": "Python 全套资料",
                            "content": "百度网盘 提取码：np99",
                            "links": [{"url": "https://pan.baidu.com/s/1NasptContentPwd1", "password": ""}],
                        }
                    ],
                },
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        ad1 = PanAggAdapter({"melost_types": ["", "BDY"], "squark": False, "quark4k": False})
        hits1 = await ad1.search("Python", client)
        by_url = {h.url: h for h in hits1}
        assert by_url["https://pan.baidu.com/s/1DupMelost001"].pwd == "py88"
        assert by_url["https://pan.baidu.com/s/1NasptContentPwd1"].pwd == "np99"

        # 触发 429 冷却后，下一次搜索跳过 melost 不再发请求
        ad2 = PanAggAdapter({"melost_types": ["RATE"], "naspt": False, "squark": False, "quark4k": False})
        await ad2.search("Python", client)
        calls_after_429 = melost_calls
        ad3 = PanAggAdapter({"melost_types": ["", "BDY"], "naspt": False, "squark": False, "quark4k": False})
        assert await ad3.search("Python", client) == []
        assert melost_calls == calls_after_429
    reset_panagg_state()
