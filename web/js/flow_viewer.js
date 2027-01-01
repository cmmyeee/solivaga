// LLM 调用回合透视渲染器：主页调用流、debug:flow 与快捷调试抽屉共用。
import { esc } from "../md.js";
import { $, api, closeModal, fmtTime, showModal } from "./api.js";
import { STAGE_LABELS, STAGE_TO_PROMPT_KEY, state, triggerLabel } from "./state.js";

export function renderFlowStepCard(step, stepIdx) {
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


/** 回合列表里的一行（左侧列表 / 主页调用流共用）。 */
export function renderTurnRowHtml(turn, opts = {}) {
  const t = turn || {};
  const hitPct = t.total_prompt_tokens > 0 ? Math.round((Number(t.total_cached_tokens || 0) / Number(t.total_prompt_tokens)) * 100) : 0;
  const attrs = opts.attrs || `data-flow-turn="${esc(t.turn_id)}"`;
  const tag = opts.tag || "button";
  return `<${tag} type="button" class="turn-item${opts.active ? " active" : ""}" ${attrs}>
      <div class="row-between">
        <strong>${esc(t.stream_name || "后台任务")}</strong>
        <small>${fmtTime(t.started_at)}</small>
      </div>
      <div class="turn-stages">${(t.stages || []).map((st) => `<span class="stage-pill ${esc(st)}">${esc(STAGE_LABELS[st] || st)}</span>`).join("")}${(t.offload_tags || []).map((tg) => `<span class="offload-pill">⚡ ${esc(tg)}</span>`).join("")}</div>
      <small>${esc(triggerLabel(t.trigger_type))} · ${(t.steps || []).length} 次调用 · ${Number(t.total_latency_ms || 0)}ms · 缓存 ${hitPct}%${t.all_ok === false ? " · ⚠报错" : ""}</small>
    </${tag}>`;
}

/** 回合详情（头部汇总 + 每步快照卡片）。 */
export function renderTurnDetailHtml(turn) {
  const t = turn;
  if (!t) {
    return `<div class="empty-state">在左侧选择一个回合，查看发给主脑、视觉或后台记忆模型的 system/user/tool 请求快照与每轮思考输出（超长文本会截断、图片只保留摘要）。</div>`;
  }
  const steps = t.steps || [];
  return `<div class="row-between" style="margin-bottom:10px;flex-wrap:wrap;gap:8px">
          <div>
            <strong>${esc(t.stream_name || t.stream_id || "后台任务")}</strong>
            <small style="margin-left:8px">Turn: ${esc(t.turn_id)} · 触发: ${esc(triggerLabel(t.trigger_type))} · 共 ${steps.length} 步 · ${Number(t.total_latency_ms || 0)}ms · Prompt ${Number(t.total_prompt_tokens || 0)} (缓存 ${Number(t.total_cached_tokens || 0)})</small>
          </div>
        </div>
        ${steps.map((st, idx) => renderFlowStepCard(st, idx)).join("")}`;
}

let _inspectModalSeq = 0;

/** 在任意页面弹出回合透视窗口；静默补全被切片截断的步骤。 */
export async function openTurnInspectModal(turn, ctx = null) {
  if (!turn) return;
  const reqSeq = ++_inspectModalSeq;
  const draw = (t) => {
    showModal(`<div class="modal-head">
      <div>
        <h3 style="margin:0">🔍 模型调用透视</h3>
        <small class="muted">${esc(t.stream_name || t.stream_id || "后台任务")} · ${esc(triggerLabel(t.trigger_type))} · ${(t.steps || []).length} 步</small>
      </div>
      <button type="button" class="icon-btn" id="ftm-close" aria-label="关闭">✕</button>
    </div>
    <div class="ftm-body">${renderTurnDetailHtml(t)}</div>
    <div class="ftm-foot">
      <small class="muted">超长文本会截断、图片只保留摘要</small>
      <button type="button" class="btn small primary" id="ftm-goto-flow">在完整调用透视页打开 →</button>
    </div>`);
    if ($("ftm-close")) $("ftm-close").onclick = closeModal;
    if ($("ftm-goto-flow")) {
      $("ftm-goto-flow").onclick = () => {
        state.activeFlowTurnId = String(t.turn_id || "");
        closeModal();
        if (ctx && ctx.navigate) ctx.navigate("debug", "flow");
      };
    }
    const body = $("modal-body");
    if (body) {
      body.querySelectorAll("[data-jump-prompt]").forEach((btn) => {
        btn.onclick = () => {
          state.activePromptKey = btn.dataset.jumpPrompt;
          state.showDefaultDiff = false;
          closeModal();
          if (ctx && ctx.navigate) ctx.navigate("brain", "prompts");
        };
      });
    }
  };
  draw(turn);
  if (!turn.turn_id) return;
  try {
    const res = await api(`/api/brain/llm_flows?limit=80&turn_id=${encodeURIComponent(turn.turn_id)}`);
    if (reqSeq !== _inspectModalSeq) return;
    const fresh = ((res && res.turns) || []).find((x) => x.turn_id === turn.turn_id);
    const dlg = $("modal-dialog");
    if (fresh && (fresh.steps || []).length > (turn.steps || []).length && dlg && dlg.open) draw(fresh);
  } catch {
    /* 静默失败：先用已拿到的切片展示 */
  }
}
