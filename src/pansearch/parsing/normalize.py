"""链接 / 提取码的识别、抽取、归一化。

支持百度网盘的四种链接形态，以及 `pwd=` / `提取码:` / `#xxxx` 等多种提取码写法。
"""

from __future__ import annotations

import re
from urllib.parse import SplitResult, parse_qs, unquote, urlsplit

from ..core.models import PanType

# urlsplit 对某些畸形 URL 会抛 ValueError，而 URL 来自外部数据（聚合引擎的 JSON、
# 抓到的页面），不能让它把整批结果带走。典型触发：netloc 里有全角字符
#   http://|file|电影：2026.mkv|2260
#   -> ValueError: netloc '|file|电影：2026.mkv|2260' contains invalid characters
#      under NFKC normalization
_EMPTY_SPLIT = SplitResult(scheme="", netloc="", path="", query="", fragment="")
_SCHEME_RE = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.\-]*)://(.*)$", re.S)


def safe_urlsplit(url: str) -> SplitResult:
    """永不抛异常的 urlsplit。解析失败时退化为"整串当作 path"。"""
    if not isinstance(url, str):
        return _EMPTY_SPLIT
    try:
        return urlsplit(url)
    except ValueError:
        m = _SCHEME_RE.match(url)
        if m:
            return SplitResult(scheme=m.group(1), netloc="", path=m.group(2),
                               query="", fragment="")
        return SplitResult(scheme="", netloc="", path=url, query="", fragment="")


def safe_hostname(url: str) -> str:
    """永不抛异常地取 hostname（小写）。畸形 URL 返回空串。"""
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""

# 域名 → 网盘类型（按先后顺序匹配后缀）
_HOST_RULES: list[tuple[str, PanType]] = [
    ("pan.baidu.com", PanType.BAIDU),
    ("yun.baidu.com", PanType.BAIDU),
    ("eyun.baidu.com", PanType.BAIDU),
    ("pan.quark.cn", PanType.QUARK),
    ("alipan.com", PanType.ALIYUN),
    ("aliyundrive.com", PanType.ALIYUN),
    ("115cdn.com", PanType.P115),
    ("115.com", PanType.P115),
    ("anxia.com", PanType.P115),
    ("pan.xunlei.com", PanType.XUNLEI),
    ("cloud.189.cn", PanType.TIANYI),
    ("123pan.com", PanType.P123),
    ("123912.com", PanType.P123),
    ("123684.com", PanType.P123),
    ("123865.com", PanType.P123),
    ("drive.uc.cn", PanType.UC),
    ("mypikpak.com", PanType.PIKPAK),
    ("pikpak.me", PanType.PIKPAK),
    # 直链资源（API 来源）：文献 / 漫画 / 公版书。
    # 学术与漫画爬页面基本爬不到（JS 渲染/反爬），但 arXiv / Crossref / OpenAlex /
    # MangaDex 都有公开 API —— 把这些结果当一等资源收进来，
    # 否则这两个垂直领域永远是空的。
    ("arxiv.org", PanType.DIRECT),
    ("doi.org", PanType.DIRECT),
    ("openalex.org", PanType.DIRECT),
    ("crossref.org", PanType.DIRECT),
    ("mangadex.org", PanType.DIRECT),
    ("gutenberg.org", PanType.DIRECT),
    ("standardebooks.org", PanType.DIRECT),
    ("openlibrary.org", PanType.DIRECT),
    ("libgen.", PanType.DIRECT),
    ("sci-hub.", PanType.DIRECT),
]

PWD_KEYWORDS = (
    r"(?:pwd|passwd|password|passcode|code|提取码|提取碼|访问码|訪問碼|"
    r"提取密码|訪問密碼|访问密码|密码|密碼)"
)

# 带关键词的提取码：pwd=abcd / 提取码: abcd / 密码 abcd
PWD_RE = re.compile(
    rf"{PWD_KEYWORDS}\s*(?:是|为|：|:|＝|=)?\s*[「『\"'（(【\[]?\s*([A-Za-z0-9]{{4}})\b",
    re.I,
)
# 裸的括号提取码：（abcd）
BARE_PWD_RE = re.compile(r"[（(【\[]\s*([A-Za-z0-9]{4})\s*[）)】\]]")
# url 里的 query / fragment 形态
URL_PWD_RE = re.compile(r"[?&#](?:pwd|password|passwd|pwd=)=?([A-Za-z0-9]{4})\b", re.I)
# 分享链接本体（含 URL 编码形态）
# 字符类排除：全角标点、各类括号引号，以及**所有中日韩字符**
#   —— 否则 "https://drive.uc.cn/s/xxx我用夸克" 会把中文吃进 URL，产出坏链接
URL_RE = re.compile(
    r"https?://[^\s\"'<>()（）【】「」『』《》，,、。；;：:！!？?\]\[{}|\\^`"
    r"\u4e00-\u9fff\u3400-\u4dbf\u3000-\u303f\uff00-\uffef]+"
)

# 裸域名形态的网盘分享链（**没有 http:// 前缀**）：
#   "链接：pan.baidu.com/s/1abcdef 提取码：abcd"
# B 站评论、贴吧楼中楼、TG 消息里大量这样写，而 URL_RE 只认带协议的形态，
# 于是这部分链接此前一条都抽不出来（实测某视频置顶评论里的百度链就是这样漏掉的）。
# 只认已知网盘域名：放开成"任意域名/路径"会把 "www.bilibili.com/video/BV1xx"
# 这类正文一起吞进来，噪声远大于收益。
BARE_PAN_HOSTS = tuple(h for h, _ in _HOST_RULES if not h.endswith("."))
BARE_PAN_RE = re.compile(
    rf"(?<![\w.@/-])((?:{'|'.join(re.escape(h) for h in BARE_PAN_HOSTS)})/"
    r"[^\s\"'<>()（）【】「」『』《》，,、。；;：:！!？?\]\[{}|\\^`"
    r"\u4e00-\u9fff\u3400-\u4dbf\u3000-\u303f\uff00-\uffef]+)",
    re.I,
)

# 磁力链接：它没有 http(s):// 前缀，URL_RE 匹配不到 ——
# 所以之前所有磁力都只来自 PanSou 的 JSON，从页面/消息正文里一个都抽不出来。
# VST 音源、软件、影视的分享大量走磁力，必须单独抽。
MAGNET_RE = re.compile(
    r"magnet:\?xt=urn:btih:[A-Za-z0-9]{32,40}(?:&[^\s\"'<>()（）【】「」『』《》，,、。；;\]\[]+)*",
    re.I,
)
# 需要"分享路径"校验的网盘类型（磁力/直链/未知类型不做这个判断）
_SHARE_TYPED = frozenset({
    PanType.BAIDU, PanType.QUARK, PanType.ALIYUN, PanType.XUNLEI,
    PanType.TIANYI, PanType.UC, PanType.P123, PanType.P115, PanType.PIKPAK,
})

BAIDU_SURL_RE = re.compile(r"pan\.baidu\.com/s/([A-Za-z0-9_-]+)", re.I)
BAIDU_SURL_ENCODED_RE = re.compile(r"pan\.baidu\.com(?:%2F|/)s(?:%2F|/)([A-Za-z0-9_-]+)", re.I)


# 网盘域名下的"分享路径"形态。网盘主站域名也会出现在登录 / 客户端下载 / 推广链接里，
# 实测（关键词「三体」，B 环抓到的内容页上）：
#   auth.aliyundrive.com / www.aliyundrive.com/applink / member.aliyundrive.com /
#   open.aliyundrive.com  —— 一次查询就带进 10 条"阿里云盘"噪声，全是假资源。
_SHARE_PATH_RE = re.compile(r"^/(?:s|t|share)(?:/|$)", re.I)


def looks_like_share(pan_type: "PanType", url: str) -> bool:
    """该 URL 是不是**分享入口**（而不是网盘主站/登录/下载页）。

    判据故意放宽：路径以 /s、/t、/share 开头、路径里出现 share、或 query 带
    surl / shareid / sharelink 都算；只有"网盘域名 + 无分享特征的路径"才拦掉。
    """
    if pan_type not in _SHARE_TYPED:
        return True
    parsed = safe_urlsplit(url)
    path = parsed.path or ""
    if _SHARE_PATH_RE.match(path) or "share" in path.lower():
        return True
    if path.rstrip("/") == "" and not parsed.query:
        return False
    qs = parse_qs(parsed.query)
    return any(k in qs for k in ("surl", "shareid", "sharelink"))


def detect_pan_type(url: str) -> PanType:
    """从 URL 判断网盘类型。"""
    if url.startswith("magnet:"):
        return PanType.MAGNET
    host = safe_hostname(url)
    if not host:
        return PanType.OTHER
    for suffix, pan in _HOST_RULES:
        if suffix.endswith("."):
            # 前缀式规则：域名是轮换的（libgen.is / .li / .rs、sci-hub.se / .st / .ru），
            # 没法逐个列举。注意不能走下面的 host.endswith("." + suffix) ——
            # 那要求 host 里出现 ".libgen."，永远匹配不到，这些链接会被静默丢掉。
            if host.startswith(suffix) or f".{suffix}" in host:
                return pan
        elif host == suffix or host.endswith("." + suffix):
            return pan
    return PanType.OTHER


def find_pwd(text: str) -> str | None:
    """从一段文本里找提取码。"""
    if not text:
        return None
    m = PWD_RE.search(text)
    if m:
        return m.group(1)
    m = BARE_PWD_RE.search(text)
    if m:
        return m.group(1)
    return None


def pwd_from_url(url: str) -> str | None:
    """从链接自身取提取码：?pwd=xxxx / #xxxx"""
    m = URL_PWD_RE.search(url)
    if m:
        return m.group(1)
    frag = safe_urlsplit(url).fragment
    if frag and re.fullmatch(r"[A-Za-z0-9]{4}", frag):
        return frag
    qs = parse_qs(safe_urlsplit(url).query)
    for k in ("pwd", "password", "passwd", "code"):
        v = qs.get(k)
        if v and re.fullmatch(r"[A-Za-z0-9]{4}", v[0]):
            return v[0]
    return None


def parse_baidu(url: str) -> tuple[str | None, str | None]:
    """把百度网盘链接拆成 (surl, pwd)。

    支持的形态：
      /s/1AbCdEf?pwd=1234      -> ("1AbCdEf", "1234")
      /s/1AbCdEf#1234          -> ("1AbCdEf", "1234")
      /share/init?surl=1AbCdEf -> ("1AbCdEf", None)
      /share/link?shareid=..   -> (None, None)   # 需请求才能解析，保留原 url
      URL 编码形态             -> 解码后同上
    """
    decoded = unquote(url)
    pwd = pwd_from_url(decoded)

    m = BAIDU_SURL_RE.search(decoded) or BAIDU_SURL_ENCODED_RE.search(url)
    if m:
        return m.group(1), pwd

    qs = parse_qs(safe_urlsplit(decoded).query)
    surl = (qs.get("surl") or [None])[0]
    if surl:
        return surl, pwd
    return None, pwd


def strip_leading_one(surl: str) -> str:
    """百度 API 的 surl 参数要去掉开头那个 '1'（实测关键坑）。"""
    return surl[1:] if surl.startswith("1") and len(surl) > 1 else surl


def _strip_magnet_dn(url: str) -> str:
    """磁力链接只去掉 dn（显示名），保留 tr= 等 tracker 参数。

    原实现是 `url.split("&dn=")[0]`：只要 dn 不在末尾（btsearch 抓到的行里
    "…&dn=xxx&tr=udp://…" 是常态），dn 后面的所有 tracker 都会被一起截掉。
    展示上看不出问题，但"复制链接"拿去下载时会丢掉一批能加速连接的节点。
    只删 dn 是因为它按来源各不相同（同一资源在不同站点的 dn 不一样），
    而 tracker 是**可用性**信息，不属于归一化该抹平的差异。
    """
    prefix, sep, query = url.partition("?")
    if not sep:
        return url
    kept = [p for p in query.split("&") if p and not p.lower().startswith("dn=")]
    return f"{prefix}?{'&'.join(kept)}" if kept else prefix


def normalize_url(pan_type: PanType, url: str, surl: str | None, pwd: str | None) -> str:
    """归一化出用于展示/去重的标准链接。"""
    if pan_type is PanType.BAIDU and surl:
        return f"https://pan.baidu.com/s/{surl}"
    if pan_type is PanType.MAGNET:
        return _strip_magnet_dn(url)
    parsed = safe_urlsplit(url)
    if parsed.scheme and parsed.netloc:
        # 去掉跟踪参数，保留路径
        return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
    return url


def resource_key(pan_type: PanType, url: str, surl: str | None) -> str:
    """分享指纹：同一分享被多个源命中时用于合并。"""
    if pan_type is PanType.BAIDU and surl:
        return f"baidu:{surl}"
    if pan_type is PanType.MAGNET:
        m = re.search(r"btih:([A-Za-z0-9]+)", url)
        if m:
            return f"magnet:{m.group(1).lower()}"
        return f"magnet:{url}"
    parsed = safe_urlsplit(url)
    path = parsed.path.rstrip("/")
    if path:
        return f"{pan_type.value}:{parsed.hostname}{path}"
    return f"{pan_type.value}:{url}"
