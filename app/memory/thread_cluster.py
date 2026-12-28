"""Thread disentanglement, folding, and batch line formatting (extracted from consolidator)."""
from __future__ import annotations

import json
import re
from typing import Any

_QUESTION_RE = re.compile(r"[?？]|什么|啥|怎么|为什么|为啥|是不是|是谁|还有|吗|几|哪|咋|多少")
_FOLLOWUP_ANAPHORA_RE = re.compile(
    r"^(?:为什么|为啥|怎么(?!样)|凭什么|那你|那不|那它|那他|那她|那这|那还|可是|但是|不过|所以|然后|而且|还有|"
    r"哪来的?|什么意思|啥意思|什么味|真的吗|是不是真的|对不对|行不行|然后呢|后来呢)"
)
_SYNTHETIC_EVENT_PREFIXES = ("recall_", "poke_")
_CONTENT_STOPWORDS = frozenset({"什么", "怎么", "为什", "这个", "那个", "不是", "还是", "就是", "可以", "觉得", "知道", "你们", "我们", "他们", "自己", "这样", "那样"})
_MEDIA_PLACEHOLDER_RE = re.compile(
    r"\[(?:图片|动画表情|表情|表情包|视频|语音)(?::\[[^\[\]]*\])?[^\[\]\n]*\]"
    r"|\[(?:图片|视频)#img_[0-9a-f]{6,16}(?:\|[^\]\n]*)?\]",
    re.IGNORECASE,
)
_FOLD_MAX_CHARS = 48
_QUOTE_PREFIX_RE = re.compile(
    r"^\[引用:(?P<qid>[^\]\s“\"']+)(?:\s*\([^)\]]+\))?(?:\s*[“\"'](?P<snippet>.*?)[”\"'])?\]\s*",
    re.DOTALL,
)
_LOW_SIGNAL_MSG_RE = re.compile(
    r"^(?:\[图片[^\]]*\]|\[动画表情\]|\[语音\]|\[表情包:[^\]]*\]|@\S+|在吗|在呢?|在|hi|hello|收到|ok|好的?|行|嗯+|哦+|哈+|草|6+|\.\.\.|……)$",
    re.IGNORECASE,
)
_FILLER_MSG_RE = re.compile(
    r"^(?:\[(?:图片|动画表情|表情)[^\]]*\]\s*)+$|^(?:哦+|嗯+|啊+|哈+|嘿+|？+|\?+|6+|1+|草+|寄+|典+)$",
    re.IGNORECASE,
)

def _split_quote_prefix(text: Any) -> tuple[str, str, str]:
    """Return (quoted_msg_id, inline_quote_snippet, body_text_without_quote_prefix)."""
    raw = re.sub(r"\s+", " ", str(text or "")).strip()
    m = _QUOTE_PREFIX_RE.match(raw)
    if not m:
        return "", "", raw
    return (m.group("qid") or "").strip(), (m.group("snippet") or "").strip(), raw[m.end() :].strip()
def _msg_key(m: dict[str, Any]) -> tuple[str, bool, str]:
    txt = re.sub(r"\s+", " ", str(m.get("content_text") or "")).strip()
    return (str(m.get("person_id") or ""), bool(m.get("is_self")), txt)
def _fold_consecutive(msgs: list[dict[str, Any]]) -> list[tuple[dict[str, Any], int]]:
    """Collapse consecutive identical messages from the exact same sender into (msg, repeat_count).

    Stops a single person spamming 单字/同一句 14+ times from being treated as a real conversation.
    """
    folded: list[list[Any]] = []
    for m in msgs:
        key = _msg_key(m)
        foldable = bool(key[2]) and len(key[2]) <= _FOLD_MAX_CHARS
        if folded and foldable and folded[-1][1] == key:
            folded[-1][2] = int(folded[-1][2]) + 1
        else:
            folded.append([m, key, 1])
    return [(item[0], int(item[2])) for item in folded]
def _is_low_signal_text(text: str) -> bool:
    s = str(text or "").strip()
    if not s:
        return True
    if _FILLER_MSG_RE.match(s) or _LOW_SIGNAL_MSG_RE.match(s):
        return True
    stripped = _strip_pure_media_placeholders(s)
    if not stripped:
        return True
    return bool(_FILLER_MSG_RE.match(stripped) or _LOW_SIGNAL_MSG_RE.match(stripped))
def _strip_pure_media_placeholders(text: str) -> str:
    """剥离不含真实画面文字（无 `|内容:`）的纯图片/动画表情占位标记，防止表情包绕过低信号过滤或污染兜底摘要。"""
    raw = str(text or "").strip()
    if not raw:
        return ""
    if "|内容:" in raw:
        return raw
    return " ".join(_MEDIA_PLACEHOLDER_RE.sub(" ", raw).split()).strip()
def _is_meaningful_batch(msgs: list[dict[str, Any]]) -> bool:
    meaningful = 0
    total_chars = 0
    for m, _repeats in _fold_consecutive(msgs):
        # A folded spam burst only counts once, whatever N is.
        txt = _split_quote_prefix(m.get("content_text"))[2]
        if not txt:
            txt = re.sub(r"\s+", " ", str(m.get("content_text") or "")).strip()
        txt = _strip_pure_media_placeholders(txt)
        if not txt or _is_low_signal_text(txt):
            continue
        if len(txt) >= 5:
            meaningful += 1
            total_chars += len(txt)
    return meaningful >= 2 and total_chars >= 14
def _mentions_any_name(text: str, names: list[str]) -> bool:
    low = str(text or "").lower()
    if not low:
        return False
    for name in names or []:
        nlow = str(name or "").strip().lower()
        if not nlow:
            continue
        if nlow.isascii():
            if re.search(rf"(?<![a-z0-9_]){re.escape(nlow)}(?![a-z0-9_])", low):
                return True
        elif nlow in low:
            return True
    return False
def _scrub_ghost_fields(parsed: dict[str, Any], ghosts: list[str]) -> None:
    """摘要回退成原话摘录时，同一次幻觉输出里的结构化字段也要一起清洗。

    否则会出现「摘要被拉回原文、但同批带幻觉人名的 person_facts / feedback_lesson 照样落库」的漏洞：回退只改了 summary 与 entities。"""
    if not ghosts:
        return
    facts = parsed.get("facts")
    if isinstance(facts, list):
        parsed["facts"] = [
            f for f in facts
            if not _mentions_any_name(json.dumps(f, ensure_ascii=False), ghosts)
        ]
    for key in ("feedback_lesson", "personality"):
        val = parsed.get(key)
        if isinstance(val, dict) and _mentions_any_name(json.dumps(val, ensure_ascii=False), ghosts):
            parsed[key] = None
    for key in ("person_updates", "memory_corrections"):
        val = parsed.get(key)
        if isinstance(val, list):
            parsed[key] = [
                x for x in val
                if not _mentions_any_name(json.dumps(x, ensure_ascii=False), ghosts)
            ]
    if isinstance(parsed.get("supersedes"), list):
        parsed["supersedes"] = [
            x for x in parsed["supersedes"]
            if not _mentions_any_name(str(x), ghosts)
        ]
    kw = parsed.get("keywords_aliases")
    if isinstance(kw, str) and kw.strip():
        parts = [p for p in re.split(r"[\s,;，；、]+", kw.strip()) if p and not _mentions_any_name(p, ghosts)]
        parsed["keywords_aliases"] = " ".join(parts)


class ThreadClusterMixin:
    """Disentanglement and line-rendering methods shared via MemoryConsolidator."""
    async def _load_quote_map(self, stream_id: str, msgs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """Resolve `[引用:ob_xxx “…”]` targets to the original text *before* truncating the line."""
        from app.brain.thread_graph import extract_quote_ids

        known = {str(m.get("msg_id") or "") for m in msgs if m.get("msg_id")}
        quoted_ids = [
            qid
            for qid in extract_quote_ids(str(m.get("content_text") or "") for m in msgs)
            if qid and qid not in known
        ][:20]
        if not quoted_ids:
            return {}
        placeholders = ",".join("?" for _ in quoted_ids)
        rows = await self.db.fetchall(
            f"SELECT msg_id, sender_name, person_id, is_self, content_text FROM raw_messages WHERE stream_id = ? AND msg_id IN ({placeholders})",
            (stream_id, *quoted_ids),
        )
        return {str(r["msg_id"]): r for r in rows}

    def _batch_lines(
        self,
        msgs: list[dict[str, Any]],
        *,
        bot_pids: set[str],
        bot_names: set[str],
        canon_names: dict[str, str],
        quote_map: dict[str, dict[str, Any]],
        self_name: str,
    ) -> list[str]:
        """Render prompt lines: quote expanded, body truncated (not the quote prefix), spam folded."""
        lines: list[str] = []
        for m, repeats in _fold_consecutive(msgs[-30:]):
            lines.append(
                self._render_msg_line(
                    m,
                    repeats=repeats,
                    bot_pids=bot_pids,
                    bot_names=bot_names,
                    canon_names=canon_names,
                    quote_map=quote_map,
                    self_name=self_name,
                )
            )
        return lines

    def _render_msg_line(
        self,
        m: dict[str, Any],
        *,
        repeats: int,
        bot_pids: set[str],
        bot_names: set[str],
        canon_names: dict[str, str],
        quote_map: dict[str, dict[str, Any]],
        self_name: str,
        with_id: bool = False,
    ) -> str:
        pid = str(m.get("person_id") or "").strip()
        raw_name = str(m.get("sender_name") or "").strip()
        canon = (canon_names.get(pid) or "").strip()
        if m.get("is_self"):
            role_tag = f"我({self_name})(pid={pid or 'SELF'})"
        elif pid in bot_pids or (raw_name and raw_name in bot_names):
            role_tag = f"其他机器人:{raw_name or 'bot'}(pid={pid})"
        else:
            label = raw_name or canon or "网友"
            if canon and raw_name and canon != raw_name:
                # 群名片随时会改，附上档案规范名做锚点，避免同一个人被拆成两个人记
                label = f"{raw_name}[={canon}]"
            role_tag = f"{label}(pid={pid})" if pid else label

        qid, q_snippet, body = _split_quote_prefix(m.get("content_text"))
        body = body or q_snippet
        line = f"[{role_tag}]: {body[:140]}"
        if repeats > 1:
            line += f"（同一人连刷×{repeats}）"
        if qid:
            parent = quote_map.get(qid)
            quoted_who = ""
            quoted_body = ""
            if parent:
                quoted_body = _split_quote_prefix(parent.get("content_text"))[2]
                quoted_body = quoted_body or re.sub(r"\s+", " ", str(parent.get("content_text") or "")).strip()
                quoted_who = (
                    "我"
                    if parent.get("is_self")
                    else str(parent.get("sender_name") or parent.get("person_id") or "").strip()
                )
            elif q_snippet:
                quoted_body = q_snippet
            if quoted_body:
                who_txt = f" {quoted_who}" if quoted_who else ""
                line += f" 〔回应{who_txt}:“{quoted_body[:50]}”〕"
        if with_id:
            line = f"[{pid or 'SELF'}|{str(m.get('msg_id') or '')}] " + line
        return line

    async def disentangle_for_consolidation(
        self,
        stream_id: str,
        msgs: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """把交错群聊拆成因果话题线程，并回捞前 2 跳引用祖先作为只读前情。

        返回 `(clusters, filler_msg_ids)`；`filler_msg_ids` 是纯表情/单字敷衍，直接跳过不再整编。
        """
        # 延迟导入：app.brain.thread_graph 属于 brain 包，顶层 import 会与 heartflow 形成循环依赖
        from app.brain.thread_graph import parse_msg_reference

        by_id = {str(m["msg_id"]): m for m in msgs if m.get("msg_id")}
        by_seq: dict[int, dict[str, Any]] = {}
        for m in msgs:
            raw_meta = m.get("raw_meta_json")
            if not raw_meta:
                continue
            try:
                meta = json.loads(raw_meta) if isinstance(raw_meta, str) else raw_meta
            except Exception:
                continue
            if not isinstance(meta, dict):
                continue
            mseq = meta.get("message_seq")
            if mseq is not None and str(mseq).isdigit():
                by_seq[int(mseq)] = m

        # 跨轮次线程延续：上一轮已落盘的事件里带着 thread_id + 原始消息号
        known_thread: dict[str, str] = {}
        prev = await self.db.fetchall(
            "SELECT thread_id, source_msg_ids_json FROM memories "
            "WHERE stream_id = ? AND thread_id != '' AND legacy = 0 ORDER BY event_ts DESC LIMIT 60",
            (stream_id,),
        )
        for row in prev:
            tid = str(row.get("thread_id") or "")
            if not tid:
                continue
            try:
                ids = json.loads(row.get("source_msg_ids_json") or "[]")
            except Exception:
                continue
            if isinstance(ids, list):
                for mid in ids:
                    known_thread.setdefault(str(mid), tid)

        msg_thread: dict[str, str] = {}
        thread_order: list[str] = []
        threads: dict[str, dict[str, Any]] = {}
        person_last: dict[str, tuple[str, int, str]] = {}
        filler_ids: list[str] = []
        next_idx = 1

        for m in msgs:
            mid = str(m.get("msg_id") or "")
            if not mid:
                continue
            raw_txt = str(m.get("content_text") or "")
            if mid.startswith(_SYNTHETIC_EVENT_PREFIXES) or _is_low_signal_text(raw_txt):
                filler_ids.append(mid)
                continue

            qid, _snippet, body, _qseq, ats = parse_msg_reference(m, by_id=by_id, by_seq=by_seq, window=msgs)
            ts = int(m.get("created_at") or 0)
            pid = str(m.get("person_id") or "")
            target_key = ats[0] if ats else ""

            assigned = ""
            hydrated: list[dict[str, Any]] = []

            # 1) 顺着引用链找到线程（窗外祖先回捞 2 跳）
            if qid:
                if qid in msg_thread:
                    assigned = msg_thread[qid]
                elif qid in known_thread:
                    assigned = known_thread[qid]
                else:
                    cur_qid: str | None = qid
                    for _hop in range(2):
                        if not cur_qid:
                            break
                        anc = by_id.get(cur_qid)
                        if anc is None:
                            anc = await self.db.fetchone(
                                "SELECT * FROM raw_messages WHERE stream_id = ? AND msg_id = ?",
                                (stream_id, cur_qid),
                            )
                        if not anc:
                            break
                        anc_d = dict(anc)
                        if cur_qid in msg_thread:
                            assigned = msg_thread[cur_qid]
                            break
                        if cur_qid in known_thread:
                            assigned = known_thread[cur_qid]
                            break
                        if anc_d["msg_id"] not in by_id:
                            anc_d["_context_only"] = True
                            hydrated.append(anc_d)
                        p_qid, _, _, _, _ = parse_msg_reference(anc_d)
                        cur_qid = p_qid or ""

            # 2) 同一人 90 秒内对着同一个对象继续说
            if not assigned and pid and pid in person_last:
                prev_tid, prev_ts, prev_target = person_last[pid]
                same_target = (not target_key and not prev_target) or (target_key == prev_target)
                is_new_question = bool(
                    _QUESTION_RE.search(body) and target_key and (ts - prev_ts) >= 20_000
                )
                if (ts - prev_ts) <= 90_000 and same_target and not is_new_question:
                    assigned = prev_tid

            # 3) 明确 @某人，且该线程 90 秒内刚有人说话
            if not assigned and target_key:
                for tid_c in reversed(thread_order):
                    tinfo = threads[tid_c]
                    if (ts - int(tinfo["last_ts"])) > 90_000:
                        continue
                    last_m = tinfo["msgs"][-1]
                    last_sender = str(last_m.get("sender_name") or "")
                    if (target_key == "我" and last_m.get("is_self")) or (
                        target_key and target_key in last_sender
                    ):
                        assigned = tid_c
                        break

            # 4) 无引用无 @ 的短接话：75 秒内只有一条活跃线程就归它，多条则按内容重合度挑
            if not assigned and not target_key and not qid:
                active_recent = [
                    tid_c for tid_c in reversed(thread_order)
                    if (ts - int(threads[tid_c]["last_ts"])) <= 75_000
                ]
                if len(active_recent) == 1:
                    tid_c = active_recent[0]
                    t_msgs = threads[tid_c]["msgs"]
                    last_m = t_msgs[-1]
                    last_pid = str(last_m.get("person_id") or "")
                    speaker_in_thread = bool(pid) and any(str(x.get("person_id") or "") == pid for x in t_msgs)
                    is_bot_reply_followup = bool(last_m.get("is_self")) and speaker_in_thread
                    body_clean = re.sub(r"[\s，。！？、；：,.!?;…\"'“”‘’()（）\[\]【】]+", "", body).lower()
                    t_text = " ".join(
                        re.sub(r"[\s，。！？、；：,.!?;…\"'“”‘’()（）\[\]【】]+", "", _split_quote_prefix(x.get("content_text"))[2]).lower()
                        for x in t_msgs[-6:]
                    )
                    body_bgs = {
                        body_clean[i : i + 2]
                        for i in range(max(0, len(body_clean) - 1))
                        if body_clean[i : i + 2] not in _CONTENT_STOPWORDS
                    }
                    has_topic_overlap = bool(body_bgs) and any(bg in t_text for bg in body_bgs)
                    looks_new_topic_question = bool(
                        _QUESTION_RE.search(body)
                        and last_pid
                        and pid
                        and pid != last_pid
                        and not is_bot_reply_followup
                        and len(body_clean) >= 8
                        and not _FOLLOWUP_ANAPHORA_RE.search(body.strip())
                        and not has_topic_overlap
                    )
                    if looks_new_topic_question:
                        # 另一人抛出无衔接、无词重合的独立长问句：这是新话题，不能并进上一条线程（防乱炖）
                        assigned = ""
                    else:
                        assigned = tid_c
                elif active_recent:
                    body_bg = {body[i : i + 2] for i in range(max(1, len(body) - 1))}
                    best_tid = ""
                    best_hit = 0
                    for tid_c in active_recent:
                        t_txt = " ".join(str(x.get("content_text") or "") for x in threads[tid_c]["msgs"])
                        t_bg = {t_txt[i : i + 2] for i in range(max(1, len(t_txt) - 1))}
                        hit = len(body_bg & t_bg)
                        if hit > best_hit:
                            best_hit = hit
                            best_tid = tid_c
                    assigned = best_tid

            if not assigned:
                root_id = hydrated[-1]["msg_id"] if hydrated else mid
                assigned = f"th_{root_id[:20]}"
                if assigned in threads:
                    assigned = f"th_{next_idx}_{mid[:10]}"
                next_idx += 1
                thread_order.append(assigned)
                threads[assigned] = {
                    "thread_id": assigned,
                    "root_msg_id": root_id,
                    "ancestors": [],
                    "msgs": [],
                    "all_ids": set(),
                    "last_ts": ts,
                }
            elif assigned not in threads:
                # 续接的是**上一轮已经落盘**的线程（`known_thread` 命中）：本轮窗口里还没见过它，
                # 先把壳建起来再往里塞。以前这条分支只设了 `assigned` 就往下走，
                # `threads[assigned]` 直接 KeyError——只要有人回复一条上一批已整编的消息就炸，
                # 整个整编 cycle 被打挂、这一流下一轮还是同样的输入、永远推不动。
                thread_order.append(assigned)
                threads[assigned] = {
                    "thread_id": assigned,
                    "root_msg_id": hydrated[-1]["msg_id"] if hydrated else mid,
                    "ancestors": [],
                    "msgs": [],
                    "all_ids": set(),
                    "last_ts": ts,
                }

            tinfo = threads[assigned]
            for anc_d in reversed(hydrated):
                if anc_d["msg_id"] not in tinfo["all_ids"]:
                    tinfo["ancestors"].append(anc_d)
                    tinfo["all_ids"].add(anc_d["msg_id"])
            tinfo["msgs"].append(m)
            tinfo["all_ids"].add(mid)
            tinfo["last_ts"] = ts
            msg_thread[mid] = assigned
            if pid:
                person_last[pid] = (assigned, ts, target_key)

        clusters = [threads[tid] for tid in thread_order if threads[tid]["msgs"]]
        return clusters, filler_ids
