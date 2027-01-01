"""Shared fact-slot rules, regexes, and normalization helpers for PersonStore."""
from __future__ import annotations

import json
import re
import time
from typing import Any

from app.schemas import PersonFact
from .bot_aliases import AliasRegex, self_names
from .scopes import CATEGORY_CAPS, normalize_visibility, visibility_clause

_FACT_CATEGORIES = ("identity", "preference", "taboo", "temporary_state", "bot_meta", "personality")
_SINGLE_VALUE_SLOTS = {
    "identity": {"role_identity", "occupation", "city", "self_nickname"},
    "bot_meta": {"nickname_for_bot", "reply_length_pref", "reply_tone_pref"},
}
_MULTI_VALUE_PREFIXES = {
    "preference": (
        "game_fav", "food_fav", "topic_fav", "meme_habit", "drink_fav", "music_fav",
        "interest", "dislike",
    ),
    "taboo": ("diet_dislike", "sensitive_topic"),
    "temporary_state": ("schedule", "status"),
    # 性格槽：稳定倾向 / 相处模式 / 脾气触发点 —— 以前没有这类槽，模型只能往偏好里塞流水账
    "personality": ("trait", "interaction_pattern", "temper", "trigger"),
}
_SLOT_ID_MAX = 24
_SLOT_SUFFIX_MAX = 8
_CLAUSE_CUT_RE = re.compile(r"[，。！？、；：,.!?;…\s]")
_BOT_RULE_RE = re.compile(
    r"nickname_for_bot|address_term|address_preference|other_bot|bot_rule|称呼|主人大人", re.IGNORECASE
)
_OTHER_BOT_SLOT_RE = AliasRegex(r"(?:^|:)(?:{other}|其他机器人|other_bot)\b|_child$", re.IGNORECASE)
_OTHER_BOT_CONTENT_RE = AliasRegex(r"{other}|其他机器人")
_OTHER_BOT_RULE_RE = re.compile(r"叫|称呼|生疏|不用|禁止|规则|闭嘴|抢答|抢话|字数|短着|思考过程|热情|自评|回复")
_DEBUG_COMPLAINT_RE = re.compile(
    r"太人机|人机感|出\s*bug|(?:出\s*bug|更新|测试).*重启|重启.*(?:测试|连通|正常)|默认表情包|热记忆.*条|长太.*话多"
    r"|训练语料|贴吧腔|换?底模|模型注意力|别老说行|鱼八股|插件由.*装|运行维护|负责.*维护|入库工具|上下文.*问题|嫌.*攻击性太强"
    r"|记这玩意|鸡毛蒜皮.*(?:不耐烦|开骂|无用)|逼机器人|背题库|老骂自己|说话太抽象|老是围绕.*瞎编|拿账说事|老提.?账",
    re.IGNORECASE,
)
_POLLUTED_GIST_RE = AliasRegex(
    r"(?:对反复记录|鸡毛蒜皮.*不耐烦|毫无用处.*开骂|逼机器人|连环追问逼|嫌\s*{self}|测试重启|回复是否正常|"
    r"像人机|太人机|背题库|热记忆|提示词|上下文|入库工具|调参|出\s*bug|负责.*维护)",
    re.IGNORECASE,
)
_TRIVIAL_FACT_RE = AliasRegex(
    r"发了张图片，未配文字|测试重启后的连通性|回复正常|多次戳{self}|感到困惑并追问|询问.{1,10}是什么意思"
    r"|拿.{1,12}打趣|发图后调侃|曾追问{other}|要求{other}.{1,16}个字|问{other}.{1,12}印象|并引用.{1,12}的话说|今天先问"
)
_CORE_FACT_TAGS = {"规则", "禁忌", "身份", "称呼"}
_ALL_FACT_TAGS = _CORE_FACT_TAGS | {"偏好", "特征", "性格"}
_FACT_TAG_RE = re.compile(r"^\[(?P<tag>规则|禁忌|身份|称呼|偏好|特征|性格)\]\s*(?P<body>.+)$")
_FACT_COUNT_RE = re.compile(r"\s*\[×(?P<cnt>\d+)\]\s*$")
_LEAD_FILLER_RE = re.compile(
    r"^(?:平常|平时|最近|其实|反正|绝对|特别|非常|真的|一直|有点|最|很|超|也|还|就|只|都|不)+"
)
_LEAD_SELF_CLAIM_RE = re.compile(r"^(?:自称是|自称为|自称|说是|说自己|表示自己|觉得自己)")
_LEAD_VERB_RE = re.compile(r"^(?:爱玩|爱喝|爱吃|爱看|喜欢玩|喜欢喝|喜欢吃|喜欢|讨厌|不吃|不喝|不爱|常喝|常吃|玩|喝|吃|看)")
_POSITIVE_FAV_PREFIXES = frozenset({"game_fav", "food_fav", "drink_fav", "music_fav", "topic_fav"})
_NEGATIVE_PREF_RE = re.compile(r"不感兴趣|没兴趣|无兴趣|不喜欢|不爱玩|不爱吃|不爱喝|不吃|不喝|不玩|讨厌|厌恶|反感|无感|劝退|hate|dislike", re.IGNORECASE)
_VAGUE_INCOMPLETE_FACT_RE = re.compile(r"未说明具体|未说明是哪|具体哪款.{0,4}未|本轮未说明|未知游戏")
_BANTER_QUESTION_FACT_RE = re.compile(r"(?:自称|开玩笑|玩梗|反串|算不算|是不是很不道德|[？?]$)")
_TECH_CAPABILITY_SLOT_RE = re.compile(
    r"^(?:accessible_sites?|supported_sites?|api_caps?|tool_caps?|.*_api|.*_endpoint|capability_list)$",
    re.IGNORECASE,
)
_TECH_CAPABILITY_CONTENT_RE = re.compile(
    r"(?:可访问.{0,12}(?:站点|网站|接口|API)|支持搜索|接口测试|API\s*测试|能力清单|端点)",
    re.IGNORECASE,
)

def is_polluted_short_gist(text: str) -> bool:
    """判定一段候选人物总印象（short_gist）是否属于机器人调试/相处摩擦抱怨。"""
    s = str(text or "").strip()
    if not s:
        return True
    return bool(_POLLUTED_GIST_RE.search(s) or _DEBUG_COMPLAINT_RE.search(s))
def is_polluted_person_fact(
    category: str,
    slot_key: str,
    content: str,
    addressee_scope: str = "",
    *,
    addressees: list[str] | set[str] | None = None,
    require_self_for_bot_meta: bool = False,
) -> bool:
    """判定该条人物事实是否属于误归因（针对其他机器人）或调试元抱怨，写入前与召回时统一拦截。"""
    cat = str(category or "").strip()
    slot = str(slot_key or "").strip()
    body = str(content or "").strip()
    addr = str(addressee_scope or "").strip().upper()
    addr_set = {str(a).strip().upper() for a in (addressees or []) if str(a).strip()}

    if cat == "bot_meta" and addr == "OTHER_BOT":
        return True
    if cat == "bot_meta" and (
        _TECH_CAPABILITY_SLOT_RE.search(slot) or _TECH_CAPABILITY_CONTENT_RE.search(body)
    ):
        return True
    if _DEBUG_COMPLAINT_RE.search(f"{slot} {body}"):
        return True
    if cat in ("preference", "identity") and _BANTER_QUESTION_FACT_RE.search(body):
        # 群聊里的自称、反串、反问/假设句不是稳定事实；宁可漏记也不要写进人物档案。
        return True
    if _VAGUE_INCOMPLETE_FACT_RE.search(body) and (
        cat == "preference" or slot.startswith(("game_fav", "food_fav", "drink_fav", "music_fav", "topic_fav"))
    ):
        return True
    # 客观归属/关系（如某人是某机器人的养主、某人否认是其主人）属于重要身份事实，不能按“别人家bot规则”误杀；
    # 但字数/语气/称呼规则类条目即使写成 identity 也不放行。
    is_objective_bot_relation = (
        cat == "identity"
        and slot.startswith("relation_to")
        and not _OTHER_BOT_RULE_RE.search(body)
        and not _BOT_RULE_RE.search(slot)
    )
    if _OTHER_BOT_SLOT_RE.search(slot) and not is_objective_bot_relation:
        return True
    if require_self_for_bot_meta and cat == "bot_meta":
        if addr == "OTHER_BOT" or (addr != "SELF" and "SELF" not in addr_set):
            return True
    if _BOT_RULE_RE.search(slot) or _BOT_RULE_RE.search(body):
        if addr != "SELF" and "SELF" not in addr_set:
            return True
    if _OTHER_BOT_CONTENT_RE.search(body) and _OTHER_BOT_RULE_RE.search(body):
        return True
    return False
def _parse_fact_entry(raw_text: str) -> dict[str, Any]:
    txt = raw_text.strip()
    if txt.startswith("- "):
        txt = txt[2:].strip()
    count = 1
    m_cnt = _FACT_COUNT_RE.search(txt)
    if m_cnt:
        try:
            count = max(1, int(m_cnt.group("cnt")))
        except ValueError:
            count = 1
        txt = txt[: m_cnt.start()].strip()
    tag = ""
    m_tag = _FACT_TAG_RE.match(txt)
    if m_tag:
        tag = m_tag.group("tag")
        txt = m_tag.group("body").strip()
    return {
        "tag": tag,
        "body": txt,
        "count": count,
        "pinned": tag in _CORE_FACT_TAGS,
    }
def _format_fact_entry(body: str, *, tag: str = "", count: int = 1) -> str:
    clean_body = re.sub(r"\s+", " ", body).strip()[:120]
    clean_tag = tag if tag in _ALL_FACT_TAGS else ""
    prefix = f"[{clean_tag}] " if clean_tag else ""
    suffix = f" [×{count}]" if count > 1 else ""
    return f"- {prefix}{clean_body}{suffix}"
def _is_cross_bot_noise(body: str, other_bot_names: set[str] | None) -> bool:
    if not other_bot_names:
        return False
    for bname in other_bot_names:
        bn = str(bname or "").strip()
        if bn and bn in body and not any(k in body for k in (*self_names(), "主人", "本人", "自己")):
            return True
    return False
def clean_person_aliases(
    aliases: list[str],
    *,
    display_name: str = "",
    platform_uid: str = "",
    limit: int = 3,
) -> list[str]:
    """Strip stream-tag prefixes, raw QQ UIDs, placeholders, and redundant display_name clones."""
    name_low = display_name.strip().lower()
    uid_str = platform_uid.strip()
    seen: set[str] = set()
    cleaned_rev: list[str] = []
    for raw in reversed(aliases or []):
        cand = str(raw or "").strip()
        if ":" in cand:
            cand = cand.rsplit(":", 1)[-1].strip()
        if not cand or cand.isdigit() or cand == uid_str or cand.startswith("用户_"):
            continue
        c_low = cand.lower()
        if c_low == name_low or c_low in seen:
            continue
        seen.add(c_low)
        cleaned_rev.append(cand[:32])
        if len(cleaned_rev) >= limit:
            break
    cleaned_rev.reverse()
    return cleaned_rev
def _derive_slot_suffix(content: str) -> str:
    """多值槽没带 `:<子实体>` 后缀时，从内容里兜一个稳定后缀。

    没有后缀的多值槽会撞上 `idx_pfacts_confirmed_unique`，导致“喜欢以撒”被后面一条
    “喜欢星露谷”软失效掉——等于把人的喜好越记越少。宁可后缀粗糙也绝不吃掉已有事实。
    """
    body = re.sub(r"\s+", "", str(content or ""))
    body = _LEAD_FILLER_RE.sub("", body)
    body = _LEAD_SELF_CLAIM_RE.sub("", body)
    body = _LEAD_VERB_RE.sub("", body)
    m = re.match(rf"[\u4e00-\u9fffA-Za-z0-9]{{1,{_SLOT_SUFFIX_MAX}}}", body)
    cand = (m.group(0) if m else body)[:_SLOT_SUFFIX_MAX]
    return cand or "misc"
def _trim_slot_text(text: str, limit: int) -> str:
    """把槽位片段截到"像个标识符"的长度：遇标点即断，再硬截。"""
    cut = _CLAUSE_CUT_RE.split(str(text or ""), 1)[0]
    return cut[:limit].strip("_-")
def _canonical_multi_prefix(cat: str, head: str) -> str:
    """模型自造的近义前缀（love_game / like_food …）统一收敛到规范前缀，避免短词误撞 dislike/game_fav。"""
    prefixes = _MULTI_VALUE_PREFIXES.get(cat, ())
    if head in prefixes:
        return head
    tokens = [t for t in head.split("_") if t]
    # 先处理显式负向词，防止 hate_food / dislike_game 误撞 *_fav
    if "dislike" in prefixes and any(t in ("dislike", "hate", "unlike", "avoid") for t in tokens):
        return "dislike"
    for canon in prefixes:
        base = canon.split("_")[0]
        if base in tokens:
            return canon
    if head == "like" and cat == "preference":
        return "topic_fav" if "topic_fav" in prefixes else head
    return head
def normalize_slot_key(category: str, slot_key: str, content: str) -> str:
    """清洗槽位名，压住三类键名污染。

    1. **句柄式键名**：模型爱把整句话写进键里（`taboo_video_stats:爱听人提自己视频的播放量`）。
       这种键永远不可能被第二次命中，只会让同一件事越记越多，还白占 `CATEGORY_CAPS` 的名额
       （每类只留 2 条，一个重复偏好就吃掉该类一半召回预算）。标识部分截到 24 字、遇标点即断；
       后缀超过 12 字时：多值槽按内容重兜一个短后缀，单值槽直接丢掉那段废话。
    2. **拿类目名当键**（`identity:要上课`）：收敛到 `{cat}_misc`，否则一个人能攒出十条 `identity:xxx`。
    3. **全角冒号**（`chat_pref：回复别太长`）：先归一成半角，否则整串会被当成标识部分。
    """
    raw = re.sub(r"\s+", "_", str(slot_key or "").strip().lower()).replace("：", ":")
    cat = str(category or "").strip().lower()
    if not cat:
        cat = "preference"
    if not raw:
        return f"{cat}_misc:{_derive_slot_suffix(content)}"[:64]

    head, _, tail = raw.partition(":")
    head = _trim_slot_text(head, _SLOT_ID_MAX)
    if not head or head in _FACT_CATEGORIES:
        head = f"{cat}_misc"
    multi = cat in _MULTI_VALUE_PREFIXES
    if multi:
        head = _canonical_multi_prefix(cat, head)
    if cat == "preference" and head in _POSITIVE_FAV_PREFIXES and _NEGATIVE_PREF_RE.search(str(content or "")):
        head = "dislike"

    if not tail:
        if head in _SINGLE_VALUE_SLOTS.get(cat, set()):
            return head
        if multi and head in _MULTI_VALUE_PREFIXES[cat]:
            # 只有**真正的多值前缀**才从内容兜后缀。以前这里只看类目是不是多值的，
            # 于是 `silence_request_child` 这类普通单值键也被追加了「内容前 12 字」，
            # 等于给每条事实现造一个独一无二的键——永远不复用、永远只增不改。
            return f"{head}:{_derive_slot_suffix(content)}"[:64]
        return head[:64]

    tail = _trim_slot_text(tail, _SLOT_SUFFIX_MAX * 4)
    if len(tail) > _SLOT_SUFFIX_MAX:
        # 后缀里塞的是整句描述而不是子实体：多值槽保住"多值"语义，单值槽直接弃掉后缀
        tail = _derive_slot_suffix(content) if (multi and head in _MULTI_VALUE_PREFIXES[cat]) else ""
    if not tail:
        return head[:64]
    return f"{head}:{tail}"[:64]
