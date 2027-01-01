"""Static system-prefix rendering (persona, SELF.md, rules, protocol, system hash)."""
from __future__ import annotations

from datetime import date, datetime
from typing import Any

from app.config import ConfigManager

from .prompt_overrides import DEFAULT_PLANNER_FORMAT, DEFAULT_PLANNER_RULES, DEFAULT_VOICE_ANCHORS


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
            return str(meme_vault.render_palette_block(limit=12) or "").strip()
        except Exception:
            return ""
    return ""


def render_voice_anchors(config: ConfigManager) -> str:
    try:
        if hasattr(config, "get_prompt"):
            return str(config.get_prompt("voice_anchors", DEFAULT_VOICE_ANCHORS) or "").strip()
    except Exception:
        pass
    return DEFAULT_VOICE_ANCHORS.strip()


def render_voice_style_block(config: ConfigManager) -> str:
    try:
        voice_text = str(config.read_voice_style_text() or "").strip() if hasattr(config, "read_voice_style_text") else ""
    except Exception:
        voice_text = ""
    if not voice_text:
        return ""
    return f"【我自己养成的口吻与语感（若与核心人设冲突以核心为准）】\n{voice_text}"


def build_planner_system_prompt(
    config: ConfigManager,
    *,
    self_model: Any = None,
    self_timeline: Any = None,
    meme_vault: Any = None,
    include_meme_palette: bool = True,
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
    # Only channels that declare supports_meme get the stock sticker list. Everything
    # before <speaking_style> stays byte-identical across channels so the KV prefix is shared.
    meme_palette = render_meme_palette(meme_vault) if include_meme_palette else ""
    voice_anchors = render_voice_anchors(config)
    voice_block = render_voice_style_block(config)
    style_parts = [planner_rules]
    if voice_anchors:
        style_parts.append(voice_anchors)
    if voice_block:
        style_parts.append(voice_block)
    if meme_palette:
        style_parts.append(meme_palette)
    style_body = "\n\n".join(p for p in style_parts if p)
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
        identity_xml = f"<identity>\n{persona_text}\n\n{self_existence_block}\n</identity>"
    system_content = (
        f"{identity_xml}\n\n"
        f"<speaking_style>\n{style_body}\n</speaking_style>\n\n"
        f"<output_protocol>\n{planner_format}\n</output_protocol>"
    )
    return system_content, hash_system_prompt(system_content)


def inspect_assembled_system_prompts(
    config: Any,
    *,
    self_model: Any = None,
    self_timeline: Any = None,
    meme_vault: Any = None,
) -> dict[str, Any]:
    """把「实际拼给模型的完整固定 System Prompt」按分段透视出来（挂在 GET /api/config/prompts 的 assembled 字段）。

    必须复用 build_planner_system_prompt / build_autonomy_messages 的同源组装逻辑，绝不手抄一份会漂移的假预览。
    """
    from app.memory.compaction import estimate_text_tokens
    from app.brain.prompt_overrides import (
        DEFAULT_AUTONOMY_SYSTEM,
        DEFAULT_PLANNER_FORMAT,
        DEFAULT_PLANNER_RULES,
    )

    def _get(key: str, default: str) -> str:
        try:
            if hasattr(config, "get_prompt"):
                return str(config.get_prompt(key, default) or default)
        except Exception:
            pass
        return default

    def _seg(
        seg_id: str,
        label: str,
        xml_section: str,
        source_type: str,
        content: Any,
        *,
        prompt_key: str = "",
        nav_target: str = "",
        active: bool | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        txt = str(content or "")
        return {
            "id": seg_id,
            "label": label,
            "xml_section": xml_section,
            "source_type": source_type,
            "prompt_key": prompt_key,
            "nav_target": nav_target,
            "active": bool(txt.strip()) if active is None else bool(active),
            "chars": len(txt),
            "content": txt,
            "note": note,
        }

    read_core = getattr(config, "read_core_persona_text", None)
    core_only = str(read_core() or "") if callable(read_core) else str(config.read_persona_text() or "")
    persona_full = str(config.read_persona_text() or "")
    voice_text = (
        str(config.read_voice_style_text() or "") if hasattr(config, "read_voice_style_text") else ""
    )
    self_existence = render_self_existence_block(config, self_timeline)
    living_self = render_living_self_md(self_model)
    planner_rules = _get("planner_rules", DEFAULT_PLANNER_RULES)
    voice_anchors = render_voice_anchors(config)
    planner_format = _get("planner_format", DEFAULT_PLANNER_FORMAT)
    meme_palette = render_meme_palette(meme_vault)
    persona_seg = core_only if living_self else persona_full

    planner_full, planner_hash = build_planner_system_prompt(
        config, self_model=self_model, self_timeline=self_timeline, meme_vault=meme_vault
    )
    planner_segments = [
        _seg(
            "persona_core", "核心人设 (persona.md)", "<identity>", "editable_prompt",
            persona_seg, prompt_key="persona_core", nav_target="memory:identity",
        ),
        _seg("self_existence", "存在事实 + 成长时间线", "<identity>", "auto_generated", self_existence),
        _seg(
            "self_model", "活体自我模型 SELF.md", "<self_model>", "dynamic_store", living_self,
            nav_target="memory:self_model", active=bool(living_self.strip()),
            note="" if living_self.strip() else "SELF.md 为空：仅使用核心人设 persona.md",
        ),
        _seg(
            "planner_rules", "说话方式", "<speaking_style>", "editable_prompt", planner_rules,
            prompt_key="planner_rules",
        ),
        _seg(
            "voice_anchors", "活体语感示范", "<speaking_style>", "editable_prompt", voice_anchors,
            prompt_key="voice_anchors", active=bool(voice_anchors.strip()),
        ),
        _seg(
            "voice_style", "我自己养成的口吻与语感", "<speaking_style>", "dynamic_store", voice_text,
            nav_target="memory:voice",
            active=bool(voice_text.strip()),
            note="" if voice_text.strip() else "voice_style 为空",
        ),
        _seg(
            "meme_palette", "常驻表情包清单（KV 锁 1 小时）", "<speaking_style>", "auto_generated", meme_palette,
            nav_target="channels:media", active=bool(meme_palette.strip()),
            note=(
                (
                    lambda _cnt: f"{_cnt} 条"
                )(
                    len(meme_vault.palette_meme_ids(limit=12))
                    if (meme_vault is not None and callable(getattr(meme_vault, "palette_meme_ids", None)))
                    else max(
                        sum(1 for ln in meme_palette.splitlines() if ln.strip().startswith("- ")),
                        1,
                    )
                )
                if meme_palette.strip()
                else "表情库未启用或为空"
            ) + "（仅 supports_meme 通道拼接）",
        ),
        _seg(
            "planner_format", "输出协议", "<output_protocol>", "editable_prompt", planner_format,
            prompt_key="planner_format",
        ),
    ]

    # 自主探索：直接调用真实组装函数（白天口径），确保与线上 messages[0] 字节一致。
    auto_full = ""
    auto_body = ""
    auto_night_body = ""
    try:
        from app.brain.prompt_autonomy import build_autonomy_messages
        from app.brain.prompt_types import PromptRuntimeEnv
        from app.memory.recall import RecallBundle
        from app.schemas import SelfState

        _env = PromptRuntimeEnv(
            config=config, self_model=self_model, self_timeline=self_timeline, meme_vault=meme_vault
        )
        _auto_kwargs = dict(
            self_state=SelfState(),
            recall=RecallBundle(),
            intentions_snapshot="",
            candidate_streams=[],
            recent_traces=[],
            mode_hint="auto",
        )
        _day = build_autonomy_messages(_env, quiet_hours_active=False, **_auto_kwargs)
        _night = build_autonomy_messages(_env, quiet_hours_active=True, **_auto_kwargs)
        auto_full = str(_day[0].get("content") or "")
        _night_full = str(_night[0].get("content") or "")
        _marker = "\n\n---\n"
        _idx = auto_full.rfind(_marker)
        auto_body = auto_full[_idx + len(_marker):] if _idx >= 0 else auto_full
        _nidx = _night_full.rfind(_marker)
        auto_night_body = _night_full[_nidx + len(_marker):] if _nidx >= 0 else _night_full
    except Exception:
        auto_full = ""

    _day_lines = [ln.strip() for ln in auto_body.splitlines() if ln.strip()]
    _night_diff_lines = [
        ln.strip()
        for ln in auto_night_body.splitlines()
        if ln.strip() and ln.strip() not in _day_lines
    ]
    from app.brain.prompt_overrides import safe_render as _safe_render

    _auto_tpl = _get("autonomy_system", DEFAULT_AUTONOMY_SYSTEM)
    _auto_day_only = _safe_render(
        _auto_tpl,
        quiet_rule="现在不是休息时段，可以自己冲浪看乐子，真遇到新鲜好玩的才去挑个窗口冒句泡，没话就 silent。",
        dsh_rule="",
    )
    _night_note = (
        "夜间休息时段 {quiet_rule} 切换为：" + " ".join(_night_diff_lines)[:120]
        if _night_diff_lines
        else "夜间与白天口径相同"
    )
    autonomy_segments = [
        _seg(
            "persona_core", "核心人设 (persona.md)", "(直接拼接)", "editable_prompt",
            persona_seg, prompt_key="persona_core", nav_target="memory:identity",
        ),
        _seg(
            "self_model", "活体自我模型 SELF.md", "(直接拼接)", "dynamic_store", living_self,
            nav_target="memory:self_model", active=bool(living_self.strip()),
            note="" if living_self.strip() else "SELF.md 为空：仅用 persona.md",
        ),
        _seg("self_existence", "存在事实 + 成长时间线", "(直接拼接)", "auto_generated", self_existence),
        _seg(
            "autonomy_system", "自主探索与分享规则（{quiet_rule} 已按白天口径渲染）", "(直接拼接)",
            "editable_prompt", _auto_day_only, prompt_key="autonomy_system",
            active=bool(_auto_day_only.strip()),
            note=_night_note,
        ),
        _seg(
            "voice_anchors", "活体语感示范", "(直接拼接)", "editable_prompt", voice_anchors,
            prompt_key="voice_anchors", active=bool(voice_anchors.strip()),
        ),
        _seg(
            "voice_style", "我自己养成的口吻与语感", "(直接拼接)", "dynamic_store", voice_text,
            nav_target="memory:voice", active=bool(voice_text.strip()),
            note="" if voice_text.strip() else "voice_style 为空",
        ),
    ]

    runtime_nudges: list[dict[str, Any]] = []
    try:
        from app.brain.planner_tools import (
            _FORCE_FINAL_NUDGE_JSON,
            _FORCE_FINAL_NUDGE_PLAIN,
            _MUST_REPLY_NUDGE_JSON,
            _MUST_REPLY_NUDGE_PLAIN,
        )
        from app.brain.planner import _cot_rescue_prompt

        _rc_tail = "（此处为刚中断的思考尾巴）"
        runtime_nudges = [
            {
                "id": "force_final_nudge_plain",
                "title": "工具步数用尽兜底（日常对话）",
                "when": "主脑连续调用工具达到步数上限后，追加为最后一条 user 催促",
                "source": "app/brain/planner_tools.py",
                "content": _FORCE_FINAL_NUDGE_PLAIN,
            },
            {
                "id": "force_final_nudge_json",
                "title": "工具步数用尽兜底（自主探索）",
                "when": "自主探索连续调用工具达到步数上限后，追加为最后一条 user 催促",
                "source": "app/brain/planner_tools.py",
                "content": _FORCE_FINAL_NUDGE_JSON,
            },
            {
                "id": "must_reply_nudge_plain",
                "title": "必回回合防静默催促（日常对话）",
                "when": "对方直接找说话的必回回合里模型试图沉默时追加",
                "source": "app/brain/planner_tools.py",
                "content": _MUST_REPLY_NUDGE_PLAIN,
            },
            {
                "id": "must_reply_nudge_json",
                "title": "必回回合防静默催促（自主探索）",
                "when": "自主任务必须回应的回合里模型试图沉默时追加",
                "source": "app/brain/planner_tools.py",
                "content": _MUST_REPLY_NUDGE_JSON,
            },
            {
                "id": "cot_rescue_plain",
                "title": "思考耗尽正文急救（日常对话）",
                "when": "模型把输出额度全花在思考上、没吐出正文时追加",
                "source": "app/brain/planner.py",
                "content": _cot_rescue_prompt(False, _rc_tail),
            },
            {
                "id": "cot_rescue_json",
                "title": "思考耗尽正文急救（自主探索）",
                "when": "自主探索思考超时用光输出额度、没吐出 JSON 时追加",
                "source": "app/brain/planner.py",
                "content": _cot_rescue_prompt(True, _rc_tail),
            },
        ]
    except Exception:
        runtime_nudges = []
    try:
        _bili = getattr(getattr(getattr(config, "app", None), "channels", None), "bilibili", None)
        _hint = str(getattr(_bili, "comment_style_hint", "") or "").strip()
        if _hint:
            runtime_nudges.append(
                {
                    "id": "bilibili_comment_style_hint",
                    "title": "B 站评论区场合分寸提示",
                    "when": "回复 B 站公开评论区时作为【当前场合分寸】注入",
                    "source": "config/app.yaml → channels.bilibili.comment_style_hint",
                    "content": _hint,
                }
            )
    except Exception:
        pass

    from app.brain.hot_session import hash_system_prompt

    return {
        "assemblies": [
            {
                "id": "planner_chat",
                "title": "主脑日常对话 · 完整固定 System Prompt",
                "description": "群聊、私聊、网页对话发给主脑模型时的完整 messages[0] 静态系统前缀（命中 KV-Cache）。",
                "role": "planner",
                "system_hash": planner_hash,
                "total_chars": len(planner_full),
                "approx_tokens": estimate_text_tokens(planner_full),
                "full_text": planner_full,
                "segments": planner_segments,
            },
            {
                "id": "autonomy_explore",
                "title": "自主探索 · 完整固定 System Prompt",
                "description": "后台独处冲浪与分享发给主脑的完整 system 前缀（展示白天/夜间两种 {quiet_rule} 说明）。",
                "role": "planner",
                "system_hash": hash_system_prompt(auto_full) if auto_full else "",
                "total_chars": len(auto_full),
                "approx_tokens": estimate_text_tokens(auto_full) if auto_full else 0,
                "full_text": auto_full,
                "segments": autonomy_segments,
            },
        ],
        "runtime_nudges": runtime_nudges,
    }
