from __future__ import annotations

from app.plugins.registry import ToolContext
from app.runtime import SoulFlowRuntime


def _ctx(
    chat_type: str = "group",
    *,
    is_owner: bool = False,
    stream_id: str | None = None,
    person_id: str = "p_stranger",
    platform: str = "qq",
) -> ToolContext:
    sid = stream_id
    if sid is None:
        sid = "qq:group:10001" if chat_type == "group" else "qq:private:10002"
    return ToolContext(
        stream_id=sid,
        platform=platform,
        chat_type=chat_type,
        sender_uid="10001",
        person_id=person_id,
        is_owner=is_owner,
    )


async def test_private_self_policy_isolated_blocks_private_and_stranger(tmp_path):
    """isolated：私域/非主人窗口一律不写全局自我层（否则会注入所有群聊前缀）。"""
    rt = SoulFlowRuntime(tmp_path)
    rt.config.app.memory.private_self_policy = "isolated"
    await rt.start()
    try:
        private_res = await rt.tools.execute(
            "remember",
            {"pool": "self_note", "content": "以后遇到挑事先缓一缓再回", "trigger": "有人挑事", "reason": "自检后觉得要改"},
            _ctx(chat_type="private", is_owner=True),
        )
        assert private_res["ok"] is False
        assert "隔离" in str(private_res.get("error") or "")

        stranger_res = await rt.tools.execute(
            "remember",
            {"pool": "self_note", "content": "群友不喜欢长篇大论", "trigger": "被嫌话多", "reason": "自检后觉得要改"},
            _ctx(),
        )
        assert stranger_res["ok"] is False

        # episode 不受这条门禁影响：这里发生的事仍然可以记
        ep = await rt.tools.execute(
            "remember",
            {"pool": "episode", "content": "群里约了周末一起看电影", "trigger": "约定", "reason": "这里发生的事"},
            _ctx(),
        )
        assert ep["ok"] is True
        assert (await rt.self_notes.list_active(limit=10)) == []
    finally:
        await rt.stop()


async def test_private_self_policy_abstracted_rejects_quote_keeps_abstract(tmp_path):
    """abstracted：私域素材可以进自我层，但不许带原话/人名，只留第一人称的"我变了什么"。"""
    rt = SoulFlowRuntime(tmp_path)
    rt.config.app.memory.private_self_policy = "abstracted"
    await rt.start()
    try:
        quoted = await rt.tools.execute(
            "remember",
            {"pool": "self_note", "content": "他说「我最近被裁了」，我挺难受的", "trigger": "私聊倾诉", "reason": "我因此变了"},
            _ctx(chat_type="private", is_owner=True),
        )
        assert quoted["ok"] is False
        assert "quoted_speech" in str(quoted.get("error") or "")

        abstract = await rt.tools.execute(
            "remember",
            {"pool": "self_note", "content": "我更在意别人在难处时被敷衍的那种感觉", "trigger": "私聊里聊到难处", "reason": "我因此变了"},
            _ctx(chat_type="private", is_owner=True),
        )
        assert abstract["ok"] is True
        notes = await rt.self_notes.list_active(limit=10)
        assert any("敷衍" in str(n.get("narrative") or "") for n in notes)
        assert any(":private:" in str(n.get("origin_scope") or "") for n in notes)
    finally:
        await rt.stop()


async def test_private_self_policy_abstracted_allows_owner_web_but_not_group(tmp_path):
    """统一策略下只有主人私密入口/自主复盘可写自我层，群内主人也不例外。"""
    rt = SoulFlowRuntime(tmp_path)
    rt.config.app.memory.private_self_policy = "abstracted"
    await rt.start()
    try:
        owner_group = await rt.tools.execute(
            "remember",
            {"pool": "self_note", "content": "这轮我意识到解释原理时要先说结论", "trigger": "主人当面纠正", "reason": "我因此变了"},
            _ctx(is_owner=True),
        )
        assert owner_group["ok"] is False

        web_res = await rt.tools.execute(
            "remember",
            {"pool": "self_note", "content": "控制台直聊里我更敢直接说自己不确定", "trigger": "主人问了三次", "reason": "我因此变了"},
            _ctx(chat_type="web", platform="web", stream_id="web:main"),
        )
        assert web_res["ok"] is True
    finally:
        await rt.stop()


async def test_self_model_edit_private_scope_goes_through_filter(tmp_path):
    """私聊里的自我信念（关闭 PR 门禁测试直写模式）：带引文/具名的被结构化过滤掉，抽象的第一人称结论才落 SELF.md。"""
    rt = SoulFlowRuntime(tmp_path)
    rt.config.app.memory.private_self_policy = "abstracted"
    rt.config.app.growth.proposal_review_required = False
    await rt.start()
    try:
        blocked = await rt.tools.execute(
            "self_model_edit",
            {"action": "add", "section": "identity", "statement": "我记住「别说死话」这件事"},
            _ctx(chat_type="private", is_owner=True),
        )
        assert blocked["ok"] is False

        kept = await rt.tools.execute(
            "self_model_edit",
            {"action": "add", "section": "identity", "statement": "我更愿意先听完再开口"},
            _ctx(chat_type="private", is_owner=True),
        )
        assert kept["ok"] is True
        st = rt.self_model.state_dict()
        assert any("先听完" in str(b.get("statement") or "") for b in st.get("beliefs") or [])
    finally:
        await rt.stop()


async def test_personality_facts_respect_visibility_domain(tmp_path):
    """私聊里提炼的性格事实只挂在 private:<peer>，不该出现在群里的人物块。"""
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        rec = await rt.persons.upsert_seen(
            "qq", "10002", "阿测", stream_tag="qq:private:10002"
        )
        pid = rec.person_id
        await rt.persons.upsert_fact(
            person_id=pid,
            category="personality",
            slot_key="trait",
            content="遇到压力会先自嘲",
            visibility="private:10002",
            source_stream="qq:private:10002",
            confidence=0.9,
        )
        in_group = await rt.persons.read_personality_facts(
            pid, limit=2, chat_type="group", stream_id="qq:group:10001", strict_group=True, unified=False
        )
        assert not any("自嘲" in x for x in in_group)
        in_private = await rt.persons.read_personality_facts(
            pid, limit=2, chat_type="private", stream_id="qq:private:10002", peer_pid="10002"
        )
        assert any("自嘲" in x for x in in_private)
    finally:
        await rt.stop()

async def test_self_note_add_and_milestone_share_the_privacy_gate(tmp_path):
    """self_note_add / milestone 这两条旁路必须和 remember 用同一套门（以前它们完全绕过档位）。"""
    rt = SoulFlowRuntime(tmp_path)
    rt.config.app.memory.private_self_policy = "abstracted"
    await rt.start()
    try:
        quoted = await rt.tools.execute(
            "self_note_add",
            {"action": "add", "narrative": "他说「我最近很难过」", "trigger": "私聊倾诉"},
            _ctx(chat_type="private", is_owner=True),
        )
        assert quoted["ok"] is False

        abstract = await rt.tools.execute(
            "self_note_add",
            {"action": "add", "narrative": "我更愿意先听完再回", "trigger": "私聊里聊到难处"},
            _ctx(chat_type="private", is_owner=True),
        )
        assert abstract["ok"] is True
        notes = await rt.self_notes.list_active(limit=10)
        assert any(":private:" in str(n.get("origin_scope") or "") for n in notes)

        milestone = await rt.tools.execute(
            "self_model_edit",
            {"action": "milestone", "statement": "他说「别慌」，我记住了"},
            _ctx(chat_type="private", is_owner=True),
        )
        assert milestone["ok"] is False
    finally:
        await rt.stop()


async def test_isolated_policy_also_blocks_private_self_knowledge_sediment(tmp_path):
    """isolated 下睡眠整合不再从私聊素材沉淀自我认知（以前只是工具层被拦，后台照写）。"""
    from app.runtime import SoulFlowRuntime as _RT

    rt = _RT(tmp_path)
    rt.config.app.memory.private_self_policy = "isolated"
    await rt.start()
    try:
        res = await rt.heartflow.reflection._apply_private_self_knowledge()
        assert res["decision"] == "skipped_policy_isolated"
        assert res["kept"] == 0
    finally:
        await rt.stop()
