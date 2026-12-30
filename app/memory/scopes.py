"""V2 可见性隔离（四档信任域 + 双轨记忆硬过滤）与分槽限额的公共定义。

`memories.visibility` / `person_facts.visibility` 使用显式可匹配枚举：
  - `global`              全场景公开（含公开评论区/广场）
  - `stream:<stream_id>`  绑定某个具体流
  - `private:<person_id>` 某人 1对1 私聊私密内容（按 person_id 跨平台跟随，不跨人、不进群/广场）
  - `owner_only`          仅主人私聊 / 主人 Web

双轨记忆边界：
  - 轨 A（关系底色层：persons / person_identities 里的称呼、关系定位与熟稔度）：
    跨平台只读共享——哪怕在公开评论区撞见已绑定的熟人/主人，也认得出并保持一贯态度，绝不失忆变脸。
  - 轨 B（具体事件与隐私层：memories / person_facts / raw_messages）：
    由本模块的四档信任域 `TrustTier` 在 SQL 层硬隔离：
      1. `owner_private`  主人 Web / 主人 QQ·B站·微信私聊
      2. `trusted_dm`     白名单熟人 1对1 私聊（跨平台共享同一 person_id 的 private:<pid>）
      3. `group_social`   群聊（仅本群 + 非严格模式下的其他群聊，严禁 private:*/owner_only）
      4. `public_square`  公开广场（B站评论区 / 未来 X）：SQL 层硬锁死仅 `global`，零私聊/群聊秘密，物理免疫提示词注入。
"""

from __future__ import annotations

from typing import Any, Literal

TrustTier = Literal["owner_private", "trusted_dm", "group_social", "public_square"]

# 分槽限额：限制 taboo 与 bot_meta 各自最多 1 条，避免把人物档案堆成批评清单导致回复缩手缩脚
CATEGORY_CAPS: dict[str, int] = {
    "identity": 3,
    "preference": 2,
    "taboo": 1,
    "temporary_state": 1,
    "bot_meta": 1,
}

VISIBILITY_CHECK = (
    "visibility = 'global' OR visibility = 'owner_only' "
    "OR visibility LIKE 'stream:%' OR visibility LIKE 'private:%'"
)

# 宽松隐私模式下，"私聊里可以回忆公开群"放开所有平台的群聊流（stream:<platform>:group:<id>），
# 不会把 web 控制台或任何私聊/评论流带进来。
GROUP_STREAM_PREFIX = "stream:qq:group:"
GROUP_STREAM_LIKE = "stream:%:group:%"


def scope_is_private(scope: str) -> bool:
    """来源窗口是不是私聊（兼容 'private:<pid>'、'qq:private:<uid>'、'bilibili:private:<mid>' 等）。"""
    s = str(scope or "").strip().lower()
    return s.startswith("private:") or ":private:" in s


def scope_is_group(scope: str) -> bool:
    """来源窗口是不是群聊（兼容 'group:<sid>'、'qq:group:<gid>'、'wecom:group:<gid>' 等）。"""
    s = str(scope or "").strip().lower()
    return s.startswith("group:") or ":group:" in s


def scope_is_public_thread(scope: str) -> bool:
    """来源窗口是不是公开广场线索（B站评论区 / 未来 X 推文线索等全网公开场景）。"""
    s = str(scope or "").strip().lower()
    return (
        s == "public_thread"
        or ":comment:" in s
        or ":thread:" in s
        or ":public_thread:" in s
        or s.startswith("comment:")
        or s.startswith("thread:")
    )


def scope_is_web(scope: str) -> bool:
    """来源窗口是不是 Web 控制台直聊。"""
    s = str(scope or "").strip().lower()
    return s == "web" or s.startswith("web:")


def is_owner_surface(
    *,
    platform: str = "",
    chat_type: str = "",
    is_owner: bool = False,
    stream_id: str = "",
) -> bool:
    """是否为「主人专属私密入口」（Web 控制台，或任何平台的主人 1 对 1 私聊）。

    注意：主人在公开群聊或公开评论区发言不算 `owner_private`——高权限工具与私密回忆
    绝对不能因为发消息的人是主人就在公开场合泄露出去。
    """
    plat = str(platform or "").strip().lower()
    ctype = str(chat_type or "").strip().lower()
    sid = str(stream_id or "").strip().lower()
    if plat == "web" or ctype == "web" or scope_is_web(sid):
        return True
    if is_owner and (ctype == "private" or scope_is_private(sid)):
        return True
    return False


def resolve_trust_tier(
    *,
    platform: str = "",
    chat_type: str = "",
    is_owner: bool = False,
    stream_id: str = "",
) -> TrustTier:
    """统一判定当前会话属于四档信任域中的哪一档（单一真相来源）。"""
    plat = str(platform or "").strip().lower()
    ctype = str(chat_type or "").strip().lower()
    sid = str(stream_id or "").strip().lower()
    if ctype == "public_thread" or scope_is_public_thread(sid):
        return "public_square"
    if is_owner_surface(platform=plat, chat_type=ctype, is_owner=is_owner, stream_id=sid):
        return "owner_private"
    if ctype == "private" or scope_is_private(sid):
        return "trusted_dm"
    if ctype == "group" or scope_is_group(sid):
        return "group_social"
    return "owner_private" if is_owner else "group_social"


def normalize_visibility(value: Any, *, fallback: str = "global") -> str:
    """Coerce arbitrary model/API output into a value that satisfies the DDL CHECK."""
    val = str(value or "").strip()
    if val in ("global", "owner_only"):
        return val
    if val.startswith("stream:") and len(val) > len("stream:"):
        return val
    if val.startswith("private:") and len(val) > len("private:"):
        return val
    return fallback


def visibility_clause(
    *,
    chat_type: str,
    stream_id: str,
    peer_pid: str = "",
    is_owner: bool = False,
    strict_group: bool = False,
    unified: bool = True,
) -> tuple[str, list[Any]]:
    """Return `(sql_fragment, params)` for the current surface. Prefix with `AND`.

    1. 公开评论区（`public_thread`，如 B 站公开评论）：始终硬锁 `visibility = 'global'`，绝不外泄私聊或群聊内容；
    2. 其余通道（QQ 群 / QQ 私聊 / 网页控制台）：当 `unified=True` 且 `strict_group=False`（默认）时，
       共享统一单脑记忆池（`1=1`），彻底消除跨窗口失忆；
    3. 当用户显式开启 `strict_group=True`（或 `unified=False`）时，退回原有按窗口隔离规则。
    """
    sid = str(stream_id or "")
    peer = str(peer_pid or "")
    ctype = str(chat_type or "").strip().lower()

    # 1. 公开广场（B站评论/未来X）：始终只读 global，绝不外泄私聊/群聊记录
    if ctype == "public_thread" or scope_is_public_thread(sid):
        return "(visibility = 'global')", []

    # 2. 默认统一单脑记忆池（QQ群 / 私聊 / 网页全通道互通）
    if unified and not strict_group:
        return "1=1", []

    # 3. 兼容显式严格隔离模式：群聊
    if ctype == "group" or scope_is_group(sid):
        if strict_group:
            return "(visibility = 'global' OR visibility = ?)", [f"stream:{sid}"]
        return (
            f"(visibility = 'global' OR visibility = ? OR visibility LIKE '{GROUP_STREAM_LIKE}' OR visibility LIKE 'stream:web:%')",
            [f"stream:{sid}"],
        )

    # 4. 兼容显式严格隔离模式：主人专属私密入口
    if is_owner or ctype == "web" or scope_is_web(sid):
        return (
            "(visibility IN ('global', 'owner_only') OR visibility = ? OR visibility = ? "
            "OR visibility LIKE 'stream:%')",
            [f"stream:{sid}", f"private:{peer}"],
        )

    # 5. 兼容显式严格隔离模式：非主人 1对1 熟人私聊
    if strict_group:
        return (
            "(visibility = 'global' OR visibility = ? OR visibility = ?)",
            [f"stream:{sid}", f"private:{peer}"],
        )
    return (
        "(visibility = 'global' OR visibility = ? OR visibility = ? "
        f"OR visibility LIKE '{GROUP_STREAM_LIKE}')",
        [f"stream:{sid}", f"private:{peer}"],
    )


def stream_visibility(stream_id: str) -> str:
    sid = str(stream_id or "")
    return f"stream:{sid}" if sid else "global"


def scope_for_stream(chat_type: str) -> str:
    return "private" if str(chat_type or "").strip().lower() == "private" else "chat"
