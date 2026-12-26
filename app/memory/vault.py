from __future__ import annotations

from pathlib import Path
from typing import Any
import yaml
from app.utils.fs import atomic_write_text


class VaultSecurityError(ValueError):
    pass


class MemoryVault:
    """Sandboxed local Markdown archive store under data/memory/."""

    def __init__(self, root_dir: Path) -> None:
        self.root = Path(root_dir).resolve()
        self.ensure_layout()

    def ensure_layout(self) -> None:
        for sub in ("hot", "archive", "persons", "self", "self/archive", "diaries"):
            (self.root / sub).mkdir(parents=True, exist_ok=True)
        timeline = self.root / "self" / "timeline.md"
        if not timeline.exists():
            timeline.write_text("# 单一自我时间线\n\n", encoding="utf-8")

    def resolve_safe(self, rel_path: str) -> Path:
        raw = str(rel_path or "").strip().replace("\\", "/")
        if not raw or raw.startswith("/") or ":" in raw:
            raise VaultSecurityError("记忆路径必须为本机记忆库内的相对路径")
        candidate = (self.root / raw).resolve()
        try:
            candidate.relative_to(self.root)
        except ValueError as exc:
            raise VaultSecurityError("禁止越权访问记忆库之外的文件") from exc
        return candidate

    def _atomic_write_text(self, target: Path, content: str) -> Path:
        atomic_write_text(target, content)
        return target

    def write_markdown(self, rel_path: str, meta: dict[str, Any], body: str) -> Path:
        target = self.resolve_safe(rel_path)
        frontmatter = yaml.safe_dump(meta, allow_unicode=True, sort_keys=False).strip()
        content = f"---\n{frontmatter}\n---\n\n{body.strip()}\n"
        return self._atomic_write_text(target, content)

    def append_hot_line(self, date_str: str, line: str) -> str:
        rel = f"hot/{date_str}.md"
        target = self.resolve_safe(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            target.write_text(f"# 热记忆流水 ({date_str})\n\n", encoding="utf-8")
        with target.open("a", encoding="utf-8") as fh:
            fh.write(line.rstrip() + "\n")
        return rel

    def read_markdown(self, rel_path: str, max_chars: int = 1600, offset: int = 0) -> tuple[dict[str, Any], str]:
        target = self.resolve_safe(rel_path)
        if not target.exists() or not target.is_file():
            raise FileNotFoundError(f"记忆档案不存在: {rel_path}")
        raw = target.read_text(encoding="utf-8")
        meta: dict[str, Any] = {}
        body = raw
        if raw.startswith("---\n"):
            end = raw.find("\n---\n", 4)
            if end != -1:
                fm_text = raw[4:end]
                try:
                    loaded = yaml.safe_load(fm_text)
                    if isinstance(loaded, dict):
                        meta = loaded
                except Exception:
                    meta = {}
                body = raw[end + 5 :].strip()
        start = max(0, int(offset or 0))
        if start > 0:
            body = body[start:]
        if max_chars > 0 and len(body) > max_chars:
            body = body[:max_chars] + "\n...(档案内容已截断)"
        return meta, body

    def write_raw_text(self, rel_path: str, content: str) -> Path:
        target = self.resolve_safe(rel_path)
        return self._atomic_write_text(target, content)

    def read_raw_text(self, rel_path: str) -> str:
        target = self.resolve_safe(rel_path)
        if not target.exists():
            raise FileNotFoundError(f"记忆档案不存在: {rel_path}")
        return target.read_text(encoding="utf-8")

    def delete_file(self, rel_path: str) -> bool:
        target = self.resolve_safe(rel_path)
        if target.exists() and target.is_file():
            target.unlink()
            return True
        return False

    def list_files(self, subdir: str = "") -> list[str]:
        base = self.resolve_safe(subdir) if subdir else self.root
        if not base.exists():
            return []
        files = [
            p.relative_to(self.root).as_posix()
            for p in sorted(base.rglob("*.md"))
            if p.is_file()
        ]
        return files
