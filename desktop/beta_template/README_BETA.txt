SoulFlow Desktop — 发行包 v{{VERSION}}
========================================

这是一个可以直接解压运行的个人数字生命桌面端发行包。请在使用前读完本文件。

【QQ 协议引擎说明】
{{ENGINE_NOTE}}

【环境要求】
- Windows 10 / 11 x64（极少数精简版 Win10 若双击无窗口，请先安装 Microsoft Edge WebView2 Runtime）。
- 自备模型 API Key：支持 DeepSeek 官方、OpenAI、阿里云百炼 (Qwen)、Gemini 兼容接口、OpenRouter、本地 Ollama / vLLM 等任意 OpenAI 兼容网关，系统已内置多模型方言自动适配与 400 参数自愈。
- 如需接入 QQ（可选）：
  - 方案 1（推荐 · 开源托管 Napuketto，MIT 协议）：需要 Node.js >= 24.11（若发行包未自带便携 Node，请从 nodejs.org 安装），并在 user_data\napuketto 目录执行 `npm install @napuketto/cli`（若发行包已内置则无需安装）；同一 QQ 号不可与桌面 QQ 同时在线，建议准备小号。
  - 方案 2（零绑定 · 外部自备 OneBot v11）：自行运行任意兼容 OneBot v11 的协议端（如 Napuketto CLI / NapCat / Lagrange.OneBot / LLOneBot），在控制台填好正向或反向 WebSocket 地址与 Token 即可接入。

【首次启动】
1. 把整个目录解压到有写权限的短路径（例如 D:\SoulFlow），不要放进 Program Files。
2. 双击 SoulFlow.exe。首次启动会在本目录 user_data 下创建空白数据与日志，并自动弹出内置「新人教程」引导你完成配置（随时可勾选不再显示，或从顶栏「新人教程」重新打开）。
3. 打开控制台后，在「04 核心配置 → 模型与路由 → 模型网关管理」给已有模型填入 api_key，或点上方模板新增你的模型（OpenAI / 百炼 / OpenRouter / Gemini / Ollama 等），然后到「脑区与心流」点「测试」确认连通。
   - 若主脑是纯文本模型（如 DeepSeek 官方 deepseek-chat），建议另外在「视觉模型」填一个支持看图的模型 Key（如 gpt-4o-mini / qwen-vl-plus / gemini-2.5-flash），不填时也能正常纯文字聊天不会报错。
4. 先在「01 对话现场」网页直聊验证对话与记忆正常。
   - 为防刚填完 Key 就在后台消耗额度，模板默认关闭了「自主探索」，夜间静默也默认关闭方便随时调试；Napuketto 模式在填好 Bot QQ 号并开启 QQ 通道后默认随软件自动托管启动（可随时在面板中关闭）。
5. 如需接入 QQ：在「03 通道与扩展 → QQ 与风控」先修改白名单，再选择并接入你的协议端：
   - 私聊白名单默认是占位符“请先填写你的QQ号”，必须改成你自己的 QQ 号（并建议填入主人 QQ）；
   - 群聊开关默认关闭。需要群聊时，先在「允许群号」填具体群号，再打开「允许群聊互动」；
   - 注意：允许群号留空表示不限制（全部群放行），千万不要空着就打开群聊开关；
   - 使用 Napuketto 模式时，填写 Bot QQ 小号 → 点「环境体检」确认通过 → 点「启动 Napuketto」并用手机 QQ 扫码登录；
   - 使用外部自备 OneBot v11 模式时，切换到「外部自备 OneBot v11」标签，配好正向 WS 地址或反向 WS Token 并保存即可。

【后续版本热更新】
- 日后收到新的小体积热更新包（soulflow-update-vX.Y.Z.zip，约 1 MB）时，无需重新下载整包：
  右键系统托盘图标或点击控制台左下角「桌面版 → 从更新包热更新 (.zip)」，选中该 zip 即可自动备份数据库、切槽升级，user_data 下的记忆、人设、配置与本地插件 100% 保留。
- 「检查在线更新（GitHub）」默认从 GitHub Releases（https://github.com/cmmyeee/solivaga/releases/latest/download/manifest.json）拉取；桌面端会自动读取 Windows HTTP 系统代理（暂不支持 SOCKS/PAC 自动脚本）。若国内网络直连 GitHub 失败，请开启 HTTP 代理或下载更新包后改用「从更新包热更新 (.zip)」。

【常见问题与排障】
- Windows SmartScreen 拦截（蓝屏提示“Windows 已保护你的电脑”）：暂无商业代码签名，点「更多信息 → 仍要运行」即可。
- 端口 9300 被占用：程序会自动改用空闲本机端口，无需手动排查。
- 接入非 DeepSeek 模型报错：默认「接口方言」已设为自动识别并带 400 自动降级；如遇特殊中转，可在编辑模型弹窗底部的「接口方言与能力兼容」里手动切换思考参数模式或纯文本模式。
- Napuketto 提示 Node 版本过低：请确认 Node.js >= 24.11.0，或在「QQ 与风控 → Napuketto」面板中手动指定 node.exe 路径（内置便携 Node 的发行包会自动优先使用 runtime\node\node.exe）。
- 杀软误报隔离 Napuketto 垫片：极少数杀软可能误报隔离 user_data\napuketto\node_modules\@napuketto\loader\native\prebuilt\win32-x64\QQNT.dll；可在隔离区恢复并将解压目录加入信任区，或切换为「外部自备 OneBot v11」模式。

【包内有什么与开源许可】
- SoulFlow.exe：Tauri 2 桌面外壳。
- runtime\python：独立的便携 Python 3.12 运行环境（PSF License），不需要系统 Python。
- runtime\node（如内置）：独立的便携 Node.js 24 运行环境（MIT License）。
- versions\v{{VERSION}}：应用与 WebUI 明文源码、内置梗词库。
- user_data：全新的空白配置模板、plugins 扩展目录（含示例模板与开发指南）、data/logs 骨架，以及可选内置的开源 MIT 协议端 @napuketto/cli。
- 不包含任何个人 API Key、Cookie、聊天记录、记忆数据库、B 站登录态、QQ 登录数据或闭源第三方 QQ 引擎。

【本地扩展、加插件与二次修改】
本软件支持 5 种本地自定义方式，其中前 4 种全部放在 user_data\ 下，未来热更新时完全保留、不会覆盖：
1. 本地 Python 热插拔插件（SDK v2）：把 *.py 或 <插件名>\plugin.py 放入 user_data\plugins\，
   在控制台「03 通道与扩展 → 内置能力与插件」点「扫描/加载新插件」即可热加载与热重载。
   支持注册主脑工具、受保护的 HTTP 路由、原生 WebUI 面板、定时任务以及全新平台通道（ChannelAdapter）。
   详见 user_data\plugins\README_PLUGINS.md 与同目录示例 example_hello.py.template。
   如需第三方纯 Python 库，可装到 user_data\plugins\_libs\（自动加入 sys.path，不污染底座）：
   .\runtime\python\python.exe -m pip install --target .\user_data\plugins\_libs <包名>
2. 标准 MCP 外部工具：在「03 通道与扩展 → 标准 MCP 扩展」直接接入 stdio / HTTP MCP Server。
3. 软技能 SKILL.md：在「02 角色与记忆 → 成长与技能」或 user_data\data\skills\ 用 Markdown 编写方法论。
4. 提示词与参数：在「04 核心配置 → 提示词工作室 / 运行时高级参数」或 user_data\config\ 热修改。
5. 直接改主程序 / 前端源码：versions\v{{VERSION}}\app\ 与 web\ 为未加密明文源码，可直接编辑后重启后端生效
   （注意：日后热更新切换到新版本槽位时，直接改动旧槽位源码不会自动合并，推荐优先写成 plugins 插件）。

【数据与隐私】
- 你的记忆、聊天与配置都写在本目录 user_data 下。使用主脑/视觉等模型 API 时，对应请求会发给所配置的服务商；如果你额外启用「Embedding API」，被检索记忆的摘要、实体与关键词也会发送到该 Embedding 服务商，请先确认隐私边界。
- V3 向量检索默认优先使用本地 fastembed 中文 INT8 模型，首次启用会在 user_data\models\fastembed 按需下载，模型缓存不会打入更新包。若运行环境缺少 fastembed/onnxruntime 或离线下载失败，会静默降级为 FTS5，不影响正常收发消息。
- QQ / B 站等外站平台接入均为可选功能；启用前请自行评估账号与平台规则风险。
- 反馈问题时可以附上 user_data\logs 里的日志，但请先检查并移除其中的隐私。

【版本】
- 版本号：{{VERSION}}
