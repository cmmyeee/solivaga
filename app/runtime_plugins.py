"""Runtime bridges for external plugins, media outbound and plugin-registered channels."""
from __future__ import annotations

from typing import Any

from app.plugins.loader import ExternalPluginManager


def build_external_plugin_manager(runtime: Any) -> ExternalPluginManager:
    """Wire the plugin manager with the runtime's guarded bridge callables."""
    return ExternalPluginManager(
        plugins_dir=runtime.config.plugins_dir,
        data_dir=runtime.config.data_dir / "plugins",
        tools=runtime.tools,
        router=runtime.router,
        streams=runtime.streams,
        send_fn=runtime._send_from_plugin,
        send_media_fn=runtime._send_media_from_plugin,
        image_cache=runtime.image_cache,
        firewall=runtime.firewall,
        on_log=runtime.add_log,
        register_channel_fn=runtime.register_external_channel,
        unregister_channel_fn=runtime.unregister_external_channel,
        emit_event_fn=runtime._on_incoming_event,
    )


async def register_external_channel(runtime: Any, adapter: Any) -> None:
    pid = str(getattr(adapter, "platform_id", "") or "").strip().lower()
    if pid in ("web", "qq", "bilibili"):
        raise ValueError(f"不能覆盖内置核心通道: {pid}")
    if runtime.channels.get(pid) is not None:
        raise ValueError(f"通道 {pid} 已被注册")
    runtime.channels.register(adapter)
    runtime.heartflow.send_handlers[pid] = adapter.send_message
    if getattr(getattr(adapter, "capabilities", None), "supports_meme", False):
        runtime.heartflow.meme_handlers[pid] = adapter.send_meme
    try:
        await adapter.start()
    except Exception:
        runtime.channels.unregister(pid)
        runtime.heartflow.send_handlers.pop(pid, None)
        runtime.heartflow.meme_handlers.pop(pid, None)
        raise


async def unregister_external_channel(runtime: Any, platform_id: str) -> None:
    pid = str(platform_id or "").strip().lower()
    adapter = runtime.channels.unregister(pid)
    runtime.heartflow.send_handlers.pop(pid, None)
    runtime.heartflow.meme_handlers.pop(pid, None)
    if adapter is not None:
        try:
            await adapter.stop()
        except Exception as exc:
            runtime.add_log("warn", "channels", f"停止外部插件通道 {pid} 异常: {exc}")


async def send_from_plugin(runtime: Any, stream_id: str, text: str, reply_to_msg_id: str = "") -> dict[str, Any]:
    st = await runtime.streams.get_stream(stream_id)
    if not st or not st.enabled:
        return {"ok": False, "error": "目标窗口不存在或未启用"}
    handler = runtime.heartflow.send_handlers.get(st.platform)
    if handler is None:
        return {"ok": False, "error": f"平台 {st.platform} 无发送处理器"}
    g = runtime.guard.can_send(stream_id, platform=st.platform, chat_type=st.chat_type, is_direct_trigger=False)
    if not g.allowed:
        return {"ok": False, "error": f"受风控/静音策略拦截: {g.reason}"}
    receipt = await handler(stream_id, text, reply_to_msg_id or "")
    if receipt.ok:
        runtime.guard.record_sent(stream_id, st.platform)
        await runtime.heartflow._record_self_message(st, text, msg_id=receipt.message_id or "")
        hot = getattr(getattr(runtime, "heartflow", None), "hot_sessions", None)
        if hot is not None and hasattr(hot, "invalidate"):
            try:
                hot.invalidate(stream_id, reason="plugin_send")
            except Exception:
                pass
    out: dict[str, Any] = {"ok": receipt.ok, "message_id": receipt.message_id, "error": receipt.error}
    if getattr(receipt, "deferred_to_review", False):
        out["deferred_to_review"] = True
    return out


async def send_media_from_plugin(
    runtime: Any,
    stream_id: str,
    media_bytes: bytes,
    *,
    kind: str = "image",
    filename: str = "",
    mime: str = "",
    reply_to_msg_id: str = "",
    summary: str = "",
    tool_context: Any = None,
) -> dict[str, Any]:
    """Plugin media bridge with turn-aware delivery-guard accounting."""
    st = await runtime.streams.get_stream(stream_id)
    if not st or not st.enabled:
        return {"ok": False, "error": "目标窗口不存在或未启用"}
    adapter = runtime.channels.get(st.platform)
    handler = getattr(adapter, "send_media", None)
    if not callable(handler):
        return {"ok": False, "error": f"平台 {st.platform} 无媒体发送处理器"}
    ctx_stream = str(getattr(tool_context, "stream_id", "") or "")
    ctx_is_owner = bool(getattr(tool_context, "is_owner", False)) if tool_context is not None else False
    in_turn = bool(
        tool_context is not None
        and getattr(tool_context, "in_chat_turn", False)
        and ctx_stream == str(stream_id)
    )
    if in_turn:
        gate = runtime.guard.can_send_followup(
            stream_id,
            platform=st.platform,
            chat_type=st.chat_type,
            is_owner=ctx_is_owner,
        )
    else:
        gate = runtime.guard.can_send(
            stream_id,
            platform=st.platform,
            chat_type=st.chat_type,
            is_direct_trigger=False,
            is_owner=ctx_is_owner,
        )
    if not gate.allowed:
        return {"ok": False, "error": f"受风控/静音策略拦截: {gate.reason}"}
    receipt = await handler(
        stream_id,
        media_bytes,
        kind=kind,
        filename=filename,
        mime=mime,
        reply_to_msg_id=reply_to_msg_id,
        summary=summary,
    )
    if not receipt.ok:
        return {"ok": False, "message_id": receipt.message_id, "error": receipt.error}
    if in_turn:
        runtime.guard.record_followup_sent(stream_id, st.platform)
        tool_context.media_sent_in_turn = int(getattr(tool_context, "media_sent_in_turn", 0) or 0) + 1
    else:
        runtime.guard.record_sent(stream_id, st.platform)

    raw_name = str(filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    safe_name = " ".join(part for part in raw_name.split() if part)
    safe_name = "".join(ch if ch.isprintable() and ch not in "[]" else "_" for ch in safe_name)[:80]
    safe_kind = str(kind or "image").lower()
    if safe_kind == "image":
        placeholder = "[图片]"
    elif safe_kind == "file":
        placeholder = f"[文件:{safe_name or '附件'}]"
    else:
        label = " ".join(str(summary or "").split()).replace("[", "［").replace("]", "］")[:40]
        fallback = "语音" if safe_kind == "voice" else "视频"
        placeholder = f"[{fallback}:{label or fallback}]"
    try:
        await runtime.heartflow._record_self_message(
            st,
            placeholder,
            msg_id=receipt.message_id or "",
            raw_meta={"media_kind": safe_kind, "media_filename": safe_name},
        )
    except Exception as exc:
        runtime.add_log("warn", "plugins", f"媒体已发出但 SELF 占位落库失败：{type(exc).__name__}")
    return {"ok": True, "message_id": receipt.message_id, "error": "", "delivered": True}


async def on_incoming_event(runtime: Any, ev: Any) -> None:
    if not getattr(ev, "is_self", False):
        await runtime.external_plugins.enrich_incoming_message(ev)
    await runtime.heartflow.on_incoming_event(ev)
    await runtime.external_plugins.emit_message(ev)
