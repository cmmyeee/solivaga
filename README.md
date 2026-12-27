# Solivaga

> 开源的多平台 AI 聊天机器人框架与 Windows 桌面端 —— 目前原生支持 **QQ（群聊 / 私聊）**、**B 站（评论 / 私信）** 与 **网页直聊**，可通过插件扩展更多平台。
>
> Open-source multi-platform AI chatbot framework & Windows desktop app supporting **QQ (groups & DMs)**, **Bilibili**, and **Web Chat**, with OneBot v11, MCP, and Python plugins.

---

## 这个项目能做什么？

- **多平台接入，共用一套大脑与记忆**：
  - 机器人在 QQ 群、QQ 私聊、B 站和网页控制台里是“同一个人”，能够跨平台认出同一个好友、记住你们聊过的事；
  - 内置严格隐私隔离，私聊内容不会泄露到群聊或公开评论区。
- **更像真人的群聊互动**：
  - 群里不会像客服一样每句必回，而是能根据语境自己决定接话、引用回复、@ 某人或保持沉默；
  - 支持看群里的图片、GIF 动图与长截图（优先走本机 OCR 识别文字，省钱且准确），支持自动收集群友表情包并在合适时机发表情；
  - 内置联网搜索、网页阅读、B 站视频理解等常用工具，也可以按需开启冷场时的自主活动。
- **自带桌面应用与可视化控制台**：
  - 提供 Windows 便携版，解压双击 `SoulFlow.exe` 就能打开图形化控制台（带 6 步新人引导）；
  - 修改人设、切换大模型、配置群/私聊白名单、查看机器人每一轮的思考与调用记录，全在网页里点点鼠标完成，不需要手改代码。
- **兼容绝大多数大模型 API**：
  - 支持 **DeepSeek、OpenAI、Gemini、阿里云百炼 (Qwen)、OpenRouter、本地 Ollama / vLLM** 等任意 OpenAI 兼容接口；
  - 可按角色分配模型（主脑对话 / 后台整理记忆 / 视觉看图），自动兼容不同服务商的参数差异。
- **灵活的 QQ 接入方式（纯 OneBot v11）**：
  - **开箱托管模式（Napuketto · MIT 开源）**：在控制台填好 Bot QQ 小号，一键体检并扫码即可登录；
  - **外部自备模式（零绑定）**：标准 OneBot v11 正向 / 反向 WebSocket，可自由对接 **NapCat、Lagrange.OneBot、LLOneBot** 或任何兼容协议端；
  - 自带防风控护栏：支持白名单、夜间静默、单群/全局冷却、每小时回复上限与异常自动熔断。
- **方便二次开发与扩展**：
  - **本地 Python 插件**：把脚本放进 `plugins/` 目录即可热加载，支持新增工具、定时任务、前端面板以及接入全新聊天平台，且软件更新时不覆盖用户数据；
  - **标准 MCP 扩展**：支持在控制台直接接入本地 `stdio` 或远端 HTTP MCP 工具服务。

---

## 快速上手

### 方式一：直接下载 Windows 便携版（推荐，免配环境）

1. 前往 [GitHub Releases](https://github.com/cmmyeee/solivaga/releases) 按需选择其一：
   - **全能零依赖版** `soulflow-public-v1.2.21.zip`（约 121 MB）：内置桌面端、便携 Python、便携 Node.js 24、开源 QQ 协议端 Napuketto、离线梗词库与视频抽帧组件，空白电脑解压双击即用。
   - **轻量纯协议版** `solivaga-lite-v1.2.21.zip`（约 40 MB）：仅含桌面端与便携 Python，适合先用网页聊天、或已经自己跑了 NapCat / Lagrange / LLOneBot 等外部 QQ 协议端的用户。
2. 解压到有写权限的短路径（例如 `D:\Solivaga`），双击 `SoulFlow.exe`。
3. 跟着弹出的「新人教程」填好大模型 API Key，先在 **对话** 试试网页直聊，满意后再去 **平台与插件 → 平台与草稿 → QQ 连接与风控** 填好白名单并接入 QQ。

### 方式二：从源码运行（开发者）

> 环境要求：Python `>= 3.11`（推荐 `3.12`）；如果要用内置托管的 Napuketto 登 QQ，另需 Node.js `>= 24.11`。

```bash
# 1. 拉取源码并安装依赖
git clone https://github.com/cmmyeee/solivaga.git
cd solivaga
python -m venv .venv

# Windows PowerShell 激活虚拟环境并安装：
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"

# 2. 复制示例配置（config/app.yaml 和 config/models.yaml 已被 .gitignore 忽略）
cp config/app.example.yaml config/app.yaml
cp config/models.example.yaml config/models.yaml

# 3. 启动服务，然后浏览器打开 http://127.0.0.1:9300
uvicorn app.main:app --host 127.0.0.1 --port 9300
```

> **提示**：为了保持源码仓库轻巧（仅 4 MB），16 MB 的离线梗词库 `memes.db` 没有提交到 git，缺少时程序仍可正常运行；需要时可从 Release 全能包里复制 `memes.db` 到 `app/plugins/memewiki_assets/memes.db` 或 `data/memewiki/memes.db`。

---

## QQ 接入安全提醒

1. **先配白名单再上线**：默认配置会拦截所有私聊且关闭群聊；接入前请先在控制台填入你自己的 QQ 号（主人/私聊白名单）与允许发言的群号（注意：**允许群号留空 = 所有群都放行**）。
2. **避免同号互踢**：同一个 QQ 号不能同时在桌面 QQ 和协议端在线，建议准备一个小号给机器人用。
3. **两种协议端随时切换**：
   - 使用 **Napuketto**（开源 MIT）：在 `napuketto/` 目录装好 `@napuketto/cli`（全能版已内置），在控制台填好 Bot QQ 号 → 点「环境体检」→ 点「启动」扫码即可；
   - 使用 **外部 OneBot v11**：切到「外部自备 OneBot v11」标签，填好正向 WS 地址（如 `ws://127.0.0.1:3001`）或把外部协议端的反向 WS 指到 `ws://127.0.0.1:9300/ws/onebot`（需填 Token）即可。

---

## 插件开发与进阶文档

- **本地插件开发指南**：[plugins/README_PLUGINS.md](plugins/README_PLUGINS.md) · 示例模板 [plugins/example_hello.py.template](plugins/example_hello.py.template)
- **内部架构设计文档**：[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- **运行单元测试**：`pytest tests -p no:cacheprovider -q`

---

## 免责声明与开源协议

- 本项目仅供个人学习、本地自用与多平台机器人技术研究，请遵守各平台使用规范，合理开启白名单与冷却限流，自行评估账号风控风险。
- 你的 API Key、聊天记录与记忆库全部保存在本地，不会上传第三方服务器（调用你自行配置的大模型接口除外）。
- 基于 [MIT License](LICENSE) 开源。
