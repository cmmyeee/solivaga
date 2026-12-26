"""社交预测误差闭环：零 LLM、确定性地给「我刚说完那句话」打分。

动机
----
机器人对自己说得对不对几乎没有客观反馈：thought_traces 只记录「我决定了什么」，
不记录「说完之后人还在不在」。于是睡眠复盘只能随机挑琐碎私聊硬写自我认知。

这个模块补上那一半：发言后 3 分钟，用**同一窗口里真实人类的后续动作**（接话、笑、
骂人机、纠正、冷场）反推这次社交预测准不准，落进 turn_outcomes。

设计红线
--------
* 纯函数 + 纯 SQL，**零 LLM 调用**，同样输入永远同样输出（可单测、可重放）。
* 只读 raw_messages，不碰记忆/提示词，绝不阻塞聊天主链路。
* 幂等：同一 trace_id 重复评估不会写第二行。
"""

from __future__ import annotations

import json
import re

from app.memory.bot_aliases import self_names
from typing import TYPE_CHECKING, Any

from app.memory.rel_state import update_person_rel_state

if TYPE_CHECKING:  # pragma: no cover
    from app.db.sqlite import Database

FOLLOWUP_WINDOW_MS = 180_000  # 我发言后 3 分钟内的人类反应才算数

# 负向信号（「滚」排除 摇滚/滚动/滚筒/滚烫/圆滚 等常见正常词）
_AI_PUSHBACK_RE = re.compile(
    r"人机|像\s*bot|太抽象|别说了|闭嘴|(?<![摇圆翻打滚])滚(?!动|筒|烫|珠|轮|雪球|来|去|入|落|石)|有病|烦死|答非所问|听不懂人话",
    re.IGNORECASE,
)
_CORRECTION_RE = re.compile(r"你错了|记错了|瞎说|乱说|胡说|不是[，,]?我是说|根本没这回事|哪来的")
_CONFUSION_RE = re.compile(r"^[?？\s]+$|啥意思|何意味|什么意思")

# 正向信号
_WARM_RE = re.compile(r"哈哈|笑死|草|乐|好耶|贴贴|谢谢|谢了|懂我|确实|神了|爱了|666|牛")

# 道别/收尾不算「冷场」：说完晚安没人接话是正常的
_FAREWELL_RE = re.compile(r"晚安|拜拜|先溜|睡了|回见")

# 群聊归因：这些标记说明这句话是冲着「别人」说的，不是对机器人的反馈。
_AT_TAG_RE = re.compile(r"\[@([^\]\n]{1,32})\]")
_QUOTE_TAG_RE = re.compile(r"\[引用:\s*([^\s:\]\|]{1,24})")
# 机器人自己的称呼：命中这些就还算是「在跟我说」。
_DEFAULT_BOT_NAMES = frozenset({"我"})
# 这些 target_person_id 不是「某个真人」，不能当摩擦归责对象（大小写不敏感）。
_TARGET_PID_SKIP = frozenset({"", "SELF", "UNKNOWN", "group", "all"})
_TARGET_PID_SKIP_LOWER = frozenset(p.lower() for p in _TARGET_PID_SKIP)

# 剥掉结构化标记后的「净文本」：只有标记不算说话
_STRUCT_TAG_RE = re.compile(r"\[(?:图片|引用|@|QQ表情|动画表情)[^\]\n]{0,80}\]")
_MEDIA_MARKERS = ("[QQ表情:", "[图片:", "[动画表情")
_NEGATIVE_EMOJI = ("[QQ表情:发怒]", "[QQ表情:生气]")

WEIGHTS = {
    "ai_pushback": -0.65,
    "correction": -0.55,
    "confusion": -0.30,
    "cold_drop": -0.25,
    "laughter_or_warm": 0.35,
    "substantive_reply": 0.25,
    "multi_turn_engaged": 0.25,
    "reaction_media": 0.10,
}

# 高预测误差阈值：复盘优先挑这些回合（真实翻车 / 真实高光）
HIGH_ERROR_THRESHOLD = 0.40


def _net_text(text: str) -> str:
    return _STRUCT_TAG_RE.sub("", str(text or "")).strip()


def _is_countable(msg: dict[str, Any]) -> bool:
    """这条后续消息算不算「有人真的接了我的话」。"""
    if msg.get("is_self"):
        return False
    raw = str(msg.get("content_text") or "")
    if not raw.strip():
        return False
    return bool(_net_text(raw)) or any(m in raw for m in _MEDIA_MARKERS)


def _clamp(score: float) -> float:
    return round(max(-1.0, min(1.0, score)), 3)


def score_followup_window(
    *,
    bot_text: str,
    followups: list[dict[str, Any]],
    trigger_type: str = "",
    window_ms: int = FOLLOWUP_WINDOW_MS,
) -> dict[str, Any]:
    """根据发言后 window_ms 内真实人类后续消息，确定性计算社交结果分。

    返回四件套：outcome_score / outcome_label / signals / followup_count。无状态、无 IO。
    """
    rows = [dict(m) for m in (followups or []) if _is_countable(m)]
    count = len(rows)

    signals: list[str] = []

    def _hit(name: str) -> None:
        if name not in signals:
            signals.append(name)

    pushed_back = corrected = confused = substantive = False

    for m in rows:
        raw = str(m.get("content_text") or "")
        net = _net_text(raw)
        bad = bool(_AI_PUSHBACK_RE.search(net)) or bool(_CORRECTION_RE.search(net))
        if _AI_PUSHBACK_RE.search(net):
            pushed_back = True
            _hit("ai_pushback")
        if _CORRECTION_RE.search(net):
            corrected = True
            _hit("correction")
        if _CONFUSION_RE.search(net) and not _WARM_RE.search(raw):
            confused = True
            _hit("confusion")
        if not bad and len(net) >= 6:
            substantive = True
        if _WARM_RE.search(raw):
            _hit("laughter_or_warm")
        if any(mk in raw for mk in _MEDIA_MARKERS) and not any(neg in raw for neg in _NEGATIVE_EMOJI):
            if not bad:
                _hit("reaction_media")

    if substantive:
        _hit("substantive_reply")

    if count >= 2 and not (pushed_back or corrected):
        _hit("multi_turn_engaged")

    # 冷场：我说完，3 分钟内一条人类消息都没有，而这句话本来是「没人理也要说」的类型。
    if count == 0 and str(trigger_type or "") in ("heartflow_tick", "followup", "proactive"):
        if not _FAREWELL_RE.search(str(bot_text or "")):
            _hit("cold_drop")

    score = _clamp(sum(WEIGHTS[s] for s in signals if s in WEIGHTS))

    if score <= -0.45 or pushed_back or corrected:
        label = "friction"
    elif score <= -0.20 and confused:
        label = "confused"
    elif "cold_drop" in signals and count == 0:
        label = "cold_drop"
    elif score >= 0.50:
        label = "warm"
    elif score >= 0.20:
        label = "engaged"
    else:
        label = "neutral"

    return {
        "outcome_score": score,
        "outcome_label": label,
        "signals": signals,
        "followup_count": count,
    }


def _mentions_bot(text: str, bot_names: frozenset[str] | set[str]) -> bool:
    """这句话里有没有 [@我] / [@机器人名] 这种直接冲机器人的指向。"""
    for name in _AT_TAG_RE.findall(str(text or "")):
        if str(name).strip().lower() in bot_names:
            return True
    return False


def _filter_group_followups(
    followups: list[dict[str, Any]],
    *,
    stream_id: str,
    bot_names: frozenset[str] | set[str] | None = None,
) -> list[dict[str, Any]]:
    """群聊里剔掉「冲别人说的」消息，别把甲骂乙算成甲骂机器人。

    私聊/网页（非 qq:group: 窗口）原样返回：一对一窗口里每句话都是对我说的话。
    判定顺序：@ 机器人 > @ 别人 > 引用别人（且本条没 @ 机器人）。
    """
    from app.memory.scopes import scope_is_group

    rows = [m for m in (followups or []) if isinstance(m, dict)]
    if not scope_is_group(stream_id):
        return rows
    names = {
        str(n).strip().lower()
        for n in ((bot_names if bot_names is not None else (*_DEFAULT_BOT_NAMES, *self_names())))
        if str(n).strip()
    }
    kept: list[dict[str, Any]] = []
    for m in rows:
        raw = str(m.get("content_text") or "")
        if m.get("is_at_bot") or "[@我]" in raw:
            kept.append(m)
            continue
        at_names = _AT_TAG_RE.findall(raw)
        if at_names:
            if _mentions_bot(raw, names):
                kept.append(m)
            # 只 @ 了别人（一个都没命中机器人）：这条不是给我的反馈，剔除
            continue
        quote = _QUOTE_TAG_RE.search(raw)
        if quote and _quote_points_to_other_person(str(quote.group(1)), names):
            continue
        kept.append(m)
    return kept


def _quote_points_to_other_person(target: str, bot_names: frozenset[str] | set[str]) -> bool:
    """引用标记指向的是「别人」吗？

    线上真实格式是 [引用:ob_123 (昵称) “原话”]，compaction 还会写出 [引用: “原话片段”]：
    id/片段本身无法判断方向，宁可按「可能是给我的反馈」保留——否则群里每条带引用的发言
    都会被剔掉，社交反馈会被系统性地少记（反而制造假冷场）。
    只有明确的昵称形态（[引用:乙]）才按 bot_names 判方向。
    """
    t = str(target or "").strip().lower()
    if not t or t in bot_names:
        return False
    if t.startswith(("ob_", "img_", "pid_", "self_", "poke_", "prv_")) or t.isdigit():
        return False
    if t[0] in "\u201c\u201d\"'「『":
        return False
    return True


def _find_friction_actor(followups: list[dict[str, Any]]) -> str:
    """谁真的在骂/纠正机器人：已过滤队列里第一条负向信号消息的作者。

    摩擦必须挂到「实际开火的人」头上，而不是盲取说话对象——否则甲骂乙、锅归丙。
    只扫剥掉 [引用:...] / [@...] 后的净文本，避免「引用别人的骂人话劝架」反被当成开火者。
    """
    for m in followups or []:
        if not isinstance(m, dict):
            continue
        net = _net_text(str(m.get("content_text") or ""))
        if not net:
            continue
        if _AI_PUSHBACK_RE.search(net) or _CORRECTION_RE.search(net):
            pid = str(m.get("person_id") or "")
            if pid:
                return pid
    return ""


def _planner_target_info(planner_out: str) -> tuple[str, str]:
    """从 planner_out 的 JSON 里取模型声明的说话对象 (target_person_id, reply_to_msg_id)。"""
    raw = str(planner_out or "").strip()
    if not raw:
        return "", ""
    parsed: Any = None
    try:
        from app.llm.gateway import extract_json_object

        parsed = extract_json_object(raw)
    except Exception:
        parsed = None
    if not isinstance(parsed, dict):
        try:
            parsed = json.loads(raw)
        except Exception:
            return "", ""
    if not isinstance(parsed, dict):
        return "", ""

    def _pick(value: Any) -> str:
        pid = str(value or "").strip()
        if not pid or pid.lower() in _TARGET_PID_SKIP_LOWER:
            return ""
        return pid

    def _pick_msg(value: Any) -> str:
        mid = str(value or "").strip()
        return mid if mid and not mid.startswith("#") else ""

    target_pid = _pick(parsed.get("target_person_id"))
    reply_to = _pick_msg(parsed.get("to") or parsed.get("reply_to_msg_id"))

    speech_plan = parsed.get("speech_plan")
    if isinstance(speech_plan, dict):
        target_pid = target_pid or _pick(speech_plan.get("target_person_id"))
        reply_to = reply_to or _pick_msg(speech_plan.get("reply_to_msg_id") or speech_plan.get("to"))

    for key in ("reply_plans", "replies"):
        arr = parsed.get(key)
        if isinstance(arr, list) and arr and isinstance(arr[0], dict):
            target_pid = target_pid or _pick(arr[0].get("target_person_id"))
            reply_to = reply_to or _pick_msg(arr[0].get("to") or arr[0].get("reply_to_msg_id"))
    return target_pid, reply_to


def _planner_target_person_id(planner_out: str) -> str:
    """从 planner_out 的 JSON 里取模型自己声明的说话对象（Tier 1）。"""
    return _planner_target_info(planner_out)[0]


async def _target_person_id(
    db: "Database",
    *,
    stream_id: str,
    trace_ts: int,
    followups: list[dict[str, Any]],
    planner_out: str = "",
    trigger_msg_id: str = "",
) -> str:
    """这轮我在跟谁说话：三级解析，越明确的证据越优先。

    Tier 1a 模型自己写下的 target_person_id；
    Tier 1b 模型在纯文本协议里显式回复的 [to:#N] -> msg_id 对应作者；
    Tier 2 真正触发这一轮的那条消息的作者（有消息号就不会错）；
    Tier 3 兜底：发言前 60s 内最后一位人类发言人 → 过滤后的后续消息首位作者。
    """
    from_planner, reply_to_mid = _planner_target_info(planner_out)
    if from_planner:
        return from_planner

    if reply_to_mid:
        row = await db.fetchone(
            "SELECT person_id FROM raw_messages WHERE msg_id = ? AND is_self = 0 LIMIT 1",
            (reply_to_mid,),
        )
        if row and row.get("person_id"):
            return str(row["person_id"])

    trig = str(trigger_msg_id or "").strip()
    if trig:
        row = await db.fetchone(
            "SELECT person_id FROM raw_messages WHERE msg_id = ? AND is_self = 0 LIMIT 1",
            (trig,),
        )
        if row and row.get("person_id"):
            return str(row["person_id"])

    row = await db.fetchone(
        """SELECT person_id FROM raw_messages
           WHERE stream_id = ? AND is_self = 0 AND created_at >= ? AND created_at <= ?
           ORDER BY created_at DESC, rowid DESC LIMIT 1""",
        (stream_id, max(0, trace_ts - 60_000), trace_ts),
    )
    if row and row.get("person_id"):
        return str(row["person_id"])
    for m in followups:
        pid = str(m.get("person_id") or "")
        if pid:
            return pid
    return ""


# QQ 功能/游戏机器人常见固定模板特征（用于识别未手动标注 relationship='bot' 的群内工具/猜谜机器人，
# 既避免把它记进人际关系态 person_rel_state，也让主脑清楚对方是机器人、可随时自己选 silent 收手）
_BOT_TEMPLATE_MSG_RE = re.compile(
    r"(?:"
    r"还没有进行中的对局"
    r"|本群共享一局"
    r"|还剩\s*\d+\s*次机会"
    r"|本局结束[，,]?\s*答案是"
    r"|猜中了[！!]?\s*答案就是"
    r"|需要\s*@\s*我才会回应"
    r"|不带\s*@\s*的消息不会理会"
    r"|点蓝字填入输入框"
    r"|发\s*/结束\s*可揭晓"
    r"|抓到一只新猪猪"
    r"|今天已经抽过了"
    r"|累计抽猪"
    r"|不需要@就可以玩"
    r"|幽幽子菜单"
    r"|主人大人开播了"
    r"|主人大人下播了"
    r")"
)

# QQ reply text embeds the quoted original ahead of the actual reply. Matching that
# prefix would misclassify a human replying to a bot template as the bot itself.
_BOT_QUOTE_PREFIX_RE = re.compile(
    r"^\[引用:(?P<qid>[^\]\s“\"']+)(?:\s*\([^)\]]+\))?(?:\s*[“\"'](?P<snippet>.*?)[”\"'])?\]\s*",
    re.DOTALL,
)


def looks_like_bot_template_message(text: str) -> bool:
    s = str(text or "").strip()
    while True:
        m = _BOT_QUOTE_PREFIX_RE.match(s)
        if not m:
            break
        s = s[m.end() :].strip()
    return bool(s and _BOT_TEMPLATE_MSG_RE.search(s))


async def evaluate_pending_outcomes(
    db: "Database",
    *,
    now_ms: int | None = None,
    min_age_ms: int = FOLLOWUP_WINDOW_MS,
    max_age_ms: int = 48 * 3_600_000,
    limit: int = 20,
    bot_person_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    """给「已经说满 3 分钟、但还没评过」的发言补评分。返回本次新写入的行。"""
    import time as _time

    now = int(now_ms if now_ms is not None else _time.time() * 1000)
    known_bot_pids: set[str] = {str(x) for x in (bot_person_ids or ()) if x}
    if bot_person_ids is None:
        try:
            bot_rows = await db.fetchall(
                "SELECT person_id FROM persons WHERE LOWER(COALESCE(relationship, '')) = 'bot'"
            )
            for br in bot_rows or []:
                pid = str(br.get("person_id") or "").strip()
                if pid:
                    known_bot_pids.add(pid)
        except Exception:
            pass
    rows = await db.fetchall(
        """SELECT trace_id, stream_id, trigger_type, trigger_msg_id, planner_out,
                  expressor_out, used_refs, created_at
           FROM thought_traces
           WHERE decision = 'spoke'
             AND stream_id NOT LIKE 'autonomy:%'
             AND created_at BETWEEN ? AND ?
             AND trace_id NOT IN (SELECT trace_id FROM turn_outcomes)
           ORDER BY created_at ASC LIMIT ?""",
        (now - int(max_age_ms), now - int(min_age_ms), max(1, int(limit))),
    )

    written: list[dict[str, Any]] = []
    for tr in rows:
        sid = str(tr.get("stream_id") or "")
        ts = int(tr.get("created_at") or 0)
        if not sid or ts <= 0:
            continue
        # 窗口截止点：最多看发言后 180s，且在同流下一次机器人发言前截断，避免连续发言重复吃同一段人类刷屏
        next_tr = await db.fetchone(
            """SELECT MIN(created_at) AS next_ts FROM thought_traces
               WHERE stream_id = ? AND decision = 'spoke' AND created_at > ? AND created_at < ?""",
            (sid, ts, ts + FOLLOWUP_WINDOW_MS),
        )
        next_ts = int((next_tr or {}).get("next_ts") or 0)
        window_end = min(ts + FOLLOWUP_WINDOW_MS, next_ts) if next_ts > ts else (ts + FOLLOWUP_WINDOW_MS)
        follows = await db.fetchall(
            """SELECT msg_id, person_id, sender_name, is_self, is_at_bot, content_text, created_at
               FROM raw_messages
               WHERE stream_id = ? AND is_self = 0 AND created_at > ? AND created_at <= ?
               ORDER BY created_at ASC, rowid ASC LIMIT 50""",
            (sid, ts, window_end),
        )
        turn_bot_pids: set[str] = set(known_bot_pids)
        for f in follows:
            fpid = str(f.get("person_id") or "")
            if fpid and looks_like_bot_template_message(str(f.get("content_text") or "")):
                turn_bot_pids.add(fpid)
        if tr.get("trigger_msg_id"):
            try:
                trig_row = await db.fetchone(
                    "SELECT person_id, content_text FROM raw_messages WHERE stream_id = ? AND msg_id = ? LIMIT 1",
                    (sid, str(tr.get("trigger_msg_id") or "")),
                )
                if trig_row and looks_like_bot_template_message(str(trig_row.get("content_text") or "")):
                    tpid = str(trig_row.get("person_id") or "")
                    if tpid:
                        turn_bot_pids.add(tpid)
            except Exception:
                pass
        if turn_bot_pids:
            follows = [f for f in follows if str(f.get("person_id") or "") not in turn_bot_pids]
        # 群聊里先剔掉「冲着别人说」的发言：热闹群中甲骂乙不该记成甲骂机器人。
        follow_dicts = _filter_group_followups([dict(f) for f in follows], stream_id=sid)

        scored = score_followup_window(
            bot_text=str(tr.get("expressor_out") or ""),
            followups=follow_dicts,
            trigger_type=str(tr.get("trigger_type") or ""),
        )
        # 摩擦归责：谁真的开火就算谁的账，别把锅扣在「原本的说话对象」头上。
        critic_pid = _find_friction_actor(follow_dicts) if scored["outcome_label"] == "friction" else ""
        target = await _target_person_id(
            db,
            stream_id=sid,
            trace_ts=ts,
            followups=follow_dicts,
            planner_out=str(tr.get("planner_out") or ""),
            trigger_msg_id=str(tr.get("trigger_msg_id") or ""),
        )
        recorded_target = target or critic_pid
        rel_pid = critic_pid or target
        cur = await db.execute(
            """INSERT OR IGNORE INTO turn_outcomes
               (trace_id, stream_id, target_person_id, trigger_type, outcome_score, outcome_label,
                signals_json, followup_count, used_refs_json, evaluated_at, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                str(tr.get("trace_id") or ""),
                sid,
                recorded_target,
                str(tr.get("trigger_type") or ""),
                float(scored["outcome_score"]),
                str(scored["outcome_label"]),
                json.dumps(scored["signals"], ensure_ascii=False),
                int(scored["followup_count"]),
                str(tr.get("used_refs") or "[]"),
                now,
                ts,
            ),
        )
        if cur.rowcount:
            written.append(
                {
                    "trace_id": str(tr.get("trace_id") or ""),
                    "stream_id": sid,
                    "target_person_id": recorded_target,
                    "created_at": ts,
                    **scored,
                }
            )
            # 反馈联动：把这条新评分合进「这个人 × 这个窗口」的轻量关系态。
            # 只在本条真写进 turn_outcomes 之后做，重复评估不会二次累积；
            # 群内功能/游戏机器人不写入人际关系态，避免把猜谜机器人记成「熟络好聊」。
            if rel_pid and rel_pid not in turn_bot_pids:
                try:
                    await update_person_rel_state(
                        db,
                        person_id=rel_pid,
                        stream_id=sid,
                        outcome_score=float(scored["outcome_score"]),
                        outcome_label=str(scored["outcome_label"]),
                        # 锚在「发言当时」而不是「评估当时」：首次上线会回填近 48h 的历史评分，
                        # 若按 now 记，两天前的一次翻车会在重启瞬间变成「刚刚」并被当成热摩擦。
                        now_ms=ts,
                    )
                except Exception:
                    pass
    return written
