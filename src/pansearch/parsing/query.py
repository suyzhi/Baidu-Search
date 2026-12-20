"""查询词规范化：主题词与画质、格式等修饰词分开处理，以及内联查询操作符解析。"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache

from ..core.models import PanType
from .t2s import t2s as _builtin_t2s

# 简繁归一：默认走内置零依赖 OpenCC 词表引擎（~23 KB 压缩内嵌、懒加载、C 级零分配快路径），
# 免去启动时导入 opencc-purepy 产生的 ~30 MB 常驻内存与 ~40 ms 启动开销。
# 保留 _T2S 兼容属性（若外部/测试显式替换 _T2S 为带 .convert() 的对象，仍会被尊重）。
_T2S: object | None = None

_FW_MAP = {chr(c): unicodedata.normalize("NFKC", chr(c)) for c in range(0xFF01, 0xFF5F)}
_FW_MAP["\u3000"] = " "
_FW_MAP["\u2026"] = "..."
_FW_RE = re.compile(r"[\uff01-\uff5e\u3000\u2026]")
_FW_GET = _FW_MAP.__getitem__


def _fw_repl(m: re.Match[str]) -> str:
    return _FW_GET(m.group(0))


def _fast_nfkc(text: str) -> str:
    """常见中文全角标点/省略号走 3 区间 C 正则快路径，再由 unicodedata.is_normalized 兜底精确等价 NFKC。"""
    if unicodedata.is_normalized("NFKC", text):
        return text
    if _FW_RE.search(text):
        text = _FW_RE.sub(_fw_repl, text)
        if unicodedata.is_normalized("NFKC", text):
            return text
    return unicodedata.normalize("NFKC", text)

# 分隔符：空白 + 中英文标点 / 引号 / 括号。
# 用户经常把标题原样粘进来（“三体”、"三体"、「沙丘」、《三体》全集、三体!），
# 标点若留在检索词里，`LIKE '%"三体"%'` 和各源的子串匹配都会 0 命中 ——
# 表现出来就是"搜什么都搜不到"。
# 注意**不要**把 "+" "#" 当分隔符：C++ / C# 是完整词。
_SEPARATORS = (
    r"\s,，、/|·:：;；!！?？.。…—–～~"
    r"()（）\[\]【】{}｛｝<>《》〈〉「」『』"
    r"“”‘’\"'`^_-"
)
_SPLIT = re.compile(f"[{_SEPARATORS}]+")

# 零宽 / 不可见格式字符（从网页或聊天里粘贴时经常混进来）
_INVISIBLE_RE = re.compile(
    r"[\u00ad\u180e\u200b-\u200f\u2028\u2029\u202a-\u202e\u2060-\u2064\ufeff]"
)

# ---- 检索词角色（轻量查询理解）----
# 主题词：真正界定"搜什么"的内容词（沙丘 / MATLAB / 三体）。
# 限定词：画质 / 介质 / 格式（4K / 蓝光 / epub），只说明"要哪个版本"。
# 通用词：动作 / 平台 / 泛化词（破解 / 下载 / 合集 / 网盘）。
#
# 为什么要分层：BM25 靠 IDF 自动压低"破解"这类几乎每条消息都出现的高频词
# （IDF→0，对排序几乎无贡献）。我们没有倒排词频索引，就用一份小而准的通用词表
# 做等价处理 —— 主题词只从内容词里取。
# 实测「MATLAB 破解」曾把电视剧《河神之渡阴》排到第一，只因正文里出现过"破解"：
# 破解被当成主题词命中 → relevance 0.725。分层后主题词只剩 matlab，立刻沉底。
QUALIFIERS = frozenset({
    "4k", "8k", "2160p", "1080p", "720p", "hd", "hdr", "hdr10", "dv",
    "杜比", "dolby", "atmos", "全景声", "高码", "高码率", "remux", "原盘",
    "蓝光", "bluray", "webrip", "webdl", "bdrip", "hdtv",
    "中字", "中文字幕", "字幕", "国语", "粤语", "双语", "简中", "繁中", "内嵌",
    "全集", "完整版", "完结", "未删减", "导演剪辑版", "加长版", "高清", "超清",
    "无损", "hires", "hi-res", "母带", "原抓", "整轨", "分轨",
    "pdf", "epub", "mobi", "azw3", "txt", "flac", "wav", "ape", "dsd",
    "mp3", "mp4", "mkv", "iso", "电子书",
})

GENERIC = frozenset({
    # 动作 / 状态
    "破解", "破解版", "激活", "激活版", "注册机", "绿色版", "便携版", "免安装",
    "免安装版", "安装包", "安装", "安装版", "硬盘版", "下载", "下载版",
    "在线", "观看", "播放", "免费", "免费版", "分享", "整理", "更新", "最新",
    # 平台 / 载体
    "网盘", "云盘", "百度", "百度网盘", "夸克", "阿里云盘", "115", "迅雷",
    "天翼", "磁力", "链接", "提取码", "密码",
    # 泛化容器 / 版本词
    "资源", "合集", "整合包", "教程", "教学", "网课", "课程", "视频", "音频",
    "软件", "版本", "版", "中文", "中文版", "汉化", "汉化版", "官方", "官方版",
    "正式版", "旗舰版", "专业版", "高清版", "手机版", "电脑版", "安卓版",
    # 课程级别 / 学习资料类（只说明"什么难度/什么形式"，不界定主题）
    "零基础", "入门", "初级", "中级", "高级", "进阶", "基础", "自学", "全套",
    "从零", "系统", "教材", "讲义", "课件", "真题", "题库", "笔记", "资料",
    "习题", "答案", "考点", "精讲",
})

# 兼容旧名：凡"不是主题词"的都算 MODIFIERS
MODIFIERS = QUALIFIERS | GENERIC

# 可以被剥离的通用词素：只取**长且无歧义**的通用/容器/版本/垂类词。
# 故意不含 hd / dv / 4k / pdf 这类两三字母缩写 —— 它们是 hdmi、dvr 等真词的前缀，
# 剥了会把「HDMI」切成 hd+mi。
_PEELABLE = GENERIC | {
    "全集", "完整版", "完结", "未删减", "导演剪辑版", "加长版",
    "蓝光", "原盘", "中字", "中文字幕", "字幕", "电子书", "高清", "超清",
    "无损", "小说", "漫画", "电影", "电视剧", "专辑", "原声", "歌曲",
}
_MORPHEMES = tuple(sorted((m for m in _PEELABLE if len(m) >= 2), key=len, reverse=True))
# 预编译前后缀锚定正则：将 O(100) Python startswith/endswith 循环压成单次 C 正则匹配（提速 ~8x）
_LEAD_MORPHEME_RE = re.compile("^(?:" + "|".join(re.escape(m) for m in _MORPHEMES) + ")")
_TAIL_MORPHEME_REV_RE = re.compile("^(?:" + "|".join(re.escape(m[::-1]) for m in _MORPHEMES) + ")")
# 紧贴在中文词末尾的清晰度 / 季数尾巴（如 "沙丘4K" / "庆余年第二季" / "三体1080p"）
_CJK_TAIL_RE = re.compile(
    r"(?<=[\u4e00-\u9fff])(?:4k|8k|2160p|1080p|720p|第[一二两三四五六七八九十百零〇\d]+季)$",
    re.I,
)


def _segment(token: str) -> list[str]:
    """把 token 前后的通用词素与中文粘连后缀剥下来：
    AutoCAD破解版 -> [AutoCAD, 破解版]，周杰伦无损 -> [周杰伦, 无损]，沙丘4K -> [沙丘, 4K]。

    只在两侧都能剥出**非空主干**（≥2 字符）时才剥，避免把
    「115」「4K」「全集」「轻小说」「HDMI」等词拆坏。
    """
    if len(token) < 4 or token.casefold() in MODIFIERS:
        return [token]
    lead: list[str] = []
    rest = token
    while len(rest) >= 4:
        m = _LEAD_MORPHEME_RE.match(rest)
        if not m:
            break
        if len(rest) - m.end() >= 2:
            lead.append(m.group(0))
            rest = rest[m.end():]
            continue
        # 极少数情况（如长词素剩 1 字，但更短词素可剩 ≥2 字）回退精确循环
        matched_shorter = False
        for cand in _MORPHEMES:
            if len(cand) < m.end() and rest.startswith(cand) and len(rest) - len(cand) >= 2:
                lead.append(cand)
                rest = rest[len(cand):]
                matched_shorter = True
                break
        if not matched_shorter:
            break

    tail: list[str] = []
    while len(rest) >= 4:
        m = _TAIL_MORPHEME_REV_RE.match(rest[::-1])
        if m:
            if len(rest) - m.end() >= 2:
                tail.insert(0, m.group(0)[::-1])
                rest = rest[:-m.end()]
                continue
            matched_shorter = False
            for cand in _MORPHEMES:
                if len(cand) < m.end() and rest.endswith(cand) and len(rest) - len(cand) >= 2:
                    tail.insert(0, cand)
                    rest = rest[:-len(cand)]
                    matched_shorter = True
                    break
            if matched_shorter:
                continue
        tm = _CJK_TAIL_RE.search(rest)
        if tm and tm.start() >= 2:
            tail.insert(0, tm.group(0))
            rest = rest[:tm.start()]
            continue
        break
    return [*lead, rest, *tail] if rest else [*lead, *tail]


def _t2s_raw(text: str) -> str:
    if not text or text.isascii():
        return text
    if _T2S is not None:
        try:
            return _T2S.convert(text)
        except Exception:  # noqa: BLE001
            return text
    return _builtin_t2s(text)


@lru_cache(maxsize=512)
def _t2s(text: str) -> str:
    return _t2s_raw(text)


def normalize_text_uncached(text: str) -> str:
    """无缓存版 normalize_text：供长正文摘要偏移映射使用，避免大文本污染全局 LRU 缓存。"""
    s = str(text)
    if s.isascii():
        return s.lower().strip()
    cleaned = _INVISIBLE_RE.sub("", s)
    folded = _t2s_raw(cleaned)
    folded = _fast_nfkc(folded)
    return folded.casefold().strip()


@lru_cache(maxsize=8192)
def normalize_text(text: str) -> str:
    """繁→简 + NFKC 归一 + 去不可见字符 + 大小写折叠。"""
    s = str(text)
    if s.isascii():
        return s.lower().strip()
    cleaned = _INVISIBLE_RE.sub("", s)
    folded = _t2s(cleaned)
    folded = _fast_nfkc(folded)
    return folded.casefold().strip()


@lru_cache(maxsize=2048)
def _split_query(query: str) -> tuple[str, ...]:
    """把查询切成词（保留原始大小写），丢掉纯标点碎片。

    保留大小写是为了补搜词展示/检索更自然（"Dune" 不该变成 "dune"）；
    真正比较匹配时统一走 normalize_text。
    无空格连写的通用词素会被剥开（见 _segment），否则「AutoCAD破解版」整串
    会被当成一个主题词，等于没分层。
    """
    raw = str(query)
    if raw.isascii():
        text = raw.strip()
    else:
        text = _fast_nfkc(_t2s(_INVISIBLE_RE.sub("", raw))).strip()
    out: list[str] = []
    for token in _SPLIT.split(text):
        if not token or not any(ch.isalnum() for ch in token):
            continue
        out.extend(_segment(token))
    return tuple(t for t in out if t and any(ch.isalnum() for ch in t))


def split_query(query: str) -> list[str]:
    # 缓存只保存不可变对象，调用方修改返回列表不会污染后续查询。
    return list(_split_query(query))


# 这些词描述资源类别；有具体名称时不能独自决定相关性。
_CATEGORIES = frozenset({
    "电影", "电视剧", "剧集", "专辑", "歌曲", "漫画", "合成器", "音源",
    "小说", "论文", "作品集", "素材", "素材包", "模型", "插件", "预设", "preset",
    "修复版", "最终季", "剧场版", "三部曲", "纯音乐",
})
_SEASON = re.compile(r"(?:第[一二两三四五六七八九十百零〇\d]+季|s\d{1,2})$")
_SEASON_CN_RE = re.compile(r"^第([一二两三四五六七八九十百零〇\d]+)季$")
_SEASON_EN_RE = re.compile(r"^s(\d{1,2})$")
_CN_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_CN_UNITS = {"十": 10, "百": 100}


def _parse_cn_int(text: str) -> int | None:
    if not text:
        return None
    if text.isdigit():
        n = int(text)
        return n if n > 0 else None
    total = 0
    current = 0
    has_digit = False
    last_unit = 1000
    for ch in text:
        if ch in _CN_DIGITS:
            if has_digit and current != 0:
                return None
            current = _CN_DIGITS[ch]
            has_digit = True
        elif ch in _CN_UNITS:
            unit = _CN_UNITS[ch]
            if unit >= last_unit:
                return None
            if not has_digit:
                if unit == 10:
                    current = 1
                else:
                    return None
            elif current == 0:
                return None
            total += current * unit
            current = 0
            has_digit = False
            last_unit = unit
        else:
            return None
    total += current
    return total if total > 0 else None


def season_number(token: str) -> int | None:
    """把「第二季」「第2季」「S02」「s2」等季数写法归一为正整数；非季数词返回 None。"""
    norm = normalize_text(token)
    if not norm:
        return None
    m = _SEASON_EN_RE.fullmatch(norm)
    if m:
        n = int(m.group(1))
        return n if n > 0 else None
    m = _SEASON_CN_RE.fullmatch(norm)
    if m:
        return _parse_cn_int(m.group(1))
    return None


@dataclass(frozen=True)
class QueryInfo:
    terms: tuple[str, ...]
    subjects: tuple[str, ...]
    required: tuple[str, ...]


@lru_cache(maxsize=2048)
def query_info(query: str) -> QueryInfo:
    terms = tuple(dict.fromkeys(t.casefold() for t in _split_query(query)))
    subjects = tuple(t for t in terms if t not in MODIFIERS and not t.isdigit())
    required = tuple(t for t in subjects if t not in _CATEGORIES and not _SEASON.fullmatch(t))
    return QueryInfo(terms, subjects, required or subjects)


def query_terms(query: str) -> list[str]:
    return list(query_info(query).terms)


def subject_terms(query: str) -> list[str]:
    """主题词 = 去掉限定词、通用词和纯数字后剩下的内容词。

    全部被过滤时返回空列表 —— 调用方应回退到 query_terms（例如查询本身就是
    「4K」「下载」「网课」这种词）。
    """
    return list(query_info(query).subjects)


def analyze(query: str) -> dict[str, list[str]]:
    """把查询拆成主题词 / 限定词 / 通用词 / 数字，便于排序和排查。"""
    terms = query_terms(query)
    return {
        "subjects": subject_terms(query),
        "qualifiers": [t for t in terms if t in QUALIFIERS],
        "generic": [t for t in terms if t in GENERIC],
        "numbers": [t for t in terms if t.isdigit()],
    }


@lru_cache(maxsize=4096)
def has_informative_subject(norm_text: str) -> bool:
    """快速判断一段已归一化的标题是否包含至少一个实质主题词（非纯修饰词/纯数字）。

    供 confidently_irrelevant 使用：遇到第一个非修饰词立刻短路返回 True，
    避免对 300 字长标题运行完整的 query_info() 分词与全部词素剥离。
    """
    if not norm_text:
        return False
    for token in _SPLIT.split(norm_text):
        if not token or token.isdigit() or token in MODIFIERS:
            continue
        if not any(ch.isalnum() for ch in token):
            continue
        if len(token) < 4:
            return True
        for seg in _segment(token):
            low = seg.casefold()
            if low and not low.isdigit() and low not in MODIFIERS and any(ch.isalnum() for ch in low):
                return True
    return False


_URL_STRIP_RE = re.compile(r"https?://\S+|magnet:\?\S+")
_PWD_PARAM_STRIP_RE = re.compile(r"[?&](?:pwd|password|code|public)=[^\s]+")


def strip_url_noise(norm: str) -> str:
    """剥离正文里已小写的 URL 与提取码查询串（URL 片段不能作为标题/词匹配证据）。"""
    if "http" in norm or "magnet:" in norm:
        norm = _URL_STRIP_RE.sub(" ", norm)
    if "=" in norm and ("?" in norm or "&" in norm):
        norm = _PWD_PARAM_STRIP_RE.sub(" ", norm)
    return norm


@lru_cache(maxsize=8192)
def matching_text(text: str) -> str:
    """URL 和提取码不是标题证据，例如链接末尾的 c# 不能命中 C# 教程。"""
    return strip_url_noise(normalize_text(text)).strip()


# ---- 标题/正文结构切分与合集清单识别（准确度核心）----
# TG/论坛资源帖普遍遵循「标题/名称 ... 描述/简介/说明/介绍：...」或「片名 #标签 #标签 主演: ...」结构；
# 把主标题与描述正文分开，防止“上古卷轴5 说明：新增类似《刺客信条》机制”或“斗破苍穹 主演：李沁…”劫持前排。
_BODY_SPLIT_RE = re.compile(
    r"(?:^|\s|[|｜/·•])"
    r"(?:"
    r"(?:[📝📜📚📖💬🙂📌✨🔥⭐️🌟]*\s*)?"
    r"(?:资料介绍|内容简介|内容介绍|剧情简介|故事简介|资源简介|资源描述|详细介绍|"
    r"描述|简介|说明|介绍|剧情|标签|tags?|豆瓣(?:评分)?|tmdb评分)\s*[:：]"
    r"|(?:(?:#[^\s#]{1,12}\s+){2,})"
    r")",
    re.I,
)
_HEAD_DECOR_RE = re.compile(
    r"^[\s\U00010000-\U0010ffff\u2600-\u27bf\ufe0f•·\-—–_=|｜:：/\\!！?？▎▌▍]+"
)
_HEAD_DATE_RE = re.compile(r"^(?:\d{1,2}月\d{1,2}日|\d{4}[-/.]\d{1,2}[-/.]\d{1,2})\s*")
_HEAD_LABEL_RE = re.compile(
    r"^(?:学习资料|资源名称|资源名|名称简介|电影名|影片名|作品名|专辑名|文件名|电视剧|电影|剧集|动漫|动画|小说|软件|游戏|名称|片名|剧名|书名|资源|标题)"
    r"\s*[:：|｜]\s*"
)
_HEAD_BRACKET_TAG_RE = re.compile(r"^(?:【([^】]{1,18})】|\[([^\]]{1,18})\])\s*")
_HEAD_KEEP_TAG_RE = re.compile(r"(?:4k|8k|2160p|1080p|720p|remux|hdr|rj\d{6,8})", re.I)
_HEAD_QUOTES_RE = re.compile(r"^[《「『\"'“‘]+")
_CATALOG_ITEM_RE = re.compile(r"(?:^|\s)(\d{1,3})\s*[.、)）]\s+")
_HEAD_QUOTE_CHARS = frozenset("《「『\"'“‘")


@lru_cache(maxsize=4096)
def split_headline_body(norm_text: str) -> tuple[str, str]:
    """把已归一化的资源文本切成 (主标题 headline, 描述正文 body)。

    若文本不含结构化描述分隔符，则整串作为 headline、body 为空串。
    """
    if not norm_text:
        return "", ""
    if ":" not in norm_text and "：" not in norm_text and "#" not in norm_text:
        return norm_text, ""
    m = _BODY_SPLIT_RE.search(norm_text)
    if m and m.start() >= 2:
        return norm_text[: m.start()].strip(), norm_text[m.start() :].strip()
    return norm_text, ""


@lru_cache(maxsize=4096)
def clean_headline(headline: str) -> str:
    """剥离 TG 模板前缀（日期 / emoji / 名称： / 标题： / 媒体标签 / 装饰括号），暴露真正作品名。"""
    text = headline.strip()
    if not text:
        return ""
    for _ in range(6):
        prev = text
        c0 = text[0]
        if not ((c0.isascii() and c0.isalnum()) or "\u3400" <= c0 <= "\u9fff"):
            text = _HEAD_DECOR_RE.sub("", text)
            if not text:
                break
            c0 = text[0]
        if c0.isdigit():
            text = _HEAD_DATE_RE.sub("", text)
            if not text:
                break
            c0 = text[0]
            if not ((c0.isascii() and c0.isalnum()) or "\u3400" <= c0 <= "\u9fff"):
                text = _HEAD_DECOR_RE.sub("", text)
                if not text:
                    break
                c0 = text[0]
        head_probe = text[:12]
        if ":" in head_probe or "：" in head_probe or "|" in head_probe or "｜" in head_probe:
            text = _HEAD_LABEL_RE.sub("", text)
            if not text:
                break
            c0 = text[0]
        if c0 in ("【", "["):
            bm = _HEAD_BRACKET_TAG_RE.match(text)
            if bm:
                inner = (bm.group(1) or bm.group(2) or "").strip()
                rest = text[bm.end() :].strip()
                if len(rest) >= 2 and not _HEAD_KEEP_TAG_RE.search(inner):
                    text = rest
                    c0 = text[0]
        if c0 in _HEAD_QUOTE_CHARS:
            text = _HEAD_QUOTES_RE.sub("", text)
        text = text.strip()
        if not text or text == prev:
            break
    return text


@lru_cache(maxsize=4096)
def catalog_items(norm_text: str) -> tuple[str, ...]:
    """检测编号大合集清单（`1. 片A 2. 片B 3. 片C 4. 片D ...`），拆成逐条子项。

    仅当编号项 ≥ 4 条且编号基本递增时判定为大合集清单，避免误伤单部作品里的版本号/分卷。
    """
    if not norm_text or len(norm_text) < 20:
        return ()
    if "." not in norm_text and "、" not in norm_text and ")" not in norm_text and "）" not in norm_text:
        return ()
    matches = list(_CATALOG_ITEM_RE.finditer(norm_text))
    if len(matches) < 4:
        return ()
    nums = [int(m.group(1)) for m in matches]
    # 确认是连续/递增的条目编号（至少 3 次递增且起始编号不大），排除年份/集数误判
    inc = sum(1 for a, b in zip(nums, nums[1:]) if 0 < b - a <= 3)
    if inc < 3:
        return ()
    items: list[str] = []
    for i, m in enumerate(matches):
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(norm_text)
        seg = norm_text[start:end].strip()
        if seg:
            items.append(seg)
    return tuple(items) if len(items) >= 4 else ()


@lru_cache(maxsize=1024)
def _term_pattern(term: str) -> re.Pattern:
    if re.search(r"[\u3400-\u9fff]", term):
        # 与索引一致，中文名称里的标点/空白不改变名称。
        pattern = f"[{_SEPARATORS}]*".join(re.escape(ch) for ch in term)
        if term[-1:].isdigit():
            pattern += r"(?!\d)"
        return re.compile(pattern)
    if re.fullmatch(r"[a-z][a-z0-9+#]*", term):
        # 保留 Serum2 版本后缀，C / C++ / C# 则分别匹配。
        return re.compile(r"(?<![a-z0-9])" + re.escape(term) + r"(?![a-z+#])")
    return re.compile(re.escape(term))


@lru_cache(maxsize=256)
def _modifier_pattern(term: str) -> re.Pattern[str]:
    """纯 ASCII 修饰词边界正则：避免 dv→DVD、hd→HDMI、ape→paper、wav→waves、iso→episode，
    同时保留 4kHDR / 4kDV / 2160pHDR 等常见连写。"""
    if term in ("4k", "8k", "2160p", "1080p", "720p"):
        return re.compile(
            r"(?<![a-z0-9])"
            + re.escape(term)
            + r"(?:(?![a-z0-9+#])|(?=(?:hdr(?:10)?|dv|sdr|uhd|remux|hq)(?![a-z0-9+#])))"
        )
    if term == "hdr":
        return re.compile(r"(?<![a-z0-9])(?:4k|8k|2160p|1080p)?hdr(?:10\+?)?(?![a-z0-9+#])")
    if term == "hdr10":
        return re.compile(r"(?<![a-z0-9])(?:4k|8k|2160p|1080p)?hdr10(?![a-z0-9#])")
    if term == "dv":
        return re.compile(r"(?<![a-z0-9])(?:4k|8k|2160p|1080p)?dv(?![a-z0-9+#])")
    return re.compile(r"(?<![a-z0-9])" + re.escape(term) + r"(?![a-z0-9+#])")


def term_present_norm(norm_text: str, norm_term: str) -> bool:
    """对已通过 matching_text / normalize_text 归一化的文本与词项做快速匹配，避免重复繁简转换。"""
    if not norm_term or not norm_text:
        return False
    if norm_term in MODIFIERS:
        if norm_term.isascii():
            return (norm_term in norm_text) and bool(_modifier_pattern(norm_term).search(norm_text))
        return norm_term in norm_text
    if norm_term.isascii():
        if norm_term not in norm_text:
            return False
        return bool(_term_pattern(norm_term).search(norm_text))
    # 非 ASCII（主要为中文词）：_term_pattern 允许字间插分隔符，故首尾字必在文中；
    # 无数字后缀时原文直接包含整词即必命中，首字不在文中即必不命中，免去 90%+ 正则调用。
    if not norm_term[-1].isdigit() and norm_term in norm_text:
        return True
    if norm_term[0] not in norm_text or norm_term[-1] not in norm_text:
        return False
    return bool(_term_pattern(norm_term).search(norm_text))


def term_present(text: str, term: str) -> bool:
    return term_present_norm(matching_text(text), normalize_text(term))


# ---- 内联查询操作符（-exclude / "exact phrase" / pan: / -pan: / fmt: / ext: / after:）----
_PAN_ALIASES: dict[str, PanType] = {
    "baidu": PanType.BAIDU,
    "quark": PanType.QUARK,
    "aliyun": PanType.ALIYUN,
    "xunlei": PanType.XUNLEI,
    "tianyi": PanType.TIANYI,
    "uc": PanType.UC,
    "123": PanType.P123,
    "115": PanType.P115,
    "pikpak": PanType.PIKPAK,
    "mobile": PanType.MOBILE,
    "guangya": PanType.GUANGYA,
    "lanzou": PanType.LANZOU,
    "ctfile": PanType.CTFILE,
    "doc": PanType.DOC,
    "kdocs": PanType.DOC,
    "gdrive": PanType.GDRIVE,
    "onedrive": PanType.ONEDRIVE,
    "mega": PanType.MEGA,
    "ed2k": PanType.ED2K,
    "magnet": PanType.MAGNET,
    "direct": PanType.DIRECT,
    # 常用简写与中文别名（全部简体小写）
    "bd": PanType.BAIDU,
    "百度": PanType.BAIDU,
    "百度网盘": PanType.BAIDU,
    "度盘": PanType.BAIDU,
    "qk": PanType.QUARK,
    "夸克": PanType.QUARK,
    "夸克网盘": PanType.QUARK,
    "ali": PanType.ALIYUN,
    "alipan": PanType.ALIYUN,
    "阿里": PanType.ALIYUN,
    "阿里云": PanType.ALIYUN,
    "阿里云盘": PanType.ALIYUN,
    "xl": PanType.XUNLEI,
    "迅雷": PanType.XUNLEI,
    "迅雷云盘": PanType.XUNLEI,
    "迅雷网盘": PanType.XUNLEI,
    "189": PanType.TIANYI,
    "天翼": PanType.TIANYI,
    "天翼云": PanType.TIANYI,
    "天翼云盘": PanType.TIANYI,
    "uc网盘": PanType.UC,
    "123pan": PanType.P123,
    "p123": PanType.P123,
    "123网盘": PanType.P123,
    "123云盘": PanType.P123,
    "115pan": PanType.P115,
    "p115": PanType.P115,
    "115网盘": PanType.P115,
    "139": PanType.MOBILE,
    "移动": PanType.MOBILE,
    "移动云盘": PanType.MOBILE,
    "和彩云": PanType.MOBILE,
    "光鸭": PanType.GUANGYA,
    "光鸭云盘": PanType.GUANGYA,
    "蓝奏": PanType.LANZOU,
    "蓝奏云": PanType.LANZOU,
    "城通": PanType.CTFILE,
    "城通网盘": PanType.CTFILE,
    "文档": PanType.DOC,
    "在线文档": PanType.DOC,
    "金山文档": PanType.DOC,
    "腾讯文档": PanType.DOC,
    "google": PanType.GDRIVE,
    "谷歌网盘": PanType.GDRIVE,
    "谷歌云盘": PanType.GDRIVE,
    "gd": PanType.GDRIVE,
    "1drv": PanType.ONEDRIVE,
    "微软网盘": PanType.ONEDRIVE,
    "电驴": PanType.ED2K,
    "bt": PanType.MAGNET,
    "磁力": PanType.MAGNET,
    "磁力链接": PanType.MAGNET,
    "直链": PanType.DIRECT,
    "直链资源": PanType.DIRECT,
}

# 按空白切分，同时完整保留独立的 "..." / -"..." 引号短语；保证所有非空白字符无一遗漏
_QUERY_TOKEN_RE = re.compile(r'(?<!\S)(?:(?:-"[^"]*"|"[^"]*")(?=\s|$)|\S+)')
_OP_RE = re.compile(r"^(-?)(pan|fmt|ext|after)[:：](.*)$", re.I)
_AFTER_DATE_RE = re.compile(r"^(\d{4})(?:-(\d{1,2})(?:-(\d{1,2}))?)?$")
_PHRASE_WORD_SPLIT = re.compile(r"[\s,，、/|·:：;；]+")
_EXCLUDE_STRIP = ",，、;；!！?？.。()（）[]【】{}｛｝<>《》〈〉「」『』\"'“”‘’"


@dataclass(frozen=True)
class ParsedQuery:
    raw: str
    positive: str
    excludes: tuple[str, ...] = ()
    exact_phrases: tuple[str, ...] = ()
    include_pans: tuple[PanType, ...] = ()
    exclude_pans: tuple[PanType, ...] = ()
    required_formats: tuple[str, ...] = ()
    after_date: datetime | None = None


def _parse_pan_list(val: str) -> list[PanType] | None:
    if not val:
        return None
    parts = [p.strip() for p in re.split(r"[,，、]", val)]
    if not parts or any(not p for p in parts):
        return None
    resolved: list[PanType] = []
    for p in parts:
        pan = _PAN_ALIASES.get(normalize_text(p))
        if pan is None:
            return None
        if pan not in resolved:
            resolved.append(pan)
    return resolved


def _parse_format_list(val: str) -> list[str] | None:
    if not val:
        return None
    parts = [p.strip() for p in re.split(r"[,，、]", val)]
    if not parts or any(not p for p in parts):
        return None
    resolved: list[str] = []
    for p in parts:
        norm = normalize_text(p).lstrip(".")
        if not norm or not any(ch.isalnum() for ch in norm):
            return None
        if norm not in resolved:
            resolved.append(norm)
    return resolved


def _parse_after_date(val: str) -> datetime | None:
    m = _AFTER_DATE_RE.fullmatch(val.strip())
    if not m:
        return None
    year = int(m.group(1))
    month = int(m.group(2)) if m.group(2) is not None else 1
    day = int(m.group(3)) if m.group(3) is not None else 1
    if not (1900 <= year <= 2100):
        return None
    try:
        return datetime(year, month, day, tzinfo=timezone.utc)
    except ValueError:
        return None


def _append_unique(items: list, value) -> None:
    if value not in items:
        items.append(value)


@lru_cache(maxsize=1024)
def parse_query(raw: str) -> ParsedQuery:
    """解析内联搜索操作符，同时保持全部普通查询 100% 向后兼容。

    支持：
      -term            排除词（仅在串首或空白后触发，sci-hub / hi-res / web-dl 不受影响）
      -"exact phrase"  排除短语
      "exact phrase"   精确短语（仅当包含 ≥2 个词时保留约束；单词 "三体" 自动去引号进入 positive）
      pan:baidu,quark  限定网盘（支持 百度/夸克/阿里/迅雷/磁力 等别名；含无效网盘名时保留原文）
      -pan:magnet      排除网盘
      fmt:4k / ext:epub 限定格式/画质/扩展名
      after:YYYY[-MM[-DD]]  UTC 时间下限
    """
    raw_str = "" if raw is None else str(raw)
    cleaned = _INVISIBLE_RE.sub("", raw_str).strip()
    if not cleaned:
        return ParsedQuery(raw=raw_str, positive="")

    pos_tokens: list[str] = []
    excludes: list[str] = []
    exact_phrases: list[str] = []
    include_pans: list[PanType] = []
    exclude_pans: list[PanType] = []
    required_formats: list[str] = []
    after_date: datetime | None = None

    for m in _QUERY_TOKEN_RE.finditer(cleaned):
        tok = m.group(0)

        # -"excluded phrase"
        if tok.startswith('-"') and tok.endswith('"') and len(tok) >= 3:
            inner = tok[2:-1].strip()
            norm = " ".join(normalize_text(inner).split())
            if norm and any(ch.isalnum() for ch in norm):
                _append_unique(excludes, norm)
            continue

        # "exact phrase" vs single-word pasted "三体"
        if tok.startswith('"') and tok.endswith('"') and len(tok) >= 2:
            inner = tok[1:-1].strip()
            if not inner:
                continue
            words = [w for w in _PHRASE_WORD_SPLIT.split(inner) if w and any(ch.isalnum() for ch in w)]
            if len(words) >= 2:
                norm = " ".join(normalize_text(inner).split())
                if norm:
                    _append_unique(exact_phrases, norm)
            pos_tokens.append(inner)
            continue

        # pan: / -pan: / fmt: / ext: / after:
        op_m = _OP_RE.fullmatch(tok)
        if op_m:
            neg = bool(op_m.group(1))
            op = op_m.group(2).lower()
            val = op_m.group(3).strip()
            if op == "pan":
                pans = _parse_pan_list(val)
                if pans:
                    target = exclude_pans if neg else include_pans
                    for pan in pans:
                        _append_unique(target, pan)
                    continue
                pos_tokens.append(tok)
                continue
            if op in ("fmt", "ext") and not neg:
                fmts = _parse_format_list(val)
                if fmts:
                    for fmt in fmts:
                        _append_unique(required_formats, fmt)
                    continue
                pos_tokens.append(tok)
                continue
            if op == "after" and not neg:
                dt = _parse_after_date(val)
                if dt is not None:
                    after_date = dt if after_date is None else max(after_date, dt)
                    continue
                pos_tokens.append(tok)
                continue
            pos_tokens.append(tok)
            continue

        # -term（此时已保证位于串首或空白之后）
        if tok.startswith("-") and len(tok) > 1:
            candidate = tok[1:].strip(_EXCLUDE_STRIP)
            norm = normalize_text(candidate)
            if norm and any(ch.isalnum() for ch in norm):
                _append_unique(excludes, norm)
                continue
            pos_tokens.append(tok)
            continue

        pos_tokens.append(tok)

    return ParsedQuery(
        raw=raw_str,
        positive=" ".join(pos_tokens),
        excludes=tuple(excludes),
        exact_phrases=tuple(exact_phrases),
        include_pans=tuple(include_pans),
        exclude_pans=tuple(exclude_pans),
        required_formats=tuple(required_formats),
        after_date=after_date,
    )
