"""Static system-prefix rendering (persona, SELF.md, rules, protocol, system hash)."""
from __future__ import annotations

from datetime import date, datetime
from typing import Any

from app.config import ConfigManager

from .prompt_overrides import DEFAULT_PLANNER_FORMAT, DEFAULT_PLANNER_RULES


def resolve_planner_model_name(config: ConfigManager) -> str:
    try:
        roles = getattr(config.models, "roles", None)
        pid = str(getattr(roles, "planner", "") or "").strip()
        for p in getattr(config.models, "providers", None) or []:
            if str(getattr(p, "id", "") or "") == pid:
                return str(getattr(p, "model", "") or "").strip()
    except Exception:
        pass
    return ""


def self_days_online_hint(config: ConfigManager, self_timeline: Any = None) -> str:
    """「在线第 N 天」每天都会变，只能进动态区；放进静态前缀会让 KV 前缀每天作废一次。"""
    try:
        born_date = str(getattr(config.app.persona, "born_date", "") or "").strip()
        if not born_date and self_timeline is not None:
            born_date = str(getattr(self_timeline, "born_date", "") or "").strip()
        born = date.fromisoformat(born_date[:10])
        days = max(1, (datetime.now().date() - born).days + 1)
        return f" | 已在线生活第 {days} 天"
    except Exception:
        return ""


def render_self_existence_block(config: ConfigManager, self_timeline: Any = None) -> str:
    """极简客观的本体自知卡 + 成长里程碑（位于静态系统前缀，复用 KV-Cache）。"""
    born_date = str(getattr(config.app.persona, "born_date", "") or "").strip()
    if not born_date and self_timeline is not None:
        born_date = str(getattr(self_timeline, "born_date", "") or "").strip()
    owner_name = str(getattr(config.app.persona, "owner_name", "") or "主人").strip() or "主人"
    model_name = resolve_planner_model_name(config)
    model_line = (
        f"- 当前主脑模型：`{model_name}`；模型可升级，记忆、日记与人格演化在本地延续。"
        if model_name
        else "- 底层模型可升级；记忆、日记与人格演化在本地延续。"
    )
    lines = [
        "【存在事实（仅在相关时自然提及）】",
        f"- 你生于 {born_date}，运行在{owner_name}电脑上的 SoulFlow；所有群、私聊、网页与独处共享同一记忆、作息与心流。"
        if born_date
        else f"- 你运行在{owner_name}电脑上的 SoulFlow；所有群、私聊、网页与独处共享同一记忆、作息与心流。",
        model_line,
    ]
    tl_txt = ""
    if self_timeline is not None and hasattr(self_timeline, "render_prompt_lines"):
        try:
            tl_txt = str(self_timeline.render_prompt_lines(limit=4) or "").strip()
        except Exception:
            tl_txt = ""
    if tl_txt:
        lines.append("【成长时间线】")
        lines.append(tl_txt)
    return "\n".join(lines)


def render_living_self_md(self_model: Any) -> str:
    if self_model is not None and hasattr(self_model, "render_prompt_block"):
        try:
            return str(self_model.render_prompt_block() or "").strip()
        except Exception:
            return ""
    return ""


def render_meme_palette(meme_vault: Any) -> str:
    if meme_vault is not None and hasattr(meme_vault, "render_palette_block"):
        try:
            return str(meme_vault.render_palette_block(limit=16) or "").strip()
        except Exception:
            return ""
    return ""


def build_planner_system_prompt(
    config: ConfigManager,
    *,
    self_model: Any = None,
    self_timeline: Any = None,
    meme_vault: Any = None,
) -> tuple[str, str]:
    """Return ``(system_content, system_hash)``; hash is over the exact content bytes."""
    from app.brain.hot_session import hash_system_prompt

    default_fmt = DEFAULT_PLANNER_FORMAT
    planner_format = (
        config.get_prompt("planner_format", default_fmt)
        if hasattr(config, "get_prompt")
        else default_fmt
    )
    planner_rules = (
        config.get_prompt("planner_rules", DEFAULT_PLANNER_RULES)
        if hasattr(config, "get_prompt")
        else DEFAULT_PLANNER_RULES
    )
    meme_palette = render_meme_palette(meme_vault)
    style_body = f"{planner_rules}\n\n{meme_palette}" if meme_palette else planner_rules
    self_existence_block = render_self_existence_block(config, self_timeline)
    living_self_md = render_living_self_md(self_model)
    if living_self_md:
        read_core = getattr(config, "read_core_persona_text", None)
        core_only = read_core() if callable(read_core) else config.read_persona_text()
        identity_xml = (
            f"<identity>\n{core_only}\n\n{self_existence_block}\n</identity>\n\n"
            f"<self_model>\n"
            f"【活体自我模型（SELF.md · 经睡眠期证据整合持续演化；若与上方核心主干冲突，一律以核心主干为准）】\n"
            f"{living_self_md}\n</self_model>"
        )
    else:
        persona_text = config.read_persona_text()
        voice_text = config.read_voice_style_text() if hasattr(config, "read_voice_style_text") else ""
        voice_block = (
            f"\n\n【我自己养成的口吻与语感（若与核心人设冲突以核心为准）】\n{voice_text}"
            if voice_text
            else ""
        )
        identity_xml = f"<identity>\n{persona_text}{voice_block}\n\n{self_existence_block}\n</identity>"
    system_content = (
        f"{identity_xml}\n\n"
        f"<speaking_style>\n{style_body}\n</speaking_style>\n\n"
        f"<output_protocol>\n{planner_format}\n</output_protocol>"
    )
    return system_content, hash_system_prompt(system_content)
