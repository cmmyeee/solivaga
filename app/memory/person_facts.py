"""Slot facts, visibility gating, and fact revisions for PersonStore."""
from __future__ import annotations

import json
import re
import time
import uuid
from typing import Any

from app.schemas import PersonFact, PersonRecord
from .bot_aliases import AliasRegex, self_names
from .scopes import CATEGORY_CAPS, normalize_visibility, visibility_clause
from .person_fact_rules import (
    _FACT_CATEGORIES as _FACT_CATEGORIES,
    _SINGLE_VALUE_SLOTS as _SINGLE_VALUE_SLOTS,
    _MULTI_VALUE_PREFIXES as _MULTI_VALUE_PREFIXES,
    _SLOT_ID_MAX as _SLOT_ID_MAX,
    _SLOT_SUFFIX_MAX as _SLOT_SUFFIX_MAX,
    _CLAUSE_CUT_RE as _CLAUSE_CUT_RE,
    _BOT_RULE_RE as _BOT_RULE_RE,
    _OTHER_BOT_SLOT_RE as _OTHER_BOT_SLOT_RE,
    _OTHER_BOT_CONTENT_RE as _OTHER_BOT_CONTENT_RE,
    _OTHER_BOT_RULE_RE as _OTHER_BOT_RULE_RE,
    _DEBUG_COMPLAINT_RE as _DEBUG_COMPLAINT_RE,
    _POLLUTED_GIST_RE as _POLLUTED_GIST_RE,
    _TRIVIAL_FACT_RE as _TRIVIAL_FACT_RE,
    _CORE_FACT_TAGS as _CORE_FACT_TAGS,
    _ALL_FACT_TAGS as _ALL_FACT_TAGS,
    _FACT_TAG_RE as _FACT_TAG_RE,
    _FACT_COUNT_RE as _FACT_COUNT_RE,
    _LEAD_FILLER_RE as _LEAD_FILLER_RE,
    _LEAD_VERB_RE as _LEAD_VERB_RE,
    is_polluted_short_gist as is_polluted_short_gist,
    is_polluted_person_fact as is_polluted_person_fact,
    _parse_fact_entry as _parse_fact_entry,
    _format_fact_entry as _format_fact_entry,
    _is_cross_bot_noise as _is_cross_bot_noise,
    clean_person_aliases as clean_person_aliases,
    _derive_slot_suffix as _derive_slot_suffix,
    _trim_slot_text as _trim_slot_text,
    _canonical_multi_prefix as _canonical_multi_prefix,
    normalize_slot_key as normalize_slot_key,
)

class PersonFactsMixin:
    """Fact-slot methods mixed into PersonStore."""
    @staticmethod
    def _row_to_fact(row: dict[str, Any]) -> PersonFact:
        try:
            msg_ids = json.loads(row.get("source_msg_ids_json") or "[]")
            if not isinstance(msg_ids, list):
                msg_ids = []
        except Exception:
            msg_ids = []
        return PersonFact(
            fact_id=str(row["fact_id"]),
            person_id=str(row["person_id"]),
            category=str(row.get("category") or "preference"),
            slot_key=str(row.get("slot_key") or ""),
            content=str(row.get("content") or ""),
            visibility=str(row.get("visibility") or "global"),
            source_stream=str(row.get("source_stream") or ""),
            addressee_scope=str(row.get("addressee_scope") or ""),
            confidence=float(row.get("confidence") or 0.0),
            evidence_count=int(row.get("evidence_count") or 1),
            status=str(row.get("status") or "tentative"),
            is_banter=bool(row.get("is_banter")),
            valid_from=int(row.get("valid_from") or 0),
            expires_at=(int(row["expires_at"]) if row.get("expires_at") is not None else None),
            superseded_by=row.get("superseded_by"),
            source_msg_ids=[str(x) for x in msg_ids],
            legacy=int(row.get("legacy") or 0),
            created_at=int(row.get("created_at") or 0),
            updated_at=int(row.get("updated_at") or 0),
        )

    async def upsert_fact(
        self,
        *,
        person_id: str,
        category: str,
        slot_key: str,
        content: str,
        visibility: str,
        source_stream: str = "",
        addressee_scope: str = "",
        confidence: float = 0.75,
        is_banter: bool = False,
        source_msg_ids: list[str] | None = None,
        expires_at: int | None = None,
        now_ms: int | None = None,
        require_corroboration: bool = False,
        require_manual_confirm: bool = False,
    ) -> str | None:
        """写一条分槽事实：玩梗/低置信只落 tentative；开启 require_manual_confirm 时（如群聊中置信推断），
        不靠群内反复玩梗自动转正，等待主人 WebUI 一键确认；开启 require_corroboration 时跨线程第 2 次印证晋升。"""
        now = int(now_ms or time.time() * 1000)
        pid = str(person_id or "").strip()
        cat = str(category or "").strip().lower()
        if not pid or cat not in _FACT_CATEGORIES:
            return None
        body = re.sub(r"\s+", " ", str(content or "")).strip()[:120]
        if len(body) < 3:
            return None
        slot = normalize_slot_key(cat, slot_key, body)
        if not slot:
            return None
        # 包在事务里，防止并发写入同槽位时 UPDATE superseded 后 INSERT 撞唯一索引丢掉旧事实
        async with self.db.transaction():
            vis = normalize_visibility(visibility)
            same_slot_cats = await self.db.fetchall(
                "SELECT DISTINCT category FROM person_facts WHERE person_id = ? AND slot_key = ? "
                "AND visibility = ? AND status IN ('confirmed', 'tentative') AND legacy = 0",
                (pid, slot, vis),
            )
            if len(same_slot_cats) == 1:
                existing_cat = str(same_slot_cats[0]["category"])
                if existing_cat != cat and "temporary_state" not in (existing_cat, cat):
                    if not (existing_cat == "identity" and vis != "global"):
                        cat = existing_cat
            addr = str(addressee_scope or "").strip().upper()[:24]

            # 归因与污点门禁（第二道，独立于 Prompt）：对别的机器人的规则与调试元抱怨绝不落进真人档案
            if is_polluted_person_fact(cat, slot, body, addr, require_self_for_bot_meta=False):
                return None

            exists = await self.db.fetchone("SELECT 1 AS ok FROM persons WHERE person_id = ?", (pid,))
            if not exists:
                return None

            try:
                conf = float(confidence)
            except (TypeError, ValueError):
                conf = 0.75
            if conf != conf or conf in (float("inf"), float("-inf")):
                conf = 0.75
            conf = max(0.0, min(1.0, conf))
            banter = bool(is_banter) or conf < 0.45
            is_confirmed_candidate = (not banter) and conf >= 0.7
            exp_at = int(expires_at) if expires_at is not None else None
            if cat == "temporary_state" and exp_at is None:
                # 短期状态没 TTL 就永远不会过期，等于把“下周考科目三”记成长期身份
                exp_at = now + 7 * 86_400_000

            unified_identity = (
                cat == "identity" and not vis.startswith("private:") and vis != "owner_only"
            )
            if unified_identity:
                vis = "global"
                existing_rows = await self.db.fetchall(
                    "SELECT * FROM person_facts WHERE person_id = ? AND category = ? AND slot_key = ? "
                    "AND visibility NOT LIKE 'private:%' AND visibility != 'owner_only' "
                    "AND status IN ('confirmed', 'tentative') AND legacy = 0",
                    (pid, cat, slot),
                )
            else:
                existing_rows = await self.db.fetchall(
                    "SELECT * FROM person_facts WHERE person_id = ? AND category = ? AND slot_key = ? "
                    "AND visibility = ? AND status IN ('confirmed', 'tentative') AND legacy = 0",
                    (pid, cat, slot, vis),
                )
            existing_conf = next((r for r in existing_rows if str(r.get("status")) == "confirmed"), None)
            existing_tent = next((r for r in existing_rows if str(r.get("status")) == "tentative"), None)

            promoted_evidence = 1
            exact_same_conf = bool(
                existing_conf is not None and str(existing_conf.get("content") or "").strip() == body
            )
            if require_manual_confirm and not exact_same_conf:
                return await self._insert_tentative(
                    pid, cat, slot, body, vis, source_stream, addr, conf, banter,
                    source_msg_ids, exp_at, now,
                )
            if require_corroboration and is_confirmed_candidate and conf < 0.90 and not exact_same_conf:
                if existing_tent is None:
                    return await self._insert_tentative(
                        pid, cat, slot, body, vis, source_stream, addr, conf, banter,
                        source_msg_ids, exp_at, now,
                    )
                promoted_evidence = max(2, int(existing_tent.get("evidence_count") or 1) + 1)

            if not is_confirmed_candidate:
                if existing_conf:
                    await self.db.execute(
                        "UPDATE person_facts SET evidence_count = evidence_count + 1, updated_at = ? "
                        "WHERE fact_id = ?",
                        (now, existing_conf["fact_id"]),
                    )
                    return str(existing_conf["fact_id"])
                return await self._insert_tentative(
                    pid, cat, slot, body, vis, source_stream, addr, min(conf, 0.5), banter,
                    source_msg_ids, exp_at, now,
                )

            if existing_conf and str(existing_conf.get("content") or "").strip() == body:
                await self.db.execute(
                    "UPDATE person_facts SET evidence_count = evidence_count + 1, "
                    "confidence = MAX(confidence, ?), updated_at = ? WHERE fact_id = ?",
                    (conf, now, existing_conf["fact_id"]),
                )
                return str(existing_conf["fact_id"])

            new_id = f"pf_{uuid.uuid4().hex[:12]}"
            for row in existing_rows:
                await self.db.execute(
                    "UPDATE person_facts SET status = 'superseded', superseded_by = ?, updated_at = ? "
                    "WHERE fact_id = ?",
                    (new_id, now, row["fact_id"]),
                )
            await self.db.execute(
                """
                INSERT INTO person_facts (
                    fact_id, person_id, category, slot_key, content, visibility, source_stream,
                    addressee_scope, confidence, evidence_count, status, is_banter, valid_from,
                    expires_at, superseded_by, source_msg_ids_json, legacy, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, 0, ?, ?)
                """,
                (
                    new_id, pid, cat, slot, body, vis, str(source_stream or ""), addr, conf,
                    promoted_evidence, "confirmed", 1 if banter else 0, now, exp_at,
                    json.dumps([str(x) for x in (source_msg_ids or [])], ensure_ascii=False),
                    now, now,
                ),
            )
            return new_id

    async def _insert_tentative(
        self,
        pid: str,
        cat: str,
        slot: str,
        body: str,
        vis: str,
        source_stream: str,
        addr: str,
        conf: float,
        banter: bool,
        source_msg_ids: list[str] | None,
        exp_at: int | None,
        now: int,
    ) -> str | None:
        async with self.db.transaction():
            dup = await self.db.fetchone(
                "SELECT fact_id FROM person_facts WHERE person_id = ? AND category = ? AND slot_key = ? "
                "AND visibility = ? AND status = 'tentative' AND content = ? AND legacy = 0",
                (pid, cat, slot, vis, body),
            )
            if dup:
                await self.db.execute(
                    "UPDATE person_facts SET evidence_count = evidence_count + 1, updated_at = ? "
                    "WHERE fact_id = ?",
                    (now, dup["fact_id"]),
                )
                return str(dup["fact_id"])
            fid = f"pf_{uuid.uuid4().hex[:12]}"
            stale = await self.db.fetchall(
                "SELECT fact_id FROM person_facts WHERE person_id = ? AND category = ? AND slot_key = ? "
                "AND visibility = ? AND status = 'tentative' AND legacy = 0",
                (pid, cat, slot, vis),
            )
            for row in stale:
                await self.db.execute(
                    "UPDATE person_facts SET status = 'superseded', superseded_by = ?, updated_at = ? "
                    "WHERE fact_id = ?",
                    (fid, now, row["fact_id"]),
                )
            await self.db.execute(
                """
                INSERT INTO person_facts (
                    fact_id, person_id, category, slot_key, content, visibility, source_stream,
                    addressee_scope, confidence, evidence_count, status, is_banter, valid_from,
                    expires_at, superseded_by, source_msg_ids_json, legacy, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'tentative', ?, ?, ?, NULL, ?, 0, ?, ?)
                """,
                (
                    fid, pid, cat, slot, body, vis, str(source_stream or ""), addr, conf,
                    1 if banter else 0, now, exp_at,
                    json.dumps([str(x) for x in (source_msg_ids or [])], ensure_ascii=False),
                    now, now,
                ),
            )
            return fid

    async def confirm_fact(self, fact_id: str, *, now_ms: int | None = None) -> dict[str, Any] | None:
        """主人手工确认一条 tentative 槽位事实，将其正式晋升为 confirmed 并软失效同槽位旧值。
        已失效/已遗忘（superseded）的旧记录拒绝复活，返回 None。"""
        fid = str(fact_id or "").strip()
        if not fid:
            return None
        now = int(now_ms or time.time() * 1000)
        async with self.db.transaction():
            row = await self.db.fetchone(
                "SELECT * FROM person_facts WHERE fact_id = ? AND legacy = 0",
                (fid,),
            )
            if not row:
                return None
            cur_st = str(row.get("status") or "")
            if cur_st == "confirmed":
                return dict(row)
            if cur_st != "tentative":
                return None
            pid = str(row["person_id"])
            cat = str(row["category"])
            slot = str(row["slot_key"])
            vis = str(row["visibility"])
            unified_identity = (
                cat == "identity" and not vis.startswith("private:") and vis != "owner_only"
            )
            if unified_identity:
                vis = "global"
                await self.db.execute(
                    "UPDATE person_facts SET status = 'superseded', superseded_by = ?, updated_at = ? "
                    "WHERE person_id = ? AND category = ? AND slot_key = ? "
                    "AND visibility NOT LIKE 'private:%' AND visibility != 'owner_only' "
                    "AND status = 'confirmed' AND fact_id != ? AND legacy = 0",
                    (fid, now, pid, cat, slot, fid),
                )
            else:
                await self.db.execute(
                    "UPDATE person_facts SET status = 'superseded', superseded_by = ?, updated_at = ? "
                    "WHERE person_id = ? AND category = ? AND slot_key = ? AND visibility = ? "
                    "AND status = 'confirmed' AND fact_id != ? AND legacy = 0",
                    (fid, now, pid, cat, slot, vis, fid),
                )
            await self.db.execute(
                "UPDATE person_facts SET status = 'confirmed', visibility = ?, is_banter = 0, "
                "confidence = MAX(confidence, 0.90), updated_at = ? WHERE fact_id = ?",
                (vis, now, fid),
            )
            updated = await self.db.fetchone("SELECT * FROM person_facts WHERE fact_id = ?", (fid,))
            return dict(updated) if updated else None

    async def forget_fact(self, fact_id: str, *, reason: str = "forgotten:manual", now_ms: int | None = None) -> bool:
        """软遗忘单条人物槽位事实（符合 status CHECK 约束，立即退出所有召回）。"""
        fid = str(fact_id or "").strip()
        if not fid:
            return False
        row = await self.db.fetchone(
            "SELECT fact_id, status FROM person_facts WHERE fact_id = ? AND legacy = 0",
            (fid,),
        )
        if not row:
            return False
        now = int(now_ms or time.time() * 1000)
        await self.db.execute(
            "UPDATE person_facts SET status = 'superseded', superseded_by = ?, updated_at = ? WHERE fact_id = ?",
            (str(reason or "forgotten:manual")[:64], now, fid),
        )
        return True

    async def apply_forgetting_decay(
        self,
        *,
        tentative_ttl_days: float = 7.0,
        confirmed_single_ttl_days: float = 21.0,
        now_ms: int | None = None,
    ) -> dict[str, int]:
        """人物槽位事实自然遗忘：清理已过期 temporary_state、久未印证的 tentative 猜测、以及长期未复现的低权重单次偏好。

        核心身份关系（category='identity'）及多次印证（evidence_count>=2）或高置信度（>=0.85）的事实长期保留。
        """
        now = int(now_ms or time.time() * 1000)
        tent_ms = int(max(1.0, float(tentative_ttl_days)) * 86_400_000)
        conf_ms = int(max(3.0, float(confirmed_single_ttl_days)) * 86_400_000)

        rows = await self.db.fetchall(
            """
            SELECT fact_id, category, slot_key, status, confidence, evidence_count, expires_at, updated_at
            FROM person_facts
            WHERE status IN ('confirmed', 'tentative') AND legacy = 0
            """
        )
        to_forget: list[tuple[str, int, str]] = []
        expired_cnt = 0
        tent_cnt = 0
        stale_cnt = 0
        for r in rows:
            fid = str(r["fact_id"])
            cat = str(r.get("category") or "")
            status = str(r.get("status") or "tentative")
            conf = float(r.get("confidence") or 0.0)
            ev = int(r.get("evidence_count") or 1)
            exp = r.get("expires_at")
            upd = int(r.get("updated_at") or 0)
            age_ms = max(0, now - upd) if upd else 0

            if exp is not None and int(exp) > 0 and int(exp) <= now:
                to_forget.append(("forgotten:expired", now, fid))
                expired_cnt += 1
                continue
            if status == "tentative":
                ttl = tent_ms if ev <= 1 else tent_ms * 2
                if upd > 0 and age_ms >= ttl:
                    to_forget.append(("forgotten:tentative_stale", now, fid))
                    tent_cnt += 1
                continue
            if (
                cat in ("preference", "taboo", "bot_meta", "personality")
                and ev <= 1
                and conf < 0.85
                and upd > 0
                and age_ms >= conf_ms
            ):
                to_forget.append(("forgotten:stale_single", now, fid))
                stale_cnt += 1

        if to_forget:
            await self.db.executemany(
                "UPDATE person_facts SET status = 'superseded', superseded_by = ?, updated_at = ? WHERE fact_id = ?",
                to_forget,
            )
        return {
            "facts_expired": expired_cnt,
            "facts_tentative_forgotten": tent_cnt,
            "facts_stale_forgotten": stale_cnt,
            "facts_forgotten": len(to_forget),
        }

    async def list_active_slots(
        self,
        person_ids: list[str],
        *,
        chat_type: str = "group",
        stream_id: str = "",
        peer_pid: str = "",
        is_owner: bool = False,
        strict_group: bool = False,
        unified: bool = True,
        now_ms: int | None = None,
        limit_per_person: int = 10,
    ) -> list[dict[str, Any]]:
        """整编前注入 Prompt 的「已有槽位」清单（按三域可见性过滤），防止模型给同一件事造新键名，同时绝不泄露私域事实。"""
        pids = [str(p) for p in dict.fromkeys(person_ids or []) if str(p).strip()]
        if not pids:
            return []
        now = int(now_ms or time.time() * 1000)
        vis_sql, vis_params = visibility_clause(
            chat_type=chat_type,
            stream_id=stream_id,
            peer_pid=peer_pid,
            is_owner=is_owner,
            strict_group=strict_group,
            unified=unified,
        )
        out: list[dict[str, Any]] = []
        for pid in pids[:8]:
            rows = await self.db.fetchall(
                f"""
                SELECT fact_id, person_id, category, slot_key, content, status, confidence
                FROM person_facts
                WHERE person_id = ? AND status IN ('confirmed', 'tentative') AND legacy = 0
                  AND (expires_at IS NULL OR expires_at > ?)
                  AND {vis_sql}
                ORDER BY CASE status WHEN 'confirmed' THEN 0 ELSE 1 END, evidence_count DESC, updated_at DESC
                LIMIT ?
                """,
                (pid, now, *vis_params, max(1, int(limit_per_person))),
            )
            # 同槽只留最强的一条（confirmed 已排在前面）：否则重复键会把这份清单挤满，
            # 模型看着一堆同义键，下一轮就更倾向于再造新键。
            seen_slots: set[tuple[str, str]] = set()
            for row in rows:
                slot = (str(row.get("category") or ""), str(row.get("slot_key") or ""))
                if slot in seen_slots:
                    continue
                seen_slots.add(slot)
                out.append(row)
        return out

    async def recall_facts_for_context(
        self,
        person_id: str,
        *,
        chat_type: str,
        stream_id: str,
        peer_pid: str = "",
        is_owner: bool = False,
        strict_group: bool = False,
        unified: bool = True,
        now_ms: int | None = None,
    ) -> list[PersonFact]:
        """按三域可见性取该人的 confirmed 事实，并按类别分桶限额（bot_meta 不再挤掉别人）。"""
        pid = str(person_id or "").strip()
        if not pid:
            return []
        now = int(now_ms or time.time() * 1000)
        vis_sql, vis_params = visibility_clause(
            chat_type=chat_type,
            stream_id=stream_id,
            peer_pid=peer_pid,
            is_owner=is_owner,
            strict_group=strict_group,
            unified=unified,
        )
        rows = await self.db.fetchall(
            f"""
            SELECT * FROM person_facts
            WHERE person_id = ? AND status = 'confirmed' AND legacy = 0
              AND (expires_at IS NULL OR expires_at > ?)
              AND {vis_sql}
            ORDER BY CASE WHEN category = 'identity' AND slot_key LIKE 'relation_to%' THEN 0 ELSE 1 END,
                     evidence_count DESC,
                     updated_at DESC
            """,
            (pid, now, *vis_params),
        )
        buckets: dict[str, int] = {}
        seen_slots: set[tuple[str, str]] = set()
        out: list[PersonFact] = []
        for r in rows:
            cat = str(r.get("category") or "")
            slot_key = str(r.get("slot_key") or "")
            if slot_key == "qq_number":
                continue
            if is_polluted_person_fact(
                cat,
                slot_key,
                str(r.get("content") or ""),
                str(r.get("addressee_scope") or ""),
                require_self_for_bot_meta=False,
            ):
                continue
            # 一个槽只回一条：可见域把同一条事实拆成"私聊可见"和"群里可见"两份存储是设计如此，
            # 但回给模型时不能重复占位，否则同一件事在 Prompt 里出现两遍、还各占一个类目名额。
            slot = (cat, slot_key)
            if slot in seen_slots:
                continue
            cap = CATEGORY_CAPS.get(cat, 1)
            if buckets.get(cat, 0) >= cap:
                continue
            seen_slots.add(slot)
            buckets[cat] = buckets.get(cat, 0) + 1
            out.append(self._row_to_fact(r))
        return out

    async def read_personality_facts(
        self,
        person_id: str,
        *,
        limit: int = 2,
        chat_type: str = "",
        stream_id: str = "",
        peer_pid: str = "",
        is_owner: bool = False,
        strict_group: bool = False,
        unified: bool = True,
    ) -> list[str]:
        """稳定性格/相处模式（category=personality），给人物块单独渲染成【性格】。

        性格事实也带可见域（私聊里提炼的只挂 private:<peer>）：不传上下文时按"最严"处理，
        只给 global —— 避免调用方漏传参数就把私聊刻画推到群里。
        """
        pid = str(person_id or "").strip()
        if not pid or limit <= 0:
            return []
        if chat_type:
            vis_sql, vis_params = visibility_clause(
                chat_type=chat_type,
                stream_id=stream_id,
                peer_pid=peer_pid,
                is_owner=is_owner,
                strict_group=strict_group,
                unified=unified,
            )
        else:
            vis_sql, vis_params = "(visibility = 'global')", []
        try:
            rows = await self.db.fetchall(
                f"SELECT slot_key, content, confidence, evidence_count FROM person_facts "
                f"WHERE person_id = ? AND category = 'personality' AND status = 'confirmed' AND legacy = 0 "
                f"AND {vis_sql} "
                f"ORDER BY evidence_count DESC, confidence DESC, updated_at DESC LIMIT ?",
                (pid, *vis_params, limit),
            )
        except Exception:
            return []
        out: list[str] = []
        for r in rows:
            body = re.sub(r"\s+", " ", str(r["content"] or "")).strip()
            if len(body) >= 4:
                out.append(f"[性格] {body}"[:90])
        return out

    async def apply_fact_operations(
        self,
        person_id: str,
        ops: list[dict[str, Any]],
        *,
        other_bot_names: set[str] | None = None,
        visibility: str = "global",
    ) -> PersonRecord | None:
        """Apply write-time CRUD operations (add / replace / delete / reinforce) with dual-track retention."""
        rec = await self.get(person_id)
        if not rec or not ops:
            return rec
        vis = str(visibility or "global").strip()
        if vis.startswith("private:") or vis == "owner_only":
            # 私域事实严禁写入无可见域列的旧 V1 profile.md
            return rec
        try:
            _, old_body = self.vault.read_markdown(rec.profile_ref, max_chars=6000)
        except FileNotFoundError:
            old_body = f"# {rec.display_name}\n\n- 极简印象: {rec.short_gist or '暂无'}\n"

        body_lines = old_body.rstrip().splitlines()
        header_lines = [ln for ln in body_lines if not ln.startswith("- ") or ln.startswith("- 极简印象:")]
        entries: list[dict[str, Any]] = []
        for ln in body_lines:
            s = ln.strip()
            if not s.startswith("- ") or s.startswith("- 极简印象:"):
                continue
            p = _parse_fact_entry(s)
            if len(p["body"]) >= 4 and not _TRIVIAL_FACT_RE.search(p["body"]):
                entries.append(p)

        def _find_match_idx(idx_val: Any, match_kw: str, probe_text: str) -> int | None:
            if isinstance(idx_val, int) and 0 <= idx_val < len(entries):
                return idx_val
            if isinstance(idx_val, str) and idx_val.strip().isdigit():
                i_val = int(idx_val.strip())
                if 0 <= i_val < len(entries):
                    return i_val
            kw = match_kw.strip().lower()
            if kw:
                for i, e in enumerate(entries):
                    if kw in e["body"].lower():
                        return i
            clean_probe = probe_text.strip()
            if len(clean_probe) >= 4:
                p_bg = {clean_probe[i : i + 2] for i in range(max(1, len(clean_probe) - 1))}
                best_i: int | None = None
                best_sim = 0.0
                for i, e in enumerate(entries):
                    eb = e["body"]
                    if clean_probe == eb:
                        return i
                    e_bg = {eb[j : j + 2] for j in range(max(1, len(eb) - 1))}
                    sim = len(p_bg & e_bg) / (len(p_bg | e_bg) or 1)
                    if sim >= 0.55 and sim > best_sim:
                        best_sim = sim
                        best_i = i
                return best_i
            return None

        changed = False
        is_human = rec.relationship != "bot"
        deleted_indices: set[int] = set()
        for raw_op in ops:
            if not isinstance(raw_op, dict):
                continue
            op = str(raw_op.get("op") or "add").strip().lower()
            tag = str(raw_op.get("tag") or "").strip()
            if tag not in _ALL_FACT_TAGS:
                tag = ""
            fact_txt = _parse_fact_entry(str(raw_op.get("fact") or ""))["body"].strip()
            if not tag:
                tag = _parse_fact_entry(str(raw_op.get("fact") or ""))["tag"]
            match_kw = str(raw_op.get("match") or raw_op.get("target") or "").strip()
            idx_raw = raw_op.get("idx")

            if op == "delete":
                hit = _find_match_idx(idx_raw, match_kw or fact_txt, fact_txt)
                if hit is not None and hit not in deleted_indices:
                    deleted_indices.add(hit)
                    changed = True
                continue

            if op == "reinforce":
                hit = _find_match_idx(idx_raw, match_kw or fact_txt, fact_txt)
                if hit is not None and hit not in deleted_indices:
                    entries[hit]["count"] = int(entries[hit]["count"]) + 1
                    if tag in _CORE_FACT_TAGS and not entries[hit]["pinned"]:
                        entries[hit]["tag"] = tag
                        entries[hit]["pinned"] = True
                    changed = True
                continue

            if not fact_txt or len(fact_txt) < 4 or _TRIVIAL_FACT_RE.search(fact_txt):
                continue
            if is_human and _is_cross_bot_noise(fact_txt, other_bot_names):
                continue

            if op == "replace":
                hit = _find_match_idx(idx_raw, match_kw, fact_txt)
                if hit is not None and hit not in deleted_indices:
                    new_tag = tag or entries[hit]["tag"]
                    entries[hit] = {
                        "tag": new_tag,
                        "body": fact_txt[:120],
                        "count": 1,
                        "pinned": new_tag in _CORE_FACT_TAGS,
                    }
                    changed = True
                    continue
                # Fallback to add if match target didn't exist yet

            # op == "add" (or replace miss)
            sim_idx = _find_match_idx(None, "", fact_txt)
            if sim_idx is not None and sim_idx not in deleted_indices:
                entries[sim_idx]["count"] = int(entries[sim_idx]["count"]) + 1
                if tag in _CORE_FACT_TAGS and not entries[sim_idx]["pinned"]:
                    entries[sim_idx]["tag"] = tag
                    entries[sim_idx]["pinned"] = True
                changed = True
            else:
                entries.append({
                    "tag": tag,
                    "body": fact_txt[:120],
                    "count": 1,
                    "pinned": tag in _CORE_FACT_TAGS,
                })
                changed = True

        if not changed:
            return rec

        entries = [e for i, e in enumerate(entries) if i not in deleted_indices]
        core_items = [e for e in entries if e["pinned"]][-10:]
        general_items = [e for e in entries if not e["pinned"]][-10:]
        final_lines = [
            _format_fact_entry(e["body"], tag=e["tag"], count=e["count"])
            for e in [*core_items, *general_items]
        ]
        detail_body = "\n".join(header_lines + final_lines) + "\n"
        rec.updated_at = int(time.time() * 1000)
        await self.db.execute("UPDATE persons SET updated_at = ? WHERE person_id = ?", (rec.updated_at, person_id))
        self._sync_person_markdown(rec, detail_notes=detail_body)
        return rec

    async def revise_v2_fact(
        self,
        person_id: str,
        *,
        action: str,
        fact_tag: str = "",
        old_match: str = "",
        new_text: str = "",
        visibility: str = "global",
        source_stream: str = "",
        fact_id: str = "",
    ) -> dict[str, Any]:
        """在 V2 SQLite `person_facts` 上执行主动增/改/删（让主脑怀疑旧性格/标签时修改立即生效）。"""
        pid = str(person_id or "").strip()
        act = str(action or "add").strip().lower()
        if not pid:
            return {"ok": False, "changed": 0}

        tag_map: dict[str, tuple[str, str]] = {
            "性格": ("personality", "trait"),
            "身份": ("identity", "role_identity"),
            "称呼": ("bot_meta", "nickname_for_bot"),
            "规则": ("bot_meta", "reply_tone_pref"),
            "禁忌": ("taboo", "sensitive_topic"),
            "偏好": ("preference", "interest"),
            "特征": ("preference", "interest"),
        }
        mapped_cat, mapped_slot = tag_map.get(str(fact_tag or "").strip(), ("", ""))
        probe = str(old_match or "").strip()
        body = str(new_text or "").strip()[:120]

        # 人物画像只有一份真相：修订匹配该人的所有可见副本，不能只改当前窗口那一份
        # 而留下别的群/私聊继续用旧说法。补丁会按原 visibility 分别落库，不扩域。
        rows = await self.db.fetchall(
            """SELECT fact_id, category, slot_key, content, visibility
               FROM person_facts
               WHERE person_id = ? AND status IN ('confirmed', 'tentative') AND legacy = 0
               ORDER BY updated_at DESC LIMIT 40""",
            (pid,),
        )

        def _match_rows(needle: str, cat_hint: str, fid_hint: str = "") -> list[dict[str, Any]]:
            if not rows:
                return []
            if fid_hint:
                return [r for r in rows if str(r.get("fact_id") or "") == fid_hint]
            scoped = [r for r in rows if (not cat_hint or str(r.get("category") or "") == cat_hint)]
            pool = scoped if cat_hint else list(rows)
            if not pool:
                return []
            q = needle.strip().lower()
            if not q:
                # 仅在明确指定单类且该类目前只有单一槽位时，允许不写 old_match 直接替换
                distinct_slots = {(str(r.get("category") or ""), str(r.get("slot_key") or "")) for r in pool}
                return pool if (cat_hint and len(distinct_slots) == 1) else []
            hits = [
                r
                for r in pool
                if q in str(r.get("content") or "").lower() or q in str(r.get("slot_key") or "").lower()
            ]
            if hits:
                return hits
            if len(q) >= 3:
                q_bg = {q[i : i + 2] for i in range(len(q) - 1)}
                scored: list[tuple[float, dict[str, Any]]] = []
                for r in pool:
                    c = str(r.get("content") or "").lower()
                    if len(c) < 2:
                        continue
                    c_bg = {c[i : i + 2] for i in range(len(c) - 1)}
                    sim = len(q_bg & c_bg) / (len(q_bg | c_bg) or 1)
                    if sim >= 0.35:
                        scored.append((sim, r))
                scored.sort(key=lambda x: x[0], reverse=True)
                if scored:
                    return [scored[0][1]]
            return []

        def _ambiguous_error(targets: list[dict[str, Any]]) -> dict[str, Any] | None:
            """命中多个不同基础槽位，或同一可见域内命中多条不同子槽位事实时，拒绝宽泛批量改删并返回候选 fact_id。"""
            if len(targets) <= 1:
                return None
            distinct_base_slots = {
                (str(r.get("category") or ""), str(r.get("slot_key") or "").split(":", 1)[0])
                for r in targets
            }
            per_vis_slots: dict[str, set[str]] = {}
            for r in targets:
                v = str(r.get("visibility") or "")
                per_vis_slots.setdefault(v, set()).add(str(r.get("slot_key") or ""))
            same_vis_multi_slot = any(len(slots) > 1 for slots in per_vis_slots.values())
            if len(distinct_base_slots) <= 1 and not same_vis_multi_slot:
                return None
            return {
                "ok": False,
                "changed": 0,
                "ambiguous": True,
                "error": "匹配到多条不同槽位事实，拒绝批量改删；请传精确 fact_id 或指定更具体的 fact_tag / old_fact_match。",
                "candidates": [
                    {
                        "fact_id": str(r.get("fact_id") or ""),
                        "category": str(r.get("category") or ""),
                        "slot_key": str(r.get("slot_key") or ""),
                        "visibility": str(r.get("visibility") or ""),
                        "content": str(r.get("content") or "")[:60],
                    }
                    for r in targets[:6]
                ],
            }

        target_fid = str(fact_id or "").strip()

        if act == "delete":
            targets = _match_rows(probe or body, mapped_cat, target_fid)
            amb = _ambiguous_error(targets)
            if amb is not None:
                return amb
            deleted = 0
            for r in targets:
                if await self.forget_fact(str(r["fact_id"]), reason="forgotten:revised_by_self"):
                    deleted += 1
            return {"ok": True, "changed": deleted, "action": "delete"}

        if act == "replace":
            if not body:
                return {"ok": False, "changed": 0}
            targets = _match_rows(probe, mapped_cat, target_fid)
            amb = _ambiguous_error(targets)
            if amb is not None:
                return amb
            chosen_cat = str(targets[0]["category"]) if targets else (mapped_cat or "preference")
            chosen_slot = str(targets[0]["slot_key"]) if targets else (mapped_slot or "interest")
            # 仅同步同一 (category, slot_key) 下的各可见域副本（不跨槽位批量覆盖）：
            # 私有/owner_only identity 事实保持原可见域不扩域；非私有的群聊/公开 identity 修订按槽位与 upsert_fact 一致归一为 global，
            # 保证 updated_scopes 返回值与 SQLite 实际落库域严格一致。
            new_scopes = list(dict.fromkeys(str(r["visibility"]) for r in targets if r.get("visibility")))
            if not new_scopes:
                new_scopes = [normalize_visibility(visibility)]
            if chosen_cat == "identity":
                new_scopes = list(
                    dict.fromkeys(
                        s if (s.startswith("private:") or s == "owner_only") else "global"
                        for s in new_scopes
                    )
                )
            # Insert/validate first, retire old rows only after a replacement really exists (single transaction).
            new_ids: list[str] = []
            retired = 0
            async with self.db.transaction():
                for scope_vis in new_scopes:
                    fid = await self.upsert_fact(
                        person_id=pid,
                        category=chosen_cat,
                        slot_key=chosen_slot,
                        content=body,
                        visibility=scope_vis,
                        source_stream=source_stream,
                        confidence=0.90,
                        require_corroboration=False,
                    )
                    if not fid:
                        return {"ok": False, "changed": 0, "action": "replace"}
                    if fid not in new_ids:
                        new_ids.append(fid)
                for r in targets:
                    old_fid = str(r["fact_id"])
                    if old_fid in new_ids:
                        continue
                    # 若 upsert_fact 已用新 fact_id 将旧行标为 superseded，保留其 superseded_by 链路，绝不覆写成 forgotten:*
                    cur_row = await self.db.fetchone(
                        "SELECT status FROM person_facts WHERE fact_id = ?",
                        (old_fid,),
                    )
                    if cur_row and str(cur_row.get("status") or "") == "superseded":
                        retired += 1
                        continue
                    if await self.forget_fact(old_fid, reason="forgotten:revised_by_self"):
                        retired += 1
            return {
                "ok": True,
                "changed": 1,
                "fact_id": new_ids[0],
                "fact_ids": new_ids,
                "updated_scopes": new_scopes,
                "action": "replace",
                "retired": retired,
            }

        if act == "add" and body:
            chosen_cat = mapped_cat or "preference"
            chosen_slot = mapped_slot or "interest"
            fid = await self.upsert_fact(
                person_id=pid,
                category=chosen_cat,
                slot_key=chosen_slot,
                content=body,
                visibility=visibility,
                source_stream=source_stream,
                confidence=0.85,
                require_corroboration=False,
            )
            return {"ok": bool(fid), "changed": 1 if fid else 0, "fact_id": fid, "action": "add"}

        return {"ok": True, "changed": 0, "action": act}
