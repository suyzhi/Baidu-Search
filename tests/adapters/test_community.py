"""CommunityAdapter 离线单元测试（MockTransport）。

覆盖 5 个子源（GitHub Issues / Gitee Issues / V2EX+回复 / CSDN / 掘金）：
  * 正确抽取网盘链接与提取码，且过滤掉 PanType.DIRECT 普通仓库/网页链接；
  * 标题相关性闸门拦截无关文章（不发正文请求）；
  * 掘金 SSR 转义斜杠（\\u002F / \\/）可正常抽取；
  * GitHub 403/429 自动进入冷却且不影响其余子源；
  * 单子源超时/报错完全隔离。
"""

from __future__ import annotations

import httpx

from pansearch.adapters import REGISTRY
from pansearch.adapters.community import CommunityAdapter, _build_github_query, reset_github_state


async def test_community_adapter_extracts_all_five_subsources_and_filters_direct():
    reset_github_state()
    fetched_articles: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "api.github.com/search/issues" in url:
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "title": "Python 电子书合集分享",
                            "html_url": "https://github.com/demo/books/issues/1",
                            "created_at": "2026-12-01T00:00:00Z",
                            "body": (
                                "参考仓库 https://github.com/demo/books "
                                "百度网盘: https://pan.baidu.com/s/1GhPythonBook001 提取码: py88"
                            ),
                        },
                        {
                            "title": "无关广告 Issue",
                            "html_url": "https://github.com/spam/x/issues/2",
                            "body": "https://pan.baidu.com/s/1UnrelatedIssue1 提取码: 1111",
                        },
                        {
                            "title": "Nota Fiscal: pyrj",
                            "html_url": "https://github.com/org/finance/issues/3",
                            "body": "Python conference invoice: https://drive.google.com/file/d/1InvoiceNoise0001/view",
                        },
                    ]
                },
            )
        if "gitee.com/api/v5/search/issues" in url:
            return httpx.Response(
                200,
                json=[
                    {
                        "title": "Python 学习资料",
                        "html_url": "https://gitee.com/demo/repo/issues/I1",
                        "created_at": "2026-12-02T00:00:00Z",
                        "body": "夸克网盘 https://pan.quark.cn/s/gitee1234567",
                    }
                ],
            )
        if "sov2ex.com/api/search" in url:
            return httpx.Response(
                200,
                json={
                    "hits": [
                        {
                            "_source": {
                                "id": 99001,
                                "title": "求 Python 教程网盘资源",
                                "content": "主楼先占位",
                                "created": 1733000000,
                                "replies": 2,
                            }
                        }
                    ]
                },
            )
        if "v2ex.com/api/replies/show.json" in url:
            return httpx.Response(
                200,
                json=[
                    {
                        "content": "楼上要的阿里云盘: https://www.alipan.com/s/V2exAliPython1",
                        "created": 1733000500,
                    }
                ],
            )
        if "so.csdn.net/api/v3/search" in url:
            return httpx.Response(
                200,
                json={
                    "result_vos": [
                        {
                            "title": "<em>Python</em> 全套教程网盘下载",
                            "description": "高清视频",
                            "url": "https://blog.csdn.net/dev/article/details/1001",
                            "create_time_str": "2026-12-03",
                        },
                        {
                            "title": "Java 面试题合集",
                            "description": "无关文章",
                            "url": "https://blog.csdn.net/dev/article/details/9999",
                        },
                    ]
                },
            )
        if "blog.csdn.net/dev/article/details/1001" in url:
            fetched_articles.append(url)
            return httpx.Response(
                200,
                text=(
                    "<html><title>Python全套</title><body>"
                    "链接：https://www.123684.com/s/csdnPy01 提取码：c123"
                    "</body></html>"
                ),
            )
        if "blog.csdn.net/dev/article/details/9999" in url:
            fetched_articles.append(url)
            return httpx.Response(200, text="https://pan.baidu.com/s/1ShouldNotFetch01")
        if "api.juejin.cn/search_api/v1/search" in url:
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "result_model": {
                                "article_info": {
                                    "article_id": "7400001",
                                    "title": "Python 实战资料整理",
                                    "brief_content": "含网盘链接",
                                    "ctime": "1733100000",
                                }
                            }
                        }
                    ]
                },
            )
        if "juejin.cn/post/7400001" in url:
            fetched_articles.append(url)
            # 模拟掘金 SSR JSON 中的转义斜杠
            return httpx.Response(
                200,
                text=(
                    '<html><script>window.__DATA__={"md":"https:\\u002F\\u002Fpan.baidu.com'
                    '\\u002Fs\\u002F1JuejinSsr00001 提取码: jj66"}</script></html>'
                ),
            )
        return httpx.Response(404)

    assert "community" in REGISTRY
    adapter = CommunityAdapter({"github_min_interval": 0.0, "max_articles": 4, "max_v2ex_replies": 2})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        hits = await adapter.search("Python", client)

    by_source = {h.source: h for h in hits}
    assert set(by_source) == {
        "community:github",
        "community:gitee",
        "community:v2ex",
        "community:csdn",
        "community:juejin",
    }
    assert by_source["community:github"].url == "https://pan.baidu.com/s/1GhPythonBook001"
    assert by_source["community:github"].pwd == "py88"
    # github.com 仓库链接（PanType.DIRECT）及无标题命中的 GDrive 账单附件不得混入结果
    assert all("github.com" not in h.url for h in hits)
    assert all("1InvoiceNoise0001" not in h.url for h in hits)
    assert by_source["community:gitee"].url == "https://pan.quark.cn/s/gitee1234567"
    assert by_source["community:v2ex"].url == "https://www.alipan.com/s/V2exAliPython1"
    assert by_source["community:csdn"].url == "https://www.123684.com/s/csdnPy01"
    assert by_source["community:csdn"].pwd == "c123"
    assert by_source["community:juejin"].url == "https://pan.baidu.com/s/1JuejinSsr00001"
    assert by_source["community:juejin"].pwd == "jj66"
    # 无关的 Java CSDN 文章未发起正文抓取
    assert "https://blog.csdn.net/dev/article/details/9999" not in fetched_articles


async def test_community_github_403_cooldown_and_error_isolation():
    reset_github_state()
    gh_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal gh_calls
        url = str(request.url)
        if "api.github.com" in url:
            gh_calls += 1
            return httpx.Response(403, headers={"Retry-After": "60"}, json={"message": "API rate limit exceeded"})
        if "gitee.com" in url:
            raise httpx.ConnectTimeout("gitee timeout")
        if "sov2ex.com" in url:
            return httpx.Response(
                200,
                json={
                    "hits": [
                        {
                            "_source": {
                                "id": 123,
                                "title": "三体全集 百度网盘",
                                "content": "https://pan.baidu.com/s/1V2exThreeBody01 提取码: 3b00",
                                "replies": 0,
                            }
                        }
                    ]
                },
            )
        return httpx.Response(500)

    adapter = CommunityAdapter({"github_min_interval": 0.0, "github_cooldown": 60.0})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        hits1 = await adapter.search("三体", client)
        hits2 = await adapter.search("三体", client)

    # GitHub 第一次 403 后进入进程级冷却，新建实例也直接跳过不发请求；V2EX 结果不受影响
    assert gh_calls == 1
    assert "github" in adapter.rate_limited
    assert len(hits1) == 1 and hits1[0].url == "https://pan.baidu.com/s/1V2exThreeBody01"
    assert len(hits2) == 1

    # 模拟 pipeline 每次搜索重建 CommunityAdapter 实例：冷却必须跨实例生效
    adapter2 = CommunityAdapter({"github_min_interval": 0.0, "github_cooldown": 60.0})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        hits3 = await adapter2.search("三体", client)
    assert gh_calls == 1
    assert "github" in adapter2.rate_limited
    assert len(hits3) == 1
    reset_github_state()


async def test_community_github_query_and_csdn_pan_signal_prioritization():
    """回归：GitHub 查询不拼括号 OR 且引号保护纯数字年份；CSDN 优先抓取含网盘线索的博文。"""
    reset_github_state()
    q = _build_github_query("Photoshop 2024")
    assert "(" not in q and " OR " not in q
    assert '"2024"' in q and '"pan.baidu.com"' in q

    fetched: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "so.csdn.net/api/v3/search" in url:
            return httpx.Response(
                200,
                json={
                    "result_vos": [
                        {
                            "title": "Photoshop 2024 安装报错排错指南",
                            "description": "硬件验证与 GPU 驱动排查",
                            "url": "https://blog.csdn.net/a/article/details/1",
                        },
                        {
                            "title": "Photoshop 2024 百度网盘安装包分享",
                            "description": "含提取码与安装教程",
                            "url": "https://blog.csdn.net/a/article/details/2",
                        },
                    ]
                },
            )
        if "blog.csdn.net/a/article/details/" in url:
            fetched.append(url)
            if url.endswith("/2"):
                return httpx.Response(200, text="https://pan.baidu.com/s/1PsShareGood0001 提取码: ps24")
            return httpx.Response(200, text="<html>没有链接</html>")
        return httpx.Response(404)

    adapter = CommunityAdapter({
        "github": False, "gitee": False, "v2ex": False, "juejin": False,
        "csdn": True, "max_articles": 1,
    })
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        hits = await adapter.search("Photoshop 2024", client)

    # max_articles=1 时必须优先挑出含「百度网盘/提取码」线索的第 2 篇而非第 1 篇纯排错文
    assert fetched == ["https://blog.csdn.net/a/article/details/2"]
    assert len(hits) == 1 and hits[0].url == "https://pan.baidu.com/s/1PsShareGood0001" and hits[0].pwd == "ps24"


async def test_community_github_multidomain_juejin_detail_api_and_gitee_comments():
    """回归：GitHub 多网盘域查询、掘金 content_api 绕过 HTML WAF、V2EX 多查询去重、Gitee 评论抽取与 403。"""
    reset_github_state()
    gh_queries: list[str] = []
    v2ex_queries: list[str] = []
    juejin_html_called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal juejin_html_called
        url = str(request.url)
        if "api.github.com/search/issues" in url:
            q = request.url.params.get("q", "")
            gh_queries.append(q)
            if '"pan.quark.cn"' in q:
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "title": "Python 夸克资料合集",
                                "html_url": "https://github.com/demo/qk/issues/1",
                                "body": "夸克：https://pan.quark.cn/s/ghquark0001",
                            }
                        ]
                    },
                )
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "title": "Python 百度资料合集",
                            "html_url": "https://github.com/demo/bd/issues/1",
                            "body": "百度：https://pan.baidu.com/s/1GhBaiduMulti001 提取码：bd88",
                        }
                    ]
                },
            )
        if "gitee.com/api/v5/search/issues" in url:
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 42,
                        "title": "Python 教程网盘合集",
                        "html_url": "https://gitee.com/demo/py/issues/I42",
                        "body": "主楼见评论区",
                        "comments": 1,
                        "comments_url": "https://gitee.com/api/v5/repos/demo/py/issues/I42/comments",
                    }
                ],
            )
        if "gitee.com/api/v5/repos/demo/py/issues/I42/comments" in url:
            return httpx.Response(
                200,
                json=[
                    {
                        "body": "补链：https://pan.baidu.com/s/1GiteeComment001 提取码：gt99",
                        "created_at": "2026-12-05T00:00:00Z",
                    }
                ],
            )
        if "sov2ex.com/api/search" in url:
            q = request.url.params.get("q", "")
            v2ex_queries.append(q)
            if "pan.baidu.com" in q:
                return httpx.Response(
                    200,
                    json={
                        "hits": [
                            {
                                "_source": {
                                    "id": 8801,
                                    "title": "Python 教程分享",
                                    "content": "https://pan.baidu.com/s/1V2exMultiQ0001 提取码：v288",
                                    "replies": 0,
                                }
                            }
                        ]
                    },
                )
            return httpx.Response(200, json={"hits": []})
        if "api.juejin.cn/search_api/v1/search" in url:
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "result_model": {
                                "article_info": {
                                    "article_id": "7500001",
                                    "title": "Python 夸克网盘全套资料",
                                    "brief_content": "含夸克链接",
                                    "ctime": "1733200000",
                                }
                            }
                        }
                    ]
                },
            )
        if "api.juejin.cn/content_api/v1/article/detail" in url:
            return httpx.Response(
                200,
                json={
                    "err_no": 0,
                    "data": {
                        "article_info": {
                            "title": "Python 夸克网盘全套资料",
                            "mark_content": "下载地址：https://pan.quark.cn/s/juejinapi001 提取码：jj11",
                        }
                    },
                },
            )
        if "juejin.cn/post/7500001" in url:
            juejin_html_called = True
            return httpx.Response(200, text="<html><script>argus-csp-token</script></html>")
        return httpx.Response(404)

    adapter = CommunityAdapter({
        "github_min_interval": 0.0,
        "csdn": False,
        "max_articles": 2,
        "max_gitee_comments": 2,
    })
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        hits = await adapter.search("Python", client)

    by_url = {h.url: h for h in hits}
    assert len(gh_queries) == 2
    assert any('"pan.baidu.com"' in q for q in gh_queries)
    assert any('"pan.quark.cn"' in q for q in gh_queries)
    assert "https://pan.baidu.com/s/1GhBaiduMulti001" in by_url
    assert "https://pan.quark.cn/s/ghquark0001" in by_url
    assert "https://pan.baidu.com/s/1GiteeComment001" in by_url
    assert by_url["https://pan.baidu.com/s/1GiteeComment001"].pwd == "gt99"
    assert "https://pan.baidu.com/s/1V2exMultiQ0001" in by_url
    assert any("pan.baidu.com" in q for q in v2ex_queries)
    assert "https://pan.quark.cn/s/juejinapi001" in by_url
    assert by_url["https://pan.quark.cn/s/juejinapi001"].pwd == "jj11"
    # content_api 成功提取出链接后不应再发掘金 HTML WAF 页请求
    assert not juejin_html_called


async def test_community_gitee_403_records_rate_limited():
    reset_github_state()
    gitee_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal gitee_calls
        if "gitee.com/api/v5/search/issues" in str(request.url):
            gitee_calls += 1
            return httpx.Response(403, text="403 Forbidden (Rate Limit Exceeded)")
        return httpx.Response(404)

    adapter = CommunityAdapter({
        "github": False, "v2ex": False, "csdn": False, "juejin": False, "gitee": True,
    })
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        hits = await adapter.search("Python", client)

    assert hits == []
    assert gitee_calls == 1
    assert "gitee" in adapter.rate_limited

    # 403 冷却期内再次搜索应直接短路，不再继续向 Gitee 发无效请求
    adapter2 = CommunityAdapter({
        "github": False, "v2ex": False, "csdn": False, "juejin": False, "gitee": True,
    })
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        hits2 = await adapter2.search("Python", client)
    assert hits2 == []
    assert gitee_calls == 1
    assert "gitee" in adapter2.rate_limited
    reset_github_state()


async def test_community_cross_subsource_dedup_preserves_password():
    """跨社区子源命中同一 URL 时，后到达的提取码不能被首条无码命中丢弃。"""
    reset_github_state()

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "api.github.com/search/issues" in url:
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "title": "Python 资料合集",
                            "html_url": "https://github.com/demo/p/issues/1",
                            "body": "https://pan.baidu.com/s/1SharedCommLink01",
                        }
                    ]
                },
            )
        if "sov2ex.com/api/search" in url:
            return httpx.Response(
                200,
                json={
                    "hits": [
                        {
                            "_source": {
                                "id": 999,
                                "title": "Python 资料合集补码",
                                "content": "https://pan.baidu.com/s/1SharedCommLink01 提取码：c099",
                                "replies": 0,
                            }
                        }
                    ]
                },
            )
        return httpx.Response(404)

    adapter = CommunityAdapter({
        "github": True, "github_domains": ["pan.baidu.com"], "github_min_interval": 0.0,
        "v2ex": True, "gitee": False, "csdn": False, "juejin": False,
    })
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        hits = await adapter.search("Python", client)

    assert len(hits) == 1
    assert hits[0].url == "https://pan.baidu.com/s/1SharedCommLink01"
    assert hits[0].pwd == "c099"
