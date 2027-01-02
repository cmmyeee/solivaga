"""人物卡片新建 / 删除接口（PersonStore + HTTP API）回归单测。"""
from __future__ import annotations

import time
from httpx import ASGITransport, AsyncClient

from app.runtime import SoulFlowRuntime
from app.schemas import UnifiedMessageEvent
from app.server.api import create_app


async def test_person_create_and_delete_api_lifecycle(tmp_path):
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        app = create_app(rt)
        headers = {"X-SF-Token": app.state.console_token}
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://127.0.0.1:9300",
            headers=headers,
        ) as c:
            # 1. 新建绑定平台账号的人物卡片（带关系、印象与初始正文备注）
            r_create = await c.post(
                "/api/persons",
                json={
                    "display_name": "测试好友A",
                    "platform": "qq",
                    "platform_uid": "200012345",
                    "relationship": "friend",
                    "short_gist": "爱喝美式的摄影群友",
                    "notes": "平时周末爱去扫街，擅长胶片。",
                },
            )
            assert r_create.status_code == 200, r_create.text
            body = r_create.json()
            assert body["ok"] is True
            person = body["person"]
            pid = person["person_id"]
            assert pid.startswith("p_")
            assert person["display_name"] == "测试好友A"
            assert person["relationship"] == "friend"
            assert person["short_gist"] == "爱喝美式的摄影群友"
            assert "platform_uid" not in person
            assert person["uid_masked"]

            # 档案 Markdown 文件已同步生成并包含备注
            r_file = await c.get("/api/memory/file", params={"ref": person["profile_ref"]})
            assert r_file.status_code == 200
            md_txt = r_file.json()["content"]
            assert "爱喝美式的摄影群友" in md_txt
            assert "平时周末爱去扫街" in md_txt

            # 2. 相同 (platform, platform_uid) 重复新建必须 400 拒绝，不能分裂成两份档案
            r_dup = await c.post(
                "/api/persons",
                json={
                    "display_name": "重复名字",
                    "platform": "qq",
                    "platform_uid": "200012345",
                },
            )
            assert r_dup.status_code == 400

            # 3. 不填 platform_uid 也允许手动建卡（自动生成 manual 身份，方便先写备注后绑定）
            r_manual = await c.post(
                "/api/persons",
                json={"display_name": "未绑定好友B", "relationship": "acquaintance"},
            )
            assert r_manual.status_code == 200, r_manual.text
            pid_manual = r_manual.json()["person"]["person_id"]
            assert pid_manual != pid

            # 4. 写入一条关联 raw_messages，删除人物时必须保留原消息记录（仅清空 person_id），同时删档案和 MD
            ev = UnifiedMessageEvent(
                msg_id="m_keep_1",
                stream_id="qq:group:90001",
                platform="qq",
                chat_type="group",
                chat_name="测试群",
                sender_uid="200012345",
                sender_name="测试好友A",
                person_id=pid,
                content_text="周末去拍片",
                created_at=int(time.time() * 1000),
            )
            await rt.streams.ingest_message(ev)

            r_del = await c.delete(f"/api/persons/{pid}")
            assert r_del.status_code == 200, r_del.text
            assert r_del.json()["ok"] is True

            # 卡片与身份均已移除，再次获取 404
            r_gone = await c.get(f"/api/persons/{pid}")
            assert r_gone.status_code == 404
            idents_left = await rt.db.fetchall("SELECT * FROM person_identities WHERE person_id = ?", (pid,))
            assert idents_left == []
            assert not rt.vault.resolve_safe(person["profile_ref"]).exists()
            # 原始聊天记录保留，person_id 已解绑
            raw_row = await rt.db.fetchone("SELECT person_id, content_text FROM raw_messages WHERE msg_id = ?", ("m_keep_1",))
            assert raw_row is not None and raw_row["content_text"] == "周末去拍片"
            assert raw_row["person_id"] == ""

            # 5. 严禁删除 owner 主人档案
            r_owner = await c.post(
                "/api/persons",
                json={"display_name": "主人档案", "platform": "web", "platform_uid": "owner_u1", "relationship": "owner"},
            )
            assert r_owner.status_code == 200
            owner_pid = r_owner.json()["person"]["person_id"]
            r_del_owner = await c.delete(f"/api/persons/{owner_pid}")
            assert r_del_owner.status_code == 400

            # 6. 删除不存在的 person_id 返回 404
            r_del_404 = await c.delete("/api/persons/p_nonexistent_999")
            assert r_del_404.status_code == 404
    finally:
        await rt.stop()
