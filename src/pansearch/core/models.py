"""数据模型：适配器原始命中 → 归一化资源 → 校验结果。"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum

from pydantic import BaseModel, Field


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


class PanType(str, Enum):
    """网盘类型。百度优先，其余兜底。"""

    BAIDU = "baidu"
    QUARK = "quark"
    ALIYUN = "aliyun"
    XUNLEI = "xunlei"
    TIANYI = "tianyi"
    UC = "uc"
    P123 = "123"
    P115 = "115"
    PIKPAK = "pikpak"
    MOBILE = "mobile"
    GUANGYA = "guangya"
    LANZOU = "lanzou"
    CTFILE = "ctfile"
    DOC = "doc"
    GDRIVE = "gdrive"
    ONEDRIVE = "onedrive"
    MEGA = "mega"
    ED2K = "ed2k"
    MAGNET = "magnet"
    # 直链资源：文献（arXiv/Crossref/OpenAlex）、漫画（MangaDex）、ASMR（asmr.one/DLsite）、公版书等。
    # 学术/漫画/ASMR 这些领域用 HTTP 爬页面基本爬不到（JS 渲染 / 反爬），
    # 但它们有公开 API —— 把 API 结果当一等资源接进来。
    DIRECT = "direct"
    OTHER = "other"

    @property
    def label(self) -> str:
        return _PAN_LABELS.get(self, self.value)


_PAN_LABELS = {
    PanType.BAIDU: "百度网盘",
    PanType.QUARK: "夸克网盘",
    PanType.ALIYUN: "阿里云盘",
    PanType.XUNLEI: "迅雷云盘",
    PanType.TIANYI: "天翼云盘",
    PanType.UC: "UC网盘",
    PanType.P123: "123网盘",
    PanType.P115: "115网盘",
    PanType.PIKPAK: "PikPak",
    PanType.MOBILE: "移动云盘",
    PanType.GUANGYA: "光鸭云盘",
    PanType.LANZOU: "蓝奏云",
    PanType.CTFILE: "城通网盘",
    PanType.DOC: "在线文档",
    PanType.GDRIVE: "Google Drive",
    PanType.ONEDRIVE: "OneDrive",
    PanType.MEGA: "Mega",
    PanType.ED2K: "电驴",
    PanType.MAGNET: "磁力链接",
    PanType.DIRECT: "直链资源",
    PanType.OTHER: "其他",
}


class Status(str, Enum):
    """链接存活状态。前三态都算"存活"。"""

    ALIVE = "alive"            # ✅ 存活，提取码已验证正确
    NEED_PWD = "need_pwd"      # ✅ 存活，需要提取码
    WRONG_PWD = "wrong_pwd"    # ⚠️ 链接存活，但提取码不对
    DEAD = "dead"              # ❌ 已失效/取消/过期
    NOT_FOUND = "not_found"    # ❌ 链接不存在
    UNKNOWN = "unknown"        # ⚠️ 无法判定
    UNCHECKED = "unchecked"    # 尚未校验
    UNSUPPORTED = "unsupported"  # 该网盘暂不支持验活（≠ 有效）

    @property
    def alive(self) -> bool:
        return self in (Status.ALIVE, Status.NEED_PWD, Status.WRONG_PWD)

    @property
    def label(self) -> str:
        return _STATUS_LABELS.get(self, self.value)


_STATUS_LABELS = {
    Status.ALIVE: "有效",
    Status.NEED_PWD: "有效(需提取码)",
    Status.WRONG_PWD: "存活/码不对",
    Status.DEAD: "已失效",
    Status.NOT_FOUND: "不存在",
    Status.UNKNOWN: "未知",
    Status.UNCHECKED: "未校验",
    Status.UNSUPPORTED: "未校验(该网盘不支持)",
}


class RawHit(BaseModel):
    """适配器输出的原始命中（未归一化、未去重）。"""

    source: str                     # 插件名 / TG 频道名 / 引擎名
    kind: str                       # pansou | tg | websearch | bilibili | forum
    url: str
    pwd: str | None = None
    title: str | None = None
    size: str | None = None
    shared_at: datetime | None = None
    origin: str | None = None       # 来源页面（可点回原帖）
    relaxed: bool = False           # 是否来自"放宽查询"补搜（用于降权，避免淹没主查询结果）
    query: str | None = None        # 由哪个查询词命中（别名/补搜时用于正确打分）
    rank: int | None = None         # 同一来源/查询内的名次（RRF 多源融合用）

    @classmethod
    def fast_construct(
        cls,
        *,
        source: str,
        kind: str,
        url: str,
        pwd: str | None = None,
        title: str | None = None,
        size: str | None = None,
        shared_at: datetime | None = None,
        origin: str | None = None,
        relaxed: bool = False,
        query: str | None = None,
        rank: int | None = None,
    ) -> RawHit:
        """零校验快速构造（布局与 BaseModel.model_construct 完全一致，避免逐字段循环开销）。"""
        m = object.__new__(cls)
        object.__setattr__(m, "__dict__", {
            "source": source,
            "kind": kind,
            "url": url,
            "pwd": pwd,
            "title": title,
            "size": size,
            "shared_at": shared_at,
            "origin": origin,
            "relaxed": relaxed,
            "query": query,
            "rank": rank,
        })
        object.__setattr__(m, "__pydantic_fields_set__", _RAWHIT_FIELDS_SET.copy())
        object.__setattr__(m, "__pydantic_extra__", None)
        object.__setattr__(m, "__pydantic_private__", None)
        return m


_RAWHIT_FIELDS_SET = set(RawHit.model_fields)


class VerifyResult(BaseModel):
    status: Status
    errno: int | None = None
    method: str | None = None       # baidu | quark | aliyun | 115 | tianyi（cache: 前缀表示来自缓存）
    checked_at: datetime = Field(default_factory=now_utc)
    note: str | None = None
    # 验活接口顺带返回的**真实资源名**（阿里/115/天翼 都会给），用于补全标题
    title_hint: str | None = None
    # 验活接口顺带返回的资源大小提示（可选）
    size_hint: str | None = None
    # 提取码是否被接口**真正校验**过。
    # 百度 share/verify 与 115 receive_code 会校验；夸克/阿里/天翼的接口不校验提取码，
    # 所以不能用"码已验证"来宣称它们可用。
    pwd_verified: bool = False

    def fast_clone(self) -> VerifyResult:
        """零校验浅拷贝（所有字段均不可变，等价 deepcopy 且快 ~50 倍）。"""
        m = object.__new__(type(self))
        object.__setattr__(m, "__dict__", self.__dict__.copy())
        object.__setattr__(m, "__pydantic_fields_set__", self.__pydantic_fields_set__.copy())
        object.__setattr__(m, "__pydantic_extra__", None)
        object.__setattr__(m, "__pydantic_private__", None)
        return m


class Resource(BaseModel):
    """归一化 + 去重后的资源条目。"""

    key: str
    pan_type: PanType
    url: str
    surl: str | None = None
    pwd: str | None = None
    title: str | None = None
    size: str | None = None
    shared_at: datetime | None = None
    sources: list[str] = Field(default_factory=list)
    kinds: list[str] = Field(default_factory=list)
    origins: list[str] = Field(default_factory=list)
    hit_count: int = 1
    # 是否由"主查询"命中（False = 只被放宽查询命中）；用于降权，避免补搜结果淹没主结果
    from_primary: bool = True
    # 主查询/等价别名；补搜词不能冒充原始搜索意图。
    queries: list[str] = Field(default_factory=list)
    titles: list[str] = Field(default_factory=list)  # 去重时保留不同来源的标题证据
    relevance: float = 0.0
    # Reciprocal Rank Fusion：Σ 1/(60+rank)。多路召回都排前面的资源更可信，
    # 比"命中次数"更能反映"多个独立来源都认为它相关"。
    rrf: float = 0.0
    verify: VerifyResult | None = None
    score: float = 0.0
    work_group: str | None = None
    group_size: int = 1

    @classmethod
    def fast_construct(
        cls,
        *,
        key: str,
        pan_type: PanType,
        url: str,
        surl: str | None,
        pwd: str | None,
        title: str | None,
        titles: list[str],
        size: str | None,
        shared_at: datetime | None,
        sources: list[str],
        kinds: list[str],
        origins: list[str],
        hit_count: int,
        from_primary: bool,
        queries: list[str],
        rrf: float,
    ) -> Resource:
        """零校验快速构造（布局与 BaseModel.model_construct 完全一致）。"""
        m = object.__new__(cls)
        object.__setattr__(m, "__dict__", {
            "key": key,
            "pan_type": pan_type,
            "url": url,
            "surl": surl,
            "pwd": pwd,
            "title": title,
            "size": size,
            "shared_at": shared_at,
            "sources": sources,
            "kinds": kinds,
            "origins": origins,
            "hit_count": hit_count,
            "from_primary": from_primary,
            "queries": queries,
            "titles": titles,
            "relevance": 0.0,
            "rrf": rrf,
            "verify": None,
            "score": 0.0,
            "work_group": None,
            "group_size": 1,
        })
        object.__setattr__(m, "__pydantic_fields_set__", _RESOURCE_FIELDS_SET.copy())
        object.__setattr__(m, "__pydantic_extra__", None)
        object.__setattr__(m, "__pydantic_private__", None)
        return m

    def fast_clone(self) -> Resource:
        """深拷贝单条 Resource（复制全部可变列表与 VerifyResult，替代极慢的 copy.deepcopy）。"""
        d = self.__dict__
        v = d["verify"]
        m = object.__new__(type(self))
        object.__setattr__(m, "__dict__", {
            "key": d["key"],
            "pan_type": d["pan_type"],
            "url": d["url"],
            "surl": d["surl"],
            "pwd": d["pwd"],
            "title": d["title"],
            "size": d["size"],
            "shared_at": d["shared_at"],
            "sources": list(d["sources"]),
            "kinds": list(d["kinds"]),
            "origins": list(d["origins"]),
            "hit_count": d["hit_count"],
            "from_primary": d["from_primary"],
            "queries": list(d["queries"]),
            "titles": list(d["titles"]),
            "relevance": d["relevance"],
            "rrf": d["rrf"],
            "verify": v.fast_clone() if isinstance(v, VerifyResult) else v,
            "score": d["score"],
            "work_group": d["work_group"],
            "group_size": d["group_size"],
        })
        object.__setattr__(m, "__pydantic_fields_set__", self.__pydantic_fields_set__.copy())
        object.__setattr__(m, "__pydantic_extra__", None)
        object.__setattr__(m, "__pydantic_private__", None)
        return m

    @property
    def status(self) -> Status:
        return self.verify.status if self.verify else Status.UNCHECKED

    @property
    def pwd_verified(self) -> bool:
        return bool(self.verify and self.verify.pwd_verified)

    @property
    def usable(self) -> bool:
        """我们敢为这条链接背书：确认存活，且（无提取码，或提取码已被接口校验通过）。

        百度 share/verify 失效后，带提取码的百度链接拿不到这个状态 ——
        于是它们不再享受"百度优先"，也就不会仅因域名是百度就压过
        已验证可用的夸克/阿里链接。
        """
        if self.status is not Status.ALIVE:
            return False
        return (not self.pwd) or self.pwd_verified

    @property
    def status_label(self) -> str:
        """展示用状态：只有接口真正校验过提取码，才敢说"码已验证"。"""
        if self.status is Status.ALIVE:
            if self.pwd_verified:
                return "有效(码已验证)"
            return "有效(码未验证)" if self.pwd else "有效"
        return self.status.label

    def open_url(self) -> str:
        """可直接打开的一键链接（百度带提取码）。"""
        if self.pan_type is PanType.BAIDU and self.surl and self.pwd:
            return f"https://pan.baidu.com/s/{self.surl}?pwd={self.pwd}"
        return self.url

    def copy_text(self) -> str:
        """一键复制用文本。"""
        if self.pan_type is PanType.BAIDU and self.surl:
            base = f"https://pan.baidu.com/s/{self.surl}"
            return f"{base} 提取码: {self.pwd}" if self.pwd else base
        return f"{self.url} 提取码: {self.pwd}" if self.pwd else self.url

    def to_row(self) -> dict:
        return {
            "标题": self.title or "",
            "网盘": self.pan_type.label,
            "链接": self.open_url(),
            "提取码": self.pwd or "",
            "状态": self.status_label,
            "来源": "; ".join(self.sources[:3]),
            "命中次数": self.hit_count,
            "大小": self.size or "",
            "分享时间": self.shared_at.strftime("%Y-%m-%d") if self.shared_at else "",
            "来源页面": self.origins[0] if self.origins else "",
        }


_RESOURCE_FIELDS_SET = set(Resource.model_fields)
