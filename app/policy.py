"""Single source of truth for surfaces, privacy modes, and capabilities.

This module deliberately depends only on the standard library and the pure
string predicates in ``app.memory.scopes``.  Higher layers (brain, plugins,
server) may import it; it must never import them back.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import posixpath
import re
from typing import Any, Literal

from app.memory.scopes import (
    scope_is_group,
    scope_is_private,
    scope_is_public_thread,
    scope_is_web,
)

PrivacyMode = Literal["unified", "strict"]
Surface = Literal[
    "owner_private",
    "trusted_dm",
    "group_social",
    "public_square",
    "autonomy_solo",
    "autonomy_evolve",
]


@dataclass(frozen=True)
class SurfacePolicy:
    surface: Surface
    trust_tier: str
    can_use_owner_tools: bool
    can_mutate_self: bool
    can_read_self_layer: bool
    can_read_owner_artifacts: bool
    can_read_all_streams_in_strict: bool
    can_create_person: bool
    allow_public_unsafe_tools: bool

    @property
    def tool_tier(self) -> str:
        """Tier used by ToolSpec.allowed_tiers checks."""
        return self.trust_tier


SURFACE_POLICIES: dict[Surface, SurfacePolicy] = {
    "owner_private": SurfacePolicy(
        "owner_private", "owner_private", True, True, True, True, True, True, True
    ),
    "trusted_dm": SurfacePolicy(
        "trusted_dm", "trusted_dm", False, False, False, False, False, True, True
    ),
    "group_social": SurfacePolicy(
        "group_social", "group_social", False, False, False, False, False, True, True
    ),
    "public_square": SurfacePolicy(
        "public_square", "public_square", False, False, False, False, False, False, False
    ),
    "autonomy_solo": SurfacePolicy(
        "autonomy_solo", "group_social", False, False, True, False, False, True, True
    ),
    "autonomy_evolve": SurfacePolicy(
        "autonomy_evolve", "group_social", False, True, True, False, False, True, True
    ),
}


def _field(ctx_or_fields: Any, name: str, default: Any = "") -> Any:
    if isinstance(ctx_or_fields, Mapping):
        return ctx_or_fields.get(name, default)
    return getattr(ctx_or_fields, name, default)


def _text(value: Any) -> str:
    return str(value or "").strip().lower()


def resolve_privacy_mode(
    *, unified_memory_pool: bool = True, strict_group_privacy: bool = False
) -> PrivacyMode:
    """Explicit strict isolation wins; otherwise the single shared brain is default."""
    return "strict" if (strict_group_privacy or not unified_memory_pool) else "unified"


def privacy_mode_from_config(cfg: Any) -> PrivacyMode:
    """Accept ConfigManager, AppConfig, MemoryConfig, or a mapping."""
    if cfg is None:
        return "unified"
    app_cfg = _field(cfg, "app", cfg)
    mem_cfg = _field(app_cfg, "memory", app_cfg)
    return resolve_privacy_mode(
        unified_memory_pool=bool(_field(mem_cfg, "unified_memory_pool", True)),
        strict_group_privacy=bool(_field(mem_cfg, "strict_group_privacy", False)),
    )


def resolve_surface(ctx_or_fields: Any) -> Surface:
    """Resolve exactly one of the six mutually exclusive surfaces."""
    stream_id = str(_field(ctx_or_fields, "stream_id", "") or "").strip()
    sid_low = stream_id.lower()
    platform = _text(_field(ctx_or_fields, "platform", ""))
    chat_type = _text(_field(ctx_or_fields, "chat_type", ""))
    trust_tier = _text(_field(ctx_or_fields, "trust_tier", ""))
    autonomy_mode = _text(_field(ctx_or_fields, "autonomy_mode", ""))
    trigger_type = _text(_field(ctx_or_fields, "trigger_type", ""))
    is_owner = bool(_field(ctx_or_fields, "is_owner", False))

    # 1. Public square is always the strictest surface, even for owner speech.
    if chat_type == "public_thread" or scope_is_public_thread(sid_low) or trust_tier == "public_square":
        return "public_square"

    # 2. Autonomy is never allowed to disguise itself as Web/owner.
    if sid_low.startswith("autonomy:"):
        if autonomy_mode == "self_evolve" or trigger_type == "self_evolve":
            return "autonomy_evolve"
        if chat_type == "group" or trust_tier == "group_social":
            return "group_social"
        return "autonomy_solo"

    # 3. Web console is the owner private surface.
    if platform == "web" or chat_type == "web" or scope_is_web(sid_low):
        return "owner_private"

    # 4. Private chats are owner-only or trusted DM based on who is speaking.
    if chat_type == "private" or scope_is_private(sid_low):
        return "owner_private" if is_owner else "trusted_dm"

    # 5. Everything else is social group context (including owner in a group).
    return "group_social"


def policy_for(ctx: Any) -> SurfacePolicy:
    return SURFACE_POLICIES[resolve_surface(ctx)]


def tool_allowed_by_policy(spec: Any, ctx: Any) -> bool:
    """Apply the single capability matrix to tool visibility/execution."""
    policy = policy_for(ctx)
    if policy.surface == "public_square" and not bool(getattr(spec, "public_safe", False)):
        return False
    if bool(getattr(spec, "owner_private_only", False)) and not policy.can_use_owner_tools:
        return False
    allowed_tiers = getattr(spec, "allowed_tiers", None)
    if allowed_tiers is not None:
        tiers = {str(x) for x in allowed_tiers}
        if tiers == {"owner_private"}:
            return policy.can_use_owner_tools
        return policy.trust_tier in tiers
    return True


def _normalize_rel(rel_path: str) -> str | None:
    raw = str(rel_path or "").strip().replace("\\", "/")
    if not raw or raw.startswith("/") or ":" in raw:
        return None
    norm = posixpath.normpath(raw).lstrip("/")
    if norm in ("", ".", "..") or norm.startswith("../"):
        return None
    return norm


def _under(low: str, prefix: str) -> bool:
    base = prefix.rstrip("/")
    return low == base or low.startswith(base + "/")


def _public_knowledge_path(low: str) -> bool:
    # V2 knowledge files live under archive/kb; knowledge/ is accepted as the
    # explicitly named public-knowledge namespace for future providers.
    return _under(low, "archive/kb") or _under(low, "knowledge")


def _safe_stream_token(stream_id: Any) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(stream_id or "").strip()).lower()


def _diary_same_stream(leaf: str, ctx: Any) -> bool:
    token = _safe_stream_token(_field(ctx, "stream_id", ""))
    return bool(token) and leaf.lower().startswith(token + "_")


def _looks_private_diary(leaf: str) -> bool:
    return "_private_" in leaf.lower() or leaf.lower().startswith("private_")


def can_open_vault_path(
    ctx: Any, rel_path: str, *, privacy_mode: PrivacyMode
) -> tuple[bool, str]:
    """Path-level vault read gate.  Metadata checks stay with the caller."""
    norm = _normalize_rel(rel_path)
    if norm is None:
        return False, "安全隔离：记忆档案路径无效。"
    low = norm.lower()
    policy = policy_for(ctx)
    surface = policy.surface

    if surface == "owner_private":
        return True, ""
    if surface == "public_square":
        if _public_knowledge_path(low):
            return True, ""
        return False, "安全隔离：公开评论区只能打开公开知识档案。"
    if surface in ("autonomy_solo", "autonomy_evolve"):
        if _under(low, "self") or _public_knowledge_path(low):
            return True, ""
        return False, "安全隔离：自主回合仅允许只读自我层与公开知识档案。"

    # trusted_dm / group_social: never their own self layer, other people, or
    # owner artifacts; diary/private handling is gated by privacy mode.
    if _under(low, "owner_artifacts") or _under(low, "persons") or _under(low, "self"):
        return False, "安全隔离：该档案仅允许在主人私密入口打开。"
    if _under(low, "diaries"):
        leaf = low[len("diaries/") :] if low.startswith("diaries/") else ""
        same = _diary_same_stream(leaf, ctx)
        if _looks_private_diary(leaf) and not same:
            return False, "隐私保护：他人的私聊日记仅对主人开放。"
        if privacy_mode == "strict" and not same:
            return False, "隐私保护：严格隔离模式下只能打开当前窗口的日记。"
        return True, ""
    if privacy_mode == "strict":
        # No stream id is encoded in non-diary archive paths; fail closed in strict.
        if _public_knowledge_path(low):
            return True, ""
        return False, "隐私保护：严格隔离模式下该档案不属于当前窗口。"
    return True, ""


def memory_unit_visible(unit: Any, ctx: Any, *, privacy_mode: PrivacyMode) -> bool:
    """Visibility gate for V2 memory units (SQL-compatible semantics)."""
    if unit is None:
        return False
    surface = resolve_surface(ctx)
    vis = str(_field(unit, "visibility", "") or "")
    if surface == "public_square":
        return vis == "global"
    if surface == "owner_private":
        return True
    if surface in ("autonomy_solo", "autonomy_evolve"):
        if vis == "global" or vis == "stream:autonomy:self":
            return True
        if privacy_mode == "unified" and vis.startswith("stream:") and scope_is_group(vis[7:]):
            return True
        return False
    # trusted_dm / group_social
    if privacy_mode == "unified":
        return True
    sid = str(_field(ctx, "stream_id", "") or "")
    if vis == "global" or (sid and vis == f"stream:{sid}"):
        return True
    if surface == "trusted_dm":
        pid = str(_field(ctx, "person_id", "") or "")
        if pid and vis == f"private:{pid}":
            return True
    return False



def episode_visibility_for(ctx: Any, *, privacy_mode: PrivacyMode) -> str:
    policy = policy_for(ctx)
    surface = policy.surface
    sid = str(_field(ctx, "stream_id", "") or "").strip()
    pid = str(_field(ctx, "person_id", "") or "").strip()
    if surface == "public_square":
        return "global"
    if surface == "owner_private":
        if privacy_mode == "strict":
            return "owner_only"
        return f"stream:{sid}" if sid else "global"
    if surface in ("autonomy_solo", "autonomy_evolve"):
        return "stream:autonomy:self"
    if surface == "trusted_dm":
        return f"private:{pid}" if pid else "owner_only"
    return f"stream:{sid}" if sid else "global"


def can_read_cross_stream_history(
    ctx: Any, target_stream_id: str, target_chat_type: str, *, privacy_mode: PrivacyMode
) -> bool:
    surface = resolve_surface(ctx)
    target_sid = str(target_stream_id or "").strip()
    current_sid = str(_field(ctx, "stream_id", "") or "").strip()
    target_type = _text(target_chat_type)
    if surface == "public_square":
        return target_sid == current_sid
    if surface == "owner_private":
        return True
    if surface in ("autonomy_solo", "autonomy_evolve"):
        return target_type == "group" or target_sid == "autonomy:self"
    if privacy_mode == "unified":
        return target_type != "public_thread" and not scope_is_public_thread(target_sid)
    return target_sid == current_sid
