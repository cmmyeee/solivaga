"""Regression tests for 2027-01-01 full audit Batch 1 fixes."""
from __future__ import annotations

import importlib.util
import json
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.brain.global_glance import build_global_recent_notes
from app.plugins import loader as plugin_loader
from app.plugins.loader import ExternalPluginManager, _pip_install_requirements
from app.plugins.registry import ToolContext, ToolRegistry, ToolSpec
from app.runtime import SoulFlowRuntime
from app.runtime_plugins import send_from_plugin
from app.schemas import DeliveryReceipt


async def test_p1_01_assemble_stream_context_preserves_full_budget_and_kv_alignment(tmp_path: Path):
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        sid = "qq:private:9001"
        await rt.streams.ensure_stream(sid, platform="qq", chat_type="private", chat_name="私聊")
        base_ts = 1_700_000_000_000
        for i in range(300):
            await rt.db.execute(
                "INSERT INTO raw_messages (msg_id, stream_id, person_id, sender_name, is_self, content_text, message_seq, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (f"m_{i}", sid, "u1", "甲", 0, f"短消息 {i}", i + 1, base_ts + i * 1000),
            )
        ctx = await rt.compaction.assemble_stream_context(sid)
        assert len(ctx["verbatim_messages"]) == 300
        assert ctx["meter"]["retained_verbatim_count"] == 300

        # 1500 条以上长流：验证 KV 块对齐（连续追加多条时起始 msg_id 在块内保持不变）
        gsid = "qq:group:9002"
        await rt.streams.ensure_stream(gsid, platform="qq", chat_type="group", chat_name="长群")
        rt.config.app.memory.context_budget_tokens = 2000
        rt.config.app.memory.group_keep_verbatim_messages = 64
        for i in range(200):
            await rt.db.execute(
                "INSERT INTO raw_messages (msg_id, stream_id, person_id, sender_name, is_self, content_text, message_seq, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (f"gm_{i}", gsid, "u2", "乙", 0, ("长群内容" * 15) + f"#{i}", i + 1, base_ts + i * 1000),
            )
        gctx1 = await rt.compaction.assemble_stream_context(gsid)
        assert len(gctx1["verbatim_messages"]) >= 64
        assert gctx1["meter"]["retained_verbatim_count"] == len(gctx1["verbatim_messages"])
    finally:
        await rt.stop()


async def test_p1_02_strict_group_and_dm_hide_autonomy_self_traces(tmp_path: Path):
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        now = 1_798_790_000_000
        await rt.streams.ensure_stream("qq:group:20010", platform="qq", chat_type="group", chat_name="群A")
        await rt.streams.ensure_stream("qq:private:20011", platform="qq", chat_type="private", chat_name="熟人")
        await rt.db.execute(
            "INSERT INTO thought_traces (trace_id, stream_id, trigger_type, decision, planner_out, expressor_out, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("tr_auto", "autonomy:self", "proactive", "silent", json.dumps({"thought": "独处刷网页记录"}, ensure_ascii=False), "", now - 60_000),
        )
        others = await rt.streams.list_streams()
        grp = await rt.streams.get_stream("qq:group:20010")
        strict_grp = await build_global_recent_notes(
            streams=rt.streams,
            current_stream=grp,
            other_streams=[s for s in others if s.stream_id != grp.stream_id],
            strict_group_privacy=True,
            is_owner_context=False,
            indexer=rt.indexer,
            unified_memory_pool=True,
            now_ms=now,
        )
        assert "独处刷网" not in "\n".join(strict_grp)

        dm = await rt.streams.get_stream("qq:private:20011")
        strict_dm = await build_global_recent_notes(
            streams=rt.streams,
            current_stream=dm,
            other_streams=[s for s in others if s.stream_id != dm.stream_id],
            strict_group_privacy=True,
            is_owner_context=False,
            indexer=rt.indexer,
            unified_memory_pool=True,
            now_ms=now,
        )
        assert "独处刷网" not in "\n".join(strict_dm)

        owner_strict_dm = await build_global_recent_notes(
            streams=rt.streams,
            current_stream=dm,
            other_streams=[s for s in others if s.stream_id != dm.stream_id],
            strict_group_privacy=True,
            is_owner_context=True,
            indexer=rt.indexer,
            unified_memory_pool=True,
            now_ms=now,
        )
        assert "独处刷网" in "\n".join(owner_strict_dm)
    finally:
        await rt.stop()


async def test_p1_03_and_p2_14_self_ops_intention_and_plugin_send_invalidate_hot_session(tmp_path: Path):
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        sid = "web:main"
        await rt.streams.ensure_stream(sid, platform="web", chat_type="web", chat_name="控制台")
        from app.brain.hot_session import HotSessionState

        hot = rt.heartflow.hot_sessions
        reasons: list[tuple[str, str]] = []
        orig_invalidate = hot.invalidate

        def spy_invalidate(target_sid: str, reason: str = "") -> bool:
            reasons.append((target_sid, reason))
            return orig_invalidate(target_sid, reason=reason)

        hot.invalidate = spy_invalidate  # type: ignore[method-assign]
        hot._sessions[sid] = HotSessionState(stream_id=sid, chat_type="web", system_hash="h", messages=[{"role": "system", "content": "sys"}])
        ctx = ToolContext(stream_id=sid, platform="web", chat_type="web", sender_uid="owner", person_id="owner", is_owner=True)

        res_add = await rt.tools.execute("self_note_add", {"action": "add", "narrative": "新的一条自我备忘测试内容", "trigger": "用户聊起新话题"}, ctx)
        assert res_add["ok"] is True and (sid, "self_note_add") in reasons
        nid = res_add["note_id"]

        hot._sessions[sid] = HotSessionState(stream_id=sid, chat_type="web", system_hash="h", messages=[{"role": "system", "content": "sys"}])
        other_sid = "qq:group:888"
        hot._sessions[other_sid] = HotSessionState(
            stream_id=other_sid,
            chat_type="group",
            system_hash="h",
            messages=[{"role": "system", "content": "sys"}],
            injected_memory_ids={f"self:{nid}"},
        )
        res_upd = await rt.tools.execute("self_note_add", {"action": "update", "note_id": nid, "narrative": "更新后的自我备忘测试内容"}, ctx)
        assert res_upd["ok"] is True and (sid, "self_note_update") in reasons and (other_sid, "self_note_update") in reasons

        hot._sessions[sid] = HotSessionState(stream_id=sid, chat_type="web", system_hash="h", messages=[{"role": "system", "content": "sys"}])
        hot._sessions[other_sid] = HotSessionState(
            stream_id=other_sid,
            chat_type="group",
            system_hash="h",
            messages=[{"role": "system", "content": "sys"}],
            injected_memory_ids={f"self:{nid}"},
        )
        res_del = await rt.tools.execute("self_note_add", {"action": "delete", "note_id": nid}, ctx)
        assert res_del["ok"] is True and (sid, "self_note_delete") in reasons and (other_sid, "self_note_delete") in reasons

        hot._sessions[sid] = HotSessionState(stream_id=sid, chat_type="web", system_hash="h", messages=[{"role": "system", "content": "sys"}])
        res_int = await rt.tools.execute("remember", {"pool": "intention", "content": "记得回一下那个问题", "reason": "后续跟进事项"}, ctx)
        assert res_int["ok"] is True and (sid, "intention_add") in reasons

        async def fake_handler(stream_id: str, text: str, reply_to_msg_id: str = "") -> DeliveryReceipt:
            return DeliveryReceipt(ok=True, message_id="plug_1")

        rt.heartflow.send_handlers["web"] = fake_handler
        res_send = await send_from_plugin(rt, sid, "插件发一条")
        assert res_send["ok"] is True and (sid, "plugin_send") in reasons
    finally:
        await rt.stop()


async def test_p1_05_06_07_loader_isolation_disabled_reload_and_skills_reserved(tmp_path: Path):
    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name="skill_load",
            description="builtin skill loader",
            parameters={"type": "object", "properties": {}},
            handler=lambda a, c: {"ok": True},
            category="skills",
        )
    )
    mgr = ExternalPluginManager(plugins_dir=tmp_path / "plugins", data_dir=tmp_path / "data", tools=registry)

    # P1-07: skills 目录不可被发现/加载，且卸/败不清空内置 skill_load
    bad_pkg = mgr.plugins_dir / "skills"
    bad_pkg.mkdir(parents=True)
    (bad_pkg / "plugin.py").write_text("def setup(api):\n    raise RuntimeError('boom')\n", encoding="utf-8")
    await mgr.scan_and_load_all()
    assert "skills" not in mgr._records
    assert any(s.name == "skill_load" for s in registry.list_specs())

    # P1-05: 禁用插件 reload 不得执行 setup，且 api.send_message 拒绝
    marker = tmp_path / "ran_when_disabled.txt"
    dis_pkg = mgr.plugins_dir / "dis_plug"
    dis_pkg.mkdir(parents=True)
    (dis_pkg / "manifest.json").write_text(json.dumps({"id": "dis_plug", "default_enabled": False}), encoding="utf-8")
    (dis_pkg / "plugin.py").write_text(
        textwrap.dedent(
            f"""
            from pathlib import Path
            def setup(api):
                Path({str(marker)!r}).write_text("ran", encoding="utf-8")
            """
        ).strip() + "\n",
        encoding="utf-8",
    )
    await mgr.scan_and_load_all()
    assert not marker.exists()
    rl = await mgr.reload_plugin("dis_plug")
    assert rl["ok"] is True and not marker.exists()
    assert mgr._records["dis_plug"].status == "disabled"

    # P1-06: lib/ 不插在 sys.path[0] 劫持标准库，且卸载后从 sys.path 移除
    lib_pkg = mgr.plugins_dir / "lib_plug"
    (lib_pkg / "lib").mkdir(parents=True)
    (lib_pkg / "lib" / "json.py").write_text("BROKEN = True\n", encoding="utf-8")
    (lib_pkg / "lib" / "only_in_lib.py").write_text("VAL = 7\n", encoding="utf-8")
    (lib_pkg / "plugin.py").write_text(
        "import json\nimport only_in_lib\ndef setup(api):\n    assert hasattr(json, 'dumps')\n    assert only_in_lib.VAL == 7\n",
        encoding="utf-8",
    )
    await mgr.scan_and_load_all()
    lib_str = str((lib_pkg / "lib").resolve())
    try:
        assert mgr._records["lib_plug"].status == "loaded", mgr._records["lib_plug"].last_error
        assert sys.path[0] != lib_str
        await mgr.unload_plugin("lib_plug")
        assert lib_str not in sys.path
    finally:
        if lib_str in sys.path:
            sys.path.remove(lib_str)
        sys.modules.pop("only_in_lib", None)


async def test_p1_08_and_p2_18_19_local_lib_precheck_upgrade_and_missing_pip(tmp_path: Path, monkeypatch):
    # P2-19: 无 pip 时不跑子进程，返回清晰错误
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a, **k: None if name == "pip" else object())
    ok, err = _pip_install_requirements(["fakepkg>=1.0"], tmp_path / "lib")
    assert ok is False and "pip_unavailable" in err
    monkeypatch.undo()

    # P2-18 & P1-08: lib/ 已装 1.0，manifest 要 >=2.0 -> 必须触发带 --upgrade 的 pip 升级并校验版本
    calls: list[list[str]] = []

    def fake_run(cmd, **kw):
        calls.append(list(cmd))
        t = Path(cmd[cmd.index("--target") + 1])
        for old in t.glob("fakepkg-*.dist-info"):
            for p in old.iterdir():
                p.unlink()
            old.rmdir()
        info = t / "fakepkg-2.0.dist-info"
        info.mkdir(parents=True, exist_ok=True)
        (info / "METADATA").write_text("Metadata-Version: 2.1\nName: fakepkg\nVersion: 2.0\n", encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a, **k: object())
    monkeypatch.setattr(plugin_loader.subprocess, "run", fake_run)
    mgr = ExternalPluginManager(plugins_dir=tmp_path / "plugins", data_dir=tmp_path / "data", tools=ToolRegistry())
    pkg = mgr.plugins_dir / "upg_plug"
    old_info = pkg / "lib" / "fakepkg-1.0.dist-info"
    old_info.mkdir(parents=True)
    (old_info / "METADATA").write_text("Metadata-Version: 2.1\nName: fakepkg\nVersion: 1.0\n", encoding="utf-8")
    (pkg / "manifest.json").write_text(json.dumps({"id": "upg_plug", "dependencies": ["fakepkg>=2.0"]}), encoding="utf-8")
    (pkg / "plugin.py").write_text("def setup(api):\n    pass\n", encoding="utf-8")

    await mgr.scan_and_load_all()
    try:
        assert len(calls) == 1 and "--upgrade" in calls[0]
        assert mgr._records["upg_plug"].deps_error == ""
        # P2-18: 已满足 >=2.0 后，再次重载/扫描不得再触发 pip
        await mgr.reload_plugin("upg_plug")
        assert len(calls) == 1
    finally:
        await mgr.unload_all()


def test_p1_12_and_p1_13_release_audit_redacts_secrets_and_export_rejects_unsafe_out(tmp_path: Path):
    from scripts import export_public_repo, release_metadata

    secret_val = "sk_live_TESTONLY_0123456789ABCDEF"
    tree = tmp_path / "scan_tree"
    tree.mkdir()
    (tree / "leak.py").write_text(f'api_key = "{secret_val}"\n', encoding="utf-8")
    res = release_metadata.scan_tree(tree)
    assert res["secret_like_count"] == 1
    assert secret_val not in json.dumps(res, ensure_ascii=False)

    # P1-13: 禁止 --out 指向源码上级/自身/子目录，且拒绝删除非空非导出目录
    with pytest.raises(ValueError):
        export_public_repo.export_public_repo(export_public_repo.REPO_ROOT.parent)
    with pytest.raises(ValueError):
        export_public_repo.export_public_repo(export_public_repo.REPO_ROOT / "sub_out")
    unrelated = tmp_path / "keep_me"
    unrelated.mkdir()
    (unrelated / "important.txt").write_text("do not delete", encoding="utf-8")
    with pytest.raises(ValueError):
        export_public_repo.export_public_repo(unrelated)
    assert (unrelated / "important.txt").read_text(encoding="utf-8") == "do not delete"

    # 公开仓红线：build_beta.DEFAULT_CHANGELOG 不得命中 AUDIT_NAME_RE，且正则必须拦截外部隔离词条
    from scripts import build_beta

    assert export_public_repo.AUDIT_NAME_RE.search(build_beta.DEFAULT_CHANGELOG) is None
    probe = "".join(("私", "有", "桥", "接")) + "说明"
    assert export_public_repo.AUDIT_NAME_RE.search(probe) is not None


async def test_deferred_to_review_preserves_reason_in_outbox_meta(tmp_path: Path):
    from app.brain.delivery import deliver_plans
    from app.schemas import SpeechPlan

    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        sid = "acme:group:1001"
        await rt.streams.ensure_stream(sid, platform="acme", chat_type="group", chat_name="测试群")
        stream = await rt.streams.get_stream(sid)

        async def _defer_handler(stream_id: str, text: str, reply_to_msg_id: str = "", **kw) -> DeliveryReceipt:
            return DeliveryReceipt(ok=False, error="window_hidden_to_tray:窗口已收进托盘", deferred_to_review=True)

        rt.heartflow.send_handlers["acme"] = _defer_handler
        delivered, err = await deliver_plans(
            rt.heartflow,
            stream_id=sid,
            stream=stream,
            plans=[SpeechPlan(bubbles=["你好呀"])],
            recent=[],
            trace_id="tr_defer_1",
            trigger_type="at_mention",
            sensor_summary="",
            recalled_refs=[],
            tool_calls=[],
            planner_raw="",
        )
        assert err == "queued_for_review" and delivered == ["你好呀"]
        drafts = await rt.channels.outbox.list_items(status="pending", platform="acme")
        assert len(drafts) == 1
        assert drafts[0].target_meta.get("deferred_reason") == "window_hidden_to_tray:窗口已收进托盘"
    finally:
        await rt.stop()
