"""排序打分：相关性 × 来源权重 × 存活状态 × 新鲜度 + 多源命中加成。"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache

from ..core.config import cfg_float, pan_priority, scoring_cfg
from ..core.models import PanType, Resource, Status
from ..parsing.query import (
    MODIFIERS,
    catalog_items,
    clean_headline,
    has_informative_subject,
    matching_text,
    normalize_text,
    query_info,
    query_terms,
    season_number,
    split_headline_body,
    subject_terms,
    term_present_norm,
)
from ..index.text import term_idf


def _pick_anchor(subjects: list[str]) -> str:
    """多主题词时选"锚点"：**IDF 最高**的那个（最稀有的词最能界定主题）。

    实测反例：「Serum 合成器」里"合成器"也会被当成主题词，于是标题只要出现
    "合成器"（音乐类帖子到处都是）就算相关，前排全是不相关的专辑。
    按 IDF 选锚点后锚点变成罕见的 "serum"，只命中"合成器"的结果直接沉底。
    拿不到 IDF 统计（索引未建 / 词不在语料里）时退回第一个词。
    """
    if not subjects:
        return ""
    if len(subjects) == 1:
        return subjects[0]
    best, best_w = subjects[0], 0.0
    for t in subjects:
        w = term_idf(t)
        if w is not None and w > best_w:
            best, best_w = t, w
    return best


def anchor_term(kw: str) -> str:
    """查询的锚点主题词：没有内容词时退回第一个查询词。"""
    subjects = subject_terms(kw)
    if subjects:
        return _pick_anchor(subjects)
    terms = query_terms(kw)
    return terms[0] if terms else ""


# 纯中文主题词的高精度假复合词后缀黑名单：
# 仅拦截紧贴在主题词末尾、把作品名/概念变成另一具体物理对象/生物/病症的单字名词后缀
# （如「沙丘鹤」「流浪地球仪」），绝不使用白名单误杀合法中文标题续接
# （如「黑神话悟空」「金庸作品全集」「文献管理工具」「黑暗骑士崛起」「深度学习必修课」）。
_PURE_CJK_TERM_RE = re.compile(r"[\u3400-\u9fff]{2,}")
_CJK_FALSE_COMPOUND_SUFFIX = frozenset(
    # 生物物种后缀（鸟类 / 爬行两栖 / 水产 / 节肢，避开龙虎马猫鱼鸟虫象等高频通用字）
    "鹤鹭鹳鸥隼鹞鸢鹈鹕鸬鹚鹦鹉鸵鹂莺鹃鹊"
    "鳄蜥蜴蟒蟾蜍蝾螈鲵鲤鲫鲈鳗鳝鳜鳕鲑鳟鲟鲶鲳鲅鲭鱿蛤蛎蚌蛏"
    "蝎蜈蚣螳螂蝗蝉蚊蝇蚤虱蛾蚕蛆蚓蛭"
    # 仪器 / 物理装置后缀（避开器/机/计/表/镜/灯/箱等高频词素）
    "仪阀泵栓"
    # 植物 / 菌藻类后缀（避开树/木/花/草/果/菌及常见人名用字）
    "藻苔藓蕨蕈"
    # 病理后缀（避开病/毒/炎/症等常见作品名或正常续接字）
    "癌瘤疹癣疮痘痔疝疽痈瘘痫疟"
)
# 标题中的季数表达：第二季 / 第2季 / 第02季 / S02 / S2 / S02E01
_TITLE_SEASON_RE = re.compile(
    r"(?:第[一二两三四五六七八九十百零〇\d]+季|(?<![a-z0-9])s0?(\d{1,2})(?:(?![a-z0-9])|(?=e\d{1,3}(?![a-z0-9]))))",
    re.I,
)
_TERM_SEPARATORS = (
    r"\s,，、/|·:：;；!！?？.。…—–～~"
    r"()（）\[\]【】{}｛｝<>《》〈〉「」『』"
    r"“”‘’\"'`^_-"
)


@lru_cache(maxsize=1024)
def _local_term_pattern(term: str) -> re.Pattern[str]:
    if re.search(r"[\u3400-\u9fff]", term):
        pattern = f"[{_TERM_SEPARATORS}]*".join(re.escape(ch) for ch in term)
        if term[-1:].isdigit():
            pattern += r"(?!\d)"
        return re.compile(pattern)
    if re.fullmatch(r"[a-z][a-z0-9+#]*", term):
        return re.compile(r"(?<![a-z0-9])" + re.escape(term) + r"(?![a-z+#])")
    return re.compile(re.escape(term))


def _allow_follow_for(term: str, terms: tuple[str, ...] | list[str]) -> frozenset[str]:
    return frozenset(t[0] for t in terms if t and t != term)


def _subject_present_norm(
    norm_title: str,
    norm_term: str,
    *,
    allow_follow: frozenset[str] = frozenset(),
) -> bool:
    """已归一化文本上的主题词匹配：避免在热循环里对同一标题重复调用 matching_text / OpenCC。"""
    if not norm_term or not norm_title:
        return False
    if norm_term in MODIFIERS or not _PURE_CJK_TERM_RE.fullmatch(norm_term):
        return term_present_norm(norm_title, norm_term)
    if norm_term[0] not in norm_title or norm_term[-1] not in norm_title:
        return False
    for m in _local_term_pattern(norm_term).finditer(norm_title):
        end = m.end()
        if end >= len(norm_title):
            return True
        nxt = norm_title[end]
        if nxt not in _CJK_FALSE_COMPOUND_SUFFIX or nxt in allow_follow:
            return True
        if nxt == "仪" and norm_title[end : end + 2] == "仪式":
            return True
    return False


def _subject_present(
    title: str,
    term: str,
    *,
    allow_follow: frozenset[str] = frozenset(),
) -> bool:
    """主题词匹配：纯中文主题词仅在紧接假复合词后缀（如「沙丘鹤」「流浪地球仪」）时拒判。"""
    return _subject_present_norm(
        matching_text(title), normalize_text(term), allow_follow=allow_follow
    )


def _title_has_season(title: str, target: int) -> bool:
    """检查标题里是否包含等价季数（第二季 ≡ 第2季 ≡ S02 ≡ S2 ≡ S02E01）。"""
    for m in _TITLE_SEASON_RE.finditer(title):
        if m.group(1) is not None:
            if int(m.group(1)) == target:
                return True
        elif season_number(m.group(0)) == target:
            return True
    return False


@lru_cache(maxsize=512)
def _sequel_pattern(prev: str, digit: str) -> re.Pattern[str]:
    return re.compile(_local_term_pattern(prev).pattern + r"[\s:：._-]*" + re.escape(digit) + r"(?!\d)")


def _sequel_match(title: str, prev: str, digit: str) -> bool:
    return bool(_sequel_pattern(prev, digit).search(title))


_CJK_CHAR_RE = re.compile(r"[\u3400-\u9fff]")
_COLLECTION_CUE_RE = re.compile(
    r"(?:系列|全系列|合集|全集|全套|全\d+部|全\d+册|全\d+季|合辑|打包|整合|大合集)"
)
# 媒体类型等价词表（提升召回准确度，避免「电视连续剧」输给「电视剧」、「2160p」输给「4k」）
_MEDIA_SYNONYMS: dict[str, tuple[str, ...]] = {
    "电视剧": ("剧集", "连续剧", "电视连续剧", "国产剧", "美剧", "日剧", "韩剧", "英剧", "港剧", "台剧"),
    "电影": ("影片", "科幻片", "动作片", "剧情片", "悬疑片", "喜剧片", "爱情片", "动画片"),
    "小说": ("原著", "epub", "mobi", "azw3", "全本"),
    "无损": ("flac", "ape", "wav", "dsd", "alac", "hires", "hi-res", "母带"),
    "4k": ("2160p", "uhd"),
    "漫画": ("manga", "单行本", "日漫", "国漫", "韩漫"),
}
# 质量信号（仅当用户查询未显式要求时触发降权，确保原著/正片/本体稳居前排）
_SPAM_DECOY_PAT = r"(?:求资源|求问|求片|哪里看|有大佬有|广告招租|招代理|抽奖|扫码进群|加群领|点击领取)"
_TRAILER_CLIP_PAT = r"(?:预告片|先导片|定档预告|幕后花絮|几分钟看完|深度解说|速看解说|影视解说|混剪|鬼畜)"
_FANFIC_CUE_PAT = r"(?:同人|穿书|入侵|我编造了|签到|无限流|综漫|诸天|开局|面壁者|系统流|重生之)"
_MOD_LEAK_PAT = r"(?:涩涩mod|mod整合|汉化mod|模组|偷跑|修改器|金手指|存档)"
_SPAM_DECOY_RE = re.compile(_SPAM_DECOY_PAT)
_TRAILER_CLIP_RE = re.compile(_TRAILER_CLIP_PAT)
_FANFIC_CUE_RE = re.compile(_FANFIC_CUE_PAT)
_MOD_LEAK_RE = re.compile(_MOD_LEAK_PAT)
# 单遍合并守卫：95%+ 正常标题不触发任何质量降权信号，单次扫描跳过 4 组独立正则。
_ANY_QUALITY_CUE_RE = re.compile(
    f"(?:{_SPAM_DECOY_PAT}|{_TRAILER_CLIP_PAT}|{_FANFIC_CUE_PAT}|{_MOD_LEAK_PAT})"
)
_AUDIO_BOOK_RE = re.compile(r"(?:有声小说|有声书|广播剧|听书|喜马拉雅|演播|配音)")
_EBOOK_SIGNAL_RE = re.compile(r"(?:电子书|epub|mobi|azw3|pdf|小说|原著|全本|txt)")
_VIDEO_SIGNAL_RE = re.compile(r"(?:电视剧|剧集|连续剧|电影|影片|动画|番剧|4k|2160p|1080p|bluray|remux|mp4|mkv)")
_SEASON_OR_EP_RE = re.compile(r"(?:第?\d+[-~到至]\d+季|全\d+季|全\d+集|第\d+季|s\d{1,2}e\d{1,3})")
_HEAD_EXTRA_STRIP_RE = re.compile(
    r"(?:19\d\d|20[0-3]\d|\d{1,3}集全|全\d{1,3}集|更新至\d+|第\d+[季部册集]|s\d{1,2}(?:e\d{1,3})?|"
    r"4k|8k|2160p|1080p|720p|hdr10\+?|hdr|dv|sdr|remux|bluray|web-?dl|h\.?26[45]|hevc|aac|dts|truehd|"
    r"杜比视界|杜比|全景声|蓝光|原盘|高码率?|内封|内嵌|外挂|中文字幕|中字|简繁|双语|国语|粤语|未删减|完整版|"
    r"全系列|全集|完结|中文版|汉化版|免安装|解压即玩|完全版|终极版|绿色版|破解版|激活版|无损|母带|"
    r"flac|wav|ape|mp3|mp4|mkv|epub|mobi|pdf|txt|zip|rar|7z|"
    r"(?:百度|夸克|阿里|迅雷|天翼|移动|光鸭|115|123)?(?:网盘|云盘)|蓝奏云|资源|分享|"
    r"[\W_\d]+)"
)
_TEXT_WANT_TERMS = frozenset({"小说", "电子书", "epub", "mobi", "azw3", "pdf", "txt"})
_AUDIO_WANT_TERMS = frozenset({"有声", "有声小说", "广播剧", "听书", "音频", "无损", "专辑", "歌曲", "asmr", "音声"})
_VIDEO_WANT_TERMS = frozenset({"电影", "电视剧", "剧集", "番剧", "动漫", "4k", "2160p", "1080p", "蓝光", "remux"})
_ASCII_PHRASE_MAX_GAP = 32
_SEASON_MAX_GAP = 65
_ORDINAL_CLAUSE_RE = re.compile(r"^第?[一二两三四五六七八九十百零〇\d]+[部季集章卷篇话回]$")


@dataclass(frozen=True, slots=True)
class _TermSpec:
    term: str
    kind: int  # 0=year4, 1=sequel_digit, 2=season, 3=pure_cjk_subject, 4=generic
    pattern: re.Pattern[str] | None
    alt_pattern: re.Pattern[str] | None
    flag: bool
    season: int | None
    allow_follow: frozenset[str]
    synonyms: tuple[str, ...] | None


@dataclass(frozen=True, slots=True)
class _QueryPlan:
    terms: tuple[str, ...]
    required: tuple[str, ...]
    allow_map: dict[str, frozenset[str]]
    has_cjk_required: bool
    is_ascii_multiword: bool
    first_subj: str | None
    term_specs: tuple[_TermSpec, ...]
    wants_text: bool
    wants_audio: bool
    wants_video: bool
    long_terms: tuple[str, ...]


@lru_cache(maxsize=512)
def _query_plan(kw: str) -> _QueryPlan:
    """将单次查询的正则/允许后继字/季数/续集/媒体意图预编译成不可变计划，避免对 500 条标题重复构建。"""
    info = query_info(kw)
    terms = info.terms
    required = info.required
    allow_map = {t: _allow_follow_for(t, terms) for t in terms}
    has_cjk_required = any(_CJK_CHAR_RE.search(t) for t in required)
    is_ascii_multiword = (
        len(required) >= 2
        and all(t.isascii() and t.isalpha() and len(t) >= 2 for t in required)
    )
    first_subj = next(
        (t for t in terms if t not in MODIFIERS and not t.isdigit() and season_number(t) is None),
        None,
    )
    specs: list[_TermSpec] = []
    for i, term in enumerate(terms):
        syns = _MEDIA_SYNONYMS.get(term)
        if term.isdigit() and len(term) == 4:
            specs.append(_TermSpec(
                term=term,
                kind=0,
                pattern=re.compile(r"(?<!\d)" + re.escape(term) + r"(?!\d)"),
                alt_pattern=None,
                flag=False,
                season=None,
                allow_follow=frozenset(),
                synonyms=None,
            ))
        elif term.isdigit() and i > 0:
            prev = terms[i - 1]
            alt_pat: re.Pattern[str] | None = None
            if prev in MODIFIERS:
                for back in range(i - 2, -1, -1):
                    if terms[back] not in MODIFIERS and not terms[back].isdigit():
                        alt_pat = _sequel_pattern(terms[back], term)
                        break
            specs.append(_TermSpec(
                term=term,
                kind=1,
                pattern=_sequel_pattern(prev, term),
                alt_pattern=alt_pat,
                flag=len(term) <= 2,
                season=None,
                allow_follow=frozenset(),
                synonyms=None,
            ))
        else:
            snum = season_number(term)
            if snum is not None:
                specs.append(_TermSpec(
                    term=term,
                    kind=2,
                    pattern=None,
                    alt_pattern=None,
                    flag=False,
                    season=snum,
                    allow_follow=frozenset(),
                    synonyms=None,
                ))
            elif term not in MODIFIERS and _PURE_CJK_TERM_RE.fullmatch(term):
                specs.append(_TermSpec(
                    term=term,
                    kind=3,
                    pattern=_local_term_pattern(term),
                    alt_pattern=None,
                    flag=False,
                    season=None,
                    allow_follow=allow_map[term],
                    synonyms=syns,
                ))
            else:
                specs.append(_TermSpec(
                    term=term,
                    kind=4,
                    pattern=None,
                    alt_pattern=None,
                    flag=False,
                    season=None,
                    allow_follow=frozenset(),
                    synonyms=syns,
                ))
    return _QueryPlan(
        terms=terms,
        required=required,
        allow_map=allow_map,
        has_cjk_required=has_cjk_required,
        is_ascii_multiword=is_ascii_multiword,
        first_subj=first_subj,
        term_specs=tuple(specs),
        wants_text=any(t in _TEXT_WANT_TERMS for t in terms),
        wants_audio=any(t in _AUDIO_WANT_TERMS for t in terms),
        wants_video=any(t in _VIDEO_WANT_TERMS for t in terms),
        long_terms=tuple(t for t in terms if t and len(t) >= 2),
    )


def _strong_subtitle_match(
    text: str,
    required: tuple[str, ...],
    terms: tuple[str, ...],
    *,
    allow_map: dict[str, frozenset[str]] | None = None,
) -> bool:
    """多子句中文标题中仅缺失一个非序数纯中文子句且命中主片名+4字以上副标题时放行（兼容两岸/港台译名差异）。"""
    if len(required) < 3:
        return False
    if allow_map is None:
        allow_map = {t: _allow_follow_for(t, terms) for t in required}
    present: list[str] = []
    missing: list[str] = []
    for t in required:
        if _subject_present_norm(text, t, allow_follow=allow_map[t]):
            present.append(t)
        else:
            missing.append(t)
    if len(missing) != 1 or required[0] not in present:
        return False
    if not any(_PURE_CJK_TERM_RE.fullmatch(t) and len(t) >= 4 for t in present if t != required[0]):
        return False
    m = missing[0]
    return bool(_PURE_CJK_TERM_RE.fullmatch(m)) and not _ORDINAL_CLAUSE_RE.fullmatch(m)


def _term_spans(text: str, term: str) -> list[tuple[int, int]]:
    pat = _local_term_pattern(term)
    return [(m.start(), m.end()) for m in pat.finditer(text)]


def _min_terms_gap(text: str, terms: tuple[str, ...]) -> int | None:
    """计算一组词在文本中的最小覆盖间隙（外包跨度减去各词长度总和）；任一词缺失返回 None。"""
    if len(terms) < 2:
        return 0
    span_lists = [_term_spans(text, t) for t in terms]
    if any(not sl for sl in span_lists):
        return None
    # 小列表双指针/枚举最小跨度
    best = 10**9
    first_spans = span_lists[0][:12]
    rest_lists = [sl[:12] for sl in span_lists[1:]]
    for s0, e0 in first_spans:
        cur_min, cur_max = s0, e0
        total_len = e0 - s0
        for sl in rest_lists:
            # 选离当前区间最近的出现位置
            nearest = min(sl, key=lambda se: 0 if (se[0] <= cur_max and se[1] >= cur_min) else min(abs(se[0] - cur_max), abs(cur_min - se[1])))
            cur_min = min(cur_min, nearest[0])
            cur_max = max(cur_max, nearest[1])
            total_len += nearest[1] - nearest[0]
        gap = max(0, (cur_max - cur_min) - total_len)
        if gap < best:
            best = gap
            if best == 0:
                return 0
    return best


def _is_ascii_multiword_incoherent(text: str, required: tuple[str, ...]) -> bool:
    """多词纯英文短语（如 machine learning / adobe photoshop）各词必须紧凑共现。

    防止 Pink Floyd 专辑曲目表里隔着 120 字的 "Learning To Fly ... Welcome to the Machine"
    被判成 rel=0.95 盖过真正的机器学习教材。
    """
    if len(required) < 2:
        return False
    if not all(t.isascii() and t.isalpha() and len(t) >= 2 for t in required):
        return False
    gap = _min_terms_gap(text, required)
    return gap is not None and gap > _ASCII_PHRASE_MAX_GAP


def _headline_hijack_state_plan(
    headline: str, body: str, plan: _QueryPlan
) -> str:
    """使用预编译 _QueryPlan 的正文描述劫持判定（零重复 split_headline_body / allow_map 构建）。"""
    required = plan.required
    if not required or not body:
        return "none"
    ch = clean_headline(headline)
    if not ch or ch in _GENERIC_PLACEHOLDER_TITLES or not has_informative_subject(ch):
        return "none"
    if plan.has_cjk_required and not _CJK_CHAR_RE.search(ch):
        return "none"
    allow_map = plan.allow_map
    if all(_subject_present_norm(headline, t, allow_follow=allow_map[t]) for t in required):
        return "none"
    if _strong_subtitle_match(headline, required, plan.terms, allow_map=allow_map):
        return "none"
    if (
        len(required) >= 2
        and _subject_present_norm(headline, required[0], allow_follow=allow_map[required[0]])
        and _COLLECTION_CUE_RE.search(headline)
    ):
        return "collection"
    return "hijack"


def _headline_hijack_state(norm_title: str, required: tuple[str, ...], terms: tuple[str, ...]) -> str:
    """判断资源是不是「正文描述劫持」：

    返回：
      'none'       正常（无描述段，或主标题已命中全部必需主题词，或主标题本身是通用/跨语言）
      'collection' 主标题命中核心主题且标明系列合集，副主题在描述目录中列出（如《塞尔达传说》系列合集含王国之泪）
      'hijack'     主标题是另一部明确作品（如《上古卷轴5》/《斗破苍穹》/许子东文集），仅在描述中顺带提及查询词
    """
    if not required:
        return "none"
    headline, body = split_headline_body(norm_title)
    if not body:
        return "none"
    ch = clean_headline(headline)
    if not ch or ch in _GENERIC_PLACEHOLDER_TITLES or not has_informative_subject(ch):
        return "none"
    # 中文查询遇到纯英文主标题 + 中文描述译名（双语帖），不当作劫持
    if any(_CJK_CHAR_RE.search(t) for t in required) and not _CJK_CHAR_RE.search(ch):
        return "none"
    allow_map = {t: _allow_follow_for(t, terms) for t in required}
    if all(_subject_present_norm(headline, t, allow_follow=allow_map[t]) for t in required):
        return "none"
    if _strong_subtitle_match(headline, required, terms, allow_map=allow_map):
        return "none"
    # 系列大合集例外：主标题命中首主题词且带系列/合集标识，同时全文确实包含全部必需主题词
    if (
        len(required) >= 2
        and _subject_present_norm(headline, required[0], allow_follow=allow_map[required[0]])
        and _COLLECTION_CUE_RE.search(headline)
    ):
        return "collection"
    return "hijack"


def _term_match_detail_plan(
    title: str, plan: _QueryPlan, *, primary_region: str | None = None
) -> tuple[int, bool]:
    """预编译 _QueryPlan 版本的查询词命中统计（零重复正则编译 / 季数解析 / allow_map 分配）。"""
    matched = 0
    missing_sequel_or_season = False
    region = primary_region if primary_region is not None else title
    same_region = region == title
    for spec in plan.term_specs:
        kind = spec.kind
        if kind == 0:  # 4 位年份/版本号
            if spec.term in title and spec.pattern.search(title):
                matched += 1
        elif kind == 1:  # 续集数字
            hit = bool(spec.pattern.search(region)) or (not same_region and bool(spec.pattern.search(title)))
            if not hit and spec.alt_pattern is not None:
                hit = bool(spec.alt_pattern.search(region)) or (
                    not same_region and bool(spec.alt_pattern.search(title))
                )
            if hit:
                matched += 1
            elif spec.flag:
                missing_sequel_or_season = True
        elif kind == 2:  # 季数词
            snum = spec.season
            term = spec.term
            season_ok = _title_has_season(region, snum) or term_present_norm(region, term)
            if not season_ok and not same_region:
                if _title_has_season(title, snum) or term_present_norm(title, term):
                    first_subj = plan.first_subj
                    if first_subj is None:
                        season_ok = True
                    else:
                        s_spans = _term_spans(title, first_subj)
                        season_ok = any(
                            min(abs(m.start() - se[1]), abs(se[0] - m.end())) <= _SEASON_MAX_GAP
                            for m in _TITLE_SEASON_RE.finditer(title)
                            if (
                                (int(m.group(1)) == snum if m.group(1) is not None else season_number(m.group(0)) == snum)
                            )
                            for se in s_spans
                        )
            if season_ok:
                matched += 1
            else:
                missing_sequel_or_season = True
        elif kind == 3:  # 纯中文主题词
            hit = False
            term = spec.term
            if term[0] in title and term[-1] in title:
                allow_follow = spec.allow_follow
                n_title = len(title)
                for m in spec.pattern.finditer(title):
                    end = m.end()
                    if end >= n_title:
                        hit = True
                        break
                    nxt = title[end]
                    if nxt not in _CJK_FALSE_COMPOUND_SUFFIX or nxt in allow_follow:
                        hit = True
                        break
                    if nxt == "仪" and title[end : end + 2] == "仪式":
                        hit = True
                        break
            if hit:
                matched += 1
            elif spec.synonyms is not None and any(term_present_norm(title, s) for s in spec.synonyms):
                matched += 1
        else:
            if term_present_norm(title, spec.term):
                matched += 1
            elif spec.synonyms is not None and any(term_present_norm(title, s) for s in spec.synonyms):
                matched += 1
    return matched, missing_sequel_or_season


def _term_match_detail(title: str, terms: list[str], *, primary_region: str | None = None) -> tuple[int, bool]:
    """统计标题命中的查询词数，并标记是否缺失显式续集编号或季数。

    1. 4 位年份/版本号（如 Office 2021、2077）使用独立数字边界 `(?<!\\d)term(?!\\d)`，
       允许中间夹入产品后缀（如 `Microsoft Office LTSC 2021`）。
    2. 1-3 位续集编号仍需紧贴前词，防止「沙丘 2」误中 `2026`/`1080p`。
    3. 季数词通过 `season_number()` 做跨写法等价匹配（第二季 ≡ 第2季 ≡ S02 ≡ S2），
       且在大合集/长文本中要求与核心主题词保持近邻，防止「唐人街探案第二季 + 庆余年」跨项误配。
    4. 媒体类别/清晰度支持同义词命中（如 电视剧 ≡ 连续剧/剧集、4k ≡ 2160p、无损 ≡ flac）。
    """
    matched = 0
    missing_sequel_or_season = False
    region = primary_region if primary_region is not None else title
    first_subj = next((t for t in terms if t not in MODIFIERS and not t.isdigit() and season_number(t) is None), None)
    for i, term in enumerate(terms):
        if term.isdigit() and len(term) == 4:
            if re.search(r"(?<!\d)" + re.escape(term) + r"(?!\d)", title):
                matched += 1
            continue
        if term.isdigit() and i > 0:
            prev = terms[i - 1]
            hit = _sequel_match(region, prev, term) or _sequel_match(title, prev, term)
            if not hit and prev in MODIFIERS:
                for back in range(i - 2, -1, -1):
                    if terms[back] not in MODIFIERS and not terms[back].isdigit():
                        hit = _sequel_match(region, terms[back], term) or _sequel_match(title, terms[back], term)
                        break
            if hit:
                matched += 1
            elif len(term) <= 2:
                missing_sequel_or_season = True
            continue
        snum = season_number(term)
        if snum is not None:
            season_ok = _title_has_season(region, snum) or term_present_norm(region, term)
            if not season_ok and region != title:
                # 季数仅出现在正文时，检查是否与主题词近距离共现
                if _title_has_season(title, snum) or term_present_norm(title, term):
                    if first_subj is None:
                        season_ok = True
                    else:
                        s_spans = _term_spans(title, first_subj)
                        season_ok = any(
                            min(abs(m.start() - se[1]), abs(se[0] - m.end())) <= _SEASON_MAX_GAP
                            for m in _TITLE_SEASON_RE.finditer(title)
                            if (
                                (int(m.group(1)) == snum if m.group(1) is not None else season_number(m.group(0)) == snum)
                            )
                            for se in s_spans
                        )
            if season_ok:
                matched += 1
            else:
                missing_sequel_or_season = True
            continue
        if term not in MODIFIERS and _PURE_CJK_TERM_RE.fullmatch(term):
            if _subject_present_norm(title, term, allow_follow=_allow_follow_for(term, terms)):
                matched += 1
            elif (syns := _MEDIA_SYNONYMS.get(term)) and any(term_present_norm(title, s) for s in syns):
                matched += 1
        elif term_present_norm(title, term):
            matched += 1
        elif (syns := _MEDIA_SYNONYMS.get(term)) and any(term_present_norm(title, s) for s in syns):
            matched += 1
    return matched, missing_sequel_or_season


def _matched_terms(title: str, terms: list[str]) -> int:
    """统计标题命中了几个查询词。"""
    return _term_match_detail(title, terms)[0]


@lru_cache(maxsize=8192)
def _title_relevance(title: str, kw: str) -> float:
    plan = _query_plan(kw)
    terms = plan.terms
    if not terms:
        return 1.0
    if not title:
        return 0.3

    required = plan.required
    allow_map = plan.allow_map
    headline, body = split_headline_body(title)

    # 1. 描述正文劫持检查：主标题是另一部作品，仅在描述里顺带提及查询词 -> 直接压低到 <0.35
    hijack = _headline_hijack_state_plan(headline, body, plan) if body else "none"
    if hijack == "hijack":
        return 0.28

    # 2. 编号大合集清单（1. 片A 2. 片B 3. 片C 4. 片D...）：必须在同一子项里命中必需主题
    items = catalog_items(title)
    is_catalog_dump = False
    active_region = title
    if items:
        matched_items = [
            it for it in items
            if (
                (
                    all(_subject_present_norm(it, t, allow_follow=allow_map[t]) for t in required)
                    or _strong_subtitle_match(it, required, terms, allow_map=allow_map)
                )
                if required
                else any(term_present_norm(it, t) for t in terms)
            )
        ]
        if not matched_items:
            return 0.22
        is_catalog_dump = True
        # 选命中词数最多的那一条子项作为核心评估区间，防跨项拼凑季数/版本号
        active_region = max(matched_items, key=lambda it: _term_match_detail_plan(it, plan)[0])

    # 3. 英文多词短语紧凑度检查（防 Pink Floyd 曲目表误中 "machine learning"）
    eval_text = active_region if is_catalog_dump else (headline if hijack == "none" and not body else title)
    if plan.is_ascii_multiword:
        gap = _min_terms_gap(active_region if is_catalog_dump else title, required)
        if gap is not None and gap > _ASCII_PHRASE_MAX_GAP:
            return 0.25

    matched, missing_sequel_or_season = _term_match_detail_plan(
        active_region if is_catalog_dump else title,
        plan,
        primary_region=active_region if is_catalog_dump else headline,
    )
    subject_present = (
        all(_subject_present_norm(eval_text, t, allow_follow=allow_map[t]) for t in required)
        if required
        else bool(matched)
    )
    if not subject_present:
        if required and _strong_subtitle_match(eval_text, required, terms, allow_map=allow_map):
            return min(0.84, round(0.45 + 0.35 * matched / len(terms), 4))
        return round(0.15 + 0.25 * matched / len(terms), 4) if matched else 0.1

    if hijack == "collection":
        # 系列大合集虽包含目标作品，但应排在独立专享资源之后
        return min(0.84, round(0.45 + 0.45 * matched / len(terms), 4))

    if matched == len(terms):
        if is_catalog_dump:
            return 0.84
        return 1.0 if title.startswith(terms[0]) else 0.95

    rel = round(0.45 + 0.55 * matched / len(terms), 4)
    if missing_sequel_or_season or is_catalog_dump:
        rel = min(rel, 0.84)
    return rel


def _relevance_single(res: Resource, kw: str, *, title: str | None = None) -> float:
    return _title_relevance(matching_text(title if title is not None else (res.title or "")),
                            normalize_text(kw))


def _queries(res: Resource, kw: str) -> tuple[str, ...]:
    # res.queries 仅存放主查询/等价别名，补搜绝不能参与评分或过滤。
    q0 = normalize_text(kw)
    rq = res.queries
    if not rq:
        return (q0,) if q0 else ("",)
    if len(rq) == 1:
        q1 = normalize_text(rq[0])
        if not q1 or q1 == q0:
            return (q0,) if q0 else ("",)
        return (q0, q1) if q0 else (q1,)
    return tuple(dict.fromkeys(normalize_text(q) for q in [kw, *rq] if q)) or ("",)


def _titles(res: Resource) -> tuple[str, ...]:
    t0 = res.title
    rt = res.titles
    if not rt:
        return (t0,) if t0 else ("",)
    if len(rt) == 1:
        t1 = rt[0]
        if not t0:
            return (t1,) if t1 else ("",)
        if not t1 or t1 == t0:
            return (t0,)
        return (t0, t1)
    return tuple(dict.fromkeys(t for t in [t0, *rt] if t)) or ("",)


def _relevance(res: Resource, kw: str) -> float:
    return max(_relevance_single(res, q, title=t) for q in _queries(res, kw) for t in _titles(res))


_GENERIC_PLACEHOLDER_TITLES = frozenset({"文件", "文件夹", "未命名", "download", "untitled"})


def confidently_irrelevant(res: Resource, kw: str) -> bool:
    """评分和过滤使用同一组具体主题、别名、主标题劫持、短语紧凑度与合集隔离规则。

    无标题与合法主查询跨语言标题仍保守保留；通用标题不能推翻另一来源的具体标题证据。
    数学等价优化：对于任意非空 required，`_title_relevance(t, q) >= 0.45` 充要等价于
    同时通过主题词匹配、非正文劫持、编号合集同项共现、纯英文短语紧凑度全部四项检查，
    且命中非空 required 的标题必然满足 has_informative_subject(t)=True，先查已缓存的
    `_title_relevance` 即可免去 75%+ 标题的 has_informative_subject 分词开销。
    """
    queries = _queries(res, kw)
    for q in queries:
        if not _query_plan(q).required:
            return False
    raw_titles = _titles(res)
    if len(raw_titles) == 1:
        nt0 = matching_text(raw_titles[0])
        if not nt0 or nt0 in _GENERIC_PLACEHOLDER_TITLES:
            return False
        for q in queries:
            if _title_relevance(nt0, q) >= 0.45:
                return False
        if not has_informative_subject(nt0):
            return False
        if res.from_primary and _query_plan(kw).has_cjk_required and not _CJK_CHAR_RE.search(nt0):
            return False
        return True

    titles = tuple(dict.fromkeys(matching_text(t) for t in raw_titles))
    informative = [
        t for t in titles
        if t and t not in _GENERIC_PLACEHOLDER_TITLES and has_informative_subject(t)
    ]
    if not informative:
        return False
    for q in queries:
        for t in informative:
            if _title_relevance(t, q) >= 0.45:
                return False
    # 跨语言豁免：仅对主查询召回（from_primary=True）的纯英文译名标题保留
    # （如 "Dune Part Two 2024" 对应 "沙丘 2"）；放宽补搜丢词召回的纯英文无关结果不予豁免。
    if res.from_primary and _query_plan(kw).has_cjk_required:
        if all(not _CJK_CHAR_RE.search(t) for t in informative):
            return False
    return True


@lru_cache(maxsize=4096)
def _quality_multiplier(norm_title: str, q_norm: str) -> float:
    """内容精准度乘子：区分原著/正片/本体 vs 番外/同人/Mod/预告/合集大杂烩/媒体冲突。

    所有惩罚均采用保守门槛，仅当用户查询未主动要求对应词汇时才触发，绝不误杀定向搜索。
    """
    if not norm_title or not q_norm:
        return 1.0
    mult = 1.0
    headline, _body = split_headline_body(norm_title)
    ch = clean_headline(headline) or norm_title

    # 1. 编号大合集清单（1. A 2. B 3. C 4. D ...）：排在独立专享资源之后
    if catalog_items(norm_title):
        mult *= 0.65

    # 2-5. 单遍合并守卫：仅当标题命中至少一个降权词才分项复核，95%+ 正常标题一次跳过
    if _ANY_QUALITY_CUE_RE.search(ch):
        m_spam = _SPAM_DECOY_RE.search(ch)
        if m_spam and m_spam.group(0) not in q_norm:
            mult *= 0.25
        m_clip = _TRAILER_CLIP_RE.search(ch)
        if m_clip and m_clip.group(0) not in q_norm:
            mult *= 0.35
        m_fic = _FANFIC_CUE_RE.search(ch)
        if m_fic and m_fic.group(0) not in q_norm:
            mult *= 0.45
        m_mod = _MOD_LEAK_RE.search(ch)
        if m_mod and m_mod.group(0) not in q_norm:
            mult *= 0.62

    # 6. 媒体意图冲突对齐（复用预编译 _QueryPlan，免每条标题重算）
    plan = _query_plan(q_norm)
    if plan.wants_text:
        if not plan.wants_audio and _AUDIO_BOOK_RE.search(ch):
            mult *= 0.72
        if not plan.wants_video and not _EBOOK_SIGNAL_RE.search(ch):
            if _VIDEO_SIGNAL_RE.search(norm_title[:160]) or _SEASON_OR_EP_RE.search(ch):
                mult *= 0.55
    elif plan.wants_video and _EBOOK_SIGNAL_RE.search(ch) and not _VIDEO_SIGNAL_RE.search(ch):
        mult *= 0.55

    # 7. 主标题聚焦度与剥离模板前缀后的起始对齐
    q_terms = plan.terms
    if q_terms and not norm_title.startswith(q_terms[0]) and ch.startswith(q_terms[0]):
        mult *= 1.04
    if len(ch) > 3:
        residual = ch
        for t in plan.long_terms:
            if t in residual:
                residual = residual.replace(t, " ")
        if len(residual) > 3:
            extra_len = len(_HEAD_EXTRA_STRIP_RE.sub("", residual))
            if extra_len > 16:
                mult *= 0.84
            elif extra_len > 8:
                mult *= 0.92
            elif extra_len > 3:
                mult *= 0.97

    return mult


def _kind_weight(res: Resource, cfg: dict) -> float:
    weights = cfg.get("kind_weight") or {}
    if not res.kinds:
        return 0.6
    return max(float(weights.get(k, 0.6)) for k in res.kinds)


def _status_weight(res: Resource, cfg: dict) -> float:
    weights = cfg.get("status_weight") or {}
    return float(weights.get(res.status.value, 0.5))


def _freshness(res: Resource, cfg: dict) -> float:
    # 没有分享时间 -> **中性 1.0**，不该扣分。
    # API 直链（arXiv/Crossref/MangaDex）天然没有 shared_at，原来给 0.8
    # 等于无端打八折 —— 实测这让学术查询里本该排第一的 arXiv 论文
    # 被"侵略机器 War Machine"这类只命中 "machine" 的网盘结果压下去。
    # 缺数据不等于不新鲜。
    if not res.shared_at:
        return 1.0
    halflife = cfg_float(cfg, "freshness_halflife_days", 730)
    when = res.shared_at
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    days = max(0.0, (datetime.now(timezone.utc) - when).days)
    return max(0.35, math.pow(0.5, days / halflife))


def score_resource(res: Resource, kw: str, cfg: dict | None = None, *,
                   relevance_value: float | None = None) -> float:
    """打分：全部加成都是**乘法因子**，最后再乘状态权重。

    两个反直觉的坑（都是被真实结果逼出来的）：

    1. 加法是有害的：百度优先、提取码、多源命中如果是加数，一条相关性只有 0.53
       的不相关结果能拿到 0.83 分，压过相关性 1.0 的相关结果（0.8 分）。
    2. 光靠因子相乘还不够：百度(×1.25) × 提取码(×1.1) × 多源命中(×1.35) = ×1.86，
       仍能翻过"主题词命中/缺失"之间约 3 倍的相关性差距。所以相关性再加一个幂次
       闸门（默认平方），把差距拉到 ~9 倍，任何加成组合都翻不过来。
    3. 状态权重必须最后相乘，否则失效链接仍会拿到高分。
    """
    cfg = cfg or scoring_cfg()

    rel = _relevance(res, kw) if relevance_value is None else relevance_value
    relevance = rel ** cfg_float(cfg, "relevance_power", 1.0)
    score = relevance * _kind_weight(res, cfg) * _freshness(res, cfg)

    # 多源命中加成（相对提升，封顶 35%）
    bonus = cfg_float(cfg, "multi_source_bonus", 0.0)
    source_count = len(set(res.sources))
    if source_count > 1:
        score *= 1.0 + min(0.35, (source_count - 1) * bonus)

    # RRF（Reciprocal Rank Fusion）多源融合：Σ 1/(60+rank)。
    # 比"命中次数"更细 —— 在 TG 的 BM25 序和站点/网页序里都排前面的资源更可信。
    rrf_bonus = cfg_float(cfg, "rrf_bonus", 0.0)
    if rrf_bonus > 0 and res.rrf:
        score *= 1.0 + min(0.30, rrf_bonus * res.rrf)

    # 百度优先 —— **只给能确认可用的链接**。
    # 若不加这个条件：百度 share/verify 被锁（恒返回 -62）时，一堆"确定不了"的
    # 百度链接光靠域名就能压过已验证可用的夸克链接，实测表现为
    # 「漂流少年」前排全是不对版的百度结果、真资源在夸克却排在后面。
    if res.pan_type is PanType.BAIDU and res.usable:
        score *= 1.0 + cfg_float(cfg, "pan_priority_bonus", 0.0)

    # 有提取码 = 可直接用 —— 但只在**链接确实可确认可用**时才算优势。
    # 否则一堆"提取码还没验证过"的百度链接会靠这个加成压过确认可用的夸克链接。
    if res.pwd and res.usable:
        score *= 1.1

    # 只被"放宽查询"命中的结果降权（保留可发现性，但不淹没主查询结果）
    if not res.from_primary and rel < 0.85:
        # 走 cfg_float 而不是 "or 0.5"：0 是**合法配置**（补搜结果直接归零、彻底垫底），
        # 写成 or 会把它悄悄换回 0.5，用户改了配置却毫无效果也不报错。
        penalty = cfg_float(cfg, "relaxed_penalty", 0.5)
        score *= max(0.0, penalty)

    # 内容精准度乘子（主标题聚焦度、大合集/同人/Mod/预告/伪资源/媒体冲突抑制）
    norm_title = matching_text(res.title or "")
    q_norm = normalize_text(kw)
    if norm_title and q_norm:
        score *= _quality_multiplier(norm_title, q_norm)

    return round(score * _status_weight(res, cfg), 6)


def score_all(resources: list[Resource], kw: str) -> list[Resource]:
    """批量打分：预提取配置参数与时间戳，避免逐条重复解析 cfg_float / datetime.now。"""
    if not resources:
        return resources
    cfg = scoring_cfg()
    q_norm = normalize_text(kw)
    rel_power = cfg_float(cfg, "relevance_power", 1.0)
    multi_bonus = cfg_float(cfg, "multi_source_bonus", 0.0)
    rrf_bonus = cfg_float(cfg, "rrf_bonus", 0.0)
    pan_bonus = cfg_float(cfg, "pan_priority_bonus", 0.0)
    relaxed_penalty = max(0.0, cfg_float(cfg, "relaxed_penalty", 0.5))
    halflife = cfg_float(cfg, "freshness_halflife_days", 730)
    kind_weights = {k: float(v) for k, v in (cfg.get("kind_weight") or {}).items()}
    status_weights = {k: float(v) for k, v in (cfg.get("status_weight") or {}).items()}
    now = datetime.now(timezone.utc)

    for res in resources:
        queries = (q_norm,) if not res.queries else _queries(res, kw)
        titles = _titles(res)
        if len(titles) == 1 and len(queries) == 1:
            title = titles[0]
            norm_title = matching_text(title)
            rel = _title_relevance(norm_title, queries[0])
        else:
            rated = [
                (t, (nt := matching_text(t)), max(_title_relevance(nt, q) for q in queries))
                for t in titles
            ]
            title, norm_title, rel = max(rated, key=lambda item: (item[2], len(item[0])))

        score = (rel ** rel_power)
        kinds = res.kinds
        if not kinds:
            score *= 0.6
        elif len(kinds) == 1:
            score *= kind_weights.get(kinds[0], 0.6)
        else:
            score *= max(kind_weights.get(k, 0.6) for k in kinds)

        when = res.shared_at
        if when is not None:
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            days = (now - when).days
            if days > 0:
                score *= max(0.35, 0.5 ** (days / halflife))

        sources = res.sources
        if len(sources) > 1:
            source_count = len(set(sources))
            if source_count > 1:
                score *= 1.0 + min(0.35, (source_count - 1) * multi_bonus)

        if rrf_bonus > 0 and res.rrf:
            score *= 1.0 + min(0.30, rrf_bonus * res.rrf)

        verify = res.verify
        st = verify.status if verify is not None else Status.UNCHECKED
        usable = st is Status.ALIVE and (not res.pwd or bool(verify and verify.pwd_verified))
        if res.pan_type is PanType.BAIDU and usable:
            score *= 1.0 + pan_bonus
        if res.pwd and usable:
            score *= 1.1
        if not res.from_primary and rel < 0.85:
            score *= relaxed_penalty
        if norm_title and q_norm:
            score *= _quality_multiplier(norm_title, q_norm)

        st_w = status_weights.get(st.value, 0.5)
        d = res.__dict__
        d["title"] = title or None
        d["relevance"] = rel
        d["score"] = round(score * st_w, 6)
    return resources


_WORK_NOISE = re.compile(r"[\W_]+")
# 只比较标题规范化后的前这么多个字：转发时常在末尾加网盘名/频道署名/链接说明
WORK_KEY_CHARS = 48

_WORK_LEAD_DECOR = re.compile(
    r"^[\s\U00010000-\U0010ffff\u2600-\u27bf\ufe0f•·\-—–_=|｜:：/\\!！?？]+"
)
_WORK_LEAD_LIST = re.compile(r"^\d{1,3}[.、)）]\s*")
_WORK_LEAD_HASH = re.compile(r"^(?:#[^\s#【】\[\]()（）]+(?:\s+|$))+")
_WORK_LEAD_BRACKET = re.compile(r"^(?:【([^】]{1,16})】|\[([^\]]{1,16})\])\s*")
_WORK_KEEP_TAG = re.compile(
    r"(?:4k|8k|2160p|1080p|720p|remux|hdr|sdr|更新至|第\d+集|全\d+集|s\d{1,2}e\d+)"
)
_WORK_LEAD_PROMO = re.compile(
    r"^(?:强烈推荐|热播推荐|每日推荐|精品推荐|精选推荐|热门资源|最新分享|重磅推荐|力荐|推荐|置顶|分享|搬运|转存)"
    r"(?=[\s:：!！\U00010000-\U0010ffff\u2600-\u27bf【\[])"
)
_WORK_PROMO_FIRST = frozenset("强热每精最重力推置分搬转")
_WORK_LEAD_LABEL = re.compile(
    r"^(?:资源名称|资源名|名称简介|电影名|影片名|作品名|专辑名|文件名|名称|片名|剧名|书名|资源|标题)\s*[:：]\s*"
)
_WORK_TRAIL_AT = re.compile(r"(?:\s+@[a-z0-9_]{3,})+\s*$")
_WORK_TRAIL_PROMO = re.compile(
    r"(?:[\s\-—|/｜•·,，。()（）【】\[\]]*"
    r"(?:手机转存防失联|转存防失联|失效不补|防失联|欢迎关注[^\s]*|关注频道[^\s]*|更多资源[^\s]*|"
    r"(?:百度|夸克|阿里|迅雷|天翼|移动|115|123|uc)?(?:网盘|云盘)(?:资源)?(?:分享|转存|下载|链接|地址|合集|搬运|整理|首发)?|"
    r"(?:网盘|云盘)?(?:资源)?(?:分享|转存|搬运|整理|首发))(?=\s|$))+$"
)
_WORK_TRAIL_LAST_CHARS = frozenset("联补盘源享存载接址集运理发")
_WORK_2160P_RE = re.compile(r"(?<![a-z0-9])2160p(?![a-z0-9])")
_WORK_SEASON_RE = re.compile(
    r"(?:第([一二两三四五六七八九十百零〇\d]+)季|(?<![a-z0-9])s0?(\d{1,2})(?![a-z0-9]))"
)


def _normalize_work_title(raw: str) -> str:
    text = matching_text(raw).strip()
    if not text:
        return ""
    # 剥离 TG 转发常见前缀（标签 / #话题 / 推荐语 / 名称： / 列表编号 / emoji）
    for _ in range(8):
        prev = text
        c0 = text[0]
        if not ((c0.isascii() and c0.isalnum()) or "\u3400" <= c0 <= "\u9fff"):
            text = _WORK_LEAD_DECOR.sub("", text)
            if not text:
                break
            c0 = text[0]
        if c0 == "#":
            text = _WORK_LEAD_HASH.sub("", text)
            if not text:
                break
            c0 = text[0]
        if c0 in ("【", "["):
            bm = _WORK_LEAD_BRACKET.match(text)
            if bm:
                inner = (bm.group(1) or bm.group(2) or "").strip()
                rest = text[bm.end():]
                if len(rest.strip()) >= 4 and not _WORK_KEEP_TAG.search(inner):
                    text = rest
                    if not text:
                        break
                    c0 = text[0]
        if c0 in _WORK_PROMO_FIRST:
            text = _WORK_LEAD_PROMO.sub("", text)
            if not text:
                break
            c0 = text[0]
        if not ((c0.isascii() and c0.isalnum()) or "\u3400" <= c0 <= "\u9fff"):
            text = _WORK_LEAD_DECOR.sub("", text)
            if not text:
                break
            c0 = text[0]
        head12 = text[:12]
        if ":" in head12 or "：" in head12:
            text = _WORK_LEAD_LABEL.sub("", text)
            if not text:
                break
            c0 = text[0]
        if c0.isdigit():
            lm = _WORK_LEAD_LIST.match(text)
            if lm and len(text[lm.end():].strip()) >= 4:
                text = text[lm.end():]
        text = text.strip()
        if not text or text == prev:
            break

    # 剥离尾部频道署名与网盘分享宣传语（保留主干 >=4 字符时才剥）
    stripped = _WORK_TRAIL_AT.sub("", text).strip() if "@" in text else text
    if stripped and (
        stripped[-1] in _WORK_TRAIL_LAST_CHARS
        or "关注" in stripped
        or "更多资源" in stripped
    ):
        stripped = _WORK_TRAIL_PROMO.sub("", stripped).strip()
    if stripped != text and len(_WORK_NOISE.sub("", stripped)) >= 4:
        text = stripped

    # 等价清晰度与季数归一（保留集数/1080p/remux 等版本区分）
    if "2160p" in text:
        text = _WORK_2160P_RE.sub("4k", text)

    if "第" in text or "s" in text:
        def _season_sub(m: re.Match) -> str:
            num = int(m.group(2)) if m.group(2) is not None else season_number(m.group(0))
            return f"s{num:02d}" if num else m.group(0)

        text = _WORK_SEASON_RE.sub(_season_sub, text)
    return text


@lru_cache(maxsize=4096)
def _work_key_for_title(title: str) -> str | None:
    if not title:
        return None
    norm = _WORK_NOISE.sub("", _normalize_work_title(title).casefold())
    return norm[:WORK_KEY_CHARS] if len(norm) >= 4 else None


def work_key(res: Resource) -> str | None:
    """"同一作品"的规范化指纹：剥离 TG 模板前后缀、归一 2160p→4k / 第N季→sNN。

    仍保持保守，不合并版本/集数差异（「更新至04集」「更新至05集」、4K 与 1080P
    保持独立）；标题太短（<4 个有效字符）不参与分组。
    """
    return _work_key_for_title(res.title or "")


def sort_resources(resources: list[Resource], *, alive_first: bool = True,
                   diversify: bool = True) -> list[Resource]:
    """排序：失效沉底 → 匹配程度 → 确定性分层 → 分数 → 可用性/网盘优先级。

    分层顺序（越靠前越可信）：
      0  确认存活（alive）
      1  存活但没能确认可用（需提取码 / 码不对）
      2  确定不了 / 该网盘不支持验活（unknown / unchecked / unsupported）

    为什么要单独分层：百度 share/verify 被锁后，大量百度链接只能判到"需提取码"。
    如果和"确认存活"的夸克链接混在同一层比分数，它们会靠"百度优先"占前排 ——
    实测「漂流少年」就是这个现象（前排全是不对版的百度结果，真资源在夸克）。
    """
    prio = {p: i for i, p in enumerate(pan_priority())}
    default_prio = len(prio)
    confirmed_dead = {Status.DEAD, Status.NOT_FOUND}
    partial = {Status.NEED_PWD, Status.WRONG_PWD}

    def sort_key(res: Resource):
        verify = res.verify
        st = verify.status if verify is not None else Status.UNCHECKED
        dead = 1 if (alive_first and st in confirmed_dead) else 0
        if st is Status.ALIVE:
            tier = 0
            not_usable = 0 if (not res.pwd or bool(verify and verify.pwd_verified)) else 1
        elif st in partial:
            tier = 1
            not_usable = 1
        else:
            tier = 2
            not_usable = 1
        pan_rank = prio.get(res.pan_type.value, default_prio)
        rel = res.relevance
        relevance_tier = 0 if rel >= 0.85 else 1 if rel >= 0.45 else 2
        return (dead, relevance_tier, tier, -res.score, not_usable, pan_rank)

    keyed = [(sort_key(res), i, res) for i, res in enumerate(resources)]
    keyed.sort(key=lambda item: (item[0], item[1]))
    ordered = [item[2] for item in keyed]

    # 填充同作品聚类元信息（work_group / group_size），不隐藏任何链接
    group_counts: dict[str, int] = {}
    keys: list[str | None] = []
    for res in ordered:
        key = work_key(res)
        keys.append(key)
        if key is not None:
            group_counts[key] = group_counts.get(key, 0) + 1
    for res, key in zip(ordered, keys):
        d = res.__dict__
        d["work_group"] = key
        d["group_size"] = group_counts[key] if key is not None else 1

    if not diversify:
        return ordered

    # 同一分层（失效与否 × 匹配档 × 确定性档）内轮询多样化：
    #   1. 同作品簇内优先提升不同网盘类型的镜像（如百度/阿里排在第 2 条同款夸克前），
    #      同时保持该作品得分最高的那条稳居第 0 轮；
    #   2. 用精确轮次 dup（0, 1, 2...）替代 min(dup, 1)，避免单个作品把第 2 轮全部占满；
    #   3. 绝不跨层、绝不隐藏结果。
    buckets = [item[0][:3] for item in keyed]
    clusters: dict[tuple[tuple, str], list[tuple[int, Resource]]] = {}
    for i, (res, key, bucket) in enumerate(zip(ordered, keys, buckets)):
        if key is not None:
            clusters.setdefault((bucket, key), []).append((i, res))

    dup_of: dict[int, int] = {}
    for cluster in clusters.values():
        pan_seen: dict[PanType, int] = {}
        reordered: list[tuple[int, int]] = []
        for idx, res in cluster:
            pdup = pan_seen.get(res.pan_type, 0)
            pan_seen[res.pan_type] = pdup + 1
            reordered.append((pdup, idx))
        reordered.sort()
        for occ, (_pdup, idx) in enumerate(reordered):
            dup_of[idx] = occ

    ranked = [
        (buckets[i], dup_of.get(i, 0), i, res)
        for i, res in enumerate(ordered)
    ]
    ranked.sort(key=lambda t: t[:3])
    return [t[3] for t in ranked]
