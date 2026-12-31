"""Bilibili outbound HTTP operations (comment reply and DM send)."""
from __future__ import annotations

import json
import time
from typing import Any

import httpx

from .session import BilibiliSession


class BilibiliOutbound:
    def __init__(self, session: BilibiliSession) -> None:
        self.session = session

    async def post_comment_reply(
        self,
        client: httpx.AsyncClient,
        *,
        comment_type: int,
        oid: str,
        root_rpid: str,
        parent_rpid: str,
        message: str,
        csrf: str,
    ) -> tuple[int, dict[str, Any] | None, str]:
        payload = {
            "type": comment_type,
            "oid": oid,
            "root": root_rpid,
            "parent": parent_rpid,
            "message": message,
            "plat": 1,
            "csrf": csrf,
        }
        resp = await client.post(
            "https://api.bilibili.com/x/v2/reply/add",
            data=payload,
            headers=self.session.headers("https://www.bilibili.com/"),
        )
        if resp.status_code != 200:
            return resp.status_code, None, ""
        try:
            body = resp.json()
        except Exception:
            return resp.status_code, None, "invalid_json"
        if not isinstance(body, dict):
            return resp.status_code, None, "invalid_json"
        return resp.status_code, body, ""

    async def post_dm(
        self,
        client: httpx.AsyncClient,
        *,
        sender_uid: str,
        receiver_uid: str,
        message: str,
        csrf: str,
        dev_id: str,
    ) -> tuple[int, dict[str, Any] | None, str]:
        payload = {
            "msg[sender_uid]": sender_uid,
            "msg[receiver_id]": receiver_uid,
            "msg[receiver_type]": 1,
            "msg[msg_type]": 1,
            "msg[msg_status]": 0,
            "msg[content]": json.dumps({"content": message[:800]}, ensure_ascii=False),
            "msg[timestamp]": int(time.time()),
            "msg[new_face_version]": 0,
            "msg[dev_id]": dev_id,
            "from_firework": 0,
            "build": 0,
            "mobi_app": "web",
            "csrf_token": csrf,
            "csrf": csrf,
        }
        resp = await client.post(
            "https://api.vc.bilibili.com/web_im/v1/web_im/send_msg",
            data=payload,
            headers=self.session.headers("https://message.bilibili.com/"),
        )
        if resp.status_code != 200:
            return resp.status_code, None, ""
        try:
            body = resp.json()
        except Exception:
            return resp.status_code, None, "invalid_json"
        if not isinstance(body, dict):
            return resp.status_code, None, "invalid_json"
        return resp.status_code, body, ""
