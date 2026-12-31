import { esc } from "../../md.js";
import { $, api, fmtTime, toast } from "../api.js";
import { STAGE_LABELS, STAGE_TO_PROMPT_KEY, state, triggerLabel } from "../state.js";

const PROMPT_STAGE_TEXT = {
  persona_core: "① 主脑 Planner · 核心人格",
  planner_rules: "① 主脑 Planner · 说话标尺",
  planner_format: "① 主脑 Planner · 输出协议",
  vision_first_pass: "② 图片速记 · 按需批量/长图即时",
  vision_detail_scene: "③ 放大重读 · 精细视觉",
  vision_ocr: "③ 放大重读 · 纯文字 OCR",
  consolidator_side_products: "④ 记忆整编 · 人物与纠错",
  compaction_diary: "⑤ 日记压缩 · 第一人称经历",
  autonomy_system: "⑥ 自主探索 · 冲浪与分享",
  constitution_gate: "⑦ 宪法审校 · 人格演化",
};

function renderFlowStepCard(step, stepIdx) {
  const m = step.metrics || {};
  const p = step.params || {};
  const r = step.response || {};
  const stId = String(step.stage || step.role || "llm");
  const stLabel = STAGE_LABELS[stId] || stId;
  const promptKey = STAGE_TO_PROMPT_KEY[stId] || "";
  const timeStr = fmtTime(step.ts);
  const toolChars = Number(p.tool_schema_chars || 0);
  const toolCharsLbl = toolChars > 0 ? ` · ${(toolChars / 1000).toFixed(1)}k字` : "";
  const offloadTags = Array.isArray(p.offload_tags) ? p.offload_tags.filter(Boolean) : [];
  const offloadHtml = offloadTags.length
    ? `<div class="flow-node-meta" style="margin-bottom:6px">${offloadTags.map((tg) => `<span class="offload-pill">⚡ ${esc(tg)}</span>`).join("")}</div>`
    : "";
  const toolsHtml = (p.tool_names || []).length
    ? `<div class="flow-node-meta" style="margin-bottom:8px"><span>下发工具 (${p.tool_names.length}个${toolCharsLbl})：</span>${p.tool_names.map((t) => `<span class="rc-chip">${esc(t)}</span>`).join("")}</div>`
    : "";

  const rawMsgs = step.messages || [];
  const isMultiTurn = rawMsgs.length > 3;
  const msgsHtml = rawMsgs
    .map((msg, mIdx) => {
      const role = String(msg.role || "msg").toUpperCase();
      const content = String(msg.content || "");
      const msgReasoning = String(msg.reasoning_content || "");
      const imgNote = (msg.images || []).length
        ? ` · 🖼 ${msg.images.map((im) => `${im.mime || "img"} ~${im.approx_kb || 0}KB`).join(", ")}`
        : "";
      const tcNote = (msg.tool_calls || []).length
        ? ` · 🛠 ${msg.tool_calls.map((tc) => tc.name).join(", ")}`
        : "";
      const reasoningNote = msgReasoning ? ` · 💭 ${msgReasoning.length} 字` : "";
      const openDefault = isMultiTurn ? mIdx >= rawMsgs.length - 2 && role !== "SYSTEM" : role !== "SYSTEM";
      const preview = content.replace(/\s+/g, " ").slice(0, 88);
      const tcBody = (msg.tool_calls || []).length
        ? `\n\n[tool_calls]\n${msg.tool_calls.map((tc) => `${tc.name}(${tc.arguments || ""})`).join("\n")}`
        : "";
      return `<details class="flow-msg-box" ${openDefault ? "open" : ""}>
        <summary>
          <span><span class="badge ${role === "SYSTEM" ? "accent" : role === "USER" ? "green" : role === "TOOL" ? "gold" : ""}">${esc(role)}</span> <small>#${mIdx + 1} · ${content.length} 字${esc(imgNote)}${esc(tcNote)}${esc(reasoningNote)}</small></span>
          <small style="max-width:55%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--muted)">${esc(preview)}</small>
        </summary>
        <pre class="flow-msg-pre">${esc(content + tcBody)}</pre>
        ${msgReasoning ? `<details class="flow-msg-box" open style="margin:8px">
          <summary><span><span class="badge accent">💭 该轮历史思考链</span> <small>${msgReasoning.length} 字</small></span><small>来自之前的助手轮次</small></summary>
          <pre class="flow-msg-pre">${esc(msgReasoning)}</pre>
        </details>` : ""}
      </details>`;
    })
    .join("");

  const reasoningHtml = r.reasoning_content
    ? `<details class="flow-msg-box">
        <summary><span><span class="badge accent">💭 本轮思考链 (reasoning)</span> <small>${r.reasoning_content.length} 字</small></span><small>点击展开</small></summary>
        <pre class="flow-msg-pre">${esc(r.reasoning_content)}</pre>
      </details>`
    : "";

  const respToolHtml = (r.tool_calls || []).length
    ? `<details class="flow-msg-box" open>
        <summary><span><span class="badge gold">🛠 模型决定调用工具 (${r.tool_calls.length})</span></span></summary>
        <pre class="flow-msg-pre">${esc(r.tool_calls.map((tc) => `${tc.name}(${tc.arguments || ""})`).join("\n\n"))}</pre>
      </details>`
    : "";

  const respContentHtml = r.content
    ? `<details class="flow-msg-box" open>
        <summary><span><span class="badge green">📤 模型返回正文</span> <small>${r.content.length} 字${r.finish_reason ? ` · ${esc(r.finish_reason)}` : ""}</small></span></summary>
        <pre class="flow-msg-pre">${esc(r.content)}</pre>
      </details>`
    : "";

  const errHtml = m.error ? `<div class="alert-box warn" style="margin-bottom:8px">调用异常：${esc(m.error)}</div>` : "";

  return `<div class="flow-step-card">
    <div class="flow-step-head">
      <div class="row" style="gap:6px;flex-wrap:wrap">
        <strong>Step ${stepIdx + 1} · ${esc(stLabel)}</strong>
        <span class="badge ${m.ok ? "green" : "amber"}">${m.ok ? "OK" : "ERR"}</span>
        ${isMultiTurn ? `<span class="badge gold">上下文 · ${rawMsgs.length}条</span>` : ""}
        ${step.fallback_used ? `<span class="badge amber">降级回主脑</span>` : ""}
        <span class="rc-chip">${esc(step.model_name || "-")}</span>
        <span class="rc-chip">role:${esc(step.role || "-")}</span>
        ${p.reasoning_effort ? `<span class="rc-chip accent">effort:${esc(String(p.reasoning_effort))}</span>` : ""}
        ${p.temperature != null ? `<span class="rc-chip">T=${esc(String(p.temperature))}</span>` : ""}
        ${p.top_p != null ? `<span class="rc-chip">top_p=${esc(String(p.top_p))}</span>` : ""}
      </div>
      <div class="row" style="gap:8px;flex-wrap:wrap">
        <small>Prompt ${Number(m.prompt_tokens || 0)} (缓存 ${Number(m.cached_tokens || 0)} · <b>${Number(m.cache_hit_pct || 0)}%</b>) · Out ${Number(m.completion_tokens || 0)} · ${Number(m.latency_ms || 0)}ms · ${esc(timeStr)}</small>
        ${promptKey ? `<button class="btn small" data-jump-prompt="${esc(promptKey)}" title="跳到该阶段的主要提示词">✏️ 改相关提示词</button>` : ""}
      </div>
    </div>
    ${errHtml}
    ${offloadHtml}
    ${toolsHtml}
    ${msgsHtml}
    ${reasoningHtml}
    ${respToolHtml}
    ${respContentHtml}
  </div>`;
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

  if (!promptItems.find((x) => x.key === state.activePromptKey) && promptItems.length) {
    state.activePromptKey = promptItems[0].key;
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
          .map((t) => {
            const isSel = activeTurn && t.turn_id === activeTurn.turn_id;
            const hitPct = t.total_prompt_tokens > 0 ? Math.round((t.total_cached_tokens / t.total_prompt_tokens) * 100) : 0;
            return `<button class="turn-item ${isSel ? "active" : ""}" data-flow-turn="${esc(t.turn_id)}">
              <div class="row-between">
                <strong>${esc(t.stream_name || "后台任务")}</strong>
                <small>${fmtTime(t.started_at)}</small>
              </div>
              <div class="turn-stages">${(t.stages || []).map((st) => `<span class="stage-pill ${esc(st)}">${esc(STAGE_LABELS[st] || st)}</span>`).join("")}${(t.offload_tags || []).map((tg) => `<span class="offload-pill">⚡ ${esc(tg)}</span>`).join("")}</div>
              <small>${esc(triggerLabel(t.trigger_type))} · ${(t.steps || []).length} 次调用 · ${t.total_latency_ms}ms · 缓存 ${hitPct}%${t.all_ok ? "" : " · ⚠报错"}</small>
            </button>`;
          })
          .join("")
      : `<div class="empty-state">本进程启动后尚未产生模型调用；发一句话或等 QQ 群触发后，可在此查看请求快照、模型返回的思考内容（若有）与返回（超长文本会截断、图片只保留摘要）。</div>`;

    const activeDetailHtml = activeTurn
      ? `<div class="row-between" style="margin-bottom:10px;flex-wrap:wrap;gap:8px">
          <div>
            <strong>${esc(activeTurn.stream_name || activeTurn.stream_id || "后台任务")}</strong>
            <small style="margin-left:8px">Turn: ${esc(activeTurn.turn_id)} · 触发: ${esc(triggerLabel(activeTurn.trigger_type))} · 共 ${(activeTurn.steps || []).length} 步 · ${activeTurn.total_latency_ms}ms · Prompt ${activeTurn.total_prompt_tokens} (缓存 ${activeTurn.total_cached_tokens})</small>
          </div>
        </div>
        ${(activeTurn.steps || []).map((st, idx) => renderFlowStepCard(st, idx)).join("")}`
      : `<div class="empty-state">在左侧选择一个回合，查看发给主脑、视觉或后台记忆模型的 system/user/tool 请求快照与每轮思考输出（超长文本会截断、图片只保留摘要）。</div>`;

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
    const active = promptItems.find((it) => it.key === state.activePromptKey) || filteredPrompts[0] || null;

    const listHtml = filteredPrompts
      .map((it) => {
        const isSel = active && it.key === active.key;
        return `<button class="prompt-nav-item ${isSel ? "active" : ""}" data-prompt-key="${esc(it.key)}">
          <div class="row-between">
            <strong>${esc(it.stage)}</strong>
            ${it.overridden ? `<span class="badge amber">已自定义</span>` : `<span class="badge">${esc(it.role)}</span>`}
          </div>
          <small>${esc(it.title)}</small>
        </button>`;
      })
      .join("");

    const editorHtml = active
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
            <div class="list-stack" style="max-height:600px">${listHtml}</div>
          </div>
        </section>

        <section class="panel">
          <div class="panel-header">
            <h3>📝 提示词热编辑工作台</h3>
            <small>保存后下一轮立即生效，无需重启后端</small>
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

  window.__sfRefreshPromptsFlow = () => {
    const isFlowVisible = (state.page === "debug" && state.debugTab === "flow") || (state.page === "prompts" && state.promptsTab === "flow");
    if (!isFlowVisible) return;
    clearTimeout(window.__sfFlowTimer);
    window.__sfFlowTimer = setTimeout(() => {
      const stillVisible = (state.page === "debug" && state.debugTab === "flow") || (state.page === "prompts" && state.promptsTab === "flow");
      if (stillVisible) renderPrompts(root, ctx, opts);
    }, 500);
  };
}
