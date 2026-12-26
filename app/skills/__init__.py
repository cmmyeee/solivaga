"""Solivaga 按需加载的程序性软技能库 (`app/skills/`).

采用渐进披露设计：日常聊天绝不塞入完整技能正文，仅在存在生效技能时注入极短索引，
主脑命中场景时再通过 `skill_load(skill_id)` 按需读取正文；模型提炼的新技能只能通过
`skill_propose` 进入 PR 成长提案箱，经 Critic 审稿与主人批准后才升格生效。
"""

from .store import SkillRecord, SkillStore
from .tools import register_skill_tools

__all__ = ["SkillRecord", "SkillStore", "register_skill_tools"]
