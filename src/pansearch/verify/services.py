"""非百度网盘验活器（夸克 / 阿里云盘 / 115 / 天翼189）。

实测校准于 2026-09-12（真实链接 + 伪造 ID 交叉验证）：

| 网盘     | 接口                                                              | 存活              | 需码          | 码错          | 失效                  |
|----------|-------------------------------------------------------------------|-------------------|---------------|---------------|-----------------------|
| 夸克     | POST drive-pc.quark.cn/1/clouddrive/share/sharepage/token          | code 0 + stoken   | —             | —             | code 41006 / HTTP 404 |
| 阿里云盘 | POST api.aliyundrive.com/adrive/v3/share_link/get_share_by_anonymous | 200 + share_name | —            | —             | 404 NotFound.ShareLink|
| 115      | GET  webapi.115.com/share/snap                                     | state true        | errno 4100012 | errno 4100008 | errno 990002          |
| 天翼189  | GET  cloud.189.cn/api/open/share/getShareInfoByCodeV2.action       | 200 + <shareVO>   | needAccessCode| —             | 400 ShareInfoNotFound |

暂不支持（接口需验证码 / 已变更）：迅雷、UC、123网盘、PikPak、磁力。
这些会保持 "unsupported" 状态 —— 注意 **unsupported ≠ 有效**。
"""

from __future__ import annotations

import asyncio
import base64
import html as html_mod
import re
import urllib.parse
from datetime import datetime, timezone

import httpx

from ..core.config import cfg_float, cfg_int
from ..core.models import PanType, Status
from ..parsing.normalize import safe_hostname, safe_urlsplit
from .base import ServiceVerifier, decide_status, format_size_bytes, path_id


class QuarkVerifier(ServiceVerifier):
    name = "quark"
    pan_types = (PanType.QUARK,)
    default_qps = 4.0
    referer = "https://pan.quark.cn/"

    async def check(self, res, client):
        share_id = path_id(res.url)
        if not share_id:
            return self._status("unknown", note="无法解析分享 ID", method=self.name)
        resp = await client.post(
            "https://drive-pc.quark.cn/1/clouddrive/share/sharepage/token",
            params={"pr": "ucpro", "fr": "pc", "uc_param_str": ""},
            json={"pwd_id": share_id, "passcode": res.pwd or ""},
            headers={"Referer": self.referer},
        )
        sig = self._observe_response(resp)
        if sig.circuit_failure:
            return self._status(
                "unknown",
                errno=resp.status_code,
                note=f"HTTP {resp.status_code}",
                method=self.name,
            )
        # 先解析 JSON，避免 WAF/CDN 返回 HTML 404 被误判为 not_found 写进永久死链
        try:
            payload = resp.json()
        except ValueError:
            return self._status(
                "unknown",
                errno=resp.status_code,
                note="非 JSON 响应",
                method=self.name,
            )
        if not isinstance(payload, dict):
            return self._status(
                "unknown",
                errno=resp.status_code,
                note="非 JSON 响应",
                method=self.name,
            )

        code = payload.get("code")
        message = payload.get("message")
        status = decide_status(self.cfg.get("code") or {}, code) if code is not None else "unknown"
        if status == "unknown" and (code is not None or message):
            # 精确 code 对不上时按关键字模糊匹配，避免接口改文案就全变 unknown
            text = f"{code if code is not None else ''} {message or ''}"
            for needle, value in (self.cfg.get("code_contains") or {}).items():
                if needle.lower() in text.lower():
                    status = value
                    break
        if status == "unknown" and code is None:
            by_http = decide_status(self.cfg.get("http") or {}, resp.status_code)
            if by_http != "unknown":
                status = by_http
        if (
            status == "unknown"
            and resp.status_code == 200
            and payload.get("status") == 200
            and code in (None, 0)
        ):
            status = "alive"

        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        title = data.get("title") or payload.get("share_name")
        note = None if status == "alive" else str(message or "")[:60] or None
        errno = code if isinstance(code, int) else (resp.status_code if status != "alive" else None)
        return self._status(
            status,
            errno=errno,
            note=note,
            method=self.name,
            title_hint=title,
        )


class AliyunVerifier(ServiceVerifier):
    name = "aliyun"
    pan_types = (PanType.ALIYUN,)
    default_qps = 4.0
    referer = "https://www.alipan.com/"

    async def check(self, res, client):
        share_id = path_id(res.url)
        if not share_id:
            return self._status("unknown", note="无法解析分享 ID", method=self.name)
        resp = await client.post(
            "https://api.aliyundrive.com/adrive/v3/share_link/get_share_by_anonymous",
            json={"share_id": share_id},
            headers={"Referer": self.referer, "Origin": self.referer.rstrip("/")},
        )
        sig = self._observe_response(resp)
        if sig.circuit_failure:
            return self._status(
                "unknown",
                errno=resp.status_code,
                note=f"HTTP {resp.status_code}",
                method=self.name,
            )
        try:
            payload = resp.json()
        except ValueError:
            return self._status(
                "unknown",
                errno=resp.status_code,
                note="非 JSON 响应",
                method=self.name,
            )
        if not isinstance(payload, dict):
            return self._status(
                "unknown",
                errno=resp.status_code,
                note="非 JSON 响应",
                method=self.name,
            )
        code = payload.get("code")
        if code:
            status = decide_status(self.cfg.get("code") or {}, code)
            if status == "unknown":
                text = f"{code} {payload.get('message') or ''}"
                for needle, value in (self.cfg.get("code_contains") or {}).items():
                    if needle.lower() in text.lower():
                        status = value
                        break
            return self._status(
                status,
                note=str(payload.get("message") or "")[:60] or None,
                method=self.name,
            )
        by_http = decide_status(self.cfg.get("http") or {}, resp.status_code)
        if by_http != "unknown":
            return self._status(by_http, errno=resp.status_code, method=self.name)
        if resp.status_code != 200:
            # 非 200 又没有 code 字段（429 限流 / 5xx / 403…）**不是"存活"**。
            # 原代码会径直走到下面的 alive，把一个被限流的检查显示成"有效"，
            # 还会写进验活缓存（TTL 6h）—— 之后一直用缓存里的假 ALIVE。
            # 夸克/115/天翼在同样情况下都返回 unknown。
            return self._status(
                "unknown",
                errno=resp.status_code,
                note=f"HTTP {resp.status_code}",
                method=self.name,
            )

        # 有 expiration 字段时据此判过期
        expiration = payload.get("expiration")
        if expiration:
            try:
                when = datetime.fromisoformat(str(expiration).replace("Z", "+00:00"))
                if when.tzinfo is None:
                    when = when.replace(tzinfo=timezone.utc)
                if when < datetime.now(timezone.utc):
                    return self._status("dead", note=f"分享已于 {expiration} 过期", method=self.name)
            except ValueError:
                pass
        return self._status("alive", method=self.name, title_hint=payload.get("share_name"))


class Pan115Verifier(ServiceVerifier):
    name = "115"
    pan_types = (PanType.P115,)
    default_qps = 3.0
    referer = "https://115.com/"
    # 115 的 receive_code 会被服务端真正校验，所以能判定"码已验证"
    validates_password = True

    async def check(self, res, client):
        code = path_id(res.url)
        if not code:
            return self._status("unknown", note="无法解析分享 code", method=self.name)
        resp = await client.get(
            "https://webapi.115.com/share/snap",
            params={"share_code": code, "offset": 0, "limit": 10, "receive_code": res.pwd or ""},
            headers={"Referer": self.referer},
        )
        sig = self._observe_response(resp)
        if sig.circuit_failure:
            return self._status(
                "unknown",
                errno=resp.status_code,
                note=f"HTTP {resp.status_code}",
                method=self.name,
            )
        try:
            payload = resp.json()
        except ValueError:
            return self._status(
                "unknown",
                errno=resp.status_code,
                note="非 JSON 响应",
                method=self.name,
            )
        if not isinstance(payload, dict):
            return self._status(
                "unknown",
                errno=resp.status_code,
                note="非 JSON 响应",
                method=self.name,
            )
        errno = payload.get("errno")
        errno_map_ = self.cfg.get("errno") or {}
        if payload.get("state") is True and str(errno) == "0":
            data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
            shareinfo = data.get("shareinfo") if isinstance(data.get("shareinfo"), dict) else {}
            title = shareinfo.get("share_title")
            raw_size = shareinfo.get("file_size")
            if raw_size in (None, "", 0, "0"):
                raw_size = data.get("file_size")
            if raw_size in (None, "", 0, "0"):
                raw_size = payload.get("file_size")
            return self._status(
                "alive",
                errno=0,
                method=self.name,
                pwd_verified=bool(res.pwd),
                title_hint=title,
                size_hint=format_size_bytes(raw_size),
            )
        status = decide_status(errno_map_, errno, "unknown")
        if status == "unknown" and payload.get("state") is False:
            status = str(self.cfg.get("state_false_default") or "unknown")
        note = str(payload.get("error") or "")[:60] or None
        return self._status(
            status,
            errno=errno if isinstance(errno, int) else None,
            note=note,
            method=self.name,
        )


class TianyiVerifier(ServiceVerifier):
    name = "tianyi"
    pan_types = (PanType.TIANYI,)
    default_qps = 3.0
    referer = "https://cloud.189.cn/"

    async def check(self, res, client):
        code = path_id(res.url)
        if not code:
            return self._status("unknown", note="无法解析分享 code", method=self.name)
        resp = await client.get(
            "https://cloud.189.cn/api/open/share/getShareInfoByCodeV2.action",
            params={"shareCode": code},
            headers={"Referer": self.referer},
        )
        sig = self._observe_response(resp)
        if sig.circuit_failure:
            return self._status(
                "unknown",
                errno=resp.status_code,
                note=f"HTTP {resp.status_code}",
                method=self.name,
            )
        text = resp.text
        if resp.status_code == 200 and re.search(r"<shareVO[\s>]", text):
            m_name = re.search(r"<fileName>(.*?)</fileName>", text, re.S)
            title = m_name.group(1).strip() if m_name else None
            m_size = re.search(r"<fileSize>\s*([^<]+?)\s*</fileSize>", text, re.S)
            size_hint = format_size_bytes(m_size.group(1)) if m_size else None
            m_need = re.search(r"<needAccessCode>\s*([^<]+?)\s*</needAccessCode>", text, re.S)
            need_pwd = bool(m_need and m_need.group(1).strip().lower() in ("1", "true"))
            if need_pwd and not res.pwd:
                return self._status(
                    "need_pwd",
                    errno=200,
                    note="需要访问码",
                    method=self.name,
                    title_hint=title,
                    size_hint=size_hint,
                )
            return self._status(
                "alive",
                errno=200,
                method=self.name,
                pwd_verified=False,
                title_hint=title,
                size_hint=size_hint,
            )
        for key, value in (self.cfg.get("xml") or {}).items():
            if f"<code>{key}</code>" in text:
                return self._status(value, errno=resp.status_code, note=key, method=self.name)
        # 仅在确认返回了 <error> XML 时才按 http: "400" 判 not_found，避免网关/WAF 400 误杀
        if re.search(r"<error[\s>]", text):
            by_http = decide_status(self.cfg.get("http") or {}, resp.status_code)
            return self._status(by_http, errno=resp.status_code, method=self.name)
        return self._status(
            "unknown",
            errno=resp.status_code,
            note=f"HTTP {resp.status_code}" if resp.status_code != 200 else "非预期响应",
            method=self.name,
        )


_DEFAULT_MAGNET_TRACKERS: tuple[str, ...] = (
    "http://tracker.opentrackr.org:1337/scrape",
    "http://nyaa.tracker.wf:7777/scrape",
    "http://open.tracker.cl:1337/scrape",
)
_BTIH_EXTRACT_RE = re.compile(r"btih:([A-Fa-f0-9]{40}|[A-Za-z2-7]{32})(?![A-Za-z0-9])", re.I)
_TITLE_TAG_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_LANZOU_DEAD_MARKERS: tuple[str, ...] = (
    "文件取消分享", "文件不存在", "分享已失效", "来晚啦",
    "文件已被删除", "此链接分享内容可能因为", "链接不存在",
)
_LANZOU_PWD_MARKERS: tuple[str, ...] = ("passwddiv", "请输入密码", "输入密码", "访问密码")
_MEGA_PARSE_RE = re.compile(
    r"(?:/(file|folder)/([A-Za-z0-9_-]{6,})|#(F?)!([A-Za-z0-9_-]{6,}))",
    re.I,
)


def _bdecode_at(data: bytes, idx: int = 0) -> tuple[object, int]:
    """轻量纯 Python bencode 解码器（仅用于 BEP-48 HTTP Tracker Scrape 响应）。"""
    if idx >= len(data):
        raise ValueError("unexpected EOF")
    tag = data[idx : idx + 1]
    if tag == b"i":
        end = data.index(b"e", idx + 1)
        return int(data[idx + 1 : end]), end + 1
    if tag == b"l":
        idx += 1
        items: list[object] = []
        while idx < len(data) and data[idx : idx + 1] != b"e":
            val, idx = _bdecode_at(data, idx)
            items.append(val)
        if idx >= len(data):
            raise ValueError("unterminated list")
        return items, idx + 1
    if tag == b"d":
        idx += 1
        mapping: dict[bytes, object] = {}
        while idx < len(data) and data[idx : idx + 1] != b"e":
            key, idx = _bdecode_at(data, idx)
            val, idx = _bdecode_at(data, idx)
            if isinstance(key, bytes):
                mapping[key] = val
        if idx >= len(data):
            raise ValueError("unterminated dict")
        return mapping, idx + 1
    colon = data.index(b":", idx)
    length = int(data[idx:colon])
    if length < 0 or colon + 1 + length > len(data):
        raise ValueError("invalid bytes length")
    start = colon + 1
    return data[start : start + length], start + length


def _magnet_infohash_bytes(url: str) -> bytes | None:
    """从 magnet:?xt=urn:btih:... 解析 20 字节原始 infohash（兼容 40 位 hex 与 32 位 base32）。"""
    m = _BTIH_EXTRACT_RE.search(url or "")
    if not m:
        return None
    token = m.group(1)
    if len(token) == 40:
        try:
            raw = bytes.fromhex(token)
        except ValueError:
            return None
    elif len(token) == 32:
        try:
            raw = base64.b32decode(token.upper())
        except ValueError:
            return None
    else:
        return None
    if len(raw) != 20 or raw == b"\x00" * 20:
        return None
    return raw


def _magnet_scrape_trackers(url: str, configured: list[str] | tuple[str, ...]) -> list[str]:
    """合并磁力链接自带的 HTTP(S) tracker（/announce -> /scrape）与配置的公共 scrape 节点。"""
    out: list[str] = []
    seen: set[str] = set()
    # 先收集磁力自带的最多 2 个 HTTP(S) tracker（按 BEP-48 转换路径）
    qs = urllib.parse.parse_qs(safe_urlsplit(url).query)
    embedded = 0
    for tr in qs.get("tr") or []:
        t = tr.strip()
        if not t.lower().startswith(("http://", "https://")):
            continue
        idx = t.rfind("/announce")
        if idx < 0:
            continue
        scrape_url = t[:idx] + "/scrape" + t[idx + len("/announce") :]
        if scrape_url not in seen:
            seen.add(scrape_url)
            out.append(scrape_url)
            embedded += 1
            if embedded >= 2:
                break
    for tr in configured:
        t = str(tr or "").strip()
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return out


class MagnetVerifier(ServiceVerifier):
    """磁力链接验活器（BEP-48 HTTP Tracker Scrape）。

    并发查询磁力自带 HTTP tracker 与公共开源 scrape 节点：
      * 任一节点回报 seeders > 0 -> ALIVE（附“做种 N / 下载 M”提示）
      * 0 做种但 leechers > 0 -> UNKNOWN（仍有活跃节点，不误杀）
      * ≥ min_trackers 个节点正常返回 200 bencode 且全为 0 做种 / 0 下载 -> DEAD（无活跃做种）
      * 节点不可达或超时 -> UNKNOWN（绝不误判死链）
    """

    name = "magnet"
    pan_types = (PanType.MAGNET,)
    default_qps = 8.0

    async def check(self, res, client):
        raw_hash = _magnet_infohash_bytes(res.url)
        if raw_hash is None:
            return self._status("not_found", note="无效或全零磁力 infohash", method=self.name)
        configured = self.cfg.get("trackers") or _DEFAULT_MAGNET_TRACKERS
        trackers = _magnet_scrape_trackers(res.url, configured)
        if not trackers:
            return self._status("unknown", note="未配置可用 Tracker", method=self.name)

        scrape_timeout = max(0.5, cfg_float(self.cfg, "scrape_timeout", 3.5))
        encoded = urllib.parse.quote_from_bytes(raw_hash)

        async def _probe(tracker_url: str) -> tuple[bool, int, int]:
            sep = "&" if "?" in tracker_url else "?"
            try:
                resp = await client.get(f"{tracker_url}{sep}info_hash={encoded}", timeout=scrape_timeout)
            except httpx.HTTPError:
                return False, 0, 0
            if resp.status_code != 200 or not resp.content.startswith(b"d"):
                return False, 0, 0
            try:
                decoded, _ = _bdecode_at(resp.content, 0)
            except (ValueError, IndexError):
                return False, 0, 0
            if not isinstance(decoded, dict):
                return False, 0, 0
            files = decoded.get(b"files")
            if not isinstance(files, dict):
                return False, 0, 0
            entry = files.get(raw_hash)
            if not isinstance(entry, dict):
                return True, 0, 0
            seeders = int(entry.get(b"complete") or 0) if isinstance(entry.get(b"complete"), int) else 0
            leechers = int(entry.get(b"incomplete") or 0) if isinstance(entry.get(b"incomplete"), int) else 0
            return True, max(0, seeders), max(0, leechers)

        results = await asyncio.gather(*(_probe(u) for u in trackers), return_exceptions=True)
        responded = 0
        best_seeders = 0
        best_leechers = 0
        for item in results:
            if isinstance(item, BaseException):
                continue
            ok, seeders, leechers = item
            if ok:
                responded += 1
                if seeders > best_seeders:
                    best_seeders = seeders
                if leechers > best_leechers:
                    best_leechers = leechers

        if best_seeders > 0:
            return self._status(
                "alive",
                note=f"做种 {best_seeders} / 下载 {best_leechers}",
                method=self.name,
            )
        if best_leechers > 0:
            return self._status(
                "unknown",
                note=f"0 做种 / {best_leechers} 下载中",
                method=self.name,
            )
        min_trackers = min(len(trackers), max(1, cfg_int(self.cfg, "min_trackers", 2)))
        if responded >= min_trackers:
            return self._status("dead", note="无活跃做种（0 做种）", method=self.name)
        return self._status("unknown", note="Tracker 暂不可达", method=self.name)


class LanzouVerifier(ServiceVerifier):
    """蓝奏云分享验活器（支持无后缀 pan.lanzou.com 与全系轮换域名）。"""

    name = "lanzou"
    pan_types = (PanType.LANZOU,)
    default_qps = 4.0

    async def check(self, res, client):
        host = safe_hostname(res.url)
        referer = f"https://{host}/" if host else "https://pan.lanzou.com/"
        resp = await client.get(res.url, headers={"Referer": referer})
        sig = self._observe_response(resp)
        if sig.circuit_failure:
            return self._status(
                "unknown", errno=resp.status_code, note=f"HTTP {resp.status_code}", method=self.name
            )
        if resp.status_code == 404:
            return self._status("not_found", errno=404, note="页面不存在", method=self.name)
        if resp.status_code != 200:
            return self._status(
                "unknown", errno=resp.status_code, note=f"HTTP {resp.status_code}", method=self.name
            )
        text = resp.text or ""
        for marker in _LANZOU_DEAD_MARKERS:
            if marker in text:
                return self._status("not_found", errno=200, note=marker, method=self.name)
        m_title = _TITLE_TAG_RE.search(text)
        raw_title = html_mod.unescape(re.sub(r"<[^>]+>", "", m_title.group(1))).strip() if m_title else ""
        clean_title = re.sub(r"\s*[-–—|]\s*蓝奏云.*$", "", raw_title).strip() or None
        if any(m in text for m in _LANZOU_PWD_MARKERS):
            if res.pwd:
                return self._status(
                    "alive", errno=200, method=self.name, pwd_verified=False, title_hint=clean_title
                )
            return self._status(
                "need_pwd", errno=200, note="需要访问密码", method=self.name, title_hint=clean_title
            )
        if clean_title or "md5" in text or "ajaxm.php" in text or "fn?" in text:
            return self._status("alive", errno=200, method=self.name, title_hint=clean_title)
        return self._status("unknown", errno=200, note="非预期响应", method=self.name)


class DocVerifier(ServiceVerifier):
    """在线文档验活器：金山文档走官方 v5 links JSON API，腾讯文档安全标为暂不支持。"""

    name = "doc"
    pan_types = (PanType.DOC,)
    default_qps = 5.0
    referer = "https://www.kdocs.cn/"

    async def check(self, res, client):
        host = safe_hostname(res.url)
        if host == "docs.qq.com" or host.endswith(".docs.qq.com"):
            return self._status("unsupported", note="腾讯文档暂不支持验活", method=self.name)
        m = re.search(r"/l/([A-Za-z0-9_-]{6,})", safe_urlsplit(res.url).path or "")
        if not m:
            return self._status("unknown", note="无法解析文档分享 ID", method=self.name)
        sid = m.group(1)
        resp = await client.get(
            f"https://drive.kdocs.cn/api/v5/links/{sid}",
            headers={"Referer": self.referer, "Accept": "application/json"},
        )
        sig = self._observe_response(resp)
        if sig.circuit_failure:
            return self._status(
                "unknown", errno=resp.status_code, note=f"HTTP {resp.status_code}", method=self.name
            )
        try:
            payload = resp.json()
        except ValueError:
            return self._status(
                "unknown", errno=resp.status_code, note="非 JSON 响应", method=self.name
            )
        if not isinstance(payload, dict):
            return self._status(
                "unknown", errno=resp.status_code, note="非 JSON 响应", method=self.name
            )
        if resp.status_code == 404:
            return self._status("not_found", errno=404, note="文档不存在或已取消分享", method=self.name)
        if resp.status_code == 200 and isinstance(payload.get("fileinfo"), dict):
            fi = payload["fileinfo"]
            title = fi.get("fname")
            size_hint = format_size_bytes(fi.get("fsize"))
            need_pwd = bool(payload.get("need_password") or fi.get("need_password"))
            if need_pwd and not res.pwd:
                return self._status(
                    "need_pwd",
                    errno=200,
                    note="需要提取码",
                    method=self.name,
                    title_hint=title,
                    size_hint=size_hint,
                )
            return self._status(
                "alive",
                errno=200,
                method=self.name,
                pwd_verified=False,
                title_hint=title,
                size_hint=size_hint,
            )
        msg = str(payload.get("msg") or payload.get("message") or payload.get("result") or "")
        if any(k in msg for k in ("密码", "password", "passcode")):
            return self._status("need_pwd", errno=resp.status_code, note=msg[:60], method=self.name)
        if any(k in msg.lower() for k in ("notexist", "not found", "deleted", "cancel", "不存在", "已删除", "已取消")):
            return self._status("not_found", errno=resp.status_code, note=msg[:60], method=self.name)
        return self._status(
            "unknown", errno=resp.status_code, note=msg[:60] or f"HTTP {resp.status_code}", method=self.name
        )


class MegaVerifier(ServiceVerifier):
    """Mega 分享验活器（官方匿名 API g.api.mega.co.nz/cs）。"""

    name = "mega"
    pan_types = (PanType.MEGA,)
    default_qps = 4.0

    async def check(self, res, client):
        m = _MEGA_PARSE_RE.search(res.url)
        if not m:
            return self._status("unknown", note="无法解析 Mega 分享 ID", method=self.name)
        if m.group(1):
            is_folder = m.group(1).lower() == "folder"
            share_id = m.group(2)
        else:
            is_folder = bool(m.group(3))
            share_id = m.group(4)

        if is_folder:
            url = f"https://g.api.mega.co.nz/cs?id=1&n={urllib.parse.quote(share_id)}"
            body = [{"a": "f", "c": 1, "r": 1}]
        else:
            url = "https://g.api.mega.co.nz/cs?id=1"
            body = [{"a": "g", "p": share_id}]

        resp = await client.post(url, json=body, headers={"Accept": "application/json"})
        sig = self._observe_response(resp)
        if sig.circuit_failure:
            return self._status(
                "unknown", errno=resp.status_code, note=f"HTTP {resp.status_code}", method=self.name
            )
        try:
            payload = resp.json()
        except ValueError:
            return self._status(
                "unknown", errno=resp.status_code, note="非 JSON 响应", method=self.name
            )
        if not isinstance(payload, list) or not payload:
            return self._status("unknown", errno=resp.status_code, note="非预期响应", method=self.name)
        first = payload[0]
        if isinstance(first, dict):
            size_hint = format_size_bytes(first.get("s")) if "s" in first else None
            return self._status("alive", errno=0, method=self.name, size_hint=size_hint)
        if isinstance(first, int):
            if first == -9:
                return self._status("not_found", errno=-9, note="Mega 文件不存在", method=self.name)
            if first in (-11, -16, -17):
                return self._status("dead", errno=first, note=f"Mega 链接已失效/被移除 ({first})", method=self.name)
            return self._status("unknown", errno=first, note=f"Mega errno={first}", method=self.name)
        return self._status("unknown", errno=resp.status_code, note="非预期响应", method=self.name)


class GDriveVerifier(ServiceVerifier):
    """Google Drive 公开分享验活器。"""

    name = "gdrive"
    pan_types = (PanType.GDRIVE,)
    default_qps = 4.0

    async def check(self, res, client):
        resp = await client.get(res.url)
        sig = self._observe_response(resp)
        if sig.circuit_failure:
            return self._status(
                "unknown", errno=resp.status_code, note=f"HTTP {resp.status_code}", method=self.name
            )
        final_host = safe_hostname(str(resp.url))
        if final_host == "accounts.google.com":
            return self._status("need_pwd", errno=resp.status_code, note="需登录或申请访问权限", method=self.name)
        if resp.status_code == 404:
            return self._status("not_found", errno=404, note="Google Drive 文件不存在", method=self.name)
        if resp.status_code != 200:
            return self._status(
                "unknown", errno=resp.status_code, note=f"HTTP {resp.status_code}", method=self.name
            )
        text = resp.text or ""
        m_title = _TITLE_TAG_RE.search(text)
        raw_title = html_mod.unescape(re.sub(r"<[^>]+>", "", m_title.group(1))).strip() if m_title else ""
        if "page not found" in raw_title.lower() or "error 404" in raw_title.lower():
            return self._status("not_found", errno=404, note="Google Drive 文件不存在", method=self.name)
        clean_title = re.sub(r"\s*[-–—]\s*Google\s*(?:Drive|云端硬盘|雲端硬碟)\s*$", "", raw_title, flags=re.I).strip() or None
        if "_DRIVE_VIEWER" in text or "drive.google.com" in str(resp.url) or clean_title:
            return self._status("alive", errno=200, method=self.name, title_hint=clean_title)
        return self._status("unknown", errno=200, note="非预期响应", method=self.name)


# 注册顺序即调度顺序
SERVICE_VERIFIERS: tuple[type[ServiceVerifier], ...] = (
    QuarkVerifier,
    AliyunVerifier,
    Pan115Verifier,
    TianyiVerifier,
    LanzouVerifier,
    DocVerifier,
    MegaVerifier,
    GDriveVerifier,
    MagnetVerifier,
)

__all__ = [
    "AliyunVerifier",
    "DocVerifier",
    "GDriveVerifier",
    "LanzouVerifier",
    "MagnetVerifier",
    "MegaVerifier",
    "Pan115Verifier",
    "QuarkVerifier",
    "SERVICE_VERIFIERS",
    "TianyiVerifier",
]
