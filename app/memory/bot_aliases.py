"""Runtime-configurable identity names used by text heuristics.

Heuristic regexes (other-bot filtering, self-name stripping, ...) used to hard-code names of one
specific deployment. They now consult these process-wide sets, which the runtime fills from
`config.app.persona` (`name`, `owner_name`, `other_bot_aliases`). With empty sets the regexes
degrade to the generic markers (`其他机器人` / `other_bot`).
"""

from __future__ import annotations

import re
from typing import Iterable

_NEVER = "(?!)"  # an alternative that can never match

_other_bot_aliases: tuple[str, ...] = ()
_self_names: tuple[str, ...] = ()
_version = 0


def _clean(names: Iterable[str] | None) -> tuple[str, ...]:
    out: list[str] = []
    for n in names or ():
        s = str(n or "").strip()
        if s and s not in out:
            out.append(s)
    return tuple(out)


def set_other_bot_aliases(names: Iterable[str] | None) -> None:
    global _other_bot_aliases, _version
    cleaned = _clean(names)
    if cleaned != _other_bot_aliases:
        _other_bot_aliases = cleaned
        _version += 1


def set_self_names(names: Iterable[str] | None) -> None:
    global _self_names, _version
    cleaned = _clean(names)
    if cleaned != _self_names:
        _self_names = cleaned
        _version += 1


def other_bot_aliases() -> tuple[str, ...]:
    return _other_bot_aliases


def self_names() -> tuple[str, ...]:
    return _self_names


def _alt(names: tuple[str, ...]) -> str:
    if not names:
        return _NEVER
    return "(?:" + "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True)) + ")"


class AliasRegex:
    """Lazily compiled regex whose `{other}` / `{self}` placeholders follow the runtime name sets.

    Only placeholders are substituted (not `str.format`), so ordinary regex braces stay untouched.
    """

    def __init__(self, template: str, flags: int = 0) -> None:
        self._template = template
        self._flags = flags
        self._cache_version = -1
        self._compiled: re.Pattern[str] | None = None

    def _get(self) -> re.Pattern[str]:
        if self._compiled is None or self._cache_version != _version:
            pattern = self._template.replace("{other}", _alt(_other_bot_aliases)).replace("{self}", _alt(_self_names))
            self._compiled = re.compile(pattern, self._flags)
            self._cache_version = _version
        return self._compiled

    def search(self, text: str, *args, **kwargs):
        return self._get().search(text, *args, **kwargs)

    def match(self, text: str, *args, **kwargs):
        return self._get().match(text, *args, **kwargs)

    def sub(self, repl, text: str, *args, **kwargs):
        return self._get().sub(repl, text, *args, **kwargs)


# QQ 功能/游戏机器人常见固定模板特征（用于识别未手动标注 relationship='bot' 的群内工具/猜谜机器人）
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
