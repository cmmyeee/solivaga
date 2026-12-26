from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any, Callable, Iterable

_QUOTE_PREFIX_RE = re.compile(
    r"^\[引用:(?P<id>[^\]\s“\"']+)(?:\s*\((?P<sender>[^)\]]+)\))?(?:\s*[“\"'](?P<snippet>.*?)[”\"'])?\]\s*",
    re.DOTALL,
)
_QUOTE_ANY_RE = re.compile(r"\[引用:([^\]\s“\"']+)")
_BRACKET_AT_RE = re.compile(r"\[@([^\[\]]{1,24})\]")
_AT_MENTION_RE = re.compile(r"^@([^\s@:：,，]{1,24})\s*")


def extract_quote_ids(texts: Iterable[str]) -> list[str]:
    """从消息文本中提取所有被引用消息的 msg_id（保序去重）。"""
    seen: set[str] = set()
    ordered: list[str] = []
    for txt in texts:
        if not txt:
            continue
        for match in _QUOTE_ANY_RE.finditer(str(txt)):
            mid = match.group(1).strip()
            if mid and mid not in seen:
                seen.add(mid)
                ordered.append(mid)
    return ordered


def _short_sender(msg: dict[str, Any], *, bot_name: str = "我") -> str:
    if msg.get("is_self"):
        return bot_name
    name = str(msg.get("sender_name") or "").strip()
    pid = str(msg.get("person_id") or "").strip()
    return name or pid or "网友"


def _full_sender(
    msg: dict[str, Any],
    *,
    bot_person_ids: set[str],
) -> str:
    if msg.get("is_self"):
        return "我"
    pid = str(msg.get("person_id") or "").strip()
    name = str(msg.get("sender_name") or pid or "网友").strip()
    bot_tag = "(机器人)" if pid and pid in bot_person_ids else ""
    if pid:
        return f"{name}{bot_tag}(pid={pid})"
    return f"{name}{bot_tag}"


def _parse_reply_meta(msg: dict[str, Any]) -> tuple[str | None, list[str]]:
    raw = msg.get("raw_meta_json")
    if not raw:
        return None, []
    try:
        meta = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return None, []
    if not isinstance(meta, dict):
        return None, []
    reply_id = str(
        meta.get("reply_to_msg_id")
        or meta.get("reply_id")
        or meta.get("quote_msg_id")
        or ""
    ).strip() or None
    mentions: list[str] = []
    raw_mentions = meta.get("mentions") or meta.get("at_ids") or []
    if isinstance(raw_mentions, list):
        for item in raw_mentions:
            val = str(item).strip()
            if val:
                mentions.append(val)
    return reply_id, mentions


def _clean_preview(text: str, limit: int = 120) -> str:
    flat = " ".join(str(text or "").split())
    if len(flat) <= limit:
        return flat
    return flat[: limit - 1] + "…"


def _is_placeholder_snippet(snippet: str) -> bool:
    s = snippet.strip()
    if not s:
        return True
    if s in {"[图片]", "[动画表情]", "[语音]", "[视频]", "[转发]", "[卡片]", "图片"}:
        return True
    if s.endswith("...") or s.endswith("…"):
        return True
    return len(s) <= 12


def _expand_quote_body(
    raw_txt: str,
    quoted_id: str | None,
    quote_snippet: str,
    body_rest: str,
    seen_by_id: dict[str, dict[str, Any]],
    quote_map: dict[str, dict[str, Any]],
    single_cap: int,
) -> str:
    clipped_rest = body_rest[:single_cap] + ("...(已截断)" if len(body_rest) > single_cap else "")
    if not quoted_id:
        clipped_all = raw_txt[:single_cap] + ("...(已截断)" if len(raw_txt) > single_cap else "")
        return clipped_all

    parent = seen_by_id.get(quoted_id) or quote_map.get(quoted_id)
    if not parent:
        clipped_all = raw_txt[:single_cap] + ("...(已截断)" if len(raw_txt) > single_cap else "")
        return clipped_all

    parent_sender = _short_sender(parent, bot_name="我")
    parent_text = str(parent.get("content_text") or "").strip()
    # A020：一层嵌套——被引的那句本身也是引用（B 引 A）时，把 A 的原话摊开，别只留 B 的转述
    nested_match = _QUOTE_PREFIX_RE.match(parent_text)
    if nested_match:
        nested_id = (nested_match.group("id") or "").strip()
        nested = seen_by_id.get(nested_id) or quote_map.get(nested_id)
        if nested is not None and nested is not parent:
            nested_txt = str(nested.get("content_text") or "").strip()
            if nested_txt:
                parent_text = (
                    f"[二级引用:{nested_id} ({_short_sender(nested, bot_name='我')}) "
                    f"“{_clean_preview(nested_txt, limit=90)}”] {parent_text[nested_match.end():].strip()}"
                )
    if parent_text and (_is_placeholder_snippet(quote_snippet) or len(parent_text) > len(quote_snippet) + 8):
        expanded = _clean_preview(parent_text, limit=180)
        prefix = f"[引用:{quoted_id} ({parent_sender}) “{expanded}”]"
        return f"{prefix} {clipped_rest}".strip()

    clipped_all = raw_txt[:single_cap] + ("...(已截断)" if len(raw_txt) > single_cap else "")
    return clipped_all


def parse_msg_reference(
    msg: dict[str, Any],
    *,
    by_id: dict[str, dict[str, Any]] | None = None,
    by_seq: dict[int, dict[str, Any]] | None = None,
    window: list[dict[str, Any]] | None = None,
) -> tuple[str | None, str, str, int | None, list[str]]:
    """解析单条消息的引用关系，供线程解纠缠与记忆整编共用。

    返回 `(quoted_id, snippet, body_without_quote, quoted_seq, at_targets)`。
    OneBot 的合成引用 id 往往不在本地库里，这里按 `message_seq` 或片段回指还原成真实 msg_id；
    匹配片段时显式排除本条消息自身，避免"引用自己"制造出环。
    """
    self_id = str(msg.get("msg_id") or "")
    txt = str(msg.get("content_text") or "")
    qid: str | None = None
    snippet = ""
    qname = ""
    qseq: int | None = None
    m = _QUOTE_PREFIX_RE.match(txt)
    if m:
        qid = m.group("id").strip()
        qname = (m.group("sender") or "").strip()
        snippet = (m.group("snippet") or "").strip()
        body = txt[m.end():].strip()
    else:
        body = txt.strip()

    raw_meta = msg.get("raw_meta_json")
    if raw_meta:
        try:
            meta = json.loads(raw_meta) if isinstance(raw_meta, str) else raw_meta
        except Exception:
            meta = None
        if isinstance(meta, dict):
            for seg in (meta.get("message") or []):
                if isinstance(seg, dict) and seg.get("type") == "reply":
                    sdata = seg.get("data") or {}
                    if not qid and sdata.get("id"):
                        cand = f"ob_{str(sdata.get('id')).strip()}"
                        if cand != "ob_":
                            qid = cand
                    if not qname and sdata.get("name"):
                        qname = str(sdata.get("name") or "").strip()
                    if sdata.get("seq") is not None and str(sdata.get("seq")).isdigit():
                        qseq = int(sdata["seq"])
                    break
            # 注意：绝不能拿 meta["message_seq"] 兜底——那是**本条消息自己**的 seq，
            # 会把引用目标解析成自己（by_seq[qseq] == self），引用链与片段回指一起失效。

    ids = by_id or {}
    if qid and qid not in ids:
        if qseq and qseq > 0:
            # 显式给出了原消息 seq：本地有同 seq 才精确还原；缺失（离线空洞）必须 fail-closed，
            # 绝不回退到通用 snippet（如“[图片]”）或姓名搜索去误配旧图/旧消息！
            if by_seq and qseq in by_seq:
                qid = str(by_seq[qseq]["msg_id"])
            elif snippet and not _is_placeholder_snippet(snippet) and window:
                # OneBot 协议端发消息不回 message_seq，导致我方自发消息在库里无 seq、被引用时又常带另一套合成 id。
                # 仅对「无有效 message_seq 的我方自发消息」做非占位符长文本回指，不碰任何带 seq 的历史/离线消息。
                clean_snip = re.sub(r"^@\S+\s*", "", snippet).strip()[:24]
                if len(clean_snip) >= 6:
                    cur_ts = int(msg.get("created_at") or 0)
                    for cand_m in reversed(window):
                        if not cand_m.get("is_self"):
                            continue
                        cand_id = str(cand_m.get("msg_id") or "")
                        if not cand_id or cand_id == self_id:
                            continue
                        c_seq = cand_m.get("message_seq")
                        if c_seq and str(c_seq).isdigit() and int(c_seq) > 0:
                            continue
                        if cur_ts and int(cand_m.get("created_at") or 0) > cur_ts:
                            continue
                        if clean_snip in str(cand_m.get("content_text") or ""):
                            qid = cand_id
                            break
        elif snippet and not _is_placeholder_snippet(snippet) and window:
            clean_snip = re.sub(r"^@\S+\s*", "", snippet).strip()[:24]
            if len(clean_snip) >= 4:
                cur_ts = int(msg.get("created_at") or 0)
                for cand_m in reversed(window):
                    cand_id = str(cand_m.get("msg_id") or "")
                    if not cand_id or cand_id == self_id:
                        continue
                    if int(cand_m.get("created_at") or 0) > cur_ts:
                        continue
                    if clean_snip in str(cand_m.get("content_text") or ""):
                        qid = cand_id
                        break
        elif (not snippet or _is_placeholder_snippet(snippet)) and qname and window:
            # 严禁在已知明确 qseq 却本地缺失（离线空洞）时，按发信人名字去 48h 内偷换另一条完全不同 seq 的旧图！
            cur_ts = int(msg.get("created_at") or 0)
            qname_low = qname.lower()
            has_vref = bool(re.search(r"图|这张|那张|截屏|截图|表情|怎么读|认识|看这|你看", body))
            non_img_cue = bool(re.search(r"文件|压缩包|zip|rar|pdf|语音|转发|链接|代码", body, re.IGNORECASE))
            if not (non_img_cue and not has_vref):
                for cand_m in reversed(window):
                    cand_id = str(cand_m.get("msg_id") or "")
                    if not cand_id or cand_id == self_id:
                        continue
                    cand_ts = int(cand_m.get("created_at") or 0)
                    if cur_ts and cand_ts >= cur_ts:
                        continue
                    sname = str(cand_m.get("sender_name") or "").strip()
                    if sname != qname and sname.lower() != qname_low:
                        continue
                    ctxt = str(cand_m.get("content_text") or "")
                    if "[已撤回]" in ctxt[:16]:
                        continue
                    age_ms = (cur_ts - cand_ts) if (cur_ts and cand_ts) else 0
                    if age_ms > 48 * 3600_000:
                        break
                    if "[图片#img_" in ctxt:
                        is_stk = "[动画表情" in ctxt or "[表情:" in ctxt
                        if not is_stk or age_ms <= 1_800_000:
                            qid = cand_id
                            break
                    elif not has_vref and any(tok in ctxt for tok in ("[文件:", "[已拦截大文件", "[合并转发", "[语音]", "[视频]")):
                        break

    ats = [a.strip() for a in _BRACKET_AT_RE.findall(body) if a.strip()]
    return qid, snippet, body, qseq, ats


def _fmt_abs_time(ts_ms: int) -> str:
    return datetime.fromtimestamp(int(ts_ms) / 1000).strftime("%m-%d %H:%M") if ts_ms else ""


def _burst_marks(messages: list[dict[str, Any]]) -> dict[int, str]:
    """给「断线补发 / 协议补拉」的连续行做前置说明，返回 {行下标: 说明行}。

    NapCat 重连会把离线期间的消息一次性推上来，并把每条 time 改写成补发时刻；协议侧
    get_msg / get_*_msg_history 同样只返回查询时刻（都实测过）。所以这批消息的真实间隔
    拿不回来，能做的只有显式说明——否则模型会把一整个上午的对话当成"刚刚连着发生"，
    接着把昨天的话头当成本轮前情去接。
    """
    marks: dict[int, str] = {}
    total = len(messages)
    i = 0
    while i < total:
        bid = str(messages[i].get("batch_id") or "")
        j = i
        if bid:
            while j + 1 < total and str(messages[j + 1].get("batch_id") or "") == bid:
                j += 1
        if bid.startswith("off_"):
            cnt = j - i + 1
            cur_ts = int(messages[i].get("created_at") or 0)
            prev_ts = int(messages[i - 1].get("created_at") or 0) if i > 0 else 0
            head = f"我在 {_fmt_abs_time(prev_ts)} 之后断了线，" if prev_ts else "这批是我断线期间发生的，"
            marks[i] = (
                f"--- ⏸ 离线补发 {cnt} 条：{head}这 {cnt} 条都在 {_fmt_abs_time(cur_ts)} 一次性补到；"
                f"批内先后可信，真实间隔不明，别当成刚刚连着发生 ---"
            )
        elif bid == "proto":
            cnt = j - i + 1
            marks[i] = (
                f"--- ⏸ {cnt} 条是事后向协议端补拉回来的，原始时间不可得（标的是补拉时刻，别当它刚发生） ---"
            )
        i = j + 1
    return marks


def escape_xml_delimiters(text: Any) -> str:
    """将用户/外部正文里的尖括号统一降级为全角，防止伪造 </history> / <turn> 等 XML 分区标签。"""
    s = str(text or "")
    if "<" not in s and ">" not in s:
        return s
    return s.replace("<", "＜").replace(">", "＞")


def format_causal_group_dialogue(
    messages: list[dict[str, Any]],
    *,
    quote_map: dict[str, dict[str, Any]] | None = None,
    bot_person_ids: set[str] | None = None,
    single_cap: int = 1_200,
    gap_formatter: Callable[[int, int], str | None] | None = None,
    last_spoke_at: int = 0,
    target_labels: dict[str, str] | None = None,
    msg_index_map: dict[int, str] | None = None,
    start_index: int = 1,
    display_names: dict[str, str] | None = None,
    initial_date: str = "",
) -> tuple[list[str], int]:
    """把消息序列化成「只陈述客观事实」的对话行（无 T 线程、无 -> 目标猜测）。

    新格式示例::

        --- 2026-12-20 ---
        [#12 14:38] 阿岚: 没事
        [#15 14:39] 阿岚 [@我] [引用 #13 我: “行”]: 你仔细看看图

    * ``#N`` 是跨轮稳定的消息序号：传入的 ``msg_index_map``（N -> msg_id）会按出现顺序
      补全；热窗口增量轮在同一张 map 上从最大编号 +1 严格顺延，绝不回滚重排。
    * 只呈现显式事实：``[@我]`` / ``[@某人]`` 与显式引用目标；不再推断「谁在对谁说」。
    * ``gap_formatter`` 仍可传入，仅用于输出客观时间间隔行（可选）。
    """
    qmap = quote_map or {}
    bots = bot_person_ids or set()

    lines: list[str] = []
    unread_count = 0
    prev_ts = 0
    last_date = str(initial_date or "").strip()

    index_map: dict[int, str] = msg_index_map if msg_index_map is not None else {}
    id_to_no: dict[str, int] = {}
    for _k, _v in list(index_map.items()):
        if str(_v or ""):
            id_to_no[str(_v)] = int(_k)
    next_no = (max(int(k) for k in index_map.keys()) + 1) if index_map else max(1, int(start_index or 1))

    from app.brain.person_ref import build_display_names

    resolved_display_names = display_names if display_names is not None else build_display_names(messages, bots)
    seen_by_id: dict[str, dict[str, Any]] = {}
    burst_marks = _burst_marks(messages)

    for idx, m in enumerate(messages):
        cur_ts = int(m.get("created_at") or 0)
        if gap_formatter is not None and prev_ts and cur_ts:
            gap_line = gap_formatter(prev_ts, cur_ts)
            if gap_line:
                lines.append(gap_line)
        if cur_ts:
            prev_ts = cur_ts
            date_str = datetime.fromtimestamp(cur_ts / 1000).strftime("%Y-%m-%d")
            if date_str != last_date:
                lines.append(f"--- {date_str} ---")
                last_date = date_str
        mark = burst_marks.get(idx)
        if mark:
            lines.append(mark)

        is_self = bool(m.get("is_self"))
        if (last_spoke_at == 0 or cur_ts > last_spoke_at) and not is_self:
            unread_count += 1

        pid = str(m.get("person_id") or ("__self__" if is_self else "")).strip()
        mid = str(m.get("msg_id") or "").strip()
        if mid:
            no = id_to_no.get(mid)
            if no is None:
                no = next_no
                next_no += 1
                id_to_no[mid] = no
                index_map[no] = mid
        else:
            no = next_no
            next_no += 1

        raw_txt = str(m.get("content_text") or "")
        q_match = _QUOTE_PREFIX_RE.match(raw_txt)
        quoted_id: str | None = q_match.group("id").strip() if q_match else None
        quote_sender = (q_match.group("sender") or "").strip() if q_match else ""
        quote_snippet = (q_match.group("snippet") or "").strip() if q_match else ""
        body_rest = raw_txt[q_match.end():] if q_match else raw_txt
        meta_reply_id, meta_mentions = _parse_reply_meta(m)
        if not quoted_id and meta_reply_id:
            quoted_id = meta_reply_id

        # --- 显式 @：从正文挪到发送人之后的客观标记，正文保持原话 ---
        at_names: list[str] = []
        for cand in _BRACKET_AT_RE.findall(body_rest):
            nm = cand.strip()
            if nm and nm not in at_names:
                at_names.append(nm)
        lean = body_rest.lstrip()
        lead_at = _AT_MENTION_RE.match(lean)
        lead_name = lead_at.group(1).strip() if lead_at else ""
        body_clean = _BRACKET_AT_RE.sub(" ", body_rest)
        if lead_name:
            body_clean = _AT_MENTION_RE.sub("", body_clean.lstrip(), count=1)
            if lead_name not in at_names:
                at_names.append(lead_name)
        body_clean = " ".join(body_clean.split())
        if len(body_clean) > single_cap:
            body_clean = body_clean[:single_cap] + "...(已截断)"

        markers: list[str] = []
        at_me = bool(m.get("is_at_bot")) or ("我" in at_names)
        if at_me:
            markers.append("[@我]")
        for nm in at_names:
            if nm and nm != "我":
                markers.append(f"[@{escape_xml_delimiters(nm)}]")

        # --- 显式引用：#N + 被引者 + 被引原话（短预览）。找不到父消息时只用已给出的片段 ---
        quote_marker = ""
        parent = seen_by_id.get(quoted_id) if quoted_id else None
        ext_parent = qmap.get(quoted_id) if (quoted_id and parent is None) else None
        if ext_parent is not None:
            parent = {
                "sender_name": ext_parent.get("sender_name") or ext_parent.get("person_id") or "",
                "person_id": ext_parent.get("person_id") or "",
                "is_self": bool(ext_parent.get("is_self")),
                "content_text": str(ext_parent.get("content_text") or ""),
            }
        # OneBot 协议端发消息与被引用时的合成 id 往往不一致，且我方自发消息无 message_seq：
        # 当非占位符长文本引用未按 id 命中时，仅在已见自发消息里精确回指，还原 `[引用 #N 我: “...”]`。
        if parent is None and quote_snippet and not _is_placeholder_snippet(quote_snippet):
            clean_qsnip = re.sub(r"^@\S+\s*", "", quote_snippet).strip()[:24]
            if len(clean_qsnip) >= 6:
                for cand_id, cand_info in reversed(list(seen_by_id.items())):
                    if not cand_info.get("is_self") or cand_id == mid:
                        continue
                    if clean_qsnip in str(cand_info.get("content_text") or ""):
                        quoted_id = cand_id
                        parent = cand_info
                        break
                if parent is None and qmap:
                    for cand_id, cand_m in qmap.items():
                        if not cand_m.get("is_self") or cand_id == mid:
                            continue
                        if clean_qsnip in str(cand_m.get("content_text") or ""):
                            quoted_id = str(cand_id)
                            parent = {
                                "sender_name": cand_m.get("sender_name") or "我",
                                "person_id": cand_m.get("person_id") or "SELF",
                                "is_self": True,
                                "content_text": str(cand_m.get("content_text") or ""),
                            }
                            break
        if quoted_id or quote_snippet or quote_sender:
            p_who = ""
            p_text = ""
            if parent is not None:
                p_who = "我" if parent.get("is_self") else str(parent.get("sender_name") or parent.get("person_id") or "").strip()
                p_text = re.sub(_QUOTE_PREFIX_RE, "", str(parent.get("content_text") or "")).strip()
            if not p_who:
                p_who = quote_sender or ""
            if not p_text:
                p_text = quote_snippet or ""
            p_text = _clean_preview(p_text, limit=80)
            pqno = id_to_no.get(quoted_id or "")
            bits = ["引用"]
            if pqno is not None:
                bits.append(f"#{pqno}")
            if p_who:
                bits.append(p_who)
            q_join = " ".join(bits)
            if p_text:
                q_join += f": “{p_text}”"
            quote_marker = f"[{q_join}]"
        if quote_marker:
            markers.append(escape_xml_delimiters(quote_marker))

        if is_self:
            sender_base = "我"
        else:
            sender_base = resolved_display_names.get(pid) or _short_sender(m, bot_name="我") or "网友"
            if pid and pid in bots:
                sender_base = f"{sender_base}[bot]"
        safe_sender = escape_xml_delimiters(sender_base)
        safe_body = escape_xml_delimiters(body_clean)
        hhmm = datetime.fromtimestamp(cur_ts / 1000).strftime("%H:%M") if cur_ts else "00:00"
        prefix = f"[#{no} {hhmm}] {safe_sender}"
        if markers:
            prefix += " " + " ".join(markers)
        lines.append(f"{prefix}: {safe_body}")

        if target_labels is not None and mid:
            tgt = ""
            if parent is not None:
                tgt = "我" if parent.get("is_self") else str(parent.get("sender_name") or "").strip()
            elif quote_sender:
                tgt = quote_sender
            elif at_me:
                tgt = "我"
            elif at_names:
                tgt = at_names[0]
            target_labels[mid] = tgt or "群里"

        if mid:
            seen_by_id[mid] = {
                "sender_name": sender_base.replace("[bot]", "") if not is_self else "我",
                "person_id": pid,
                "is_self": is_self,
                "content_text": body_clean,
                "created_at": cur_ts,
            }

    return lines, unread_count
