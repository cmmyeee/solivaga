"""Vision-model output cleanup shared by the first-pass image describer and the re-read tool."""

from __future__ import annotations

import re

# 视觉模型（尤其是推理型）经常把思考/规划过程写进 content，且思考过程会吃满 max_tokens，
# 真正描述被截断。这里做一次结构性清洗。
_VISION_PLAN_MARKERS = (
    "分析用户请求",
    "分析请求",
    "分析图片内容",
    "分析图片",
    "观察图片",
    "用户希望我",
    "用户要求我",
    "字数不超过",
    "不要输出分析步骤",
    "原图备注",
    "附加信息",
    "图片信息",
    "限制条件",
    "分析步骤",
    "思考过程",
    "不超过 140",
    "不超过140",
    "快速扫描图片",
    # 复述提示词要求的碎片（模型思考时经常原样抄一遍）
    "句简洁",
    "主要画面",
    "140字",
    "OCR（",
    "OCR文字（",
    "需说明或忽略",
    "内容要求",
    "我们需要回答",
    "需要判断",
    "不超过180字",
    "不超过200字",
    "问题1：",
    "问题2：",
    "问题3：",
    # 思考链里复述角色速查表或自问自答比对的泄漏碎片
    "角色速查表",
    "先检查是否匹配",
    "检查是否匹配",
    "这显然与",
    "角色无关",
    "比对是否为以下角色",
)
_VISION_PLAN_LABELS = {
    "任务", "要求", "目标", "格式", "约束", "限制", "内容要求", "内容",
    "语言", "长度", "字数", "步骤", "排除", "背景", "备注", "附加信息",
    "注意", "输出", "输出格式", "条件", "指令", "回答", "回答要求",
}
_VISION_PLAN_VALUE_PREFIXES = (
    "描述", "用", "包含", "不要", "任务", "要求", "需要", "请", "语言", "长度", "字数", "输出",
)
_VISION_FINAL_RE = re.compile(r"(?:最终(?:描述|答案|输出|回答)|描述如下|结论如下|最终结论|答案是)\s*[:：]?\s*")
_VISION_LABEL_RE = re.compile(r"^[-*•\s]*\*{0,2}\s*([^：:*\n]{1,16}?)\s*\*{0,2}\s*[:：]\s*(.*)$")
_VISION_PREFIX_RE = re.compile(r"^(?:#+\s*|\d+\s*[.、)]\s*|[-*•]\s*)+")





_OCR_ICON_NOISE_CHARS = frozenset("》«《·/\\[]()=+-_|<>^~`凵")
_OCR_PUNCT_SKIP = frozenset("·.,:：，。、-_一")


def filter_ocr_words_to_text(
    words: list[dict],
    *,
    img_height: int = 0,
    skip_top_ratio: float = 0.0,
) -> str:
    """把词级 OCR 结果按几何位置与行高过滤：剔除顶部状态栏与半高图标/截断乱码行。"""
    if not words:
        return ""
    cut = int(img_height * float(skip_top_ratio)) if (skip_top_ratio > 0 and img_height > 0) else 0
    kept = [x for x in words if int(x.get("y") or 0) >= cut and str(x.get("text") or "").strip()]
    if not kept:
        return ""
    hs = sorted(
        int(x.get("h") or 0)
        for x in kept
        if int(x.get("h") or 0) > 0 and str(x.get("text") or "").strip() not in _OCR_PUNCT_SKIP
    )
    body_med_h = float(hs[len(hs) // 2]) if hs else 0.0
    if body_med_h <= 0:
        return " ".join(str(x.get("text") or "").strip() for x in kept)
    tol = max(18.0, body_med_h * 0.65)
    lines: list[list[dict]] = []
    for wd in kept:
        wy = int(wd.get("y") or 0)
        if lines and abs(wy - int(lines[-1][0].get("y") or 0)) <= tol:
            lines[-1].append(wd)
        else:
            lines.append([wd])
    out_words: list[str] = []
    for ln in lines:
        tokens = [str(x.get("text") or "").strip() for x in ln if str(x.get("text") or "").strip()]
        if not tokens:
            continue
        joined = "".join(tokens)
        ln_hs = sorted(int(x.get("h") or 0) for x in ln if int(x.get("h") or 0) > 0)
        ln_med_h = float(ln_hs[len(ln_hs) // 2]) if ln_hs else body_med_h
        sym_cnt = sum(1 for ch in joined if ch in _OCR_ICON_NOISE_CHARS)
        # 半高（< 正文行高 60%）且夹杂大量图标/笔画符号的碎行通常是顶栏图标或被裁掉一半的文字行
        if len(joined) >= 4 and ln_med_h < body_med_h * 0.60 and (sym_cnt / len(joined)) >= 0.20:
            continue
        out_words.extend(tokens)
    return " ".join(out_words)


def clean_ocr_text(raw: str, *, limit: int = 900) -> str:
    """本机 OCR 原文整理：中文被按字拆开的空格要合回去，其余保持原顺序。"""
    s = str(raw or "").replace("\r\n", "\n").replace("\r", "\n")
    # 「学 生 证」→「学生证」：只在两个中日韩字符/全角标点之间去掉空格
    cjk = "\\u3000-\\u303f\\u4e00-\\u9fff\\uff00-\\uffef"
    s = re.sub(rf"(?<=[{cjk}])[ \t]+(?=[{cjk}])", "", s)
    s = re.sub(r"[ \t]{2,}", " ", s)
    s = re.sub(r"\n{2,}", "\n", s).strip()
    if len(s) <= limit:
        return s
    return s[:limit] + "…"


def clean_screenshot_text(raw: str, *, limit: int = 360) -> str:
    """长截图转录的清洗：**保留「人名: 内容」的行结构**，只去掉计划式抬头与 markdown 噪声。

    不能用 clean_vision_description：那个函数会把 `标签: 值` 的标签当装饰剥掉、再把所有行
    拼成一句；聊天截图里「谁说的」恰恰是最要紧的信息。
    """
    text = str(raw or "").replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"```[A-Za-z]*", "", text)
    final = _VISION_FINAL_RE.search(text)
    if final:
        tail = text[final.end():].strip()
        if tail:
            text = tail
    kept: list[str] = []
    for line in text.split("\n"):
        body = _VISION_PREFIX_RE.sub("", line.strip()).strip(" *`~_>").strip()
        if not body:
            continue
        if any(mk in body for mk in _VISION_PLAN_MARKERS):
            continue
        # 「任务：描述这张图」这类计划抬头只丢抬头，人名开头的行一律保留
        head = re.match(r"^([^:：]{1,8})[:：]", body)
        if head and head.group(1).strip() in _VISION_PLAN_LABELS:
            continue
        kept.append(body)
    merged = "；".join(kept)
    merged = re.sub(r"[ \t]+", " ", merged).strip("； ;")
    if len(merged) <= limit:
        return merged
    # 长截图的关键信息可能在任何一端（帖子正文在头、补充经过在尾），掐中间而不是只留开头。
    head = int(limit * 0.62)
    tail = max(0, limit - head - 1)
    return merged[:head] + "…" + (merged[-tail:] if tail else "")


def clean_vision_description(raw: str, *, limit: int = 180) -> str:
    """把视觉模型输出清洗成一段可读的图片描述；清不出内容时返回空串（由调用方给出可见提示）。"""
    text = str(raw or "").replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"```[A-Za-z]*", "", text).strip()
    if not text:
        return ""

    final = _VISION_FINAL_RE.search(text)
    if final:
        tail = text[final.end():].strip()
        if tail:
            text = tail

    kept: list[str] = []
    for line in text.split("\n"):
        line = line.strip()
        if not line:
            continue
        body = _VISION_PREFIX_RE.sub("", line).strip()
        if not body:
            continue
        if any(mk in body for mk in _VISION_PLAN_MARKERS):
            continue
        label_match = _VISION_LABEL_RE.match(body)
        if label_match:
            label, value = label_match.group(1).strip(), label_match.group(2).strip()
            if not value:
                continue
            if label in _VISION_PLAN_LABELS and (
                len(value) < 12 or value.startswith(_VISION_PLAN_VALUE_PREFIXES)
            ):
                continue
            if len(label) <= 10:
                body = value
        body = body.strip(" *`~_").strip()
        if len(body) <= 1 or any(mk in body for mk in _VISION_PLAN_MARKERS):
            continue
        kept.append(body)

    merged = " ".join(kept)
    merged = re.sub(r"\s+", " ", merged).strip(" *`~_").strip()
    if not merged:
        sentences = [s.strip() for s in re.split(r"(?<=[。！？!?；;])", text) if s.strip()]
        sentences = [s for s in sentences if "**" not in s and not any(mk in s for mk in _VISION_PLAN_MARKERS)]
        sentences.sort(key=len, reverse=True)
        merged = sentences[0].strip(" *`~_").strip() if sentences else ""
    if not merged:
        return ""
    if len(merged) > limit:
        merged = merged[:limit].rstrip(" ，,、；;。") + "…"
    return merged
