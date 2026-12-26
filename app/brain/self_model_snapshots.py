"""Versioned snapshot helpers for the unified Living Self-Model (`SELF.md`).

Kept in a separate zero-state module so `self_model.py` stays focused on state/compile/apply.
`snapshot` dict shape and the persisted `self_model.json` shape are byte-for-byte compatible
with the original implementation.
"""
from __future__ import annotations

import hashlib
import json
import time
from datetime import datetime
from typing import Any

MAX_SNAPSHOTS = 20


def state_signature(data: dict[str, Any]) -> str:
    """Stable structural fingerprint of sections/custom/belief state (no timestamps/version)."""
    payload = json.dumps(
        {
            "sections": data.get("sections") or {},
            "custom": str(data.get("custom_markdown") or ""),
            "beliefs": [
                [str(b.get("belief_id") or ""), str(b.get("statement") or ""), str(b.get("status") or "")]
                for b in (data.get("beliefs") or [])
            ],
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]


def push_snapshot(
    data: dict[str, Any],
    *,
    summary: str,
    source: str,
    markdown: str,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Increment version, record the exact legacy snapshot shape, and cap the ring at 20."""
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    cur_ver = int(data.get("version") or 0) + 1
    data["version"] = cur_ver
    data["last_compiled_at"] = now
    data["last_compile_source"] = source
    snap: dict[str, Any] = {
        "version": cur_ver,
        "ts": now,
        "time_str": datetime.now().strftime("%m-%d %H:%M"),
        "source": source,
        "summary": str(summary or "")[:100],
        "markdown": markdown,
        "sections": dict(data.get("sections") or {}),
        "custom_markdown": str(data.get("custom_markdown") or ""),
        "state_sig": state_signature(data),
        "beliefs": json.loads(json.dumps(data.get("beliefs") or [], ensure_ascii=False)),
    }
    snaps: list[dict[str, Any]] = list(data.get("snapshots") or [])
    snaps.insert(0, snap)
    data["snapshots"] = snaps[:MAX_SNAPSHOTS]
    return snap


def snapshot_by_version(data: dict[str, Any], version: int) -> dict[str, Any] | None:
    target = int(version)
    for snap in data.get("snapshots") or []:
        if int(snap.get("version") or 0) == target:
            return snap
    return None


def apply_snapshot(data: dict[str, Any], snapshot: dict[str, Any], *, default_sections: dict[str, str]) -> None:
    """Restore the same three state fields the original SelfModelStore.rollback restored."""
    data["sections"] = dict(snapshot.get("sections") or default_sections)
    data["custom_markdown"] = str(snapshot.get("custom_markdown") or "")
    data["beliefs"] = json.loads(json.dumps(snapshot.get("beliefs") or [], ensure_ascii=False))


def snapshot_summaries(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Compact/redacted list exposed via API state_dict (same keys as before)."""
    return [
        {
            "version": s.get("version"),
            "ts": s.get("ts"),
            "time_str": s.get("time_str"),
            "source": s.get("source"),
            "summary": s.get("summary"),
            "char_count": len(str(s.get("markdown") or "")),
        }
        for s in (data.get("snapshots") or [])
    ]
