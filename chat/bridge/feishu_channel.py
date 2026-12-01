# -*- coding: utf-8 -*-
"""飞书发送侧通道：tenant_access_token 缓存 + 单聊文本分块 + 文件消息。

只用 OpenAPI REST（requests），**不 import lark_oapi**——长连接收事件在 feishu_main，
发送侧保持零新依赖、可注入 requests 假对象做单测。 FeishuChannel。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import requests

_BASE = "https://open.feishu.cn"
DEFAULT_CHUNK_LIMIT = 1500


class FeishuApiError(RuntimeError):
    """OpenAPI 返回非零 code（含网络层失败）。桥主循环捕获后回发告警。"""


class FeishuChannel:
    def __init__(self, app_id: str, app_secret: str, session: requests.Session | None = None):
        self.app_id = str(app_id)
        self.app_secret = str(app_secret)
        self._http = session or requests.Session()
        self._token: str = ""
        self._token_expire_at: float = 0.0


    def token(self) -> str:
        """tenant_access_token 缓存：过期前 5 分钟即重取（飞书有效 2 小时）。

        ⚠️ 该接口的 tenant_access_token/expire 在响应**顶层**、没有 data 包壳
        （im/v1/* 才有 data）——测试假响应必须照真实形状给。"""
        if self._token and time.time() < self._token_expire_at:
            return self._token
        body = self._request_json(
            "/open-apis/auth/v3/tenant_access_token/internal",
            payload={"app_id": self.app_id, "app_secret": self.app_secret},
            authed=False,
        )
        self._token = str(body.get("tenant_access_token") or "")
        if not self._token:
            raise FeishuApiError(f"未取到 tenant_access_token: {body}")
        expire = int(body.get("expire") or 7200)
        self._token_expire_at = time.time() + max(60, expire - 300)
        return self._token


    def send_text(self, open_id: str, text: str, chunk_limit: int = DEFAULT_CHUNK_LIMIT) -> int:
        """按段落/行分块发文本，返回发出条数（空文本不发）。"""
        chunks = split_text(text, chunk_limit)
        for chunk in chunks:
            self._send_message(open_id, "text", {"text": chunk})
        return len(chunks)

    def send_file(self, open_id: str, path: Path) -> None:
        """上传并发送文件消息：.pdf 用 pdf 类型，其余（如 .md）用 stream 通用附件。"""
        path = Path(path)
        file_type = "pdf" if path.suffix.lower() == ".pdf" else "stream"
        with path.open("rb") as fh:
            data = self._post_multipart(
                "/open-apis/im/v1/files",
                form={"file_type": file_type, "file_name": path.name},
                file_field="file",
                file_handle=fh,
            )
        file_key = str((data or {}).get("file_key") or "")
        if not file_key:
            raise FeishuApiError(f"文件上传未返回 file_key: {data}")
        self._send_message(open_id, "file", {"file_key": file_key})


    def download_media(self, message_id: str, resource_key: str) -> bytes:
        """下载消息内资源（音频/视频/文件统一 type=file；官方文档核实）。

        权限即现有 im:message，无需新增 scope。成功 HTTP 200 返回二进制流；
        非 200 时响应体是 JSON 错误（不是文件），尽力取 code/msg 抛 FeishuApiError——
        绝不把错误体当音频字节返回。空参数会拼出 /resources/?type=file 被网关裸 404
        （b'404 page not found'，），先本地拦下给出可读错误。"""
        if not message_id or not resource_key:
            raise FeishuApiError(f"飞书资源下载失败：message_id/resource_key 为空（{message_id!r}/{resource_key!r}）")
        headers = {"Authorization": f"Bearer {self.token()}"}
        url = (f"{_BASE}/open-apis/im/v1/messages/{message_id}"
               f"/resources/{resource_key}?type=file")
        try:
            resp = self._http.get(url, headers=headers, timeout=60)
        except OSError as exc:
            raise FeishuApiError(f"飞书资源下载失败 {message_id}: {exc}") from exc
        if resp.status_code != 200:
            try:
                body = resp.json()
                detail = f"{body.get('code')} {body.get('msg')}"
            except (OSError, ValueError):
                detail = str(getattr(resp, "content", b""))[:200]
            raise FeishuApiError(f"飞书资源下载失败 {detail}")
        return resp.content


    def get_user_info(self, open_id: str) -> dict:
        """open_id → ``{"name": 姓名, "avatar": 头像 URL}``（contact/v3）。

        ⚠️ 权限口径（真机实测 99991672）：本接口吃的是**应用身份通讯录读权限**
        `contact:contact.base:readonly`，`contact:user.base:readonly`（用户身份口径）不算。
        未开权限/不在可见范围时 code≠0 抛 FeishuApiError——调用方吞掉回退短 ID 即可，
        监控显示姓名属锦上添花，绝不允许影响主链路。"""
        if not open_id:
            raise FeishuApiError("查询用户信息失败：open_id 为空")
        headers = {"Authorization": f"Bearer {self.token()}"}
        url = f"{_BASE}/open-apis/contact/v3/users/{open_id}?user_id_type=open_id"
        try:
            resp = self._http.get(url, headers=headers, timeout=10)
            body = resp.json()
        except (OSError, ValueError) as exc:
            raise FeishuApiError(f"飞书用户信息请求失败 {open_id}: {exc}") from exc
        if int(body.get("code", -1)) != 0:
            raise FeishuApiError(
                f"飞书用户信息接口报错 {open_id}: {body.get('code')} {body.get('msg')}")
        user = (body.get("data") or {}).get("user") or {}
        avatar = user.get("avatar") or {}
        return {
            "name": str(user.get("name") or ""),
            "avatar": str(avatar.get("avatar_240x240") or avatar.get("avatar_72x72") or ""),
        }

    def _send_message(self, open_id: str, msg_type: str, content: dict) -> None:
        self._post_json(
            "/open-apis/im/v1/messages?receive_id_type=open_id",
            payload={
                "receive_id": open_id,
                "msg_type": msg_type,
                "content": json.dumps(content, ensure_ascii=False),
            },
        )


    def _request_json(self, path: str, payload: dict, authed: bool = True) -> dict:
        """POST 并校验 code，返回**完整响应体**（顶层字段接口用这个）。"""
        headers = {"Content-Type": "application/json; charset=utf-8"}
        if authed:
            headers["Authorization"] = f"Bearer {self.token()}"
        try:
            resp = self._http.post(_BASE + path, json=payload, headers=headers, timeout=30)
            body = resp.json()
        except (OSError, ValueError) as exc:
            raise FeishuApiError(f"飞书请求失败 {path}: {exc}") from exc
        if int(body.get("code", -1)) != 0:
            raise FeishuApiError(f"飞书接口报错 {path}: {body.get('code')} {body.get('msg')}")
        return body

    def _post_json(self, path: str, payload: dict, authed: bool = True) -> dict:
        """返回 data 包壳（im/v1/* 等常规接口形状）。"""
        return self._request_json(path, payload, authed).get("data") or {}

    def _post_multipart(self, path: str, form: dict, file_field: str, file_handle) -> dict:
        headers = {"Authorization": f"Bearer {self.token()}"}
        try:
            resp = self._http.post(
                _BASE + path,
                data=form,
                files={file_field: file_handle},
                headers=headers,
                timeout=120,
            )
            body = resp.json()
        except (OSError, ValueError) as exc:
            raise FeishuApiError(f"飞书上传失败 {path}: {exc}") from exc
        if int(body.get("code", -1)) != 0:
            raise FeishuApiError(f"飞书上传报错 {path}: {body.get('code')} {body.get('msg')}")
        return body.get("data") or {}


def split_text(text: str, limit: int = DEFAULT_CHUNK_LIMIT) -> list[str]:
    """长文本分块：优先空行、其次换行、最后硬切；每块 ≤ limit 字符。"""
    text = str(text or "")
    if not text.strip():
        return []
    if len(text) <= limit:
        return [text]

    def _split_unit(unit: str, sep: str, out: list[str]) -> None:
        if len(unit) <= limit:
            _append(out, unit, sep or "\n")
            return
        if sep == "\n\n":
            for piece in unit.split("\n\n"):
                _split_unit(piece, "\n", out)
        elif sep == "\n":
            for piece in unit.split("\n"):
                _split_unit(piece, "", out)
        else:
            for i in range(0, len(unit), limit):
                _append(out, unit[i:i + limit], "")

    def _append(out: list[str], piece: str, joiner: str) -> None:
        if not piece:
            return
        if out and len(out[-1]) + len(joiner) + len(piece) <= limit:
            out[-1] = out[-1] + joiner + piece
        else:
            out.append(piece)

    chunks: list[str] = []
    _split_unit(text, "\n\n", chunks)
    return chunks
