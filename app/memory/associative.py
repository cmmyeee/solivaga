"""轻量概念 / 情绪联想召回层（P2B，零外部模型、零网络、确定性）。

为什么需要：V2 检索只有 FTS5 BM25（AND/OR）+ trigram，本质是**字面匹配**。
群友说「今天论文被拒了好难受」，库里存着「上次实验白忙活一宿挺崩溃的」，两者零字符重叠，
BM25 必然返回 []；真人靠的是「同一个概念簇 / 同一种情绪」的联想，而不是字面重合。

本模块只负责"概念层"，不做任何访问控制与排序决策：
  - CONCEPT_CLUSTERS：22 个高频语义簇（情绪 / 学习科研 / 生活日常 / 娱乐兴趣 / 工作家庭），
    每簇 8~16 个常见口语触发词；
  - match_concept_clusters()：文本命中的簇（按命中词数降序，最多 3 个）；
  - expand_associative_terms()：把命中簇里"查询没直接说出口"的词取出来，给 FTS5 联想路当查询词
    （均衡轮询，避免命中词最多的那一簇把预算全吃掉）；
  - compute_associative_score()：query 与候选的共享簇重合度（0~1），专门用来挡掉"FTS 恰好在
    联想词上误命中、但概念根本不相关"的候选；
  - cosine_similarity()：可选 embedding 扩展口（纯 math，不依赖 numpy）。

红线：可见性（三域硬过滤）永远由调用方 MemoryIndexer.search_memories() 的 SQL 负责。
本模块只把"概念相近"算成一个分数，绝不参与"这条记忆能不能给对方看"的判断。
"""

from __future__ import annotations

import math
import re
from typing import Sequence

# ----------------------------------------------------------------------
# 概念 / 情绪簇词表
# 设计原则：口语触发词，全部小写；中文按子串匹配，纯 ASCII 词按整词匹配（见 _term_in）。
# ----------------------------------------------------------------------
CONCEPT_CLUSTERS: dict[str, tuple[str, ...]] = {
    # ---------------- 情绪类 ----------------
    "affect_frustration": (
        "崩溃", "难受", "被拒", "白忙活", "委屈", "破防", "焦虑", "心累", "绝望",
        "失败", "emo", "低落", "想哭", "完蛋",
    ),
    "affect_joy": (
        "开心", "爽", "欧皇", "出货", "中奖", "庆祝", "好耶", "惊喜", "舒服",
        "上岸", "通过", "成功",
    ),
    "affect_fatigue": (
        "累", "好困", "熬夜", "通宵", "加班", "赶ddl", "没睡好", "犯困",
        "摸鱼", "摆烂", "不想动", "社畜",
    ),
    "affect_anger": (
        "生气", "气死", "离谱", "无语", "炸毛", "烦死", "坑人", "傻逼", "受够", "讨厌",
    ),
    "affect_lonely": (
        "无聊", "孤独", "孤单", "发呆", "冷清", "没人理", "长草", "闲得慌",
    ),
    # ---------------- 学习 / 科研 / 工作类 ----------------
    "topic_research": (
        "论文", "投稿", "审稿", "导师", "实验", "答辩", "开题", "毕业",
        "文献", "数据", "拒稿", "修改意见",
    ),
    "topic_exam": (
        "考试", "挂科", "复习", "成绩", "作业", "期末", "考研",
        "考公", "背书", "刷题", "及格",
    ),
    "topic_coding": (
        "代码", "报错", "bug", "调试", "重构", "部署", "服务器", "崩了",
        "上线", "接口", "数据库", "写不出来",
    ),
    "topic_ai": (
        "大模型", "提示词", "token", "显卡", "算力", "开源",
        "微调", "agent", "ai", "模型", "推理", "智能体",
    ),
    # ---------------- 生活日常类 ----------------
    "topic_food": (
        "晚饭", "午饭", "早饭", "外卖", "奶茶", "咖啡", "夜宵",
        "饿了", "好吃", "做饭", "火锅", "烧烤", "减肥",
    ),
    "topic_sleep": (
        "睡觉", "失眠", "赖床", "早八", "做梦", "午睡", "困死了", "晚安", "睡不着",
    ),
    "topic_shopping": (
        "快递", "外卖", "剁手", "省钱", "吃土", "退款", "发货",
        "打折", "买了", "预算",
    ),
    "topic_health": (
        "生病", "感冒", "发烧", "医院", "头疼", "咳嗽",
        "吃药", "嗓子", "胃疼", "体检",
    ),
    "topic_weather": (
        "下雨", "降温", "好冷", "好热", "台风", "下雪", "刮风", "天气", "升温", "淋雨",
    ),
    "topic_travel": (
        "出门", "旅游", "高铁", "飞机", "堵车", "散步", "出差", "回家", "放假", "周末",
    ),
    # ---------------- 娱乐 / 兴趣类 ----------------
    "topic_gaming": (
        "游戏", "抽卡", "排位", "连跪", "上分", "副本", "开黑",
        "steam", "通关", "boss", "氪金", "打本",
    ),
    "topic_acg_media": (
        "b站", "视频", "番剧", "动漫", "电影", "音乐",
        "歌单", "演唱会", "up主", "直播", "短剧", "追剧",
    ),
    "topic_pets": (
        "猫", "狗", "宠物", "铲屎", "猫粮", "掉毛", "遛狗", "毛孩子",
    ),
    "topic_social": (
        "朋友", "室友", "同事", "聚会", "社恐", "聊天", "吵架", "道歉", "和好", "相亲",
    ),
    "topic_hardware": (
        "手机", "电脑", "键盘", "耳机", "显示器", "内存", "硬盘", "电池", "换新", "卡顿",
    ),
    # ---------------- 工作 / 家庭（补充簇，避免只剩情绪可联想） ----------------
    "topic_work": (
        "上班", "下班", "老板", "开会", "打卡", "请假", "项目", "汇报", "绩效", "辞职", "简历", "面试",
    ),
    "topic_family": (
        "爸妈", "家里", "父母", "亲戚", "过年", "催婚", "爷爷", "奶奶", "孩子", "老家",
    ),
}

# 命中簇最多取前 3 个：再多就成了"什么都能联想"，噪声会压过信号
MAX_MATCHED_CLUSTERS = 3
# 联想路的最小查询体量：2~3 字水聊（"哈哈""嗯嗯""好的"）只走字面匹配，不做发散联想
MIN_CORE_CHARS = 4

_CORE_CHAR_RE = re.compile(r"[a-zA-Z0-9\u4e00-\u9fff]")
# 纯语气词 / 应答词：没有任何概念或情绪信号
_FILLER_RE = re.compile(
    r"^(?:哈+|呵+|嘿+|嗯+|哦+|噢+|啊+|诶+|欸+|呃+|额+|呀+|好+|行|ok|okay|收到|了解|在吗|在么|在呢|[\s\W_]+)+$",
    re.IGNORECASE,
)
# 纯 ASCII 的触发词（ai / bug / emo / token / steam…）必须整词命中
_ASCII_TERM_RE = re.compile(r"^[a-z0-9_+#.-]+$")


def core_chars(text: str) -> str:
    """只保留有信息量的字符（去掉标点/空白/表情），用于判断查询体量。"""
    return "".join(_CORE_CHAR_RE.findall(str(text or "")))


def _is_filler(text: str) -> bool:
    """整句只是语气词/应答（"哈哈""嗯嗯""哦""？？"）。"""
    stripped = str(text or "").strip()
    return bool(stripped) and bool(_FILLER_RE.match(stripped))


def _term_in(text_lower: str, term: str) -> bool:
    """触发词是否出现在文本里。

    中文按子串匹配（中文没有空格分词，子串就是最实用的近似）；纯 ASCII 词必须整词命中，
    否则 "ai" 会在 "said" / "email" / "wait" 里误触发，把闲聊判成 AI 话题。
    """
    if not term:
        return False
    if _ASCII_TERM_RE.match(term):
        return re.search(rf"(?<![a-z0-9_]){re.escape(term)}(?![a-z0-9_])", text_lower) is not None
    return term in text_lower


def match_concept_clusters(text: str) -> list[str]:
    """返回文本命中的概念/情绪簇名（按命中词数降序，最多 MAX_MATCHED_CLUSTERS 个）。

    短噪声保护：长度 < 4 字符、且没有命中任何高信号词（长度 >= 2 的触发词）时返回 []，
    例如「嗯」「哈哈」「哦」「？」——这类水聊不应触发联想扩散。
    """
    raw = str(text or "").strip()
    if not raw:
        return []
    low = raw.lower()
    core = core_chars(low)
    if len(core) < MIN_CORE_CHARS and _is_filler(low):
        return []

    counts: dict[str, int] = {}
    high_signal = False
    for name, terms in CONCEPT_CLUSTERS.items():
        hit = 0
        for term in terms:
            if _term_in(low, term):
                hit += 1
                if len(term) >= 2:
                    high_signal = True
        if hit:
            counts[name] = hit
    if not counts:
        return []
    if len(core) < MIN_CORE_CHARS and not high_signal:
        return []
    # dict 保序 + 稳定排序：命中词数相同时按词表定义顺序取前面的簇
    ranked = sorted(counts.items(), key=lambda kv: kv[1], reverse=True)
    return [name for name, _count in ranked[:MAX_MATCHED_CLUSTERS]]


def expand_associative_terms(query: str, *, max_terms: int = 12) -> list[str]:
    """把命中簇里"查询中没有直接说出口"的联想词取出来，供 FTS5 联想路查询。

    均衡轮询：每一轮每个命中簇各出一个词，保证覆盖面，而不是让命中词最多的簇独占预算。
    """
    q = str(query or "")
    budget = max(0, int(max_terms))
    if not q.strip() or budget <= 0:
        return []
    clusters = match_concept_clusters(q)
    if not clusters:
        return []
    low = q.lower()

    buckets: list[list[str]] = []
    seen: set[str] = set()
    for name in clusters:
        bucket: list[str] = []
        for term in CONCEPT_CLUSTERS.get(name, ()):
            t = term.strip().lower()
            if not t or t in seen or _term_in(low, t):
                continue
            seen.add(t)
            bucket.append(t)
        buckets.append(bucket)

    out: list[str] = []
    cursor = 0
    while len(out) < budget:
        progressed = False
        for bucket in buckets:
            if cursor >= len(bucket):
                continue
            out.append(bucket[cursor])
            progressed = True
            if len(out) >= budget:
                break
        if not progressed:
            break
        cursor += 1
    return out


def compute_associative_score(query: str, candidate_text: str) -> float:
    """query 与候选文本的共享概念簇重合度，范围 [0.0, 1.0]；无共享簇返回 0.0。

    用余弦形式 shared / sqrt(|q| * |c|)，而不是 Jaccard：候选文本天然更长、更容易命中更多簇，
    Jaccard 会因为分母膨胀把"确实同属一个情绪簇"的候选压低。
    """
    q_clusters = set(match_concept_clusters(query))
    if not q_clusters:
        return 0.0
    c_clusters = set(match_concept_clusters(candidate_text))
    if not c_clusters:
        return 0.0
    shared = q_clusters & c_clusters
    if not shared:
        return 0.0
    denom = math.sqrt(len(q_clusters) * len(c_clusters))
    if denom <= 0:
        return 0.0
    return round(min(1.0, len(shared) / denom), 4)


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    """可选 embedding 扩展口：纯 Python 余弦相似度（不引入 numpy），空/零向量返回 0.0。

    负相似度一律截到 0.0：上层只把"正相关"当作联想证据，负相关的语义没必要参与融合。
    """
    if a is None or b is None:
        return 0.0
    n = min(len(a), len(b))
    if n <= 0:
        return 0.0
    dot = na = nb = 0.0
    for i in range(n):
        x = float(a[i])
        y = float(b[i])
        dot += x * y
        na += x * x
        nb += y * y
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return max(0.0, min(1.0, dot / (math.sqrt(na) * math.sqrt(nb))))
