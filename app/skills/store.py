"""Markdown 软技能持久化存储、版本快照与效果追踪 (`SkillStore`)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
import time
from typing import Any
import yaml

from app.config import ConfigManager
from app.db.sqlite import Database
from app.utils.fs import atomic_write_text

_SAFE_SKILL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,47}$")
_VALID_TIERS = ("owner_private", "trusted_dm", "group_social", "public_square")
_DEFAULT_TIERS = ("owner_private", "trusted_dm", "group_social")


_atomic_write_text = atomic_write_text


def normalize_skill_id(raw: str) -> str:
    s = re.sub(r"[^a-z0-9_-]+", "_", str(raw or "").strip().lower()).strip("_-")
    if len(s) < 2:
        return ""
    s = s[:48]
    return s if _SAFE_SKILL_ID_RE.match(s) else ""


def _parse_skill_markdown(text: str, fallback_id: str) -> tuple[dict[str, Any], str]:
    raw = str(text or "")
    meta: dict[str, Any] = {}
    body = raw.strip()
    m = re.match(r"^---\r?\n([\s\S]*?)\r?\n---\r?\n?([\s\S]*)$", raw)
    if m:
        try:
            loaded = yaml.safe_load(m.group(1))
            if isinstance(loaded, dict):
                meta = loaded
        except Exception:
            meta = {}
        body = m.group(2).strip()
    meta.setdefault("id", fallback_id)
    return meta, body


def _render_skill_markdown(meta: dict[str, Any], body: str) -> str:
    fm = yaml.safe_dump(meta, allow_unicode=True, sort_keys=False).strip()
    return f"---\n{fm}\n---\n\n{body.strip()}\n"


@dataclass
class SkillRecord:
    skill_id: str
    name: str
    description: str
    when_to_use: str
    body: str
    allowed_tiers: list[str] = field(default_factory=lambda: list(_DEFAULT_TIERS))
    status: str = "active"  # active | archived
    version: int = 1
    source: str = "owner_webui"
    updated_at: int = 0
    # 运行时合并自 skill_stats
    load_count: int = 0
    helpful_count: int = 0
    correction_count: int = 0
    last_used_at: int = 0
    needs_review: bool = False

    def to_dict(self, *, include_body: bool = True) -> dict[str, Any]:
        d: dict[str, Any] = {
            "skill_id": self.skill_id,
            "name": self.name,
            "description": self.description,
            "when_to_use": self.when_to_use,
            "allowed_tiers": list(self.allowed_tiers),
            "status": self.status,
            "version": self.version,
            "source": self.source,
            "updated_at": self.updated_at,
            "load_count": self.load_count,
            "helpful_count": self.helpful_count,
            "correction_count": self.correction_count,
            "last_used_at": self.last_used_at,
            "needs_review": self.needs_review,
        }
        if include_body:
            d["body"] = self.body
        return d


STARTER_SKILLS: list[dict[str, Any]] = [
    {
        "skill_id": "fact_check_rumor",
        "name": "热点传闻核查三步法",
        "description": "碰到离谱热搜、断章取义截图或短视频爆料时，先交叉核查权威信源再开口",
        "when_to_use": "群友或评论区提到未经证实的爆炸新闻、数据传闻或营销号爆料",
        "allowed_tiers": ["owner_private", "trusted_dm", "group_social", "public_square"],
        "body": (
            "1. 先提炼最核心的 2~3 个实体词，用 `web_search` 查官方公告、主流媒体或论文/原文，不要只信二手转述。\n"
            "2. 区分「已证实事实」与「网传说法」：搜不到可靠来源就直接说明“目前没看到靠谱出处”，绝不脑补细节。\n"
            "3. 回复用大白话一两句说清真假和关键差在哪，别写成客服科普长文。"
        ),
    },
    {
        "skill_id": "group_riddle_game",
        "name": "群聊猜谜与推理小游戏玩法",
        "description": "群里玩猜词、海龟汤或线索推理游戏时保持逻辑推进，不抢答不胡乱猜",
        "when_to_use": "群聊中正在进行猜谜、海龟汤、20问或线索推理游戏",
        "allowed_tiers": ["owner_private", "trusted_dm", "group_social"],
        "body": (
            "1. 先从上文快速梳理已确认的「是/否」线索，避免重复问别人刚问过的问题。\n"
            "2. 每次只提 1 个信息熵最高的是非题，或者在把握足够大时直接给 1 个清晰猜想。\n"
            "3. 猜错顺口接一句玩笑就翻篇，不要长篇复盘规则。"
        ),
    },
]


class SkillStore:
    """管理 `<data_dir>/skills/<skill_id>/SKILL.md` 及 SQLite 效果追踪。"""

    def __init__(
        self,
        skills_dir: Path,
        *,
        db: Database | None = None,
        config: ConfigManager | None = None,
        on_change: Any = None,
    ) -> None:
        self.skills_dir = Path(skills_dir)
        self.db = db
        self.config = config
        self.on_change = on_change
        self._cache: dict[str, SkillRecord] = {}
        self.reload()

    def _skill_path(self, skill_id: str) -> Path:
        return self.skills_dir / skill_id / "SKILL.md"

    def _history_dir(self, skill_id: str) -> Path:
        return self.skills_dir / skill_id / ".history"

    def reload(self) -> None:
        self._cache = {}
        if not self.skills_dir.exists():
            return
        for d in sorted(self.skills_dir.iterdir()):
            if not d.is_dir() or d.name.startswith("."):
                continue
            sid = normalize_skill_id(d.name)
            if not sid:
                continue
            sp = d / "SKILL.md"
            if not sp.is_file():
                continue
            try:
                raw = sp.read_text(encoding="utf-8")
                meta, body = _parse_skill_markdown(raw, sid)
                tiers = [
                    str(t).strip()
                    for t in (meta.get("allowed_tiers") or _DEFAULT_TIERS)
                    if str(t).strip() in _VALID_TIERS
                ] or list(_DEFAULT_TIERS)
                status = "archived" if str(meta.get("status") or "active").strip().lower() == "archived" else "active"
                self._cache[sid] = SkillRecord(
                    skill_id=sid,
                    name=str(meta.get("name") or sid).strip()[:64],
                    description=str(meta.get("description") or "").strip()[:200],
                    when_to_use=str(meta.get("when_to_use") or "").strip()[:160],
                    body=body[:4000],
                    allowed_tiers=tiers,
                    status=status,
                    version=max(1, int(meta.get("version") or 1)),
                    source=str(meta.get("source") or "local").strip()[:64],
                    updated_at=int(meta.get("updated_at") or int(sp.stat().st_mtime * 1000)),
                )
            except Exception:
                continue

    def has_active_skills(self, *, trust_tier: str = "") -> bool:
        for sk in self._cache.values():
            if sk.status != "active":
                continue
            if not trust_tier or trust_tier in sk.allowed_tiers:
                return True
        return False

    def render_index_block(self, *, trust_tier: str = "", max_items: int = 20) -> str:
        """极简技能目录索引（每项一行，不注入正文，0 KV-Cache 膨胀）。"""
        if self.config is not None and not bool(getattr(self.config.app.growth, "skills_enabled", True)):
            return ""
        cap = max(1, min(40, int(max_items or 20)))
        lines: list[str] = []
        for sk in sorted(self._cache.values(), key=lambda x: (-x.load_count, x.skill_id)):
            if sk.status != "active":
                continue
            if trust_tier and trust_tier not in sk.allowed_tiers:
                continue
            cue = sk.when_to_use or sk.description or sk.name
            lines.append(f"- `{sk.skill_id}` ({sk.name})：{cue[:72]}")
            if len(lines) >= cap:
                break
        if not lines:
            return ""
        return (
            "【按需软技能目录（仅在场景吻合时调 `skill_load` 读取步骤，平时闲聊勿乱调）】\n"
            + "\n".join(lines)
        )

    async def _stats_map(self) -> dict[str, dict[str, int]]:
        if self.db is None:
            return {}
        try:
            rows = await self.db.fetchall("SELECT * FROM skill_stats")
            return {
                str(r["skill_id"]): {
                    "load_count": int(r.get("load_count") or 0),
                    "helpful_count": int(r.get("helpful_count") or 0),
                    "correction_count": int(r.get("correction_count") or 0),
                    "last_used_at": int(r.get("last_used_at") or 0),
                }
                for r in (rows or [])
            }
        except Exception:
            return {}

    async def list_skills(
        self,
        *,
        include_archived: bool = True,
        trust_tier: str = "",
    ) -> list[SkillRecord]:
        self.reload()
        stats = await self._stats_map()
        demote_thr = int(getattr(getattr(self.config, "app", None), "growth", None).skill_auto_demote_corrections) if self.config else 3
        out: list[SkillRecord] = []
        for sk in sorted(self._cache.values(), key=lambda x: (0 if x.status == "active" else 1, -x.updated_at)):
            if not include_archived and sk.status != "active":
                continue
            if trust_tier and trust_tier not in sk.allowed_tiers:
                continue
            st = stats.get(sk.skill_id, {})
            sk.load_count = int(st.get("load_count", 0))
            sk.helpful_count = int(st.get("helpful_count", 0))
            sk.correction_count = int(st.get("correction_count", 0))
            sk.last_used_at = int(st.get("last_used_at", 0))
            sk.needs_review = bool(
                sk.status == "active"
                and sk.correction_count >= max(1, demote_thr)
                and sk.correction_count > sk.helpful_count
            )
            out.append(sk)
        return out

    async def get_skill(self, skill_id: str) -> SkillRecord | None:
        sid = normalize_skill_id(skill_id)
        if not sid:
            return None
        items = await self.list_skills(include_archived=True)
        return next((x for x in items if x.skill_id == sid), None)

    async def load_skill(self, skill_id: str, *, trust_tier: str = "") -> dict[str, Any]:
        """主脑按需加载一份生效技能的完整步骤，同时记录使用统计。"""
        sk = await self.get_skill(skill_id)
        if sk is None:
            return {"ok": False, "error": f"未找到技能: {skill_id}"}
        if sk.status != "active":
            return {"ok": False, "error": f"技能 {sk.skill_id} 已归档停用"}
        if trust_tier and trust_tier not in sk.allowed_tiers:
            return {"ok": False, "error": f"技能 {sk.skill_id} 不允许在当前场合 ({trust_tier}) 使用"}
        now = int(time.time() * 1000)
        if self.db is not None:
            try:
                await self.db.execute(
                    """INSERT INTO skill_stats(skill_id, load_count, helpful_count, correction_count, last_used_at, updated_at)
                       VALUES(?, 1, 0, 0, ?, ?)
                       ON CONFLICT(skill_id) DO UPDATE
                       SET load_count = load_count + 1, last_used_at = excluded.last_used_at, updated_at = excluded.updated_at""",
                    (sk.skill_id, now, now),
                )
            except Exception:
                pass
        sk.load_count += 1
        sk.last_used_at = now
        return {
            "ok": True,
            "skill_id": sk.skill_id,
            "name": sk.name,
            "version": sk.version,
            "when_to_use": sk.when_to_use,
            "instructions": sk.body,
        }

    async def save_skill(
        self,
        *,
        skill_id: str,
        name: str,
        description: str,
        when_to_use: str,
        body: str,
        allowed_tiers: list[str] | None = None,
        status: str = "active",
        source: str = "owner_webui",
    ) -> dict[str, Any]:
        sid = normalize_skill_id(skill_id)
        if not sid:
            return {"ok": False, "error": "skill_id 仅允许小写字母/数字/下划线/短横线（2~48字符）"}
        clean_body = str(body or "").strip()[:4000]
        if len(clean_body) < 10:
            return {"ok": False, "error": "技能步骤正文过短（至少 10 字）"}
        if allowed_tiers is None:
            tiers = list(_DEFAULT_TIERS)
        else:
            raw_tiers = [str(t).strip() for t in allowed_tiers if str(t).strip()]
            invalid = [t for t in raw_tiers if t not in _VALID_TIERS]
            if invalid or not raw_tiers:
                return {
                    "ok": False,
                    "error": f"非法的 allowed_tiers: {invalid or '空列表'}（仅支持 {sorted(_VALID_TIERS)}）",
                }
            tiers = list(dict.fromkeys(raw_tiers))
        st_val = "archived" if str(status or "active").strip().lower() == "archived" else "active"

        prev = self._cache.get(sid)
        next_ver = 1
        sp = self._skill_path(sid)
        if prev is not None and sp.is_file():
            next_ver = prev.version + 1
            # 变更前备份历史版本，支持随时一键回滚
            hdir = self._history_dir(sid)
            hdir.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(hdir / f"v{prev.version}.md", sp.read_text(encoding="utf-8"))
            old_hist = sorted(hdir.glob("v*.md"), key=lambda p: p.stat().st_mtime)
            for stale in old_hist[:-10]:
                try:
                    stale.unlink()
                except OSError:
                    pass

        now = int(time.time() * 1000)
        meta = {
            "id": sid,
            "name": str(name or sid).strip()[:64],
            "description": str(description or "").strip()[:200],
            "when_to_use": str(when_to_use or "").strip()[:160],
            "allowed_tiers": tiers,
            "status": st_val,
            "version": next_ver,
            "source": str(source or "owner_webui")[:64],
            "updated_at": now,
        }
        _atomic_write_text(sp, _render_skill_markdown(meta, clean_body))
        self.reload()
        rec = await self.get_skill(sid)
        callback = getattr(self, "on_change", None)
        if callable(callback):
            try:
                callback("skill_updated")
            except Exception:
                pass
        return {"ok": True, "skill": rec.to_dict() if rec else meta}

    async def set_status(self, skill_id: str, status: str) -> dict[str, Any]:
        sk = await self.get_skill(skill_id)
        if sk is None:
            return {"ok": False, "error": f"技能不存在: {skill_id}"}
        return await self.save_skill(
            skill_id=sk.skill_id,
            name=sk.name,
            description=sk.description,
            when_to_use=sk.when_to_use,
            body=sk.body,
            allowed_tiers=sk.allowed_tiers,
            status=status,
            source="owner_status_change",
        )

    async def record_feedback(self, skill_id: str, *, helpful: bool, auto_archive: bool = False) -> dict[str, Any]:
        sk = await self.get_skill(skill_id)
        if sk is None:
            return {"ok": False, "error": f"技能不存在: {skill_id}"}
        now = int(time.time() * 1000)
        if self.db is not None:
            col = "helpful_count" if helpful else "correction_count"
            await self.db.execute(
                f"""INSERT INTO skill_stats(skill_id, load_count, helpful_count, correction_count, last_used_at, updated_at)
                    VALUES(?, 0, ?, ?, 0, ?)
                    ON CONFLICT(skill_id) DO UPDATE
                    SET {col} = {col} + 1, updated_at = excluded.updated_at""",
                (sk.skill_id, 1 if helpful else 0, 0 if helpful else 1, now),
            )
        updated = await self.get_skill(sk.skill_id)
        if auto_archive and updated is not None and updated.needs_review:
            await self.set_status(sk.skill_id, "archived")
            updated = await self.get_skill(sk.skill_id)
        return {"ok": True, "skill": updated.to_dict() if updated else sk.to_dict()}

    def list_history(self, skill_id: str) -> list[int]:
        sid = normalize_skill_id(skill_id)
        if not sid:
            return []
        hdir = self._history_dir(sid)
        if not hdir.is_dir():
            return []
        vers: list[int] = []
        for p in hdir.glob("v*.md"):
            m = re.fullmatch(r"v(\d+)\.md", p.name)
            if m:
                vers.append(int(m.group(1)))
        return sorted(vers, reverse=True)

    async def rollback(self, skill_id: str, version: int) -> dict[str, Any]:
        sid = normalize_skill_id(skill_id)
        hp = self._history_dir(sid) / f"v{int(version)}.md"
        if not hp.is_file():
            return {"ok": False, "error": f"未找到技能 {sid} 的 v{version} 快照"}
        meta, body = _parse_skill_markdown(hp.read_text(encoding="utf-8"), sid)
        return await self.save_skill(
            skill_id=sid,
            name=str(meta.get("name") or sid),
            description=str(meta.get("description") or ""),
            when_to_use=str(meta.get("when_to_use") or ""),
            body=body,
            allowed_tiers=meta.get("allowed_tiers"),
            status="active",
            source=f"rollback_v{version}",
        )

    async def seed_starter_templates(self) -> dict[str, Any]:
        created: list[str] = []
        for tpl in STARTER_SKILLS:
            if tpl["skill_id"] in self._cache:
                continue
            res = await self.save_skill(
                skill_id=tpl["skill_id"],
                name=tpl["name"],
                description=tpl["description"],
                when_to_use=tpl["when_to_use"],
                body=tpl["body"],
                allowed_tiers=tpl["allowed_tiers"],
                status="active",
                source="starter_template",
            )
            if res.get("ok"):
                created.append(tpl["skill_id"])
        return {"ok": True, "created": created, "total": len(self._cache)}
