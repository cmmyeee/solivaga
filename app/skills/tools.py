"""注册 `skill_load`（按需加载）与 `skill_propose`（走 PR 提案箱）到 ToolRegistry。"""

from __future__ import annotations

from typing import Any

from app.config import ConfigManager
from app.memory.scopes import resolve_trust_tier
from app.plugins.registry import ToolContext, ToolRegistry, ToolSpec
from .store import SkillStore, normalize_skill_id


def register_skill_tools(
    registry: ToolRegistry,
    *,
    config: ConfigManager,
    skill_store: SkillStore,
    proposal_store: Any = None,
) -> None:
    def _skills_enabled() -> bool:
        return bool(getattr(config.app.growth, "skills_enabled", True))

    def _has_any_active() -> bool:
        return _skills_enabled() and skill_store.has_active_skills()

    async def handle_skill_load(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        sid = str(args.get("skill_id") or "").strip()
        if not sid:
            return {"ok": False, "error": "请提供 skill_id"}
        tier = str(ctx.trust_tier or "").strip() or resolve_trust_tier(
            platform=ctx.platform,
            chat_type=ctx.chat_type,
            is_owner=ctx.is_owner,
            stream_id=ctx.stream_id,
        )
        return await skill_store.load_skill(sid, trust_tier=tier)

    async def handle_skill_propose(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        sid = normalize_skill_id(str(args.get("skill_id") or ""))
        name = str(args.get("name") or "").strip()[:64]
        desc = str(args.get("description") or "").strip()[:200]
        when = str(args.get("when_to_use") or "").strip()[:160]
        body = str(args.get("body") or "").strip()[:4000]
        tiers = args.get("allowed_tiers") if isinstance(args.get("allowed_tiers"), list) else None
        ev_ids = [str(x).strip() for x in (args.get("evidence_msg_ids") or []) if str(x).strip()]
        if not sid or not name or len(body) < 10:
            return {"ok": False, "error": "skill_id（小写英文/数字）、name 和至少 10 字的 body 为必填"}

        exists = (await skill_store.get_skill(sid)) is not None
        kind = "skill_update" if exists else "skill_create"
        payload = {
            "skill_id": sid,
            "name": name,
            "description": desc,
            "when_to_use": when,
            "body": body,
            "allowed_tiers": tiers or ["owner_private", "trusted_dm", "group_social"],
        }
        if proposal_store is None:
            return {"ok": False, "error": "成长提案箱未挂载"}
        res = await proposal_store.submit_proposal(
            kind=kind,
            title=f"{'更新' if exists else '新增'}软技能：{name} ({sid})",
            summary=desc or when or f"从实战总结的技能 {name}",
            payload=payload,
            evidence_msg_ids=ev_ids,
            source=f"tool_skill_propose:{ctx.stream_id}",
            bypass_evidence_gate=True,  # 技能提案仍会过 Critic 审稿 + 主人一票批准，绝不直接写入生效态
        )
        return {
            "ok": bool(res.get("ok", True)),
            "decision": res.get("decision"),
            "proposal_id": (res.get("proposal") or {}).get("proposal_id", ""),
            "reason": res.get("reason") or "已提交至成长提案箱，等待主人批准后生效",
        }

    registry.register(
        ToolSpec(
            name="skill_load",
            description="按需读取【按需软技能目录】中某个技能的完整操作步骤（零常驻占用，仅场景匹配时调用）。",
            parameters={
                "type": "object",
                "properties": {
                    "skill_id": {"type": "string", "description": "目录中的技能 ID"},
                },
                "required": ["skill_id"],
            },
            handler=handle_skill_load,
            category="skills",
            is_enabled=_has_any_active,
            read_only=True,
            public_safe=True,
            deferred=False,
        )
    )

    registry.register(
        ToolSpec(
            name="skill_propose",
            description="把一套反复验证有效的玩法/核查/协作经验整理成 SKILL.md 提案提交给主人审核（不会直接覆盖生效技能）。",
            parameters={
                "type": "object",
                "properties": {
                    "skill_id": {"type": "string", "description": "小写英文/数字/下划线标识，如 fact_check_rumor"},
                    "name": {"type": "string", "description": "简短中文技能名"},
                    "description": {"type": "string", "description": "一句话说明技能用途"},
                    "when_to_use": {"type": "string", "description": "触发场景描述"},
                    "body": {"type": "string", "description": "清晰可执行的 2~5 步 Markdown 操作经验"},
                    "allowed_tiers": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "允许使用的信任域（默认排除 public_square）",
                    },
                    "evidence_msg_ids": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["skill_id", "name", "body"],
            },
            handler=handle_skill_propose,
            category="skills",
            is_enabled=_skills_enabled,
            owner_private_only=False,
            public_safe=False,
            deferred=True,
        )
    )
