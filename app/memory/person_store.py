from __future__ import annotations

import json
import re
import time
import uuid
from typing import Any
from app.db.sqlite import Database
from app.schemas import PersonFact, PersonRecord
from .bot_aliases import AliasRegex, self_names
from .scopes import CATEGORY_CAPS, normalize_visibility, visibility_clause
from .vault import MemoryVault
from app.memory.person_facts import PersonFactsMixin
from app.memory.person_fact_rules import (
    _FACT_CATEGORIES as _FACT_CATEGORIES,  # noqa: F401
    _SINGLE_VALUE_SLOTS as _SINGLE_VALUE_SLOTS,  # noqa: F401
    _MULTI_VALUE_PREFIXES as _MULTI_VALUE_PREFIXES,  # noqa: F401
    _SLOT_ID_MAX as _SLOT_ID_MAX,  # noqa: F401
    _SLOT_SUFFIX_MAX as _SLOT_SUFFIX_MAX,  # noqa: F401
    _CLAUSE_CUT_RE as _CLAUSE_CUT_RE,  # noqa: F401
    _BOT_RULE_RE as _BOT_RULE_RE,  # noqa: F401
    _OTHER_BOT_SLOT_RE as _OTHER_BOT_SLOT_RE,  # noqa: F401
    _OTHER_BOT_CONTENT_RE as _OTHER_BOT_CONTENT_RE,  # noqa: F401
    _OTHER_BOT_RULE_RE as _OTHER_BOT_RULE_RE,  # noqa: F401
    _DEBUG_COMPLAINT_RE as _DEBUG_COMPLAINT_RE,  # noqa: F401
    _POLLUTED_GIST_RE as _POLLUTED_GIST_RE,  # noqa: F401
    _TRIVIAL_FACT_RE as _TRIVIAL_FACT_RE,  # noqa: F401
    _CORE_FACT_TAGS as _CORE_FACT_TAGS,  # noqa: F401
    _ALL_FACT_TAGS as _ALL_FACT_TAGS,  # noqa: F401
    _FACT_TAG_RE as _FACT_TAG_RE,  # noqa: F401
    _FACT_COUNT_RE as _FACT_COUNT_RE,  # noqa: F401
    _LEAD_FILLER_RE as _LEAD_FILLER_RE,  # noqa: F401
    _LEAD_VERB_RE as _LEAD_VERB_RE,  # noqa: F401
    is_polluted_short_gist as is_polluted_short_gist,  # noqa: F401
    is_polluted_person_fact as is_polluted_person_fact,  # noqa: F401
    _parse_fact_entry as _parse_fact_entry,  # noqa: F401
    _format_fact_entry as _format_fact_entry,  # noqa: F401
    _is_cross_bot_noise as _is_cross_bot_noise,  # noqa: F401
    clean_person_aliases as clean_person_aliases,  # noqa: F401
    _derive_slot_suffix as _derive_slot_suffix,  # noqa: F401
    _trim_slot_text as _trim_slot_text,  # noqa: F401
    _canonical_multi_prefix as _canonical_multi_prefix,  # noqa: F401
    normalize_slot_key as normalize_slot_key,  # noqa: F401
)
# 单值互斥槽：天然只能有一个当前真值；多值槽必须带 `:<子实体>` 后缀
# 槽位键的形态约束：标识符最多 24 字，多值槽的 `:<子实体>` 后缀最多 12 字
# 针对其它机器人 / 本机器人的称呼规则，以及针对机器人调试的临时抱怨，绝不允许落进真人档案

# short_gist 专属污点拦截：禁止把针对机器人记事/回复/调试的抱怨写入人物总印象（short_gist 只写客观身份、性格与兴趣）


class PersonStore(PersonFactsMixin):
    """Cross-group unified PersonInfo store: one (platform, platform_uid) -> one identity & file."""

    def __init__(self, db: Database, vault: MemoryVault) -> None:
        self.db = db
        self.vault = vault

    @staticmethod
    def _parse_group_cards(raw: Any) -> dict[str, str]:
        try:
            data = json.loads(raw or "{}") if isinstance(raw, str) else raw
        except Exception:
            data = {}
        if not isinstance(data, dict):
            return {}
        out: dict[str, str] = {}
        for key, value in data.items():
            k = str(key or "").strip()
            v = " ".join(str(value or "").split()).strip()[:48]
            if k and v:
                out[k] = v
        return out

    @staticmethod
    def _group_stream_key(stream_id: str = "", stream_tag: str = "") -> str:
        for raw in (stream_id, stream_tag):
            s = str(raw or "").strip()
            if s and (s.startswith("group:") or ":group:" in s):
                return s
        return ""

    def _row_to_record(self, row: dict[str, Any]) -> PersonRecord:
        try:
            aliases = json.loads(row.get("aliases_json") or "[]")
            if not isinstance(aliases, list):
                aliases = []
        except Exception:
            aliases = []
        return PersonRecord(
            person_id=row["person_id"],
            platform=row["platform"],
            platform_uid=row["platform_uid"],
            display_name=row["display_name"],
            aliases=[str(a) for a in aliases],
            relationship=row.get("relationship") or "stranger",
            short_gist=row.get("short_gist") or "",
            profile_ref=row["profile_ref"],
            last_seen_at=int(row["last_seen_at"]),
            updated_at=int(row["updated_at"]),
            canonical_name=str(row.get("canonical_name") or ""),
            group_cards=self._parse_group_cards(row.get("group_cards_json")),
        )

    _IMPRESSION_LINE_RE = re.compile(r"^- 极简印象:")

    def _rebuild_person_body(self, person: PersonRecord, existing_body: str) -> str:
        """刷新标题与「极简印象」行，同时保留 apply_fact_operations 写下的条目。

        旧实现只在文件不存在时才写 `- 极简印象: 暂无`，之后短评更新了也永远不刷新。
        """
        lines = (existing_body or "").splitlines()
        rest = [ln for ln in lines if not self._IMPRESSION_LINE_RE.match(ln.strip())]
        if rest and rest[0].lstrip().startswith("# "):
            rest = rest[1:]
        while rest and not rest[0].strip():
            rest.pop(0)
        header = f"# {person.display_name}"
        impression = f"- 极简印象: {person.short_gist or '暂无'}"
        parts = [header, "", impression]
        if rest:
            parts.extend(["", *rest])
        return "\n".join(parts) + "\n"

    def _sync_person_markdown(self, person: PersonRecord, detail_notes: str | None = None) -> None:
        existing_body = ""
        try:
            _, existing_body = self.vault.read_markdown(person.profile_ref, max_chars=0)
        except FileNotFoundError:
            existing_body = ""
        body = detail_notes if detail_notes is not None else self._rebuild_person_body(person, existing_body)
        meta = {
            "person_id": person.person_id,
            "platform": person.platform,
            "display_name": person.display_name,
            "aliases": person.aliases,
            "relationship": person.relationship,
            "short_gist": person.short_gist,
            "updated_at": person.updated_at,
        }
        self.vault.write_markdown(person.profile_ref, meta, body)

    async def upsert_seen(
        self,
        platform: str,
        platform_uid: str,
        label: str,
        *,
        stream_tag: str = "",
        stream_id: str = "",
        is_owner: bool = False,
    ) -> PersonRecord:
        now = int(time.time() * 1000)
        platform_uid = str(platform_uid or "").strip()
        clean_label = (label or "").strip()[:48] or f"用户_{platform_uid[-4:]}"
        is_placeholder = clean_label.isdigit() or clean_label == platform_uid or clean_label.startswith("用户_")
        # QQ notices can carry an empty/"0" sender UID. Never create a ghost person or
        # identity row for them; callers receive an unsaved placeholder record.
        if str(platform or "").strip().lower() == "qq" and platform_uid in ("", "0"):
            return PersonRecord(
                person_id="",
                platform=platform,
                platform_uid=platform_uid,
                display_name=clean_label,
                relationship="owner" if is_owner else "stranger",
                short_gist="",
                profile_ref="",
                last_seen_at=now,
                updated_at=now,
                canonical_name="",
            )
        alias_entry = "" if is_placeholder else (f"{stream_tag}:{clean_label}" if stream_tag else clean_label)
        group_key = self._group_stream_key(stream_id, stream_tag)
        group_cards_init = {group_key: clean_label} if (group_key and not is_placeholder) else {}

        row = await self.db.fetchone(
            "SELECT * FROM persons WHERE platform = ? AND platform_uid = ?",
            (platform, platform_uid),
        )
        if row is None:
            # V2：先信 person_identities。同一个人可能已经通过 V2 写入路径建过档，
            # 此时 persons 上的 (platform, platform_uid) 未必一致，绝不能再分裂出第二条档案。
            ident = await self.db.fetchone(
                "SELECT person_id FROM person_identities WHERE platform = ? AND platform_uid = ?",
                (platform, platform_uid),
            )
            if ident:
                row = await self.db.fetchone(
                    "SELECT * FROM persons WHERE person_id = ?", (str(ident["person_id"]),)
                )
        if row is None and is_owner:
            # 单一主人跨平台统一（web + qq + bilibili + ...）：如果库里已存在主人档案，把新平台身份直接挂到同一个 person_id，
            # 不再把同一个主人拆成多个平台割裂档案。
            row = await self.db.fetchone(
                "SELECT * FROM persons WHERE relationship = 'owner' "
                "ORDER BY CASE WHEN platform != 'web' THEN 0 ELSE 1 END, last_seen_at DESC LIMIT 1"
            )
        if row is None:
            pid = f"p_{uuid.uuid4().hex[:12]}"
            profile_ref = f"persons/{pid}.md"
            relationship = "owner" if is_owner else "stranger"
            aliases = [alias_entry] if alias_entry else []
            canonical = clean_label if not is_placeholder else f"用户_{platform_uid[-4:]}"
            cur = await self.db.execute(
                """
                INSERT OR IGNORE INTO persons (
                    person_id, platform, platform_uid, display_name, aliases_json,
                    relationship, short_gist, profile_ref, last_seen_at, updated_at,
                    canonical_name, legacy, group_cards_json
                ) VALUES (?, ?, ?, ?, ?, ?, '', ?, ?, ?, ?, 0, ?)
                """,
                (
                    pid, platform, platform_uid, clean_label, json.dumps(aliases, ensure_ascii=False),
                    relationship, profile_ref, now, now, canonical,
                    json.dumps(group_cards_init, ensure_ascii=False),
                ),
            )
            if int(getattr(cur, "rowcount", 1) or 0) > 0:
                rec = PersonRecord(
                    person_id=pid,
                    platform=platform,
                    platform_uid=platform_uid,
                    display_name=clean_label,
                    aliases=aliases,
                    relationship=relationship,
                    short_gist="",
                    profile_ref=profile_ref,
                    last_seen_at=now,
                    updated_at=now,
                    canonical_name=canonical,
                    group_cards=dict(group_cards_init),
                )
                await self._upsert_identity(
                    person_id=pid,
                    platform=platform,
                    platform_uid=platform_uid,
                    nickname=clean_label,
                    is_placeholder=is_placeholder,
                    now=now,
                )
                self._sync_person_markdown(rec)
                return rec
            # 并发首条消息：另一个任务抢先插入了同一个 (platform, platform_uid)，
            # UNIQUE 冲突会抛错并导致整条消息丢失，这里改走更新分支。
            row = await self.db.fetchone(
                "SELECT * FROM persons WHERE platform = ? AND platform_uid = ?",
                (platform, platform_uid),
            )
            if row is None:
                raise RuntimeError(f"并发写入 persons 失败: {platform}:{platform_uid}")

        rec = self._row_to_record(row)
        prev_display = rec.display_name
        aliases = list(rec.aliases)
        if alias_entry and alias_entry not in aliases:
            aliases = (aliases + [alias_entry])[-12:]
        relationship = "owner" if is_owner else rec.relationship
        # 群名片随时会变（`旧群名片` -> `新群名片`）：只在当前名是占位符时才用新名
        # 覆盖展示名，真正换名片只进 aliases，档案绝不跟着碎成两条。
        display_name = clean_label if rec.display_name.startswith("用户_") else rec.display_name
        canonical = (rec.canonical_name or "").strip()
        if not canonical or canonical.startswith("用户_"):
            canonical = clean_label if not is_placeholder else canonical or f"用户_{platform_uid[-4:]}"
        profile_changed = bool(
            display_name != prev_display
            or aliases != rec.aliases
            or relationship != rec.relationship
            or canonical != (rec.canonical_name or "").strip()
        )
        async with self.db.transaction():
            # Re-read cards under the write transaction. A stale read followed by a full
            # JSON overwrite would silently erase another group's concurrent card update.
            fresh = await self.db.fetchone(
                "SELECT group_cards_json FROM persons WHERE person_id = ?", (rec.person_id,)
            )
            group_cards = self._parse_group_cards((fresh or {}).get("group_cards_json"))
            card_changed = bool(
                group_key and not is_placeholder and group_cards.get(group_key) != clean_label
            )
            if card_changed:
                group_cards[group_key] = clean_label
            profile_changed = bool(profile_changed or card_changed)
            new_updated_at = now if profile_changed else rec.updated_at
            await self.db.execute(
                """
                UPDATE persons
                SET display_name = ?, aliases_json = ?, relationship = ?, last_seen_at = ?,
                    updated_at = ?, canonical_name = ?, group_cards_json = ?
                WHERE person_id = ?
                """,
                (
                    display_name, json.dumps(aliases, ensure_ascii=False), relationship, now,
                    new_updated_at, canonical, json.dumps(group_cards, ensure_ascii=False), rec.person_id,
                ),
            )
            await self._upsert_identity(
                person_id=rec.person_id,
                platform=platform,
                platform_uid=platform_uid,
                nickname=clean_label,
                is_placeholder=is_placeholder,
                now=now,
            )
        rec.display_name = display_name
        rec.aliases = aliases
        rec.relationship = relationship
        rec.canonical_name = canonical
        rec.group_cards = group_cards
        rec.last_seen_at = now
        rec.updated_at = new_updated_at
        # 每条消息都重写一次 Markdown 是纯浪费：只有展示名/规范名真的变了才刷新镜像
        if display_name != prev_display or canonical != (row.get("canonical_name") or ""):
            self._sync_person_markdown(rec)
        return rec

    async def _upsert_identity(
        self,
        *,
        person_id: str,
        platform: str,
        platform_uid: str,
        nickname: str,
        is_placeholder: bool,
        now: int,
    ) -> None:
        """维护 (platform, platform_uid) -> person_id 的唯一映射，昵称变化只更新这里。"""
        row = await self.db.fetchone(
            "SELECT * FROM person_identities WHERE platform = ? AND platform_uid = ?",
            (platform, platform_uid),
        )
        if row is None:
            await self.db.execute(
                """
                INSERT OR IGNORE INTO person_identities (
                    identity_id, platform, platform_uid, person_id, latest_nickname,
                    aliases_json, is_primary, last_seen_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    f"id_{uuid.uuid4().hex[:12]}",
                    platform,
                    platform_uid,
                    person_id,
                    "" if is_placeholder else nickname,
                    json.dumps([] if is_placeholder else [nickname], ensure_ascii=False),
                    now,
                    now,
                ),
            )
            return
        try:
            aliases = json.loads(row.get("aliases_json") or "[]")
            if not isinstance(aliases, list):
                aliases = []
        except Exception:
            aliases = []
        if not is_placeholder:
            aliases = [str(a) for a in aliases] + [nickname]
        cleaned = clean_person_aliases(
            aliases,
            # 身份表里的别名就是要保留"所有曾用名"，不能拿当前昵称去重（否则改一次名就丢一次历史）
            display_name="",
            platform_uid=platform_uid,
            limit=12,
        )
        new_nick = str(row.get("latest_nickname") or "") if is_placeholder else nickname[:48]
        await self.db.execute(
            """
            UPDATE person_identities
            SET person_id = ?, latest_nickname = ?, aliases_json = ?, last_seen_at = ?, updated_at = ?
            WHERE identity_id = ?
            """,
            (person_id, new_nick, json.dumps(cleaned, ensure_ascii=False), now, now, row["identity_id"]),
        )

    async def get(self, person_id: str) -> PersonRecord | None:
        row = await self.db.fetchone("SELECT * FROM persons WHERE person_id = ?", (person_id,))
        return self._row_to_record(row) if row else None

    # ------------------------------------------------------------------
    # V2：细粒度分槽事实库
    # ------------------------------------------------------------------

    async def list_identities(self, person_id: str) -> list[dict[str, Any]]:
        pid = str(person_id or "").strip()
        if not pid:
            return []
        rows = await self.db.fetchall(
            "SELECT * FROM person_identities WHERE person_id = ? ORDER BY is_primary DESC, last_seen_at DESC",
            (pid,),
        )
        out = [dict(r) for r in (rows or [])]
        seen = {(str(r.get("platform") or ""), str(r.get("platform_uid") or "")) for r in out}
        rec = await self.get(pid)
        if rec is not None and (rec.platform, rec.platform_uid) not in seen:
            out.insert(
                0,
                {
                    "identity_id": "",
                    "platform": rec.platform,
                    "platform_uid": rec.platform_uid,
                    "person_id": rec.person_id,
                    "latest_nickname": rec.display_name,
                    "aliases_json": json.dumps(rec.aliases, ensure_ascii=False),
                    "is_primary": 1,
                    "last_seen_at": rec.last_seen_at,
                    "updated_at": rec.updated_at,
                },
            )
        return out

    def list_profile_facts_indexed(self, profile_ref: str) -> list[dict[str, Any]]:
        """Return all stored non-trivial facts with indices, category tags, pinned state, and counts."""
        if not profile_ref:
            return []
        try:
            _, body = self.vault.read_markdown(profile_ref, max_chars=6000)
        except FileNotFoundError:
            return []
        out: list[dict[str, Any]] = []
        for raw_ln in body.splitlines():
            ln = raw_ln.strip()
            if not ln.startswith("- ") or ln.startswith("- 极简印象:"):
                continue
            parsed = _parse_fact_entry(ln)
            if len(parsed["body"]) < 4 or _TRIVIAL_FACT_RE.search(parsed["body"]):
                continue
            out.append({"idx": len(out), **parsed})
        return out

    def read_profile_facts(self, profile_ref: str, *, limit: int = 3, allow_private: bool = True) -> list[str]:
        """Return top curated facts: pinned core rules/identities and reinforced traits first."""
        if not profile_ref or limit <= 0:
            return []
        entries = self.list_profile_facts_indexed(profile_ref)
        if not entries:
            return []
        if not allow_private:
            entries = [
                e
                for e in entries
                if "[vis:private:" not in str(e.get("body") or "")
                and "私聊" not in str(e.get("body") or "")
                and "私下" not in str(e.get("body") or "")
            ]
            if not entries:
                return []
        _TAG_PRIO = {"规则": 3, "禁忌": 3, "称呼": 2, "身份": 2, "性格": 2, "偏好": 1, "特征": 1}
        ranked = sorted(
            entries,
            key=lambda e: (_TAG_PRIO.get(e["tag"], 0), min(int(e["count"]), 5), int(e["idx"])),
            reverse=True,
        )[:limit]
        # Keep stable reading order (pinned rules first, then newest)
        ranked.sort(key=lambda e: (0 if e["pinned"] else 1, e["idx"]))
        out: list[str] = []
        for e in ranked:
            prefix = f"[{e['tag']}] " if e["tag"] else ""
            out.append(f"{prefix}{e['body']}"[:90])
        return out

    async def has_private_history(self, person_id: str) -> bool:
        """检查该人物是否存在私域事实或私聊记录，供 strict_group 阻止无可见域隔离的旧 V1 profile.md 回退。"""
        pid = str(person_id or "").strip()
        if not pid:
            return False
        try:
            r1 = await self.db.fetchone(
                "SELECT 1 AS hit FROM person_facts WHERE person_id = ? AND visibility LIKE 'private:%' LIMIT 1",
                (pid,),
            )
            if r1:
                return True
            r2 = await self.db.fetchone(
                "SELECT 1 AS hit FROM raw_messages WHERE person_id = ? AND stream_id LIKE '%:private:%' LIMIT 1",
                (pid,),
            )
            return bool(r2)
        except Exception:
            return True

    async def list_all(self, limit: int = 100) -> list[PersonRecord]:
        rows = await self.db.fetchall(
            "SELECT * FROM persons ORDER BY CASE WHEN relationship = 'owner' THEN 0 ELSE 1 END, last_seen_at DESC LIMIT ?",
            (limit,),
        )
        return [self._row_to_record(r) for r in rows]

    _VALID_RELATIONSHIPS = frozenset({"owner", "close_friend", "friend", "acquaintance", "stranger", "bot"})
    _VALID_PLATFORM_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")

    async def create_person(
        self,
        *,
        display_name: str,
        platform: str = "manual",
        platform_uid: str = "",
        relationship: str = "stranger",
        short_gist: str = "",
        notes: str = "",
    ) -> dict[str, Any]:
        """手动新建人物卡片（支持先建卡后绑账号，或直接绑定指定平台账号）。"""
        clean_name = " ".join(str(display_name or "").split()).strip()[:48]
        if not clean_name:
            return {"ok": False, "error": "人物称呼不能为空"}
        rel = str(relationship or "stranger").strip().lower()
        if rel not in self._VALID_RELATIONSHIPS:
            return {"ok": False, "error": f"不支持的关系类型: {rel}"}
        plat = str(platform or "manual").strip().lower() or "manual"
        if not self._VALID_PLATFORM_RE.match(plat):
            return {"ok": False, "error": "平台标识仅允许小写字母、数字、下划线或短横线"}
        raw_uid = str(platform_uid or "").strip()[:120]
        if not raw_uid:
            plat = "manual" if plat == "manual" else plat
            uid = f"manual_{uuid.uuid4().hex[:10]}"
        else:
            uid = raw_uid
            dup_ident = await self.db.fetchone(
                "SELECT person_id FROM person_identities WHERE platform = ? AND platform_uid = ?",
                (plat, uid),
            )
            if dup_ident:
                return {
                    "ok": False,
                    "error": f"该平台账号已存在人物档案 ({dup_ident['person_id']})",
                    "conflict_person_id": str(dup_ident["person_id"]),
                }
            dup_person = await self.db.fetchone(
                "SELECT person_id FROM persons WHERE platform = ? AND platform_uid = ?",
                (plat, uid),
            )
            if dup_person:
                return {
                    "ok": False,
                    "error": f"该平台账号已存在人物档案 ({dup_person['person_id']})",
                    "conflict_person_id": str(dup_person["person_id"]),
                }

        now = int(time.time() * 1000)
        pid = f"p_{uuid.uuid4().hex[:12]}"
        profile_ref = f"persons/{pid}.md"
        gist = " ".join(str(short_gist or "").split()).strip()[:240]
        aliases = [clean_name]
        async with self.db.transaction():
            await self.db.execute(
                """
                INSERT INTO persons (
                    person_id, platform, platform_uid, display_name, aliases_json,
                    relationship, short_gist, profile_ref, last_seen_at, updated_at,
                    canonical_name, legacy, group_cards_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, '{}')
                """,
                (
                    pid, plat, uid, clean_name, json.dumps(aliases, ensure_ascii=False),
                    rel, gist, profile_ref, now, now, clean_name,
                ),
            )
            await self.db.execute(
                """INSERT INTO person_identities(
                       identity_id, platform, platform_uid, person_id, latest_nickname,
                       aliases_json, is_primary, last_seen_at, updated_at
                   ) VALUES(?, ?, ?, ?, ?, ?, 1, ?, ?)""",
                (
                    f"id_{uuid.uuid4().hex[:12]}",
                    plat,
                    uid,
                    pid,
                    clean_name,
                    json.dumps(aliases, ensure_ascii=False),
                    now,
                    now,
                ),
            )

        rec = PersonRecord(
            person_id=pid,
            platform=plat,
            platform_uid=uid,
            display_name=clean_name,
            aliases=aliases,
            relationship=rel,
            short_gist=gist,
            profile_ref=profile_ref,
            last_seen_at=now,
            updated_at=now,
            canonical_name=clean_name,
            group_cards={},
        )
        extra_notes = str(notes or "").strip()
        if extra_notes:
            body = f"# {clean_name}\n\n- 极简印象: {gist or '暂无'}\n\n{extra_notes}\n"
            self._sync_person_markdown(rec, detail_notes=body)
        else:
            self._sync_person_markdown(rec)
        return {"ok": True, "person": rec}

    async def delete_person(self, person_id: str) -> dict[str, Any]:
        """删除人物卡片及其身份/槽位事实和 Markdown 文件；保留历史聊天原话（仅清空 person_id）。"""
        pid = str(person_id or "").strip()
        if not pid:
            return {"ok": False, "error": "person_id 不能为空", "not_found": False}
        rec = await self.get(pid)
        if rec is None:
            return {"ok": False, "error": "人物档案不存在", "not_found": True}
        if str(rec.relationship or "").strip().lower() == "owner":
            return {"ok": False, "error": "不能删除主人档案", "not_found": False}

        async with self.db.transaction():
            await self.db.execute("DELETE FROM person_facts WHERE person_id = ?", (pid,))
            await self.db.execute("DELETE FROM person_identities WHERE person_id = ?", (pid,))
            await self.db.execute("UPDATE raw_messages SET person_id = '' WHERE person_id = ?", (pid,))
            await self.db.execute("DELETE FROM persons WHERE person_id = ?", (pid,))

        ref = str(rec.profile_ref or "").strip()
        if ref.startswith("persons/"):
            try:
                target = self.vault.resolve_safe(ref)
                if target.is_file():
                    target.unlink()
            except Exception:
                pass
        return {"ok": True, "person_id": pid}

    async def update_impression(
        self,
        person_id: str,
        *,
        display_name: str | None = None,
        relationship: str | None = None,
        short_gist: str | None = None,
        append_fact: str | None = None,
    ) -> PersonRecord | None:
        rec = await self.get(person_id)
        if not rec:
            return None
        now = int(time.time() * 1000)
        new_name = (display_name or rec.display_name).strip()[:48]
        new_rel = relationship or rec.relationship
        new_gist = (short_gist if short_gist is not None else rec.short_gist).strip()[:240]

        await self.db.execute(
            """
            UPDATE persons
            SET display_name = ?, relationship = ?, short_gist = ?, updated_at = ?
            WHERE person_id = ?
            """,
            (new_name, new_rel, new_gist, now, person_id),
        )
        rec.display_name = new_name
        rec.relationship = new_rel
        rec.short_gist = new_gist
        rec.updated_at = now
        self._sync_person_markdown(rec)

        if append_fact:
            rec = await self.apply_fact_operations(
                person_id,
                [{"op": "add", "fact": append_fact}],
            ) or rec
        return rec

    async def resolve_existing(self, platform: str, platform_uid: str) -> PersonRecord | None:
        """只读查找已存在的跨平台身份（绝不新建档案）。

        供 `public_square`（B站评论区/未来X）使用：
        - 命中已绑定的熟人/主人 → 返回其 PersonRecord（仅取轨 A 关系底色与称呼，绝不失忆变脸）；
        - 未命中陌生路人 → 返回 None，绝不为一次性路人建档污染人物库。
        """
        plat = str(platform or "").strip()
        uid = str(platform_uid or "").strip()
        if not plat or not uid:
            return None
        ident = await self.db.fetchone(
            "SELECT person_id FROM person_identities WHERE platform = ? AND platform_uid = ?",
            (plat, uid),
        )
        if ident:
            rec = await self.get(str(ident["person_id"]))
            if rec is not None:
                return rec
        row = await self.db.fetchone(
            "SELECT * FROM persons WHERE platform = ? AND platform_uid = ?",
            (plat, uid),
        )
        return self._row_to_record(row) if row else None

    async def resolve_platform_uid(self, person_id: str, platform: str) -> str:
        """返回该人物在指定平台上的稳定 UID（优先 person_identities，兜底 persons 主身份）。

        跨平台合并人物后，主身份可能属于另一个平台；群内 @成员 必须按目标平台取 UID，
        绝不能退回主身份 UID 或昵称。未绑定返回空串（由调用方降级为纯文本 @昵称）。
        """
        pid = str(person_id or "").strip()
        plat = str(platform or "").strip()
        if not pid or not plat:
            return ""
        row = await self.db.fetchone(
            "SELECT platform_uid FROM person_identities WHERE person_id = ? AND platform = ? "
            "ORDER BY is_primary DESC, last_seen_at DESC LIMIT 1",
            (pid, plat),
        )
        uid = str((row or {}).get("platform_uid") or "").strip()
        if uid:
            return uid
        rec = await self.get(pid)
        if rec is not None and str(rec.platform or "").strip() == plat:
            return str(rec.platform_uid or "").strip()
        return ""

    async def link_identity(
        self,
        person_id: str,
        platform: str,
        platform_uid: str,
        *,
        nickname: str = "",
    ) -> dict[str, Any]:
        """手动把另一个平台的账号绑定到已有 `person_id`（跨平台统一身份，不靠模糊昵称瞎猜）。"""
        pid = str(person_id or "").strip()
        plat = str(platform or "").strip().lower()
        uid = str(platform_uid or "").strip()
        if not pid or not plat or not uid:
            return {"ok": False, "error": "person_id / platform / platform_uid 不能为空"}
        target = await self.get(pid)
        if target is None:
            return {"ok": False, "error": f"人物不存在: {pid}"}
        existing = await self.db.fetchone(
            "SELECT person_id FROM person_identities WHERE platform = ? AND platform_uid = ?",
            (plat, uid),
        )
        if existing and str(existing["person_id"]) != pid:
            return {
                "ok": False,
                "error": f"该平台账号已属于另一份档案 ({existing['person_id']})，请使用合并人物功能",
                "conflict_person_id": str(existing["person_id"]),
            }
        existing_person = await self.db.fetchone(
            "SELECT person_id FROM persons WHERE platform = ? AND platform_uid = ?",
            (plat, uid),
        )
        if existing_person and str(existing_person["person_id"]) != pid:
            return {
                "ok": False,
                "error": f"该平台账号已属于另一份档案 ({existing_person['person_id']})，请使用合并人物功能",
                "conflict_person_id": str(existing_person["person_id"]),
            }
        now = int(time.time() * 1000)
        nick = str(nickname or "").strip()[:48] or target.display_name
        await self._upsert_identity(
            person_id=pid,
            platform=plat,
            platform_uid=uid,
            nickname=nick,
            is_placeholder=nick.isdigit() or nick == uid,
            now=now,
        )
        return {"ok": True, "person_id": pid, "identities": await self.list_identities(pid)}

    async def unlink_identity(self, person_id: str, platform: str, platform_uid: str) -> dict[str, Any]:
        """解绑一个附加跨平台账号（不允许把人物的主身份或唯一身份删空）。"""
        pid = str(person_id or "").strip()
        plat = str(platform or "").strip().lower()
        uid = str(platform_uid or "").strip()
        rec = await self.get(pid)
        if rec is None:
            return {"ok": False, "error": f"人物不存在: {pid}"}
        if rec.platform == plat and rec.platform_uid == uid:
            return {"ok": False, "error": "不能解绑人物的主平台身份"}
        idents = await self.list_identities(pid)
        if len(idents) <= 1:
            return {"ok": False, "error": "至少保留一个平台身份"}
        await self.db.execute(
            "DELETE FROM person_identities WHERE person_id = ? AND platform = ? AND platform_uid = ?",
            (pid, plat, uid),
        )
        return {"ok": True, "person_id": pid, "identities": await self.list_identities(pid)}

    async def merge_persons(self, target_person_id: str, source_person_id: str) -> dict[str, Any]:
        """将 `source_person_id` 安全合并进 `target_person_id`（同一人跨平台已建两份档时合一）。"""
        dst_id = str(target_person_id or "").strip()
        src_id = str(source_person_id or "").strip()
        if not dst_id or not src_id or dst_id == src_id:
            return {"ok": False, "error": "目标与源人物 ID 无效或相同"}
        dst = await self.get(dst_id)
        src = await self.get(src_id)
        if dst is None or src is None:
            return {"ok": False, "error": "目标或源人物不存在"}

        rel_rank = {"owner": 5, "close_friend": 4, "friend": 3, "acquaintance": 2, "stranger": 1, "bot": 0}
        merged_rel = (
            dst.relationship
            if rel_rank.get(dst.relationship, 1) >= rel_rank.get(src.relationship, 1)
            else src.relationship
        )
        merged_aliases = list(dict.fromkeys([*dst.aliases, *src.aliases, src.display_name]))
        merged_aliases = [a for a in merged_aliases if a and a != dst.display_name][:12]
        # 按流合并群名片：目标档案在同流已有名片时保留目标值，避免合并时丢失另一群名片。
        merged_group_cards = dict(src.group_cards or {})
        merged_group_cards.update(dst.group_cards or {})
        now = int(time.time() * 1000)

        async with self.db.transaction():
            # 1. 确保源人物的主 (platform, platform_uid) 也在 person_identities 里被转移到 dst
            await self.db.execute(
                """INSERT OR IGNORE INTO person_identities(
                       identity_id, platform, platform_uid, person_id, latest_nickname,
                       aliases_json, is_primary, last_seen_at, updated_at
                   ) VALUES(?, ?, ?, ?, ?, ?, 0, ?, ?)""",
                (
                    f"id_{uuid.uuid4().hex[:12]}",
                    src.platform,
                    src.platform_uid,
                    dst_id,
                    src.display_name,
                    json.dumps(src.aliases, ensure_ascii=False),
                    src.last_seen_at,
                    now,
                ),
            )
            await self.db.execute(
                "UPDATE person_identities SET person_id = ?, is_primary = 0, updated_at = ? WHERE person_id = ?",
                (dst_id, now, src_id),
            )
            # 2. 迁移原始消息归属
            await self.db.execute(
                "UPDATE raw_messages SET person_id = ? WHERE person_id = ?",
                (dst_id, src_id),
            )
            # 3. 迁移 V2 人物事实（遇到 confirmed 唯一槽冲突时将源行降级为 superseded 保留历史）
            src_facts = await self.db.fetchall(
                "SELECT fact_id, category, slot_key, visibility, status FROM person_facts WHERE person_id = ?",
                (src_id,),
            )
            for f in src_facts or []:
                fid = str(f["fact_id"])
                vis = str(f["visibility"] or "")
                new_vis = f"private:{dst_id}" if vis == f"private:{src_id}" else vis
                clash = None
                if str(f.get("status") or "") == "confirmed":
                    clash = await self.db.fetchone(
                        """SELECT fact_id FROM person_facts
                           WHERE person_id = ? AND category = ? AND slot_key = ? AND visibility = ?
                             AND status = 'confirmed' AND legacy = 0""",
                        (dst_id, f["category"], f["slot_key"], new_vis),
                    )
                if clash:
                    await self.db.execute(
                        "UPDATE person_facts SET person_id = ?, visibility = ?, status = 'superseded', superseded_by = ?, updated_at = ? WHERE fact_id = ?",
                        (dst_id, new_vis, str(clash["fact_id"]), now, fid),
                    )
                else:
                    await self.db.execute(
                        "UPDATE person_facts SET person_id = ?, visibility = ?, updated_at = ? WHERE fact_id = ?",
                        (dst_id, new_vis, now, fid),
                    )
            # 4. 迁移 memories 里的 private:<src_id> 可见域，保证跨平台 1对1 私聊记忆随人贯通
            await self.db.execute(
                "UPDATE memories SET visibility = ?, updated_at = ? WHERE visibility = ?",
                (f"private:{dst_id}", now, f"private:{src_id}"),
            )
            # 5. 更新目标人物摘要与别名，最后删除源人物主行
            merged_gist = dst.short_gist or src.short_gist
            await self.db.execute(
                """UPDATE persons
                   SET relationship = ?, aliases_json = ?, short_gist = ?,
                       last_seen_at = MAX(last_seen_at, ?), updated_at = ?, group_cards_json = ?
                   WHERE person_id = ?""",
                (
                    merged_rel, json.dumps(merged_aliases, ensure_ascii=False), merged_gist,
                    src.last_seen_at, now, json.dumps(merged_group_cards, ensure_ascii=False), dst_id,
                ),
            )
            await self.db.execute("DELETE FROM persons WHERE person_id = ?", (src_id,))

        updated = await self.get(dst_id)
        if updated is not None:
            self._sync_person_markdown(updated)
        return {
            "ok": True,
            "target_person_id": dst_id,
            "merged_from": src_id,
            "identities": await self.list_identities(dst_id),
        }
