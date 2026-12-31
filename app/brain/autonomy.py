from __future__ import annotations

import json
from pathlib import Path
import time
from typing import Any
import uuid

from app.config import ConfigManager
from app.policy import policy_for
from app.plugins.registry import ToolContext, ToolRegistry, ToolSpec

INTENTION_KINDS = ("explore", "chat_followup", "reminder", "evolution_idea")
_INTENTION_KIND_ALIASES = {"followup": "chat_followup", "reflect": "evolution_idea"}


class IntentionStore:
    """Persistent open thoughts/intentions store enabling genuine multi-turn autonomous continuity."""

    def __init__(self, vault_root: Path) -> None:
        self.self_dir = (vault_root / "self").resolve()
        self.self_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.self_dir / "intentions.json"
        self._items: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            self._items = {}
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            for row in (raw.get("items") if isinstance(raw, dict) else []) or []:
                if isinstance(row, dict) and row.get("intention_id"):
                    self._items[str(row["intention_id"])] = row
        except Exception:
            # 解析失败就留档改名，别让下一次 _save() 用空状态把全部念头覆盖掉
            try:
                from app.config import quarantine_broken_file

                quarantine_broken_file(self.path)
            except Exception:
                pass
            self._items = {}

    def _save(self) -> None:
        # 先保住未闭环的念头，再按时间截断：以前只按 created_at 留 80 条，
        # 较早的 open 念头会被直接丢掉，resolve() 之后永远「未找到该念头」。
        items = list(self._items.values())
        items.sort(
            key=lambda x: (
                0 if str(x.get("status") or "open") == "open" else 1,
                -int(x.get("created_at") or 0),
            )
        )
        ordered = items[:80]
        # 写盘后内存也要跟着收敛，否则"只活在内存里的条目"之后还能被 resolve 并复活回文件
        self._items = {str(x.get("intention_id")): x for x in ordered}
        tmp = self.self_dir / ".intentions.json.tmp"
        tmp.write_text(json.dumps({"items": ordered}, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def add(
        self,
        *,
        content: str,
        kind: str = "explore",
        target_stream_id: str = "",
        due_minutes: int = 0,
    ) -> dict[str, Any]:
        now = int(time.time() * 1000)
        iid = f"int_{uuid.uuid4().hex[:8]}"
        raw_kind = str(kind or "").strip().lower()
        norm_kind = _INTENTION_KIND_ALIASES.get(raw_kind, raw_kind)
        if norm_kind not in INTENTION_KINDS:
            raise ValueError(f"非法小念头类型：{kind}（允许：{', '.join(INTENTION_KINDS)}）")
        due_at = now + max(0, int(due_minutes)) * 60_000 if due_minutes > 0 else 0
        item = {
            "intention_id": iid,
            "content": str(content).strip()[:220],
            "kind": norm_kind,
            "target_stream_id": str(target_stream_id or "").strip(),
            "status": "open",
            "created_at": now,
            "due_at": due_at,
            "updated_at": now,
            "note": "",
        }
        self._items[iid] = item
        self._save()
        return item

    def list_open(self, limit: int = 10) -> list[dict[str, Any]]:
        opens = [x for x in self._items.values() if x.get("status") == "open"]
        opens.sort(key=lambda x: (int(x.get("due_at") or 0) or 9_999_999_999_999, int(x.get("created_at") or 0)))
        return opens[:limit]

    def list_all(self, limit: int = 30) -> list[dict[str, Any]]:
        items = list(self._items.values())
        items.sort(key=lambda x: (x.get("status") != "open", -int(x.get("created_at") or 0)))
        return items[:limit]

    def resolve(self, intention_id: str, *, status: str, note: str = "") -> dict[str, Any] | None:
        item = self._items.get(intention_id)
        if not item:
            return None
        item["status"] = status if status in {"done", "abandoned", "open"} else "done"
        if note:
            item["note"] = str(note).strip()[:200]
        item["updated_at"] = int(time.time() * 1000)
        self._save()
        return item

    def delete(self, intention_id: str) -> bool:
        if intention_id not in self._items:
            return False
        self._items.pop(intention_id, None)
        self._save()
        return True

    def render_snapshot(self, limit: int = 8, *, stream_id: str = "") -> str:
        opens = self.list_open(limit=80)
        if stream_id:
            opens = [x for x in opens if str(x.get("target_stream_id") or "") == stream_id]
        opens = opens[:limit]
        if not opens:
            return "（暂无未完成念头）"
        now = int(time.time() * 1000)
        lines: list[str] = []
        for item in opens:
            due = int(item.get("due_at") or 0)
            if due > 0:
                due_txt = "已到计划时间，仍未完成" if due <= now else f"约{max(1, (due - now) // 60_000)}分钟后"
            else:
                due_txt = "随时"
            tgt = f" -> {item['target_stream_id']}" if item.get("target_stream_id") and not stream_id else ""
            lines.append(f"- [{item['intention_id']} | {item['kind']} | {due_txt}{tgt}] {item['content']}")
        return "\n".join(lines)

    def render_all_snapshot(self, limit: int = 8, *, exclude_private_web: bool = False) -> str:
        opens = self.list_open(limit=limit * 2 if exclude_private_web else limit)
        if exclude_private_web:
            opens = [
                it for it in opens
                if not (
                    str(it.get("target_stream_id") or "").startswith("web")
                    or ":private:" in str(it.get("target_stream_id") or "")
                    or str(it.get("origin_stream_id") or "").startswith("web")
                    or ":private:" in str(it.get("origin_stream_id") or "")
                )
            ][:limit]
        if not opens:
            return "（暂无未完成念头）"
        now = int(time.time() * 1000)
        lines: list[str] = []
        for item in opens:
            due = int(item.get("due_at") or 0)
            if due > 0:
                due_txt = "已到计划时间，仍未完成" if due <= now else f"约{max(1, (due - now) // 60_000)}分钟后"
            else:
                due_txt = "随时"
            tgt = f" -> {item['target_stream_id']}" if item.get("target_stream_id") else ""
            lines.append(f"- [{item['intention_id']} | {item['kind']} | {due_txt}{tgt}] {item['content']}")
        return "\n".join(lines)


def register_autonomy_tools(
    registry: ToolRegistry,
    *,
    config: ConfigManager,
    intentions: IntentionStore,
) -> None:
    def _enabled() -> bool:
        return bool(config.app.autonomy.enabled)

    async def handle_intention_manage(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        act = str(args.get("action") or "list").strip()
        if act == "list":
            return {"ok": True, "items": intentions.list_open(limit=12)}
        if act == "add":
            txt = str(args.get("content") or "").strip()
            if not txt:
                return {"ok": False, "error": "需要提供念头内容 content"}
            try:
                item = intentions.add(
                    content=txt,
                    kind=str(args.get("kind") or "explore"),
                    target_stream_id=str(args.get("target_stream_id") or ""),
                    due_minutes=int(args.get("due_minutes") or 0),
                )
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
            return {"ok": True, "item": item}
        if act in {"complete", "abandon"}:
            iid = str(args.get("intention_id") or "").strip()
            if not iid:
                return {"ok": False, "error": "需要提供 intention_id"}
            res = intentions.resolve(
                iid,
                status="done" if act == "complete" else "abandoned",
                note=str(args.get("note") or ""),
            )
            return {"ok": bool(res), "item": res} if res else {"ok": False, "error": "未找到该念头"}
        return {"ok": False, "error": f"不支持的 action: {act}"}

    registry.register(
        ToolSpec(
            name="intention_manage",
            description="管理未完成念头与自主计划（list/add/complete/abandon）。",
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list", "add", "complete", "abandon"]},
                    "content": {"type": "string"},
                    "kind": {"type": "string", "enum": ["explore", "chat_followup", "evolution_idea", "reminder"]},
                    "target_stream_id": {"type": "string"},
                    "due_minutes": {"type": "integer", "minimum": 0, "maximum": 1440},
                    "intention_id": {"type": "string"},
                    "note": {"type": "string"},
                },
                "required": ["action"],
            },
            handler=handle_intention_manage,
            category="autonomy",
            is_enabled=_enabled,
            context_filter=lambda c: c.stream_id == "autonomy:self" or policy_for(c).can_use_owner_tools,
            deferred=True,
            autonomy_core=True,
        )
    )
