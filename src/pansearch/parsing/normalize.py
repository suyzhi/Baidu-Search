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
_SIMPLE_HOST_RE = re.compile(r"[A-Za-z0-9.-]+")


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
    """永不抛异常地取 hostname（小写）。常见 https://host/path 走 O(1) 字符串切片快路径。"""
    if not isinstance(url, str) or not url:
        return ""
    if url.startswith(("https://", "http://")):
        start = 8 if url[4] == "s" else 7
        slash = url.find("/", start)
        netloc = url[start:] if slash < 0 else url[start:slash]
        if netloc and _SIMPLE_HOST_RE.fullmatch(netloc):
            return netloc.lower()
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
    ("115vod.com", PanType.P115),
    ("anxia.com", PanType.P115),
    ("pan.xunlei.com", PanType.XUNLEI),
    ("cloud.189.cn", PanType.TIANYI),
    ("123pan.com", PanType.P123),
    ("123pan.cn", PanType.P123),
    ("123912.com", PanType.P123),
    ("123684.com", PanType.P123),
    ("123865.com", PanType.P123),
    ("123592.com", PanType.P123),
    ("drive.uc.cn", PanType.UC),
    ("mypikpak.com", PanType.PIKPAK),
    ("pikpak.me", PanType.PIKPAK),
    ("yun.139.com", PanType.MOBILE),
    ("caiyun.139.com", PanType.MOBILE),
    ("guangyapan.com", PanType.GUANGYA),
    ("ctfile.com", PanType.CTFILE),
    ("ctfile.net", PanType.CTFILE),
    ("545c.com", PanType.CTFILE),
    ("72k.us", PanType.CTFILE),
    ("kdocs.cn", PanType.DOC),
    ("docs.qq.com", PanType.DOC),
    ("drive.google.com", PanType.GDRIVE),
    ("1drv.ms", PanType.ONEDRIVE),
    ("onedrive.live.com", PanType.ONEDRIVE),
    ("mega.nz", PanType.MEGA),
    ("mega.co.nz", PanType.MEGA),
    # 直链资源（API 来源）：文献 / 漫画 / ASMR / 公版书 / 开源软件 / 音频素材 / 影视直链。
    # 学术、漫画与 ASMR 爬页面基本爬不到（JS 渲染/反爬），但公开 API 能稳定返回结构化链接 ——
    # 把 config/apis.yaml 的活跃域名同步到这里，避免在 dedupe/extract 层被静默丢弃。
    ("asmr.one", PanType.DIRECT),
    ("asmr-100.com", PanType.DIRECT),
    ("asmr-200.com", PanType.DIRECT),
    ("asmr-300.com", PanType.DIRECT),
    ("dlsite.com", PanType.DIRECT),
    ("freesound.org", PanType.DIRECT),
    ("librivox.org", PanType.DIRECT),
    ("hal.science", PanType.DIRECT),
    ("archives-ouvertes.fr", PanType.DIRECT),
    ("arxiv.org", PanType.DIRECT),
    ("doi.org", PanType.DIRECT),
    ("openalex.org", PanType.DIRECT),
    ("crossref.org", PanType.DIRECT),
    ("mangadex.org", PanType.DIRECT),
    ("gutenberg.org", PanType.DIRECT),
    ("standardebooks.org", PanType.DIRECT),
    ("openlibrary.org", PanType.DIRECT),
    ("doabooks.org", PanType.DIRECT),
    ("oapen.org", PanType.DIRECT),
    ("figshare.com", PanType.DIRECT),
    ("zenodo.org", PanType.DIRECT),
    ("datacite.org", PanType.DIRECT),
    ("archive.org", PanType.DIRECT),
    ("europepmc.org", PanType.DIRECT),
    ("wikisource.org", PanType.DIRECT),
    ("plos.org", PanType.DIRECT),
    ("osf.io", PanType.DIRECT),
    ("doaj.org", PanType.DIRECT),
    ("yts.mx", PanType.DIRECT),
    ("yts.lt", PanType.DIRECT),
    ("ambientcg.com", PanType.DIRECT),
    ("sketchfab.com", PanType.DIRECT),
    ("openverse.org", PanType.DIRECT),
    ("commons.wikimedia.org", PanType.DIRECT),
    ("icon-sets.iconify.design", PanType.DIRECT),
    ("kitsu.io", PanType.DIRECT),
    ("mangaupdates.com", PanType.DIRECT),
    ("imslp.org", PanType.DIRECT),
    ("ccmixter.org", PanType.DIRECT),
    ("audius.co", PanType.DIRECT),
    ("podcasts.apple.com", PanType.DIRECT),
    ("wikibooks.org", PanType.DIRECT),
    ("eric.ed.gov", PanType.DIRECT),
    ("gitlab.com", PanType.DIRECT),
    ("modrinth.com", PanType.DIRECT),
    ("vndb.org", PanType.DIRECT),
    ("assrt.net", PanType.DIRECT),
    ("opensubtitles.org", PanType.DIRECT),
    ("bgm.tv", PanType.DIRECT),
    ("anilist.co", PanType.DIRECT),
    ("flathub.org", PanType.DIRECT),
    ("f-droid.org", PanType.DIRECT),
    ("tvmaze.com", PanType.DIRECT),
    ("huggingface.co", PanType.DIRECT),
    ("modelscope.cn", PanType.DIRECT),
    ("civitai.com", PanType.DIRECT),
    ("npmjs.com", PanType.DIRECT),
    ("crates.io", PanType.DIRECT),
    ("libgen.", PanType.DIRECT),
    ("sci-hub.", PanType.DIRECT),
]
# 蓝奏云域名按单字母后缀轮换（含无后缀的 pan.lanzou.com / lanzou.com + lanzoub..z.com + woozooo.com）
_LANZOU_HOST_RE = re.compile(r"(?:^|\.)(?:lanzou[a-z]?|woozooo)\.com$", re.I)
_EXACT_HOST_MAP: dict[str, PanType] = {h: p for h, p in _HOST_RULES if not h.endswith(".")}
_PREFIX_HOST_RULES: tuple[tuple[str, PanType], ...] = tuple(
    (h, p) for h, p in _HOST_RULES if h.endswith(".")
)
_SUFFIX_HOST_RULES: tuple[tuple[str, str, PanType], ...] = tuple(
    (h, "." + h, p) for h, p in _HOST_RULES if not h.endswith(".")
)

_CJK_PWD_KEYWORDS = (
    r"(?:提取密码|訪問密碼|访问密码|提取码|提取碼|访问码|訪問碼|密码|密碼)"
)
_ASCII_PWD_KEYWORDS = r"(?<![A-Za-z])(?:password|passcode|passwd|pwd)"
PWD_KEYWORDS = rf"(?:{_CJK_PWD_KEYWORDS}|{_ASCII_PWD_KEYWORDS}|(?<![A-Za-z])code)"

_OPEN_WRAP = r"[「『\"'（(【\[]?"
_PWD_SEP_CJK = rf"\s*(?:是|为|：|:|＝|=)?\s*{_OPEN_WRAP}\s*"
_PWD_SEP_ASCII = rf"(?:\s*(?:是|为|：|:|＝|=)\s*{_OPEN_WRAP}\s*|\s+{_OPEN_WRAP}\s*|[「『\"'（(【\[]\s*)"
# 裸 `code` 必须跟显式分隔符（:/：/=/＝），避免误吃 "LeetCode 1024" / "VS Code 2024" / "Source Code 1024"
_PWD_SEP_CODE = rf"\s*(?:：|:|＝|=)\s*{_OPEN_WRAP}\s*"

# 带关键词的提取码：pwd=abcd / 提取码: abcd / 密码 abcd / 提取码:abcd复制这段内容
# 末尾用 (?![A-Za-z0-9]) 而非 \b：Python 3 的 \w 含中文，\b 在 "abcd复制" 处会失配。
PWD_RE = re.compile(
    rf"(?:{_CJK_PWD_KEYWORDS}{_PWD_SEP_CJK}"
    rf"|{_ASCII_PWD_KEYWORDS}{_PWD_SEP_ASCII}"
    rf"|(?<![A-Za-z])code{_PWD_SEP_CODE})"
    r"([A-Za-z0-9]{4})(?![A-Za-z0-9])",
    re.I,
)
# 裸的括号提取码：（abcd）
BARE_PWD_RE = re.compile(r"[（(【\[]\s*([A-Za-z0-9]{4})\s*[）)】\]]")
# 括号里常见但绝不是提取码的 4 位年份 / 音视频格式 / 发布标签（保守拦截）
_YEAR_PWD_RE = re.compile(r"^(?:19\d\d|20[0-3]\d)$")
_NON_PWD_BARE: frozenset[str] = frozenset({
    "flac", "alac", "opus", "mp4a", "ac30", "lpcm", "mpeg", "webm", "avif", "webp",
    "x264", "x265", "h264", "h265", "hevc", "xvid", "divx",
    "1080", "2160", "4320", "720p", "480p", "576p", "hdr1", "bdmv", "hdtv", "webd", "dvdr", "imax", "ntsc",
    "epub", "mobi", "azw3", "djvu", "docx", "xlsx", "pptx", "html", "json", "yaml",
    "vst3", "midi", "amzn", "hmax", "dsnp", "atvp", "dual", "subs", "raws", "full", "demo", "beta", "free",
})
# url 里的 query / fragment 形态
URL_PWD_RE = re.compile(
    r"[?&#](?:pwd|password|passwd|pwd=)=?([A-Za-z0-9]{4})(?![A-Za-z0-9])",
    re.I,
)
# 分享链接本体（含 URL 编码形态）
# 字符类排除：全角标点、各类括号引号，以及**所有中日韩字符**
#   —— 否则 "https://drive.uc.cn/s/xxx我用夸克" 会把中文吃进 URL，产出坏链接
# 注意：允许 ASCII `!` 出现在 URL 内部（Mega `#F!id!key` / OneDrive `1drv.ms/u/s!xxx` 必需），
# 末尾感叹号由抽取层的 `.rstrip("...!...")` 剥离。
URL_RE = re.compile(
    r"https?://[^\s\"'<>()（）【】「」『』《》，,、。；;：:！?？\]\[{}|\\^`"
    r"\u4e00-\u9fff\u3400-\u4dbf\u3000-\u303f\uff00-\uffef]+"
)

# 裸域名形态的网盘分享链（**没有 http:// 前缀**）：
#   "链接：pan.baidu.com/s/1abcdef 提取码：abcd"
# B 站评论、贴吧楼中楼、TG 消息里大量这样写，而 URL_RE 只认带协议的形态，
# 于是这部分链接此前一条都抽不出来（实测某视频置顶评论里的百度链就是这样漏掉的）。
# 只认已知网盘域名：放开成"任意域名/路径"会把 "www.bilibili.com/video/BV1xx"
# 这类正文一起吞进来，噪声远大于收益。
BARE_PAN_HOSTS = tuple(
    dict.fromkeys([*(h for h, _ in _HOST_RULES if not h.endswith(".")), "pan.lanzou.com"])
)
BARE_PAN_RE = re.compile(
    rf"(?<![\w.@/-])((?:{'|'.join(re.escape(h) for h in BARE_PAN_HOSTS)})/"
    r"[^\s\"'<>()（）【】「」『』《》，,、。；;：:！?？\]\[{}|\\^`"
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
# 电驴链接：ed2k://|file|文件名|字节大小|32位MD4哈希|/
ED2K_RE = re.compile(
    r"ed2k://\|file\|[^|\s\"'<>]+\|\d+\|[A-Fa-f0-9]{32}\|(?:/|\|[^\s\"'<>]*/?)",
    re.I,
)
_ED2K_HASH_RE = re.compile(r"\|file\|[^|]+\|\d+\|([A-Fa-f0-9]{32})\|", re.I)
# 需要"分享路径"校验的网盘类型（磁力/电驴/直链/未知类型不做这个判断）
_SHARE_TYPED = frozenset({
    PanType.BAIDU, PanType.QUARK, PanType.ALIYUN, PanType.XUNLEI,
    PanType.TIANYI, PanType.UC, PanType.P123, PanType.P115, PanType.PIKPAK,
    PanType.MOBILE, PanType.GUANGYA, PanType.LANZOU, PanType.CTFILE,
    PanType.DOC, PanType.GDRIVE, PanType.ONEDRIVE, PanType.MEGA,
})

BAIDU_SURL_RE = re.compile(r"(?:pan|yun|eyun)\.baidu\.com/s/([A-Za-z0-9_-]+)", re.I)
BAIDU_SURL_ENCODED_RE = re.compile(r"(?:pan|yun|eyun)\.baidu\.com(?:%2F|/)s(?:%2F|/)([A-Za-z0-9_-]+)", re.I)


# 网盘域名下的"分享路径"形态。网盘主站域名也会出现在登录 / 客户端下载 / 推广链接里，
# 实测（关键词「三体」，B 环抓到的内容页上）：
#   auth.aliyundrive.com / www.aliyundrive.com/applink / member.aliyundrive.com /
#   open.aliyundrive.com  —— 一次查询就带进 10 条"阿里云盘"噪声，全是假资源。
_SHARE_PATH_RE = re.compile(r"^/(?:s|t)/[A-Za-z0-9_-]{3,}", re.I)
_GUANGYA_SHARE_RE = re.compile(r"^/(?:box/)?share/[A-Za-z0-9_-]{3,}", re.I)
_MOBILE_PATH_RE = re.compile(r"^/(?:link|w/i|m/i|m/s)/[A-Za-z0-9_-]+", re.I)
_MOBILE_LINK_ID_RE = re.compile(r"(?:/(?:w|m)/(?:i|s)/|[?&]linkID=|/m/i\?)([A-Za-z0-9_-]{6,})", re.I)
_SHARE_PATH_TRAILING_CJK_RE = re.compile(
    r"^(/+(?:s|t)/[A-Za-z0-9_-]+)(?:(?:%20|\s|[(\[])*(?:%(?:E[2-9A-F]|F[0-4])%[89AB][0-9A-F].*|[^\x00-\x7f].*))$",
    re.I,
)
_TRAILING_NON_ASCII_RE = re.compile(
    r"(?:%20|\s|[(\[])*(?:%(?:E[2-9A-F]|F[0-4])%[89AB][0-9A-F].*|[^\x00-\x7f].*)$",
    re.I,
)
_CTFILE_PATH_RE = re.compile(r"^/(?:f|d|dir|fs|file)/", re.I)
_P123_CUSTOM_SHARE_RE = re.compile(r"^/[^/]+/[A-Za-z0-9_-]{6,}(?:/|$)")
_LANZOU_SHARE_RE = re.compile(r"^/(?:tp/)?[A-Za-z0-9_-]{6,}(?:/|$)")
_LANZOU_NON_SHARE = frozenset({"login", "account", "register", "about", "privacy", "terms", "mydisk"})
_KDOCS_SHARE_RE = re.compile(r"^/l/[A-Za-z0-9_-]{6,}(?:/|$)")
_DOCSQQ_SHARE_RE = re.compile(r"^/(?:doc|sheet|slide|mind|pdf|aio)/[A-Za-z0-9_-]{8,}(?:/|$)", re.I)
_GDRIVE_SHARE_RE = re.compile(
    r"^/(?:file/d/[A-Za-z0-9_-]{10,}|drive/(?:u/\d+/)?folders/[A-Za-z0-9_-]{10,})",
    re.I,
)
_GDRIVE_QUERY_PATHS = frozenset({"/open", "/uc", "/folderview"})
_ONEDRIVE_SHORT_RE = re.compile(r"^/[a-z]/(?:s!|c/)[A-Za-z0-9_!-]{8,}", re.I)
_MEGA_SHARE_PATH_RE = re.compile(r"^/(?:file|folder)/[A-Za-z0-9_-]{6,}", re.I)
_MEGA_ID_RE = re.compile(r"(?:/(?:file|folder)/|#F?!)([A-Za-z0-9_-]{6,})", re.I)


def looks_like_share(pan_type: "PanType", url: str) -> bool:
    """该 URL 是不是**分享入口**（而不是网盘主站/登录/下载页或被省略号截断的残缺链接）。"""
    if pan_type not in _SHARE_TYPED:
        return True
    if not url or url.endswith(("..", "…")) or "…" in url:
        return False
    parsed = safe_urlsplit(url)
    path = parsed.path or ""
    host = (parsed.hostname or "").lower()
    if pan_type is PanType.DOC:
        if host == "kdocs.cn" or host.endswith(".kdocs.cn"):
            return bool(_KDOCS_SHARE_RE.match(path))
        if host == "docs.qq.com" or host.endswith(".docs.qq.com"):
            return bool(_DOCSQQ_SHARE_RE.match(path))
        return False
    if pan_type is PanType.GDRIVE:
        if _GDRIVE_SHARE_RE.match(path):
            return True
        if path.rstrip("/").lower() in _GDRIVE_QUERY_PATHS:
            qs = parse_qs(parsed.query)
            return bool(qs.get("id"))
        return False
    if pan_type is PanType.ONEDRIVE:
        if host == "1drv.ms" or host.endswith(".1drv.ms"):
            return bool(_ONEDRIVE_SHORT_RE.match(path))
        qs = parse_qs(parsed.query)
        return any(k in qs for k in ("resid", "id", "redeem", "authkey")) or path.lower().startswith(("/redir", "/embed"))
    if pan_type is PanType.MEGA:
        if _MEGA_SHARE_PATH_RE.match(path):
            return True
        frag = parsed.fragment or ""
        return bool(frag.startswith(("!", "F!")) and len(frag) >= 8)
    if pan_type is PanType.MOBILE:
        if _MOBILE_LINK_ID_RE.search(url) or _MOBILE_PATH_RE.match(path):
            return True
        if path.lower().startswith("/m/i") and parsed.query:
            return True
        return False
    if pan_type is PanType.TIANYI:
        if re.match(r"^/t/[A-Za-z0-9_-]+", path, re.I):
            return True
        if path.rstrip("/").lower() == "/web/share":
            qs = parse_qs(parsed.query)
            return bool(qs.get("code"))
        return False
    if _SHARE_PATH_RE.match(path):
        return True
    if pan_type is PanType.GUANGYA and _GUANGYA_SHARE_RE.match(path):
        return True
    if pan_type is PanType.P123:
        if ".share." in host and _P123_CUSTOM_SHARE_RE.match(path):
            return True
    elif pan_type is PanType.CTFILE:
        if _CTFILE_PATH_RE.match(path):
            return True
    elif pan_type is PanType.LANZOU:
        seg = path.strip("/").split("/", 1)[0].lower()
        base_seg = seg.split(".", 1)[0]
        if seg and seg not in _LANZOU_NON_SHARE and base_seg not in _LANZOU_NON_SHARE and _LANZOU_SHARE_RE.match(path):
            return True
    if path.rstrip("/") == "" and not parsed.query:
        return False
    qs = parse_qs(parsed.query)
    return any(k in qs for k in ("surl", "shareid", "sharelink", "linkID"))


def _pan_from_host(host: str) -> PanType:
    if not host:
        return PanType.OTHER
    exact = _EXACT_HOST_MAP.get(host)
    if exact is not None:
        return exact
    if "lanzou" in host or "woozooo" in host:
        if _LANZOU_HOST_RE.search(host):
            return PanType.LANZOU
    for _suffix, dot_suffix, pan in _SUFFIX_HOST_RULES:
        if host.endswith(dot_suffix):
            return pan
    for prefix, pan in _PREFIX_HOST_RULES:
        if host.startswith(prefix) or f".{prefix}" in host:
            return pan
    return PanType.OTHER


def detect_pan_type(url: str) -> PanType:
    """从 URL 判断网盘类型。"""
    if not url:
        return PanType.OTHER
    low_prefix = url[:7].lower()
    if low_prefix == "magnet:":
        return PanType.MAGNET
    if low_prefix == "ed2k://":
        return PanType.ED2K
    return _pan_from_host(safe_hostname(url))


_FAST_SKIP_PANS = frozenset({
    PanType.OTHER, PanType.DIRECT, PanType.MEGA, PanType.GDRIVE, PanType.ONEDRIVE, PanType.MOBILE,
})
_BAIDU_CLEAN_SURL_RE = re.compile(r"^/s/([A-Za-z0-9_-]+)$")


def fast_classify_url(url: str) -> tuple[PanType, str | None, str | None, str | None]:
    """单遍解析常见干净网盘 URL，一次返回 (pan_type, surl, key, norm_url)。

    对需要复杂拆解的 URL（含 query/fragment/magnet/非标准主机）返回
    (pan_type, None, None, None)，交由调用方走完整通用路径，行为 100% 一致。
    """
    if not url:
        return PanType.OTHER, None, None, None
    c0 = url[0]
    if c0 == "h" or c0 == "H":
        if (
            url.startswith(("https://", "http://"))
            and "?" not in url
            and "#" not in url
            and "&" not in url
            and "@" not in url
        ):
            start = 8 if url[4] == "s" else 7
            slash = url.find("/", start)
            if slash > start:
                raw_host = url[start:slash]
                if _SIMPLE_HOST_RE.fullmatch(raw_host):
                    host = raw_host.lower()
                    pan = _EXACT_HOST_MAP.get(host)
                    if pan is None:
                        pan = _pan_from_host(host)
                    if pan in _FAST_SKIP_PANS:
                        return pan, None, None, None
                    path = url[slash:].rstrip("/")
                    if "%" in path or not path.isascii():
                        return pan, None, None, None
                    if pan is PanType.BAIDU:
                        m = _BAIDU_CLEAN_SURL_RE.match(path)
                        if m:
                            surl = m.group(1)
                            return pan, surl, f"baidu:{surl}", f"https://pan.baidu.com/s/{surl}"
                        return pan, None, None, None
                    if path:
                        return pan, None, f"{pan.value}:{host}{path}", url
                    return pan, None, None, None
    else:
        low_prefix = url[:7].lower()
        if low_prefix == "magnet:":
            return PanType.MAGNET, None, None, None
        if low_prefix == "ed2k://":
            return PanType.ED2K, None, None, None
    return detect_pan_type(url), None, None, None


def is_bare_pwd(token: str) -> bool:
    """判断括号里的 4 位裸串是否可能是提取码（排除年份与常见媒体/格式标签）。"""
    if not token or len(token) != 4:
        return False
    low = token.lower()
    return low not in _NON_PWD_BARE and not _YEAR_PWD_RE.match(low)


def find_pwd(text: str) -> str | None:
    """从一段文本里找提取码。"""
    if not text:
        return None
    m = PWD_RE.search(text)
    if m:
        return m.group(1)
    for m in BARE_PWD_RE.finditer(text):
        if is_bare_pwd(m.group(1)):
            return m.group(1)
    return None


def pwd_from_url(url: str) -> str | None:
    """从链接自身取提取码：?pwd=xxxx / #xxxx / URL 编码尾随的「（访问码：xxxx）」"""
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
    if "%" in url or not url.isascii():
        sp = safe_urlsplit(url)
        decoded_tail = unquote(f"{sp.path or ''} {sp.query or ''} {sp.fragment or ''}")
        m_tail = PWD_RE.search(decoded_tail)
        if m_tail:
            return m_tail.group(1)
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
        # 百度 /share/init?surl=<bare> 会去掉开头 '1'（如 22 位 token），直接拼 /s/<bare> 会 404
        # 且 shorturlinfo 恒返 errno=2；还原成带 '1' 的完整 surl。
        if not surl.startswith("1") or len(surl) == 22:
            surl = "1" + surl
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
    if pan_type is PanType.ED2K:
        return url
    if pan_type is PanType.MEGA:
        # Mega 的解密密钥位于 #fragment 中，归一化必须保留 fragment，否则链接不可打开
        parsed = safe_urlsplit(url)
        if parsed.scheme and parsed.netloc:
            base = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
            return f"{base}#{parsed.fragment}" if parsed.fragment else base
        return url
    if pan_type is PanType.TIANYI:
        parsed = safe_urlsplit(url)
        if parsed.path.rstrip("/").lower() == "/web/share":
            qs_code = (parse_qs(parsed.query).get("code") or [None])[0]
            if qs_code:
                return f"https://cloud.189.cn/t/{qs_code}"
    if pan_type is PanType.MOBILE:
        # 移动云盘分享标识常位于 #/w/i/<id> fragment 或 ?linkID= query 中，绝不能截断；
        # 但需剥离尾随的 URL 编码/中文提取码尾巴（如「（提取码：xxxx）」与零宽空格）
        parsed = safe_urlsplit(url)
        if parsed.scheme and parsed.netloc:
            path = _TRAILING_NON_ASCII_RE.sub("", parsed.path or "")
            query = _TRAILING_NON_ASCII_RE.sub("", parsed.query or "")
            fragment = _TRAILING_NON_ASCII_RE.sub("", parsed.fragment or "")
            base = f"{parsed.scheme}://{parsed.netloc}{path}"
            if query:
                base = f"{base}?{query}"
            if fragment:
                base = f"{base}#{fragment}"
            return base
        return url
    # 常见干净 URL 快路径：无 query/fragment/百分号编码/非ASCII 时直接返回，省去 urlsplit
    if (
        pan_type not in (PanType.DIRECT, PanType.GDRIVE, PanType.ONEDRIVE)
        and url.startswith(("https://", "http://"))
        and "?" not in url
        and "#" not in url
        and "%" not in url
        and url.isascii()
    ):
        return url
    parsed = safe_urlsplit(url)
    if parsed.scheme and parsed.netloc:
        path = parsed.path
        if pan_type in _SHARE_TYPED and ("%" in path or not path.isascii()):
            m_clean = _SHARE_PATH_TRAILING_CJK_RE.match(path)
            if m_clean:
                path = m_clean.group(1)
        if pan_type in (PanType.DIRECT, PanType.GDRIVE, PanType.ONEDRIVE) and parsed.query:
            # 直链 / GDrive(?id=) / OneDrive(?resid=) 的查询串即资源标识，不能截掉
            return f"{parsed.scheme}://{parsed.netloc}{path}?{parsed.query}"
        # 去掉跟踪参数，保留路径
        return f"{parsed.scheme}://{parsed.netloc}{path}"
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
    if pan_type is PanType.ED2K:
        m = _ED2K_HASH_RE.search(url)
        if m:
            return f"ed2k:{m.group(1).lower()}"
        return f"ed2k:{url}"
    if pan_type is PanType.MEGA:
        m = _MEGA_ID_RE.search(url)
        if m:
            return f"mega:{m.group(1)}"
        return f"mega:{url}"
    if pan_type is PanType.TIANYI:
        parsed_ty = safe_urlsplit(url)
        if parsed_ty.path.rstrip("/").lower() == "/web/share":
            qs_code = (parse_qs(parsed_ty.query).get("code") or [None])[0]
            if qs_code:
                return f"tianyi:cloud.189.cn/t/{qs_code}"
    if pan_type is PanType.MOBILE:
        m_mob = _MOBILE_LINK_ID_RE.search(url)
        if m_mob:
            return f"mobile:{m_mob.group(1)}"
    # 常见干净网盘分享链接快路径（避免反复 urlsplit）
    if (
        pan_type not in (PanType.DIRECT, PanType.GDRIVE, PanType.ONEDRIVE, PanType.MOBILE)
        and url.startswith(("https://", "http://"))
        and "?" not in url
        and "#" not in url
        and "@" not in url
        and "%" not in url
        and url.isascii()
    ):
        start = 8 if url[4] == "s" else 7
        slash = url.find("/", start)
        if slash > start:
            host = url[start:slash]
            if _SIMPLE_HOST_RE.fullmatch(host):
                path = url[slash:].rstrip("/")
                if path:
                    return f"{pan_type.value}:{host.lower()}{path}"
    parsed = safe_urlsplit(url)
    path = parsed.path.rstrip("/")
    if pan_type in _SHARE_TYPED and ("%" in path or not path.isascii()):
        m_clean = _SHARE_PATH_TRAILING_CJK_RE.match(path)
        if m_clean:
            path = m_clean.group(1)
    if pan_type is PanType.GDRIVE:
        m_gd = re.search(r"/(?:file/d|folders)/([A-Za-z0-9_-]{10,})", path, re.I)
        if m_gd:
            return f"gdrive:{m_gd.group(1)}"
        qs_id = (parse_qs(parsed.query).get("id") or [None])[0]
        if qs_id:
            return f"gdrive:{qs_id}"
    if pan_type in (PanType.DIRECT, PanType.ONEDRIVE) and parsed.hostname and parsed.query:
        return f"{pan_type.value}:{parsed.hostname}{path}?{parsed.query}"
    if path:
        return f"{pan_type.value}:{parsed.hostname}{path}"
    return f"{pan_type.value}:{url}"
