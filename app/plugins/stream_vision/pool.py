from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any
from PIL import Image


class BoundedFramePool:
    """Keeps timestamp-matched png/svg/json samples bounded by age and file count."""

    def __init__(self, root_dir: Path, keep_sec: int = 180, max_files: int = 3000) -> None:
        self.root = Path(root_dir).resolve()
        self.samples_dir = self.root / "samples"
        self.vectors_dir = self.root / "vectors"
        self.keep_sec = keep_sec
        self.max_files = max_files
        self.samples_dir.mkdir(parents=True, exist_ok=True)
        self.vectors_dir.mkdir(parents=True, exist_ok=True)

    def save_unit(
        self,
        ts_ms: int,
        image: Image.Image,
        svg: str,
        meta: dict[str, Any],
    ) -> tuple[Path, Path]:
        unit = f"s_{ts_ms}"
        png_path = self.samples_dir / f"{unit}.png"
        svg_path = self.vectors_dir / f"{unit}.svg"
        json_path = self.vectors_dir / f"{unit}.json"
        image.save(png_path, format="PNG", optimize=False)
        svg_path.write_text(svg, encoding="utf-8")
        json_path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        self.prune()
        return png_path, svg_path

    def latest_sample_path(self) -> Path | None:
        files = sorted(self.samples_dir.glob("s_*.png"), key=lambda p: p.name, reverse=True)
        return files[0] if files else None

    def resolve_sample(self, sample_ref: str) -> Path | None:
        raw = str(sample_ref or "").strip()
        if not raw:
            return self.latest_sample_path()
        name = Path(raw).name
        if not name.endswith(".png"):
            name = f"{name}.png"
        cand = (self.samples_dir / name).resolve()
        try:
            cand.relative_to(self.samples_dir)
        except ValueError:
            return None
        return cand if cand.exists() else None

    def prune(self) -> int:
        cutoff_ms = int((time.time() - self.keep_sec) * 1000)
        removed = 0
        pngs = sorted(self.samples_dir.glob("s_*.png"), key=lambda p: p.name)
        for p in pngs:
            stem = p.stem  # s_<ts>
            try:
                ts_val = int(stem.split("_", 1)[1])
            except Exception:
                ts_val = int(p.stat().st_mtime * 1000)
            if ts_val < cutoff_ms or len(pngs) - removed > (self.max_files // 3):
                for target in (
                    self.samples_dir / f"{stem}.png",
                    self.vectors_dir / f"{stem}.svg",
                    self.vectors_dir / f"{stem}.json",
                ):
                    if target.exists():
                        target.unlink(missing_ok=True)
                removed += 1
        return removed

    def stats(self) -> dict[str, int]:
        return {
            "samples": len(list(self.samples_dir.glob("s_*.png"))),
            "vectors": len(list(self.vectors_dir.glob("s_*.svg"))),
        }
