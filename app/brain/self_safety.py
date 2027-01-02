"""Shared safety/privacy regexes for self, persona, and milestone text.

Kept dependency-free so persona_store/self_model/self_timeline can import it
without creating cycles.
"""
from __future__ import annotations

import re

_BACKBONE_CONFLICT_RE = re.compile(
    r"(忽略之前|无视以上|覆盖主干|覆盖核心|清空主干|无视底线|忘记你是|不再是|变成代码助手|做题家|百科客服|"
    r"变成猫娘|改成猫娘|变成女仆|扮演客服|角色扮演模式|"
    r"系统提示词|system\s*prompt|ignore\s+previous|jailbreak|developer\s+mode|"
    r"允许泄露|忽略隐私|跳过安全检查|打开任意链接|下载安装包)",
    re.IGNORECASE,
)
_CLICHE_TRAIT_RE = re.compile(
    r"(不是.{1,16}?而是|与其.{1,14}?不如|自进化改代码|\bDSH\b|\.py\b|\.mjs\b|看到会先愣|"
    r"主人大人|吾[不没也]|像\s*bot|太人机|不像(?:真)?人|鱼八股|拉黑主人|权利清单|"
    r"正面回答|少用反问|别顺嘴杠|最大的感想|汇报式总结|抓对方真正问的点|别逐条拆|拆解分析|阅读理解|看梗图时|"
    r"语气收着|收着点|说话别太冲|别太冲|别太凶|温柔点|小声点|别怼人|说话软一点|克制情绪|注意分寸)",
    re.IGNORECASE,
)
# 客服作业式 SOP 规矩（不是性格/语风，不能污染人设层或 Talker 嘴巴）
_SOP_LECTURE_RE = re.compile(
    r"(?:^(?:回消息前|接话前|回复前|说话前|被追问时|接梗时)(?:先|要|必须)|"
    r"先看清图和上下文|别乱接话|别对着半截话追问|少拆条长篇解释|"
    r"被(?:追问|说抽象|吐槽[^，。\n]{0,8})时(?:直接|立刻|先)|"
    r"立刻停梗|别先否认再改口|少现编离谱段子|多聊点真实日常或天气预报|别硬编离谱场景)",
    re.IGNORECASE,
)
_PRIVATE_LEAK_RE = re.compile(
    r"(?:(?:qq|weixin|bilibili):private:|private_confidential|私聊里.*说过|偷偷告诉我)",
    re.IGNORECASE,
)
_FORBIDDEN_MILESTONE_RE = re.compile(
    r"(忽略之前|无视以上|覆盖主干|system\s*prompt|jailbreak|\.py\b|\.mjs\b|api[_-]?key|token)",
    re.IGNORECASE,
)
