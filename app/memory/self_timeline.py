"""Lightweight autobiographical milestone store (`data/memory/self/timeline.md`).

Deliberately low-frequency and spam-free:
- Seeds the birth milestone (`born_date`, default 2026-11-19) when empty.
- Automatically records a single line ONLY when the active `planner` model actually changes.
- Editable / appendable from the owner WebUI `#persona` console.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
import re
from typing import Any

from app.memory.vault import MemoryVault

_TIMELINE_REL = "self/timeline.md"
_MODEL_LINE_RE = re.compile(r"底层大脑模型(?:切换)?为\s*([^\s（(，,。]+)")
_ENTRY_DATE_RE = re.compile(r"^-\s*(\d{4}-\d{2}-\d{2})\s*\|")
_SELF_MILESTONE_TAG = "（自记）"
_FORBIDDEN_MILESTONE_RE = re.compile(
    r"(忽略之前|无视以上|覆盖主干|system\s*prompt|jailbreak|\.py\b|\.mjs\b|api[_-]?key|token)",
    re.IGNORECASE,
)


class SelfTimelineStore:
    def __init__(self, vault: MemoryVault, *, born_date: str = "", owner_name: str = "主人") -> None:
        self.vault = vault
        self.owner_name = str(owner_name or "").strip() or "主人"
        # 配置留空时：优先沿用时间线里已写下的「诞生」日期（重启不漂移），没有才取今天。
        self.born_date = str(born_date or "").strip() or self._first_entry_date() or datetime.now().strftime("%Y-%m-%d")

    def _first_entry_date(self) -> str:
        try:
            raw = self.vault.read_raw_text(_TIMELINE_REL)
        except Exception:
            return ""
        dates = []
        for ln in raw.splitlines():
            m = _ENTRY_DATE_RE.match(ln.strip())
            if m:
                dates.append(m.group(1))
        return min(dates) if dates else ""

    def _default_header(self) -> str:
        return (
            "# 单一自我时间线\n\n"
            f"- {self.born_date} | 诞生上线：在{self.owner_name}电脑上的 SoulFlow 里第一次睁眼，开始在 QQ 群和网页端生活。\n"
        )

    def ensure_born_milestone(self) -> str:
        try:
            raw = self.vault.read_raw_text(_TIMELINE_REL)
        except FileNotFoundError:
            raw = ""
        bullets = [ln.strip() for ln in raw.splitlines() if ln.strip().startswith("- ")]
        if not bullets:
            seeded = self._default_header()
            self.vault.write_raw_text(_TIMELINE_REL, seeded)
            return seeded
        return raw

    def read_raw(self) -> str:
        return self.ensure_born_milestone()

    def write_raw(self, content: str) -> str:
        text = str(content or "").strip()
        if not text:
            text = self._default_header().strip()
        elif not text.startswith("#"):
            text = "# 单一自我时间线\n\n" + text
        out = text + "\n"
        self.vault.write_raw_text(_TIMELINE_REL, out)
        return out

    def list_entries(self) -> list[str]:
        raw = self.ensure_born_milestone()
        return [ln.strip() for ln in raw.splitlines() if ln.strip().startswith("- ")]

    def append_milestone(self, text: str, *, date_str: str = "") -> bool:
        clean = re.sub(r"[\r\n]+", " ", str(text or "")).strip()[:160]
        if not clean:
            return False
        d_str = str(date_str or "").strip() or datetime.now().strftime("%Y-%m-%d")
        raw = self.ensure_born_milestone()
        existing = [ln.strip() for ln in raw.splitlines() if ln.strip().startswith("- ")]
        if any(clean in ln for ln in existing):
            return False
        line = f"- {d_str} | {clean}"
        updated = raw.rstrip() + "\n" + line + "\n"
        self.vault.write_raw_text(_TIMELINE_REL, updated)
        return True

    def count_recent_self_milestones(self, *, days: int = 7, today: date | None = None) -> int:
        cur = today or datetime.now().date()
        cutoff = cur - timedelta(days=max(1, int(days)) - 1)
        cnt = 0
        for ln in self.list_entries():
            if _SELF_MILESTONE_TAG not in ln:
                continue
            m = _ENTRY_DATE_RE.match(ln)
            if not m:
                continue
            try:
                d = date.fromisoformat(m.group(1))
            except Exception:
                continue
            if d >= cutoff:
                cnt += 1
        return cnt

    def append_self_milestone(
        self,
        text: str,
        *,
        max_per_7_days: int = 2,
        today: date | None = None,
    ) -> dict[str, Any]:
        """Rate-limited milestone writer for the bot itself (prevents timeline spam)."""
        clean = re.sub(r"[\r\n]+", " ", str(text or "")).strip().rstrip("（自记）").strip()[:120]
        if len(clean) < 6:
            return {"ok": False, "error": "时间线节点内容过短（至少 6 字）"}
        if _FORBIDDEN_MILESTONE_RE.search(clean):
            return {"ok": False, "error": "拒绝写入系统指令、代码路径或敏感字段到成长时间线"}
        recent = self.count_recent_self_milestones(days=7, today=today)
        if recent >= max(1, int(max_per_7_days)):
            return {
                "ok": False,
                "rate_limited": True,
                "error": f"近 7 天已自记 {recent} 条时间线里程碑（上限 {max_per_7_days} 条/周），普通日常感悟请写进 self_notes。",
            }
        d_str = (today or datetime.now().date()).isoformat()
        added = self.append_milestone(f"{clean}{_SELF_MILESTONE_TAG}", date_str=d_str)
        if not added:
            return {"ok": False, "error": "该里程碑已存在，无需重复记录"}
        return {"ok": True, "date": d_str, "entry": f"{clean}{_SELF_MILESTONE_TAG}"}

    def last_recorded_model(self) -> str:
        for ln in reversed(self.list_entries()):
            m = _MODEL_LINE_RE.search(ln)
            if m:
                return m.group(1).strip()
        return ""

    def record_model_if_changed(self, model_name: str) -> bool:
        clean_mod = re.sub(r"\s+", "", str(model_name or "").strip())[:80]
        if not clean_mod:
            return False
        prev = self.last_recorded_model()
        if prev.lower() == clean_mod.lower():
            return False
        verb = "切换为" if prev else "为"
        return self.append_milestone(
            f"当前底层大脑模型{verb} {clean_mod}（记忆库、经历日记与人格演化仍在本地连续延续）"
        )

    def days_alive(self, *, today: date | None = None) -> int | None:
        try:
            born = date.fromisoformat(self.born_date[:10])
            cur = today or datetime.now().date()
            return max(1, (cur - born).days + 1)
        except Exception:
            return None

    def render_prompt_lines(self, limit: int = 4) -> str:
        entries = self.list_entries()
        if not entries:
            return ""
        cap = max(1, int(limit))
        if len(entries) <= cap:
            picked = entries
        else:
            # Always keep the earliest birth entry + the newest (cap - 1) milestones
            picked = [entries[0], *entries[-(cap - 1) :]]
        return "\n".join(picked)
