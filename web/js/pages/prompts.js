import { esc } from "../../md.js";
import { $, api, fmtTime, toast } from "../api.js";
import { STAGE_LABELS, state, triggerLabel } from "../state.js";
import { renderFlowStepCard, renderTurnDetailHtml, renderTurnRowHtml } from "../flow_viewer.js?v=171";

const PROMPT_STAGE_TEXT = {
  persona_core: "① 主脑 Planner · 核心人格",
  planner_rules: "① 主脑 Planner · 说话标尺",
  planner_format: "① 主脑 Planner · 输出协议",
  vision_first_pass: "② 图片速记 · 按需批量/长图即时",
  vision_batch_system: "② 图片速记 · 批量首轮速记",
  vision_detail_scene: "③ 放大重读 · 精细视觉",
  vision_ocr: "③ 放大重读 · 纯文字 OCR",
  consolidator_core: "③ 记忆整编 · 主干字段与槽位",
  consolidator_side_products: "④ 记忆整编 · 人物与纠错",
  compaction_diary: "⑤ 日记压缩 · 第一人称经历",
  autonomy_system: "⑥ 自主探索 · 冲浪与分享",
  reflection_interact: "④ 自主与反思 · 互动后证据复盘",
  reflection_sleep_public: "④ 自主与反思 · 睡眠期公开 SELF.md",
  reflection_sleep_private: "④ 自主与反思 · 睡眠期私聊体会",
  growth_critic: "⑤ 审核与辅助 · 成长提案对抗审稿",
  bilibili_video_summary: "⑤ 审核与辅助 · B 站视频要点备忘",
  constitution_gate: "⑦ 宪法审校 · 人格演化",
};

// 5 大分组（与后端 PromptSpec.group 对齐）：① 主脑对话 / ② 视觉看图 / ③ 记忆与日记 / ④ 自主与反思演化 / ⑤ 审核与辅助
const PROMPT_GROUPS = [
  { id: "planner", title: "① 主脑对话", hint: "日常群聊/私聊/网页 messages[0] 的静态前缀" },
  { id: "vision", title: "② 视觉看图", hint: "入站速记、批量速记、放大重读与 OCR" },
  { id: "memory", title: "③ 记忆与日记", hint: "记忆整编与第一人称经历日记压缩" },
  { id: "autonomy", title: "④ 自主与反思演化", hint: "独处冲浪、互动后证据复盘、睡眠期自我编纂" },
  { id: "guard", title: "⑤ 审核与辅助", hint: "宪法审校、成长提案对抗审稿、B 站视频备忘" },
];

const SEG_SOURCE_BADGE = {
  editable_prompt: ["可编辑提示词", "accent"],
  dynamic_store: ["来自文件 / SELF.md", "gold"],
  auto_generated: ["自动生成", "green"],
};

function renderAssembledSegments(asm) {
  const segs = asm.segments || [];
  const total = Math.max(1, Number(asm.total_chars || 0));
  return segs
    .map((seg, i) => {
      const src = SEG_SOURCE_BADGE[seg.source_type] || [seg.source_type || "未知", ""];
      const pct = Math.min(100, Math.round((Number(seg.chars || 0) / total) * 100));
      const inactive = !seg.active;
      return `<div class="prompt-seg-card" style="border:1px solid var(--border,#2a2f3a);border-radius:10px;padding:10px 12px;margin-bottom:10px;${inactive ? "opacity:.62" : ""}">
        <div class="row-between" style="gap:8px;flex-wrap:wrap">
          <div class="row" style="gap:6px;flex-wrap:wrap">
            <span class="badge ${esc(src[1])}">${esc(src[0])}</span>
            <strong>${i + 1}. ${esc(seg.label || seg.id || "")}</strong>
            <code style="font-size:11px">${esc(seg.xml_section || "")}</code>
            ${inactive ? `<span class="badge">未启用·空</span>` : ""}
          </div>
          <div class="row" style="gap:6px;flex-wrap:wrap">
            <small>${Number(seg.chars || 0)} 字 · ${pct}%</small>
            ${seg.prompt_key ? `<button class="btn small" data-jump-prompt="${esc(seg.prompt_key)}">✏️ 去编辑</button>` : ""}
            ${seg.nav_target ? `<button class="btn small" data-nav-target="${esc(seg.nav_target)}">↗ 去查看</button>` : ""}
          </div>
        </div>
        <div style="height:5px;border-radius:3px;background:rgba(127,127,127,.18);margin:8px 0"><div style="height:5px;border-radius:3px;width:${pct}%;background:var(--accent,#5b8def)"></div></div>
        ${seg.note ? `<small style="color:var(--muted)">${esc(seg.note)}</small>` : ""}
        <details class="flow-msg-box" ${inactive ? "" : "open"} style="margin-top:6px">
          <summary><span><small>当前生效原文 · ${Number(seg.chars || 0)} 字</small></span></summary>
          <pre class="flow-msg-pre">${esc(seg.content || "（空）")}</pre>
        </details>
      </div>`;
    })
    .join("");
}

function renderAssembledHtml(assembled) {
  const asms = (assembled && assembled.assemblies) || [];
  const nudges = (assembled && assembled.runtime_nudges) || [];
  const tab = state.assembledTab || "planner_chat";
  const tabs = [
    ["planner_chat", "💬 主脑日常对话 System"],
    ["autonomy_explore", "🌊 自主探索 System"],
    ["nudges", "⚙️ 运行时兜底提示"],
  ];
  const tabHtml = tabs
    .map(([id, label]) => `<button class="btn small ${tab === id ? "primary" : ""}" data-assembled-tab="${id}">${label}</button>`)
    .join("");
  let content = "";
  if (tab === "nudges") {
    content = nudges.length
      ? nudges
          .map(
            (n, i) => `<div class="prompt-seg-card" style="border:1px solid var(--border,#2a2f3a);border-radius:10px;padding:10px 12px;margin-bottom:10px">
              <div class="row-between" style="gap:8px;flex-wrap:wrap">
                <strong>${esc(n.title || n.id || "")}</strong>
                <button class="btn small" data-copy-sel="#nudge-pre-${i}">📋 复制</button>
              </div>
              <small style="color:var(--muted)">何时触发：${esc(n.when || "")} · 来源：<code>${esc(n.source || "")}</code></small>
              <pre class="flow-msg-pre" id="nudge-pre-${i}">${esc(n.content || "")}</pre>
            </div>`,
          )
          .join("")
      : `<div class="empty-state">暂无运行时兜底提示。</div>`;
  } else {
    const asm = asms.find((x) => x.id === tab) || asms[0] || null;
    if (!asm) {
      content = `<div class="empty-state">暂无拼接数据。</div>`;
    } else {
      const segs = asm.segments || [];
      const activeCount = segs.filter((s) => s.active).length;
      content = `<div class="row" style="gap:8px;flex-wrap:wrap;margin-bottom:10px">
          <span class="rc-chip">总字数 ${Number(asm.total_chars || 0)}</span>
          <span class="rc-chip">约 ${Number(asm.approx_tokens || 0)} tokens</span>
          <span class="rc-chip accent">system_hash ${esc(asm.system_hash || "-")}</span>
          <span class="rc-chip">已启用 ${activeCount} / ${segs.length} 段</span>
          <button class="btn small" data-copy-sel="#assembled-full-text">📋 一键复制完整原文</button>
        </div>
        <p style="font-size:12px;color:var(--muted)">${esc(asm.description || "")}</p>
        ${renderAssembledSegments(asm)}
        <details class="flow-msg-box" style="margin-top:12px">
          <summary><span><strong>📄 查看字节级完整拼接原文（与实际发送给 API 的 messages[0].content 一字不差）</strong> <small>${Number(asm.total_chars || 0)} 字</small></span></summary>
          <pre class="flow-msg-pre" id="assembled-full-text">${esc(asm.full_text || "")}</pre>
        </details>`;
    }
  }
  return `<div class="row" style="gap:6px;flex-wrap:wrap;margin-bottom:10px">${tabHtml}</div>${content}`;
}

export async function renderPrompts(root, ctx = null, opts = {}) {
  const embeddedMode = opts && opts.embeddedMode ? String(opts.embeddedMode) : "";
  if (embeddedMode === "flow" || embeddedMode === "studio") {
    state.promptsTab = embeddedMode;
  }
  const [promptRes, flowRes] = await Promise.all([
    api("/api/config/prompts"),
    api(`/api/brain/llm_flows?limit=80${state.flowStageFilter ? `&stage=${encodeURIComponent(state.flowStageFilter)}` : ""}`),
  ]);
  const promptItems = ((promptRes && promptRes.items) || [])
    .map((it) => ({ ...it, stage: PROMPT_STAGE_TEXT[String(it.key || "")] || it.stage }));
  // 完整拼接透视（后端复用真实组装函数，与线上 messages[0] 字节一致）
  const assembled = (promptRes && promptRes.assembled) || { assemblies: [], runtime_nudges: [] };
  const overriddenCnt = promptItems.filter((it) => Boolean(it.overridden)).length;
  // 旧版提示词覆盖检测：识别仍停留在退役协议、科普早报 KPI 或废弃 V1 侧产物的覆盖。
  const legacyOverrides = promptItems.filter((it) => {
    if (!it.overridden) return false;
    const k = String(it.key || "");
    const c = String(it.content || "");
    if (["planner_format", "planner_rules"].includes(k)) {
      return c.includes("[T线程") || c.includes("used_memory_ids") || c.includes("reply_plans") || c.includes("只输出单个紧凑 JSON");
    }
    if (k === "autonomy_system") {
      return c.includes("优先看真正长见识") || c.includes("used_self_note_ids");
    }
    if (k === "consolidator_side_products") {
      return c.includes("style_pairs") || c.includes("feedback_lesson");
    }
    return false;
  });
  if ($("nav-prompt-count")) $("nav-prompt-count").textContent = overriddenCnt ? `${overriddenCnt}改` : String(promptItems.length || "");

  const pipeline = (flowRes && flowRes.pipeline) || [];
  const turns = ((flowRes && flowRes.turns) || [])
    .map((t) => ({
      ...t,
      steps: t.steps || [],
      stages: t.stages || [],
    }))
    .filter((t) => t.steps.length > 0);
  const flowWarnings = (flowRes && flowRes.warnings) || [];
  const totalBuffered = turns.reduce((n, t) => n + (t.steps || []).length, 0);

  if (
    state.activePromptKey !== "__assembled__" &&
    !promptItems.find((x) => x.key === state.activePromptKey) &&
    promptItems.length
  ) {
    // 首次进入默认展示「完整拼接总览」：一眼看清最终发给 Bot 的完整系统前缀。
    state.activePromptKey = "__assembled__";
  }
  if (!turns.find((t) => t.turn_id === state.activeFlowTurnId) && turns.length) {
    state.activeFlowTurnId = turns[0].turn_id;
  }

  let bodyHtml = "";
  if (state.promptsTab === "flow") {
    const chatNodes = pipeline.filter((n) => n.group === "chat");
    const sideNodes = pipeline.filter((n) => n.group !== "chat");
    const renderNode = (n) => {
      const isActive = state.flowStageFilter === n.id;
      const firstPrompt = (n.prompt_keys || [])[0] || "";
      return `<div class="flow-node ${n.enabled ? "" : "off"} ${isActive ? "active-filter" : ""}">
        <div class="flow-node-top">
          <strong>${esc(STAGE_LABELS[n.id] || n.step)}</strong>
          <span class="badge ${n.enabled ? "green" : ""}">${n.enabled ? `${n.recent_count || 0}次` : "关闭"}</span>
        </div>
        <div class="flow-node-meta">
          <span class="rc-chip">${esc(n.model || "未绑模型")}</span>
          <span class="rc-chip">${esc(n.role)}</span>
        </div>
        <p class="flow-node-desc">${esc(n.summary)}</p>
        <div class="flow-node-actions">
          <button class="btn small ${isActive ? "primary" : ""}" data-flow-filter="${esc(n.id)}">${isActive ? "✓ 已筛选" : "只看此步"}</button>
          ${firstPrompt ? `<button class="btn small" data-jump-prompt="${esc(firstPrompt)}">✏️ 提示词</button>` : ""}
        </div>
      </div>`;
    };
    const chatChainHtml = chatNodes.map((n, i) => (i > 0 ? `<div class="flow-arrow">→</div>` : "") + renderNode(n)).join("");
    const sideChainHtml = sideNodes.map((n) => renderNode(n)).join("");

    const activeTurn = turns.find((t) => t.turn_id === state.activeFlowTurnId) || turns[0] || null;
    const turnListHtml = turns.length
      ? turns
          .map((t) => renderTurnRowHtml(t, { active: Boolean(activeTurn && t.turn_id === activeTurn.turn_id) }))
          .join("")
      : `<div class="empty-state">本进程启动后尚未产生模型调用；发一句话或等 QQ 群触发后，可在此查看请求快照、模型返回的思考内容（若有）与返回（超长文本会截断、图片只保留摘要）。</div>`;

    const activeDetailHtml = renderTurnDetailHtml(activeTurn);

    const warnBannerHtml = flowWarnings.length
      ? flowWarnings
          .map(
            (w) => `<div class="flow-warn-banner">
              <div><strong>⚠️ 提示词覆盖提醒</strong> · ${esc(w.message || "")}</div>
              ${w.prompt_key ? `<button class="btn small" data-jump-prompt="${esc(w.prompt_key)}">去查看 ${esc(w.prompt_key)}</button>` : ""}
            </div>`,
          )
          .join("")
      : "";

    bodyHtml = `
      <section class="panel" style="margin-bottom:16px">
        <div class="panel-header">
          <div><h2>🗺️ 全链路模型调用拓扑（单脑直出）</h2><small>已缓存最近 ${totalBuffered} 次模型调用记录 · 点击节点筛选或直达提示词</small></div>
          <div class="row">
            ${state.flowStageFilter ? `<button class="btn small" id="flow-clear-filter">显示全部阶段</button>` : ""}
            <button class="btn small" id="flow-refresh-btn">↻ 刷新链路</button>
            <button class="btn small danger" id="flow-clear-btn">清空记录</button>
          </div>
        </div>
        <div class="panel-body">
          ${warnBannerHtml}
          <div style="font-size:12px;color:var(--muted);margin-bottom:6px">实时对话主链路（入站 → 主脑直出）</div>
          <div class="flow-chain" style="margin-bottom:12px">${chatChainHtml}</div>
          <div style="font-size:12px;color:var(--muted);margin-bottom:6px">视觉、后台记忆与自主复盘旁路</div>
          <div class="flow-chain">${sideChainHtml}</div>
        </div>
      </section>

      <div class="flow-split">
        <section class="panel">
          <div class="panel-header">
            <h3>最近回合 / 任务 (${turns.length})</h3>
            <small>${state.flowStageFilter ? esc(STAGE_LABELS[state.flowStageFilter] || state.flowStageFilter) : "全部"}</small>
          </div>
          <div class="panel-body">
            <div class="list-stack" style="max-height:680px">${turnListHtml}</div>
          </div>
        </section>

        <section class="panel">
          <div class="panel-header">
            <h3>🔍 发给模型的请求快照与返回结果</h3>
            <small>System 默认折叠；超长文本会截断、图片只显示摘要，点击任意块展开快照</small>
          </div>
          <div class="panel-body" style="max-height:700px;overflow-y:auto">${activeDetailHtml}</div>
        </section>
      </div>
    `;
  } else {
    const kw = (state.promptFilter || "").trim().toLowerCase();
    const filteredPrompts = kw
      ? promptItems.filter((it) => `${it.stage} ${it.title} ${it.key} ${it.role} ${it.description}`.toLowerCase().includes(kw))
      : promptItems;
    const isAssembled = state.activePromptKey === "__assembled__";
    const active = isAssembled ? null : promptItems.find((it) => it.key === state.activePromptKey) || filteredPrompts[0] || null;

    const renderNavItem = (it) => {
      const isSel = active && it.key === active.key;
      return `<button class="prompt-nav-item ${isSel ? "active" : ""}" data-prompt-key="${esc(it.key)}">
          <div class="row-between">
            <strong>${esc(it.stage)}</strong>
            ${it.overridden ? `<span class="badge amber">已自定义</span>` : `<span class="badge">${esc(it.role)}</span>`}
          </div>
          <small>${esc(it.title)}</small>
        </button>`;
    };
    const knownGroups = new Set(PROMPT_GROUPS.map((g) => g.id));
    const groupedHtml = PROMPT_GROUPS.map((g) => {
      const items = filteredPrompts.filter((it) => (it.group || "planner") === g.id);
      if (!items.length) return "";
      return `<div class="prompt-group-head" style="margin:10px 0 4px">
          <div class="row-between"><strong style="font-size:12px">${esc(g.title)}</strong><span class="badge">${items.length}</span></div>
          <small style="color:var(--muted);font-size:11px">${esc(g.hint)}</small>
        </div>${items.map(renderNavItem).join("")}`;
    }).join("");
    const otherItems = filteredPrompts.filter((it) => !knownGroups.has(it.group || "planner"));
    const listHtml = groupedHtml + otherItems.map(renderNavItem).join("");
    const assembledNav = `<button class="prompt-nav-item ${isAssembled ? "active" : ""}" data-prompt-key="__assembled__" style="border:1px solid var(--accent,#5b8def);margin-bottom:10px">
        <div class="row-between">
          <strong>🧩 完整拼接总览（最终发给 Bot）</strong>
          <span class="badge accent">${(assembled.assemblies || []).length} 份</span>
        </div>
        <small>分段积木 + 字节级原文 · 一眼看清 messages[0] 到底长什么样</small>
      </button>`;

    const editorHtml = isAssembled
      ? renderAssembledHtml(assembled)
      : active
      ? `
        <div class="row-between" style="margin-bottom:8px;flex-wrap:wrap;gap:8px">
          <div>
            <h3 style="margin:0">${esc(active.stage)} · ${esc(active.title)}</h3>
            <small>Key: <code>${esc(active.key)}</code> · 脑区: <code>${esc(active.role)}</code> · ${esc(active.description)}</small>
          </div>
          <div class="row">
            <button class="btn small" id="prompt-view-flow">🔬 查看此阶段调用</button>
            ${!active.is_persona_file ? `<button class="btn small" id="prompt-toggle-default">${state.showDefaultDiff ? "隐藏内置默认" : "👀 对比内置默认"}</button>` : ""}
            ${!active.is_persona_file && active.overridden ? `<button class="btn small warn" id="prompt-reset-one">↺ 恢复默认</button>` : ""}
            <button class="btn small primary" id="prompt-save-btn">💾 热保存 (Ctrl+S)</button>
          </div>
        </div>
        ${(active.placeholders || []).length ? `<div class="flow-node-meta" style="margin-bottom:8px"><span>可用占位符（点击复制）：</span>${active.placeholders.map((ph) => `<button type="button" class="rc-chip accent" style="cursor:pointer" data-copy-ph="{${esc(ph)}}">{${esc(ph)}}</button>`).join("")}</div>` : ""}
        ${active.caution ? `<div class="alert-box info" style="margin-bottom:10px;font-size:12px">💡 ${esc(active.caution)}</div>` : ""}
        <textarea id="prompt-editor-ta" class="code" style="width:100%;min-height:430px">${esc(active.content || "")}</textarea>
        ${
          state.showDefaultDiff && !active.is_persona_file
            ? `<details class="flow-msg-box" open style="margin-top:10px">
                <summary><span><strong>内置默认原文</strong> <small>${(active.default_text || "").length} 字</small></span></summary>
                <pre class="flow-msg-pre">${esc(active.default_text || "")}</pre>
              </details>`
            : ""
        }
      `
      : `<div class="empty-state">暂无匹配的提示词条目。</div>`;

    const legacyBanner = legacyOverrides.length
      ? `<div class="alert-box warn" id="prompt-legacy-banner" style="margin-bottom:10px;display:flex;align-items:center;justify-content:space-between;gap:10px">
          <span>⚠ 检测到 ${legacyOverrides.length} 份旧版覆盖仍写着 <code>[T线程</code> / <code>used_memory_ids</code> / <code>reply_plans</code> 等已退役协议，可能污染新一轮提示词。</span>
          <button class="btn small warn" id="prompt-reset-legacy" type="button">一键恢复默认</button>
        </div>`
      : "";
    bodyHtml = `${legacyBanner}
      <div class="prompt-studio-split">
        <section class="panel">
          <div class="panel-header">
            <div><h3>可编辑提示词 (${promptItems.length})</h3><small>已自定义 ${overriddenCnt} 项 · 写入 config/prompts.yaml</small></div>
          </div>
          <div class="panel-body">
            <div class="row" style="margin-bottom:10px">
              <input id="prompt-search-inp" placeholder="搜索阶段 / 提示词..." value="${esc(state.promptFilter)}" style="flex:1;padding:6px 10px;font-size:12px" />
              ${overriddenCnt > 0 ? `<button class="btn small danger" id="prompt-reset-all">全恢复</button>` : ""}
            </div>
            ${assembledNav}
            <div class="list-stack" style="max-height:600px">${listHtml}</div>
          </div>
        </section>

        <section class="panel">
          <div class="panel-header">
            <h3>${isAssembled ? "🧩 完整拼接总览（最终发给 Bot）" : "📝 提示词热编辑工作台"}</h3>
            <small>${isAssembled ? "分段积木按真实拼接顺序排列；原文与线上 messages[0] 字节一致" : "保存后下一轮立即生效，无需重启后端"}</small>
          </div>
          <div class="panel-body">${editorHtml}</div>
        </section>
      </div>
    `;
  }

  const headerAndTabs = embeddedMode
    ? ""
    : `<div class="page-heading">
        <div>
          <h1>提示词与模型调用</h1>
          <p>查看主脑 Planner、视觉与后台记忆模型的真实上下文、思考链和输出；支持在线热修改当前 ${promptItems.length} 份生效提示词。</p>
        </div>
      </div>
      <div class="subtabs">
        <button class="subtab ${state.promptsTab === "flow" ? "active" : ""}" id="tab-prompts-flow">模型调用全流程 <span class="tab-num">${totalBuffered}</span></button>
        <button class="subtab ${state.promptsTab === "studio" ? "active" : ""}" id="tab-prompts-studio">提示词编辑 <span class="tab-num">${promptItems.length}${overriddenCnt ? ` · ${overriddenCnt}改` : ""}</span></button>
      </div>`;

  root.innerHTML = `${headerAndTabs}${bodyHtml}`;

  if ($("tab-prompts-flow")) {
    $("tab-prompts-flow").onclick = () => {
      state.promptsTab = "flow";
      renderPrompts(root, ctx, opts);
    };
  }
  if ($("tab-prompts-studio")) {
    $("tab-prompts-studio").onclick = () => {
      state.promptsTab = "studio";
      renderPrompts(root, ctx, opts);
    };
  }

  root.querySelectorAll("[data-jump-prompt]").forEach((btn) => {
    btn.onclick = () => {
      state.activePromptKey = btn.dataset.jumpPrompt;
      state.showDefaultDiff = false;
      if (ctx && ctx.navigate) {
        ctx.navigate("brain", "prompts");
      } else {
        state.promptsTab = "studio";
        renderPrompts(root, ctx, opts);
      }
    };
  });
  root.querySelectorAll("[data-copy-ph]").forEach((btn) => {
    btn.onclick = async () => {
      try {
        await navigator.clipboard.writeText(btn.dataset.copyPh);
        toast(`已复制占位符 ${btn.dataset.copyPh}`);
      } catch {
        toast(btn.dataset.copyPh);
      }
    };
  });
  root.querySelectorAll("[data-assembled-tab]").forEach((btn) => {
    btn.onclick = () => {
      state.assembledTab = btn.dataset.assembledTab;
      renderPrompts(root, ctx, opts);
    };
  });
  root.querySelectorAll("[data-copy-sel]").forEach((btn) => {
    btn.onclick = async () => {
      const el = root.querySelector(String(btn.dataset.copySel || ""));
      const txt = el ? el.textContent || "" : "";
      try {
        await navigator.clipboard.writeText(txt);
        toast("已复制完整原文");
      } catch {
        toast("复制失败，请手动选择文本复制");
      }
    };
  });
  root.querySelectorAll("[data-nav-target]").forEach((btn) => {
    btn.onclick = () => {
      const [pg, tab] = String(btn.dataset.navTarget || "").split(":");
      if (ctx && ctx.navigate && pg) ctx.navigate(pg, tab || "");
    };
  });
  root.querySelectorAll("[data-flow-filter]").forEach((btn) => {
    btn.onclick = () => {
      const st = btn.dataset.flowFilter;
      state.flowStageFilter = state.flowStageFilter === st ? "" : st;
      state.activeFlowTurnId = "";
      renderPrompts(root, ctx, opts);
    };
  });
  root.querySelectorAll("[data-flow-turn]").forEach((btn) => {
    btn.onclick = () => {
      state.activeFlowTurnId = btn.dataset.flowTurn;
      renderPrompts(root, ctx, opts);
    };
  });
  if ($("flow-clear-filter")) {
    $("flow-clear-filter").onclick = () => {
      state.flowStageFilter = "";
      state.activeFlowTurnId = "";
      renderPrompts(root, ctx, opts);
    };
  }
  if ($("flow-refresh-btn")) $("flow-refresh-btn").onclick = () => renderPrompts(root, ctx, opts);
  if ($("flow-clear-btn")) {
    $("flow-clear-btn").onclick = async () => {
      await api("/api/brain/llm_flows/clear", { method: "POST" });
      state.activeFlowTurnId = "";
      toast("已清空内存中的调用记录");
      renderPrompts(root, ctx, opts);
    };
  }
  root.querySelectorAll("[data-prompt-key]").forEach((btn) => {
    btn.onclick = () => {
      state.activePromptKey = btn.dataset.promptKey;
      state.showDefaultDiff = false;
      renderPrompts(root, ctx, opts);
    };
  });
  if ($("prompt-search-inp")) {
    $("prompt-search-inp").oninput = (e) => {
      state.promptFilter = e.target.value;
      renderPrompts(root, ctx, opts);
    };
  }
  if ($("prompt-toggle-default")) {
    $("prompt-toggle-default").onclick = () => {
      state.showDefaultDiff = !state.showDefaultDiff;
      renderPrompts(root, ctx, opts);
    };
  }
  if ($("prompt-view-flow")) {
    $("prompt-view-flow").onclick = () => {
      const cur = promptItems.find((x) => x.key === state.activePromptKey);
      state.flowStageFilter = cur && cur.stage_id !== "persona" ? cur.stage_id : "";
      if (ctx && ctx.navigate) {
        ctx.navigate("debug", "flow");
      } else {
        state.promptsTab = "flow";
        renderPrompts(root, ctx, opts);
      }
    };
  }
  if ($("prompt-save-btn")) {
    const doSave = async () => {
      const ta = $("prompt-editor-ta");
      if (!ta) return;
      await api(`/api/config/prompts/${encodeURIComponent(state.activePromptKey)}`, {
        method: "PUT",
        body: JSON.stringify({ content: ta.value }),
      });
      toast(`已热保存提示词：${state.activePromptKey}`);
      renderPrompts(root, ctx, opts);
    };
    $("prompt-save-btn").onclick = doSave;
    const ta = $("prompt-editor-ta");
    if (ta) {
      ta.onkeydown = (e) => {
        if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s") {
          e.preventDefault();
          doSave();
        }
      };
    }
  }
  if ($("prompt-reset-one")) {
    $("prompt-reset-one").onclick = async () => {
      await api(`/api/config/prompts/${encodeURIComponent(state.activePromptKey)}`, { method: "DELETE" });
      toast(`已恢复默认：${state.activePromptKey}`);
      renderPrompts(root, ctx, opts);
    };
  }
  if ($("prompt-reset-all")) {
    $("prompt-reset-all").onclick = async () => {
      if (!confirm("确认将全部自定义提示词恢复为内置默认？")) return;
      await api("/api/config/prompts/reset_all", { method: "POST" });
      toast("已将全部自定义提示词恢复默认");
      renderPrompts(root, ctx, opts);
    };
  }

  if ($("prompt-reset-legacy")) {
    $("prompt-reset-legacy").onclick = async () => {
      if (!confirm(`确认把 ${legacyOverrides.length} 份旧版覆盖恢复为内置默认？`)) return;
      for (const it of legacyOverrides) {
        await api(`/api/config/prompts/${encodeURIComponent(it.key)}`, { method: "DELETE" });
      }
      toast(`已恢复 ${legacyOverrides.length} 份旧版提示词默认`);
      renderPrompts(root, ctx, opts);
    };
  }

  if (ctx && ctx.onBus) {
    ctx.onBus("llm:call", () => {
      if (!(state.page === "debug" && state.debugTab === "flow")) return;
      clearTimeout(window.__sfFlowTimer);
      window.__sfFlowTimer = setTimeout(() => {
        if (state.page === "debug" && state.debugTab === "flow") renderPrompts(root, ctx, opts);
      }, 500);
    });
  }
}