from __future__ import annotations

from typing import Any

from app.config import ConfigManager
from .meme_vault import MemeVault
from .registry import ToolContext, ToolRegistry, ToolSpec


def register_meme_tools(
    registry: ToolRegistry,
    *,
    config: ConfigManager,
    vault: MemeVault,
) -> None:
    def _enabled() -> bool:
        return bool(config.app.plugins.memes.enabled)

    async def handle_meme_search(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        query = str(args.get("query") or "").strip()
        limit = max(1, min(12, int(args.get("limit") or 6)))
        if not query:
            items = vault.list_all(limit=limit)
        else:
            items = [r.to_public_dict() for r in vault.search(query, limit=limit)]
        return {
            "ok": True,
            "count": len(items),
            "memes": [
                {
                    "meme_id": x["meme_id"],
                    "title": x.get("title") or "",
                    "emotion": x.get("emotion") or "",
                    "tags": x["tags"],
                    "use_case": x.get("use_case") or "",
                    "description": x["description"],
                    "source": x["source"],
                }
                for x in items
            ],
        }

    registry.register(
        ToolSpec(
            name="meme_search",
            description="按关键词搜表情包/梗图库，返回 meme_id 与画面描述。",
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                },
            },
            handler=handle_meme_search,
            category="memes",
            is_enabled=_enabled,
            deferred=True,
            read_only=True,
        )
    )
