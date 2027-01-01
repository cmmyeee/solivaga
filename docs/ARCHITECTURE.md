# Solivaga 系统架构总览

> 对应当前主线架构（`v1.2.33+`）。Solivaga 是一个**单一自我（Single-Ego）多平台 AI Agent 框架与 Windows 桌面端**，全部业务状态本地保存在 SQLite（`brain.sqlite`）与 Markdown 记忆目录中。

---

## 1. 分层总览

```mermaid
flowchart TD
    subgraph Channels["一、多平台通道层 app/channels/ & app/adapters/"]
        C_WEB["WebChannel (控制台主人直聊)"]
        C_QQ["QQOneBotChannel (Napuketto / 外部 OneBot v11)"]
        C_BILI["BilibiliChannel (评论 @/回复 + 私信)"]
        C_EXT["外部插件通道 (register_external_channel)"]
    end

    subgraph Policy["二、唯一权限与隐私底座 app/policy.py"]
        P_SURF["6 档互斥 Surface + PrivacyMode (unified / strict)"]
        P_GUARD["DeliveryGuard 限流/静默/熔断 + OutboxReviewQueue 外发审阅箱"]
    end

    subgraph Brain["三、核心心流主脑 app/brain/"]
        HF["HeartFlowEngine (TurnIngress / TurnContext / TurnCompletion / Delivery)"]
        AUTO["AutonomyRunner (explore / proactive / incubate / self_evolve)"]
        GROW["SelfModel (SELF.md) + SelfReflectionEngine + GrowthProposalStore"]
        HOT["HotSessionManager (KV 前缀稳定 + Store 变更自动失效)"]
    end

    subgraph Memory["四、混合记忆 V2/V3 app/memory/"]
        REC["MemoryRecall (原话优先 + 混合向量/FTS5 RRF)"]
        CON["MemoryConsolidator + MemoryIndexer (事件唤醒向量补算)"]
        PER["PersonStore (跨平台 person_identities + 分群 group_cards)"]
    end

    subgraph Tools["五、工具、技能与扩展 app/plugins/ & app/skills/"]
        REG["ToolRegistry (核心工具 + tool_discover 延迟工具)"]
        SDK["ExternalPluginManager (SDK v2.1 / ZIP 导入 / 富媒体外发)"]
        MCP["MCP Client (stdio / HTTP) + SkillStore (SKILL.md)"]
        BILI_CORE["app/bilibili/ (统一 Session / WBI / Policy)"]
    end

    Channels --> P_SURF --> HF
    P_GUARD <--> HF
    HF <--> HOT
    HF <--> Memory
    HF <--> Tools
    AUTO <--> GROW
    AUTO <--> Memory
    AUTO <--> Tools
    HF --> Channels
```

---

## 2. 唯一隐私与权限底座（`app/policy.py`）

全系统所有记忆召回、Vault 文件读取、跨流历史读取、工具可见性与自我层写权限，统一由 `app/policy.py` 裁决：

| `Surface` | 典型场景 | 自我层写权限 | 主人专属工具 / 私有档案 | 记忆读取边界 |
| --- | --- | --- | --- | --- |
| `owner_private` | Web 控制台、主人私聊 | 允许 | 允许 | 全量可读 |
| `trusted_dm` | 白名单好友私聊 / B 站私信 | 禁止 | 禁止 | 默认 `unified` 互通；`strict` 仅限 `global` + 当前流 + 该人 `private:<pid>` |
| `group_social` | QQ 群聊（含群内主人发言） | 禁止 | 禁止 | 默认 `unified` 互通；`strict` 仅限 `global` + 当前群 |
| `public_square` | B 站公开评论线索 | 禁止 | 禁止 | **始终物理硬锁只读 `global`**，路人不建档 |
| `autonomy_solo` | 自主逛网 / 独处反刍 | 禁止 | 禁止（仅只读 `self/` 与公开知识） | `global` + `stream:autonomy:self`（`unified` 下可参考公开群） |
| `autonomy_evolve` | 证据复盘与睡眠整合 | 允许（受提案审批/安全正则守卫） | 禁止（仅只读 `self/` 与公开知识） | 同 `autonomy_solo` |

---

## 3. 核心模块地图

| 目录 | 职责 |
| --- | --- |
| `app/main.py`, `runtime.py`, `config.py`, `schemas.py`, `desktop_entry.py` | 启动编排、依赖注入、YAML 配置热更、代码槽位与 `user_data` 分离 |
| `app/policy.py` | 6 档 `Surface`、`PrivacyMode`、工具权限、记忆/Vault/跨流可见性单一真相源 |
| `app/brain/` | `HeartFlowEngine`、纯文本 `CognitivePlanner`、KV 稳定 `PromptBuilder`、自主循环、证据复盘（SQL 12 条水位游标）、`SELF.md` 睡眠整合、提案审批、安全正则 `self_safety.py` |
| `app/memory/` | SQLite 分层记忆 V2/V3、`MemoryRecall`（FTS5 + 可选 `fastembed`/API 向量 RRF）、`MemoryConsolidator`、`MemoryIndexer`、`Compaction`、`PersonStore`、`scopes.py` |
| `app/sensory/` | `StreamManager`（`chat_streams` + `raw_messages` 幂等落库）、`ImageCache`、本机 Windows OCR（`ocr.py`）、截图清洗（`vision_clean.py`） |
| `app/channels/` & `app/adapters/` | 统一通道接口 `ChannelAdapter` / `ChannelManager` / `OutboxReviewQueue`；Web、QQ（Napuketto / OneBot v11 + 图片按需批速记 + 富媒体外发）、B 站双向通道 |
| `app/bilibili/` | 统一的 B 站会话管理（`BilibiliSession` / WBI / `bili_ticket` / 鉴权缓存联动）与读写策略（`BilibiliPolicy`） |
| `app/plugins/` & `app/skills/` | `ToolRegistry`、`ExternalPluginManager`（SDK v2.1 + 安全 ZIP 导入）、`MCPClient`、`SkillStore`（渐进式 `SKILL.md`）、记忆/视觉/QQ/B 站/冲浪/表情包/梗百科内置工具 |
| `app/guard/` & `app/llm/` | `ContentFirewall`、`DeliveryGuard`（冷却/静默/熔断）；多模型 `LLMGateway`、`ModelRouter` 与实时调用观测环形缓冲 |
| `app/server/` & `web/` | FastAPI HTTP + WebSocket 服务、鉴权令牌与 PRTS 风格可视化控制台（纯 ES Modules，零前端构建依赖） |
| `desktop/` & `scripts/` | Tauri v2 Windows 桌面壳、双槽位热更新、公开仓脱敏导出与绿色包/热更新包构建脚本 |

---

## 4. 关键运行循环与设计不变量

1. **Web 主人直聊单轨同步**：入站落库后直接串行执行单次回合，不再触发重复防抖回合；群聊/私聊经防抖合并锚点后进入 `HeartFlowEngine`。
2. **记忆整编 → 向量补算事件唤醒**：`MemoryConsolidator` 写入新长期记忆后通过 `asyncio.Event`（5 秒冷却合并）即时触发向量索引补算，同时保留低频兜底巡检。
3. **成长闭环防假批准与防重刷**：提案审批与睡眠整合仅在实际产生变更时标记生效并归档旧笔记；复盘游标持久化于 `reflection_cursors` 表并在 SQL 层前置过滤；`ConfigManager` / `SelfModelStore` / `SkillStore` 变更自动失效 `HotSession`。
4. **代码槽位与用户数据分离**：桌面端把代码放在 `versions/vX.Y.Z/`，把配置、数据库、插件与模型缓存全部留在 `user_data/`，实现 `<1 MB` 热更新零覆盖升级与平滑兼容旧配置/旧数据库表。
