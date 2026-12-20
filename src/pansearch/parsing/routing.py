"""查询的垂直领域识别 —— 决定一次搜索该打哪些资源站。

为什么必需：要覆盖"所有领域"就得有几百个站，但一次搜索不可能全打一遍
（几百个站 × 每个几秒 = 分钟级）。所以先判断查询属于哪些垂直领域，
只打相关的站点子集 + 通用站点。

判据是"查询里出现了哪些领域的特征词"，取命中数最高的若干领域；
一个都没命中就退回 general（只打通用站）。
"""

from __future__ import annotations

import re
from functools import lru_cache

from .query import normalize_text

# 各垂直领域的特征词（小写匹配）。中英混排，覆盖常见说法。
VERTICAL_KEYWORDS: dict[str, tuple[str, ...]] = {
    "movie": (
        "电影", "影片", "蓝光", "原盘", "remux", "bdrip", "web-dl", "webdl",
        "1080p", "2160p", "4k", "hdr", "杜比", "dolby", "atmos", "美剧", "英剧",
        "韩剧", "日剧", "剧集", "连续剧", "电视剧", "纪录片", "综艺", "movie", "film",
        "字幕", "中文字幕", "双语字幕", "特效字幕", "subtitle", "subtitles",
    ),
    "anime": (
        "动漫", "番剧", "新番", "漫画", "同人", "ova", "tva", "anime", "manga",
        "轻小说", "galgame", "里番", "剧场版",
    ),
    "music": (
        "音乐", "专辑", "无损", "flac", "wav", "ape", "dsd", "hires", "歌曲",
        "单曲", "ost", "原声", "歌单", "演唱会", "专辑下载", "music", "album",
        "hi-res", "mora", "乐谱", "曲谱", "五线谱", "钢琴谱", "sheet music",
    ),
    "ebook": (
        "电子书", "小说", "图书", "书籍", "教程书", "pdf", "epub", "mobi", "azw3",
        "txt", "ebook", "杂志", "期刊下载", "书单", "阅读",
    ),
    "course": (
        "教程", "课程", "网课", "培训", "教学", "视频教程", "公开课", "训练营",
        "课件", "讲义", "course", "tutorial", "lecture", "考研", "考公", "雅思", "托福",
    ),
    "software": (
        "软件", "破解", "激活", "注册机", "绿色版", "便携版", "免安装", "office",
        "adobe", "photoshop", "windows", "mac", "工具", "效率", "app", "工具包",
        "autocad", "blender", "matlab", "premiere", "after effects", "davinci",
        "jetbrains", "pycharm", "vmware", "parallels",
    ),
    "audio-tool": (
        "vst", "vst3", "音源", "合成器", "采样", "采样包", "鼓组", "kontakt", "serum",
        "omnisphere", "fabfilter", "valhalla", "vital", "massive", "izotope", "ozone",
        "waves", "spitfire", "studio one", "reaper", "宿主", "daw", "cubase",
        "fl studio", "ableton", "logic", "插件", "混音", "母带", "效果器",
        "preset", "音色", "soundbank", "大气合成器",
    ),
    "asmr": (
        "asmr", "音声", "同人音声", "助眠", "哄睡", "耳骚", "耳かき", "耳舐め",
        "舔耳", "掏耳", "耳语", "囁き", "バイノーラル", "binaural", "dlsite",
        "kikoeru", "白噪音", "无人声", "颅内高潮", "奥术魔刃", "催眠音声",
        "声控", "步非烟", "日南", "canan", "macoto", "周防帕特拉",
    ),
    "game": (
        "游戏", "steam", "switch", "ps5", "ps4", "xbox", "汉化", "免安装",
        "模拟器", "rom", "单机", "手游", "游戏下载", "game", "repack",
    ),
    "design": (
        "素材", "模板", "psd", "笔刷", "字体", "设计", "ui", "icon", "mockup",
        "预设", "调色", "ae 模板", "pr 模板", "素材包", "3d模型", "贴图", "材质", "pbr", "svg", "图标",
    ),
    "academic": (
        "论文", "文献", "sci", "sci-hub", "期刊", "arxiv", "知网", "万方",
        "学位", "考研资料", "paper", "journal", "research", "preprint",
        "thesis", "dissertation", "citation", "doi", "study", "scholar",
        "physics", "chemistry", "biology", "mathematics", "machine learning",
        "neural", "quantum", "algorithm",
    ),
    "comic": (
        "漫画", "条漫", "汉化组", "comic", "cbr", "cbz",
        # 英文侧：API（MangaDex）主要靠这些词命中
        "manga", "manhwa", "manhua", "webtoon", "doujin",
    ),
}

# DLsite 作品编号（如 RJ254160 / RJ01234567 / VJ012345）自动命中 asmr 垂类
_DLSITE_CODE_RE = re.compile(r"(?<![a-z0-9])rj\d{6,8}(?![a-z0-9])")

# 通用站永远参与（不挑领域）
GENERAL_VERTICAL = "general"


def _compile_keyword(word: str) -> re.Pattern[str] | None:
    """ASCII 特征词加词边界，防止 ape/mac/rom/ost/ui/daw/ova 在英文词内部误触发；
    CJK 特征词保持子串匹配。"""
    if word == "4k":
        return re.compile(r"(?<![a-z0-9])4k(?=(?:hdr(?:10)?|dv|sdr)?(?![a-z0-9]))")
    if word.isascii():
        return re.compile(r"(?<![a-z0-9])" + re.escape(word) + r"(?![a-z0-9])")
    left = r"(?<![a-z0-9])" if (word[0].isascii() and word[0].isalnum()) else ""
    right = r"(?![a-z0-9])" if (word[-1].isascii() and word[-1].isalnum()) else ""
    if left or right:
        return re.compile(left + re.escape(word) + right)
    return None


@lru_cache(maxsize=1)
def _lowered_keywords() -> dict[str, tuple[tuple[str, int, re.Pattern[str] | None], ...]]:
    """预排序并预编译：长词优先，避免嵌套词重复计分（如 sci-hub 里的 sci、4k hdr 里的 4k）。"""
    out: dict[str, tuple[tuple[str, int, re.Pattern[str] | None], ...]] = {}
    for vertical, words in VERTICAL_KEYWORDS.items():
        entries: list[tuple[str, int, re.Pattern[str] | None]] = []
        for w in words:
            low = normalize_text(w)
            entries.append((low, len(low), _compile_keyword(low)))
        entries.sort(key=lambda x: -x[1])
        out[vertical] = tuple(entries)
    return out


def _find_spans(text: str, word: str, pattern: re.Pattern[str] | None) -> list[tuple[int, int]]:
    if pattern is not None:
        return [(m.start(), m.end()) for m in pattern.finditer(text)]
    spans: list[tuple[int, int]] = []
    start = 0
    step = len(word)
    while True:
        idx = text.find(word, start)
        if idx < 0:
            break
        spans.append((idx, idx + step))
        start = idx + step
    return spans


def _normalize_routing_query(kw: str | None) -> str:
    if not kw:
        return ""
    return " ".join(normalize_text(kw).split())


@lru_cache(maxsize=1024)
def _classify_norm(text: str, max_verticals: int) -> tuple[str, ...]:
    if not text:
        return ()
    scores: dict[str, float] = {}
    for vertical, words in _lowered_keywords().items():
        score = 0.0
        covered: list[tuple[int, int]] = []
        for word, weight, pattern in words:
            if word not in text:
                continue
            spans = _find_spans(text, word, pattern)
            fresh = [
                (s, e)
                for s, e in spans
                if not any(cs <= s and e <= ce for cs, ce in covered)
            ]
            if fresh:
                score += 1.0 + weight / 10.0     # 长词稍微加点权
                covered.extend(fresh)
        if score:
            scores[vertical] = score
    if "rj" in text and _DLSITE_CODE_RE.search(text):
        scores["asmr"] = scores.get("asmr", 0.0) + 2.0
    if not scores:
        return ()
    ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
    return tuple(v for v, _ in ranked[:max_verticals])


def classify(kw: str, *, max_verticals: int = 3) -> list[str]:
    """返回查询命中的垂直领域，按命中强度排序。

    命中强度 = 命中的特征词个数，长词加权（"4k hdr" 比 "4k" 更能说明问题）。
    一个都没命中时返回 []，调用方应只使用通用站点。
    """
    text = _normalize_routing_query(kw)
    if not text:
        return []
    return list(_classify_norm(text, max_verticals))


def keyword_hints(kw: str) -> list[str]:
    """从查询里抽出可用于筛选站内结果的领域特征词（暂时未用于打分，留给后续）。"""
    text = _normalize_routing_query(kw)
    if not text:
        return []
    hits: list[str] = []
    for words in _lowered_keywords().values():
        covered: list[tuple[int, int]] = []
        for word, _, pattern in words:
            spans = _find_spans(text, word, pattern)
            fresh = [
                (s, e)
                for s, e in spans
                if not any(cs <= s and e <= ce for cs, ce in covered)
            ]
            if fresh:
                covered.extend(fresh)
                if word not in hits:
                    hits.append(word)
    return hits


__all__ = ["GENERAL_VERTICAL", "VERTICAL_KEYWORDS", "classify", "keyword_hints"]
