export const ACCENT_PRESETS = [
  { id: "starlit", label: "晴空蓝", color: "#38bdf8" },
  { id: "amber", label: "琥珀黄", color: "#f59e0b" },
  { id: "sakura", label: "绯红", color: "#f43f5e" },
  { id: "emerald", label: "翡翠绿", color: "#10b981" },
  { id: "aurora", label: "钴蓝", color: "#3b82f6" },
];

export const MODEL_TEMPLATES = [
  { id: "deepseek", label: "DeepSeek 官方", base_url: "https://api.deepseek.com/v1", model: "deepseek-chat", reasoning: true, temp: 0.7, capabilities: { reasoning_effort_mode: "auto", supports_vision: false } },
  { id: "openai", label: "OpenAI (GPT-4o / o3)", base_url: "https://api.openai.com/v1", model: "gpt-4o-mini", reasoning: false, temp: 0.7, capabilities: { reasoning_effort_mode: "auto" } },
  { id: "bailian", label: "阿里云百炼 (Qwen)", base_url: "https://dashscope.aliyuncs.com/compatible-mode/v1", model: "qwen-plus", reasoning: false, temp: 0.7, capabilities: { reasoning_effort_mode: "auto" } },
  { id: "gemini", label: "Gemini (OpenAI 兼容)", base_url: "https://generativelanguage.googleapis.com/v1beta/openai", model: "gemini-2.5-flash", reasoning: false, temp: 0.7, capabilities: { reasoning_effort_mode: "openai", supports_vision: true } },
  { id: "openrouter", label: "OpenRouter 聚合", base_url: "https://openrouter.ai/api/v1", model: "anthropic/claude-sonnet-4", reasoning: false, temp: 0.7, capabilities: { reasoning_effort_mode: "auto" } },
  { id: "ollama", label: "本地 Ollama / vLLM", base_url: "http://127.0.0.1:11434/v1", model: "qwen2.5:14b", reasoning: false, temp: 0.7, capabilities: { reasoning_effort_mode: "omit" } },
  { id: "local", label: "自定义 OpenAI 中转", base_url: "http://127.0.0.1:8000/v1", model: "", reasoning: false, temp: 0.7, capabilities: { reasoning_effort_mode: "auto" } },
];

export const EFFORT_LABELS = {
  none: "关闭 (none)",
  low: "低 (low)",
  medium: "中 (medium)",
  high: "高 (high)",
  max: "最大 (max)",
};

export const TRIGGER_LABELS = {
  at_mention: "@我",
  name_mention: "提到我名",
  followup: "接话",
  poke: "戳一戳",
  private_dm: "私聊",
  web_chat: "网页",
  heartflow_tick: "旧版巡检（已停用）",
  proactive: "自己起头",
  bili_done: "视频看完",
  sleep_consolidate: "睡眠整合",
  self_evolve: "证据复盘",
  autonomy: "自主活动",
  "autonomy:explore": "自主探索",
  "autonomy:incubate": "反刍群聊余温",
  "autonomy:proactive": "自主冒泡",
  "autonomy:self_evolve": "证据复盘",
  comment_mention: "评论区@我",
  comment_reply: "评论区回复",
  channel_dm: "平台私信",
};

export function triggerLabel(v) {
  const k = String(v || "");
  return TRIGGER_LABELS[k] || k || "-";
}

export const ROLE_META = [
  ["planner", "主聊天模型 (Planner)", "负责日常聊天、理解上下文、调用工具并直接回复。"],
  ["consolidator", "记忆整理模型 (Consolidator)", "后台按线程整理原子事件、人物事实并纠正长期记忆；不负责上下文压缩。"],
  ["vision", "看图模型 (Vision)", "读取群聊里的图片/动图，或应主脑要求放大细看细节。"],
];

export const KNOB_GROUPS = [
  {
    title: "主脑直出 · 防复读与热窗口",
    fields: [
      ["heartflow.planner_temperature", "主脑 Planner 温度 (非思考模式生效，0~1.5)", "number", 1.0],
      ["heartflow.planner_top_p", "主脑 Planner top_p（可选，留空跟随模型默认）", "nullable_number", ""],
      [
        "heartflow.planner_reasoning_effort",
        "主脑对话思考强度 (留空跟随模型配置默认)",
        "select",
        "",
        [
          ["", "跟随模型配置默认（推荐）"],
          ["none", "关闭 (none)"],
          ["low", "低 (low)"],
          ["high", "高 (high)"],
          ["max", "最大 (max)"],
        ],
      ],
      ["heartflow.repeater_enabled", "0-Token 复读机", "bool", true],
      ["heartflow.repeater_probability", "复读概率 (0~1)", "number", 0.3],
      ["heartflow.repeater_cooldown_sec", "复读冷却 (秒)", "number", 120],
      ["heartflow.pingpong_cooldown_sec", "Bot 互接统计窗口 (秒)", "number", 600],
      ["heartflow.hot_session_enabled", "短期热窗口多轮会话（保留思路与工具结果 + 两级压缩）", "bool", true],
      ["heartflow.hot_session_ttl_sec", "热窗口冷场超时 (秒，默认7200适配DeepSeek长缓存)", "number", 7200],
      ["heartflow.hot_session_stale_cache_idle_sec", "短缓存模型提前换窗 (秒，0关闭；OpenAI/Claude可设360)", "number", 0],
      ["heartflow.hot_session_max_tokens", "热窗口单窗上限 (tok，70%微压缩 / 100%换窗)", "number", 50000],
      ["heartflow.hot_session_max_turns", "可选轮数上限（0=不限，仅按token与冷场结束）", "number", 0],
      ["heartflow.hot_session_group_topic_gap_sec", "群聊跨场换窗静默阈值 (秒，默认1800；0关闭，最小300)", "number", 1800],
      ["heartflow.hot_session_group_topic_gap_min_turns", "群聊换窗所需最少累计轮数 (默认6)", "number", 6],
    ],
  },
  {
    title: "记忆分池与上下文压缩",
    fields: [
      ["memory.max_v2_recall", "事件记忆召回上限（1~8）", "number", 5],
      [
        "memory.consolidator_reasoning_effort",
        "后台记忆整编思考强度 (consolidator)",
        "select",
        "high",
        [
          ["", "跟随整编模型默认"],
          ["none", "关闭 (none)"],
          ["low", "低 (low)"],
          ["high", "高 (high · 推荐)"],
          ["max", "最大 (max)"],
        ],
      ],
      ["memory.recall_topic_cap", "同题材最多注入（条）", "number", 2],
      ["memory.rank_w_relevance", "排序权重 · 相关性", "number", 0.45],
      ["memory.rank_w_importance", "排序权重 · 重要性", "number", 0.25],
      ["memory.rank_w_strength", "排序权重 · 强度", "number", 0.15],
      ["memory.rank_w_recency", "排序权重 · 新鲜度", "number", 0.10],
      ["memory.max_active_self_notes", "活跃 SelfNote 上限", "number", 6],
      [
        "memory.private_self_policy",
        "私域素材能否进全局自我层",
        "select",
        "abstracted",
        [
          ["abstracted", "脱敏（推荐）"],
          ["isolated", "完全隔离"],
          ["open", "放行"],
        ],
      ],
      ["memory.thread_idle_close_sec", "话题静默收口 (秒)", "number", 480],
      ["memory.supersede_window_sec", "事实覆盖窗口 (秒)", "number", 7200],
      ["memory.group_max_verbatim_messages", "群聊原文触发压缩上限 (条)", "number", 120],
      ["memory.group_keep_verbatim_messages", "群聊压缩后保留原文 (条)", "number", 64],
    ],
  },
  {
    title: "视觉理解与表情包策略",
    fields: [
      [
        "plugins.vision.reasoning_effort",
        "视觉理解思考强度",
        "select",
        "high",
        [
          ["", "跟随视觉模型默认"],
          ["none", "关闭 (none)"],
          ["low", "低 (low)"],
          ["high", "高 (high · 推荐)"],
          ["max", "最大 (max)"],
        ],
      ],
      ["plugins.vision.multimodal_tool_output", "工具返回直塞原图（需主脑网关支持多模态 tool 消息）", "bool", true],
      ["plugins.vision.first_pass_edge_px", "视觉首轮分辨率 (px)", "number", 1536],
      ["plugins.vision.tall_edge_px", "长截图首轮分辨率 (px)", "number", 2560],
      ["plugins.vision.tall_aspect", "长截图判定高宽比", "number", 1.9],
      ["plugins.vision.detail_max_tokens", "细看输出上限（实际夹取 1200~2048；重试 800）", "number", 2048],
      ["plugins.vision.cache_max_files", "图片缓存上限 (张)", "number", 200],
      ["plugins.memes.cooldown_turns", "配图冷却 (轮)", "number", 1],
      ["plugins.memes.max_library_size", "表情库上限 (张)", "number", 350],
    ],
  },
  {
    title: "自主节奏与拟真延迟",
    fields: [
      ["autonomy.proactive_min_idle_sec", "主动插话冷场门槛 (秒)", "number", 1800],
      [
        "autonomy.explore_reasoning_effort",
        "自主探索 / 反刍思考强度",
        "select",
        "",
        [
          ["", "跟随主脑模型默认（推荐）"],
          ["none", "关闭 (none)"],
          ["low", "低 (low)"],
          ["high", "高 (high)"],
          ["max", "最大 (max)"],
        ],
      ],
      [
        "autonomy.sleep_reasoning_effort",
        "睡眠期 SELF.md 整合思考强度",
        "select",
        "high",
        [
          ["", "跟随模型默认"],
          ["none", "关闭 (none)"],
          ["low", "低 (low)"],
          ["high", "高 (high · 推荐)"],
          ["max", "最大 (max · 深度思考)"],
        ],
      ],
      ["guard.typing_delay_min_ms", "打字延迟下限 (ms)", "number", 1600],
      ["guard.typing_delay_max_ms", "打字延迟上限 (ms)", "number", 3800],
      ["guard.split_delay_min_ms", "拆气泡下限 (ms)", "number", 1400],
      ["guard.split_delay_max_ms", "拆气泡上限 (ms)", "number", 2800],
    ],
  },
];


export const STAGE_LABELS = {
  planner: "① 主脑 Planner",
  vision_first_pass: "② 图片速记",
  vision_read: "③ 放大重读",
  consolidator: "④ 记忆整编",
  compaction_diary: "⑤ 日记压缩",
  autonomy: "⑥ 自主探索",
  constitution_gate: "⑦ 宪法审校",
};

export const STAGE_TO_PROMPT_KEY = {
  planner: "planner_rules",
  vision_first_pass: "vision_first_pass",
  vision_read: "vision_detail_scene",
  consolidator: "consolidator_side_products",
  compaction_diary: "compaction_diary",
  autonomy: "autonomy_system",
  constitution_gate: "constitution_gate",
};

// 8 个一级入口（4 组：工作台 / 聊天通道 / 角色与记忆 / 系统与扩展）
export const PAGE_CODES = {
  home: "00",
  chat: "01",
  channels: "02",
  persona: "03",
  memory: "04",
  brain: "05",
  extensions: "06",
  debug: "07",
};

export const PAGE_TITLES = {
  home: "总览",
  chat: "对话",
  channels: "聊天通道",
  persona: "人设与自我",
  memory: "记忆与成长",
  brain: "模型与提示词",
  extensions: "插件与能力",
  debug: "调用与日志",
};

// 全站导航严格 2 层：一级入口 → 顶栏一行平铺二级 Tab（home / chat 无二级）。
// 扁平结构 { page: Array<[tabId, label]> }，不再有 children 嵌套（旧版三级套娃已删除）。
export const WORKSPACE_SUBTABS = {
  home: [],
  chat: [],
  channels: [
    ["hub", "多平台总览 & 审阅箱"],
    ["qq", "QQ 接入与风控"],
    ["bilibili", "B 站接入"],
  ],
  persona: [
    ["identity", "基础人设"],
    ["self_model", "自我认知"],
    ["voice", "说话风格"],
    ["self_notes", "临时自我笔记"],
  ],
  memory: [
    ["units", "记忆列表"],
    ["persons", "认识的人"],
    ["diaries", "长对话摘要"],
    ["routes", "入库记录"],
    ["growth", "成长与技能"],
  ],
  brain: [
    ["routing", "模型分工与节奏"],
    ["models", "模型服务商 (API Key)"],
    ["prompts", "系统提示词"],
    ["autonomy", "自主活动与待办"],
    ["knobs", "高级参数"],
  ],
  extensions: [
    ["plugins", "插件"],
    ["network", "联网与梗库"],
    ["memes", "表情包图库"],
    ["mcp", "MCP 工具扩展"],
  ],
  debug: [
    ["flow", "模型调用透视"],
    ["live", "状态与手动触发"],
    ["traces", "思考轨迹与日志"],
    ["raw", "原始状态 JSON"],
  ],
};

export const PAGE_DEFAULT_TAB = {
  home: "",
  chat: "",
  channels: "hub",
  persona: "identity",
  memory: "units",
  brain: "routing",
  extensions: "plugins",
  debug: "flow",
};

/** 每个一级入口对应的 state 字段（顶栏高亮 / 写回都走这里）。 */
export const TAB_FIELDS = {
  channels: "channelsTab",
  persona: "personaTab",
  memory: "memTab",
  brain: "brainTab",
  extensions: "extTab",
  debug: "debugTab",
};

export function selectedSubtabFor(st, page = st.page) {
  const field = TAB_FIELDS[page];
  return field ? String(st[field] || "") : "";
}

export function setSubtabFor(st, page, tab) {
  const field = TAB_FIELDS[page];
  if (!field) return;
  const tabs = WORKSPACE_SUBTABS[page] || [];
  const valid = tabs.some(([id]) => id === tab) ? tab : PAGE_DEFAULT_TAB[page] || (tabs[0] && tabs[0][0]) || "";
  st[field] = valid;
}

/**
 * 统一路由解析：所有历史 hash / 旧 navigate() / 后端 nav_target 都在这里无感落到新位置。
 * 返回值对规范路由再次调用严格幂等（见 tests/test_frontend_refactor_contracts.py）。
 */
export function resolveRoute(rawPage, rawSub = "") {
  const key = String(rawPage || "home").trim() || "home";
  let page = key;
  let sub = String(rawSub || "").trim();

  // ---- 一级别名（旧页面名 → 新一级入口） ----
  if (key === "terminal" || key === "dashboard") {
    page = "home";
  } else if (key === "overview") {
    page = "debug";
    sub = sub || "live";
  } else if (key === "logs") {
    page = "debug";
    sub = sub || "traces";
  } else if (key === "flow") {
    page = "debug";
    sub = sub || "flow";
  } else if (key === "prompts") {
    if (sub === "flow") {
      page = "debug";
    } else {
      page = "brain";
      sub = !sub || sub === "studio" ? "prompts" : sub;
    }
  } else if (key === "models") {
    page = "brain";
    sub = sub || "models";
  } else if (key === "bindings") {
    page = "brain";
    sub = sub || "routing";
  } else if (key === "personas") {
    page = "persona";
    sub = sub || "identity";
  } else if (key === "qq") {
    page = "channels";
    sub = sub || "qq";
  } else if (key === "plugins") {
    page = "extensions";
    sub = sub || "plugins";
  }

  // ---- 二级重映射（平台/插件解耦、人设从记忆里独立） ----
  if (page === "channels") {
    if (sub === "overview") {
      page = "extensions";
      sub = "plugins";
    } else if (sub === "network") {
      page = "extensions";
      sub = "network";
    } else if (sub === "media") {
      page = "extensions";
      sub = "memes";
    } else if (sub === "mcp") {
      page = "extensions";
      sub = "mcp";
    }
  } else if (page === "extensions") {
    if (sub === "overview") sub = "plugins";
    else if (sub === "media") sub = "memes";
  } else if (page === "memory") {
    if (["identity", "self_model", "voice", "self_notes"].includes(sub)) {
      page = "persona";
    }
  }

  if (!PAGE_TITLES[page]) {
    return ["home", ""];
  }
  const tabs = WORKSPACE_SUBTABS[page] || [];
  if (!tabs.length) return [page, ""];
  if (!tabs.some(([id]) => id === sub)) sub = PAGE_DEFAULT_TAB[page] || tabs[0][0];
  return [page, sub];
}

// 旧 hash 别名（保留导出：外部脚本/旧代码仍可能引用；navigate 内部已改用 resolveRoute）
export const PAGE_ALIASES = {
  terminal: "home",
  dashboard: "home",
  overview: "debug",
  logs: "debug",
  flow: "debug",
  prompts: "brain",
  models: "brain",
  bindings: "brain",
  persona: "persona",
  personas: "persona",
  qq: "channels",
  plugins: "extensions",
};

export const state = {
  page: "home",
  debugTab: "flow",        // flow | live | traces | raw
  brainTab: "routing",     // routing | models | prompts | autonomy | knobs
  promptsTab: "studio",    // kept for backward compatibility
  personaTab: "identity",  // identity | self_model | voice | self_notes
  selfModelPreview: true,
  lastSleepResult: null,
  memTab: "units",         // units | persons | diaries | routes | growth
  channelsTab: "hub",      // hub | qq | bilibili
  extTab: "plugins",       // plugins | network | memes | mcp
  pendingProposalsCount: 0,
  pendingOutboxCount: 0,
  mcpConnectedCount: 0,
  outboxStatusFilter: "pending",
  outboxPlatformFilter: "",
  growthProposalFilter: "pending",
  debugDrawerOpen: false,
  lastDebugAction: null,
  activePromptKey: "__assembled__",
  promptFilter: "",
  showDefaultDiff: false,
  assembledTab: "planner_chat",
  flowStageFilter: "",
  activeFlowTurnId: "",
  homeFlowFilter: "all",
  memViewMode: "preview",   // preview | edit | split
  memPreviewText: "",
  memEditable: false,
  memRoutePoolFilter: "",
  memFilters: { category: "", status: "active", visibility: "", stream: "", offset: 0 },
  personaPreview: false,
  streamFilter: "",
  streamTypeFilter: "all",  // all | group | private | web
  expFilter: "",
  memeFilter: "",
  logLevelFilter: "all",
  logQuery: "",
  livePaused: false,
  branding: null,
  brain: null,
  appCfg: null,
  modelsCfg: null,
  usage: null,
  streams: [],
  activeStreamId: "web:main",
  chatDiaryExpanded: false,
  chatTracesExpanded: false,
  currentMemRef: "",
  currentPersonId: "",
  personsCache: {},
  memPane: "md",            // md | facts
  memResizeHandler: null,
  memSeq: 0,
  memPersonSeq: 0,
  lastAutonomyResult: null,
  probeResult: null,
  qqEngineInfo: null,
  qqEngineViewMode: "",
  qqDoctorResult: null,
  _qqQrTimer: null,
  biliQrKey: "",
  biliQrImg: "",
  biliQrSvg: "",
  biliQrMsg: "",
  _biliPollTimer: null,
  liveEvents: [],
  onboardingStep: 0,
};
