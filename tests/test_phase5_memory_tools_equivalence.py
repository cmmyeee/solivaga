from __future__ import annotations

import inspect
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.plugins.memory_tools import register_memory_tools
from app.plugins.memory_tools.common import build_env
from app.plugins.registry import ToolContext, ToolRegistry

FIXTURE = Path(__file__).parent / "fixtures" / "phase5_memory_tools_table.json"
NAMES = ["memory_search", "memory_open", "chat_history_read", "remember", "self_note_add", "verified_fact_save", "memory_correct", "memory_archive_note", "memory_forget", "person_note_update", "persona_evolve", "self_model_edit", "context_compact"]


def _deps(**overrides):
    cfg = SimpleNamespace(
        app=SimpleNamespace(
            memory=SimpleNamespace(engine="v2", private_self_policy="abstracted", max_active_self_notes=6),
            persona=SimpleNamespace(name="SoulBot"),
        )
    )
    d = dict(
        config=cfg, vault=object(), indexer=object(), self_notes=object(), artifacts=object(),
        persons=object(), persona_store=object(), self_timeline=object(), self_model=object(),
        proposal_store=object(), compaction=object(), get_onebot=object(), firewall=object(),
        router=object(), intentions=object(), on_memory_mutated=object(),
    )
    d.update(overrides)
    return d


def _registry(**overrides):
    reg = ToolRegistry()
    register_memory_tools(reg, **_deps(**overrides))
    return reg


def _ann(a):
    if a is inspect._empty:
        return None
    return a.__name__ if isinstance(a, type) else str(a)


def test_registration_snapshot_order_and_metadata():
    outer = inspect.signature(register_memory_tools)
    assert list(outer.parameters) == [
        "registry", "config", "vault", "indexer", "self_notes", "artifacts", "persons",
        "persona_store", "self_timeline", "self_model", "proposal_store", "compaction",
        "get_onebot", "firewall", "router", "intentions", "on_memory_mutated",
    ]
    assert all(p.kind == inspect.Parameter.KEYWORD_ONLY for p in list(outer.parameters.values())[1:])
    assert [p.default is inspect._empty for p in outer.parameters.values()] == [True, True, True, True] + [False] * 13
    expected = json.loads(FIXTURE.read_text(encoding="utf-8"))
    specs = _registry().list_specs()
    assert [s.name for s in specs] == NAMES
    assert len(specs) == 13
    assert [s.name for s in specs] == [e["name"] for e in expected]
    for s, e in zip(specs, expected):
        for field in ("name", "description", "parameters", "category", "owner_private_only",
                      "deferred", "autonomy_core", "autonomy_deferred", "read_only",
                      "public_safe", "allowed_tiers"):
            got = getattr(s, field)
            want = e[field]
            if field == "allowed_tiers" and got is not None:
                got = list(got)
            assert got == want, (s.name, field)
        assert s.handler.__name__ == e["handler_name"]
        sig = inspect.signature(s.handler)
        got_sig = [[p.name, str(p.kind), p.default is not inspect._empty, _ann(p.annotation)] for p in sig.parameters.values()]
        assert got_sig == e["signature"], s.name


def test_partial_dependencies_skip_conditional_registrations():
    assert len(_registry().list_specs()) == 13
    assert len(_registry(self_notes=None, self_model=None).list_specs()) == 11
    names = [s.name for s in _registry(self_notes=None, self_model=None).list_specs()]
    assert names == [n for n in NAMES if n not in ("self_note_add", "self_model_edit")]
    assert len(_registry(self_notes=None).list_specs()) == 12


def _ctxs():
    return {
        "web": ToolContext("web:main", "web", "web", "1", "p1", True, "owner_private"),
        "private": ToolContext("qq:private:1", "qq", "private", "1", "p1", False, "trusted_dm"),
        "group": ToolContext("qq:group:1", "qq", "group", "1", "p1", False, "group_social"),
        "autonomy": ToolContext("autonomy:self", "autonomy", "autonomy", "", "p1", False, "owner_private"),
        "public": ToolContext("bilibili:comment:1:2:3", "bilibili", "public_thread", "1", "p1", False, "public_square"),
    }


def test_context_filter_truth_table_and_public_square_fail_closed():
    ctx = _ctxs()
    specs = {s.name: s for s in _registry().list_specs()}
    nn = {"web": True, "private": True, "group": False, "autonomy": True, "public": True}
    assert {k: bool(specs["self_note_add"].context_filter(c)) for k, c in ctx.items()} == nn
    assert {k: bool(specs["memory_forget"].context_filter(c)) for k, c in ctx.items()} == nn
    assert {k: bool(specs["self_model_edit"].context_filter(c)) for k, c in ctx.items()} == nn
    assert not any(specs["verified_fact_save"].context_filter(c) for c in ctx.values())
    assert not any(specs["memory_archive_note"].context_filter(c) for c in ctx.values())
    assert not any(specs["persona_evolve"].context_filter(c) for c in ctx.values())
    cc = {k: bool(specs["context_compact"].context_filter(c)) for k, c in ctx.items()}
    assert cc == {"web": True, "private": False, "group": False, "autonomy": True, "public": False}
    # Even where the predicate is true for a public thread, availability must stay fail-closed.
    reg = _registry()
    assert reg.available_for(ctx["public"]) == []
    avail = [s.name for s in reg.available_for(ctx["private"])]
    assert avail == ["memory_search", "memory_open", "chat_history_read", "remember", "self_note_add", "memory_correct", "memory_forget", "person_note_update", "self_model_edit"]
    openai = reg.openai_tools_for(ctx["private"], include_deferred=True)
    assert [x["function"]["name"] for x in openai] == avail


@pytest.mark.asyncio
async def test_notification_callback_and_legacy_one_arg_fallback():
    calls = []
    env = build_env(config=_deps()["config"], vault=object(), indexer=object(), on_memory_mutated=lambda ids: calls.append(ids))
    env._notify_memory_mutated(["m1", "m2"], stream_id="qq:group:1", reason="r")
    assert calls == [["m1", "m2"]]
    seen = []
    def cb(ids, *, stream_id="", reason=""):
        seen.append((ids, stream_id, reason))
    env2 = build_env(config=_deps()["config"], vault=object(), indexer=object(), on_memory_mutated=cb)
    env2._notify_memory_mutated(["m3"], stream_id="qq:group:1", reason="r")
    assert seen == [(["m3"], "qq:group:1", "r")]


class _CompStub:
    async def assemble_stream_context(self, sid):
        return {"meter": {"used": 1}, "diaries": [{"diary_text": "x"}]}
    async def compact_stream_if_needed(self, sid, force=False):
        return {"compacted": True, "stream_id": sid}


@pytest.mark.asyncio
async def test_direct_context_compact_archive_and_history_validation():
    reg = _registry(compaction=_CompStub())
    specs = {s.name: s for s in reg.list_specs()}
    ctx = _ctxs()["web"]
    r = await specs["context_compact"].handler({}, ctx)
    assert r == {"ok": True, "stream_id": "web:main", "meter": {"used": 1}, "diary_count": 1}
    r2 = await specs["context_compact"].handler({"action": "compact_now", "stream_id": "web:other"}, ctx)
    assert r2 == {"ok": True, "compacted": True, "stream_id": "web:other"}
    short = await specs["memory_archive_note"].handler({"fuzzy_label": "x", "detail": "y"}, ctx)
    assert short["ok"] is False and "太短" in short["error"]

    class _DB:
        async def fetchall(self, sql, params=()):
            return []
    class _Indexer:
        db = _DB()
    reg2 = _registry(indexer=_Indexer())
    hist = next(s.handler for s in reg2.list_specs() if s.name == "chat_history_read")
    hr = await hist({"stream_id": "web:main"}, ctx)
    assert hr["ok"] is False and "没有这个窗口" in hr["error"]
