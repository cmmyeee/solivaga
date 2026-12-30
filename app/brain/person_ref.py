"""人物指代的统一解析：昵称 / 昵称#a1 / 历史别名 / person_id → person_id。

只做机械查找（当前窗口优先），不做语义猜测。
"""
from __future__ import annotations

import re
from typing import Any, Iterable

_PID_RE = re.compile(r"^p_[0-9A-Za-z_]+$")


def _norm_name(value: Any) -> str:
    return str(value or "").strip().lstrip("@").strip().lower()


def build_display_names(messages: Iterable[dict[str, Any]] | None, bot_person_ids: set[str] | None = None) -> dict[str, str]:
    """person_id → 当前窗口显示名；仅当不同 pid 撞同一昵称时追加 #a1/#a2。"""
    name_by_pid: dict[str, str] = {}
    for m in messages or []:
        if not isinstance(m, dict) or m.get("is_self"):
            continue
        pid = str(m.get("person_id") or "").strip()
        if not pid or pid in ("SELF", "UNKNOWN") or pid in name_by_pid:
            continue
        nm = str(m.get("sender_name") or "").strip() or pid
        name_by_pid[pid] = nm
    by_name: dict[str, list[str]] = {}
    for pid, nm in name_by_pid.items():
        by_name.setdefault(nm, []).append(pid)
    out: dict[str, str] = {}
    for nm, pids in by_name.items():
        if len(pids) == 1:
            out[pids[0]] = nm
            continue
        for i, pid in enumerate(sorted(pids)):
            out[pid] = f"{nm}#a{i + 1}"
    return out


def build_person_refs(
    messages: Iterable[dict[str, Any]] | None = None,
    persons: Iterable[Any] | None = None,
    stream_id: str = "",
) -> dict[str, str]:
    """构造 ref(小写) → person_id 的查找表；多个人撞同一个裸昵称时不任意指派（需用 #a1/#a2 或 person_id）。"""
    refs: dict[str, str] = {}
    name_owners: dict[str, set[str]] = {}

    def _register_name(raw_name: Any, pid: str) -> None:
        k = _norm_name(raw_name)
        if not k or _PID_RE.match(k):
            return
        owners = name_owners.setdefault(k, set())
        owners.add(pid)
        if len(owners) == 1:
            refs[k] = pid
        else:
            refs.pop(k, None)

    for p in persons or []:
        pid = str(getattr(p, "person_id", "") or "").strip()
        if not pid:
            continue
        refs[_norm_name(pid)] = pid
        for nm in (
            getattr(p, "display_name", "") or "",
            getattr(p, "canonical_name", "") or "",
            (p.display_name_for_stream(stream_id) if stream_id and hasattr(p, "display_name_for_stream") else ""),
            *(getattr(p, "aliases", None) or []),
        ):
            s = str(nm or "").strip()
            if not s:
                continue
            _register_name(s, pid)
            # 历史别名常带 "qq:xxx"/"name:xxx" 前缀，拆出可读部分也认
            if ":" in s:
                tail = s.split(":", 1)[1].strip()
                if tail and not tail.isdigit():
                    _register_name(tail, pid)
    # 当前窗口显示名（重名自动带 #a1/#a2）：仅对无歧义单人或带 #aN 后缀写入
    win_names = build_display_names(messages)
    win_bare_owners: dict[str, set[str]] = {}
    for pid, nm in win_names.items():
        refs[_norm_name(pid)] = pid
        refs[_norm_name(nm)] = pid
        bare = re.sub(r"#a\d+$", "", nm, flags=re.IGNORECASE)
        win_bare_owners.setdefault(_norm_name(bare), set()).add(pid)
    for bare_k, pids in win_bare_owners.items():
        if len(pids) > 1:
            refs.pop(bare_k, None)
    return refs


def resolve_person_ref(ref: Any, ctx: Any = None) -> str:
    """把 mention / person 参数解析成 person_id；查不到返回空串（pid 原样透出）。"""
    s = str(ref or "").strip().lstrip("@").strip()
    if not s:
        return ""
    refs = getattr(ctx, "person_refs", None) if ctx is not None else None
    if isinstance(refs, dict):
        hit = refs.get(_norm_name(s))
        if hit:
            return str(hit)
    if _PID_RE.match(s):
        return s
    return ""


async def resolve_person_ref_async(ref: Any, ctx: Any = None, persons: Any = None) -> str:
    """先查本轮窗口映射，再回退到人物库（昵称/历史别名/长尾后缀）。"""
    s = str(ref or "").strip().lstrip("@").strip()
    if not s:
        return ""
    hit = resolve_person_ref(s, ctx)
    if hit:
        return hit
    if persons is None:
        return ""
    try:
        cands = await persons.list_all(limit=300)
    except Exception:
        return ""
    want = _norm_name(s)
    has_suffix = False
    suffix_idx = -1
    m = re.match(r"^(.*?)#a(\d+)$", want)
    if m:
        has_suffix = True
        want = m.group(1).strip()
        raw_num = int(m.group(2))
        if raw_num < 1:
            return ""
        suffix_idx = raw_num - 1
    exact: list[Any] = []
    ctx_stream = str(getattr(ctx, "stream_id", "") or "").strip()
    for p in cands:
        names = [
            _norm_name(getattr(p, "display_name", "") or ""),
            _norm_name(getattr(p, "canonical_name", "") or ""),
            *[_norm_name(a) for a in (getattr(p, "aliases", None) or [])],
        ]
        # Only the current surface's group card is eligible. Registering every card
        # from every group would let group A resolve a nickname that exists only in B.
        if ctx_stream and hasattr(p, "display_name_for_stream"):
            names.append(_norm_name(p.display_name_for_stream(ctx_stream)))
        for a in (getattr(p, "aliases", None) or []):
            if ":" in str(a):
                names.append(_norm_name(str(a).split(":", 1)[1]))
        if want and want in names:
            exact.append(p)
    if len(exact) == 1:
        if has_suffix and suffix_idx != 0:
            return ""
        return str(getattr(exact[0], "person_id", "") or "")
    if len(exact) > 1:
        # 裸昵称撞多人时绝不任意挑一个，必须由调用方报错或要求传 #aN / person_id
        if not has_suffix:
            return ""
        ordered = sorted(exact, key=lambda x: str(getattr(x, "person_id", "") or ""))
        if 0 <= suffix_idx < len(ordered):
            return str(getattr(ordered[suffix_idx], "person_id", "") or "")
        return ""
    if has_suffix:
        return ""
    # 唯一子串命中（真实昵称很长/带前缀时的兜底）
    partial = [p for p in cands if want and want in _norm_name(getattr(p, "display_name", "") or "")]
    if len(partial) == 1:
        return str(getattr(partial[0], "person_id", "") or "")
    return ""
