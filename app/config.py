from __future__ import annotations

import logging
import os
import re
import uuid
from pathlib import Path
from typing import Any
import yaml
from pydantic import AliasChoices, BaseModel, Field, field_validator, model_validator
from app.utils.fs import atomic_write_text
from app.plugins.url_safety import is_valid_favorite_site


BASE_DIR = Path(__file__).resolve().parent.parent


def _env_path(name: str) -> Path | None:
    raw = str(os.environ.get(name) or "").strip()
    if not raw:
        return None
    return Path(raw).expanduser().resolve()


def _default_data_root() -> Path:
    return _env_path("SOLIVAGA_DATA_DIR") or _env_path("SOULFLOW_DATA_DIR") or BASE_DIR


def _default_code_dir() -> Path:
    return _env_path("SOLIVAGA_CODE_DIR") or _env_path("SOULFLOW_CODE_DIR") or BASE_DIR


def quarantine_broken_file(path: Path) -> str:
    """把解析失败的「状态文件」改名留档，避免下一次写入把原内容彻底覆盖。

    返回留档路径；文件不存在或改名失败返回空串。刻意不删除、不修复：
    宁可多一个 .broken_* 文件，也不要静默丢数据。
    """
    try:
        p = Path(path)
        if not p.exists():
            return ""
        dst = p.with_name(f"{p.name}.broken_{uuid.uuid4().hex[:8]}")
        p.replace(dst)
        logging.getLogger("soulflow").warning("状态文件解析失败已留档：%s -> %s", p.name, dst.name)
        return str(dst)
    except Exception:
        return ""


# Backward-compatible private alias used by existing plugin/prompt stores.
_atomic_write_text = atomic_write_text


class ServerConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 9300
    cors_origins: list[str] = Field(default_factory=lambda: ["http://127.0.0.1:9300", "http://localhost:9300"])


class PersonaConfig(BaseModel):
    name: str = "SoulBot"
    file: str = "config/persona.md"
    # 留空 = 首次启动时自动取今天（写入自我时间线，之后以时间线为准）
    born_date: str = ""
    # 主人的称呼（出现在「运行在 X 的电脑上」等自知提示里）
    owner_name: str = "主人"
    # 别名/昵称：群友叫这些名字也算在叫我（用于抓包/归因启发式）
    aliases: list[str] = Field(default_factory=list)
    # 群里其他机器人的常见称呼（用于记忆归因过滤，避免把别的 bot 的事记进真人档案）
    other_bot_aliases: list[str] = Field(default_factory=list)


class BrandingConfig(BaseModel):
    """控制台外观与品牌自定义配置（通用可定制，不写死特定角色名或写死图片）。"""

    console_title: str = "Solivaga"
    subtitle: str = "多平台单一自我数字生命控制台"
    tagline: str = "SOLIVAGA · MULTI-PLATFORM LIVING AGENT"
    hero_badge: str = "✦ LIVE CONSOLE"
    hero_description: str = "统一多通道感知、双轨分层记忆、单脑直出与实时可观测控制面板。"
    avatar_url: str = ""
    banner_url: str = ""
    avatar_focus: str = "50% 28%"
    banner_focus: str = "50% 24%"
    accent_preset: str = "starlit"  # starlit | aurora | sakura | emerald | amber

    @field_validator("accent_preset", mode="before")
    @classmethod
    def _normalize_accent(cls, v: Any) -> str:
        s = str(v or "starlit").strip().lower()
        return s if s in {"starlit", "aurora", "sakura", "emerald", "amber"} else "starlit"

    @field_validator("avatar_url", "banner_url", mode="before")
    @classmethod
    def _sanitize_media_url(cls, v: Any) -> str:
        s = str(v or "").strip()
        if not s:
            return ""
        low = s.lower()
        if low.startswith(("/", "http://", "https://")) and not low.startswith("//"):
            return s[:512]
        return ""


class MemoryConfig(BaseModel):
    root_dir: str = "data/memory"
    hot_hours: int = 24
    consolidate_interval_sec: int = 900
    archive_scan_interval_sec: int = 1800
    half_life_hours: float = 168.0
    min_strength_prune: float = 0.12
    # 默认关闭严格分窗隐私（开启全通道统一记忆池：QQ群/私聊/网页共享记忆，仅 B 站公开评论区保留 global 隔离）。
    # 如需按旧版分窗严格隔离，将 unified_memory_pool 设为 false 或开启 strict_group_privacy。
    strict_group_privacy: bool = False
    unified_memory_pool: bool = True
    # 向量检索配置：local=fastembed ONNX INT8；api=OpenAI 兼容 /embeddings；off=纯 FTS5。
    embedding_provider: str = "local"
    embedding_model: str = "Xenova/bge-small-zh-v1.5"
    embedding_api_base_url: str = ""
    embedding_api_key: str = ""
    embedding_api_model: str = ""
    embedding_idle_unload_sec: int = 600
    embedding_threads: int = 2
    max_hot_recall: int = 5
    max_pointer_recall: int = 6
    max_core_highlights: int = 4
    max_active_self_notes: int = 6
    context_window_tokens: int = 1_000_000
    context_budget_tokens: int = 120_000
    compression_trigger_percent: int = 80
    compression_target_percent: int = 50
    short_term_min_messages: int = 100
    short_term_days: int = 7
    group_max_verbatim_messages: int = 120
    group_keep_verbatim_messages: int = 64
    single_msg_max_chars: int = 12_000
    tool_prune_threshold_chars: int = 8192
    tool_prune_head_chars: int = 4096
    tool_prune_tail_chars: int = 1024
    raw_retention_days: int = 30
    # 断线补发识别：同一窗口内「同一秒 ≥N 条，且前一条消息已安静 ≥60 秒」判为离线补发。
    # 判中后这批消息会被标 batch_id，提示词里明确写「断线期间发生、间隔不明」，不再冒充"刚刚"。
    # QQ 侧的 time 会被 NapCat 在补发时改写成补发时刻，原始时间无法还原（死路见 docs/OFFLINE-BURST.md）。
    # 设 0 关闭标注。
    offline_burst_min: int = 5
    # 记忆引擎已统一为 V2；历史配置里的 engine="v1" 静默归一为 v2，旧表只作历史只读保留。
    engine: str = "v2"
    max_v2_recall: int = 5
    # 排序权重（候选集内归一化后线性加权；调这三个数前先跑 tests/test_memory_ranking.py）
    rank_w_relevance: float = 0.45
    rank_w_importance: float = 0.25
    rank_w_strength: float = 0.15
    rank_w_recency: float = 0.10
    # 同一题材（共享实体）最多注入几条，防止同题材新闻占满预算
    recall_topic_cap: int = 2
    # 私域素材能否沉淀进全局自我层（SELF.md / 自我笔记）——"隐私 vs 人格完整"的唯一开关：
    #   isolated   = 完全隔离：私聊/陌生人窗口不写自我层，只在当轮表达层生效（最安全，但自我只从群聊/独处长大）
    #   abstracted = 脱敏后可用（默认）：必须过结构化过滤，只留第一人称、无引文、不点名的"我学到了什么"
    #   open       = 放行：私域素材直接写入（硬红线仍拦），适合主人自己私聊也不介意外泄的场景
    private_self_policy: str = "abstracted"

    @field_validator("private_self_policy", mode="before")
    @classmethod
    def _normalize_private_self_policy(cls, v: Any) -> str:
        s = str(v or "abstracted").strip().lower()
        return s if s in ("isolated", "abstracted", "open") else "abstracted"

    @field_validator("engine", mode="before")
    @classmethod
    def _normalize_engine(cls, v: Any) -> str:
        s = str(v or "v2").strip().lower()
        return "v2"

    @field_validator("embedding_provider", mode="before")
    @classmethod
    def _normalize_embedding_provider(cls, v: Any) -> str:
        s = str(v or "local").strip().lower()
        return s if s in ("local", "api", "off") else "off"
    # 群聊线程整编状态机：静默关闭 / 防饥饿硬上限（16 条一段，防止 40 条大杂烩压缩失真）
    thread_idle_close_sec: int = 480
    thread_max_pending: int = 16
    thread_max_span_sec: int = 1800
    # 后台记忆整编思考强度（离线异步执行不拖慢回复；"" 跟随模型默认，或 none/low/high/max）
    consolidator_reasoning_effort: str = "high"

    @field_validator("consolidator_reasoning_effort", mode="before")
    @classmethod
    def _normalize_consolidator_effort(cls, v: Any) -> str:
        s = str(v or "").strip().lower()
        return s if s in ("", "none", "low", "high", "max") else "high"
    # 2 小时跨线程反转（软失效）判定窗口
    supersede_window_sec: int = 7200


class HeartFlowConfig(BaseModel):
    enabled: bool = True
    private_debounce_ms: int = 1000
    fast_debounce_ms: int = 2000
    focus_followup_sec: int = 40
    wake_on_name: bool = True
    max_planner_tool_steps: int = 4
    bot_pingpong_max_rounds: int = 3
    pingpong_cooldown_sec: int = 600
    # 0-Token 复读机：这些字段由 WebUI 读取/保存，运行时按同名字段使用。
    repeater_enabled: bool = True
    repeater_probability: float = 0.30
    repeater_cooldown_sec: int = 120
    # 单脑直出：Planner 负责理解、决策和最终表达，不再存在 Talker 运行时旋钮。
    planner_temperature: float = 1.0
    # DeepSeek V4.1-Flash-1214 思考模式下 temperature 不生效，仅 top_p ∈ [0.95, 1.0] 影响采样；None 表示跟随模型默认。
    planner_top_p: float | None = None
    # 主脑对话思考强度：留空（默认）= 完全跟随 models.yaml 主脑模型配置，不再由代码暗中按场景降档；
    # 可显式指定 none / low / high / max。
    planner_reasoning_effort: str = ""

    @field_validator("planner_reasoning_effort", mode="before")
    @classmethod
    def _norm_planner_effort(cls, v: Any) -> str:
        s = str(v or "").strip().lower()
        return s if s in ("", "none", "low", "high", "max") else ""

    @field_validator("repeater_probability", mode="before")
    @classmethod
    def _clamp_repeater_probability(cls, v: Any) -> float:
        try:
            n = float(v)
        except (TypeError, ValueError):
            return 0.30
        return max(0.0, min(1.0, n))
    # 默认关闭静态 dialogue_demos 注入，改用节奏色板 + 动态 <turn> 防回声自检，避免模型克隆固定两段式句型
    dialogue_demos_enabled: bool = False
    # 群聊被动接话（非 @我）最小间隔秒数，防连续抢答；冷却窗口内到达的接话会顺延到结束后处理，不丢消息
    followup_min_gap_sec: int = 15
    # 轻量化 Agent 短期热窗口：活跃对话期间按 stream_id 维持原生多轮 messages[]（保工具结果与思路连贯 + KV-Cache 前缀锁死），
    # 超水位自动微压缩/滚动换窗，闲置超时/撤回/改配置自动清零重建；关闭后秒回退单轮无状态模式。
    hot_session_enabled: bool = True
    # 适配 DeepSeek 硬盘级 KV-Cache（实测保活 1~3 小时）：默认 7200 秒（2 小时），避免 20~30 分钟过早冷启重付输入 token
    hot_session_ttl_sec: int = 7200
    # 0 表示不按轮数硬切，只按 token 上限（50000）与冷场闲置时间结束热窗口
    hot_session_max_turns: int = 0
    hot_session_max_tokens: int = 50000
    # 可选短缓存保护：默认 0 关闭（DeepSeek 硬盘缓存可存 1~3 小时，提前换窗反而更贵）；
    # 若接入 OpenAI/Anthropic 等 ~5 分钟内存缓存模型，可显式设为 360 秒，闲置超时且窗口 >= min_tokens 时自动轻装换窗。
    hot_session_stale_cache_idle_sec: int = 0
    hot_session_stale_cache_min_tokens: int = 16000
    # 单条超大工具输出在回合提交入热窗口时一次性截断压缩，后续轮次不再原地改写历史（保 KV 前缀不变）。
    hot_session_tool_commit_max_chars: int = 3200
    # 单个热窗口内最多原生保留多少张 user 原图（提交时不剥离，后续追问直接命中 KV-Cache 零延迟不失忆）；
    # 超出配额的新图在提交当轮降级为「文字速记存根 + vision_read/search_image 提示」，绝不回改旧轮前缀；设 0 可彻底关闭保留。
    hot_session_max_retained_images: int = 4

    @field_validator("hot_session_max_retained_images", mode="before")
    @classmethod
    def _clamp_hot_retained_images(cls, v: Any) -> int:
        try:
            n = int(v)
        except (TypeError, ValueError):
            return 4
        return max(0, min(12, n))


class GuardConfig(BaseModel):
    paused_speaking: bool = False
    quiet_hours_enabled: bool = True
    quiet_start_hour: int = 0
    quiet_end_hour: int = 8
    global_cooldown_sec: int = 8
    group_cooldown_sec: int = 300
    max_replies_per_hour: int = 24
    risk_pause_sec: int = 1800
    typing_delay_min_ms: int = 1600
    typing_delay_max_ms: int = 3800
    split_delay_min_ms: int = 1400
    split_delay_max_ms: int = 2800
    blocked_file_extensions: list[str] = Field(
        default_factory=lambda: [".exe", ".msi", ".bat", ".cmd", ".ps1", ".vbs", ".scr", ".apk", ".dmg", ".iso"]
    )
    max_safe_file_bytes: int = 10 * 1024 * 1024


class OneBotConfig(BaseModel):
    enabled: bool = False
    # QQ 协议引擎托管模式：napuketto (MIT 开源托管) | external (外部自备 OneBot v11) | anchor (本机旧版兼容)
    engine_mode: str = "anchor"
    connection_mode: str = "forward"  # forward | reverse (legacy attach is normalized to forward)
    ws_url: str = "ws://127.0.0.1:3001"
    access_token: str = ""
    account_id: str = ""
    owner_ids: list[str] = Field(default_factory=list)
    bot_ids: list[str] = Field(default_factory=list)
    allowed_private_users: list[str] = Field(default_factory=list)
    group_enabled: bool = True
    allowed_groups: list[str] = Field(default_factory=list)
    request_timeout_sec: float = 15.0
    reconnect_max_sec: float = 60.0
    profile_lookup_mode: str = "confirm"  # confirm | whitelist | any
    # Layer 0 perception / channel automation (0 tool schemas, 0 prompt cost)
    voice_ptt_enabled: bool = True
    private_input_status: bool = True
    sync_online_status: bool = True
    media_hosts: list[str] = Field(default_factory=lambda: ["qpic.cn", "qq.com", "gtimg.cn", "nt.qq.com.cn"])
    max_media_bytes: int = 10 * 1024 * 1024

    @field_validator("engine_mode", mode="before")
    @classmethod
    def _norm_engine_mode(cls, v: Any) -> str:
        s = str(v or "anchor").strip().lower()
        return s if s in ("napuketto", "external", "anchor") else "anchor"

    @field_validator("connection_mode", mode="before")
    @classmethod
    def _norm_connection_mode(cls, v: Any) -> str:
        return "reverse" if str(v or "").strip().lower() == "reverse" else "forward"


class StreamVisionPluginConfig(BaseModel):
    enabled: bool = False
    allow_in_public_groups: bool = False
    fps: float = 2.0
    cut_abs: float = 12.0
    cooldown_ms: int = 3000
    idle_exit_sec: int = 900
    keep_sec: int = 180
    max_pool_files: int = 3000
    ocr_enabled: bool = True
    ocr_cmd: str = ""
    blacklist_window_keywords: list[str] = Field(
        default_factory=lambda: [
            "1Password", "Bitwarden", "KeePass", "支付宝", "微信支付", "银行", "Bank",
            "InPrivate", "无痕", "Incognito", "登录", "Password",
        ]
    )


class VisionPluginConfig(BaseModel):
    """聊天图片理解：高思考读梗能力 + 按需放大重读。"""

    enabled: bool = True
    reasoning_effort: str = "high"      # 视觉/读图思考强度（"" 跟随视觉模型默认，或 none/low/high/max）

    @field_validator("reasoning_effort", mode="before")
    @classmethod
    def _norm_vision_effort(cls, v: Any) -> str:
        s = str(v or "").strip().lower()
        return s if s in ("", "none", "low", "high", "max") else "high"
    first_pass_edge_px: int = 1536      # 首轮自动描述的最长边
    tall_aspect: float = 1.9            # 高宽比 >= 这个值按「整屏长截图」处理（手机截图 3200/1440≈2.2）
    tall_edge_px: int = 2560            # 长截图首轮送图的最长边：1536 会把正文压到十几像素高，读不出来
    high_edge_px: int = 1920            # vision_read(detail=high)
    max_edge_px: int = 3000             # vision_read(detail=max)
    detail_max_tokens: int = 2048     # vision_read 实际夹取 1200~2048（重试 800），与运行时一致
    detail_max_chars: int = 1200        # 再读结果允许的字数（远超首轮 140 字）
    windows_ocr_fallback: bool = True   # 纯文字诉求优先用本机 Windows OCR（零 token、逐字准）
    screenshot_ocr: bool = True         # 整屏长截图先走本机 OCR 再让模型整理（比直接读图准且便宜）
    cache_max_files: int = 200          # 入站图片缓存条数

    @field_validator("detail_max_tokens", mode="before")
    @classmethod
    def _clamp_detail_max_tokens(cls, v: Any) -> int:
        try:
            n = int(v)
        except (TypeError, ValueError):
            return 2048
        return max(1200, min(2048, n))
    cache_max_mb: int = 300
    # DeepSeek V4.1-Flash-1214 支持在 tool 返回值里直接附带图片 part，减少看图二次转述失真
    multimodal_tool_output: bool = True


class SurfPluginConfig(BaseModel):
    enabled: bool = True
    search_engine: str = "bing"  # bing | deepseek | brave | sogou | so360
    brave_api_key: str = ""
    deepseek_api_key: str = ""
    proxy_url: str = ""
    allow_web_read: bool = True
    request_timeout_sec: float = 12.0
    # 可选启用 DeepSeek 原生服务端联网工具（deepseek_web_search / deepseek_read_url，开启后在 DeepSeek 主脑自动替代本地 web_search/web_read）
    use_deepseek_native_search: bool = False
    favorite_sites: list[str] = Field(default_factory=list)

    @field_validator("favorite_sites", mode="before")
    @classmethod
    def _validate_favorite_sites(cls, v: Any) -> list[str]:
        """D12: accept list or newline string, trim, filter unsafe URLs, no DNS."""
        if v is None:
            return []
        if isinstance(v, str):
            raw_items = v.splitlines()
        elif isinstance(v, (list, tuple)):
            raw_items = list(v)
        else:
            return []
        out: list[str] = []
        seen: set[str] = set()
        for item in raw_items:
            if not isinstance(item, str):
                continue
            site = item.strip()
            if not site or len(site) > 200 or site in seen:
                continue
            if not is_valid_favorite_site(site):
                continue
            seen.add(site)
            out.append(site)
            if len(out) >= 20:
                break
        return out


class BilibiliPluginConfig(BaseModel):
    enabled: bool = True
    sessdata: str = ""
    proxy_url: str = ""
    request_timeout_sec: float = 12.0


class MemeWikiPluginConfig(BaseModel):
    enabled: bool = True
    auto_prefetch: bool = True
    troll_override: bool = False
    troll_level: int = 50
    submit_nickname: str = ""
    feedback_contact: str = ""


class MemePluginConfig(BaseModel):
    enabled: bool = True
    auto_steal: bool = True
    # 预设的文本表情包（Pillow 现画的「(？_？) 啥玩意」那种）默认不再生成/加载
    seed_builtin: bool = False
    send_probability: float = 0.0
    max_library_size: int = 350
    cooldown_turns: int = 1


class AutonomyConfig(BaseModel):
    enabled: bool = True
    proactive_interval_sec: int = 420
    proactive_min_idle_sec: int = 1800
    respect_quiet_hours: bool = True
    allow_qq_proactive: bool = False
    proactive_chat_prob: float = 0.45
    explore_prob: float = 0.50
    max_unreplied_proactive: int = 2
    # 自主探索 / 离线反刍 / 主动冒泡思考强度：留空 = 跟随主脑模型配置默认，或显式 none / low / high / max
    explore_reasoning_effort: str = ""
    # 睡眠期 SELF.md 定时整合（支持按间隔小时或每天固定时刻 HH:MM）
    sleep_consolidate_enabled: bool = True
    # 睡眠期自我整合思考强度（"" 跟随模型默认，或 none / low / high / max）
    sleep_reasoning_effort: str = "high"

    @field_validator("explore_reasoning_effort", mode="before")
    @classmethod
    def _norm_explore_effort(cls, v: Any) -> str:
        s = str(v or "").strip().lower()
        return s if s in ("", "none", "low", "high", "max") else ""

    @field_validator("sleep_reasoning_effort", mode="before")
    @classmethod
    def _norm_sleep_effort(cls, v: Any) -> str:
        s = str(v or "").strip().lower()
        return s if s in ("", "none", "low", "high", "max") else "high"
    sleep_consolidate_mode: str = "interval"  # interval | daily_time
    sleep_consolidate_interval_hours: float = 6.0
    sleep_consolidate_time: str = "03:30"

    @field_validator("sleep_consolidate_mode", mode="before")
    @classmethod
    def _norm_sleep_mode(cls, v: Any) -> str:
        s = str(v or "interval").strip().lower()
        return "daily_time" if s == "daily_time" else "interval"

    @field_validator("sleep_consolidate_interval_hours", mode="before")
    @classmethod
    def _norm_sleep_hours(cls, v: Any) -> float:
        try:
            f = float(v)
        except Exception:
            f = 6.0
        return round(max(0.5, min(168.0, f)), 2)

    @field_validator("sleep_consolidate_time", mode="before")
    @classmethod
    def _norm_sleep_time(cls, v: Any) -> str:
        import re as _re

        s = str(v or "03:30").strip()
        m = _re.fullmatch(r"(\d{1,2}):(\d{2})", s)
        if not m:
            return "03:30"
        hh, mm = int(m.group(1)), int(m.group(2))
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            return f"{hh:02d}:{mm:02d}"
        return "03:30"


class AnchorConfig(BaseModel):
    """锚 Anchor 的 OneBot 11 协议引擎配置（HTTP :3000 / forward WS :3001）。"""

    install_dir: str = ""            # 留空自动探测 ANCHOR_HOME / %USERPROFILE%\.anchor / D:\Anchor
    http_port: int = 3000            # Anchor HTTP 端口（config.json 未指定时回退此值）
    ws_port: int = 3001              # Anchor forward WS 端口（config.json 未指定时回退此值）
    launch_timeout_sec: float = 90.0
    manage_lifecycle: bool = True    # 允许 SoulFlow 托管启停锚引擎
    auto_start: bool = True          # 桌面应用启动时若未运行则自动后台拉起锚引擎
    # 扫码登录码有效期（秒）；过期图片不能继续冒充当前可用二维码。
    qr_ttl_sec: int = 150

    @model_validator(mode="before")
    @classmethod
    def _migrate_legacy_ws_port(cls, data: Any) -> Any:
        # 旧版兼容配置用 `port` 覆盖 Anchor WS 端口；3902 是旧版默认值，不代表 Anchor。
        if isinstance(data, dict) and "ws_port" not in data:
            legacy_port = data.get("port")
            if legacy_port is not None and str(legacy_port).strip() != "3902":
                data = dict(data)
                data["ws_port"] = legacy_port
        return data


class NapukettoConfig(BaseModel):
    """Napuketto (MIT 开源) OneBot v11 协议引擎配置（Node >= 24.11，HTTP :3000 / forward WS :3001）。"""

    install_dir: str = ""            # 留空自动探测 NAPUKETTO_HOME / <data_root>/napuketto / ~/.napuketto
    data_dir: str = ""               # 留空默认 <install_dir>/data 或 <data_root>/napuketto/data
    node_path: str = ""              # 留空自动探测便携 node.exe 或系统 PATH node (>= 24.11)
    qq_uin: str = ""                 # Napuketto 必填的 Bot QQ 号（5~11 位真实 QQ 号；留空回退 onebot.account_id）
    http_port: int = 3000            # OneBot 11 HTTP 监听端口
    ws_port: int = 3001              # OneBot 11 正向 WS 监听端口
    token: str = ""                  # 协议层 access_token（127.0.0.1 回环监听允许留空）
    qq_path: str = ""                # 可选：手动覆盖 QQNT 安装目录（留空由 Napuketto 自动探测或拉取官方构件）
    use_managed_qq: bool = False     # 优先使用 Napuketto 受管缓存的新版 QQ 构件（通过 NAPUKETTO_QQ_FILES 隔离本机旧 QQ）
    native_media_patch: bool = True  # Windows 入站图片自动落盘补丁（关闭会导致 Windows 下所有入站图片变成 [图片不可用]）
    launch_timeout_sec: float = 90.0
    manage_lifecycle: bool = True    # 允许 SoulFlow 统一托管内置 QQ 引擎生命周期（随软件启停与热更重载）
    auto_start: bool = True          # 启用 QQ 且已填 Bot QQ 号时，桌面启动自动后台拉起内置 QQ 引擎
    qr_ttl_sec: int = 150            # 扫码登录码有效期（秒）


class PluginsConfig(BaseModel):
    stream_vision: StreamVisionPluginConfig = Field(default_factory=StreamVisionPluginConfig)
    vision: VisionPluginConfig = Field(default_factory=VisionPluginConfig)
    surf: SurfPluginConfig = Field(default_factory=SurfPluginConfig)
    bilibili: BilibiliPluginConfig = Field(default_factory=BilibiliPluginConfig)
    memes: MemePluginConfig = Field(default_factory=MemePluginConfig)
    memewiki: MemeWikiPluginConfig = Field(default_factory=MemeWikiPluginConfig)
    napuketto: NapukettoConfig = Field(default_factory=NapukettoConfig)
    # 旧配置键 plugins.whalebridge 仅作只读兼容别名，保存后会写成 plugins.anchor。
    anchor: AnchorConfig = Field(default_factory=AnchorConfig, validation_alias=AliasChoices("anchor", "whalebridge"))


class BilibiliChannelConfig(BaseModel):
    """B 站双向互动通道配置（复用 plugins.bilibili 扫码登录态，防风控默认保守起步）。"""

    enabled: bool = False
    comments_enabled: bool = True
    dm_enabled: bool = True
    # 强烈建议默认 True：公开评论先生成草稿进入 WebUI 审阅箱，确认无误一键发出，防风控与语调跑偏
    review_before_send: bool = True
    poll_interval_sec: int = 90
    poll_jitter_ratio: float = 0.25
    max_replies_per_hour: int = 6
    max_replies_per_day: int = 30
    max_turns_per_thread: int = 2
    reply_delay_min_sec: int = 15
    reply_delay_max_sec: int = 45
    owner_uid: str = ""
    allowed_dm_uids: list[str] = Field(default_factory=list)
    auto_send_whitelist_uids: list[str] = Field(default_factory=list)
    allowed_comment_oids: list[str] = Field(default_factory=list)
    dm_mutual_only: bool = True
    comment_style_hint: str = (
        "你在B站公开评论区回复，保持自己的性格底色与熟人态度，但篇幅简短凝练（200字以内），绝不提起任何私聊或群聊私事。"
    )
    push_highlights_to_day_stream: bool = True


class ChannelsConfig(BaseModel):
    """除内置 Web / QQ (onebot) 外的扩展多平台通道配置。"""

    bilibili: BilibiliChannelConfig = Field(default_factory=BilibiliChannelConfig)


class GrowthConfig(BaseModel):
    """受控自我成长（PR 提案箱）与 SKILL.md 程序性软技能配置。"""

    # True（默认）：模型永远无权直接覆写生效态 SELF.md 或 SKILL.md，必须走提案箱由主人批准
    proposal_review_required: bool = True
    # 多日多证据硬门槛：至少引用 N 条真实 raw_messages，且跨越至少 M 个不同日期（单次偶发永不触发）
    min_evidence_count: int = 3
    min_distinct_days: int = 2
    # 对抗式 Critic 二次审稿（专门挑过度归纳、AI 临床腔、性格冲突）
    critic_enabled: bool = True
    # 按需加载的 SKILL.md 软技能库
    skills_enabled: bool = True
    skill_max_index_items: int = 20
    # 技能试用期负面纠偏告警阈值（correction_count >= 阈值且大于 helpful_count 时建议归档）
    skill_auto_demote_corrections: int = 3


class MCPServerConfig(BaseModel):
    """单个外部 MCP Server 连接配置（支持本地 stdio 子进程或远端 Streamable HTTP）。"""

    server_id: str
    name: str = ""
    enabled: bool = False
    transport: str = "stdio"  # stdio | http
    command: str = ""
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    url: str = ""
    headers: dict[str, str] = Field(default_factory=dict)
    timeout_sec: float = 20.0
    # 默认仅主人私密通道可用（fail-closed），可按需显式扩展到 trusted_dm / group_social / public_square
    allowed_tiers: list[str] = Field(default_factory=lambda: ["owner_private"])
    read_only: bool = False
    # 默认 deferred=True：通过 tool_discover 按需展开 schema，不污染日常闲聊 KV-Cache
    deferred: bool = True

    @field_validator("transport", mode="before")
    @classmethod
    def _norm_transport(cls, v: Any) -> str:
        s = str(v or "stdio").strip().lower()
        return "http" if s in ("http", "streamable_http", "sse") else "stdio"


class MCPConfig(BaseModel):
    enabled: bool = True
    servers: list[MCPServerConfig] = Field(default_factory=list)


class AppConfig(BaseModel):
    server: ServerConfig = Field(default_factory=ServerConfig)
    persona: PersonaConfig = Field(default_factory=PersonaConfig)
    branding: BrandingConfig = Field(default_factory=BrandingConfig)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    heartflow: HeartFlowConfig = Field(default_factory=HeartFlowConfig)
    autonomy: AutonomyConfig = Field(default_factory=AutonomyConfig)
    guard: GuardConfig = Field(default_factory=GuardConfig)
    onebot: OneBotConfig = Field(default_factory=OneBotConfig)
    channels: ChannelsConfig = Field(default_factory=ChannelsConfig)
    growth: GrowthConfig = Field(default_factory=GrowthConfig)
    mcp: MCPConfig = Field(default_factory=MCPConfig)
    plugins: PluginsConfig = Field(default_factory=PluginsConfig)


class ReasoningCompatibility(BaseModel):
    response_field: str | None = None
    request_field: str | None = None
    fill_missing: bool = False


class ProviderCapabilities(BaseModel):
    """Per-provider API dialect & feature overrides for multi-model OpenAI-compatible gateways."""

    # auto | raw | openai | qwen | omit
    reasoning_effort_mode: str = "auto"
    # auto | max_tokens | max_completion_tokens
    max_tokens_field: str = "auto"
    # auto | always | omit
    sampling_params_mode: str = "auto"
    # None = auto-detect by model/host; True/False = explicit override
    supports_vision: bool | None = None
    supports_multimodal_tool_output: bool | None = None

    @field_validator("reasoning_effort_mode", mode="before")
    @classmethod
    def _norm_effort_mode(cls, v: Any) -> str:
        s = str(v or "auto").strip().lower()
        return s if s in ("auto", "raw", "openai", "qwen", "omit") else "auto"

    @field_validator("max_tokens_field", mode="before")
    @classmethod
    def _norm_max_tokens_field(cls, v: Any) -> str:
        s = str(v or "auto").strip().lower()
        return s if s in ("auto", "max_tokens", "max_completion_tokens") else "auto"

    @field_validator("sampling_params_mode", mode="before")
    @classmethod
    def _norm_sampling_mode(cls, v: Any) -> str:
        s = str(v or "auto").strip().lower()
        return s if s in ("auto", "always", "omit") else "auto"


class ProviderConfig(BaseModel):
    id: str
    name: str = ""
    base_url: str
    api_key: str = ""
    model: str
    context_window: int = 1_000_000
    timeout_seconds: float = 60.0
    proxy_url: str = ""
    reasoning_compatibility: ReasoningCompatibility | None = None
    capabilities: ProviderCapabilities = Field(default_factory=ProviderCapabilities)
    parameters: dict[str, Any] = Field(default_factory=dict)

    def _model_leaf(self) -> str:
        raw = str(self.model or "").strip().lower()
        return raw.rsplit("/", 1)[-1] if "/" in raw else raw

    def _base_host(self) -> str:
        from urllib.parse import urlparse

        try:
            return (urlparse(str(self.base_url or "").strip()).hostname or "").lower()
        except Exception:
            return ""

    def is_openai_reasoning_model(self) -> bool:
        m = self._model_leaf()
        return bool(re.match(r"^(?:o1|o3|o4|gpt-5)(?:$|-|\.)", m))

    def is_claude_model(self) -> bool:
        return self._model_leaf().startswith("claude")

    def is_strict_no_reasoning_back_host(self) -> bool:
        host = self._base_host()
        return host in {
            "api.openai.com",
            "api.anthropic.com",
            "generativelanguage.googleapis.com",
            "dashscope.aliyuncs.com",
        }

    def effective_reasoning_effort_mode(self) -> str:
        mode = self.capabilities.reasoning_effort_mode
        if mode != "auto":
            return mode
        if self.is_openai_reasoning_model():
            return "openai"
        if isinstance(self.parameters, dict) and self.parameters.get("reasoning_effort"):
            return "raw"
        m = self._model_leaf()
        host = self._base_host()
        # Preserve native raw reasoning_effort for DeepSeek V4/flash/1214 relays
        if any(k in m for k in ("flash", "1214", "deepseek-v4")):
            if not m.startswith(("gemini-1", "gemini-2.0")):
                return "raw"
        if m.startswith(("gemini-2.5", "gemini-3")):
            return "openai"
        if m.startswith(("gemini-1", "gemini-2.0")):
            return "omit"
        # Known standard APIs/models that reject unknown `reasoning_effort`
        if host == "api.deepseek.com" or m in ("deepseek-chat", "deepseek-reasoner", "deepseek-v3", "deepseek-r1"):
            return "omit"
        if m.startswith(("gpt-4", "gpt-3.5", "chatgpt-")):
            return "omit"
        if host == "dashscope.aliyuncs.com" or m.startswith("qwen"):
            return "omit"
        if host in {"api.moonshot.cn", "open.bigmodel.cn", "api.anthropic.com"} or m.startswith(
            ("claude", "moonshot", "kimi", "glm", "doubao", "minimax", "yi-", "baichuan", "llama", "mistral", "gemma")
        ):
            return "omit"
        return "raw"

    def effective_max_tokens_field(self) -> str:
        f = self.capabilities.max_tokens_field
        if f != "auto":
            return f
        return "max_completion_tokens" if self.is_openai_reasoning_model() else "max_tokens"

    def effective_sampling_params_mode(self) -> str:
        mode = self.capabilities.sampling_params_mode
        if mode != "auto":
            return mode
        return "omit" if self.is_openai_reasoning_model() else "always"

    def effective_supports_vision(self) -> bool:
        if self.capabilities.supports_vision is not None:
            return bool(self.capabilities.supports_vision)
        m = self._model_leaf()
        if any(k in m for k in ("vl", "vision", "omni", "4o", "gemini", "claude-3", "claude-4", "claude-sonnet", "claude-opus", "claude-haiku", "flash", "1214", "deepseek-v4")):
            if not m.startswith(("glm-4-flash", "qwen-turbo")):
                return True
        if m in ("deepseek-chat", "deepseek-reasoner", "deepseek-v3", "deepseek-r1") or m.startswith(
            ("deepseek-chat", "deepseek-reasoner", "deepseek-coder", "gpt-3.5", "qwen-turbo", "qwen-plus", "qwen-max", "moonshot-v1", "glm-4-air", "glm-4-flash")
        ):
            return False
        return True

    def effective_supports_multimodal_tool_output(self) -> bool | None:
        if self.capabilities.supports_multimodal_tool_output is not None:
            return bool(self.capabilities.supports_multimodal_tool_output)
        if not self.effective_supports_vision():
            return False
        return None


class RolesConfig(BaseModel):
    sensor: str = ""
    consolidator: str = ""
    planner: str = ""
    vision: str = ""
    embedding: str = ""


class ModelsConfig(BaseModel):
    providers: list[ProviderConfig] = Field(default_factory=list)
    roles: RolesConfig = Field(default_factory=RolesConfig)


def mask_secret(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 6:
        return "***"
    return f"{value[:2]}***{value[-2:]}"


def normalize_proxy_url(raw: str) -> str:
    """Reject malformed proxy strings such as LLM base URLs ending in '/v1'."""
    from urllib.parse import urlparse

    txt = str(raw or "").strip()
    if not txt:
        return ""
    parsed = urlparse(txt)
    if parsed.scheme not in {"http", "https", "socks4", "socks5", "socks5h"} or not parsed.netloc:
        return ""
    if parsed.path not in {"", "/"}:
        return ""
    return f"{parsed.scheme}://{parsed.netloc}"


def mask_account(uid: str) -> str:
    text = str(uid or "").strip()
    if len(text) <= 4:
        return "***" if text else ""
    return f"{text[:2]}***{text[-2:]}"


class ConfigManager:
    def __init__(self, root_dir: Path | None = None, *, code_dir: Path | None = None) -> None:
        explicit_root = root_dir is not None
        self.root_dir = (Path(root_dir) if explicit_root else _default_data_root()).resolve()
        self.code_dir = (Path(code_dir) if code_dir is not None else _default_code_dir()).resolve()
        self.data_root = self.root_dir
        self.config_dir = self.root_dir / "config"
        self.data_dir = self.root_dir / "data"
        self.anchor_dir = self.root_dir / "anchor"
        self.napuketto_dir = self.root_dir / "napuketto"
        self.plugins_dir = self.root_dir / "plugins"
        self.web_dir = (
            (self.root_dir / "web")
            if (explicit_root and (self.root_dir / "web").exists())
            else (self.code_dir / "web")
        )
        self.scripts_dir = (
            (self.root_dir / "scripts")
            if (explicit_root and (self.root_dir / "scripts").exists())
            else (self.code_dir / "scripts")
        )
        self.app_path = self.config_dir / "app.yaml"
        self.models_path = self.config_dir / "models.yaml"
        self.prompts_path = self.config_dir / "prompts.yaml"
        self.app: AppConfig = AppConfig()
        self.models: ModelsConfig = ModelsConfig()
        self.persona_extension_fn: Any = None
        self.voice_style_extension_fn: Any = None
        self._prompts_store: Any = None
        self.reload()

    def effective_server_bind(self) -> tuple[str, int, list[str]]:
        """Resolve runtime host/port/CORS with optional SOULFLOW_HOST & SOULFLOW_PORT overrides."""
        srv = self.app.server
        host = str(os.environ.get("SOLIVAGA_HOST") or os.environ.get("SOULFLOW_HOST") or "").strip() or srv.host
        raw_port = str(os.environ.get("SOLIVAGA_PORT") or os.environ.get("SOULFLOW_PORT") or "").strip()
        port = srv.port
        if raw_port:
            try:
                parsed = int(raw_port)
                if 1 <= parsed <= 65535:
                    port = parsed
            except ValueError:
                pass
        origins: list[str] = []
        for item in list(srv.cors_origins or []):
            s = str(item or "").strip()
            if s and s not in origins:
                origins.append(s)
        for extra in (
            f"http://127.0.0.1:{port}",
            f"http://localhost:{port}",
            f"http://{host}:{port}" if host not in ("127.0.0.1", "localhost", "0.0.0.0", "::") else "",
        ):
            if extra and extra not in origins:
                origins.append(extra)
        return host, port, origins

    @property
    def prompts(self) -> Any:
        if self._prompts_store is None:
            from app.brain.prompt_overrides import PromptOverrideStore

            self._prompts_store = PromptOverrideStore(self.prompts_path)
        return self._prompts_store

    def get_prompt(self, key: str, default: str | None = None) -> str:
        return str(self.prompts.get(key, default=default))

    def reload(self) -> None:
        if self.app_path.exists():
            raw = yaml.safe_load(self.app_path.read_text(encoding="utf-8")) or {}
            self.app = AppConfig.model_validate(raw)
        else:
            self.app = AppConfig()

        if self.models_path.exists():
            raw_m = yaml.safe_load(self.models_path.read_text(encoding="utf-8")) or {}
            self.models = ModelsConfig.model_validate(raw_m)
        else:
            self.models = ModelsConfig()

        if self._prompts_store is not None:
            self._prompts_store.reload()
        self._sync_identity_names()

    def _sync_identity_names(self) -> None:
        """把人格名/别名/其他机器人称呼同步给记忆层的启发式正则（进程级）。"""
        try:
            from app.memory.bot_aliases import set_other_bot_aliases, set_self_names

            persona = self.app.persona
            set_self_names([persona.name, *persona.aliases])
            set_other_bot_aliases(persona.other_bot_aliases)
        except Exception:
            pass

    def save_app(self, data: AppConfig) -> None:
        self.config_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(self.app_path, yaml.safe_dump(data.model_dump(mode="json"), allow_unicode=True, sort_keys=False))
        # 写盘成功后才替换内存里的配置，避免"内存已改、磁盘没落"的分叉
        self.app = data
        self._sync_identity_names()

    def save_models(self, data: ModelsConfig) -> None:
        self.config_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(
            self.models_path, yaml.safe_dump(data.model_dump(mode="json"), allow_unicode=True, sort_keys=False)
        )
        self.models = data

    def resolve_path(self, rel_or_abs: str | Path) -> Path:
        p = Path(rel_or_abs)
        return p if p.is_absolute() else (self.root_dir / p).resolve()

    def resolve_persona_path(self) -> Path:
        """persona 文件必须是项目根目录内的路径（默认 config/persona.md）。

        以前 resolve_path 对绝对路径/`..` 原样放行，配合 PUT /api/config/app 改路径，
        就等于把 `PUT /api/config/persona` 变成任意文件写入（也能用 GET 读任意文件）。
        """
        p = self.resolve_path(self.app.persona.file)
        try:
            p.resolve().relative_to(self.root_dir)
        except ValueError as exc:
            raise ValueError(f"persona.file 必须位于项目目录内: {self.app.persona.file}") from exc
        return p.resolve()

    def read_core_persona_text(self) -> str:
        try:
            path = self.resolve_persona_path()
        except ValueError:
            path = self.config_dir / "persona.md"
        if not path.exists():
            return f"你是{self.app.persona.name}，一个自然真实的数字生命体。"
        return path.read_text(encoding="utf-8").strip()

    def read_persona_text(self) -> str:
        core = self.read_core_persona_text()
        if callable(self.persona_extension_fn):
            try:
                ext = str(self.persona_extension_fn() or "").strip()
                if ext:
                    return (
                        f"{core}\n\n"
                        f"【自主演化人格枝干（以下为你在互动中自发养成的性格细节，若与上方主干冲突一律以主干为准）】\n"
                        f"{ext}"
                    )
            except Exception:
                pass
        return core

    def read_voice_style_text(self) -> str:
        """读取主脑直用的口吻、语感范例与戒断口癖演化层。"""
        if callable(self.voice_style_extension_fn):
            try:
                return str(self.voice_style_extension_fn() or "").strip()
            except Exception:
                return ""
        return ""

    def write_persona_text(self, content: str) -> None:
        path = self.resolve_persona_path()
        _atomic_write_text(path, content)

    def masked_models_dict(self) -> dict[str, Any]:
        d = self.models.model_dump(mode="json")
        for p in d.get("providers", []):
            raw_key = p.get("api_key", "")
            p["has_api_key"] = bool(raw_key)
            p["api_key"] = mask_secret(raw_key)
        return d

    def masked_app_dict(self) -> dict[str, Any]:
        d = self.app.model_dump(mode="json")
        ob = d.get("onebot", {})
        ob["has_access_token"] = bool(ob.get("access_token"))
        ob["access_token"] = mask_secret(ob.get("access_token", ""))
        ob["account_id"] = mask_account(ob.get("account_id", ""))
        ob["owner_ids"] = [mask_account(x) for x in ob.get("owner_ids", [])]
        ob["bot_ids"] = [mask_account(x) for x in ob.get("bot_ids", [])]
        ob["allowed_private_users"] = [mask_account(x) for x in ob.get("allowed_private_users", [])]
        ob["allowed_groups"] = [mask_account(x) for x in ob.get("allowed_groups", [])]
        plg = d.get("plugins", {})
        mem = d.get("memory", {})
        if isinstance(mem, dict):
            mem["has_embedding_api_key"] = bool(mem.get("embedding_api_key"))
            mem["embedding_api_key"] = mask_secret(mem.get("embedding_api_key", ""))
        if isinstance(plg.get("surf"), dict):
            plg["surf"]["has_brave_api_key"] = bool(plg["surf"].get("brave_api_key"))
            plg["surf"]["brave_api_key"] = mask_secret(plg["surf"].get("brave_api_key", ""))
            plg["surf"]["has_deepseek_api_key"] = bool(plg["surf"].get("deepseek_api_key"))
            plg["surf"]["deepseek_api_key"] = mask_secret(plg["surf"].get("deepseek_api_key", ""))
        if isinstance(plg.get("bilibili"), dict):
            plg["bilibili"]["has_sessdata"] = bool(plg["bilibili"].get("sessdata"))
            plg["bilibili"]["sessdata"] = mask_secret(plg["bilibili"].get("sessdata", ""))
        if isinstance(plg.get("napuketto"), dict):
            npk = plg["napuketto"]
            npk["has_token"] = bool(npk.get("token"))
            npk["token"] = mask_secret(npk.get("token", ""))
            npk["qq_uin"] = mask_account(npk.get("qq_uin", ""))
        ch = d.get("channels", {})
        if isinstance(ch.get("bilibili"), dict):
            bc = ch["bilibili"]
            bc["owner_uid"] = mask_account(bc.get("owner_uid", ""))
            bc["allowed_dm_uids"] = [mask_account(x) for x in bc.get("allowed_dm_uids", [])]
            bc["auto_send_whitelist_uids"] = [mask_account(x) for x in bc.get("auto_send_whitelist_uids", [])]
        mcp_d = d.get("mcp", {})
        if isinstance(mcp_d, dict) and isinstance(mcp_d.get("servers"), list):
            for srv in mcp_d["servers"]:
                if not isinstance(srv, dict):
                    continue
                if isinstance(srv.get("headers"), dict):
                    srv["headers"] = {k: mask_secret(str(v)) for k, v in srv["headers"].items()}
                if isinstance(srv.get("env"), dict):
                    srv["env"] = {
                        k: (mask_secret(str(v)) if any(s in k.upper() for s in ("KEY", "TOKEN", "SECRET", "PASS", "AUTH")) else str(v))
                        for k, v in srv["env"].items()
                    }
        return d
