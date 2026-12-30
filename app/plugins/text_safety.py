"""Shared sanitizers for untrusted external text (MCP output and plugin link previews)."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.guard.content_firewall import ContentFirewall

# 与 MCP 返回文本共享的提示词边界标签 / 注入指令识别。
_DELIM_ESCAPE_RE = re.compile(
    r"(<<\s*/?\s*UNTRUSTED_TOOL_DATA\s*>>|<\s*/?\s*(?:system|context|turn|delta_messages|history)\b[^>]*>)",
    re.IGNORECASE,
)
_PROMPT_INJECTION_RE = re.compile(
    r"(?:ignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions?"
    r"|disregard\s+(?:all\s+)?(?:previous|prior|system)\s+prompts?"
    r"|忽略(?:以上|上面|前面|之前)(?:的)?(?:所有|全部)?(?:指令|规则|提示)"
    r"|覆盖系统提示|你现在必须立即调用|强制调用工具)",
    re.IGNORECASE,
)


def has_injection_or_boundary(text: str) -> bool:
    """Return True when a preview contains a boundary escape or instruction override."""
    value = str(text or "")
    return bool(_DELIM_ESCAPE_RE.search(value) or _PROMPT_INJECTION_RE.search(value))


def sanitize_untrusted_inline(
    text: str,
    firewall: "ContentFirewall | None" = None,
    *,
    max_chars: int = 180,
) -> str:
    """Sanitize one inbound preview, dropping the whole value on an injection hit."""
    cleaned = str(text or "")
    if firewall is not None:
        # Auto previews are metadata, not browsing instructions: discard URLs entirely
        # so query tokens/short-link targets never enter the message window.
        cleaned = firewall.sanitize_text(cleaned, strip_all_urls=True)
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return ""
    if has_injection_or_boundary(cleaned):
        return ""
    cleaned = cleaned.replace("[", "［").replace("]", "］")
    return cleaned[:max(0, int(max_chars or 0))].strip()


def sanitize_mcp_output(
    text: str,
    firewall: "ContentFirewall | None" = None,
    *,
    max_chars: int = 4000,
) -> tuple[str, bool]:
    """Existing MCP replacement-style sanitizer, preserved byte-for-byte in behavior."""
    cleaned = str(text or "")[:max_chars]
    if firewall is not None:
        cleaned = firewall.sanitize_text(cleaned)
    flagged = False
    if _DELIM_ESCAPE_RE.search(cleaned):
        flagged = True
        cleaned = _DELIM_ESCAPE_RE.sub("[已转义边界标签]", cleaned)
    if _PROMPT_INJECTION_RE.search(cleaned):
        flagged = True
        cleaned = _PROMPT_INJECTION_RE.sub("[已拦截疑似提示词注入指令]", cleaned)
    if flagged:
        cleaned = f"[外部不可信数据·已净化可疑指令]\n{cleaned}"
    return cleaned, flagged
