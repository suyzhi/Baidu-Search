"""非百度网盘验活器（夸克 / UC / 阿里云盘 / 115 / 天翼189 / 123云盘 / 移动139 / 蓝奏 / 金山文档 / Mega / GDrive / 磁力）。

实测校准于 2026-12-19（真实有效/失效/过期/取消/需码/空目录链接 + 伪造 ID 交叉验证）：

| 网盘     | 接口                                                                      | 关键防假阳校验                                                  |
|----------|---------------------------------------------------------------------------|-----------------------------------------------------------------|
| 夸克     | sharepage/token + sharepage/detail                                        | 41008=need_pwd / 41007=wrong_pwd；detail 验 share.status==1 且 list 非空 |
| UC       | pc-api.uc.cn (pr=UCBrowser) token + detail                                | 同夸克二段验活，验 share.status==1 且 list 非空                 |
| 阿里云盘 | get_share_by_anonymous (+ get_share_token + list_by_share)                | 验 expiration、has_pwd、file_infos 非空、有码时验码并查文件列表 |
| 115      | webapi.115.com/share/snap                                                 | 验 share_state==1、forbid_reason 为空、expire_time 未过期、list 非空 |
| 天翼189  | getShareInfoByCodeV2 + checkAccessCode + listShareDir                     | 验 reviewStatus==1、实测校验访问码、验目录/文件列表非空         |
| 123云盘  | 123684.com/b/api/share/get                                                | 验 code==0、Expired==false、InfoList 非空、区分需码/码错/过期   |
| 移动139  | share-kd-njs.yun.139.com/.../getOutLinkInfoV6                             | 验 resultCode=="0" 且 nodNum/caLst/coLst 非空                   |
| 蓝奏云   | 分享页 HTML                                                               | 严查失效/取消/删除标记与密码表单                                |
| 金山文档 | drive.kdocs.cn/api/v5/links/<id>                                          | 验 fileinfo 存在且未删除（腾讯文档标 unsupported）              |
| Mega     | g.api.mega.co.nz/cs                                                       | 兼容数组与裸整数错误码（-9/-11/-16/-17），拦截空文件夹          |
| GDrive   | drive.google.com 分享页                                                   | 区分 401/权限申请、404/违规/回收站、仅在确认预览器/标题时判活   |
| 磁力     | BEP-48 HTTP Tracker Scrape                                                | 做种数 > 0 判活，0 做种判死但不入永久 dead_links                |

暂不支持（接口强制验证码）：迅雷、PikPak、城通、光鸭、OneDrive、电驴。
这些会保持 "unsupported" 状态 —— 注意 **unsupported ≠ 有效**。
"""

from __future__ import annotations

import asyncio
import base64
import html as html_mod
import re
import time
import urllib.parse
from datetime import datetime, timedelta, timezone

import httpx

from ..core.config import cfg_float, cfg_int
from ..core.models import PanType
from ..parsing.normalize import safe_hostname, safe_urlsplit
from .base import ServiceVerifier, decide_status, format_size_bytes, path_id


def _match_contains(mapping: dict | None, text: str) -> str:
    if not mapping or not text:
        return "unknown"
    low = text.lower()
    for needle, value in mapping.items():
        if str(needle).lower() in low:
            return str(value)
    return "unknown"


_COMPACT_DT14_RE = re.compile(r"^(20\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])([01]\d|2[0-3])([0-5]\d)([0-5]\d)$")
_CST_TZ = timezone(timedelta(hours=8))
# 低于 2001-09-09 的小正数绝不是现代网盘 Unix 时间戳（如天翼 expireTime=1/7/30/2100 表示天数或永久）
_MIN_UNIX_TIMESTAMP = 1_000_000_000.0


def _is_past_timestamp(raw: object) -> bool:
    """判断 Unix 时间戳（秒/毫秒）或 ISO/日期字符串是否已早于当前时间；<= 0 或非时间戳小整数视为未过期。"""
    if raw is None or isinstance(raw, bool):
        return False
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return False
        m14 = _COMPACT_DT14_RE.match(text)
        if m14:
            try:
                dt = datetime(*(int(x) for x in m14.groups()), tzinfo=_CST_TZ)
                return dt < datetime.now(timezone.utc)
            except ValueError:
                return False
        try:
            ts = float(text)
        except ValueError:
            try:
                dt = datetime.fromisoformat(text.replace("Z", "+00:00").replace("/", "-"))
                if dt.tzinfo is None:
                    # 所有调用方均为国内网盘（123/移动/天翼/夸克/115），无时区日期串按 CST(UTC+8) 解释
                    dt = dt.replace(tzinfo=_CST_TZ)
                return dt < datetime.now(timezone.utc)
            except ValueError:
                return False
    else:
        try:
            ts = float(raw)
        except (TypeError, ValueError):
            return False
    if ts <= 0:
        return False
    if ts > 1e11:
        ts /= 1000.0
    if ts < _MIN_UNIX_TIMESTAMP:
        return False
    return ts < time.time()


class _QuarkLikeVerifier(ServiceVerifier):
    """夸克 / UC 共用的二段验活基类（token + detail）。"""

    api_origin: str = ""
    client_pr: str = ""
    validates_password = True

    def _map_code(self, code: object, message: object, http_status: int) -> str:
        status = decide_status(self.cfg.get("code") or {}, code) if code is not None else "unknown"
        if status == "unknown" and (code is not None or message):
            text = f"{code if code is not None else ''} {message or ''}"
            status = _match_contains(self.cfg.get("code_contains"), text)
        if status == "unknown" and code is None:
            by_http = decide_status(self.cfg.get("http") or {}, http_status)
            if by_http != "unknown":
                status = by_http
        return status

    async def check(self, res, client):
        share_id = path_id(res.url)
        if not share_id:
            return self._status("unknown", note="无法解析分享 ID", method=self.name)
        params = {"pr": self.client_pr, "fr": "pc", "uc_param_str": ""}
        resp = await client.post(
            f"{self.api_origin}/1/clouddrive/share/sharepage/token",
            params=params,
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
            return self._status("unknown", errno=resp.status_code, note="非 JSON 响应", method=self.name)
        if not isinstance(payload, dict):
            return self._status("unknown", errno=resp.status_code, note="非 JSON 响应", method=self.name)

        code = payload.get("code")
        message = payload.get("message")
        status = self._map_code(code, message, resp.status_code)
        if (
            status == "unknown"
            and resp.status_code == 200
            and payload.get("status") == 200
            and code in (None, 0)
        ):
            status = "alive"

        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        title = data.get("title") or payload.get("share_name")
        size_hint: str | None = None
        pwd_verified = False

        if status != "alive":
            note = str(message or "")[:60] or None
            errno = code if isinstance(code, int) else resp.status_code
            return self._status(status, errno=errno, note=note, method=self.name, title_hint=title)

        # 检查 token 返回的过期时间（毫秒）
        if _is_past_timestamp(data.get("expired_at")):
            return self._status("dead", errno=code, note="分享链接已过期", method=self.name, title_hint=title)

        # ⚠️ 二段验活：token 返回 code=0 + stoken 后，detail 仍可能是 share.status=3 / list=[] /
        # 全违规(ban=true) / 空目录(include_items=0)；同时以 detail.share.passcode / url_type==2
        # 准确判断加密分享的 pwd_verified（实测 share_type=1 可能是公开免密分享，不能据此判码已验证）。
        stoken = data.get("stoken")
        if not (isinstance(stoken, str) and stoken.strip()):
            return self._status(
                "unknown",
                errno=code if isinstance(code, int) else resp.status_code,
                note="未取得 stoken，无法二次确认分享内容",
                method=self.name,
                title_hint=title,
            )

        await self._acquire_limiter()
        d_resp = await client.get(
            f"{self.api_origin}/1/clouddrive/share/sharepage/detail",
            params={
                **params,
                "pwd_id": share_id,
                "stoken": stoken,
                "pdir_fid": "0",
                "force": "0",
                "_page": "1",
                "_size": "10",
                "_fetch_banner": "1",
                "_fetch_share": "1",
                "_fetch_total": "1",
            },
            headers={"Referer": self.referer},
        )
        d_sig = self._observe_response(d_resp)
        if d_sig.circuit_failure:
            return self._status(
                "unknown",
                errno=d_resp.status_code,
                note=f"detail HTTP {d_resp.status_code}",
                method=self.name,
                title_hint=title,
            )
        try:
            d_payload = d_resp.json()
        except ValueError:
            return self._status(
                "unknown",
                errno=d_resp.status_code,
                note="detail 非 JSON 响应",
                method=self.name,
                title_hint=title,
            )
        if not isinstance(d_payload, dict):
            return self._status(
                "unknown",
                errno=d_resp.status_code,
                note="detail 非 JSON 响应",
                method=self.name,
                title_hint=title,
            )
        d_code = d_payload.get("code")
        d_msg = d_payload.get("message")
        if d_code not in (None, 0):
            d_status = self._map_code(d_code, d_msg, d_resp.status_code)
            if d_status == "alive":
                d_status = "unknown"
            return self._status(
                d_status,
                errno=d_code if isinstance(d_code, int) else d_resp.status_code,
                note=str(d_msg or "")[:60] or None,
                method=self.name,
                title_hint=title,
            )
        d_data = d_payload.get("data") if isinstance(d_payload.get("data"), dict) else {}
        share_info = d_data.get("share") if isinstance(d_data.get("share"), dict) else {}
        if share_info.get("title"):
            title = share_info.get("title")
        sh_status = share_info.get("status")
        if sh_status is not None:
            try:
                if int(sh_status) != 1:
                    return self._status(
                        "dead",
                        errno=0,
                        note=f"分享内容已失效或已被删除 (status={sh_status})",
                        method=self.name,
                        title_hint=title,
                    )
            except (TypeError, ValueError):
                pass
        if _is_past_timestamp(share_info.get("expired_at")):
            return self._status("dead", errno=0, note="分享链接已过期", method=self.name, title_hint=title)
        exp_left = share_info.get("expired_left")
        if share_info.get("expired_type") not in (None, 1) and exp_left is not None:
            try:
                if int(exp_left) <= 0:
                    return self._status("dead", errno=0, note="分享链接已过期", method=self.name, title_hint=title)
            except (TypeError, ValueError):
                pass

        items = d_data.get("list")
        meta = d_payload.get("metadata") if isinstance(d_payload.get("metadata"), dict) else {}
        total = meta.get("_total")
        if (isinstance(items, list) and len(items) == 0) or total == 0:
            return self._status(
                "dead",
                errno=0,
                note="分享目录为空或文件已被删除",
                method=self.name,
                title_hint=title,
            )
        if not isinstance(items, list):
            return self._status(
                "unknown",
                errno=0,
                note="detail 缺少文件列表，无法确认可用",
                method=self.name,
                title_hint=title,
            )
        dict_items = [it for it in items if isinstance(it, dict)]
        if dict_items and all(it.get("ban") is True for it in dict_items):
            return self._status(
                "dead",
                errno=0,
                note="分享文件因违规已被屏蔽",
                method=self.name,
                title_hint=title,
            )
        if dict_items and all(it.get("dir") is True and it.get("include_items") == 0 for it in dict_items):
            return self._status(
                "dead",
                errno=0,
                note="分享文件夹为空",
                method=self.name,
                title_hint=title,
            )
        # 实测加密分享的 detail.share 会带非空 passcode 且 url_type=2；公开分享 passcode 为空
        if res.pwd and (share_info.get("passcode") or share_info.get("url_type") == 2):
            pwd_verified = True
        raw_size = share_info.get("size")
        if raw_size in (None, "", 0, "0") and len(items) == 1 and isinstance(items[0], dict):
            raw_size = items[0].get("size")
        size_hint = format_size_bytes(raw_size)

        return self._status(
            "alive",
            errno=0 if code == 0 else None,
            method=self.name,
            pwd_verified=pwd_verified,
            title_hint=title,
            size_hint=size_hint,
        )


class QuarkVerifier(_QuarkLikeVerifier):
    name = "quark"
    pan_types = (PanType.QUARK,)
    default_qps = 4.0
    referer = "https://pan.quark.cn/"
    api_origin = "https://drive-pc.quark.cn"
    client_pr = "ucpro"


class UCVerifier(_QuarkLikeVerifier):
    """UC 网盘验活器（与夸克同源接口，使用 pr=UCBrowser&fr=pc）。"""

    name = "uc"
    pan_types = (PanType.UC,)
    default_qps = 4.0
    referer = "https://drive.uc.cn/"
    api_origin = "https://pc-api.uc.cn"
    client_pr = "UCBrowser"


class AliyunVerifier(ServiceVerifier):
    name = "aliyun"
    pan_types = (PanType.ALIYUN,)
    default_qps = 3.0
    referer = "https://www.alipan.com/"
    validates_password = True

    def _map_code(self, code: object, message: object) -> str:
        status = decide_status(self.cfg.get("code") or {}, code)
        if status == "unknown":
            status = _match_contains(self.cfg.get("code_contains"), f"{code} {message or ''}")
        return status

    async def check(self, res, client):
        share_id = path_id(res.url)
        if not share_id:
            return self._status("unknown", note="无法解析分享 ID", method=self.name)
        headers = {"Referer": self.referer, "Origin": self.referer.rstrip("/")}
        resp = await client.post(
            "https://api.aliyundrive.com/adrive/v3/share_link/get_share_by_anonymous",
            json={"share_id": share_id},
            headers=headers,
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
            return self._status("unknown", errno=resp.status_code, note="非 JSON 响应", method=self.name)
        if not isinstance(payload, dict):
            return self._status("unknown", errno=resp.status_code, note="非 JSON 响应", method=self.name)

        code = payload.get("code")
        if code:
            status = self._map_code(code, payload.get("message"))
            return self._status(
                status,
                note=str(payload.get("message") or "")[:60] or None,
                method=self.name,
            )
        by_http = decide_status(self.cfg.get("http") or {}, resp.status_code)
        if by_http != "unknown":
            return self._status(by_http, errno=resp.status_code, method=self.name)
        if resp.status_code != 200:
            return self._status(
                "unknown",
                errno=resp.status_code,
                note=f"HTTP {resp.status_code}",
                method=self.name,
            )

        title = payload.get("share_name")
        # 有 expiration 字段时据此判过期
        expiration = payload.get("expiration")
        if expiration:
            try:
                when = datetime.fromisoformat(str(expiration).replace("Z", "+00:00"))
                if when.tzinfo is None:
                    when = when.replace(tzinfo=timezone.utc)
                if when < datetime.now(timezone.utc):
                    return self._status("dead", note=f"分享已于 {expiration} 过期", method=self.name, title_hint=title)
            except ValueError:
                pass

        # 加密分享：无码返回 need_pwd；有码则走 get_share_token + list_by_share 实测验码并查空目录
        if payload.get("has_pwd") is True:
            if not res.pwd:
                return self._status("need_pwd", note="需要提取码", method=self.name, title_hint=title)
            await self._acquire_limiter()
            tok_resp = await client.post(
                "https://api.aliyundrive.com/v2/share_link/get_share_token",
                json={"share_id": share_id, "share_pwd": res.pwd},
                headers=headers,
            )
            tok_sig = self._observe_response(tok_resp)
            if tok_sig.circuit_failure:
                return self._status(
                    "unknown",
                    errno=tok_resp.status_code,
                    note=f"HTTP {tok_resp.status_code}",
                    method=self.name,
                    title_hint=title,
                )
            try:
                tok_payload = tok_resp.json()
            except ValueError:
                return self._status("unknown", errno=tok_resp.status_code, note="非 JSON 响应", method=self.name, title_hint=title)
            if not isinstance(tok_payload, dict):
                return self._status("unknown", errno=tok_resp.status_code, note="非 JSON 响应", method=self.name, title_hint=title)
            t_code = tok_payload.get("code")
            if t_code:
                t_status = self._map_code(t_code, tok_payload.get("message"))
                return self._status(
                    t_status,
                    note="提取码不正确" if t_status == "wrong_pwd" else (str(tok_payload.get("message") or "")[:60] or None),
                    method=self.name,
                    title_hint=title,
                )
            share_token = tok_payload.get("share_token")
            if not share_token:
                return self._status("unknown", errno=tok_resp.status_code, note="未取得 share_token", method=self.name, title_hint=title)
            await self._acquire_limiter()
            lst_resp = await client.post(
                "https://api.aliyundrive.com/adrive/v2/file/list_by_share",
                json={"share_id": share_id, "parent_file_id": "root", "limit": 5},
                headers={**headers, "x-share-token": str(share_token)},
            )
            lst_sig = self._observe_response(lst_resp)
            if lst_sig.circuit_failure:
                return self._status(
                    "unknown",
                    errno=lst_resp.status_code,
                    note=f"HTTP {lst_resp.status_code}",
                    method=self.name,
                    title_hint=title,
                )
            size_hint: str | None = None
            try:
                lst_payload = lst_resp.json()
            except ValueError:
                return self._status(
                    "unknown",
                    errno=lst_resp.status_code,
                    note="list_by_share 非 JSON 响应",
                    method=self.name,
                    title_hint=title,
                )
            if not isinstance(lst_payload, dict):
                return self._status(
                    "unknown",
                    errno=lst_resp.status_code,
                    note="list_by_share 非预期响应",
                    method=self.name,
                    title_hint=title,
                )
            if lst_payload.get("code"):
                l_status = self._map_code(lst_payload.get("code"), lst_payload.get("message"))
                return self._status(
                    l_status,
                    note=str(lst_payload.get("message") or "")[:60] or None,
                    method=self.name,
                    title_hint=title,
                )
            if lst_resp.status_code != 200:
                by_http = decide_status(self.cfg.get("http") or {}, lst_resp.status_code)
                return self._status(
                    by_http,
                    errno=lst_resp.status_code,
                    note=f"HTTP {lst_resp.status_code}",
                    method=self.name,
                    title_hint=title,
                )
            items = lst_payload.get("items")
            if not isinstance(items, list):
                return self._status(
                    "unknown",
                    note="list_by_share 缺少文件列表，无法确认可用",
                    method=self.name,
                    title_hint=title,
                )
            if len(items) == 0:
                return self._status(
                    "dead",
                    note="分享目录为空或文件已被删除/屏蔽",
                    method=self.name,
                    title_hint=title,
                )
            if items:
                dict_items = [it for it in items if isinstance(it, dict)]
                if dict_items and all(int(it.get("punish_flag") or 0) != 0 for it in dict_items):
                    return self._status(
                        "dead",
                        note="分享文件因违规已被屏蔽",
                        method=self.name,
                        title_hint=title,
                    )
                if len(items) == 1 and isinstance(items[0], dict):
                    size_hint = format_size_bytes(items[0].get("size"))
            return self._status(
                "alive",
                method=self.name,
                pwd_verified=True,
                title_hint=title,
                size_hint=size_hint,
            )

        # 公开分享：file_infos=[] 或 file_count==0 或全部违规屏蔽说明内容已失效
        file_infos = payload.get("file_infos")
        if isinstance(file_infos, list) and len(file_infos) == 0:
            return self._status("dead", note="分享文件已失效或已被删除/屏蔽", method=self.name, title_hint=title)
        if isinstance(file_infos, list) and file_infos:
            dict_fi = [it for it in file_infos if isinstance(it, dict)]
            if dict_fi and all(int(it.get("punish_flag") or 0) != 0 for it in dict_fi):
                return self._status("dead", note="分享文件因违规已被屏蔽", method=self.name, title_hint=title)
        if payload.get("file_count") == 0:
            return self._status("dead", note="分享目录为空", method=self.name, title_hint=title)

        return self._status("alive", method=self.name, title_hint=title)


class Pan115Verifier(ServiceVerifier):
    name = "115"
    pan_types = (PanType.P115,)
    default_qps = 2.0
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
        # 115 接入阿里云 WAF，高频请求返回 HTTP 405 HTML；将其纳入 throttled_codes 以联动限速与熔断
        sig = self._observe_response(resp, throttled_codes=(403, 405, 429))
        if resp.status_code == 405:
            return self._status("unknown", errno=405, note="HTTP 405（触发 115 风控限流）", method=self.name)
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
            return self._status("unknown", errno=resp.status_code, note="非 JSON 响应", method=self.name)
        if not isinstance(payload, dict):
            return self._status("unknown", errno=resp.status_code, note="非 JSON 响应", method=self.name)

        errno = payload.get("errno")
        errno_map_ = self.cfg.get("errno") or {}
        if payload.get("state") is True and str(errno) == "0":
            data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
            shareinfo = data.get("shareinfo") if isinstance(data.get("shareinfo"), dict) else {}
            title = shareinfo.get("share_title")

            # ⚠️ 关键防假阳：115 对已过期链接仍返回 state=true, errno=0，但 share_state=7 且 forbid_reason="链接已过期"！
            forbid_reason = str(shareinfo.get("forbid_reason") or "").strip()
            if forbid_reason:
                return self._status(
                    "dead",
                    errno=0,
                    note=forbid_reason[:60],
                    method=self.name,
                    title_hint=title,
                )
            share_state = shareinfo.get("share_state")
            if share_state is None:
                share_state = data.get("share_state")
            if share_state is not None:
                try:
                    if int(share_state) != 1:
                        return self._status(
                            "dead",
                            errno=0,
                            note=f"分享不可用 (share_state={share_state})",
                            method=self.name,
                            title_hint=title,
                        )
                except (TypeError, ValueError):
                    pass
            if _is_past_timestamp(shareinfo.get("expire_time")):
                return self._status(
                    "dead",
                    errno=0,
                    note="分享链接已过期",
                    method=self.name,
                    title_hint=title,
                )
            items = data.get("list")
            raw_count = data.get("count")
            if (isinstance(items, list) and len(items) == 0) or str(raw_count) == "0":
                return self._status(
                    "dead",
                    errno=0,
                    note="分享目录为空或文件已被删除",
                    method=self.name,
                    title_hint=title,
                )
            note: str | None = None
            have_vio = str(shareinfo.get("have_vio_file") or "0").strip().lower() not in ("", "0", "false")
            if isinstance(items, list) and items:
                dict_items = [it for it in items if isinstance(it, dict)]

                def _item_vio(it: dict) -> bool:
                    cc = it.get("check_code")
                    try:
                        if cc not in (None, "", 0, "0") and int(cc) != 0:
                            return True
                    except (TypeError, ValueError):
                        pass
                    if str(it.get("check_msg") or "").strip():
                        return True
                    if str(it.get("vio") or it.get("is_vio") or "0").strip().lower() not in ("", "0", "false"):
                        return True
                    return False

                if dict_items and all(_item_vio(it) for it in dict_items):
                    return self._status(
                        "dead",
                        errno=0,
                        note="分享文件因违规已被屏蔽",
                        method=self.name,
                        title_hint=title,
                    )
            if have_vio:
                note = "含部分违规文件"

            raw_size = shareinfo.get("file_size")
            if raw_size in (None, "", 0, "0"):
                raw_size = data.get("file_size")
            if raw_size in (None, "", 0, "0"):
                raw_size = payload.get("file_size")
            has_rc = shareinfo.get("has_receive_code")
            pwd_ok = bool(res.pwd) and str(has_rc) not in ("0", "False", "false")
            return self._status(
                "alive",
                errno=0,
                note=note,
                method=self.name,
                pwd_verified=pwd_ok,
                title_hint=title,
                size_hint=format_size_bytes(raw_size),
            )

        status = decide_status(errno_map_, errno, "unknown")
        err_text = str(payload.get("error") or "")
        if status == "unknown" and err_text:
            status = _match_contains(self.cfg.get("error_contains"), err_text)
        if status == "unknown" and payload.get("state") is False:
            status = str(self.cfg.get("state_false_default") or "unknown")
        note = err_text[:60] or None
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
    validates_password = True

    def _map_code(self, code: object, message: object = "") -> str:
        status = decide_status(self.cfg.get("xml") or {}, code)
        if status == "unknown":
            status = _match_contains(self.cfg.get("code_contains"), f"{code} {message or ''}")
        return status

    @staticmethod
    def _parse_xml_tag(text: str, tag: str) -> str | None:
        m = re.search(rf"<{tag}>\s*(.*?)\s*</{tag}>", text, re.S)
        return m.group(1).strip() if m else None

    @staticmethod
    def _extract_share_code(url: str) -> str | None:
        parsed = safe_urlsplit(url)
        qs_code = (urllib.parse.parse_qs(parsed.query).get("code") or [None])[0]
        if qs_code and re.fullmatch(r"[A-Za-z0-9_-]{6,}", qs_code):
            return qs_code
        code = path_id(url)
        if not code or code.lower() in ("share", "web", "t"):
            return None
        return code

    async def check(self, res, client):
        code = self._extract_share_code(res.url)
        if not code:
            return self._status("unknown", note="无法解析分享 code", method=self.name)
        headers = {"Referer": self.referer, "Accept": "application/json;charset=UTF-8"}
        resp = await client.get(
            "https://cloud.189.cn/api/open/share/getShareInfoByCodeV2.action",
            params={"shareCode": code},
            headers=headers,
        )
        sig = self._observe_response(resp)
        if sig.circuit_failure:
            return self._status(
                "unknown",
                errno=resp.status_code,
                note=f"HTTP {resp.status_code}",
                method=self.name,
            )
        text = resp.text or ""

        # 同时兼容 JSON（真实接口首选）与 XML（兜底与历史格式）
        info: dict | None = None
        if text.lstrip().startswith("{"):
            try:
                parsed = resp.json()
                if isinstance(parsed, dict):
                    info = parsed
            except ValueError:
                info = None

        if info is not None:
            res_code = info.get("res_code")
            if resp.status_code != 200 or res_code not in (None, 0, "0"):
                mapped = self._map_code(res_code, info.get("res_message") or "")
                if mapped == "unknown" and resp.status_code == 400 and res_code:
                    mapped = decide_status(self.cfg.get("http") or {}, resp.status_code)
                return self._status(
                    mapped,
                    errno=resp.status_code,
                    note=str(res_code or info.get("res_message") or "")[:60] or None,
                    method=self.name,
                )
            title = str(info.get("fileName") or "").strip() or None
            size_hint = format_size_bytes(info.get("fileSize"))
            need_access_code = str(info.get("needAccessCode") or "").strip().lower() in ("1", "true")
            share_id = info.get("shareId")
            file_id = info.get("fileId")
            share_mode = info.get("shareMode")
            is_folder = info.get("isFolder")
            review_status = info.get("reviewStatus")
            expire_time = info.get("expireTime")
        elif resp.status_code == 200 and re.search(r"<shareVO[\s>]", text):
            title = self._parse_xml_tag(text, "fileName") or None
            size_hint = format_size_bytes(self._parse_xml_tag(text, "fileSize"))
            need_access_code = (self._parse_xml_tag(text, "needAccessCode") or "").lower() in ("1", "true")
            share_id = self._parse_xml_tag(text, "shareId")
            file_id = self._parse_xml_tag(text, "fileId")
            share_mode = self._parse_xml_tag(text, "shareMode")
            raw_folder = self._parse_xml_tag(text, "isFolder")
            is_folder = None if raw_folder is None else (raw_folder.lower() in ("1", "true"))
            review_status = self._parse_xml_tag(text, "reviewStatus")
            expire_time = self._parse_xml_tag(text, "expireTime")
        else:
            for key, value in (self.cfg.get("xml") or {}).items():
                if f"<code>{key}</code>" in text:
                    return self._status(value, errno=resp.status_code, note=key, method=self.name)
            m_err_code = self._parse_xml_tag(text, "code")
            if m_err_code:
                mapped = self._map_code(m_err_code)
                if mapped != "unknown":
                    return self._status(mapped, errno=resp.status_code, note=m_err_code, method=self.name)
            if re.search(r"<error[\s>]", text):
                by_http = decide_status(self.cfg.get("http") or {}, resp.status_code)
                return self._status(by_http, errno=resp.status_code, method=self.name)
            return self._status(
                "unknown",
                errno=resp.status_code,
                note=f"HTTP {resp.status_code}" if resp.status_code != 200 else "非预期响应",
                method=self.name,
            )

        # 审核未通过 / 已过期直接判死
        if review_status is not None and str(review_status).strip().lower() not in ("", "1", "true"):
            return self._status(
                "dead",
                errno=200,
                note=f"分享审核未通过 (reviewStatus={review_status})",
                method=self.name,
                title_hint=title,
            )
        if _is_past_timestamp(expire_time):
            return self._status("dead", errno=200, note="分享链接已过期", method=self.name, title_hint=title)

        pwd_verified = False
        # 天翼 shareMode=3 会直接给出 shareId 且免密列目录；shareMode=1 无 shareId，需实测校验访问码
        needs_pwd = need_access_code and not share_id
        if needs_pwd:
            if not res.pwd:
                return self._status(
                    "need_pwd",
                    errno=200,
                    note="需要访问码",
                    method=self.name,
                    title_hint=title,
                    size_hint=size_hint,
                )
            await self._acquire_limiter()
            chk_resp = await client.get(
                "https://cloud.189.cn/api/open/share/checkAccessCode.action",
                params={"shareCode": code, "accessCode": res.pwd},
                headers=headers,
            )
            chk_sig = self._observe_response(chk_resp)
            if chk_sig.circuit_failure:
                return self._status(
                    "unknown",
                    errno=chk_resp.status_code,
                    note=f"HTTP {chk_resp.status_code}",
                    method=self.name,
                    title_hint=title,
                )
            chk_text = chk_resp.text or ""
            chk_data = None
            if chk_text.lstrip().startswith("{"):
                try:
                    parsed_chk = chk_resp.json()
                    if isinstance(parsed_chk, dict):
                        chk_data = parsed_chk
                except ValueError:
                    chk_data = None
            if chk_data is not None:
                c_code = chk_data.get("res_code")
                if c_code not in (None, 0, "0"):
                    c_msg = str(chk_data.get("res_message") or "")
                    if any(k in f"{c_code} {c_msg}".lower() for k in ("accesscode", "访问码", "密码")):
                        return self._status(
                            "wrong_pwd",
                            errno=chk_resp.status_code,
                            note="访问码错误",
                            method=self.name,
                            title_hint=title,
                            size_hint=size_hint,
                        )
                    mapped = self._map_code(c_code, c_msg)
                    return self._status(
                        mapped,
                        errno=chk_resp.status_code,
                        note=str(c_code or c_msg)[:60] or None,
                        method=self.name,
                        title_hint=title,
                    )
                if chk_data.get("shareId"):
                    share_id = chk_data.get("shareId")
                    pwd_verified = True
                elif chk_data.get("success") is False:
                    return self._status(
                        "wrong_pwd",
                        errno=200,
                        note="访问码错误",
                        method=self.name,
                        title_hint=title,
                        size_hint=size_hint,
                    )
            else:
                xml_sid = self._parse_xml_tag(chk_text, "shareId")
                if chk_resp.status_code == 200 and xml_sid:
                    share_id = xml_sid
                    pwd_verified = True
                else:
                    xml_err = self._parse_xml_tag(chk_text, "code")
                    if xml_err:
                        mapped = self._map_code(xml_err)
                        return self._status(
                            mapped,
                            errno=chk_resp.status_code,
                            note=xml_err[:60],
                            method=self.name,
                            title_hint=title,
                        )
            # 访问码未通过校验（未拿到 shareId）时绝不能静默穿透判活
            if not share_id:
                return self._status(
                    "unknown",
                    errno=chk_resp.status_code,
                    note="访问码校验未返回 shareId",
                    method=self.name,
                    title_hint=title,
                )

        # 二段目录校验：必须具备 shareId 与 fileId，绝不能缺字段静默穿透判活
        if not share_id or not file_id:
            return self._status(
                "unknown",
                errno=200,
                note="缺少 shareId/fileId，无法二次确认目录",
                method=self.name,
                title_hint=title,
                size_hint=size_hint,
            )

        await self._acquire_limiter()
        lst_resp = await client.get(
            "https://cloud.189.cn/api/open/share/listShareDir.action",
            params={
                "pageNum": 1,
                "pageSize": 10,
                "fileId": str(file_id),
                "shareDirFileId": str(file_id),
                "isFolder": "false" if is_folder is False else "true",
                "shareId": str(share_id),
                "shareMode": str(share_mode if share_mode is not None else 2),
                "accessCode": res.pwd or "",
            },
            headers=headers,
        )
        lst_sig = self._observe_response(lst_resp)
        if lst_sig.circuit_failure:
            return self._status(
                "unknown",
                errno=lst_resp.status_code,
                note=f"HTTP {lst_resp.status_code}",
                method=self.name,
                title_hint=title,
            )
        lst_text = lst_resp.text or ""
        lst_data = None
        if lst_text.lstrip().startswith("{"):
            try:
                parsed_lst = lst_resp.json()
                if isinstance(parsed_lst, dict):
                    lst_data = parsed_lst
            except ValueError:
                lst_data = None
        if lst_data is not None:
            l_code = lst_data.get("res_code")
            if l_code not in (None, 0, "0"):
                l_msg = str(lst_data.get("res_message") or "")
                if any(k in f"{l_code} {l_msg}".lower() for k in ("accesscode", "访问码", "密码")):
                    return self._status(
                        "wrong_pwd" if res.pwd else "need_pwd",
                        errno=lst_resp.status_code,
                        note="访问码错误" if res.pwd else "需要访问码",
                        method=self.name,
                        title_hint=title,
                        size_hint=size_hint,
                    )
                mapped = self._map_code(l_code, l_msg)
                return self._status(
                    mapped,
                    errno=lst_resp.status_code,
                    note=str(l_code or l_msg)[:60] or None,
                    method=self.name,
                    title_hint=title,
                )
            ao = lst_data.get("fileListAO") if isinstance(lst_data.get("fileListAO"), dict) else None
            if ao is None:
                return self._status(
                    "unknown",
                    errno=lst_resp.status_code,
                    note="listShareDir 缺少 fileListAO",
                    method=self.name,
                    title_hint=title,
                )
            fl = ao.get("fileList") if isinstance(ao.get("fileList"), list) else []
            fol = ao.get("folderList") if isinstance(ao.get("folderList"), list) else []
            cnt = int(ao.get("count") or 0) if str(ao.get("count") or "0").isdigit() else 0
            fl_size = int(ao.get("fileListSize") or 0) if str(ao.get("fileListSize") or "0").isdigit() else 0
            if not fl and not fol and cnt <= 0 and fl_size <= 0:
                return self._status(
                    "dead",
                    errno=200,
                    note="分享目录为空或文件已被删除",
                    method=self.name,
                    title_hint=title,
                )
            if not size_hint and len(fl) == 1 and isinstance(fl[0], dict):
                size_hint = format_size_bytes(fl[0].get("size"))
        elif lst_resp.status_code != 200 or not re.search(r"<listFiles|<fileListAO", lst_text):
            xml_err = self._parse_xml_tag(lst_text, "code")
            if xml_err:
                mapped = self._map_code(xml_err)
                return self._status(
                    mapped,
                    errno=lst_resp.status_code,
                    note=xml_err[:60],
                    method=self.name,
                    title_hint=title,
                )
            return self._status(
                "unknown",
                errno=lst_resp.status_code,
                note=f"listShareDir HTTP {lst_resp.status_code}" if lst_resp.status_code != 200 else "listShareDir 非预期响应",
                method=self.name,
                title_hint=title,
            )

        return self._status(
            "alive",
            errno=200,
            method=self.name,
            pwd_verified=pwd_verified,
            title_hint=title,
            size_hint=size_hint,
        )


_P123_KEY_RE = re.compile(r"/(?:s|123pan)/([A-Za-z0-9_-]{6,})(?:\.html)?(?:/|$)", re.I)


class Pan123Verifier(ServiceVerifier):
    """123 云盘分享验活器（全系域名统一走 /b/api/share/get，实测校验提取码、过期与空目录）。"""

    name = "123"
    pan_types = (PanType.P123,)
    default_qps = 4.0
    referer = "https://www.123684.com/"
    validates_password = True

    @staticmethod
    def _extract_share_key(url: str) -> str | None:
        path = safe_urlsplit(url).path or ""
        m = _P123_KEY_RE.search(path)
        if m:
            return m.group(1)
        tail = path_id(url)
        if tail and tail.lower().endswith(".html"):
            tail = tail[:-5]
        return tail or None

    async def check(self, res, client):
        share_key = self._extract_share_key(res.url)
        if not share_key:
            return self._status("unknown", note="无法解析 123 分享 key", method=self.name)
        resp = await client.get(
            "https://www.123684.com/b/api/share/get",
            params={
                "limit": 10,
                "next": 1,
                "orderBy": "file_id",
                "orderDirection": "asc",
                "shareKey": share_key,
                "SharePwd": res.pwd or "",
                "ParentFileId": 0,
                "Page": 1,
            },
            headers={
                "Referer": f"https://www.123684.com/s/{share_key}",
                "App-Version": "3",
                "Platform": "web",
            },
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
            return self._status("unknown", errno=resp.status_code, note="非 JSON 响应", method=self.name)
        if not isinstance(payload, dict):
            return self._status("unknown", errno=resp.status_code, note="非 JSON 响应", method=self.name)

        code = payload.get("code")
        msg = str(payload.get("message") or "")
        if code == 0:
            data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
            if data.get("Expired") is True:
                return self._status("dead", errno=0, note="分享已过期", method=self.name)
            items = data.get("InfoList")
            if not isinstance(items, list):
                return self._status("unknown", errno=0, note="响应缺少 InfoList，无法确认可用", method=self.name)
            if len(items) == 0:
                return self._status("dead", errno=0, note="分享目录为空或文件已被删除", method=self.name)
            dict_items = [it for it in items if isinstance(it, dict)]

            def _p123_item_bad(it: dict) -> bool:
                # 实测 123 正常文件 Status=2、正常目录 Status=0，绝不能误杀 Status=2；
                # 仅拦截明确的违规屏蔽 PunishFlag!=0 / 回收站 Trashed / 负值 Status。
                try:
                    if int(it.get("PunishFlag") or 0) != 0:
                        return True
                except (TypeError, ValueError):
                    pass
                if it.get("Trashed") in (True, 1, "1"):
                    return True
                raw_st = it.get("Status")
                if isinstance(raw_st, int) and not isinstance(raw_st, bool) and raw_st < 0:
                    return True
                return False

            if dict_items and all(_p123_item_bad(it) for it in dict_items):
                return self._status("dead", errno=0, note="分享文件因违规或已删除不可用", method=self.name)

            first = dict_items[0] if dict_items else {}
            title = first.get("FileName")
            size_hint = (
                format_size_bytes(first.get("Size"))
                if len(items) == 1 and first.get("Type") == 0
                else None
            )
            note = "付费分享预览" if data.get("IsPaidPreview") is True else None

            # 实测 /b/api/share/get 不返回 HasPwd（公开链接带假密码也返回 code=0）；
            # 有提取码时优先查 /b/api/share/info 读取权威 HasPwd，不可用时回退无码探测确认是否真正验码。
            pwd_verified = False
            if res.pwd:
                if isinstance(data.get("HasPwd"), bool):
                    pwd_verified = data["HasPwd"]
                else:
                    req_headers = {
                        "Referer": f"https://www.123684.com/s/{share_key}",
                        "App-Version": "3",
                        "Platform": "web",
                    }
                    await self._acquire_limiter()
                    info_resolved = False
                    try:
                        info_resp = await client.get(
                            "https://www.123684.com/b/api/share/info",
                            params={"shareKey": share_key},
                            headers=req_headers,
                        )
                        if info_resp.status_code in (200, 429):
                            self._observe_response(info_resp)
                        if info_resp.status_code == 200:
                            info_payload = info_resp.json()
                            if isinstance(info_payload, dict) and info_payload.get("code") == 0:
                                info_data = info_payload.get("data") if isinstance(info_payload.get("data"), dict) else {}
                                if info_data.get("Expired") is True or _is_past_timestamp(info_data.get("Expiration")):
                                    return self._status("dead", errno=0, note="分享已过期", method=self.name, title_hint=title)
                                if isinstance(info_data.get("HasPwd"), bool):
                                    pwd_verified = info_data["HasPwd"]
                                    info_resolved = True
                                if not title and info_data.get("ShareName"):
                                    title = info_data.get("ShareName")
                    except (httpx.HTTPError, ValueError):
                        info_resolved = False

                    if not info_resolved:
                        await self._acquire_limiter()
                        try:
                            probe_resp = await client.get(
                                "https://www.123684.com/b/api/share/get",
                                params={
                                    "limit": 1,
                                    "next": 1,
                                    "orderBy": "file_id",
                                    "orderDirection": "asc",
                                    "shareKey": share_key,
                                    "SharePwd": "",
                                    "ParentFileId": 0,
                                    "Page": 1,
                                },
                                headers=req_headers,
                            )
                            self._observe_response(probe_resp)
                            if probe_resp.status_code == 200:
                                pp = probe_resp.json()
                                if isinstance(pp, dict) and pp.get("code") != 0:
                                    pmsg = str(pp.get("message") or "")
                                    if any(k in pmsg for k in ("提取码", "密码")):
                                        pwd_verified = True
                        except (httpx.HTTPError, ValueError):
                            pwd_verified = False

            return self._status(
                "alive",
                errno=0,
                note=note,
                method=self.name,
                pwd_verified=pwd_verified,
                title_hint=title,
                size_hint=size_hint,
            )

        # 5103 同时用于「提取码错误」与「此分享不存在」，优先看文案区分
        if any(k in msg for k in ("提取码错误", "密码错误", "提取码")):
            st = "wrong_pwd" if res.pwd else "need_pwd"
            return self._status(
                st,
                errno=code if isinstance(code, int) else None,
                note=msg[:60] or ("提取码错误" if res.pwd else "需要提取码"),
                method=self.name,
            )
        status = decide_status(self.cfg.get("code") or {}, code)
        if status == "unknown":
            status = _match_contains(self.cfg.get("code_contains"), f"{code} {msg}")
        return self._status(
            status,
            errno=code if isinstance(code, int) else None,
            note=msg[:60] or None,
            method=self.name,
        )


_MOBILE_ID_EXTRACT_RE = re.compile(r"(?:/(?:w|m)/(?:i|s)/|[?&]linkID=|/m/i\?)([A-Za-z0-9_-]{6,})", re.I)


class Mobile139Verifier(ServiceVerifier):
    """中国移动云盘（和彩云 yun.139.com / caiyun.139.com）验活器。"""

    name = "mobile"
    pan_types = (PanType.MOBILE,)
    default_qps = 4.0
    referer = "https://yun.139.com/"
    validates_password = True

    @staticmethod
    def _extract_link_id(url: str) -> str | None:
        m = _MOBILE_ID_EXTRACT_RE.search(url or "")
        return m.group(1) if m else None

    async def check(self, res, client):
        link_id = self._extract_link_id(res.url)
        if not link_id:
            return self._status("unknown", note="无法解析移动云盘 linkID", method=self.name)
        resp = await client.post(
            "https://share-kd-njs.yun.139.com/yun-share/richlifeApp/devapp/IOutLink/getOutLinkInfoV6",
            json={
                "getOutLinkInfoReq": {
                    "account": "",
                    "linkID": link_id,
                    "passwd": res.pwd or "",
                    "caSrt": 1,
                    "coSrt": 1,
                    "srtDr": 0,
                    "bNum": 1,
                    "pCaID": "root",
                    "eNum": 10,
                }
            },
            headers={"Referer": self.referer, "Content-Type": "application/json"},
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
            return self._status("unknown", errno=resp.status_code, note="非 JSON 响应", method=self.name)
        if not isinstance(payload, dict):
            return self._status("unknown", errno=resp.status_code, note="非 JSON 响应", method=self.name)

        rc = str(payload.get("resultCode") if payload.get("resultCode") is not None else "")
        desc = str(payload.get("desc") or "")
        if rc == "0":
            data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
            if _is_past_timestamp(data.get("expireTime")):
                return self._status("dead", errno=0, note="分享链接已过期", method=self.name)
            if "caLst" not in data and "coLst" not in data and "nodNum" not in data:
                return self._status("unknown", errno=0, note="响应缺少目录字段，无法确认可用", method=self.name)
            ca_lst = data.get("caLst") if isinstance(data.get("caLst"), list) else []
            co_lst = data.get("coLst") if isinstance(data.get("coLst"), list) else []
            nod_num = data.get("nodNum")
            if not ca_lst and not co_lst and (nod_num in (None, 0, "0")):
                return self._status("dead", errno=0, note="分享目录为空或文件已被删除", method=self.name)
            # 实测 79/79 正常存活移动云盘链接的目录项均返回 illegalType=1, illegalResult=1（正常审核态），
            # 绝不能据此误杀正常链接。
            title: str | None = None
            size_hint: str | None = None
            if ca_lst and isinstance(ca_lst[0], dict):
                title = ca_lst[0].get("caName")
            elif co_lst and isinstance(co_lst[0], dict):
                title = co_lst[0].get("coName")
                if len(co_lst) == 1:
                    size_hint = format_size_bytes(co_lst[0].get("coSize"))

            pwd_verified = False
            if res.pwd:
                api_pwd = str(data.get("password") or "").strip()
                if api_pwd:
                    pwd_verified = api_pwd.lower() == res.pwd.strip().lower()
                elif data.get("isPasswd") in (True, 1, "1") or data.get("needPwd") in (True, 1, "1"):
                    pwd_verified = True
                elif data.get("isPasswd") in (False, 0, "0") or data.get("needPwd") in (False, 0, "0"):
                    pwd_verified = False
                else:
                    # 响应未回显 password 字段时，发一次无码探测以区分加密分享与公开免密分享
                    await self._acquire_limiter()
                    try:
                        p_resp = await client.post(
                            "https://share-kd-njs.yun.139.com/yun-share/richlifeApp/devapp/IOutLink/getOutLinkInfoV6",
                            json={
                                "getOutLinkInfoReq": {
                                    "account": "",
                                    "linkID": link_id,
                                    "passwd": "",
                                    "caSrt": 1,
                                    "coSrt": 1,
                                    "srtDr": 0,
                                    "bNum": 1,
                                    "pCaID": "root",
                                    "eNum": 1,
                                }
                            },
                            headers={"Referer": self.referer, "Content-Type": "application/json"},
                        )
                        self._observe_response(p_resp)
                        if p_resp.status_code == 200:
                            pp = p_resp.json()
                            if isinstance(pp, dict) and str(pp.get("resultCode") or "") != "0":
                                p_desc = str(pp.get("desc") or "")
                                if any(k in p_desc for k in ("提取码", "密码")):
                                    pwd_verified = True
                    except (httpx.HTTPError, ValueError):
                        pwd_verified = False

            return self._status(
                "alive",
                errno=0,
                method=self.name,
                pwd_verified=pwd_verified,
                title_hint=title,
                size_hint=size_hint,
            )

        if any(k in desc for k in ("提取码", "密码")):
            st = "wrong_pwd" if res.pwd else "need_pwd"
            return self._status(
                st,
                errno=int(rc) if rc.lstrip("-").isdigit() else None,
                note=desc[:60] or None,
                method=self.name,
            )
        status = decide_status(self.cfg.get("code") or {}, rc)
        if status == "unknown":
            status = _match_contains(self.cfg.get("code_contains"), f"{rc} {desc}")
        return self._status(
            status,
            errno=int(rc) if rc.lstrip("-").isdigit() else None,
            note=desc[:60] or None,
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
    "已取消分享", "已经取消", "已过期", "停止分享", "涉嫌违规",
)
_LANZOU_PWD_MARKERS: tuple[str, ...] = ("passwddiv", "请输入密码", "输入密码", "访问密码")
_LANZOU_GENERIC_TITLES = frozenset({"蓝奏云", "lanzou", "文件", "400 bad request", "404 not found", "error"})
_MEGA_PARSE_RE = re.compile(
    r"(?:/(file|folder)/([A-Za-z0-9_-]{6,})|#(F?)!([A-Za-z0-9_-]{6,}))",
    re.I,
)
_GDRIVE_DEAD_MARKERS: tuple[str, ...] = (
    "page not found",
    "error 404",
    "网页未找到",
    "无法找到",
    "file does not exist",
    "文件不存在",
    "in violation of our terms",
    "违反了我们的服务条款",
    "in the owner's trash",
    "已移至回收站",
    "we're sorry. you can't access this item",
)
_GDRIVE_AUTH_MARKERS: tuple[str, ...] = (
    "you need access",
    "request access",
    "需要访问权限",
    "申请访问权限",
    "google drive: sign-in",
)
_GDRIVE_GENERIC_TITLES = frozenset({
    "google drive",
    "google 云端硬盘",
    "google 雲端硬碟",
    "meet google drive",
    "google drive: sign-in",
    "error",
    "网页未找到",
    "page not found",
})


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


_LANZOU_IFRAME_RE = re.compile(r'<iframe[^>]+src=["\'](/fn\?[^"\']+)["\']', re.I)
_LANZOU_OFF_DIV_RE = re.compile(r'<div\b[^>]*\bclass=["\'][^"\']*\boff\b[^"\']*["\']', re.I)
_SCRIPT_TAG_RE = re.compile(r"<script[^>]*>(.*?)</script>", re.I | re.S)
_JS_COMMENT_OR_STR_RE = re.compile(
    r"""('(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|/\*.*?\*/|//[^\n]*)""",
    re.S,
)
_LANZOU_VAR_RE = re.compile(
    r"\b(?:var|let|const)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*(?:(['\"])([^'\"]*)\2|(\d+))\s*;"
)
_LANZOU_FMA_URL_RE = re.compile(
    r"url\s*:\s*['\"]((?:https?://[A-Za-z0-9.-]+)?/filemoreajax\.php[^'\"]*)['\"]",
    re.I,
)
_LANZOU_AJAXM_URL_RE = re.compile(
    r"url\s*:\s*['\"]((?:https?://[A-Za-z0-9.-]+)?/ajax(?:m|file|files)\.php[^'\"]*)['\"]",
    re.I,
)
_LANZOU_AJAX_DATA_OBJ_RE = re.compile(r"data\s*:\s*\{(.*?)\}", re.S)
_LANZOU_AJAX_DATA_EXPR_RE = re.compile(r"data\s*:\s*([^\n;}]*action=downprocess[^\n;}]*)", re.I)
_LANZOU_OBJ_PAIR_RE = re.compile(r"(?:['\"]([^'\"]+)['\"]|([A-Za-z_][A-Za-z0-9_]*))\s*:\s*([^,\n}]+)")


def _strip_js_comments(js: str) -> str:
    """剥离 JS 单行/块级注释，同时完整保留引号内的 URL（如 https://...）。"""
    return _JS_COMMENT_OR_STR_RE.sub(
        lambda m: m.group(0) if m.group(0)[0] in ("'", '"') else " ",
        js,
    )


def _extract_clean_scripts(html: str) -> str:
    """抽取 <script> 块并剥离注释，防止蓝奏云伪造的 //data / //var 干扰解析。"""
    blocks = _SCRIPT_TAG_RE.findall(html or "")
    if not blocks:
        return _strip_js_comments(html or "")
    return "\n".join(_strip_js_comments(b) for b in blocks)


def _parse_lanzou_vars(clean_js: str) -> dict[str, str]:
    vars_map: dict[str, str] = {}
    for name, _quote, str_val, num_val in _LANZOU_VAR_RE.findall(clean_js):
        vars_map[name] = str_val if _quote else num_val
    return vars_map


def _eval_js_concat_expr(expr: str, vars_map: dict[str, str], pwd: str) -> str:
    """求值蓝奏云常见的字符串拼接表达式（如 'action=downprocess&sign='+skdkvip+'&p='+pwd）。"""
    cleaned = expr.strip().rstrip(",").strip()
    parts: list[str] = []
    for tok in re.split(r"\s*\+\s*", cleaned):
        t = tok.strip()
        if not t:
            continue
        if (t.startswith("'") and t.endswith("'")) or (t.startswith('"') and t.endswith('"')):
            parts.append(t[1:-1])
        elif t in ("pwd", "p"):
            parts.append(pwd)
        elif t in vars_map:
            parts.append(vars_map[t])
        elif t.isdigit():
            parts.append(t)
    return "".join(parts)


class LanzouVerifier(ServiceVerifier):
    """蓝奏云分享验活器（支持无后缀 pan.lanzou.com 与全系轮换域名，实测校验文件夹/单文件密码与 iframe）。"""

    name = "lanzou"
    pan_types = (PanType.LANZOU,)
    default_qps = 4.0
    validates_password = True

    @staticmethod
    def _find_dead_marker(text: str) -> str | None:
        for marker in _LANZOU_DEAD_MARKERS:
            if marker in text:
                return marker
        return None

    @staticmethod
    def _has_lanzou_content_marker(text: str, body_text: str, raw_title: str) -> bool:
        if any(tok in text for tok in ("ajaxm.php", "ajaxfile.php", "ajaxfiles.php", "filemoreajax.php", "/fn?")):
            return True
        if "fn?" in body_text:
            return True
        if ("文件大小：" in body_text or "文件大小:" in body_text) and (
            "上传时间" in body_text or "蓝奏" in raw_title or "下载" in body_text
        ):
            return True
        return False

    @staticmethod
    def _parse_filemore_request(clean_js: str, origin: str, pwd: str) -> tuple[str, dict[str, str]] | None:
        m_fma = _LANZOU_FMA_URL_RE.search(clean_js)
        if not m_fma:
            return None
        tail = clean_js[m_fma.end() : m_fma.end() + 1200]
        m_obj = _LANZOU_AJAX_DATA_OBJ_RE.search(tail)
        if not m_obj:
            return None
        vars_map = _parse_lanzou_vars(clean_js)
        post_data: dict[str, str] = {}
        for qk, uk, raw_v in _LANZOU_OBJ_PAIR_RE.findall(m_obj.group(1)):
            k = qk or uk
            v = raw_v.strip()
            if (v.startswith("'") and v.endswith("'")) or (v.startswith('"') and v.endswith('"')):
                post_data[k] = v[1:-1]
            elif k == "pwd" or v == "pwd":
                post_data[k] = pwd
            elif k == "pg" or v == "pgs":
                post_data[k] = "1"
            elif v in vars_map:
                post_data[k] = vars_map[v]
            elif v.isdigit():
                post_data[k] = v
        if not post_data:
            return None
        raw_url = m_fma.group(1)
        post_url = raw_url if raw_url.startswith(("http://", "https://")) else origin + raw_url
        return post_url, post_data

    async def _post_filemore(
        self,
        post_url: str,
        post_data: dict[str, str],
        origin: str,
        referer: str,
        title: str | None,
        client: httpx.AsyncClient,
        *,
        with_pwd: bool,
    ):
        headers = {
            "Referer": referer,
            "Origin": origin,
            "X-Requested-With": "XMLHttpRequest",
        }
        await self._acquire_limiter()
        try:
            resp = await client.post(post_url, data=post_data, headers=headers)
            sig = self._observe_response(resp)
            if sig.circuit_failure:
                return self._status("unknown", errno=resp.status_code, note=f"HTTP {resp.status_code}", method=self.name, title_hint=title)
            payload = resp.json()
        except (httpx.HTTPError, ValueError):
            return None
        if not isinstance(payload, dict):
            return None
        zt = str(payload.get("zt") if payload.get("zt") is not None else "")
        info = str(payload.get("info") or "")
        if zt == "1":
            items = payload.get("text")
            if isinstance(items, list) and len(items) == 0:
                return self._status("dead", errno=200, note="分享文件夹为空", method=self.name, title_hint=title)
            return self._status("alive", errno=200, method=self.name, pwd_verified=with_pwd, title_hint=title)
        if zt == "2" and ("没有" in info or not info):
            return self._status("dead", errno=200, note="分享文件夹为空", method=self.name, title_hint=title)
        if zt == "3" or "密码" in info:
            return self._status(
                "wrong_pwd" if with_pwd else "need_pwd",
                errno=200,
                note=info[:60] or ("访问密码错误" if with_pwd else "需要访问密码"),
                method=self.name,
                title_hint=title,
            )
        dead = self._find_dead_marker(info)
        if dead:
            return self._status("not_found", errno=200, note=dead, method=self.name, title_hint=title)
        return self._status("unknown", errno=200, note=info[:60] or f"filemoreajax zt={zt}", method=self.name, title_hint=title)

    async def _verify_pwd_ajax(
        self,
        html: str,
        host: str,
        referer: str,
        pwd: str,
        title: str | None,
        client: httpx.AsyncClient,
    ):
        """实测校验蓝奏云密码（文件夹走 filemoreajax.php，单文件走 ajaxfile.php / ajaxfiles.php / ajaxm.php）。无法解析时返回 None。"""
        origin = f"https://{host}"
        clean_js = _extract_clean_scripts(html)
        vars_map = _parse_lanzou_vars(clean_js)
        headers = {
            "Referer": referer,
            "Origin": origin,
            "X-Requested-With": "XMLHttpRequest",
        }

        # 1) 文件夹密码校验：POST /filemoreajax.php?...
        parsed_fma = self._parse_filemore_request(clean_js, origin, pwd)
        if parsed_fma is not None:
            post_url, post_data = parsed_fma
            post_data["pwd"] = pwd
            return await self._post_filemore(post_url, post_data, origin, referer, title, client, with_pwd=True)

        # 2) 单文件密码校验：POST https://apifile*.woozooo.com/ajaxfile.php 或 /ajaxm.php / /ajaxfiles.php
        m_am = _LANZOU_AJAXM_URL_RE.search(clean_js)
        if m_am:
            tail = clean_js[m_am.end() : m_am.end() + 1000]
            post_data: dict[str, str] = {}
            m_obj = _LANZOU_AJAX_DATA_OBJ_RE.search(tail)
            if m_obj:
                for qk, uk, raw_v in _LANZOU_OBJ_PAIR_RE.findall(m_obj.group(1)):
                    k = qk or uk
                    v = raw_v.strip()
                    if (v.startswith("'") and v.endswith("'")) or (v.startswith('"') and v.endswith('"')):
                        post_data[k] = v[1:-1]
                    elif k == "p" or v in ("pwd", "p"):
                        post_data[k] = pwd
                    elif v in vars_map:
                        post_data[k] = vars_map[v]
                    elif v.isdigit():
                        post_data[k] = v
                if "action" in post_data or "sign" in post_data:
                    post_data["p"] = pwd
            else:
                m_expr = _LANZOU_AJAX_DATA_EXPR_RE.search(tail)
                if m_expr:
                    evaluated = _eval_js_concat_expr(m_expr.group(1), vars_map, pwd)
                    for pair in evaluated.split("&"):
                        if "=" in pair:
                            k, v = pair.split("=", 1)
                            post_data[k] = v
                    if "action" in post_data or "sign" in post_data:
                        post_data["p"] = pwd
            if post_data.get("sign"):
                raw_url = m_am.group(1)
                post_url = raw_url if raw_url.startswith(("http://", "https://")) else origin + raw_url
                await self._acquire_limiter()
                try:
                    resp = await client.post(post_url, data=post_data, headers=headers)
                    sig = self._observe_response(resp)
                    if sig.circuit_failure:
                        return self._status("unknown", errno=resp.status_code, note=f"HTTP {resp.status_code}", method=self.name, title_hint=title)
                    payload = resp.json()
                except (httpx.HTTPError, ValueError):
                    return None
                if isinstance(payload, dict):
                    zt = str(payload.get("zt") if payload.get("zt") is not None else "")
                    raw_inf = payload.get("inf")
                    inf = str(raw_inf if raw_inf is not None else (payload.get("info") or ""))
                    if zt == "1" and payload.get("url"):
                        real_title = title
                        if isinstance(raw_inf, str) and raw_inf.strip() and raw_inf.strip() != "0":
                            real_title = raw_inf.strip()
                        return self._status("alive", errno=200, method=self.name, pwd_verified=True, title_hint=real_title)
                    if "密码" in inf:
                        return self._status("wrong_pwd", errno=200, note=inf[:60] or "访问密码错误", method=self.name, title_hint=title)
                    dead = self._find_dead_marker(inf)
                    if dead:
                        return self._status("not_found", errno=200, note=dead, method=self.name, title_hint=title)
                    return self._status("unknown", errno=200, note=inf[:60] or f"ajaxm zt={zt}", method=self.name, title_hint=title)

        return None

    async def check(self, res, client):
        host = safe_hostname(res.url)
        referer = f"https://{host}/" if host else "https://pan.lanzou.com/"
        resp = await client.get(res.url, headers={"Referer": referer})
        sig = self._observe_response(resp)
        if sig.circuit_failure:
            return self._status(
                "unknown", errno=resp.status_code, note=f"HTTP {resp.status_code}", method=self.name
            )
        text = resp.text or ""
        # ⚠️ 实测蓝奏云失效链接（如 /tp/...）常返回 HTTP 405 + <div class="off">文件不存在，或者已被删除</div>，
        # 必须在拦截非 200 之前先检查死链文案！
        dead_marker = self._find_dead_marker(text)
        if dead_marker:
            return self._status("not_found", errno=resp.status_code, note=dead_marker, method=self.name)
        if resp.status_code == 404:
            return self._status("not_found", errno=404, note="页面不存在", method=self.name)
        if resp.status_code != 200:
            return self._status(
                "unknown", errno=resp.status_code, note=f"HTTP {resp.status_code}", method=self.name
            )

        m_title = _TITLE_TAG_RE.search(text)
        raw_title = html_mod.unescape(re.sub(r"<[^>]+>", "", m_title.group(1))).strip() if m_title else ""
        clean_title = re.sub(r"\s*[-–—|]\s*蓝奏云.*$", "", raw_title).strip() or None
        if clean_title and clean_title.lower() in _LANZOU_GENERIC_TITLES:
            clean_title = None
        # 蓝奏云文件夹模板的 <style> CSS 里恒含 .passwddiv-user/.passwddiv-input，
        # 必须剥离 style/script 后再检查密码表单，避免把所有公开文件夹误判为 need_pwd。
        body_text = re.sub(r"<(style|script)[^>]*>.*?</\1>", " ", text, flags=re.I | re.S)
        final_host = safe_hostname(str(resp.url)) or host
        page_url = str(resp.url) or res.url

        if any(m in body_text for m in _LANZOU_PWD_MARKERS):
            if res.pwd and final_host:
                ajax_result = await self._verify_pwd_ajax(text, final_host, page_url, res.pwd, clean_title, client)
                if ajax_result is not None:
                    return ajax_result
            return self._status(
                "need_pwd",
                errno=200,
                note="需要访问密码（未能自动校验密码）" if res.pwd else "需要访问密码",
                method=self.name,
                title_hint=clean_title,
            )

        # 单文件页含 <iframe src="/fn?..."> 时跟进校验 iframe，拦截外层有标题但内层已失效/需密假阳
        body_no_comments = re.sub(r"<!--.*?-->", " ", text, flags=re.S)
        m_ifr = _LANZOU_IFRAME_RE.search(body_no_comments)
        if m_ifr and final_host:
            ifr_url = f"https://{final_host}{m_ifr.group(1)}"
            await self._acquire_limiter()
            try:
                ifr_resp = await client.get(
                    ifr_url,
                    headers={"Referer": page_url},
                )
                ifr_sig = self._observe_response(ifr_resp)
                if ifr_sig.circuit_failure:
                    return self._status(
                        "unknown", errno=ifr_resp.status_code, note=f"iframe HTTP {ifr_resp.status_code}", method=self.name, title_hint=clean_title
                    )
                ifr_text = ifr_resp.text or ""
                ifr_dead = self._find_dead_marker(ifr_text)
                if ifr_dead:
                    return self._status("not_found", errno=ifr_resp.status_code, note=ifr_dead, method=self.name, title_hint=clean_title)
                if ifr_resp.status_code == 404:
                    return self._status("not_found", errno=404, note="下载页不存在", method=self.name, title_hint=clean_title)
                if ifr_resp.status_code != 200:
                    return self._status(
                        "unknown", errno=ifr_resp.status_code, note=f"iframe HTTP {ifr_resp.status_code}", method=self.name, title_hint=clean_title
                    )
                ifr_body = re.sub(r"<(style|script)[^>]*>.*?</\1>", " ", ifr_text, flags=re.I | re.S)
                if any(m in ifr_body for m in _LANZOU_PWD_MARKERS):
                    if res.pwd:
                        ajax_result = await self._verify_pwd_ajax(ifr_text, final_host, ifr_url, res.pwd, clean_title, client)
                        if ajax_result is not None:
                            return ajax_result
                    return self._status(
                        "need_pwd",
                        errno=200,
                        note="需要访问密码（未能自动校验密码）" if res.pwd else "需要访问密码",
                        method=self.name,
                        title_hint=clean_title,
                    )
                if any(tok in ifr_text for tok in ("ajaxm.php", "ajaxfile.php", "ajaxfiles.php", "down_", "tourl")):
                    return self._status("alive", errno=200, method=self.name, title_hint=clean_title)
                return self._status("unknown", errno=200, note="iframe 非预期响应", method=self.name, title_hint=clean_title)
            except httpx.HTTPError:
                return self._status("unknown", errno=200, note="iframe 校验失败", method=self.name, title_hint=clean_title)

        # 公开文件夹若能解析出 filemoreajax 参数，顺带实测确认目录非空（拦截已被清空的公开目录假阳）
        if final_host and "filemoreajax.php" in text:
            origin = f"https://{final_host}"
            clean_js = _extract_clean_scripts(text)
            parsed_fma = self._parse_filemore_request(clean_js, origin, pwd="")
            if parsed_fma is not None and ("fid" in parsed_fma[1] or "uid" in parsed_fma[1]):
                fma_result = await self._post_filemore(
                    parsed_fma[0], parsed_fma[1], origin, page_url, clean_title, client, with_pwd=False
                )
                if fma_result is not None:
                    return fma_result
                return self._status("unknown", errno=200, note="filemoreajax 校验失败", method=self.name, title_hint=clean_title)

        if self._has_lanzou_content_marker(text, body_text, raw_title):
            return self._status("alive", errno=200, method=self.name, title_hint=clean_title)
        # 蓝奏云部分失效短链返回 200 空标题 + <div class="off"><div class="off0"> 感叹号空页
        if _LANZOU_OFF_DIV_RE.search(body_text):
            return self._status("not_found", errno=200, note="分享链接已失效或不存在", method=self.name)
        return self._status("unknown", errno=200, note="非预期响应（缺少蓝奏云内容标记）", method=self.name)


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
        if host != "kdocs.cn" and not host.endswith(".kdocs.cn"):
            return self._status("unsupported", note="该在线文档暂不支持验活", method=self.name)
        m = re.search(r"/l/([A-Za-z0-9_-]{6,})", safe_urlsplit(res.url).path or "")
        if not m:
            return self._status("unknown", note="无法解析文档分享 ID", method=self.name)
        sid = m.group(1)
        resp = await client.get(
            f"https://drive.kdocs.cn/api/v5/links/{sid}",
            headers={"Referer": self.referer, "Accept": "application/json"},
        )
        # ⚠️ 实测金山文档对已删除/不存在/禁止访问链接均返回 HTTP 403 + 业务 JSON
        # （如 {"result":"lightLinkNotExist","msg":"轻地址不存在"} / {"result":"lightlinkForbid","msg":"链接文档禁止访问"}）；
        # 必须先尝试解析业务 JSON，绝不能把正常 403 业务错误当成限流触发熔断或漏判为 UNKNOWN！
        payload: object = None
        try:
            payload = resp.json()
        except ValueError:
            payload = None

        is_kdocs_json = isinstance(payload, dict) and any(
            k in payload for k in ("result", "msg", "message", "fileinfo", "linkinfo")
        )
        sig = self._observe_response(
            resp,
            throttled_codes=(429,) if (resp.status_code == 403 and is_kdocs_json) else (429, 403),
        )
        if sig.circuit_failure:
            return self._status(
                "unknown", errno=resp.status_code, note=f"HTTP {resp.status_code}", method=self.name
            )
        if not isinstance(payload, dict):
            return self._status(
                "unknown", errno=resp.status_code, note="非 JSON 响应", method=self.name
            )
        if resp.status_code == 404:
            return self._status("not_found", errno=404, note="文档不存在或已取消分享", method=self.name)
        if resp.status_code == 200 and isinstance(payload.get("fileinfo"), dict):
            fi = payload["fileinfo"]
            li = payload.get("linkinfo") if isinstance(payload.get("linkinfo"), dict) else {}
            st_top = str(payload.get("status") or "").lower()
            st_link = str(li.get("status") or "").lower()
            dead_states = ("deleted", "expired", "cancelled", "close", "closed", "forbid", "forbidden", "banned")
            if fi.get("deleted") or st_top in dead_states or st_link in dead_states:
                return self._status("dead", errno=200, note="文档已删除或已停止分享", method=self.name)
            if _is_past_timestamp(li.get("expire_time")) or _is_past_timestamp(payload.get("expire_time")):
                return self._status("dead", errno=200, note="文档链接已过期", method=self.name)
            title = fi.get("fname")
            size_hint = format_size_bytes(fi.get("fsize"))
            need_pwd = bool(payload.get("need_password") or fi.get("need_password") or li.get("need_password"))
            if need_pwd:
                # 金山文档 v5/links 不校验提取码，带错码时绝不能误报 ALIVE
                return self._status(
                    "need_pwd",
                    errno=200,
                    note="需要提取码（暂不支持校验提取码）" if res.pwd else "需要提取码",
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
        result_code = str(payload.get("result") or "")
        msg = str(payload.get("msg") or payload.get("message") or result_code or "")
        combined = f"{result_code} {msg}".lower()
        if any(k in combined for k in ("密码", "password", "passcode")):
            return self._status("need_pwd", errno=resp.status_code, note=msg[:60], method=self.name)
        if any(k in combined for k in ("notexist", "not_exist", "not found", "不存在")):
            return self._status("not_found", errno=resp.status_code, note=msg[:60], method=self.name)
        if any(k in combined for k in ("forbid", "禁止访问", "deleted", "cancel", "expire", "close", "已删除", "已取消", "已过期", "已失效", "违规")):
            return self._status("dead", errno=resp.status_code, note=msg[:60], method=self.name)
        if any(k in combined for k in ("login", "登录", "permission", "权限")):
            return self._status("need_pwd", errno=resp.status_code, note=msg[:60], method=self.name)
        return self._status(
            "unknown", errno=resp.status_code, note=msg[:60] or f"HTTP {resp.status_code}", method=self.name
        )


class MegaVerifier(ServiceVerifier):
    """Mega 分享验活器（官方匿名 API g.api.mega.co.nz/cs，兼容数组与裸整数错误码）。"""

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

        # Mega 文件夹失效时直接返回裸整数 -9（而非 [-9]）
        if isinstance(payload, int):
            first: object = payload
        elif isinstance(payload, list) and payload:
            first = payload[0]
        else:
            return self._status("unknown", errno=resp.status_code, note="非预期响应", method=self.name)

        if isinstance(first, dict):
            if is_folder and isinstance(first.get("f"), list) and len(first["f"]) == 0:
                return self._status("dead", errno=0, note="Mega 文件夹为空", method=self.name)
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
    """Google Drive 公开分享验活器（精确区分 401/权限申请、404/违规/回收站与真实可访问文件）。"""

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
        if final_host == "accounts.google.com" or resp.status_code == 401:
            return self._status("need_pwd", errno=resp.status_code, note="需登录或申请访问权限", method=self.name)
        if resp.status_code == 404:
            return self._status("not_found", errno=404, note="Google Drive 文件不存在", method=self.name)
        if resp.status_code != 200:
            return self._status(
                "unknown", errno=resp.status_code, note=f"HTTP {resp.status_code}", method=self.name
            )
        text = resp.text or ""
        low_text = text.lower()
        m_title = _TITLE_TAG_RE.search(text)
        raw_title = html_mod.unescape(re.sub(r"<[^>]+>", "", m_title.group(1))).strip() if m_title else ""
        low_title = raw_title.lower()

        for marker in _GDRIVE_DEAD_MARKERS:
            if marker in low_title or marker in low_text:
                st = "dead" if ("violation" in marker or "违规" in marker or "trash" in marker or "回收站" in marker) else "not_found"
                return self._status(st, errno=200, note="Google Drive 文件不存在或已违规移除", method=self.name)
        for marker in _GDRIVE_AUTH_MARKERS:
            if marker in low_title or marker in low_text:
                return self._status("need_pwd", errno=200, note="需登录或申请访问权限", method=self.name)

        clean_title = re.sub(r"\s*[-–—]\s*Google\s*(?:Drive|云端硬盘|雲端硬碟)\s*$", "", raw_title, flags=re.I).strip() or None
        if clean_title and (
            clean_title.lower() in _GDRIVE_GENERIC_TITLES
            or re.search(r"^(?:error\s*\d+|40[0134]\b|50\d\b|sorry\b)|that['’]s an error", clean_title, re.I)
        ):
            clean_title = None
        if "_DRIVE_VIEWER" in text or clean_title:
            return self._status("alive", errno=200, method=self.name, title_hint=clean_title)
        return self._status("unknown", errno=200, note="非预期响应", method=self.name)


# 注册顺序即调度顺序
SERVICE_VERIFIERS: tuple[type[ServiceVerifier], ...] = (
    QuarkVerifier,
    UCVerifier,
    AliyunVerifier,
    Pan115Verifier,
    TianyiVerifier,
    Pan123Verifier,
    Mobile139Verifier,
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
    "Mobile139Verifier",
    "Pan115Verifier",
    "Pan123Verifier",
    "QuarkVerifier",
    "SERVICE_VERIFIERS",
    "TianyiVerifier",
    "UCVerifier",
]
