# Solivaga 多平台与可进化生命体架构设计方案（v1.0 草案）

> **状态**：架构设计评审稿 v1.1（尚未修改任何业务代码；已修正“过度隔离导致对同一人性格分裂”与“低智商自进化写坏 SELF/Skill”两大核心隐患）  
> **适用仓库**：**Solivaga**（内部兼容 `SOULFLOW_*` 与 `SOLIVAGA_*` 环境变量）  
> **一期落地平台**：**QQ（现有 Anchor/OneBot）+ 微信（原生 iLink 扫码私聊）+ B站（评论互动 `@/回复` + 私信）**  
> **二期/三期预留**：软技能自生长（`SKILL.md`）+ MCP Client + 本机 CLI Agent 异步任务派发（`dsh` 等）+ X / 企微 / 外部 WS 协议（Satori / `maim_message` 风格）

---

## 1. 设计目标与四大铁律

把 SoulFlow 演进为跨平台数字生命 **Solivaga**，核心矛盾不是“怎么把多几个 SDK 接进来”，而是**如何在接入多个完全不同性质的平台后，既保持“她是同一个活生生的自我”，又不出现串味、泄密、记忆爆炸、智商下降或账号风控**。

本设计强制遵守以下四条硬边界（**代码层写死，不依赖模型提示词自觉**）：

1. **一核唯一，关系随人走、秘密按场合收口**：全局只有一份 `persona.md`（底色性格）与 `SELF.md`（慢变核心自我）。把记忆严格拆成 **「关系底色层（跨平台共享）」** 与 **「具体事件隐私层（按场合隔离）」**——哪怕在公开评论区撞见熟人/主人，她依然认得出来、保持一贯的熟人语气温情，绝不失忆变脸；跨平台（QQ私聊 / 微信私聊 / B站私信）对**同一个人**的 1 对 1 记忆则无缝贯通。
2. **四档信任域 + 单向记忆滤膜**：隔离的目标是**“私密事件细节不跨界泄密”**，而不是把人格割裂成陌生人。公开广场（B站评论 / 未来 X）在 SQL 检索层零隐私事件读取，免疫 Prompt Injection；但她在广场看到的新鲜见闻可脱敏单向回流进 `day_stream`。
3. **自进化走“提案审阅制”，禁止模型裸写自己大脑**：任何对 `SELF.md` 或 `SKILL.md` 的改动都必须满足多日多证据门槛、经过最强模型对抗式 Critic 挑刺，且**默认只进入待审提案箱（PR 模式），经主人一键批准才生效**，从根源杜绝模型智商波动或过度归纳把自己“写傻 / 写油腻”。
4. **平滑兼容零迁移**：完整保留 `user_data/brain.sqlite`、记忆文件与 `SOULFLOW_*` / `SOLIVAGA_*` 环境变量平滑兼容。

---

## 2. 总体分层架构

```mermaid
flowchart TD
    subgraph Channels["一、通道接入层 app/channels/"]
        C_WEB["WebChannel (控制台直聊)"]
        C_QQ["QQOneBotChannel (Anchor / OneBot v11)"]
        C_WX["WeixinILinkChannel (原生 iLink 扫码私聊)"]
        C_BILI["BilibiliChannel (评论@/回复 + 私信)"]
        C_EXT["ExternalWSChannel (二期: Satori / 外部适配器)"]
    end

    subgraph Gate["二、统一事件网关 & 信任域路由器"]
        NORM["UnifiedMessageEvent + TrustTier 判定"]
        GUARD["通道白名单 / 冷却限流 / 防循环 / 审阅队列"]
    end

    subgraph Brain["三、单一核心主脑 (HeartFlow + Planner)"]
        SELF["核心自我: persona.md + SELF.md"]
        MASK["薄面具: ChannelModeProfile"]
        HOT["HotSession (仅私聊/群聊开启; 公开评论区关闭)"]
        MEM["Memory V2 + scopes.py 四域硬过滤"]
        TOOLS["ToolRegistry (按 TrustTier + deferred 过滤)"]
    end

    subgraph Growth["四、成长与手脚扩展 (二期 / 三期预留)"]
        SKILLS["阶段二: skills/*/SKILL.md 程序性软技能 + MCP Client"]
        PC["阶段三: dispatch_pc_task (仅 owner_private 可见 -> dsh / CLI Agent)"]
    end

    C_WEB --> NORM
    C_QQ --> NORM
    C_WX --> NORM
    C_BILI --> NORM
    C_EXT -.-> NORM

    NORM --> GUARD --> Brain
    SELF --> Brain
    MASK --> Brain
    HOT <--> Brain
    MEM <--> Brain
    TOOLS <--> Brain
    SKILLS -.-> TOOLS
    PC -.-> TOOLS
    Brain -->|"出站渲染 + 通道能力适配"| Channels
```

---

## 3. 四档信任域（TrustTier）与记忆/工具硬隔离矩阵

现有 `app/memory/scopes.py` 已具备三域 SQL 隔离，一期将其升级为平台无关的 **四档 `TrustTier`**，替换目前散落在 25 个非适配器文件中的 `"qq"` / `"web"` / `qq:private:` 硬编码。

### 3.1 `stream_id` 统一命名规范

格式固定为 `<platform>:<chat_type>:<target_id>`（兼容旧 `web:main` 与 `autonomy:self`）：

| 平台 | 会话类型 | `stream_id` 示例 | `chat_type` | 默认 `TrustTier` |
| --- | --- | --- | --- | --- |
| Web 控制台 | 主人直聊 | `web:main` | `web` | `owner_private` |
| QQ | 群聊 | `qq:group:<gid>` | `group` | `group_social` |
| QQ | 私聊（主人 / 好友） | `qq:private:<uid>` | `private` | 主人→`owner_private`，白名单好友→`trusted_dm` |
| 微信 (iLink) | 1对1 私聊 | `weixin:private:<ilink_user_id>` | `private` | 扫码绑定主人→`owner_private`，授权好友→`trusted_dm` |
| B站 | 公开评论线索 | `bilibili:comment:<oid>:<root_rpid>` | `public_thread` | `public_square` |
| B站 | 私信 | `bilibili:private:<mid>` | `private` | 白名单/主人→`trusted_dm` / `owner_private` |
| 未来 X | 公开推文线索 | `x:thread:<root_tweet_id>` | `public_thread` | `public_square` |

### 3.2 双轨记忆模型：关系底色随“人”走，隐私事件按“场合”收口

> **核心修正（解决“记忆过度隔离导致对待同一个人性格大变”）**：  
> 真人不会因为从微信私聊切到 B 站评论区就对死党装不认识——真正隔离的不是“认不认得你、跟你熟不熟”，而是“不能在公开场合抖出私聊秘密细节”。

因此把人物与记忆信息拆成两层独立管道：
* **轨 A：关系底色层（Relational Stance — 绑定 `person_id`，跨平台只读共享）**
  * 包含：公开称呼/常用外号、关系定位（主人 / 熟人 / 损友 / 普通群友）、熟悉度与语气尺度（如“直接熟人互怼，不用客套”），**不包含任何私密聊天事件细节**。
  * **效果**：
    * 只要同一个人的 QQ、微信、B站账号关联到了同一个 `person_id`：
      * **1 对 1 私聊跨平台全贯通**：`private:<person_id>` 绑定的是“人”而非“平台”，你在 QQ 私聊刚说完的事，切到微信私聊她依然记得、口吻一模一样；
      * **公开群聊 / B 站评论撞见熟人不变脸**：在 B 站评论区看到已绑定熟人/主人时，只注入「轨 A 关系底色」（认得出你是熟人、保持一致的性格与熟稔语气），**绝不突然切回冷漠路人腔**；
      * **陌生路人不建档**：未绑定的公开区路人不写入 `person_store`，避免熟人库被几百个一次性路人冲垮。
* **轨 B：事件与事实记忆层（Episodic & Secret Facts — 按四档信任域硬隔离）**
  * 控制“具体聊过什么私事 / 群聊黑历史 / 主人本地信息”能不能被 SQL 查出来。

### 3.3 四档信任域权限与行为矩阵

| 维度 | `owner_private`（主人 QQ/微信私聊/Web） | `trusted_dm`（白名单熟人 QQ/微信/B站私信） | `group_social`（QQ群/未来企微群） | `public_square`（B站评论/未来X） |
| --- | --- | --- | --- | --- |
| **轨 A：关系底色** | 完整主人关系（跨平台无缝统一） | 完整熟人关系（QQ/微信/B站私信统一） | 群内熟人关系（不因切群而失忆） | **已绑定熟人/主人可识别并保持一贯态度**；陌生路人跳过 |
| **轨 B：事件记忆读取** | `global` + `owner_only` + 自己 `private:<pid>` + 公开群 | `global` + 该人跨平台 `private:<pid>` + 共同公开群 | `global` + 本群 `stream:<sid>` + (非严格模式下的其他群) | **硬锁死仅 `global`（零私聊秘密、零群聊黑历史、零 `owner_only`）** |
| **人物档案 `person_store` 写入** | 全量更新 | 更新该联系人 | 更新本群群友 | **只读不写**（路人不建档、不污染熟人档案） |
| **长期 `HotSession` (50k)** | 开启（同主人跨端可按需承接摘要） | 开启 | 开启 | **关闭**（无状态单线索拉取父子楼层，省 Token 防串味） |
| **面具调整幅度** | 零伪装，完整自我 | 自然熟人私聊，不加额外限制 | 自主静默/短气泡，保留底色 | **仅收口“篇幅与不泄私事”**，绝不强改成客服腔 |
| **可用工具范围** | 全部工具（含记忆编辑、未来电脑任务） | 日常工具（搜索/B站/表情包/只读记忆） | 群安全工具（只读搜索/表情包/B站浏览） | **仅只读核查工具**（`web_search`/`bili_open`），无写记忆、无敏感工具 |
| **可选模型路由** | 主脑旗舰模型 | 主脑旗舰模型 | 主脑旗舰模型 | 默认同主脑或同系列高质量模型（避免用太弱模型拉低语感） |

### 3.4 `scopes.py` 关键修正点

* **修复 `GROUP_STREAM_PREFIX`**：将当前的 `"stream:qq:group:"` 改为平台无关的 `"stream:%:group:%"`（SQL `LIKE`），这样未来接入任何平台的群聊都能复用同一套规则，且永远不会误匹配 `web:main` 或 `*:private:*`。
* **新增 `scope_is_public_thread(scope)`**：识别 `public_thread` / `:comment:` / `:thread:`，在 `visibility_clause()` 首行短路返回 `visibility = 'global'`，在 `day_stream.py` / `reflection.py` / `self_model.py` / `style_guide.py` 全部改为调用 `scopes.py` 语义函数，彻底消灭 25 个文件里的字符串硬编码判断。

---

## 4. 核心通道抽象层：`app/channels/`

借鉴 **AstrBot 的 `Platform` + `PlatformMetadata` + `config_metadata`**（最适合 Python `asyncio` 与动态 WebUI）与 **MaiBot `maim_message`**（进程外解耦思路），新建 `app/channels/` 包：

```text
app/channels/
├── __init__.py
├── base.py            # ChannelAdapter(ABC), ChannelCapabilities, ChannelModeProfile, ChannelStatus
├── manager.py         # ChannelManager: 生命周期、健康状态、入站队列、出站分发、WebUI schema 聚合
├── web.py             # WebChannelAdapter (封装现有 WebChatAdapter)
├── qq.py              # QQOneBotChannelAdapter (零破坏包装现有 QQOneBotAdapter + AnchorService)
├── weixin_ilink.py    # WeixinILinkChannelAdapter (原生 Python iLink Bot 客户端)
├── bilibili.py        # BilibiliChannelAdapter (评论 @/回复 + B站私信轮询与发送)
└── external_ws.py     # (一期预留接口/二期实现) 外部通道 WS 协议网关
```

### 4.1 关键接口定义（草案）

```python
@dataclass(frozen=True)
class ChannelCapabilities:
    supports_dm: bool = True
    supports_group: bool = False
    supports_public_thread: bool = False
    supports_proactive: bool = False       # 是否允许主动发起消息
    supports_multi_bubble: bool = True     # 是否适合拆多条气泡发送
    supports_quote_reply: bool = False     # 是否支持原生引用回复
    supports_image_in: bool = False
    supports_image_out: bool = False
    supports_voice_in: bool = False
    supports_meme: bool = False
    supports_typing: bool = False          # 是否支持"正在输入..."状态
    supports_qr_login: bool = False        # WebUI 是否渲染扫码绑定面板
    requires_context_token: bool = False   # 如微信 iLink 需回传最近入站 context_token
    default_hot_session: bool = True       # public_thread 通道设为 False
    max_reply_chars: int = 800             # 平台单条文本建议上限（如 B 站评论 <= 300 字）


@dataclass
class ChannelModeProfile:
    """挂在频道上的极薄行为面具（增量提示词 <= 120 字，不污染静态 persona 前缀）。"""
    tier_default: str                      # owner_private | trusted_dm | group_social | public_square
    style_hint: str = ""                   # 例如："你在B站评论区公开回复路人，简短有梗、不带熟人群内部黑话"
    model_role_override: str = ""          # 可选：为高频公开平台指定更省钱的 planner 路由
    review_before_send: bool = False       # 是否先进入 WebUI 审阅草稿队列，确认后再外发


class ChannelAdapter(abc.ABC):
    platform_id: str                       # "web" | "qq" | "weixin" | "bilibili"
    display_name: str
    capabilities: ChannelCapabilities

    async def start(self) -> None: ...
    async def stop(self) -> None: ...
    async def health(self) -> dict[str, Any]: ...  # status, online, account_masked, last_error, stats
    async def send_text(self, target: SendTarget, text: str, *, reply_to: str = "") -> SendResult: ...
    async def send_media(self, target: SendTarget, media_path: str, *, kind: str = "image") -> SendResult: ...
    async def send_typing(self, target: SendTarget, active: bool = True) -> None: ...
    def config_schema(self) -> list[dict[str, Any]]: ...  # 驱动 WebUI 动态渲染配置表单
```

### 4.2 解耦现有 `HeartFlowEngine` 与 `Runtime`

* `app/schemas.py`：`UnifiedMessageEvent.platform` 从 `Literal["qq", "web"]` 放宽为 `str`；`ChatType` 扩展为 `Literal["group", "private", "web", "public_thread"]`；`UnifiedMessageEvent` 增加可选字段 `trust_tier: str = ""`、`thread_context: dict[str, Any]`（供 B 站评论传入视频标题 + 父楼层内容，无需另查库）。
* `app/runtime.py`：移除硬编码的 `send_handlers={"qq": ..., "web": ...}` 与 `meme_handlers`，改为全部委托给 `self.channels: ChannelManager`。
* `app/plugins/registry.py`：`ToolSpec` 增加 `allowed_tiers: tuple[str, ...] = ("owner_private", "trusted_dm", "group_social")`（默认不包含 `public_square`！只有显式声明 `public_safe=True` 的只读核查工具才能进入公开评论区）。

---

## 5. 一期三大平台详细技术方案

### 5.1 QQ 通道（`QQOneBotChannelAdapter`）— 零破坏平滑包装

* **策略**：**完全保留**现有 `app/adapters/qq_onebot/client.py` + `app/adapters/anchor.py` + `app/adapters/qq_attach.py` 的全部实战积累（包括免重启扫码快登 `quickLoginWithUin`、表情包发送、合并转发预取、长截图 OCR）。
* **改造内容**：仅在外层套一层 `QQOneBotChannelAdapter` 实现 `ChannelAdapter` 接口，把 `qq_tools.py` 声明为 `context_filter=lambda ctx: ctx.platform == "qq"`，原有 `qq:group:*` / `qq:private:*` 的 `stream_id` 和历史 SQLite 记录 **100% 原样继承**。

---

### 5.2 微信通道（`WeixinILinkChannelAdapter`）— 原生 Python iLink 扫码接入

> **重要事实透明说明（基于 2026-12-25 源码核验 `NewFuture/openclaw-weixin` v3.3.4，MIT 协议，Author: Tencent）**：
> * 腾讯 iLink Bot API（`https://ilinkai.weixin.qq.com`）采用 **纯 HTTP JSON 长轮询 + 手机微信扫码授权**，**无需注入微信客户端、无需安装 Node.js、无需依赖 OpenClaw**，直接用 Solivaga 现有的 `httpx` + `qrcode` + `cryptography` 即可原生写成 Python 通道，**无第三方 Hook 封号风险**。
> * **能力边界**：截至目前，iLink Bot 官方协议仅开放 **1对1 个人私聊（`direct`）**，**不支持拉进个人微信群**。它最适合的定位是：**你随时在微信里私聊 Solivaga（日常对话 + 未来远程发电脑任务）以及少量授权好友私聊**；多人水群主战场继续由 QQ 承担。若后续确需微信群聊，二期可增配**企业微信智能机器人通道**（官方合规支持企微群与个人微信互通）。

#### 协议流转设计（原生 Python 实现）

1. **WebUI 扫码绑定流程**：
   * 用户在 Solivaga WebUI「通道与插件 → 微信」点击「生成绑定二维码」；
   * 后端 `POST https://ilinkai.weixin.qq.com/ilink/bot/get_bot_qrcode?bot_type=3` 获取 `qrcode` 与 `qrcode_img_content`，复用 `bilibili_auth.py` 同款 PNG/SVG 二维码渲染直接展现在 WebUI；
   * 后台长轮询 `get_qrcode_status`（处理 `wait` / `scaned` / `scaned_but_redirect` IDC 跳转 / `confirmed` / `expired`）；
   * 扫码确认后拿到 `bot_token`、`ilink_bot_id`、`ilink_user_id`（扫码绑定者，自动标记为默认 `owner`）与动态 `baseurl`，加密/脱敏持久化到本地 `user_data/data/weixin_account.json`（绝不写进日志或代码仓库）。
2. **入站消息长轮询（`Monitor` 协程）**：
   * 持续调用 `POST <baseurl>/ilink/bot/getUpdates`（超时 35s，携带本地持久化的 `get_updates_buf` 游标与 `Authorization: Bearer <bot_token>`、`AuthorizationType: ilink_bot_token`、`iLink-App-Id` 头）；
   * 收到 `msgs` 后：
     * 按 `message_id` 去重；
     * **持久化 `context_token`**：按 `(ilink_bot_id, from_user_id)` 存入内存 + SQLite/JSON（iLink 协议要求出站回复必须原样回传最近收到的 `context_token`）；
     * 解析 `item_list`：
       * `TEXT (1)` + `ref_msg`（引用回复上下文）；
       * `IMAGE (2)`：按 `aeskey` / `CDNMedia` 下载并 AES-128-ECB 解密入本地 `ImageCache`，自动无缝接入现有视觉理解与长截图 OCR 管道！
       * `VOICE (3)`：优先读取腾讯服务端自带的语音转文字 `voice_item.text`（零额外 ASR 成本！）；
       * `FILE (4)` / `VIDEO (5)`：先做元信息摘要提示（文件名/大小/时长），按需下载；
     * 规范化为 `UnifiedMessageEvent(platform="weixin", chat_type="private", stream_id=f"weixin:private:{from_user_id}", is_owner=...)` 投递进 `HeartFlowEngine`。
   * 断线与会话失效（如 `errcode == -14`）：指数退避并在 WebUI 通道卡片标红提示重新扫码，不影响 QQ 与主脑运行。
3. **出站发送与正在输入态**：
   * 思考前可选调 `getConfig` 缓存 `typing_ticket`，调 `sendTyping(status=1)` 在微信顶部显示「对方正在输入…」；
   * 出站 `POST <baseurl>/ilink/bot/sendMessage` 回传 `context_token`；图片/文件走 `getUploadUrl` + AES-128-ECB 加密上传 CDN 再发消息。
   * **主动消息约束**：因为 iLink 强依赖 `context_token` 且偏私聊助手形态，默认关闭 `proactive` 随机冒泡，仅在有活跃 `context_token` 且主人明确开启（如定时提醒/电脑任务完成回执）时才主动推送。
4. **安全配对与白名单**：
   * 扫码确认时的 `ilink_user_id` 自动进入 `owner`；其他任何陌生微信号发来消息默认进入 **待批准配对队列（Pending Pairing）**，不消耗 LLM Token、不自动回复，需你在 WebUI 点「批准为好友」才放行（借鉴 OpenClaw Pairing 模型）。

---

### 5.3 B站通道（`BilibiliChannelAdapter`）— 复用现有登录态 + 防风控优先

Solivaga 已具备 [bilibili_auth.py](file:///D:/art/soulflow/app/plugins/bilibili_auth.py)（扫码登录 + `SESSDATA` / `bili_jct` / `DedeUserID` 持久化）与 [bilibili_tools.py](file:///D:/art/soulflow/app/plugins/bilibili_tools.py)（WBI 签名、看视频、读评论）。本次将其升级为**双向互动通道**，拆成两个可独立开关的子模式：

#### 子模式 A：公开评论互动（`bilibili:comment:<oid>:<root_rpid>`）— `public_square` 档位
* **入站监听**：低频轮询（默认 60~120 秒带随机抖动，避免触发 B 站 `-352`/`-412` 风控）：
  * `GET https://api.bilibili.com/x/msgfeed/at`（别人 `@我` 的评论）
  * `GET https://api.bilibili.com/x/msgfeed/reply`（别人回复我评论的通知）
  * 本地记录高水位游标（`last_at_ts` / `last_reply_ts`）和已处理 `rpid` 集合（写 SQLite），重启绝不重复回复旧评论。
* **线索上下文组装（不开 `HotSession`）**：
  * 每条新提醒自动组装轻量 `thread_context`：所在视频/动态标题与简介 + 根评论内容 + 触发回复的这条评论；
  * 走 `public_square` 信任域：**SQL 零隐私召回**、仅暴露只读工具、强制短平快公开口吻（<= 240 字，纯单气泡）。
* **出站发送与防风控四道锁**：
  1. **审阅草稿模式（`review_before_send=True`，强烈建议默认开启！）**：模型思考出的评论先写入 WebUI「待发审阅箱」，你确认无误点一键发送后再调 `POST https://api.bilibili.com/x/v2/reply/add`（需 `csrf=bili_jct`）。跑稳并摸清 B 站风控节奏后，再按需对“特定视频/特定 UP 主/互关好友”放开全自动回复。
  2. **单楼层熔断**：同一个 `<oid>:<root_rpid>` 最多自动回复 **2 轮**，防止在评论区和人类杠精或其他 AI 机器人无限互刷触发封禁。
  3. **硬速率限制**：默认每小时最多发出 `6` 条、每日最多 `30` 条、每条回复前随机延迟 `15~45` 秒。
  4. **单向经历回流**：评论互动本身不污染 `SELF.md` 和熟人库；若她觉得某个视频或评论话题特别有意思，只提炼一句脱敏见闻流回 `day_stream`。

#### 子模式 B：B站私信（`bilibili:private:<mid>`）— `trusted_dm` 档位（可选开启）
* **入站监听**：轮询 `https://api.vc.bilibili.com/session_svr/v1/session_svr/get_sessions` 与 `fetch_session_msgs`（60 秒级抖动轮询）。
* **出站发送**：`POST https://api.vc.bilibili.com/web_im/v1/web_im/send_msg`（带 `csrf=bili_jct` + `dev_id`）。
* **安全边界**：默认仅响应**白名单 UID 或互关好友**（B 站对未互关陌生人有严格条数和风控限制，防止账号私信功能被封）。

> **保留原有主动浏览能力**：现有的自主冲浪工具（`bili_trending` / `bili_search` / `bili_open`）完全保留并共享同一份 `BilibiliAuthManager` 登录态。

---

## 6. 跨平台同人识别 & WebUI 同步设计

### 6.1 跨平台同一联系人合并
* 好消息：现有 `brain.sqlite` 的 `person_identities(platform, platform_user_id -> person_id)` 表**天生支持跨平台多对一**！
* **策略**：**绝不做模糊昵称自动合并**（两个平台都叫“小明”极易认错人导致串味），而是：
  1. 新平台联系人首次入站自动创建独立 `person_id`（`public_square` 路人不建档）；
  2. 在 WebUI「记忆与自我 → 人物档案」提供**「关联其他平台账号 / 合并档案」**手动操作（例如把你在 QQ、微信、B 站的三个账号绑定到同一个主人 `person_id`）；
  3. 即使绑定为同一个人，**记忆可见度仍然受当前通道的 `TrustTier` 约束**（比如你在 B 站公开评论区 `@` 她，她依然不会把 QQ 私聊的内容抖出来）。

### 6.2 WebUI「通道与插件」面板升级
* 顶部按通道卡片并排展示：`Web 控制台`、`QQ (Anchor)`、`微信 (iLink)`、`B站互动`；
* 每个卡片自带：**实时状态灯（在线/扫码中/离线/报错）**、**一键启停**、**白名单与配对审批**、**信任域/面具提示词**、**独立模型覆写下拉框**；
* 微信与 B 站卡片内嵌统一二维码弹窗；
* 新增轻量**「外发审阅队列」**面板（B 站评论 `review_before_send` 产生的草稿可一键“发送 / 编辑后发送 / 丢弃”）；
* 左侧“会话窗口”筛选标签从写死的 `全部 / 群聊 / 私聊 / Web` 升级为按平台动态生成（`全部 / QQ / 微信 / B站 / Web`）。

---

## 7. 二期与三期预留（确保架构一步到位不返工）

### 7.1 阶段二：防“写傻/自毒”的受控自我成长 & 技能体系

> **核心修正（解决“模型智商不够，让它自己进化反而向 `SELF.md` / `SKILL.md` 乱写东西”）**：  
> 绝不让大模型直接 `write` 覆盖自己的生效大脑（否则一次过度归纳、一句 AI 临床腔、或一条低质量套路，就会在后续每一轮里反向毒害模型本身，形成 Model Collapse）。

引入 **4 道工程护栏（Git PR 式受控进化）**：

1. **提案箱制度（Staging / PR-Only，禁止模型直接覆盖生效态）**：
   * `SELF.md` 和 `skills/*/SKILL.md` 均分 **`active`（生效态）** 与 **`pending_proposals`（待审提案态）**。
   * 复盘/自进化引擎**无权直接改写 `active`**，只能产出一条结构化 Proposal（包含：精确 Diff、来源原始对话证据、为什么值得改）。
   * 你在 WebUI（或每周一次发给你的微信/QQ私聊成长简报）里点 **「采纳 / 编辑后采纳 / 驳回」**，才真正合并生效；不想要自动写就彻底不会乱写。
2. **多日多证据硬门槛（单次聊天永不触发成长）**：
   * 任何 `SELF.md` 信念或新 `SKILL.md` 提案，在代码层强制校验：**必须引用 `>= 3` 条来自不同对话/不同日期的真实 `raw_messages` 或工具执行记录**，且不能全部来自同一次吐槽或同一个情绪瞬间；彻底杜绝“被群友开一次玩笑就立刻给自己定终身规矩”。
3. **低频强模型 + 对抗式 Critic 双审（不拿弱模型写大脑）**：
   * 自我成长/技能提炼默认极低频运行（如每 3~7 天或积累足够多条真实证据才跑一次，成本极低），强制路由给当前**推理最强的旗舰模型**；
   * 执行 **Proposer → Critic 两步对抗审稿**：Critic 专门按反模式清单挑刺（是否过度归纳单次偶发？是否带 AI 报告腔/说教 SOP？是否与 `persona.md` 核心底色冲突？是否废话重复？），挑出问题直接丢弃，**连提案箱都不打扰你**。
4. **技能卡试用期 + 真实效果淘汰 + 一键回滚**：
   * 每份 `skills/<skill_id>/SKILL.md` 带版本号、命中次数与效果评分（召回后是否顺利完成任务 / 是否遭主人纠正）；
   * 表现差或长期不用的技能自动降级 `archived`，不再进入索引；所有 `SELF.md` 与 `SKILL.md` 变更均保留完整快照，随时一键回滚。
   * 同步接入 **标准 MCP Client**（`app/plugins/mcp_client.py`），把成熟外部工具纳入 `ToolRegistry` 并继承四档信任域隔离。

### 7.2 阶段三：24h 本机电脑任务派发（最后实现，天然隔离）
* 仅在 `owner_private`（Web / 主人 QQ 私聊 / 主人微信私聊）暴露 **1 个极简异步工具**：`dispatch_pc_task(goal, workdir?)`；
* Solivaga 主脑不直接接触 shell/文件读写工具，而是把你的自然语言指令派给后台可插拔的 CLI Agent Runner（`dsh` / Claude Code / Codex 等），任务异步执行，期间不阻塞聊天；完成后把结果摘要推送回你发起任务的通道（QQ/微信），由 Solivaga 用自己的口吻向你汇报；
* 未来甚至可由该 Runner 按 `app/plugins/loader.py` 规范帮 Solivaga 编写并单测新插件，实现安全的“代码级技能自举”。

---

## 8. 阶段一实施拆分（Milestone 规划）

建议拆为 4 个独立可测、可随时回滚的里程碑（每步都跑完整 `pytest` + `node --check`）：

* **M1：去硬编码 + 通道框架 + 四档信任域地基**
  * 新建 `app/channels/{base,manager,web,qq}.py`，把现有 Web 与 QQ 无损迁入 `ChannelManager`；
  * 升级 `app/memory/scopes.py`（四档 `TrustTier` + `public_thread` 零隐私硬锁 + 平台无关群聊前缀）、`app/schemas.py`、`app/plugins/registry.py`（`allowed_tiers`）；
  * 清理 25 个核心文件里的 `"qq"` / `"web"` 硬编码，补齐隔离单元测试（重点测试 `public_square` 下防私聊/群聊记忆泄露与防敏感工具暴露）。
* **M2：微信原生 iLink 通道（`WeixinILinkChannelAdapter`）**
  * 实现扫码登录、Token 持久化、`getUpdates` 长轮询 + `get_updates_buf` 游标、`context_token` 持久化、图文语音收发（AES-128-ECB CDN）、`sendTyping`、陌生人配对白名单；
  * 接通 WebUI 微信扫码面板与配对审批，真实手机微信端到端验证。
* **M3：B站双向互动通道（`BilibiliChannelAdapter`）**
  * 复用 `BilibiliAuthManager`，实现 `@我的` / `回复我的` 评论轮询（`public_square` 无 `HotSession` 模式）+ 私信轮询（`trusted_dm`）；
  * 实现评论防风控限流、单楼熔断与 WebUI「外发审阅箱（`review_before_send`）」；
  * 真实小范围测试（先草稿模式审阅确认，再测试发送）。
* **M4：品牌更名 Solivaga + WebUI Channels Hub & 跨平台人物关联**
  * 默认展示名与文案升级为 **Solivaga**（保留 `SOULFLOW_*` 兼容层零破坏升级）；
  * WebUI 左侧会话按平台筛选 + 人物档案支持手动关联多平台账号；
  * 打包新版本桌面热更新包，端到端回归测试。

---

## 9. 动手前需要你拍板的 4 个细节

1. **微信定位确认**：腾讯官方 iLink 协议目前仅支持**1对1 个人私聊**（零封号风险、纯 Python 原生、手机扫码即用），不支持个人微信号进微信群——你是否确认**一期先上 iLink 个人私聊**？（还是你刚需进微信群，需要一期就改走企业微信？）
2. **B站互动默认安全策略**：评论区回复建议默认开启 **`review_before_send`（先生成草稿到 WebUI，你点一下再发，防止初期语调不对或触发 B 站风控禁言）**，等跑稳了再对指定白名单开全自动——你希望这样保守起步，还是直接对白名单视频开自动？
3. **B站私信要不要在一期一起开**：还是先只做 **评论区 `@/回复`**，或者 **评论 + 私信** 两个开关一起做（默认私信只回白名单好友）？
4. **平滑兼容**：对外品牌与文档统一为 **Solivaga**，内部兼容既有 `SOULFLOW_*` 环境变量与升级槽位结构。
