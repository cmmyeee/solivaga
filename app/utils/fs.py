"""Atomic filesystem primitives shared by config, skills, and memory stores."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import time
import uuid
from typing import Any


logger = logging.getLogger("soulflow.fs")


def atomic_write_text(path: Path | str, content: str) -> None:
    """Write UTF-8 text through a same-directory temporary file, then replace.

    A crash or Ctrl-C can leave only a harmless ``.tmp`` sibling, never a
    truncated destination. The temporary file is removed on every failure path.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(content, encoding="utf-8")
        last_exc: OSError | None = None
        for _ in range(6):
            try:
                os.replace(tmp, target)
                last_exc = None
                break
            except PermissionError as exc:
                last_exc = exc
                time.sleep(0.05)
        if last_exc is not None:
            raise last_exc
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError as exc:
                logger.debug("atomic write cleanup failed for %s: %s", tmp.name, exc)


def atomic_write_json(path: Path | str, obj: Any) -> None:
    """Serialize readable JSON and commit it atomically as UTF-8."""
    text = json.dumps(obj, ensure_ascii=False, indent=2) + "\n"
    atomic_write_text(path, text)
