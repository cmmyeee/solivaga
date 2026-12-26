# Solivaga / SoulFlow 本地扩展与插件开发指南（SDK v2）

本软件预留了 **5 层本地扩展与修改能力**，前 4 层全部存放在 `user_data/` 下，**热更新或版本回滚时完全保留，不会被覆盖**：

| 方式 | 文件 / 入口位置 | 热更新是否保留 | 适合场景 |
|---|---|---|---|
| **1. 本地 Python 插件（SDK v2）** | `user_data/plugins/`（控制台 `03 通道与扩展 → 内置能力与插件`） | 保留 | 给主脑加新工具、加定时任务、挂自定义 HTTP 接口与 WebUI 面板、接入全新聊天平台（Telegram / Discord / Webhook 等） |
| **2. 标准 MCP 外部工具** | 控制台 `03 通道与扩展 → 标准 MCP 扩展` | 保留 | 免写 Python，直接挂载社区 `stdio` 或 `Streamable HTTP` MCP Server |
| **3. 软技能 `SKILL.md`** | `user_data/data/skills/*.md`（控制台 `02 角色与记忆 → 成长与技能`） | 保留 | 用 Markdown 给智能体编写按需加载的操作规范 / SOP |
| **4. 提示词与配置热改** | `user_data/config/`（`persona.md`、`prompts.yaml`、`app.yaml`、`models.yaml`） | 保留 | 调整性格、说话标尺、脑区路由、记忆隐私与风控参数 |
| **5. 直接改主程序 / 前端源码** | `versions/v<版本号>/app/` 与 `web/` | 升级新槽位时需自行迁移 | 深度魔改主脑流程、重写 WebUI 页面 |

---

## 一、快速上手：30 秒启用第一个插件

1. 在本目录（`user_data/plugins/`）找到 `example_hello.py.template`，复制或重命名为 `example_hello.py`。
2. 打开控制台 → **03 通道与扩展 → 内置能力与插件**，点右上角 **「🔄 扫描/加载新插件」**。
3. 卡片加载成功后：
   - 点 **「面板」** 可直接交互测试插件路由；
   - 点 **「配置」** 可在线编辑插件专属 JSON（保存在 `user_data/data/plugins/<plugin_id>/config.json`）；
   - 修改 `.py` 后点 **「重载」** 即可热更新生效，无需重启软件。

支持两种目录形态：
- **单文件插件**：`user_data/plugins/<plugin_id>.py`
- **多文件包插件**：`user_data/plugins/<plugin_id>/plugin.py`（可选配 `manifest.json`、私有依赖目录 `lib/` 或 `vendor/`）

> 注意：`plugin_id` 仅允许字母、数字、`_`、`-`，不能与内置模块名冲突（`qq`、`web`、`bilibili`、`memory`、`vision`、`surf`、`memes`、`memewiki`、`autonomy`、`stream_vision`、`external`）。以下划线 `_` 或 `.` 开头的文件/目录会被自动忽略。

---

## 二、PluginAPI（SDK v2）完整接口速查

插件入口需提供 `async def setup(api):`（可选 `PLUGIN_META = {...}` 与 `async def teardown(api):`）。

### 1. 注册主脑工具：`api.register_tool(...)`
```python
api.register_tool(
    name="ext_weather",
    description="查询指定城市天气",
    parameters={
        "type": "object",
        "properties": {"city": {"type": "string"}},
        "required": ["city"],
    },
    handler=get_weather,          # async def fn(args: dict, ctx: ToolContext) -> dict（同步函数也兼容）
    owner_private_only=False,     # True = 仅网页控制台或主人私聊可用
    deferred=False,               # True = 按需通过 tool_discover 展开，不占常规聊天上下文
    read_only=True,               # True = 只读无副作用，允许模型并行调用
    public_safe=False,            # True = 允许在公开评论区（public_square）暴露，默认 False
    allowed_tiers=None,           # 可选显式白名单，如 ("owner_private", "trusted_dm", "group_social")
)
```
`ctx`（`ToolContext`）常用只读属性：`ctx.stream_id`、`ctx.platform`、`ctx.chat_type`（`web`/`private`/`group`/`public_thread`）、`ctx.sender_uid`、`ctx.person_id`、`ctx.is_owner`、`ctx.trust_tier`、`ctx.trigger_type`。

> 安全限制：外部插件不允许覆盖内置或其它插件已占用的同名工具。

### 2. 注册受保护的 HTTP 接口：`api.register_route(...)`
```python
async def handle_ping(payload: dict, query: dict[str, str], method: str):
    return {"ok": True, "echo": payload, "q": query}

url = api.register_route("ping", handle_ping, methods=("GET", "POST"))
# 实际地址：/api/plugins/external/<plugin_id>/ext/ping
```
- 自动受控制台令牌（`X-SF-Token` / `sf_token` Cookie）与本机 Origin 校验保护；
- 卸载或重载插件时自动注销，无路由残留。

### 3. 声明原生 WebUI 交互面板：`api.register_panel(...)`
无需写前端 JS，直接在插件卡片上生成「面板」按钮与 PRTS 交互表单：
```python
api.register_panel(
    panel_id="main",
    title="我的工具面板",
    description="支持查看状态并触发自定义动作",
    summary_route="status",       # 可选：打开时自动 GET 该子路径展示状态
    action_route="run",           # 可选：提交表单时调用的子路径
    action_method="POST",         # GET | POST | PUT | DELETE
    action_label="立即执行",
    fields=[
        {"key": "keyword", "label": "关键词", "type": "text", "default": ""},
        {"key": "limit", "label": "条数", "type": "number", "default": 5},
        {"key": "dry_run", "label": "仅试运行", "type": "checkbox", "default": True},
        {"key": "mode", "label": "模式", "type": "select", "default": "fast", "options": ["fast", "deep"]},
    ],
)
```
字段类型支持：`text`、`number`、`textarea`、`checkbox`、`select`。

### 4. 注册托管定时任务：`api.schedule_interval(...)`
```python
async def poll_news():
    api.log("info", "执行定时检查")

api.schedule_interval("poll_news", interval_sec=300, callback=poll_news, run_immediately=False)
```
- 最小周期 5 秒；任务异常会自动记录到日志而不影响主脑；
- 插件卸载、禁用、重载或软件退出时自动 `cancel()` 清理。

### 5. 注册自定义平台通道：`api.register_channel(adapter)` + `api.emit_incoming_event(...)`
适合开发者在本地扩展新的聊天平台（如 Telegram / Discord / 飞书 / 自建 Webhook）：
```python
from app.channels.base import ChannelAdapter, ChannelCapabilities
from app.schemas import DeliveryReceipt

class DemoWebhookChannel(ChannelAdapter):
    platform_id = "demo_hook"        # 2~32位小写字母/数字/_/-，不能覆盖 web/qq/bilibili
    display_name = "示例 Webhook 通道"
    description = "通过自定义插件接入外部消息源"
    capabilities = ChannelCapabilities(supports_dm=True, supports_group=False, supports_proactive=False)

    def __init__(self, api):
        self.api = api
        self._running = False

    async def start(self) -> None:
        self._running = True

    async def stop(self) -> None:
        self._running = False

    def health(self) -> dict:
        return {"status": "running" if self._running else "stopped", "enabled": self._running}

    async def send_message(self, stream_id, text, reply_to_msg_id="", mention_uid="", *, meta=None) -> DeliveryReceipt:
        self.api.log("info", f"外发到 {stream_id}: {text}")
        return DeliveryReceipt(ok=True, message_id="demo_out_1")

async def setup(api):
    api.register_channel(DemoWebhookChannel(api))

    # 外部收到消息后，直接喂给主脑（支持 dict 或 UnifiedMessageEvent）：
    async def on_inbound(payload):
        await api.emit_incoming_event({
            "stream_id": f"demo_hook:private:{payload.get('uid', 'u1')}",
            "platform": "demo_hook",
            "chat_type": "private",
            "chat_name": "外部测试会话",
            "sender_uid": str(payload.get("uid", "u1")),
            "sender_name": str(payload.get("name", "访客")),
            "content_text": str(payload.get("text", "")),
        })
        return {"ok": True}

    api.register_route("inbound", on_inbound, methods=("POST",))
```
注册后该通道会自动出现在「**03 通道与扩展 → 多平台总览**」，并自动接入主脑出站路由；插件卸载/重载时会自动调用 `stop()` 并注销。

### 6. 其他常用内置能力
- `api.get_config()` / `api.save_config(dict)`：原子读写本插件专属配置 `user_data/data/plugins/<id>/config.json`
- `api.on_message(callback)`：订阅全平台入站消息（只读观察钩子，不阻塞聊天）
- `await api.llm_chat(messages, role="planner", temperature=..., max_tokens=...)`：复用系统已配置模型，无需插件保存明文 Key
- `api.http_client(timeout=15.0)`：创建 `httpx.AsyncClient(trust_env=False)`
- `await api.list_streams()`：只读列出当前会话窗口
- `await api.send_message(stream_id, text, reply_to_msg_id="")`：经统一风控护栏向指定窗口发消息
- `api.log(level, message)`：写入控制台日志（分类 `ext:<plugin_id>`）

---

## 三、安装第三方 Python 依赖（不污染底座、升级不丢失）

如果插件用到了随包便携 Python 未预装的纯 Python 库，推荐安装到 **`user_data/plugins/_libs/`**（系统启动与扫描插件时会自动把 `_libs/` 及包插件的 `<plugin_id>/lib/` 加入 `sys.path`）：

```powershell
# 在软件根目录执行（以安装 feedparser 为例）：
.\runtime\python\python.exe -m pip install --target .\user_data\plugins\_libs feedparser
```

安装完成后回到控制台点击插件的 **「重载」** 即可。

---

## 四、直接修改源码与热更新注意事项

- 当前生效的完整后端与前端代码均明文存放在 `versions/v<版本号>/app/` 与 `versions/v<版本号>/web/`，可直接用编辑器修改后点「桌面版 → 重启后端」（改前端只需刷新或重开窗口）。
- 若你把扩展逻辑写成 `user_data/plugins/` 插件或 MCP/SKILL，未来升级新版热更新包时**完全不受影响**；若直接改了 `versions/v<版本号>/` 内的主程序代码，升级到新槽位时需自行把改动同步过去（旧槽位目录仍会保留，方便对比迁移）。
