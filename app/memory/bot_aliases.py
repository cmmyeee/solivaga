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
