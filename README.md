# Solivaga

> 开源的多平台 AI 生命体框架与 Windows 桌面端 —— 原生支持 **QQ（群聊 / 私聊）**、**B 站（评论 / 私信 / 视频与主页理解）** 与 **网页直聊**，内置混合向量记忆 V3、6 档统一隐私权限、证据复盘式自我成长、Plugin SDK v2.1 与 MCP 扩展。
>
> Open-source multi-platform AI agent framework & Windows desktop app supporting **QQ (groups & DMs)**, **Bilibili**, and **Web Chat**, with hybrid vector/FTS5 Memory V3, a unified 6-surface privacy/policy core, evidence-backed self-growth, OneBot v11, Plugin SDK v2.1, and MCP.

---

## 核心特性

- **单一自我 + 混合向量记忆 V3**：
  - 机器人在 QQ 群、QQ 私聊、B 站和网页控制台里是“同一个人”，跨平台共享 `SelfCore` 与跨端人物档案（`person_identities` + 按群名片 `group_cards`）；
  - 采用 **原话优先 + 混合检索（FTS5 + 向量 RRF）**：可选本地轻量 INT8 向量模型（`fastembed`）或云端 Embedding API，支持 48 小时跨窗时间轴（`【最近这阵子】`）、长断档收口与热增量精准召回、后台线程整编与事件即时唤醒补算。
- **6 档统一隐私与权限底座（`app/policy.py`）**：
  - 全链路统一收口为 6 档互斥场景（`owner_private` / `trusted_dm` / `group_social` / `public_square` / `autonomy_solo` / `autonomy_evolve`）；
  - 默认多端单脑互通，**公开广场（如 B 站评论区）物理硬锁死只读 `global`**；支持一键开启**严格按窗隔离（`strict_group_privacy`）**；自我层编辑与主人私有档案在非主人入口始终隔离。
- **受控自我成长与自主循环**：
  - 支持 `SELF.md` 睡眠整合、证据复盘（带 SQL 水位游标防重刷）与**提案箱审批制（PR 模式）**，避免模型裸写大脑；
  - 支持程序性软技能（`skills/*/SKILL.md`）、小念头追踪（`explore` / `chat_followup` / `reminder` / `evolution_idea`）以及按权重可零值关闭的自主逛网/反刍/冷场互动。
- **自然群聊与多模态感知**：
  - 群里按语境自主决定接话、引用回复、`@` 某人、贴表情回应（`[react]`）或保持沉默，支持 0-Token 短句复读与群动态感知；
  - 支持看群图、GIF 动图与长截图（近期图直看、旧图按需批量速记、长截图优先本机 Windows OCR 抄字）；支持自动收图/发表情包、QQ 语音自动转写与富媒体外发（图片/语音/视频/文件）。
- **B 站统一互动与联网冲浪**：
  - 统一 `BilibiliSession` 与风控策略，支持扫码登录、评论 `@/回复`（默认支持外发审阅箱）、私信互动、视频/合集/UP 主页理解，以及联网搜索、网页阅读与书签自主逛网。
- **兼容主流大模型 API & 多角色路由**：
  - 支持 **DeepSeek、OpenAI、Gemini、阿里云百炼 (Qwen)、OpenRouter、本地 Ollama / vLLM** 等 OpenAI 兼容接口及原生 Gemini 接口；
  - 可按角色独立分配模型（主脑对话 / 记忆整理 / 视觉看图 / 向量嵌入），并实时展示每轮思考与调用流水。
- **纯 OneBot v11 双模式 QQ 接入 + 防风控护栏**：
  - **内置托管模式（Napuketto · MIT 开源）**：控制台填好 Bot QQ 小号，一键体检并扫码登录；
  - **外部自备模式（零绑定）**：标准 OneBot v11 正向 / 反向 WebSocket，自由对接 **NapCat、Lagrange.OneBot、LLOneBot** 等协议端；
  - 内置白名单、夜间静默、单群/全局冷却、每小时上限与禁言/异常自动熔断。
- **可观测首页工作台与全站前端重构**：
  - 扁平二级导航（8 入口 / 4 分组），首页集中展示状态条、需你关注、4 项 KPI、渠道矩阵、实时调用流与活跃会话；
  - 外部扩展独立成页（含 B 站统一互动页），插件配置升级为固定头 + 标签页 + 粘底保存栏的独立弹窗，长表单不再裁切。
- **全量固定提示词工作台**：
  - 18 项固定提示词按 5 大分组全量暴露可编辑（含前置语感示范 `voice_anchors`），`/api/config/prompts` 同源返回 `assembled` 完整拼装透视，改一处即可看清最终提示词。
- **多平台能力解耦**：
  - 窗口头自动带通道名，按 `ChannelCapabilities` 条件化表情包清单与出站标记清洗，纯文本回复通道不再注入无关表情清单；
  - 跨平台合并主人档案入站自动回认（群内仍锁 `group_social`），`onebot.bot_ids` 严格限定 QQ 平台。
- **Plugin SDK v2.1、MCP 与热更新桌面端**：
  - **本地 Python 插件**：支持 WebUI 上传 ZIP 安全导入（默认关闭，含防路径穿越/符号链接校验）与热加载，`manifest.json` 支持声明 `dependencies`（纯 PyPI 需求串，启用时自动 `--target` 装入 `<plugin>/lib`）与 `requires_sdk` 版本校验；支持新增工具、消息入站增强、定时任务、前端面板及自定义平台通道，且升级不覆盖用户数据；随包附带默认关闭的样板插件；
  - **标准 MCP & 梗百科**：控制台直接接入本地 `stdio` 或远端 HTTP MCP 服务；内置本地梗百科并支持一键拉取官方词库更新；
  - **双槽热更新桌面端（Tauri v2）**：Windows 便携绿色版解压即用，内置新人引导，支持应用内一键检查并安装 `<1 MB` 热更新包。

---

## 快速上手

### 方式一：直接下载 Windows 便携版（推荐，免配环境）

1. 前往 [GitHub Releases](https://github.com/cmmyeee/solivaga/releases) 按需选择其一：
   - **全能零依赖绿色版** `soulflow-public-v1.2.36.zip`（约 147 MB）：内置桌面端、便携 Python、便携 Node.js 24、开源 QQ 协议端 Napuketto、离线梗词库与视频抽帧组件，解压双击即用。
   - **轻量纯协议绿色版** `solivaga-lite-v1.2.36.zip`（约 66 MB）：仅含桌面端与便携 Python，适合先用网页直聊，或已自备 NapCat / Lagrange / LLOneBot 等外部 OneBot v11 协议端的用户。
   - **桌面端热更新包** `solivaga-update-v1.2.36.zip`（约 0.9 MB）：已有桌面端用户可直接在应用内点击「检查更新」自动平滑升级，保留全部本地配置与记忆数据。
2. 解压到有写权限的短路径（例如 `D:\Solivaga`），双击 `SoulFlow.exe`。
3. 跟着弹出的「新人教程」填好大模型 API Key，先在 **对话** 体验网页直聊，满意后再去 **渠道 → QQ 与草稿** 配置白名单并接入 QQ 或 B 站（外部插件与扩展在 **外部扩展** 页管理）。

### 方式二：从源码运行（开发者）

> 环境要求：Python `>= 3.11`（推荐 `3.12`）；如需使用内置托管的 Napuketto 登 QQ，另需 Node.js `>= 24.11`。

```bash
# 1. 拉取源码并创建虚拟环境
git clone https://github.com/cmmyeee/solivaga.git
cd solivaga
python -m venv .venv

# Windows PowerShell 激活环境并安装（如需本地 INT8 向量检索，可加 [vectors]）：
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
# 可选：pip install -e ".[vectors]"

# 2. 复制示例配置（config/app.yaml 和 config/models.yaml 已被 .gitignore 忽略）
cp config/app.example.yaml config/app.yaml
cp config/models.example.yaml config/models.yaml

# 3. 启动服务，浏览器打开 http://127.0.0.1:9300
uvicorn app.main:app --host 127.0.0.1 --port 9300
```

> **提示**：为保持源码仓库轻巧（约 5 MB），离线梗词库 `memes.db` 未提交到 Git；缺失时程序仍可正常运行，需要时可在控制台「梗百科」一键在线更新官方词库，或从 Release 全能包复制到 `app/plugins/memewiki_assets/memes.db` / `data/memewiki/memes.db`。

---

## QQ 接入安全提醒

1. **先配白名单再上线**：默认配置会拦截所有私聊且关闭群聊；接入前请先在控制台填入主人 QQ 号、私聊白名单与允许发言的群号（注意：**允许群号留空 = 所有群都放行**）。
2. **避免同号互踢**：同一个 QQ 号不能同时在桌面 QQ 和协议端在线，建议准备专用小号给机器人使用。
3. **两种协议端随时切换**：
   - **Napuketto（开源 MIT）**：在 `napuketto/` 目录安装 `@napuketto/cli`（全能版已内置），在控制台填好 Bot QQ 号 →「环境体检」→「启动」扫码即可；
   - **外部 OneBot v11**：切换到「外部自备 OneBot v11」，配置正向 WS 地址（如 `ws://127.0.0.1:3001`）或将外部协议端反向 WS 指向 `ws://127.0.0.1:9300/ws/onebot`（建议配置 Access Token）。

---

## 文档与开发

- **系统架构总览**：[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- **本地插件开发指南**：[plugins/README_PLUGINS.md](plugins/README_PLUGINS.md) · 示例模板 [plugins/example_hello.py.template](plugins/example_hello.py.template)
- **运行单元测试**：`pytest tests -p no:cacheprovider -q`

---

## 免责声明与开源协议

- 本项目仅供个人学习、本地自用与多平台 AI Agent 技术研究，请遵守各平台使用规范，合理开启白名单与冷却限流，自行评估账号风控风险。
- 你的 API Key、聊天记录与记忆库全部保存在本地，不会上传第三方服务器（调用你自行配置的大模型或工具接口除外）。
- 基于 [MIT License](LICENSE) 开源。
