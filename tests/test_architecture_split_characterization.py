from __future__ import annotations

import inspect
import io
import zipfile
from pathlib import Path
from types import SimpleNamespace

from app.plugins.loader import ExternalPluginManager
from app.plugins.registry import ToolRegistry
from app.runtime import SoulFlowRuntime


def _zip_bytes(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, text in files.items():
            zf.writestr(name, text)
    return buf.getvalue()


def test_split_boundary_facade_signatures_are_stable():
    install = inspect.signature(ExternalPluginManager.install_zip_bytes)
    assert list(install.parameters) == ["self", "raw_bytes", "filename", "overwrite"]
    assert install.parameters["filename"].kind is inspect.Parameter.KEYWORD_ONLY
    assert install.parameters["filename"].default == ""
    assert install.parameters["overwrite"].kind is inspect.Parameter.KEYWORD_ONLY
    assert install.parameters["overwrite"].default is False

    assert list(inspect.signature(SoulFlowRuntime._send_from_plugin).parameters) == [
        "self", "stream_id", "text", "reply_to_msg_id",
    ]
    media = inspect.signature(SoulFlowRuntime._send_media_from_plugin)
    assert list(media.parameters) == [
        "self", "stream_id", "media_bytes", "kind", "filename", "mime",
        "reply_to_msg_id", "summary", "tool_context",
    ]
    assert media.parameters["kind"].kind is inspect.Parameter.KEYWORD_ONLY
    assert list(inspect.signature(SoulFlowRuntime._on_incoming_event).parameters) == ["self", "ev"]
    assert list(inspect.signature(SoulFlowRuntime.register_external_channel).parameters) == ["self", "adapter"]
    assert list(inspect.signature(SoulFlowRuntime.unregister_external_channel).parameters) == ["self", "platform_id"]


async def test_runtime_send_from_plugin_success_contract():
    stream = SimpleNamespace(enabled=True, platform="web", chat_type="web")
    calls: list[tuple] = []

    class Streams:
        async def get_stream(self, stream_id):
            calls.append(("get", stream_id))
            return stream

    class Guard:
        def can_send(self, stream_id, **kwargs):
            calls.append(("gate", stream_id, kwargs))
            return SimpleNamespace(allowed=True, reason="")

        def record_sent(self, stream_id, platform):
            calls.append(("record", stream_id, platform))

    async def send(stream_id, text, reply_to):
        calls.append(("send", stream_id, text, reply_to))
        return SimpleNamespace(ok=True, message_id="m9", error="")

    class Heartflow:
        send_handlers = {"web": send}

        async def _record_self_message(self, st, text, msg_id=""):
            calls.append(("self", st, text, msg_id))

    runtime = SimpleNamespace(streams=Streams(), guard=Guard(), heartflow=Heartflow())
    out = await SoulFlowRuntime._send_from_plugin(runtime, "web:main", "hi", "m0")
    assert out == {"ok": True, "message_id": "m9", "error": ""}
    assert calls == [
        ("get", "web:main"),
        ("gate", "web:main", {"platform": "web", "chat_type": "web", "is_direct_trigger": False}),
        ("send", "web:main", "hi", "m0"),
        ("record", "web:main", "web"),
        ("self", stream, "hi", "m9"),
    ]


async def test_runtime_send_media_from_plugin_in_turn_contract():
    stream = SimpleNamespace(enabled=True, platform="qq", chat_type="group")
    calls: list[tuple] = []

    class Streams:
        async def get_stream(self, stream_id):
            return stream

    class Guard:
        def can_send_followup(self, stream_id, **kwargs):
            calls.append(("gate", stream_id, kwargs))
            return SimpleNamespace(allowed=True, reason="")

        def can_send(self, *args, **kwargs):
            raise AssertionError("in-turn media must use follow-up accounting")

        def record_followup_sent(self, stream_id, platform):
            calls.append(("followup", stream_id, platform))

        def record_sent(self, *args, **kwargs):
            raise AssertionError("in-turn media must not consume proactive quota")

    class Adapter:
        async def send_media(self, stream_id, media_bytes, **kwargs):
            calls.append(("send", stream_id, media_bytes, kwargs))
            return SimpleNamespace(ok=True, message_id="mm9", error="")

    class Channels:
        def get(self, platform):
            assert platform == "qq"
            return Adapter()

    class Heartflow:
        async def _record_self_message(self, st, placeholder, msg_id="", raw_meta=None):
            calls.append(("self", placeholder, msg_id, raw_meta))

    runtime = SimpleNamespace(
        streams=Streams(), guard=Guard(), channels=Channels(), heartflow=Heartflow(),
        add_log=lambda *args: calls.append(("log", *args)),
    )
    ctx = SimpleNamespace(
        stream_id="qq:group:1", is_owner=False, in_chat_turn=True, media_sent_in_turn=0,
    )
    out = await SoulFlowRuntime._send_media_from_plugin(
        runtime, "qq:group:1", b"payload", kind="file", filename="a b.txt",
        mime="text/plain", summary="", tool_context=ctx,
    )
    assert out == {"ok": True, "message_id": "mm9", "error": "", "delivered": True}
    assert ctx.media_sent_in_turn == 1
    assert ("followup", "qq:group:1", "qq") in calls
    self_call = next(call for call in calls if call[0] == "self")
    assert self_call[1] == "[文件:a b.txt]"
    assert self_call[2] == "mm9"
    assert self_call[3] == {"media_kind": "file", "media_filename": "a b.txt"}


async def test_runtime_on_incoming_event_order_contract():
    events: list[str] = []

    class ExternalPlugins:
        async def enrich_incoming_message(self, ev):
            events.append("enrich")
            return []

        async def emit_message(self, ev):
            events.append("emit")

    class Heartflow:
        async def on_incoming_event(self, ev):
            events.append("incoming")

    runtime = SimpleNamespace(external_plugins=ExternalPlugins(), heartflow=Heartflow())
    await SoulFlowRuntime._on_incoming_event(runtime, SimpleNamespace(is_self=False))
    assert events == ["enrich", "incoming", "emit"]
    events.clear()
    await SoulFlowRuntime._on_incoming_event(runtime, SimpleNamespace(is_self=True))
    assert events == ["incoming", "emit"]


async def test_install_zip_flat_file_contract(tmp_path: Path):
    plugins_dir = tmp_path / "plugins"
    data_dir = tmp_path / "data"
    manager = ExternalPluginManager(plugins_dir=plugins_dir, data_dir=data_dir, tools=ToolRegistry())
    result = await manager.install_zip_bytes(_zip_bytes({"flatpack.py": "VALUE = 1\n"}), filename="flatpack.zip")
    assert result == {"ok": True, "plugin_id": "flatpack", "status": "disabled", "installed": True}
    assert (plugins_dir / "flatpack.py").read_text(encoding="utf-8") == "VALUE = 1\n"
    assert manager._records["flatpack"].loaded is False
    assert manager._records["flatpack"].enabled is False


def test_architecture_split_ownership_is_explicit():
    from app import runtime_plugins
    import app.plugins.loader as plugin_loader
    from app.plugins import zip_install
    import app.runtime as runtime_module

    assert inspect.iscoroutinefunction(zip_install.install_zip_bytes)
    assert inspect.iscoroutinefunction(runtime_plugins.send_from_plugin)
    assert inspect.iscoroutinefunction(runtime_plugins.send_media_from_plugin)
    assert inspect.iscoroutinefunction(runtime_plugins.register_external_channel)

    loader_source = Path(plugin_loader.__file__).read_text(encoding="utf-8")
    assert "zipfile.ZipFile" not in loader_source
    assert "ZIP_MAX_MEMBERS" in loader_source  # backward-compatible budget alias

    runtime_source = Path(runtime_module.__file__).read_text(encoding="utf-8")
    assert "media_sent_in_turn" not in runtime_source
    assert "ExternalPluginManager" not in runtime_source
    assert "runtime_plugins.build_external_plugin_manager(self)" in runtime_source


def test_install_proactor_disconnect_filter_swallows_only_windows_pipe_resets():
    from app.desktop_entry import _install_proactor_disconnect_filter

    class _WinReset(ConnectionResetError):
        winerror = 10054

    class _WinAborted(ConnectionAbortedError):
        winerror = 10053

    class _FakeLoop:
        def __init__(self, prev=None):
            self.prev = prev
            self.handler = None
            self.default_calls = []

        def get_exception_handler(self):
            return self.prev

        def set_exception_handler(self, handler):
            self.handler = handler

        def default_exception_handler(self, context):
            self.default_calls.append(context)

    forwarded: list[dict] = []
    loop = _FakeLoop(prev=lambda _loop, context: forwarded.append(context))
    _install_proactor_disconnect_filter(loop)
    proactor_ctx = {
        "message": "Exception in callback _ProactorBasePipeTransport._call_connection_lost()",
        "handle": "<_ProactorBasePipeTransport._call_connection_lost>",
        "exception": _WinReset("peer reset"),
    }
    loop.handler(loop, proactor_ctx)
    assert forwarded == [] and loop.default_calls == []
    loop.handler(loop, {**proactor_ctx, "exception": _WinAborted("peer aborted")})
    assert forwarded == [] and loop.default_calls == []

    business_ctx = {"message": "business task failed", "handle": "<_ProactorBasePipeTransport>", "exception": RuntimeError("boom")}
    loop.handler(loop, business_ctx)
    assert forwarded == [business_ctx] and loop.default_calls == []
    non_proactor_ctx = {"message": "other socket reset", "handle": "some_other_handle", "exception": _WinReset("reset")}
    loop.handler(loop, non_proactor_ctx)
    assert forwarded == [business_ctx, non_proactor_ctx] and loop.default_calls == []

    loop_without_prev = _FakeLoop(prev=None)
    _install_proactor_disconnect_filter(loop_without_prev)
    loop_without_prev.handler(loop_without_prev, business_ctx)
    assert loop_without_prev.default_calls == [business_ctx]
