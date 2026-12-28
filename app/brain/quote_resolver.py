"""Quote-reference fallback resolution (extracted from heartflow, Phase 3)."""
from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

from .thread_graph import extract_quote_ids

logger = logging.getLogger(__name__)


async def _fallback_resolve_quotes(
    still_missing: list[str],
    recent: list[dict[str, Any]],
    quote_map: dict[str, dict[str, Any]],
    q_db: Any,
    stream_id: str,
) -> None:
    """OneBot 合成引用 id 与原消息 msg_id 不一致时的三段兜底：seq → 正文片段 → 纯图发信人最近图。"""
    if not still_missing:
        return
    missing_set = set(still_missing)
    seq_to_qids: dict[int, list[str]] = {}
    quote_hints: dict[str, dict[str, Any]] = {}
    for rm in recent:
        rm_mid = str(rm.get("msg_id") or "")
        rm_ts = int(rm.get("created_at") or 0)
        raw_meta_s = rm.get("raw_meta_json")
        rm_obj: dict[str, Any] | None = None
        if raw_meta_s:
            try:
                parsed = json.loads(raw_meta_s) if isinstance(raw_meta_s, str) else raw_meta_s
                if isinstance(parsed, dict):
                    rm_obj = parsed
            except Exception as exc:
                logger.debug("quote fallback: bad raw_meta_json: %s", exc)
                rm_obj = None
        if rm_obj:
            rq = rm_obj.get("resolved_quote")
            if isinstance(rq, dict):
                rq_mid = str(rq.get("msg_id") or "").strip()
                if rq_mid and rq_mid in missing_set and rq_mid not in quote_map and str(rq.get("content_text") or "").strip():
                    quote_map[rq_mid] = {
                        "msg_id": rq_mid,
                        "stream_id": str(rq.get("stream_id") or stream_id),
                        "person_id": str(rq.get("person_id") or ""),
                        "sender_name": str(rq.get("sender_name") or "群友"),
                        "is_self": int(rq.get("is_self") or 0),
                        "is_at_bot": 0,
                        "content_text": str(rq.get("content_text") or ""),
                        "raw_meta_json": "{}",
                        "created_at": int(rq.get("created_at") or 0),
                    }
            for seg in rm_obj.get("message") or []:
                if not isinstance(seg, dict) or seg.get("type") != "reply":
                    continue
                sdata = seg.get("data") or {}
                cand_qid = f"ob_{str(sdata.get('id') or '').strip()}"
                if cand_qid not in missing_set:
                    continue
                seq_num = 0
                if str(sdata.get("seq") or "").isdigit():
                    seq_num = int(sdata["seq"])
                    if seq_num > 0:
                        seq_to_qids.setdefault(seq_num, []).append(cand_qid)
                quote_hints.setdefault(
                    cand_qid,
                    {
                        "rm_mid": rm_mid,
                        "rm_ts": rm_ts,
                        "rm_text": str(rm.get("content_text") or ""),
                        "text": str(sdata.get("text") or "").strip(),
                        "name": str(sdata.get("name") or "").strip(),
                        "seq": seq_num,
                    },
                )
        for qm in re.finditer(
            r"\[引用:(ob_[^\]\s“\"']+)(?:\s*\(([^)\]]+)\))?(?:\s*[“\"']([^”\"']*)[”\"'])?",
            str(rm.get("content_text") or ""),
        ):
            cand_qid = qm.group(1).strip()
            if cand_qid in missing_set and cand_qid not in quote_hints:
                quote_hints[cand_qid] = {
                    "rm_mid": rm_mid,
                    "rm_ts": rm_ts,
                    "rm_text": str(rm.get("content_text") or ""),
                    "text": (qm.group(3) or "").strip(),
                    "name": (qm.group(2) or "").strip(),
                }

    if seq_to_qids:
        seq_phs = ",".join("?" for _ in seq_to_qids)
        seq_rows = await q_db.fetchall(
            f"SELECT msg_id, stream_id, person_id, sender_name, is_self, is_at_bot, "
            f"content_text, raw_meta_json, created_at, "
            f"CAST(json_extract(raw_meta_json, '$.message_seq') AS INTEGER) AS _mseq "
            f"FROM raw_messages WHERE stream_id = ? AND json_valid(raw_meta_json) "
            f"AND CAST(json_extract(raw_meta_json, '$.message_seq') AS INTEGER) IN ({seq_phs})",
            (stream_id, *seq_to_qids.keys()),
        )
        for sr in seq_rows:
            mseq = sr.get("_mseq")
            for mapped_qid in seq_to_qids.get(int(mseq or 0), []):
                quote_map[mapped_qid] = sr

    _placeholders = {"", "[图片]", "[动画表情]", "[语音]", "[视频]", "[转发]", "[卡片]", "图片"}
    _non_img_att_tokens = ("[文件:", "[已拦截大文件", "[合并转发", "[语音]", "[视频]")
    for cand_qid in still_missing:
        if cand_qid in quote_map:
            continue
        hint = quote_hints.get(cand_qid)
        if not hint:
            continue
        rm_mid = str(hint["rm_mid"])
        rm_ts = int(hint["rm_ts"] or 0)
        rm_body = re.sub(r"^\[引用:[^\]]*\]\s*", "", str(hint.get("rm_text") or "")).strip()
        snip = re.sub(r"^@\S+\s*", "", str(hint["text"] or "")).strip()[:28]
        qname = str(hint["name"] or "").strip()
        qname_low = qname.lower()
        matched: dict[str, Any] | None = None

        if snip and snip not in _placeholders and len(snip) >= 4:
            for cand in reversed(recent):
                cid = str(cand.get("msg_id") or "")
                if not cid or cid == rm_mid:
                    continue
                if rm_ts and int(cand.get("created_at") or 0) > rm_ts:
                    continue
                if snip in str(cand.get("content_text") or ""):
                    matched = cand
                    break
            if matched is None:
                esc_snip = snip.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                matched = await q_db.fetchone(
                    "SELECT msg_id, stream_id, person_id, sender_name, is_self, is_at_bot, "
                    "content_text, raw_meta_json, created_at FROM raw_messages "
                    "WHERE stream_id = ? AND msg_id != ? AND created_at <= ? AND content_text LIKE ? ESCAPE '\\' "
                    "ORDER BY created_at DESC LIMIT 1",
                    (stream_id, rm_mid, rm_ts or int(time.time() * 1000), f"%{esc_snip}%"),
                )
        elif (not snip or snip in _placeholders) and qname and not int(hint.get("seq") or 0):
            # 已知明确 seq 却在本地库未命中，说明原消息大概率发在离线空洞期间——
            # 严禁回退按发信人姓名捞 48 小时内其他旧图（否则会把昨天的图张冠李戴成今天被引用的图）。
            # 纯图片/表情引用在 Anchor/NTQQ 常带回空的 reply.text 和不匹配的合成 id：
            # 一级：3 分钟内同发信人任意未撤回图片/表情；
            # 二级：48 小时内同发信人未撤回的非表情普通图片（表情包限 30 分钟），跳过撤回消息，
            #       若对方是在问文件/转发且无视觉词则不误匹配旧图。
            def _same_sender(row: dict[str, Any], _qname: str = qname, _qname_low: str = qname_low) -> bool:
                sn = str(row.get("sender_name") or "").strip()
                return sn == _qname or (bool(sn) and sn.lower() == _qname_low)

            def _is_usable_img(txt: str) -> bool:
                return "[图片#img_" in txt and "[已撤回]" not in txt[:16]

            def _is_sticker(txt: str) -> bool:
                return "[动画表情" in txt or "[表情:" in txt

            short_floor = max(0, rm_ts - 180_000) if rm_ts else 0
            for cand in reversed(recent):
                cid = str(cand.get("msg_id") or "")
                cts = int(cand.get("created_at") or 0)
                if not cid or cid == rm_mid or not _same_sender(cand):
                    continue
                if rm_ts and not (short_floor <= cts < rm_ts):
                    continue
                if _is_usable_img(str(cand.get("content_text") or "")):
                    matched = cand
                    break
            if matched is None and rm_ts:
                matched = await q_db.fetchone(
                    "SELECT msg_id, stream_id, person_id, sender_name, is_self, is_at_bot, "
                    "content_text, raw_meta_json, created_at FROM raw_messages "
                    "WHERE stream_id = ? AND msg_id != ? AND sender_name = ? COLLATE NOCASE "
                    "AND created_at >= ? AND created_at < ? "
                    "AND content_text LIKE '%[图片#img_%' AND content_text NOT LIKE '[已撤回]%' "
                    "ORDER BY created_at DESC LIMIT 1",
                    (stream_id, rm_mid, qname, short_floor, rm_ts),
                )

            if matched is None:
                has_vref = bool(re.search(r"图|这张|那张|截屏|截图|表情|怎么读|认识|看这|你看", rm_body))
                non_img_cue = bool(re.search(r"文件|压缩包|zip|rar|pdf|语音|转发|链接|代码", rm_body, re.IGNORECASE))
                if not (non_img_cue and not has_vref):
                    wide_floor = max(0, rm_ts - 48 * 3600_000) if rm_ts else 0
                    stk_floor = max(0, rm_ts - 1_800_000) if rm_ts else 0
                    for cand in reversed(recent):
                        cid = str(cand.get("msg_id") or "")
                        cts = int(cand.get("created_at") or 0)
                        if not cid or cid == rm_mid or not _same_sender(cand):
                            continue
                        if rm_ts and cts >= rm_ts:
                            continue
                        if rm_ts and cts < wide_floor:
                            break
                        ctxt = str(cand.get("content_text") or "")
                        if "[已撤回]" in ctxt[:16]:
                            continue
                        if _is_usable_img(ctxt):
                            if not _is_sticker(ctxt) or (not rm_ts or cts >= stk_floor):
                                matched = cand
                                break
                        elif not has_vref and any(tok in ctxt for tok in _non_img_att_tokens):
                            break
                    if matched is None and rm_ts:
                        matched = await q_db.fetchone(
                            "SELECT msg_id, stream_id, person_id, sender_name, is_self, is_at_bot, "
                            "content_text, raw_meta_json, created_at FROM raw_messages "
                            "WHERE stream_id = ? AND msg_id != ? AND sender_name = ? COLLATE NOCASE "
                            "AND created_at >= ? AND created_at < ? "
                            "AND content_text LIKE '%[图片#img_%' "
                            "AND content_text NOT LIKE '[已撤回]%' "
                            "AND content_text NOT LIKE '%[动画表情%' "
                            "AND content_text NOT LIKE '%[表情:%' "
                            "ORDER BY created_at DESC LIMIT 1",
                            (stream_id, rm_mid, qname, wide_floor, rm_ts),
                        )

        if matched is not None:
            quote_map[cand_qid] = matched


async def extend_quote_map_with_nested(
    quote_map: dict[str, dict[str, Any]],
    db: Any,
    *,
    stream_id: str = "",
    limit: int = 6,
) -> int:
    """二级引用补全：C 引 B、B 又引 A 时，把 A 的原话也拉进 quote_map（上限 limit 条）。

    只往前追一跳：再深就是考古，收益低还稀释注意力。
    """
    if not quote_map or db is None:
        return 0
    try:
        nested_ids = [
            qid
            for qid in extract_quote_ids(str(row.get("content_text") or "") for row in quote_map.values())
            if qid and qid not in quote_map
        ][:limit]
        if not nested_ids:
            return 0
        ph = ",".join("?" for _ in nested_ids)
        if stream_id:
            rows = await db.fetchall(
                f"SELECT msg_id, stream_id, person_id, sender_name, is_self, is_at_bot, "
                f"content_text, raw_meta_json, created_at FROM raw_messages "
                f"WHERE stream_id = ? AND msg_id IN ({ph})",
                (stream_id, *nested_ids),
            )
        else:
            rows = await db.fetchall(
                f"SELECT msg_id, stream_id, person_id, sender_name, is_self, is_at_bot, "
                f"content_text, raw_meta_json, created_at FROM raw_messages "
                f"WHERE msg_id IN ({ph})",
                tuple(nested_ids),
            )
    except Exception as exc:
        logger.debug("quote nested resolution skipped: %s", exc)
        return 0
    added = 0
    for row in rows or []:
        mid = str(row["msg_id"])
        if mid not in quote_map:
            quote_map[mid] = row
            added += 1
    return added


