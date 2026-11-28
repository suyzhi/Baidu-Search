"""排序打分：相关性 × 来源权重 × 存活状态 × 新鲜度 + 多源命中加成。"""

from __future__ import annotations

import math
import re
from datetime import datetime, timezone
from functools import lru_cache

from ..core.config import cfg_float, pan_priority, scoring_cfg
from ..core.models import PanType, Resource, Status
from ..parsing.query import (
    MODIFIERS,
    matching_text,
    normalize_text,
    query_info,
    query_terms,
    season_number,
    subject_terms,
    term_present,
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


@lru_cache(maxsize=4096)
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


def _subject_present(
    title: str,
    term: str,
    *,
    allow_follow: frozenset[str] = frozenset(),
) -> bool:
    """主题词匹配：纯中文主题词仅在紧接假复合词后缀（如「沙丘鹤」「流浪地球仪」）时拒判。"""
    norm_term = normalize_text(term)
    if not norm_term:
        return False
    if norm_term in MODIFIERS or not _PURE_CJK_TERM_RE.fullmatch(norm_term):
        return term_present(title, norm_term)
    norm_title = matching_text(title)
    if not norm_title:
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


def _title_has_season(title: str, target: int) -> bool:
    """检查标题里是否包含等价季数（第二季 ≡ 第2季 ≡ S02 ≡ S2 ≡ S02E01）。"""
    for m in _TITLE_SEASON_RE.finditer(title):
        if m.group(1) is not None:
            if int(m.group(1)) == target:
                return True
        elif season_number(m.group(0)) == target:
            return True
    return False


def _sequel_match(title: str, prev: str, digit: str) -> bool:
    pat = _local_term_pattern(prev).pattern
    return bool(re.search(pat + r"[\s:：._-]*" + re.escape(digit) + r"(?!\d)", title))


def _term_match_detail(title: str, terms: list[str]) -> tuple[int, bool]:
    """统计标题命中的查询词数，并标记是否缺失显式续集编号或季数。

    1. 4 位年份/版本号（如 Office 2021、2077）使用独立数字边界 `(?<!\\d)term(?!\\d)`，
       允许中间夹入产品后缀（如 `Microsoft Office LTSC 2021`）。
    2. 1-3 位续集编号仍需紧贴前词，防止「沙丘 2」误中 `2026`/`1080p`。
    3. 季数词通过 `season_number()` 做跨写法等价匹配（第二季 ≡ 第2季 ≡ S02 ≡ S2）。
    """
    matched = 0
    missing_sequel_or_season = False
    for i, term in enumerate(terms):
        if term.isdigit() and len(term) == 4:
            if re.search(r"(?<!\d)" + re.escape(term) + r"(?!\d)", title):
                matched += 1
            continue
        if term.isdigit() and i > 0:
            prev = terms[i - 1]
            hit = _sequel_match(title, prev, term)
            if not hit and prev in MODIFIERS:
                for back in range(i - 2, -1, -1):
                    if terms[back] not in MODIFIERS and not terms[back].isdigit():
                        hit = _sequel_match(title, terms[back], term)
                        break
            if hit:
                matched += 1
            elif len(term) <= 2:
                missing_sequel_or_season = True
            continue
        snum = season_number(term)
        if snum is not None:
            if _title_has_season(title, snum) or term_present(title, term):
                matched += 1
            else:
                missing_sequel_or_season = True
            continue
        if term not in MODIFIERS and _PURE_CJK_TERM_RE.fullmatch(term):
            if _subject_present(title, term, allow_follow=_allow_follow_for(term, terms)):
                matched += 1
        elif term_present(title, term):
            matched += 1
    return matched, missing_sequel_or_season


def _matched_terms(title: str, terms: list[str]) -> int:
    """统计标题命中了几个查询词。"""
    return _term_match_detail(title, terms)[0]


@lru_cache(maxsize=32768)
def _title_relevance(title: str, kw: str) -> float:
    info = query_info(kw)
    terms = info.terms
    if not terms:
        return 1.0
    if not title:
        return 0.3
    matched, missing_sequel_or_season = _term_match_detail(title, terms)
    # 多个具体主题共同定义意图。最高 IDF 只能用来检索，不能用一个
    # learning 代替 machine learning，也不能用“合成器”代替 Serum。
    subject_present = (
        all(
            _subject_present(title, t, allow_follow=_allow_follow_for(t, terms))
            for t in info.required
        )
        if info.required
        else bool(matched)
    )
    if matched == len(terms):
        return 1.0 if title.startswith(terms[0]) else 0.95
    if not subject_present:
        return round(0.15 + 0.25 * matched / len(terms), 4) if matched else 0.1
    rel = round(0.45 + 0.55 * matched / len(terms), 4)
    # 查询明确指定了续集号或季数但标题缺失时，压回 Tier 1（<0.85），
    # 避免「流浪地球 4K HDR」和「流浪地球 2 4K HDR」共享最高档。
    if missing_sequel_or_season:
        rel = min(rel, 0.84)
    return rel


def _relevance_single(res: Resource, kw: str, *, title: str | None = None) -> float:
    return _title_relevance(matching_text(title if title is not None else (res.title or "")),
                            normalize_text(kw))


def _queries(res: Resource, kw: str) -> tuple[str, ...]:
    # res.queries 仅存放主查询/等价别名，补搜绝不能参与评分或过滤。
    return tuple(dict.fromkeys(normalize_text(q) for q in [kw, *res.queries] if q)) or ("",)


def _titles(res: Resource) -> tuple[str, ...]:
    return tuple(dict.fromkeys(t for t in [res.title, *res.titles] if t)) or ("",)


def _relevance(res: Resource, kw: str) -> float:
    return max(_relevance_single(res, q, title=t) for q in _queries(res, kw) for t in _titles(res))


def confidently_irrelevant(res: Resource, kw: str) -> bool:
    """评分和过滤使用同一组具体主题、别名和文本归一规则。

    无标题与未知跨语言标题仍保留。通用标题不能推翻另一来源的具体标题证据。
    """
    titles = tuple(dict.fromkeys(matching_text(t) for t in _titles(res)))
    informative = [t for t in titles if query_info(t).subjects and t not in
                   {"文件", "文件夹", "未命名", "download", "untitled"}]
    if not informative:
        return False
    queries = _queries(res, kw)
    for q in queries:
        qinfo = query_info(q)
        required = qinfo.required
        if not required or any(
            all(
                _subject_present(t, term, allow_follow=_allow_follow_for(term, qinfo.terms))
                for term in required
            )
            for t in informative
        ):
            return False
    # 中文名称可能对应尚未配置的英文译名；只能标成低相关，不能判定无关。
    if any(re.search(r"[\u3400-\u9fff]", t) for t in query_info(kw).required):
        if all(not re.search(r"[\u3400-\u9fff]", t) for t in informative):
            return False
    return True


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

    return round(score * _status_weight(res, cfg), 6)


def score_all(resources: list[Resource], kw: str) -> list[Resource]:
    cfg = scoring_cfg()
    for res in resources:
        queries = _queries(res, kw)
        rated = [(t, max(_relevance_single(res, q, title=t) for q in queries))
                 for t in _titles(res)]
        title, relevance = max(rated, key=lambda pair: (pair[1], len(pair[0])))
        res.title = title or None
        res.relevance = relevance
        res.score = score_resource(res, kw, cfg, relevance_value=relevance)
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
    r"(?:4k|8k|2160p|1080p|720p|remux|hdr|sdr|更新至|第\d+集|全\d+集|s\d{1,2}e\d+)",
    re.I,
)
_WORK_LEAD_PROMO = re.compile(
    r"^(?:强烈推荐|热播推荐|每日推荐|精品推荐|精选推荐|热门资源|最新分享|重磅推荐|力荐|推荐|置顶|分享|搬运|转存)"
    r"(?=[\s:：!！\U00010000-\U0010ffff\u2600-\u27bf【\[])"
)
_WORK_LEAD_LABEL = re.compile(
    r"^(?:资源名称|资源名|名称简介|电影名|影片名|作品名|专辑名|文件名|名称|片名|剧名|书名|资源|标题)\s*[:：]\s*"
)
_WORK_TRAIL_AT = re.compile(r"(?:\s+@[a-z0-9_]{3,})+\s*$", re.I)
_WORK_TRAIL_PROMO = re.compile(
    r"(?:[\s\-—|/｜•·,，。()（）【】\[\]]*"
    r"(?:手机转存防失联|转存防失联|失效不补|防失联|欢迎关注[^\s]*|关注频道[^\s]*|更多资源[^\s]*|"
    r"(?:百度|夸克|阿里|迅雷|天翼|移动|115|123|uc)?(?:网盘|云盘)(?:资源)?(?:分享|转存|下载|链接|地址|合集|搬运|整理|首发)?|"
    r"(?:网盘|云盘)?(?:资源)?(?:分享|转存|搬运|整理|首发))(?=\s|$))+$",
    re.I,
)
_WORK_2160P_RE = re.compile(r"(?<![a-z0-9])2160p(?![a-z0-9])", re.I)
_WORK_SEASON_RE = re.compile(
    r"(?:第([一二两三四五六七八九十百零〇\d]+)季|(?<![a-z0-9])s0?(\d{1,2})(?![a-z0-9]))",
    re.I,
)


def _normalize_work_title(raw: str) -> str:
    text = matching_text(raw).strip()
    if not text:
        return ""
    # 剥离 TG 转发常见前缀（标签 / #话题 / 推荐语 / 名称： / 列表编号 / emoji）
    for _ in range(8):
        prev = text
        text = _WORK_LEAD_DECOR.sub("", text)
        text = _WORK_LEAD_HASH.sub("", text)
        bm = _WORK_LEAD_BRACKET.match(text)
        if bm:
            inner = (bm.group(1) or bm.group(2) or "").strip()
            rest = text[bm.end():]
            if len(rest.strip()) >= 4 and not _WORK_KEEP_TAG.search(inner):
                text = rest
        text = _WORK_LEAD_PROMO.sub("", text)
        text = _WORK_LEAD_DECOR.sub("", text)
        text = _WORK_LEAD_LABEL.sub("", text)
        lm = _WORK_LEAD_LIST.match(text)
        if lm and len(text[lm.end():].strip()) >= 4:
            text = text[lm.end():]
        text = text.strip()
        if text == prev:
            break

    # 剥离尾部频道署名与网盘分享宣传语（保留主干 >=4 字符时才剥）
    stripped = _WORK_TRAIL_AT.sub("", text).strip()
    stripped = _WORK_TRAIL_PROMO.sub("", stripped).strip()
    if len(_WORK_NOISE.sub("", stripped)) >= 4:
        text = stripped

    # 等价清晰度与季数归一（保留集数/1080p/remux 等版本区分）
    text = _WORK_2160P_RE.sub("4k", text)

    def _season_sub(m: re.Match) -> str:
        num = int(m.group(2)) if m.group(2) is not None else season_number(m.group(0))
        return f"s{num:02d}" if num else m.group(0)

    text = _WORK_SEASON_RE.sub(_season_sub, text)
    return text


def work_key(res: Resource) -> str | None:
    """"同一作品"的规范化指纹：剥离 TG 模板前后缀、归一 2160p→4k / 第N季→sNN。

    仍保持保守，不合并版本/集数差异（「更新至04集」「更新至05集」、4K 与 1080P
    保持独立）；标题太短（<4 个有效字符）不参与分组。
    """
    norm = _WORK_NOISE.sub("", _normalize_work_title(res.title or "").casefold())
    return norm[:WORK_KEY_CHARS] if len(norm) >= 4 else None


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
    confirmed_dead = {Status.DEAD, Status.NOT_FOUND}
    alive_set = {Status.ALIVE}
    partial = {Status.NEED_PWD, Status.WRONG_PWD}

    def sort_key(res: Resource):
        st = res.status
        dead = 1 if st in confirmed_dead else 0
        if not alive_first:
            dead = 0
        if st in alive_set:
            tier = 0
        elif st in partial:
            tier = 1
        else:
            tier = 2
        # 只在分数相同时才用"可确认可用"和网盘优先级决胜，
        # 避免它们盖过相关性差异
        not_usable = 0 if res.usable else 1
        pan_rank = prio.get(res.pan_type.value, len(prio))
        # 先比较匹配程度，再在相近结果里比较存活状态。
        relevance_tier = 0 if res.relevance >= 0.85 else 1 if res.relevance >= 0.45 else 2
        return (dead, relevance_tier, tier, -res.score, not_usable, pan_rank)

    ordered = sorted(resources, key=sort_key)

    # 填充同作品聚类元信息（work_group / group_size），不隐藏任何链接
    group_counts: dict[str, int] = {}
    keys: list[str | None] = []
    for res in ordered:
        key = work_key(res)
        keys.append(key)
        if key is not None:
            group_counts[key] = group_counts.get(key, 0) + 1
    for res, key in zip(ordered, keys):
        res.work_group = key
        res.group_size = group_counts[key] if key is not None else 1

    if not diversify:
        return ordered

    # 同一分层（失效与否 × 匹配档 × 确定性档）内轮询多样化：
    #   1. 同作品簇内优先提升不同网盘类型的镜像（如百度/阿里排在第 2 条同款夸克前），
    #      同时保持该作品得分最高的那条稳居第 0 轮；
    #   2. 用精确轮次 dup（0, 1, 2...）替代 min(dup, 1)，避免单个作品把第 2 轮全部占满；
    #   3. 绝不跨层、绝不隐藏结果。
    buckets = [sort_key(res)[:3] for res in ordered]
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
