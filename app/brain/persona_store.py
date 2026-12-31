"""Read-only migration facade for the retired `persona_traits.json` write layer.

The live self-model is `SELF.md` (`SelfModelStore`).  This module keeps only
loading/rendering/state inspection so historical trait files still contribute
context, while all mutations go through `self_model_edit` or growth proposals.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from app.brain.self_safety import (
    _BACKBONE_CONFLICT_RE,
    _CLICHE_TRAIT_RE,
    _SOP_LECTURE_RE,
)
from app.memory.vault import MemoryVault

PERSONA_CATEGORIES: dict[str, dict[str, Any]] = {
    "speaking_habits": {"label": "说话习惯与微调口癖", "cap": 4, "channel": "both", "max_len": 65},
    "interests": {"label": "近期兴趣与关注点", "cap": 4, "channel": "planner", "max_len": 65},
    "attitude_notes": {"label": "性格成长与生活态度", "cap": 4, "channel": "both", "max_len": 65},
    "self_understanding": {"label": "我对自己的认知", "cap": 4, "channel": "planner", "max_len": 80},
    "self_boundaries": {"label": "自主社交小习惯", "cap": 3, "channel": "planner", "max_len": 65},
    "voice_demos": {"label": "自选语感范例（对方→我）", "cap": 5, "channel": "talker", "max_len": 78},
    "avoid_tics": {"label": "动态戒断口头禅", "cap": 6, "channel": "talker", "max_len": 20},
}
_MAX_SNAPSHOTS = 20
_MAX_PROPOSALS = 12
_PLANNER_BLOCK_BUDGET = 480
_TALKER_BLOCK_BUDGET = 320


class PersonaEvolutionStore:
    """Read-only compatibility facade for legacy persona/voice traits."""

    def __init__(self, vault: MemoryVault, store_path: Path | None = None) -> None:
        self.vault = vault
        self.store_path = Path(store_path) if store_path else (vault.root / "self" / "persona_traits.json")
        self._data: dict[str, Any] = self._default_state()
        self._load()

    @staticmethod
    def _default_state() -> dict[str, Any]:
        st: dict[str, Any] = {cat: [] for cat in PERSONA_CATEGORIES}
        st.update(
            {
                "version": 0,
                "locked_categories": [],
                "pending_proposals": [],
                "snapshots": [],
                "history": [],
                "updated_at": 0,
            }
        )
        return st

    def _is_blocked_text(self, text: str, *, category: str = "") -> bool:
        if _BACKBONE_CONFLICT_RE.search(text):
            return True
        if category == "avoid_tics":
            return False
        if _CLICHE_TRAIT_RE.search(text) or _SOP_LECTURE_RE.search(text):
            return True
        return False

    def _load(self) -> None:
        if not self.store_path.exists():
            self._data = self._default_state()
            return
        try:
            raw = json.loads(self.store_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                st = self._default_state()
                for cat, meta in PERSONA_CATEGORIES.items():
                    items = raw.get(cat) or []
                    if isinstance(items, list):
                        clean_items: list[str] = []
                        max_len = int(meta.get("max_len") or 80)
                        for x in items:
                            xs = str(x).strip()[:max_len]
                            if xs and not self._is_blocked_text(xs, category=cat):
                                clean_items.append(xs)
                        st[cat] = clean_items[: int(meta["cap"])]
                hist = raw.get("history") or []
                if isinstance(hist, list):
                    st["history"] = hist[-24:]
                locks = raw.get("locked_categories") or []
                if isinstance(locks, list):
                    st["locked_categories"] = [str(c) for c in locks if str(c) in PERSONA_CATEGORIES]
                props = raw.get("pending_proposals") or []
                if isinstance(props, list):
                    st["pending_proposals"] = [p for p in props if isinstance(p, dict)][-_MAX_PROPOSALS:]
                snaps = raw.get("snapshots") or []
                if isinstance(snaps, list):
                    st["snapshots"] = [s for s in snaps if isinstance(s, dict)][-_MAX_SNAPSHOTS:]
                ver = int(raw.get("version") or 0)
                if ver <= 0 and st["snapshots"]:
                    ver = max(int(s.get("version") or 0) for s in st["snapshots"])
                st["version"] = ver
                st["updated_at"] = int(raw.get("updated_at") or 0)
                self._data = st
                return
        except Exception:
            # Keep the historical quarantine behavior for corrupt files; no write path is revived.
            try:
                from app.config import quarantine_broken_file

                quarantine_broken_file(self.store_path)
            except Exception:
                pass
        self._data = self._default_state()

    def _clean_items(self, cat: str) -> list[str]:
        return [
            x
            for x in (self._data.get(cat) or [])
            if x and not self._is_blocked_text(x, category=cat)
        ]

    def render_prompt_block(self) -> str:
        """Legacy persona traits injected into Planner (static budget <=480 chars)."""
        lines: list[str] = []
        for cat in ("self_understanding", "speaking_habits", "interests", "attitude_notes", "self_boundaries"):
            meta = PERSONA_CATEGORIES[cat]
            items = self._clean_items(cat)
            if items:
                lines.append(f"- {meta['label']}：{'；'.join(items)}")
        out = "\n".join(lines)
        return out[:_PLANNER_BLOCK_BUDGET] if len(out) > _PLANNER_BLOCK_BUDGET else out

    def render_voice_style_block(self) -> str:
        """Legacy voice traits injected into the style layer (<=320 chars)."""
        lines: list[str] = []
        habits = self._clean_items("speaking_habits")
        if habits:
            lines.append(f"- 说话口吻：{'；'.join(habits[:3])}")
        attitudes = self._clean_items("attitude_notes")
        if attitudes:
            lines.append(f"- 近期心态底色：{'；'.join(attitudes[:2])}")
        demos = self._clean_items("voice_demos")
        if demos:
            lines.append("- 我觉得很像我自己的说法：\n" + "\n".join(f"  · {d}" for d in demos[:4]))
        tics = self._clean_items("avoid_tics")
        if tics:
            lines.append(f"- 最近烦了想戒掉少用的词：{' / '.join(tics[:6])}")
        out = "\n".join(lines)
        return out[:_TALKER_BLOCK_BUDGET] if len(out) > _TALKER_BLOCK_BUDGET else out

    def state_dict(self) -> dict[str, Any]:
        locks = set(self._data.get("locked_categories") or [])
        return {
            "version": int(self._data.get("version") or 0),
            "locked_categories": sorted(locks),
            "categories": [
                {
                    "id": cat,
                    "label": meta["label"],
                    "cap": meta["cap"],
                    "channel": meta.get("channel", "planner"),
                    "locked": cat in locks,
                    "items": list(self._data.get(cat) or []),
                }
                for cat, meta in PERSONA_CATEGORIES.items()
            ],
            "pending_proposals": list(reversed(self._data.get("pending_proposals") or [])),
            "snapshots": [
                {
                    "version": s.get("version"),
                    "time_str": s.get("time_str"),
                    "source": s.get("source"),
                    "summary": s.get("summary"),
                    "reason": s.get("reason"),
                }
                for s in reversed(self._data.get("snapshots") or [])
            ],
            "history": list(reversed(self._data.get("history") or [])),
            "talker_preview": self.render_voice_style_block(),
            "file_ref": "self/persona_traits.md",
            "updated_at": int(self._data.get("updated_at") or 0),
        }
