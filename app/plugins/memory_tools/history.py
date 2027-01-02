from __future__ import annotations

import json
import posixpath
import re
import time
import uuid
from datetime import datetime
from typing import Any
from app.config import ConfigManager
from app.db.sqlite import to_search_tokens
from app.memory.indexer import MAX_MEMORY_SUMMARY_CHARS, MemoryIndexer, clip_memory_summary
from app.brain.self_model import sanitize_private_self_text
from app.memory.vault import MemoryVault, VaultSecurityError
from app.policy import can_read_cross_stream_history, policy_for, privacy_mode_from_config, resolve_surface
from app.plugins.registry import ToolContext, ToolRegistry, ToolSpec
from .common import build_env

def build_history_handlers(env):
    config = env.config
    vault = env.vault
    indexer = env.indexer
    self_notes = env.self_notes
    artifacts = env.artifacts
    persons = env.persons
    persona_store = env.persona_store
    self_timeline = env.self_timeline
    self_model = env.self_model
    proposal_store = env.proposal_store
    compaction = env.compaction
    get_onebot = env.get_onebot
    firewall = env.firewall
    router = env.router
    intentions = env.intentions
    on_memory_mutated = env.on_memory_mutated
    _notify_memory_mutated = env._notify_memory_mutated
    _private_self_policy = env._private_self_policy
    _known_person_names = env._known_person_names
    _bot_self_name = env._bot_self_name
    _private_self_write_check = env._private_self_write_check
    _write_knowledge_memory = env._write_knowledge_memory
    _memory_visible_here = env._memory_visible_here
    _try_write_knowledge_memory = env._try_write_knowledge_memory

    def _parse_time_hint_ms(raw: Any) -> int | None:
        txt = str(raw or "").strip()
        if not txt:
            return None
        now_dt = datetime.now()
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%m-%d %H:%M", "%H:%M:%S", "%H:%M"):
            try:
                parsed = datetime.strptime(txt, fmt)
                if fmt in ("%H:%M:%S", "%H:%M"):
                    dt = now_dt.replace(hour=parsed.hour, minute=parsed.minute, second=parsed.second, microsecond=0)
                    if dt > now_dt:
                        from datetime import timedelta

                        dt -= timedelta(days=1)
                elif fmt == "%m-%d %H:%M":
                    dt = parsed.replace(year=now_dt.year)
                else:
                    dt = parsed
                return int(dt.timestamp() * 1000)
            except ValueError:
                continue
        return None

    async def _resolve_target_stream(
        explicit: str, hint: str, ctx: ToolContext
    ) -> tuple[dict[str, Any] | None, str]:
        """Resolve the window the model asked for (by id, or fuzzily by group/friend name)."""
        rows = await indexer.db.fetchall(
            "SELECT stream_id, platform, chat_type, chat_name, enabled FROM chat_streams ORDER BY last_msg_at DESC, stream_id ASC"
        )

        privacy_mode = privacy_mode_from_config(config)

        def _options(pool: list[dict[str, Any]]) -> str:
            visible = [
                r
                for r in pool
                if can_read_cross_stream_history(
                    ctx,
                    str(r.get("stream_id") or ""),
                    str(r.get("chat_type") or ""),
                    privacy_mode=privacy_mode,
                )
            ]
            return "、".join(f"{r['stream_id']}({r.get('chat_name') or '未命名'})" for r in visible[:8]) or "（仅当前窗口可用）"

        if explicit:
            if explicit == "autonomy:self":
                return {
                    "stream_id": "autonomy:self",
                    "platform": "autonomy",
                    "chat_type": "autonomy",
                    "chat_name": "独处足迹",
                    "enabled": 1,
                }, ""
            for r in rows:
                if str(r["stream_id"]) == explicit:
                    return r, ""
            # 允许只给群号/QQ号这类裸 id：qq:group:123 -> 123
            for r in rows:
                if str(r["stream_id"]).endswith(f":{explicit}"):
                    return r, ""
            return None, f"没有这个窗口：{explicit}。可用窗口：{_options(rows)}"
        if hint:
            low = hint.strip().lower()
            if any(k in low for k in ("独处", "冲浪", "自主", "足迹", "autonomy:self")):
                return {
                    "stream_id": "autonomy:self",
                    "platform": "autonomy",
                    "chat_type": "autonomy",
                    "chat_name": "独处足迹",
                    "enabled": 1,
                }, ""
            hits = [
                r
                for r in rows
                if low and (low in str(r.get("chat_name") or "").lower() or low in str(r["stream_id"]).lower())
            ]
            exact = [r for r in hits if str(r.get("chat_name") or "").lower() == low]
            if len(exact) == 1:
                return exact[0], ""
            if len(hits) == 1:
                return hits[0], ""
            if not hits:
                return None, f"没找到叫「{hint}」的窗口。可用窗口：{_options(rows)}"
            return None, f"「{hint}」命中多个窗口，请改用 stream_id 指定：{_options(hits)}"
        for r in rows:
            if str(r["stream_id"]) == ctx.stream_id:
                return r, ""
        return {"stream_id": ctx.stream_id, "platform": ctx.platform, "chat_type": ctx.chat_type, "chat_name": ""}, ""

    async def handle_chat_history_read(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        privacy_mode = privacy_mode_from_config(config)
        explicit_stream = str(args.get("stream_id") or "").strip()
        stream_hint = str(args.get("stream_hint") or "").strip()
        target_row, resolve_err = await _resolve_target_stream(explicit_stream, stream_hint, ctx)
        if resolve_err or target_row is None:
            return {"ok": False, "error": resolve_err or "窗口解析失败"}
        target_stream = str(target_row["stream_id"])
        target_name = str(target_row.get("chat_name") or "") or target_stream
        surface = resolve_surface(ctx)
        if target_stream == "autonomy:self":
            if surface == "public_square":
                return {"ok": False, "error": "隐私隔离：公开评论区不允许读取独处足迹。"}
            if privacy_mode == "strict" and surface not in ("owner_private", "autonomy_solo", "autonomy_evolve"):
                return {"ok": False, "error": "隐私隔离：严格隔离模式下不允许读取独处足迹。"}

        def _resolve_short_msg_id(raw_id: str) -> str:
            """Resolve current-window #N / N shorthand via ctx.msg_index_map; never cross-window."""
            rid = str(raw_id or "").strip()
            if not rid:
                return rid
            if target_stream != ctx.stream_id:
                return rid
            num = rid[1:] if rid.startswith("#") else rid
            if not num.isdigit():
                return rid
            try:
                mapped = (getattr(ctx, "msg_index_map", None) or {}).get(int(num))
            except (TypeError, ValueError):
                mapped = None
            return str(mapped) if mapped else rid
        if target_stream != ctx.stream_id and target_stream != "autonomy:self":
            if not can_read_cross_stream_history(
                ctx,
                target_stream,
                str(target_row.get("chat_type") or ""),
                privacy_mode=privacy_mode,
            ):
                return {
                    "ok": False,
                    "error": f"隐私隔离：「{target_name}」不在当前场景可读取的窗口范围内。",
                }
        is_privileged = bool(policy_for(ctx).can_use_owner_tools)

        def _tag(res: dict[str, Any]) -> dict[str, Any]:
            if target_stream != ctx.stream_id and res.get("ok"):
                res["stream_label"] = target_name
                res["cross_window"] = True
                note = f"（跨窗：{target_name}，勿搬原话）"
                res["hint"] = f"{str(res.get('hint') or '').strip()} {note}".strip()
            return res

        async def _fetch_from_protocol(mid_raw: str) -> dict[str, Any] | None:
            """引用指向本地没存过的消息时，向协议端 get_msg 补拉一次并落库。

            以前这种消息会静默丢失（例如图下载失败、无解析文本），之后所有引用它的
            消息都只能靠猜，模型还会把猜出来的行当确证——所以这里先尽力把它捞回来。
            """
            if get_onebot is None or not target_stream.startswith("qq:"):
                return None
            try:
                bot = get_onebot()
            except Exception:
                return None
            if bot is None or not getattr(bot, "online", False):
                return None
            if hasattr(bot, "extract_onebot_wire_id"):
                wire_num = bot.extract_onebot_wire_id(mid_raw)
            else:
                wire_num = mid_raw[3:] if mid_raw.startswith("ob_") else mid_raw
                if not wire_num.isdigit():
                    wire_num = None
            if not wire_num or not wire_num.isdigit():
                return None
            try:
                res = await bot.request("get_msg", {"message_id": int(wire_num)})
            except Exception:
                return None
            if not isinstance(res, dict) or not res:
                return None
            # Fail closed on cross-stream/private-DM message_id probing via OneBot get_msg.
            parts_ts = target_stream.split(":")
            expected_kind = parts_ts[1] if len(parts_ts) >= 3 else ""
            expected_id = parts_ts[2] if len(parts_ts) >= 3 else ""
            msg_type = str(res.get("message_type") or "").strip().lower()
            ret_gid = str(res.get("group_id") or "").strip()
            ret_uid = str(res.get("user_id") or "").strip()
            if expected_kind == "group":
                if not expected_id or (msg_type and msg_type != "group") or ret_gid != expected_id:
                    return None
            elif expected_kind == "private":
                if not expected_id or (msg_type and msg_type != "private") or ret_uid != expected_id:
                    return None
            else:
                return None
            from app.adapters.qq_onebot.media import summarize_segment_list
            from app.guard.content_firewall import ContentFirewall

            segments = res.get("message")
            if segments is None:
                segments = res.get("raw_message") or ""
            try:
                text = summarize_segment_list(segments, firewall or ContentFirewall(config), max_len=400)
            except Exception:
                text = str(segments)[:400] if isinstance(segments, str) else ""
            text = str(text or "").strip()
            if not text:
                return None
            sender = res.get("sender") if isinstance(res.get("sender"), dict) else {}
            uid = str(sender.get("user_id") or res.get("user_id") or "")
            name = str(sender.get("card") or sender.get("nickname") or uid or "网友")[:24]
            self_uid = str(getattr(config.app.onebot, "account_id", "") or "")
            norm_store_id = mid_raw if mid_raw.startswith("ob_") else f"ob_{wire_num}"
            row = {
                "msg_id": norm_store_id,
                "stream_id": target_stream,
                "sender_name": name,
                "person_id": "",
                "is_self": 1 if (self_uid and uid == self_uid) else 0,
                "content_text": text,
                "created_at": int(res.get("time") or 0) * 1000 or int(time.time() * 1000),
            }
            if uid:
                try:
                    prow = await indexer.db.fetchone(
                        "SELECT person_id FROM persons WHERE platform = 'qq' AND platform_uid = ?", (uid,)
                    )
                    row["person_id"] = str((prow or {}).get("person_id") or "")
                except Exception:
                    row["person_id"] = ""
            try:
                # consolidated=1：这是补回来的历史，不该再进热记忆批次。
                # batch_id='proto'：协议端给的历史消息 time 是"查询时刻"而不是原始发送时间
                # （已实测：get_msg 和 get_group_msg_history 都会把 time 写成当前时间），
                # 所以这一行必须自带"时间不可信"的标记，提示词里会说明，别让它冒充刚刚。
                try:
                    seq_val = int(res.get("message_seq") or 0)
                except Exception:
                    seq_val = 0
                await indexer.db.execute(
                    "INSERT OR IGNORE INTO raw_messages "
                    "(msg_id, stream_id, person_id, sender_name, is_self, is_at_bot, content_text, raw_meta_json, consolidated, created_at, message_seq, batch_id) "
                    "VALUES (?, ?, ?, ?, ?, 0, ?, ?, 1, ?, ?, 'proto')",
                    (
                        row["msg_id"],
                        target_stream,
                        row["person_id"] or "UNKNOWN",
                        name,
                        row["is_self"],
                        text,
                        json.dumps(res, ensure_ascii=False)[:20000],
                        row["created_at"],
                        seq_val,
                    ),
                )
            except Exception:
                pass
            return row

        async def _resolve_msg_row(
            mid: str, *, allow_quoting_fallback: bool = False
        ) -> tuple[dict[str, Any] | None, str]:
            """返回 (行, 命中方式)。'local' 之外的方式都是猜的，调用方必须如实标注。"""
            row = await indexer.db.fetchone(
                "SELECT msg_id, stream_id, sender_name, person_id, is_self, content_text, created_at FROM raw_messages WHERE stream_id = ? AND msg_id = ?",
                (target_stream, mid),
            )
            if not row and is_privileged and not explicit_stream and not stream_hint:
                row = await indexer.db.fetchone(
                    "SELECT msg_id, stream_id, sender_name, person_id, is_self, content_text, created_at FROM raw_messages WHERE msg_id = ?",
                    (mid,),
                )
            if row:
                return row, "local"
            raw_num = mid[3:] if mid.startswith("ob_") else mid
            recovered = await _fetch_from_protocol(mid)
            if recovered is not None:
                return recovered, "protocol"
            seq_cand = 0
            quoting_row: dict[str, Any] | None = None
            quoted_text_hint = ""
            quoted_sender_hint = ""
            recent_meta_rows = await indexer.db.fetchall(
                "SELECT msg_id, stream_id, sender_name, person_id, is_self, content_text, created_at, raw_meta_json "
                "FROM raw_messages WHERE stream_id = ? AND raw_meta_json LIKE ? ORDER BY created_at DESC LIMIT 8",
                (target_stream, f'%{raw_num}%'),
            )
            for rmr in recent_meta_rows:
                try:
                    rm_obj = json.loads(rmr.get("raw_meta_json") or "{}")
                except Exception:
                    rm_obj = {}
                for seg in rm_obj.get("message") or []:
                    if isinstance(seg, dict) and seg.get("type") == "reply":
                        sdata = seg.get("data") or {}
                        if str(sdata.get("id") or "") == raw_num:
                            if quoting_row is None:
                                quoting_row = rmr
                                quoted_text_hint = str(sdata.get("text") or "").strip()
                                quoted_sender_hint = str(sdata.get("name") or "").strip()
                            if str(sdata.get("seq") or "").isdigit():
                                seq_cand = int(sdata["seq"])
                                break
                if seq_cand:
                    break
            if seq_cand > 0:
                matched = await indexer.db.fetchone(
                    "SELECT msg_id, stream_id, sender_name, person_id, is_self, content_text, created_at "
                    "FROM raw_messages WHERE stream_id = ? AND CAST(json_extract(raw_meta_json, '$.message_seq') AS INTEGER) = ?",
                    (target_stream, seq_cand),
                )
                if matched:
                    return matched, "seq"
            # Some OneBot implementations carry a synthetic group-reply ID with seq=None.
            # Match by quoted text snippet prior to the quoting message, or fall back to the quoting row itself.
            if allow_quoting_fallback and quoting_row is not None:
                q_ts = int(quoting_row["created_at"])
                snippet = re.sub(r"\s+", " ", quoted_text_hint).strip()[:28]
                if len(snippet) >= 4 and not snippet.startswith("@"):
                    cand = await indexer.db.fetchone(
                        "SELECT msg_id, stream_id, sender_name, person_id, is_self, content_text, created_at "
                        "FROM raw_messages WHERE stream_id = ? AND created_at <= ? AND msg_id != ? AND content_text LIKE ? "
                        "ORDER BY created_at DESC LIMIT 1",
                        (target_stream, q_ts, quoting_row["msg_id"], f"%{snippet}%"),
                    )
                    if cand:
                        return cand, "quoted_text"
                if quoted_sender_hint:
                    cand_sender = await indexer.db.fetchone(
                        "SELECT msg_id, stream_id, sender_name, person_id, is_self, content_text, created_at "
                        "FROM raw_messages WHERE stream_id = ? AND created_at < ? AND sender_name = ? "
                        "ORDER BY created_at DESC LIMIT 1",
                        (target_stream, q_ts, quoted_sender_hint),
                    )
                    if cand_sender:
                        return cand_sender, "sender_guess"
                return quoting_row, "quoting_row"
            return None, "missing"

        _GUESSED = {"quoted_text", "sender_guess", "quoting_row"}

        def _mark_guess(res: dict[str, Any], requested: str, how: str, *, anchor: bool) -> dict[str, Any]:
            res["requested_msg_id"] = requested
            res["resolved_by"] = how
            res["anchor_guess"] = True
            what = "锚点" if anchor else "这条消息"
            res["hint"] = (
                f"{str(res.get('hint') or '').strip()} "
                f"⚠️ 你给的 {requested} 本地没有原始记录，{what}是按引用里的发送人/片段猜出来的，"
                f"未必是你要的那条（实际命中 {res.get('msg_id') or res.get('anchor_msg_id')}），别当成确证。"
            ).strip()
            return res

        msg_id = _resolve_short_msg_id(str(args.get("msg_id") or "").strip())
        if msg_id:
            row, how = await _resolve_msg_row(msg_id, allow_quoting_fallback=True)
            if not row:
                return {"ok": False, "error": f"当前会话中未找到消息 {msg_id}"}
            full_txt = str(row.get("content_text") or "")
            if full_txt.startswith("[已撤回]"):
                full_txt = "[已撤回]"
            offset = max(0, int(args.get("offset") or 0))
            max_chars = max(200, min(4000, int(args.get("max_chars") or 2400)))
            chunk = full_txt[offset : offset + max_chars]
            has_more = (offset + len(chunk)) < len(full_txt)
            res = _tag({
                "ok": True,
                "mode": "single_message",
                "msg_id": row["msg_id"],
                "stream_id": str(row.get("stream_id") or target_stream),
                "sender": "我" if row["is_self"] else (row.get("sender_name") or row.get("person_id") or "网友"),
                "time": datetime.fromtimestamp(int(row["created_at"]) / 1000).strftime("%m-%d %H:%M"),
                "offset": offset,
                "total_chars": len(full_txt),
                "has_more": has_more,
                "next_offset": (offset + max_chars) if has_more else None,
                "content": chunk,
            })
            if how in _GUESSED:
                res = _mark_guess(res, msg_id, how, anchor=False)
            elif how == "protocol":
                res["resolved_by"] = "protocol_get_msg"
                res["note"] = "本地原本没有这条，已通过协议端补拉并落库。"
            return res

        per_msg_cap = max(200, min(1200, int(args.get("max_chars") or 500)))

        def _format_rows(raw_rows: list[dict[str, Any]], *, keep_from_head: bool = False) -> list[dict[str, Any]]:
            seq_rows = raw_rows if keep_from_head else list(reversed(raw_rows))
            items: list[dict[str, Any]] = []
            char_total = 0
            for r in seq_rows:
                txt = str(r.get("content_text") or "")
                if txt.startswith("[已撤回]"):
                    txt = "[已撤回]"
                clipped = txt[:per_msg_cap] + ("...(用 msg_id 分段看全文)" if len(txt) > per_msg_cap else "")
                who = "我" if r["is_self"] else str(r.get("sender_name") or r.get("person_id") or "网友")[:24]
                t_txt = datetime.fromtimestamp(int(r["created_at"]) / 1000).strftime("%m-%d %H:%M")
                cost = len(clipped) + len(who) + 24
                if items and char_total + cost > 3600:
                    break
                char_total += cost
                items.append(
                    {
                        "msg_id": r["msg_id"],
                        "time": t_txt,
                        "from": who,
                        "text": clipped,
                    }
                )
            if not keep_from_head:
                items.reverse()
            return items

        around_msg_id = _resolve_short_msg_id(str(args.get("around_msg_id") or "").strip())
        if around_msg_id:
            anchor, how = await _resolve_msg_row(around_msg_id, allow_quoting_fallback=True)
            if not anchor:
                return {"ok": False, "error": f"未找到锚点消息 {around_msg_id}"}
            a_stream = str(anchor.get("stream_id") or target_stream)
            if a_stream != target_stream and not is_privileged:
                return {"ok": False, "error": "隐私隔离：不允许跨会话调取前后文。"}
            a_ts = int(anchor["created_at"])
            ctx_n = max(1, min(15, int(args.get("context_count") or 6)))
            before_rows = await indexer.db.fetchall(
                "SELECT msg_id, stream_id, sender_name, person_id, is_self, content_text, created_at FROM raw_messages WHERE stream_id = ? AND created_at < ? ORDER BY created_at DESC, message_seq DESC, rowid DESC LIMIT ?",
                (a_stream, a_ts, ctx_n),
            )
            after_rows = await indexer.db.fetchall(
                "SELECT msg_id, stream_id, sender_name, person_id, is_self, content_text, created_at FROM raw_messages WHERE stream_id = ? AND created_at >= ? ORDER BY created_at ASC, message_seq ASC, rowid ASC LIMIT ?",
                (a_stream, a_ts, ctx_n + 1),
            )
            before_rows.reverse()
            items = _format_rows(before_rows + after_rows, keep_from_head=True)
            res = _tag({
                "ok": True,
                "mode": "around",
                "stream_id": a_stream,
                "anchor_msg_id": str(anchor.get("msg_id") or around_msg_id),
                "count": len(items),
                "oldest_msg_id": items[0]["msg_id"] if items else None,
                "messages": items,
                "hint": "传 oldest_msg_id 可继续往前翻。",
            })
            if how in _GUESSED:
                res = _mark_guess(res, around_msg_id, how, anchor=True)
            elif how == "protocol":
                res["resolved_by"] = "protocol_get_msg"
                res["note"] = "本地原本没有这条锚点，已通过协议端补拉并落库。"
            return res

        before_msg_id = _resolve_short_msg_id(str(args.get("before_msg_id") or "").strip())
        query = str(args.get("query") or args.get("keyword") or "").strip()
        sender_filter = str(args.get("sender") or "").strip()
        limit = max(1, min(30, int(args.get("limit") or 16)))

        before_ts: int | None = None
        onebot_before_seq: str | None = None
        anchor_row: dict[str, Any] | None = None
        if before_msg_id:
            if before_msg_id.startswith("seq:"):
                onebot_before_seq = before_msg_id[4:].strip()
            else:
                anchor_row, _anchor_how = await _resolve_msg_row(before_msg_id, allow_quoting_fallback=True)
                if not anchor_row:
                    return {"ok": False, "error": f"未找到游标消息 {before_msg_id}"}
                before_ts = int(anchor_row["created_at"])

        since_ts: int | None = None
        until_ts: int | None = before_ts
        if args.get("minutes_ago") is not None:
            try:
                mins_ago = max(1, int(args.get("minutes_ago") or 0))
                now_ms = int(time.time() * 1000)
                since_ts = now_ms - mins_ago * 60_000
                if args.get("window_minutes") is not None:
                    win_mins = max(1, int(args.get("window_minutes") or 0))
                    cand_until = since_ts + win_mins * 60_000
                    until_ts = min(until_ts, cand_until) if until_ts is not None else cand_until
            except Exception:
                pass
        if args.get("since_time"):
            parsed_since = _parse_time_hint_ms(args.get("since_time"))
            if parsed_since is not None:
                since_ts = parsed_since
        if args.get("until_time"):
            parsed_until = _parse_time_hint_ms(args.get("until_time"))
            if parsed_until is not None:
                until_ts = parsed_until

        if target_stream == "autonomy:self":
            sql_t = (
                "SELECT trace_id, stream_id, trigger_type, decision, planner_out, expressor_out, created_at "
                "FROM thought_traces WHERE (stream_id = 'autonomy:self' OR trigger_type = 'proactive')"
            )
            t_params: list[Any] = []
            if since_ts is not None:
                sql_t += " AND created_at >= ?"
                t_params.append(since_ts)
            if until_ts is not None:
                sql_t += " AND created_at <= ?"
                t_params.append(until_ts)
            sql_t += " ORDER BY created_at DESC LIMIT ?"
            t_params.append(max(limit * 4, 60))
            t_rows = await indexer.db.fetchall(sql_t, tuple(t_params))
            # 必须在 DESC 倒序上先过滤并截取最新 limit 条，最后再 reverse 成时间正序；
            # 先 reverse 再 break 会只保留最老的 limit 条，把最近几天（含今天）全部裁掉！
            t_items: list[dict[str, Any]] = []
            q_low = query.lower()
            _skip_dec = frozenset({"preempted_by_chat", "blocked_by_guard", "reflected", "error"})
            for tr in t_rows:
                if str(tr.get("decision") or "") in _skip_dec:
                    continue
                gist = ""
                raw_p = str(tr.get("planner_out") or "").strip()
                if raw_p.startswith("{"):
                    try:
                        pobj = json.loads(raw_p)
                        gist = str(pobj.get("thought") or "").strip()
                        rep = pobj.get("reply")
                        if not gist and isinstance(rep, list):
                            gist = " / ".join(str(x).strip() for x in rep if str(x).strip())
                        elif not gist and isinstance(rep, str):
                            gist = rep.strip()
                    except Exception:
                        gist = ""
                if not gist:
                    raw_e = str(tr.get("expressor_out") or "").strip()
                    if raw_e.startswith("["):
                        try:
                            arr = json.loads(raw_e)
                            if isinstance(arr, list):
                                gist = " / ".join(str(x).strip() for x in arr if str(x).strip())
                        except Exception:
                            gist = raw_e
                    else:
                        gist = raw_e
                gist = " ".join(gist.split())
                if not gist or gist.startswith(("sensor_skip", "preempted_by_incoming_chat")):
                    continue
                t_txt = datetime.fromtimestamp(int(tr.get("created_at") or 0) / 1000).strftime("%m-%d %H:%M")
                if q_low and q_low not in gist.lower() and q_low not in t_txt.lower():
                    continue
                dest = str(tr.get("stream_id") or "autonomy:self")
                prefix = f"[→{dest}] " if (dest != "autonomy:self" and str(tr.get("trigger_type") or "") == "proactive") else ""
                t_items.append({
                    "msg_id": str(tr.get("trace_id") or ""),
                    "time": t_txt,
                    "from": "我(独处)",
                    "text": (prefix + gist)[:per_msg_cap],
                })
                if len(t_items) >= limit:
                    break
            t_items.reverse()
            return _tag({
                "ok": True,
                "mode": "autonomy_trace",
                "stream_id": "autonomy:self",
                "count": len(t_items),
                "oldest_msg_id": t_items[0]["msg_id"] if t_items else None,
                "messages": t_items,
                "hint": "以上为近期独处/主动分享足迹。" if t_items else "",
            })

        rows: list[dict[str, Any]] = []
        if onebot_before_seq is None:
            sql = "SELECT msg_id, stream_id, sender_name, person_id, is_self, content_text, created_at FROM raw_messages WHERE stream_id = ?"
            params: list[Any] = [target_stream]
            if since_ts is not None:
                sql += " AND created_at >= ?"
                params.append(since_ts)
            if until_ts is not None:
                sql += " AND created_at < ?" if before_ts is not None and until_ts == before_ts else " AND created_at <= ?"
                params.append(until_ts)
            if query:
                sql += " AND content_text NOT LIKE '[已撤回]%' AND content_text LIKE ?"
                params.append(f"%{query}%")
            if sender_filter:
                sql += " AND sender_name LIKE ?"
                params.append(f"%{sender_filter}%")
            asc_window = bool(since_ts is not None and until_ts is not None and not query)
            sql += (
                f" ORDER BY created_at {'ASC' if asc_window else 'DESC'},"
                f" message_seq {'ASC' if asc_window else 'DESC'},"
                f" rowid {'ASC' if asc_window else 'DESC'} LIMIT ?"
            )
            params.append(limit)
            rows = await indexer.db.fetchall(sql, tuple(params))
            if not rows and query and not explicit_stream and not stream_hint and is_privileged:
                sql_all = (
                    "SELECT msg_id, stream_id, sender_name, person_id, is_self, content_text, created_at "
                    "FROM raw_messages WHERE content_text NOT LIKE '[已撤回]%' AND content_text LIKE ? "
                    "ORDER BY created_at DESC, message_seq DESC, rowid DESC LIMIT ?"
                )
                rows = await indexer.db.fetchall(sql_all, (f"%{query}%", limit))
            if not asc_window:
                rows.reverse()
        else:
            asc_window = False

        if not rows and target_stream == ctx.stream_id and ctx.platform == "qq" and not query and not sender_filter and get_onebot is not None:
            bot = get_onebot()
            if bot is not None and getattr(bot, "online", False):
                if anchor_row is not None and not onebot_before_seq:
                    meta_row = await indexer.db.fetchone(
                        "SELECT raw_meta_json FROM raw_messages WHERE stream_id = ? AND msg_id = ?",
                        (target_stream, anchor_row["msg_id"]),
                    )
                    if meta_row and meta_row.get("raw_meta_json"):
                        try:
                            onebot_before_seq = str(json.loads(meta_row["raw_meta_json"]).get("message_seq") or "").strip() or None
                        except Exception:
                            onebot_before_seq = None
                ob_params: dict[str, Any] = {"count": min(20, limit)}
                if target_stream.startswith("qq:group:"):
                    gid = target_stream.split(":", 2)[2]
                    ob_action = "get_group_msg_history"
                    ob_params["group_id"] = int(gid) if gid.isdigit() else gid
                elif target_stream.startswith("qq:private:"):
                    uid = target_stream.split(":", 2)[2]
                    ob_action = "get_friend_msg_history"
                    ob_params["user_id"] = int(uid) if uid.isdigit() else uid
                else:
                    ob_action = ""
                if ob_action:
                    if onebot_before_seq and onebot_before_seq.lstrip("-").isdigit():
                        ob_params["message_seq"] = int(onebot_before_seq)
                    try:
                        ob_res = await bot.request(ob_action, ob_params)
                    except Exception:
                        ob_res = None
                    raw_list = [m for m in (ob_res.get("messages") if isinstance(ob_res, dict) else []) if isinstance(m, dict)]
                    if len(raw_list) >= 2:
                        try:
                            f_seq, l_seq = int(raw_list[0].get("message_seq") or 0), int(raw_list[-1].get("message_seq") or 0)
                        except Exception:
                            f_seq, l_seq = 0, 0
                        try:
                            f_ts, l_ts = int(raw_list[0].get("time") or 0), int(raw_list[-1].get("time") or 0)
                        except Exception:
                            f_ts, l_ts = 0, 0
                        if (f_seq > 0 and l_seq > 0 and f_seq > l_seq) or (
                            (f_seq <= 0 or l_seq <= 0) and f_ts > 0 and l_ts > 0 and f_ts > l_ts
                        ):
                            raw_list.reverse()
                    if raw_list:
                        from app.adapters.qq_onebot.media import summarize_segment_list
                        from app.guard.content_firewall import ContentFirewall

                        fw = firewall or ContentFirewall(config)
                        ob_items: list[dict[str, Any]] = []
                        for raw in raw_list:
                            sender = raw.get("sender") or {}
                            sid_u = str(sender.get("user_id") or raw.get("user_id") or "")
                            is_me = bool(config.app.onebot.account_id and sid_u == config.app.onebot.account_id)
                            label = "我" if is_me else str(sender.get("remark") or sender.get("card") or sender.get("nickname") or "群友")[:24]
                            ts_val = int(raw.get("time") or 0)
                            ts_ms = ts_val * 1000 if ts_val > 0 else 0
                            if since_ts is not None and (not ts_ms or ts_ms < since_ts):
                                continue
                            if until_ts is not None and (not ts_ms or ts_ms > until_ts):
                                continue
                            t_txt = datetime.fromtimestamp(ts_val).strftime("%m-%d %H:%M") if ts_val > 0 else ""
                            seq_val = str(raw.get("message_seq") or raw.get("message_id") or "")
                            txt = summarize_segment_list(raw.get("message") or raw.get("raw_message") or "", fw, max_len=240)
                            ob_items.append(
                                {
                                    "msg_id": f"seq:{seq_val}" if seq_val else f"ob_{raw.get('message_id') or ''}",
                                    "time": t_txt,
                                    "from": label,
                                    "text": txt,
                                }
                            )
                        if ob_items:
                            return _tag({
                                "ok": True,
                                "mode": "platform_history",
                                "stream_id": target_stream,
                                "count": len(ob_items),
                                "oldest_msg_id": ob_items[0]["msg_id"],
                                "messages": ob_items,
                                "hint": "传 oldest_msg_id 可继续往前翻。",
                            })

        items = _format_rows(rows, keep_from_head=asc_window)
        return _tag({
            "ok": True,
            "mode": "window",
            "stream_id": target_stream,
            "count": len(items),
            "oldest_msg_id": items[0]["msg_id"] if items else None,
            "messages": items,
            "hint": "已达上限，传 oldest_msg_id 继续前翻。" if len(items) >= limit else "",
        })

    return {"handle_chat_history_read": handle_chat_history_read}
