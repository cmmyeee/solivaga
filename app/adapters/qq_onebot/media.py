from __future__ import annotations

import html
import json
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urlparse
from app.adapters.qq_onebot.qq_faces import format_qq_face
from app.guard.content_firewall import ContentFirewall

_CQ_IMAGE_RE = re.compile(r"\[CQ:image,([^\]]+)\]", re.IGNORECASE)
_CQ_AT_RE = re.compile(r"\[CQ:at,([^\]]+)\]", re.IGNORECASE)
_CQ_ANY_RE = re.compile(
    r"\[CQ:(forward|json|xml|reply|record|video|mface|face|rps|dice|basketball|poke|shake|location|music|share|contact|markdown)(?:,([^\]]*))?\]",
    re.IGNORECASE,
)
_AT_NAME_MAX = 32
_RPS_NAMES = {"1": "石头", "2": "剪刀", "3": "布"}

# 用户正文里的方括号结构标记必须降级：它既可能被模型当成真引用/真 @（伪造“某人原话”），
# 也会让模型分不清“谁说的”与“谁被引用”（理解面污染）。系统自己生成的标记不受影响。
_USER_MARKUP_RE = re.compile(
    r"\[(?=(?:引用|二级引用|回复|图片|表情|视频|文件|合并转发|群动态|已撤回|QQ表情|链接|已拦截|@|CQ:))"
)


def _guard_user_markup(text: Any) -> str:
    """把用户正文里的方括号标记改成全角，避免与系统生成的标记同形。"""
    return _USER_MARKUP_RE.sub("〔", str(text or ""))


def _format_human_size(raw_size: Any) -> str:
    try:
        n = int(raw_size)
    except Exception:
        return ""
    if n <= 0:
        return ""
    if n >= 1024 * 1024:
        return f"{n / (1024 * 1024):.1f}MB"
    if n >= 1024:
        return f"{max(1, round(n / 1024))}KB"
    return f"{n}B"


def _format_record_segment(data: dict[str, Any]) -> str:
    dur = data.get("duration") or data.get("time") or data.get("length")
    try:
        d_val = float(dur) if dur is not None and str(dur).strip() else 0.0
    except Exception:
        d_val = 0.0
    if d_val > 0:
        return f"[语音·{d_val:.0f}秒]" if d_val >= 1.0 else "[语音·1秒]"
    sz = _format_human_size(data.get("file_size") or data.get("size"))
    return f"[语音·{sz}]" if sz else "[语音]"


def _format_interactive_segment(stype: str, data: dict[str, Any], firewall: ContentFirewall | None = None) -> str:
    if stype == "rps":
        res = _RPS_NAMES.get(str(data.get("result") or data.get("id") or "").strip(), "")
        return f"[超级表情:猜拳·{res}]" if res else "[超级表情:猜拳]"
    if stype == "dice":
        val = str(data.get("result") or data.get("id") or "").strip()
        return f"[超级表情:骰子·{val}点]" if val.isdigit() else "[超级表情:骰子]"
    if stype == "basketball":
        return "[超级表情:投篮]"
    if stype in ("poke", "shake"):
        return "[戳一戳/窗口抖动]"
    if stype == "location":
        title = _clean_card_field(data.get("title") or data.get("content") or data.get("address"), 40)
        return f"[位置分享:{title}]" if title else "[位置分享]"
    if stype == "music":
        title = _clean_card_field(data.get("title") or data.get("name"), 36)
        singer = _clean_card_field(data.get("content") or data.get("singer"), 24)
        body = f"{title} - {singer}" if title and singer else (title or singer)
        return f"[音乐分享:{body}]" if body else "[音乐分享]"
    if stype == "share":
        title = _clean_card_field(data.get("title") or data.get("content"), 50)
        return f"[链接分享:{title}]" if title else "[链接分享]"
    if stype == "contact":
        ctype = "群名片" if str(data.get("type") or "") == "group" else "好友名片"
        cid = _clean_card_field(data.get("id"), 20)
        return f"[推荐{ctype}:{cid}]" if cid else f"[推荐{ctype}]"
    if stype == "markdown":
        content = _clean_card_field(data.get("content") or data.get("text"), 160)
        if firewall is not None and content:
            content = firewall.sanitize_text(content, strip_all_urls=True)
        return content or "[卡片消息]"
    return ""


def _clean_card_field(val: Any, limit: int = 80) -> str:
    txt = " ".join(str(val or "").split()).strip()
    return txt[:limit]


def summarize_json_card(raw_json: Any, firewall: ContentFirewall | None = None) -> str:
    """Extract readable kind/source/title/desc from a QQ JSON card or mini-program payload."""
    if isinstance(raw_json, dict):
        obj: Any = raw_json
    else:
        raw_str = html.unescape(str(raw_json or "")).strip()
        if not raw_str:
            return "[分享卡片]"
        try:
            obj = json.loads(raw_str)
        except Exception:
            snippet = _clean_card_field(raw_str, 60)
            return f"[分享卡片:{snippet}]" if snippet else "[分享卡片]"

    if not isinstance(obj, dict):
        return "[分享卡片]"

    app_id = str(obj.get("app") or "").lower()
    prompt = _clean_card_field(obj.get("prompt"), 60)
    meta = obj.get("meta") if isinstance(obj.get("meta"), dict) else {}

    # Locate the primary payload dict inside meta (detail_1, news, music, mannounce, notify, etc.)
    detail: dict[str, Any] = {}
    for key in ("detail_1", "news", "music", "mannounce", "notify", "miniapp", "detail"):
        cand = meta.get(key)
        if isinstance(cand, dict):
            detail = cand
            break
    if not detail and meta:
        for cand in meta.values():
            if isinstance(cand, dict):
                detail = cand
                break

    if "miniapp" in app_id or "detail_1" in meta or "小程序" in prompt:
        kind = "QQ小程序"
    elif "music" in app_id or "music" in meta:
        kind = "音乐卡片"
    elif "mannounce" in app_id or "mannounce" in meta:
        kind = "群公告卡片"
    elif "structmsg" in app_id or "news" in meta:
        kind = "分享卡片"
    else:
        kind = "互动卡片"

    source = _clean_card_field(
        detail.get("title") if ("detail_1" in meta and detail.get("desc")) else (
            detail.get("source") or detail.get("tag") or obj.get("desc") or ""
        ),
        24,
    )
    if "detail_1" in meta and detail.get("title") and detail.get("desc"):
        title = _clean_card_field(detail.get("desc"), 80)
    else:
        title = _clean_card_field(
            detail.get("title") or detail.get("musicName") or detail.get("summary") or "",
            70,
        )
        extra_desc = _clean_card_field(
            detail.get("desc") or detail.get("singer") or detail.get("text") or "",
            70,
        )
        if extra_desc and extra_desc != title:
            title = f"{title} | {extra_desc}" if title else extra_desc

    header = f"[{kind}·{source}]" if source else f"[{kind}]"
    body = title or re.sub(r"^\[[^\]]+\]\s*", "", prompt).strip()
    if firewall is not None and body:
        body = firewall.sanitize_text(body, strip_all_urls=True)

# Preserve safe Bilibili video/short links (e.g. meta.detail_1.qqdocurl="https://b23.tv/...") so the bot can open them
    bili_link = ""
    for cand_url in (
        detail.get("qqdocurl"),
        detail.get("jumpUrl"),
        detail.get("jump_url"),
        detail.get("pc_url"),
        meta.get("qqdocurl"),
        detail.get("url"),
        obj.get("url"),
    ):
        u_str = str(cand_url or "").strip()
        if not u_str:
            continue
        if u_str.startswith("//"):
            u_str = "https:" + u_str
        elif not re.match(r"^https?://", u_str, re.IGNORECASE) and ("b23.tv/" in u_str or "bilibili.com/" in u_str):
            u_str = "https://" + u_str.lstrip("/")
        if re.match(r"^https?://", u_str, re.IGNORECASE):
            _u_host = (urlparse(u_str).hostname or "").lower()
            if _u_host in ("b23.tv", "bilibili.com") or _u_host.endswith((".b23.tv", ".bilibili.com")):
                if firewall is not None:
                    bad, _ = firewall.is_suspicious_url(u_str)
                    if bad:
                        continue
                    bili_link = firewall.sanitize_text(u_str)
                else:
                    bili_link = u_str[:120]
                break
    out = f"{header} {body}".strip() if body else header
    if bili_link and bili_link not in out:
        out = f"{out} ({bili_link})"
    return out


def summarize_xml_card(raw_xml: Any, firewall: ContentFirewall | None = None) -> str:
    """Extract readable brief/title/summary/source from a QQ XML structMsg payload."""
    xml_str = html.unescape(str(raw_xml or "")).strip()
    if not xml_str:
        return "[XML卡片]"
    brief = ""
    title = ""
    summary = ""
    source = ""
    try:
        root = ET.fromstring(xml_str)
        brief = _clean_card_field(root.attrib.get("brief"), 60)
        for el in root.iter():
            tag = el.tag.lower()
            txt = _clean_card_field(el.text, 70)
            if tag == "title" and txt and not title:
                title = txt
            elif tag == "summary" and txt and not summary:
                summary = txt
            elif tag == "source":
                source = _clean_card_field(el.attrib.get("name") or txt, 24)
    except Exception:
        pass
    header = f"[XML卡片·{source}]" if source else "[XML卡片]"
    parts = [p for p in (title, summary) if p]
    body = " | ".join(parts) or re.sub(r"^\[[^\]]+\]\s*", "", brief).strip()
    if firewall is not None and body:
        body = firewall.sanitize_text(body, strip_all_urls=True)
    return f"{header} {body}".strip() if body else header


def summarize_segment_list(
    raw_msg: Any,
    firewall: ContentFirewall | None = None,
    *,
    max_len: int = 240,
) -> str:
    """Shared lightweight formatter for OneBot message lists/strings (handles json/xml/forward/at/file)."""
    if isinstance(raw_msg, str):
        text = raw_msg
    elif isinstance(raw_msg, list):
        parts: list[str] = []
        for seg in raw_msg:
            if not isinstance(seg, dict):
                continue
            t = str(seg.get("type") or "")
            data = seg.get("data") or {}
            if t == "text":
                parts.append(str(data.get("text") or ""))
            elif t == "image":
                s = _clean_card_field(data.get("summary"), 24)
                parts.append(f"[图片:{s}]" if s else "[图片]")
            elif t == "mface":
                s = _clean_card_field(data.get("summary"), 24)
                parts.append(f"[表情:{s}]" if s else "[表情]")
            elif t == "at":
                parts.append(f"@{data.get('name') or data.get('qq') or ''}")
            elif t == "reply":
                rid = str(data.get("id") or "").strip()
                qname = re.sub(r"[\[\]()（）]", "", _clean_card_field(data.get("name"), 24)).strip()
                qtxt = _clean_card_field(
                    firewall.sanitize_text(str(data.get("text") or ""), strip_all_urls=True)
                    if firewall is not None
                    else data.get("text"),
                    110,
                )
                who_tag = f" ({qname})" if qname else ""
                if rid and qtxt:
                    parts.append(f"[引用:ob_{rid}{who_tag} “{qtxt}”]")
                elif rid:
                    parts.append(f"[引用:ob_{rid}{who_tag}]")
                else:
                    parts.append(f"[回复{who_tag} “{qtxt}”]" if qtxt else f"[回复{who_tag}]")
            elif t == "record":
                parts.append(_format_record_segment(data))
            elif t == "video":
                parts.append("[视频]")
            elif t == "file":
                fname = _clean_card_field(data.get("file") or data.get("name"), 36)
                fsize = _format_human_size(data.get("file_size") or data.get("size"))
                if fname and fsize:
                    parts.append(f"[文件:{fname} ({fsize})]")
                else:
                    parts.append(f"[文件:{fname}]" if fname else "[文件]")
            elif t == "json":
                parts.append(summarize_json_card(data.get("data"), firewall))
            elif t == "xml":
                parts.append(summarize_xml_card(data.get("data"), firewall))
            elif t == "forward":
                parts.append(summarize_forward_segment(data, firewall))
            elif t == "face":
                parts.append(format_qq_face(data))
            else:
                extra = _format_interactive_segment(t, data, firewall)
                if extra:
                    parts.append(extra)
        text = " ".join(p.strip() for p in parts if p and p.strip())
    else:
        text = str(raw_msg or "")
    cleaned = firewall.sanitize_text(text, strip_all_urls=True) if firewall else _clean_card_field(text, max_len)
    return cleaned[:max_len] + ("..." if len(cleaned) > max_len else "")


def summarize_forward_segment(data: dict[str, Any], firewall: ContentFirewall | None = None) -> str:
    """Render a OneBot forward segment keeping forward_id, summary, and inline preview if present."""
    fid = _clean_card_field(data.get("id") or data.get("res_id") or data.get("resId"), 64)
    summary = _clean_card_field(data.get("summary") or data.get("title"), 48)
    inline_nodes = data.get("content") if isinstance(data.get("content"), list) else []

    previews: list[str] = []
    for node in inline_nodes[:4]:
        if not isinstance(node, dict):
            continue
        nd = node.get("data") if isinstance(node.get("data"), dict) else node
        sender = _clean_card_field(
            nd.get("nickname") or nd.get("name") or (nd.get("sender") or {}).get("nickname") or "群友",
            16,
        )
        raw_content = nd.get("content") if nd.get("content") is not None else nd.get("message")
        txt = summarize_segment_list(raw_content, firewall, max_len=45)
        if txt:
            previews.append(f"{sender}:{txt}")

    head = f"[合并转发:{summary}]" if summary and summary != "[聊天记录]" else "[合并转发记录]"
    meta_parts: list[str] = []
    if inline_nodes:
        meta_parts.append(f"共{len(inline_nodes)}条")
    if previews:
        prev_txt = " / ".join(previews)
        if firewall is not None:
            prev_txt = firewall.sanitize_text(prev_txt, strip_all_urls=True)
        meta_parts.append(prev_txt)
    if fid:
        meta_parts.append(f"forward_id={fid}(可调 qq_read_forward 展开)")
    return f"{head} {' | '.join(meta_parts)}" if meta_parts else head


@dataclass
class ParsedMessage:
    """OneBot 入站消息解析结果，额外保留被@目标的昵称（at_targets）与引用信息（reply_refs）。"""

    text: str = ""
    is_at_bot: bool = False
    images: list[dict[str, Any]] = field(default_factory=list)
    # 每个被@的人: {"qq": "QQ号", "name": "目标昵称"}；@我 / @全体成员 不计入
    at_targets: list[dict[str, str]] = field(default_factory=list)
    # 每个被引用段: {"raw_id": "57", "norm_id": "ob_...", "has_text": bool, "has_name": bool, "token": "[引用:...]"}
    reply_refs: list[dict[str, Any]] = field(default_factory=list)


def _parse_kv(raw: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in raw.split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = html.unescape(v.strip())
    return out


class OneBotMediaParser:
    """Parses OneBot v11 message segments safely with file size / extension / URL firewall."""

    def __init__(self, firewall: ContentFirewall, self_account_id: str = "") -> None:
        self.firewall = firewall
        self.self_account_id = self_account_id

    def parse_segments(
        self,
        message: Any,
        raw_fallback: str = "",
        name_resolver: Callable[[str], str] | None = None,
        id_formatter: Callable[[str], str] | None = None,
    ) -> tuple[str, bool, list[dict[str, Any]]]:
        """Returns (clean_text, is_at_bot, image_refs). 需要 at_targets 时用 parse_message。"""
        parsed = self.parse_message(message, raw_fallback, name_resolver=name_resolver, id_formatter=id_formatter)
        return parsed.text, parsed.is_at_bot, parsed.images

    def parse_message(
        self,
        message: Any,
        raw_fallback: str = "",
        name_resolver: Callable[[str], str] | None = None,
        id_formatter: Callable[[str], str] | None = None,
    ) -> ParsedMessage:
        """解析消息为 ParsedMessage；@段渲染成 [@昵称] 并收集到 at_targets / reply_refs。"""
        parsed = ParsedMessage()

        def _fmt_ref_id(raw_rid: str) -> str:
            clean = re.sub(r"[^A-Za-z0-9_.-]", "", str(raw_rid or "").strip())[:48]
            if not clean:
                return ""
            if id_formatter is not None:
                return str(id_formatter(clean) or f"ob_{clean}")
            return clean if clean.startswith("ob_") else f"ob_{clean}"

        if isinstance(message, str):
            raw_str = message
            if self.self_account_id and f"[CQ:at,qq={self.self_account_id}]" in raw_str:
                parsed.is_at_bot = True

            def _cq_at_repl(m: re.Match[str]) -> str:
                kv = _parse_kv(m.group(1))
                qq = str(kv.get("qq") or "").strip()
                if not qq:
                    return m.group(0)
                if self.self_account_id and qq == self.self_account_id:
                    parsed.is_at_bot = True
                    return "[@我]"
                if qq == "all":
                    return "[@全体成员]"
                name = self._at_name(qq, kv.get("name") or kv.get("card") or "", name_resolver)
                parsed.at_targets.append({"qq": qq, "name": name})
                return f"[@{name}]"

            def _cq_img_repl(m: re.Match[str]) -> str:
                kv = _parse_kv(m.group(1))
                parsed.images.append(kv)
                s = re.sub(r"[\[\]\x00-\x1f\x7f]", "", str(kv.get("summary") or ""))[:32]
                return f"[图片:{s}]" if s else "[图片]"

            def _cq_any_repl(m: re.Match[str]) -> str:
                ctype = str(m.group(1) or "").lower()
                kv = _parse_kv(m.group(2) or "")
                if ctype == "forward":
                    return summarize_forward_segment(kv, self.firewall)
                if ctype == "json":
                    return summarize_json_card(kv.get("data"), self.firewall)
                if ctype == "xml":
                    return summarize_xml_card(kv.get("data"), self.firewall)
                if ctype == "reply":
                    rid = re.sub(r"[^A-Za-z0-9_.-]", "", str(kv.get("id") or "").strip())[:48]
                    if rid:
                        norm_rid = _fmt_ref_id(rid)
                        tok = f"[引用:{norm_rid}]"
                        parsed.reply_refs.append({
                            "raw_id": rid,
                            "norm_id": norm_rid,
                            "has_text": False,
                            "has_name": False,
                            "token": tok,
                        })
                        return tok
                    return "[回复消息]"
                if ctype == "record":
                    return _format_record_segment(kv)
                if ctype == "video":
                    if kv.get("url") or kv.get("file"):
                        parsed.images.append({**kv, "media_kind": "video", "summary": kv.get("summary") or "视频"})
                    return "[视频]"
                if ctype == "mface":
                    s = re.sub(r"[\[\]\x00-\x1f\x7f]", "", str(kv.get("summary") or ""))[:32]
                    if kv.get("url"):
                        parsed.images.append({**kv, "sub_type": "1"})
                    return f"[表情:{s}]" if s else "[表情]"
                if ctype == "face":
                    return format_qq_face(kv)
                extra = _format_interactive_segment(ctype, kv, self.firewall)
                return extra or "[表情]"

            # 先用占位符把 CQ 段与用户文本分开：只对剩余的用户文本做标记降级，
            # 否则真 CQ 码会被当成文本、或系统生成的标记被一起降级（G6）。
            holders: list[str] = []

            def _hold(txt: str) -> str:
                holders.append(txt)
                return f"\x00{len(holders) - 1}\x00"

            def _keep(fn: Any) -> Any:
                def _inner(m: re.Match[str]) -> str:
                    return _hold(fn(m))

                return _inner

            # 去掉原始文本中的 NUL 字节，防止用户伪造 `\x000\x00` 触发占位符碰撞或 IndexError。
            safe_raw_str = raw_str.replace("\x00", "")
            txt_str = _CQ_IMAGE_RE.sub(_keep(_cq_img_repl), _CQ_AT_RE.sub(_keep(_cq_at_repl), safe_raw_str))
            txt_str = _CQ_ANY_RE.sub(_keep(_cq_any_repl), txt_str)
            txt_str = _guard_user_markup(txt_str)
            txt_str = re.sub(
                r"\x00(\d+)\x00",
                lambda m: holders[int(m.group(1))] if int(m.group(1)) < len(holders) else "",
                txt_str,
            )
            parsed.text = self.firewall.sanitize_text(txt_str)
            return parsed

        if not isinstance(message, list):
            parsed.text = self.firewall.sanitize_text(_guard_user_markup(raw_fallback))
            return parsed

        images = parsed.images
        parts: list[str] = []
        for seg in message:
            if not isinstance(seg, dict):
                continue
            stype = str(seg.get("type") or "")
            data = seg.get("data") or {}
            if stype == "text":
                parts.append(_guard_user_markup(data.get("text")))
            elif stype == "at":
                qq = str(data.get("qq") or "").strip()
                if self.self_account_id and qq == self.self_account_id:
                    parsed.is_at_bot = True
                    parts.append("[@我]")
                elif qq == "all":
                    parts.append("[@全体成员]")
                else:
                    name = self._at_name(qq, data.get("name") or data.get("card") or "", name_resolver)
                    parsed.at_targets.append({"qq": qq, "name": name})
                    parts.append(f"[@{name}]")
            elif stype == "reply":
                ref_id = re.sub(r"[^A-Za-z0-9_.-]", "", str(data.get("id") or "").strip())[:48]
                quoted_qq = str(data.get("qq") or "").strip()
                if self.self_account_id and quoted_qq and quoted_qq == self.self_account_id:
                    parsed.is_at_bot = True
                qname = re.sub(r"[\[\]()（）]", "", _clean_card_field(data.get("name"), 24)).strip()
                qtxt = _clean_card_field(self.firewall.sanitize_text(str(data.get("text") or ""), strip_all_urls=True), 110)
                who_tag = f" ({qname})" if qname else ""
                if ref_id:
                    norm_ref = _fmt_ref_id(ref_id)
                    tok = f"[引用:{norm_ref}{who_tag} “{qtxt}”]" if qtxt else f"[引用:{norm_ref}{who_tag}]"
                    parsed.reply_refs.append({
                        "raw_id": ref_id,
                        "norm_id": norm_ref,
                        "has_text": bool(qtxt),
                        "has_name": bool(qname),
                        "token": tok,
                    })
                    parts.append(tok)
                else:
                    parts.append(f"[回复{who_tag} “{qtxt}”]" if qtxt else f"[回复消息{who_tag}]")
            elif stype == "image":
                summary = str(data.get("summary") or "").strip()[:32]
                images.append(data)
                parts.append(f"[图片:{summary}]" if summary else "[图片]")
            elif stype == "mface":
                summary = str(data.get("summary") or "").strip()[:32]
                if data.get("url"):
                    images.append({**data, "sub_type": "1"})
                parts.append(f"[表情:{summary}]" if summary else "[表情]")
            elif stype == "record":
                parts.append(_format_record_segment(data))
            elif stype == "video":
                if data.get("url") or data.get("file"):
                    images.append({**data, "media_kind": "video", "summary": data.get("summary") or "视频"})
                parts.append("[视频]")
            elif stype == "forward":
                parts.append(summarize_forward_segment(data, self.firewall))
            elif stype == "file":
                fname = str(data.get("file") or data.get("name") or "未知文件")
                fsize = None
                try:
                    if data.get("file_size") is not None:
                        fsize = int(data["file_size"])
                except Exception:
                    fsize = None
                ok, blocked_tag = self.firewall.check_file(fname, fsize)
                sz_lbl = _format_human_size(fsize)
                parts.append((f"[文件:{fname[:40]} ({sz_lbl})]" if sz_lbl else f"[文件:{fname[:40]}]") if ok else blocked_tag)
            elif stype == "json":
                parts.append(summarize_json_card(data.get("data"), self.firewall))
            elif stype == "xml":
                parts.append(summarize_xml_card(data.get("data"), self.firewall))
            elif stype == "face":
                parts.append(format_qq_face(data))
            else:
                extra = _format_interactive_segment(stype, data, self.firewall)
                if extra:
                    parts.append(extra)

        joined = " ".join(p.strip() for p in parts if p and p.strip())
        parsed.text = self.firewall.sanitize_text(joined)
        return parsed

    @staticmethod
    def _at_name(qq: str, raw_name: Any, name_resolver: Callable[[str], str] | None) -> str:
        """优先用 at 段自带昵称，其次用本地昵称缓存；都没有才退回 QQ 号。"""
        name = str(raw_name or "").strip()
        if not name and name_resolver is not None:
            try:
                name = str(name_resolver(qq) or "").strip()
            except Exception:
                name = ""
        name = re.sub(r"[\[\]\x00-\x1f\x7f]", " ", " ".join(name.split()))[:_AT_NAME_MAX]
        return name or qq or "未知"
