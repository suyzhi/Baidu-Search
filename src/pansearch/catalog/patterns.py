r"""资源站搜索表单识别、详情页路径形状推导与分享链接计数（纯文本解析）。"""

from __future__ import annotations

import re
from urllib.parse import urljoin

from ..parsing.normalize import ED2K_RE, MAGNET_RE, URL_RE, detect_pan_type

# 常见搜索 URL 模板，{q} 会被替换成 URL 编码后的查询词。
# 覆盖 WordPress / Discuz / DedeCMS / 帝国CMS / 自研等常见形态。
SEARCH_PATTERNS: tuple[str, ...] = (
    "/?s={q}",
    "/search?q={q}",
    "/search?keyword={q}",
    "/search?wd={q}",
    "/search?word={q}",
    "/search/?q={q}",
    "/search/{q}",
    "/so/{q}",
    "/index.php?search={q}",
    "/?keyword={q}",
    "/search.php?mod=forum&srchtxt={q}",
    "/search.php?keyword={q}",
    "/e/search/?searchget=1&tbname=news&keyboard={q}",
    # DataLife Engine（audioz / 4download 等一大批资源站用的就是它）
    "/index.php?do=search&subaction=search&story={q}",
    "/?do=search&subaction=search&story={q}",
    # MacCMS / 苹果 CMS —— 中文影视站的事实标准，之前完全没有，导致影视类全军覆没
    "/vodsearch/-------------.html?wd={q}",
    "/index.php/vod/search.html?wd={q}",
    "/index.php/vod/search/wd/{q}.html",
    "/vodsearch.html?wd={q}",
    "/search.php?searchword={q}",
    # 其他常见形态
    "/search.php?q={q}",
    "/find?q={q}",
    "/search?query={q}",
    "/?search={q}",
    "/search/{q}.html",
    "/search/{q}/",
)

# 探测用的"一定有结果"的高频词，按站点语言/领域分组
PROBE_TERMS: dict[str, list[str]] = {
    "zh": ["微信", "电影", "教程"],
    "en": ["download", "windows", "audio"],
}

_SKIP_PATH = (
    # 静态资源
    "/static/", "/assets/", "/css/", "/js/", "/img/", "/images/", "/uploads/",
    "/templates/", "/fonts/", "/media/",
    # WordPress / 常见 CMS 自身页面
    "/wp-content/", "/wp-includes/", "/wp-json", "/wp-admin", "/wp-login",
    "/xmlrpc", "/comments", "/category/", "/tag/", "/author/", "/page/",
    "/feed", "/rss", "/sitemap",
    # 站点功能页
    "/about", "/contact", "/privacy", "/terms", "/dmca", "/disclaimer",
    "/login", "/register/", "/logout", "/search", "/user/", "/member/",
    "/cart", "/checkout", "/my-account", "/faq", "/help",
    # 插件/模板目录
    "/plugin/", "/plugins/", "/template/", "/themes/", "/engine/",
)
# 像内容详情页的路径：数字 ID、.html 结尾、常见栏目、或 WP 风格 slug（多段连字符）；
# 用 (?!//) 排除协议相对链接 href="//other.host/123.html"，避免生成 https://host//... 畸形正则。
_DETAIL_RE = re.compile(r'href="(?:https?://[^/"]+)?((?!//)/[^"#?]{3,})"')
# WordPress 风格 slug，允许一层栏目前缀：
#   /amazound-ppg-storm-for-kontakt/   （无前缀）
#   /comic/santi-huanchuangweilai      （/comic 前缀）—— 之前只认单段，漏掉一大批站
_SLUG_RE = re.compile(r"^/(?:[a-z0-9_-]+/)?[a-z0-9]+(?:[-_][a-z0-9]+){1,}/?$")

_PH_DIGIT = "\x01"
_PH_WORD = "\x02"
_EXT_RE = re.compile(r"\.(html?|php|aspx?|jsp)$")

_HREF_RE = re.compile(r'href="([^"]{4,300})"')
# 直接可下载的**文档/种子**后缀。
# 学术与电子书领域的"资源"就是 PDF/EPUB 本身，不是网盘链接 ——
# 只认网盘/磁力会把 libgen、Gutenberg、Standard Ebooks 这类全判成"无产出"。
# 故意不收 .zip/.rar/.exe：太泛（任何软件站的下载按钮都是），会把误报放回来。
_DOC_EXT_RE = re.compile(
    r"\.(?:pdf|epub|mobi|azw3|djvu|fb2|cbz|cbr|torrent)(?:[?#\"'<>]|$)", re.I
)

_FORM_RE = re.compile(r"<form\b[^>]*>(.*?)</form>", re.I | re.S)
_FORM_ACTION_RE = re.compile(r'action\s*=\s*["\']([^"\']*)["\']', re.I)
_FORM_METHOD_RE = re.compile(r'method\s*=\s*["\']?(\w+)', re.I)


def count_result_links(html: str) -> int:
    """粗略数出页面里"像内容详情页"的站内链接数量。

    这是探测器的核心判据，必须认得几种常见永久链接形态：
      * /12345.html（DedeCMS / 帝国CMS）
      * /archives/1234（Hexo / Typecho）
      * /amazound-ppg-storm-for-kontakt/（WordPress slug）
    """
    seen: set[str] = set()
    for path in _DETAIL_RE.findall(html):
        low = path.lower()
        if any(bad in low for bad in _SKIP_PATH):
            continue
        is_detail = (
            bool(re.search(r"/\d{3,}", path))
            or low.endswith((".html", ".htm"))
            or bool(re.search(r"/(?:post|article|archives?|thread|read|book|game|movie|music|download)/", low))
            or bool(_SLUG_RE.match(low))
        )
        if is_detail:
            seen.add(path)
    return len(seen)


def _path_shape(path: str) -> str | None:
    r"""把一条详情页路径压成"形状"正则，例如：
        /bilibilispxzq.html   -> /[a-z0-9-]+\.html
        /15884.html           -> /\d+\.html
        /amazound-ppg-storm/  -> /[a-z0-9-]+/
        /archives/1234        -> /archives/\d+

    必须**一次分词**：先替换数字再替换单词，第二次会把第一次插入的
    "[a-z0-9-]+" 里的字母又匹配一遍，产出 "[a-z0-9-]+\[a-z0-9-]++-..." 这种垃圾。
    所以用占位符，最后统一还原。
    """
    low = path.lower().split("?")[0].split("#")[0]
    if "//" in low or "/+/" in low or "-+/" in low:
        return None
    if any(bad in low for bad in _SKIP_PATH):
        return None

    # 文件后缀单独拆出来，避免 ".html" 被当成普通单词
    ext = ""
    m = _EXT_RE.search(low)
    if m:
        ext = re.escape(m.group(0))
        low = low[: m.start()]

    # 顺序很重要：**先替换单词**（[a-z0-9_-] 里已含数字，整条 slug 会变成一个占位符），
    # 再替换剩下的纯数字。反过来的话 "omnisphere-3-omnisphere-3" 会被数字切断成碎片。
    tmp = re.sub(r"[a-z][a-z0-9_-]*", _PH_WORD, low)
    tmp = re.sub(r"\d+", _PH_DIGIT, tmp)
    if _PH_DIGIT not in tmp and _PH_WORD not in tmp:
        return None
    # 带 % 的是 URL 编码残留（dmhy 的搜索参数会漏进路径），不是可用模式
    if "%" in tmp:
        return None

    out: list[str] = []
    for ch in tmp:
        if ch == _PH_DIGIT:
            out.append(r"\d+")
        elif ch == _PH_WORD:
            # 必须含下划线：实测 dmhy 的 slug 是 725310_Fushigi_Yugi_TV_1989...
            # 少了 _ 会在第一个下划线处断掉，整条正则匹配不到任何详情页
            out.append("[a-z0-9_-]+")
        else:
            out.append(re.escape(ch))
    shape = "".join(out) + ext
    if (
        not shape
        or "//" in shape
        or "/+/" in shape
        or r"/\+/" in shape
        or r"\-\+/" in shape
        or re.search(r"(?<!\\)\+{2,}", shape)
    ):
        return None
    try:
        re.compile(shape)
    except re.error:
        return None
    return shape


def _detail_likeness(shape: str) -> int:
    """给形状打个"像不像内容详情页"的分。

    只按出现次数排序是不够的：搜索词命中少时，页面会被导航/分类链接主导。
    实测 dmhy 搜"微信"只有 5 条结果，最常见形状是分类列表
    （/topics/list/sort_id/2），真正的详情页
    （/topics/view/725310_Fushigi_Yugi_TV_OVA_2025_11_12.html）排不进前二 ——
    于是被判成"没有网盘链接"。
    """
    score = 0
    if ".html" in shape or ".htm" in shape or ".php" in shape:
        score += 3  # 详情页常带文件后缀
    if "_" in shape:
        score += 2  # 详情页 slug 常有下划线（dmhy 就是）
    if r"\d" in shape:
        score += 1  # 通常带 ID
    if shape.count("/") >= 4:
        score += 1  # 层级更深，更像具体条目
    return score


def derive_result_candidates(html: str, base: str, top: int = 3) -> list[str]:
    """返回**多个**详情页正则候选，按"像不像详情页"再按出现次数排序。

    为什么要多个：页面上"最常见的形状"未必是详情页，多个候选各自试一下
    产出，取最高的那个，比赌一个稳得多。
    """
    shapes: dict[str, int] = {}
    for path in _DETAIL_RE.findall(html):
        shape = _path_shape(path)
        if shape:
            shapes[shape] = shapes.get(shape, 0) + 1
    host = re.escape(base.replace("https://", "").replace("http://", "").rstrip("/"))
    ranked = sorted(
        shapes.items(),
        key=lambda kv: (-_detail_likeness(kv[0]), -kv[1], kv[0]),
    )
    return [f"https://{host}{shape}" for shape, _ in ranked[:top]]


def derive_result_re(html: str, base: str) -> str:
    """从搜索结果页自动推导"详情页链接"的正则。

    探测器能找出可用的搜索 URL，但没有这个正则，站点就用不了 ——
    没有它等于目录建不起来。做法是统计页面上详情链接的"形状"出现次数，
    取最常见的那个形状作为正则。
    """
    shapes: dict[str, int] = {}
    for path in _DETAIL_RE.findall(html):
        shape = _path_shape(path)
        if shape:
            shapes[shape] = shapes.get(shape, 0) + 1
    if not shapes:
        return ""
    best = max(shapes.items(), key=lambda kv: kv[1])[0]
    host = re.escape(base.replace("https://", "").replace("http://", "").rstrip("/"))
    return f"https://{host}{best}"


def count_share_links(html: str) -> int:
    """数一数页面里有几条**可用的资源链接**：网盘 / 磁力 / 直接文档。

    这是探测器的第二道闸门，比"能搜出结果"重要得多：
    实测 ikanbot / rytv 是在线播放站、assrt 是字幕站 —— 搜索完全正常，
    但详情页里根本没有网盘链接，收进目录纯属占位浪费请求。
    """
    found: set[str] = set()
    for raw in URL_RE.findall(html):
        url = raw.rstrip("。，、；;!！?？'\"")
        if detect_pan_type(url).value != "other":
            found.add(url)
        elif _DOC_EXT_RE.search(url):
            found.add(url)
    for m in MAGNET_RE.findall(html):
        found.add(m)
    if "ed2k://" in html.lower():
        for m in ED2K_RE.findall(html):
            found.add(m)
    # 相对形式的文档链接（libgen / Gutenberg 等常给 /ebooks/xxx.epub 这种）
    for href in _HREF_RE.findall(html):
        if _DOC_EXT_RE.search(href):
            found.add(href)
    return len(found)


def detect_search_forms(html: str, base: str) -> list[str]:
    r"""从页面里的**搜索表单**直接读出搜索 URL 模板。

    比猜模板通用得多：任何有站内搜索的网站都必然有一个 <form>，
    而它的 action + input name 就是准确的搜索 URL。
    实测 Gutenberg 是 /ebooks/search/?query=、libgen 是 /index.php?req=、
    Standard Ebooks 是 /ebooks?query= —— 猜是猜不到的。

    返回形如 "https://host/path?query={q}" 的候选（只取 GET 表单）。
    """
    out: list[str] = []
    for form_html, attrs in ((m.group(1), m.group(0)) for m in _FORM_RE.finditer(html)):
        method = _FORM_METHOD_RE.search(attrs)
        if method and method.group(1).lower() != "get":
            continue  # POST 表单没法用 URL 模板表达
        action_m = _FORM_ACTION_RE.search(attrs)
        action = action_m.group(1) if action_m else ""
        # 表单里第一个文本类输入框的名字就是查询参数
        name = None
        for inp in re.finditer(r"<input\b[^>]*>", form_html, re.I):
            tag = inp.group(0)
            if re.search(
                r'type\s*=\s*["\']?(?:hidden|submit|button|checkbox|radio|file|image)',
                tag,
                re.I,
            ):
                continue
            nm = re.search(r'name\s*=\s*["\']([^"\']+)["\']', tag, re.I)
            if nm:
                name = nm.group(1)
                break
        if not name:
            continue
        url = urljoin(base.rstrip("/") + "/", action) if action else base.rstrip("/") + "/"
        sep = "&" if "?" in url else "?"
        template = f"{url}{sep}{name}={{q}}"
        if template not in out:
            out.append(template)
    return out


def extract_detail_urls(html: str, result_re: str, base: str = "") -> list[str]:
    """从搜索页里挑出详情页 URL —— **绝对与相对 href 都要认**。

    实测踩过：derive_result_re 产出的正则是 "https://host/xxx" 形式，
    但很多站的搜索结果页用的是相对 href（href="/comic/xxx"），
    于是两边都匹配不到，站点被误判为"没有结果"。
    """
    out: list[str] = []
    try:
        pattern = re.compile(result_re, re.I)
    except re.error:
        return out

    for raw in pattern.findall(html):
        url = raw if isinstance(raw, str) else raw[0]
        url = url.rstrip("。，、；;!！?？'\"")
        if url and url not in out:
            out.append(url)

    # 相对形式：把正则的 scheme://host 前缀去掉再匹配一次
    path_re_src = re.sub(r"^https?://[^/]+", "", result_re)
    if path_re_src and path_re_src != result_re and base:
        try:
            path_re = re.compile(path_re_src, re.I)
        except re.error:
            return out
        for raw in path_re.findall(html):
            path = raw if isinstance(raw, str) else raw[0]
            path = path.rstrip("。，、；;!！?？'\"")
            if not path:
                continue
            url = urljoin(base, path)
            if url not in out:
                out.append(url)
    return out


__all__ = [
    "PROBE_TERMS",
    "SEARCH_PATTERNS",
    "count_result_links",
    "count_share_links",
    "derive_result_candidates",
    "derive_result_re",
    "detect_search_forms",
    "extract_detail_urls",
]
