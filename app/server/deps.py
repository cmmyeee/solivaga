from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import TYPE_CHECKING, Any
from fastapi import FastAPI

if TYPE_CHECKING:
    from app.runtime import SoulFlowRuntime
    from app.server.auth import ConsoleAuth


@dataclass(slots=True)
class RouterContext:
    """Per-app dependency bundle. Never store this or runtime/auth globally."""
    app: FastAPI
    runtime: "SoulFlowRuntime"
    auth: "ConsoleAuth"
    eff_host: str
    eff_port: int
    eff_cors: list[str]


_QQ_DIGITS_RE = re.compile(r"\d{5,}")

def _mask_deep(obj: Any) -> Any:
    """把 self_state 里混着的 stream_id/QQ 串统一脱敏，前端拿到的是 qq:private:***。"""
    if isinstance(obj, str):
        return _QQ_DIGITS_RE.sub("***", obj)
    if isinstance(obj, list):
        return [_mask_deep(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _mask_deep(v) for k, v in obj.items()}
    return obj

def _safe_json_list(raw: Any) -> list[str]:
    """DB 里的 *_json 列可能被历史数据写坏，控制台不能因此 500。"""
    try:
        val = json.loads(raw or "[]")
    except Exception:
        return []
    return [str(x) for x in val] if isinstance(val, list) else []

def _like_escape(text: str) -> str:
    """把用户输入转成 LIKE 的 %子串% 模式，转义百分号、下划线和反斜杠三个特殊字符。

    不转义的话搜 "50%" 会变成通配符，把整张表都匹配出来。
    """
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"

def _is_masked(val: str) -> bool:
    return "***" in str(val or "")
