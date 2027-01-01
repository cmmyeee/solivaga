# Solivaga / SoulFlow 本地扩展与插件开发指南（SDK v2.1）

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

`manifest.json` 字段：`id` / `name` / `version` / `author` / `description` / `default_enabled`，以及可选的 `dependencies`（纯 PyPI 需求串列表，如 `["feedparser>=6", "httpx"]`）与 `requires_sdk`（如 `">=2.1"`、`">=2.1,<3"`）。`requires_sdk` 不满足时插件拒绝加载（状态 `error`）。

> 注意：`plugin_id` 仅允许字母、数字、`_`、`-`，不能与内置模块名冲突（`qq`、`web`、`bilibili`、`memory`、`vision`、`surf`、`memes`、`memewiki`、`autonomy`、`external`）。以下划线 `_` 或 `.` 开头的文件/目录会被自动忽略。

### 导入 ZIP 插件（安装即信任）

控制台外部插件区有 **「📦 导入 ZIP 插件」**：ZIP 只接受 `<plugin_id>/manifest.json + plugin.py` 的包结构，或单个根级 `.py` 文件（ID 取文件名 stem）。导入接口是 `POST /api/plugins/external/install_zip`，JSON 字段为 `filename`、`content_base64`（可选显式 `overwrite`）。HTTP 请求上限 14 MiB、解码后 ZIP 上限 10 MiB；安装器限制 200 个成员、单文件 10 MiB、总解压 30 MiB、压缩比 200，并拒绝路径穿越、绝对路径、反斜杠、空文件、符号链接、Windows 保留设备名、重名/大小写冲突以及白名单外扩展名（`.svg`、`.exe`、`.dll`、`.ps1`、`.bat` 等均拒绝）。

- **安装后永远保持 disabled 且不 import、不调用 setup**；之后在控制台手动启用时才会执行插件代码。
- 插件是任意 Python 代码，启用后会以 SoulFlow 进程权限读写本机；这不是沙箱，也不做签名或静态安全保证。
- 同名覆盖必须显式 `overwrite=true`；覆盖前会卸载旧插件，失败时回滚旧文件与旧状态。
- 默认内置样板 `plugins/netease_music/`（网易云，默认只发链接）与 `plugins/media_link_share/`（多平台链接元数据/视频分享）在首次启动时复制到 `user_data/plugins/`，已存在的用户目录完全不覆盖。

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
    short_label="查天气",         # tool_discover 里的短标签，最长 12 字
    timeout_sec=25.0,             # 0.25~120 秒；NaN/非法回退 25，超界夹取
    autonomy_core=False,          # True = autonomy:self 时直接下发完整 schema
    autonomy_deferred=False,      # True = 自主窗口里按需展开
    context_filter=None,          # 可选 callable(ToolContext)->bool；非 callable 会让加载失败
)
```
`ctx`（`ToolContext`）常用只读属性：`ctx.stream_id`、`ctx.platform`、`ctx.chat_type`（`web`/`private`/`group`/`public_thread`）、`ctx.sender_uid`、`ctx.person_id`、`ctx.is_owner`、`ctx.trust_tier`、`ctx.trigger_type`。

> `ctx.in_chat_turn` 由系统维护，插件不能自己传 `in_turn`。在工具 handler 内调用 `api.send_media` 时，只有当前聊天回合会自动按 follow-up 记账；路由、定时任务、后台协程一律按回合外处理。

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
- `api.validate_public_url(url, *, resolve_dns=True) -> (ok, reason)`：先走运行时防火墙与安全 URL 规则；`resolve_dns=True` 还会要求所有解析地址都是公网 IP（发请求前必须用），`False` 只做无 DNS 的语法/主机检查（展示链接、保存配置时用）
- `await api.fetch_public_url(url, *, method="GET", headers=None, params=None, data=None, timeout=10.0, max_bytes=4*1024*1024, max_redirects=3, validate=None, stop_if=None, allowed_content_types=None, allow_missing_content_type=False, tolerate_too_large=False, client_factory=None)`：受控公网 HTTP 抓取。底层始终 `follow_redirects=False`，由 SDK 逐跳重定向并每跳重新校验（仅 GET 允许跟转）；默认校验走 `api.validate_public_url`，可用 `validate` 叠加更严格的主机白名单（内部仍应调用 `api.validate_public_url`）。响应流式读取并受 `max_bytes` 硬上限约束，可按 `audio/*` / `application/json` 等通配模式过滤 `Content-Type`。返回 `{ok, status, headers, body, url, error}`；典型错误码：`too_many_redirects`、`redirect_without_location`、`redirect_not_allowed`、`response_too_large`、`bad_content_type`、`timeout`、`http_error`、`http_<状态码>`。`http_client()` 仍是原始 httpx 逃生口（不自动提供 SSRF 防护，建议新插件优先用 `fetch_public_url`）
- `await api.list_streams()`：只读列出当前会话窗口
- `await api.send_message(stream_id, text, reply_to_msg_id="")`：经统一风控护栏向指定窗口发消息
- `await api.send_media(stream_id, media_bytes, kind="image|voice|video|file", filename="", mime="", reply_to_msg_id="", summary="")`：经当前 QQ 引擎能力矩阵发送富媒体；不支持的类型会在协议请求前返回失败，不会静默降级。
- `await api.save_image_to_cache(raw_bytes, mime, stream_id=..., platform="", chat_type="", msg_id="", summary="") -> str`：Pillow 校验后写入运行时的图像缓存，按 `stream_id` 隔离；限 8 MiB/4000 万像素，拒绝 SVG/HTML，失败返回空串。
- `api.on_enrich_message(callback)`：在 HeartFlow 入站前运行，用于把链接解析成短短文本；回调收到只读快照（无 `sender_uid`、Cookie、Token、`raw_meta`），每插件最多 2 个钩子，每个 3 秒/整条 4.5 秒预算，最多 8 钩子/3 条 180 字预览、追加总量 500 字；注入或边界标签整条丢弃。预览会持久化进消息文本（含 `[入站预览]`），路由/定时等非聊天消息不会触发自动抓取。
- `api.on_message(callback)` 仍是 HeartFlow 之后的只读观察钩子，与入站预解析不同。
- `api.log(level, message)`：写入控制台日志（分类 `ext:<plugin_id>`）

### 7. QQ 富媒体引擎矩阵（`api.send_media`）

| kind | Napuketto | external 自备 OneBot |
|---|---|---|
| image | 允许（`base64://`，普通图片不带表情标记） | 仅 image |
| voice | 允许（record；协议端转 SILK） | 拒绝 |
| video | 允许（依赖运行时 ffmpeg 生成缩略图） | 拒绝 |
| file | 仅 `upload_group_file` / `upload_private_file`；源文件必须在 Napuketto `localMediaRoots` 内 | 拒绝 |

上限：image 10 MiB、voice 5 MiB、video 20 MiB、file 25 MiB；同时校验魔数、扩展名与可执行文件特征。系统只把 `_media_outbound` 暂存目录写入 Napuketto TOML 的 `localMediaRoots`，不会把用户目录整体暴露给协议端。

### 8. 样板插件与自托管解析器合同

- `netease_music`：默认 `default_share_mode="link"`，`auto` 只采用这个配置；只有用户明确选 `voice` 或 `file` 才尝试下载音频，并且只接受白名单主机、16 KiB~5 MiB（voice）/25 MiB（file）与真实音频魔数。Cookie 仅 HTTPS 发往 `*.music.163.com`，不发 CDN、不写日志/返回值；不绕过 VIP/付费/地区/DRM。
- `media_link_share`：入站只抓公开元数据并最多缓存 10 分钟，不下载视频或封面。`inspect_web_link` 只读；`share_video_card` 只有验证过 `ftyp` 的 MP4 才发送，否则返回 `summary_fallback`；`send_cover` 默认 False。
- 可选 `parser_api_base` 是**用户显式配置的自有服务**：`GET {base}/parse?url=<encoded>`，2 秒/64KiB 上限，响应 JSON `{title, author, description, cover_url, videos:[{url,mime}]}`；插件只取字符串与 URL，不执行 HTML/JS。留空不调用；只有显式配置时才允许本机/局域网地址，公网默认仍须过安全 URL 校验。

---

## 三、安装第三方 Python 依赖（不污染底座、升级不丢失）

### 方式 A：在 manifest 声明，启用时自动安装（推荐）

```json
{
  "id": "my_plugin",
  "dependencies": ["feedparser>=6", "httpx>=0.28,<1"],
  "requires_sdk": ">=2.1"
}
```

- 启用/重载插件时，若依赖尚未安装，管理器会调用当前 Python 的 pip，以 `--target` 装进 `<plugin_id>/lib/`（该目录在加载插件前自动加入 `sys.path`），不会改动底座或便携 runtime 的 site-packages。
- 只接受纯 PyPI 需求串：`name`、`name[extras]` 加 `== != <= >= < >` 版本约束。**URL、VCS/本地路径、`-r`/`--index-url` 等 pip 选项、环境标记 `;`、`@` 直接引用一律拒绝**（记录 `deps_error=invalid_dependency_spec`，不会触发 pip）。
- 依赖检查按发行版名（`importlib.metadata`）进行：已安装且版本满足约束则跳过，否则安装缺失项。
- 安装失败或安装后仍缺失不会中断加载流程：原因记录在插件记录的 `deps_error` / `missing_dependencies`（`GET /api/plugins/external` 列表可见），插件自身的 `ImportError` 仍按原样报错。
- 想彻底关闭自动安装：设置环境变量 `SOULFLOW_PLUGINS_AUTO_INSTALL=0`（插件管理器的 `auto_install_deps` 也可由宿主置为 `False`）。
- 首次安装需要能访问 PyPI（或你自己的 pip 源）。

### 方式 B：手动安装到共享目录

如果插件用到了随包便携 Python 未预装的纯 Python 库，也可以手动安装到 **`user_data/plugins/_libs/`**（系统启动与扫描插件时会自动把 `_libs/` 及包插件的 `<plugin_id>/lib/` 加入 `sys.path`）：

```powershell
# 在软件根目录执行（以安装 feedparser 为例）：
.\runtime\python\python.exe -m pip install --target .\user_data\plugins\_libs feedparser
```

安装完成后回到控制台点击插件的 **「重载」** 即可。

---

## 四、直接修改源码与热更新注意事项

- 当前生效的完整后端与前端代码均明文存放在 `versions/v<版本号>/app/` 与 `versions/v<版本号>/web/`，可直接用编辑器修改后点「桌面版 → 重启后端」（改前端只需刷新或重开窗口）。
- 若你把扩展逻辑写成 `user_data/plugins/` 插件或 MCP/SKILL，未来升级新版热更新包时**完全不受影响**；若直接改了 `versions/v<版本号>/` 内的主程序代码，升级到新槽位时需自行把改动同步过去（旧槽位目录仍会保留，方便对比迁移）。
