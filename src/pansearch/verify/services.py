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

import re
from datetime import datetime, timezone

from ..core.models import PanType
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


# 注册顺序即调度顺序
SERVICE_VERIFIERS: tuple[type[ServiceVerifier], ...] = (
    QuarkVerifier,
    AliyunVerifier,
    Pan115Verifier,
    TianyiVerifier,
)

__all__ = [
    "AliyunVerifier",
    "Pan115Verifier",
    "QuarkVerifier",
    "SERVICE_VERIFIERS",
    "TianyiVerifier",
]
