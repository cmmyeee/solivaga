"""QQ / QQNT 系统小黄脸表情（face_id）语义映射表。

让模型直接看到 [QQ表情:狗头] / [QQ表情:仔细分析] / [QQ表情:流汗] 而不是无意义的 [表情]，
同时刻意使用 `[QQ表情:...]` 前缀，避免与商城动态表情 `[表情:...]`（mface）冲突。
"""

from __future__ import annotations

import re
from typing import Any

# 覆盖 QQ 经典表情（0~240）与 QQNT 常用扩展小黄脸（260~490）
QQ_FACE_NAMES: dict[str, str] = {
    "0": "惊讶",
    "1": "撇嘴",
    "2": "色",
    "3": "发呆",
    "4": "得意",
    "5": "流泪",
    "6": "害羞",
    "7": "闭嘴",
    "8": "睡",
    "9": "大哭",
    "10": "尴尬",
    "11": "发怒",
    "12": "调皮",
    "13": "呲牙",
    "14": "微笑",
    "15": "难过",
    "16": "酷",
    "18": "抓狂",
    "19": "吐",
    "20": "偷笑",
    "21": "可爱",
    "22": "白眼",
    "23": "傲慢",
    "24": "饥饿",
    "25": "困",
    "26": "惊恐",
    "27": "流汗",
    "28": "憨笑",
    "29": "悠闲",
    "30": "奋斗",
    "31": "咒骂",
    "32": "疑问",
    "33": "嘘",
    "34": "晕",
    "35": "折磨",
    "36": "衰",
    "37": "骷髅",
    "38": "敲打",
    "39": "再见",
    "41": "发抖",
    "42": "爱情",
    "43": "跳跳",
    "46": "猪头",
    "49": "拥抱",
    "53": "蛋糕",
    "54": "闪电",
    "55": "炸弹",
    "56": "刀",
    "59": "便便",
    "60": "咖啡",
    "61": "饭",
    "63": "玫瑰",
    "64": "凋谢",
    "66": "爱心",
    "67": "心碎",
    "69": "礼物",
    "74": "太阳",
    "75": "月亮",
    "76": "赞",
    "77": "踩",
    "78": "握手",
    "79": "胜利",
    "85": "飞吻",
    "86": "怄火",
    "89": "西瓜",
    "96": "冷汗",
    "97": "擦汗",
    "98": "抠鼻",
    "99": "鼓掌",
    "100": "糗大了",
    "101": "坏笑",
    "102": "左哼哼",
    "103": "右哼哼",
    "104": "哈欠",
    "105": "鄙视",
    "106": "委屈",
    "107": "快哭了",
    "108": "阴险",
    "109": "亲亲",
    "110": "吓",
    "111": "可怜",
    "112": "菜刀",
    "114": "篮球",
    "116": "示爱",
    "118": "抱拳",
    "119": "勾引",
    "120": "拳头",
    "121": "差劲",
    "123": "NO",
    "124": "OK",
    "125": "转圈",
    "129": "挥手",
    "137": "鞭炮",
    "144": "喝彩",
    "146": "爆筋",
    "147": "棒棒糖",
    "169": "手枪",
    "171": "茶",
    "172": "眨眼睛",
    "173": "泪奔",
    "174": "无奈",
    "175": "卖萌",
    "176": "小纠结",
    "177": "喷血",
    "178": "斜眼笑",
    "179": "doge",
    "180": "惊喜",
    "181": "骚扰",
    "182": "笑哭",
    "183": "我最美",
    "185": "羊驼",
    "187": "幽灵",
    "188": "蛋",
    "190": "菊花",
    "192": "红包",
    "212": "托腮",
    "262": "脑阔疼",
    "263": "沧桑",
    "264": "捂脸",
    "265": "辣眼睛",
    "266": "哦哟",
    "267": "头秃",
    "268": "问号脸",
    "269": "暗中观察",
    "270": "emm",
    "271": "吃瓜",
    "272": "呵呵哒",
    "273": "我酸了",
    "274": "太南了",
    "276": "辣椒酱",
    "277": "汪汪/狗头",
    "278": "汗",
    "279": "打脸",
    "280": "击掌",
    "281": "无眼笑",
    "282": "敬礼",
    "283": "狂笑",
    "284": "面无表情",
    "285": "摸鱼",
    "286": "魔鬼笑",
    "287": "哦",
    "289": "睁眼",
    "290": "敲开心",
    "293": "摸锦鲤",
    "294": "期待",
    "295": "拿到红包",
    "297": "拜谢",
    "298": "元宝",
    "299": "牛啊",
    "300": "胖三斤",
    "302": "右亲亲",
    "303": "左亲亲",
    "305": "右拜年",
    "306": "牛气冲天",
    "307": "喵喵",
    "311": "打call",
    "312": "仔细分析",
    "314": "仔细分析",
    "317": "崇拜",
    "318": "比心",
    "319": "比心",
    "320": "庆祝",
    "323": "嫌弃",
    "324": "吃糖",
    "325": "惊吓",
    "326": "生气",
    "332": "举牌",
    "333": "烟花",
    "334": "虎虎生威",
    "336": "豹富",
    "337": "花朵脸",
    "338": "我想开了",
    "339": "舔屏",
    "341": "打招呼",
    "342": "酸Q",
    "343": "我方了",
    "344": "大怨种",
    "345": "红包多多",
    "346": "你真棒棒",
    "347": "大展宏兔",
    "349": "坚强",
    "350": "贴贴",
    "351": "敲敲",
    "352": "咦",
    "353": "拜托",
    "354": "尊嘟假嘟",
    "355": "耶",
    "356": "666",
    "357": "裂开",
    "385": "太气了",
    "424": "续标识",
    "425": "收到",
    "426": "玩火",
    "427": "收到",
}


def _clean_face_text(val: Any) -> str:
    txt = str(val or "").strip()
    if not txt:
        return ""
    txt = txt.lstrip("/").strip("[] ")
    txt = re.sub(r"[\x00-\x1f\x7f\[\]]", "", txt).strip()
    return txt[:16]


def format_qq_face(data: Any) -> str:
    """将 OneBot face 段渲染成带情绪语义的 `[QQ表情:名称]`。"""
    if not isinstance(data, dict):
        fid = str(data or "").strip()
        name = QQ_FACE_NAMES.get(fid, "")
        return f"[QQ表情:{name}]" if name else (f"[QQ表情#{fid}]" if fid else "[QQ表情]")

    fid = str(data.get("id") or data.get("face_id") or "").strip()
    raw_obj = data.get("raw") if isinstance(data.get("raw"), dict) else {}
    explicit = _clean_face_text(
        data.get("text")
        or data.get("name")
        or data.get("summary")
        or raw_obj.get("faceText")
        or raw_obj.get("text")
    )
    if explicit:
        return f"[QQ表情:{explicit}]"
    mapped = QQ_FACE_NAMES.get(fid, "")
    if mapped:
        return f"[QQ表情:{mapped}]"
    return f"[QQ表情#{fid}]" if fid else "[QQ表情]"


# 反向映射：[QQ表情:名称] / [QQ表情#id] -> OneBot face 段
_FACE_ALIASES: dict[str, str] = {
    "狗头": "179",
    "doge": "179",
    "滑稽": "178",
    "斜眼笑": "178",
    "捂脸": "264",
    "笑哭": "182",
    "吃糖": "324",
    "吃瓜": "271",
    "舔屏": "339",
    "尴尬": "10",
    "流汗": "27",
    "冷汗": "96",
    "擦汗": "97",
    "暗中观察": "269",
    "问号": "268",
    "问号脸": "268",
    "无语": "284",
    "面无表情": "284",
    "摸鱼": "285",
    "裂开": "357",
    "比心": "319",
    "贴贴": "350",
    "嫌弃": "323",
    "仔细分析": "314",
}

QQ_FACE_NAME_TO_ID: dict[str, str] = {}
for _fid, _fname in QQ_FACE_NAMES.items():
    for _part in str(_fname).split("/"):
        _k = _part.strip().lower()
        if _k and _k not in QQ_FACE_NAME_TO_ID:
            QQ_FACE_NAME_TO_ID[_k] = _fid
for _alias, _fid in _FACE_ALIASES.items():
    QQ_FACE_NAME_TO_ID[_alias.lower()] = _fid

_OUTBOUND_QQ_FACE_RE = re.compile(r"\[QQ表情(?::([^\[\]]{1,16})|#(\d{1,4}))\]")


def resolve_qq_face_id(name_or_id: str) -> str:
    """根据表情名或数字 ID 解析出合法 QQ face_id；未知则返回空串。"""
    key = str(name_or_id or "").strip()
    if not key:
        return ""
    if key.isdigit() and key in QQ_FACE_NAMES:
        return key
    return QQ_FACE_NAME_TO_ID.get(key.lower(), "")


def text_to_onebot_segments(text: str) -> list[dict[str, Any]]:
    """把包含 `[QQ表情:吃糖]` / `[QQ表情#324]` 的回复正文拆成 OneBot text + face 消息段。"""
    src = str(text or "")
    if not src:
        return []
    segs: list[dict[str, Any]] = []
    pos = 0
    for m in _OUTBOUND_QQ_FACE_RE.finditer(src):
        if m.start() > pos:
            chunk = src[pos : m.start()]
            if chunk:
                segs.append({"type": "text", "data": {"text": chunk}})
        name_part, id_part = m.group(1), m.group(2)
        fid = resolve_qq_face_id(id_part or name_part or "")
        if fid:
            segs.append({"type": "face", "data": {"id": fid}})
        else:
            segs.append({"type": "text", "data": {"text": m.group(0)}})
        pos = m.end()
    if pos < len(src):
        tail = src[pos:]
        if tail:
            segs.append({"type": "text", "data": {"text": tail}})
    if not segs:
        segs.append({"type": "text", "data": {"text": src}})
    return segs
