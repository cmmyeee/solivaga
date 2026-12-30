from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any


class OneBotLazyCache:
    """Lazy cache for friend/group names with disk persistence to avoid repeated get_friend_list risk-control triggers."""

    def __init__(self, ttl_sec: int = 1800, cache_file: str | Path | None = None, friends_ttl_sec: int = 43200) -> None:
        self.ttl_sec = ttl_sec
        self.friends_ttl_sec = friends_ttl_sec
        self.cache_file = Path(cache_file) if cache_file else None
        self.self_id: str = ""
        self.friends: dict[str, str] = {}
        self.friends_updated_at: float = 0.0
        self.groups: dict[str, str] = {}
        self.group_next_attempt: dict[str, float] = {}
        self.members: dict[str, str] = {}
        self.member_next_attempt: dict[str, float] = {}
        # Group cards are scoped by (group_id, uid). Never fall back from one group to
        # the legacy global members map when a group_id was supplied.
        self.group_members: dict[tuple[str, str], str] = {}
        self.group_member_next_attempt: dict[tuple[str, str], float] = {}
        self._load_disk()

    def _load_disk(self) -> None:
        if not self.cache_file or not self.cache_file.exists():
            return
        try:
            data = json.loads(self.cache_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self.self_id = str(data.get("self_id") or "")
                self.friends = {str(k): str(v)[:48] for k, v in (data.get("friends") or {}).items()}
                self.friends_updated_at = float(data.get("friends_updated_at") or 0.0)
                self.groups = {str(k): str(v)[:48] for k, v in (data.get("groups") or {}).items()}
        except Exception:
            pass

    def _save_disk(self) -> None:
        if not self.cache_file:
            return
        try:
            self.cache_file.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "self_id": self.self_id,
                "friends": self.friends,
                "friends_updated_at": self.friends_updated_at,
                "groups": self.groups,
            }
            self.cache_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    def has_fresh_friends(self, self_id: str = "") -> bool:
        if self_id and self.self_id and self.self_id != self_id:
            return False
        return bool(self.friends) and (time.time() - self.friends_updated_at) < self.friends_ttl_sec

    def update_friends(self, items: Any, self_id: str = "") -> None:
        if not isinstance(items, list):
            return
        next_map: dict[str, str] = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            uid = str(item.get("user_id") or "").strip()
            if not uid.isdigit() or uid == "0":
                continue
            remark = str(item.get("remark") or "").strip()
            nick = str(item.get("nickname") or "").strip()
            label = f"{remark} ({nick})" if remark and nick and remark != nick else (remark or nick)
            if label:
                next_map[uid] = label[:48]
        if self_id:
            self.self_id = str(self_id)
        self.friends = next_map
        self.friends_updated_at = time.time()
        self._save_disk()

    def friend_name(self, user_id: str) -> str:
        return self.friends.get(str(user_id).strip(), "")

    def member_name(self, user_id: str, group_id: str = "") -> str:
        uid = str(user_id).strip()
        gid = str(group_id or "").strip()
        if gid:
            return self.group_members.get((gid, uid), "")
        return self.members.get(uid, "")

    def set_member_name(self, user_id: str, name: str, group_id: str = "") -> None:
        uid, label = str(user_id).strip(), " ".join(str(name or "").split())
        gid = str(group_id or "").strip()
        if not uid or not label:
            return
        if gid:
            key = (gid, uid)
            if len(self.group_members) >= 2048 and key not in self.group_members:
                self.group_members.pop(next(iter(self.group_members)))
            self.group_members[key] = label[:48]
            return
        if len(self.members) >= 512 and uid not in self.members:
            self.members.pop(next(iter(self.members)))
        self.members[uid] = label[:48]

    def group_name(self, group_id: str) -> str:
        return self.groups.get(str(group_id).strip(), "")

    def can_lookup_member(self, user_id: str, group_id: str = "") -> bool:
        uid = str(user_id).strip()
        gid = str(group_id or "").strip()
        if gid:
            key = (gid, uid)
            return key not in self.group_members and time.time() >= self.group_member_next_attempt.get(key, 0.0)
        return uid not in self.members and time.time() >= self.member_next_attempt.get(uid, 0.0)

    def mark_member_attempt(self, user_id: str, group_id: str = "") -> None:
        uid = str(user_id).strip()
        gid = str(group_id or "").strip()
        if gid:
            self.group_member_next_attempt[(gid, uid)] = time.time() + self.ttl_sec
            return
        self.member_next_attempt[uid] = time.time() + self.ttl_sec

    def set_group_name(self, group_id: str, name: str) -> None:
        if name.strip():
            self.groups[str(group_id).strip()] = name.strip()[:48]
            self._save_disk()

    def can_fetch_group(self, group_id: str) -> bool:
        gid = str(group_id).strip()
        return gid not in self.groups and time.time() >= self.group_next_attempt.get(gid, 0.0)

    def mark_group_attempt(self, group_id: str) -> None:
        self.group_next_attempt[str(group_id).strip()] = time.time() + self.ttl_sec
