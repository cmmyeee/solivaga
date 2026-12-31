import { esc, renderInlineMarkdown } from "../../md.js";
import { $, api, cacheHitStats, fmtTime, toast } from "../api.js";
import { EFFORT_LABELS, ROLE_META, STAGE_LABELS, state, triggerLabel } from "../state.js";
import { renderLogs } from "./logs.js";
import { renderPrompts } from "./prompts.js?v=164";

// =========================================================================
// UNIFIED MANUAL DEBUG TRIGGERS (Exposed in both #debug/live & ⚡ Drawer)
// =========================================================================
const DEBUG_ACTIONS = [
  {
    id: "explore",
    label: "自主浏览",
    endpoint: "POST /autonomy/trigger · explore",
    run: () => api("/api/autonomy/trigger", { method: "POST", body: JSON.stringify({ mode: "explore" }) }),
  },
  {
    id: "incubate",
    label: "反刍群聊余温",
    endpoint: "POST /autonomy/trigger · incubate",
    run: () => api("/api/autonomy/trigger", { method: "POST", body: JSON.stringify({ mode: "incubate" }) }),
  },
  {
    id: "self_evolve",
    label: "复盘对话",
    endpoint: "POST /autonomy/trigger · self_evolve",
    run: () => api("/api/autonomy/trigger", { method: "POST", body: JSON.stringify({ mode: "self_evolve" }) }),
  },
  {
    id: "sleep_consolidate",
    label: "整理自我认知",
    endpoint: "POST /self_model/consolidate",
    run: () => api("/api/self_model/consolidate", { method: "POST", body: JSON.stringify({}) }),
  },
  {
    id: "consolidate_now",
    label: "整理聊天记忆",
    endpoint: "POST /brain/control · consolidate_now",
    run: () => api("/api/brain/control", { method: "POST", body: JSON.stringify({ action: "consolidate_now" }) }),
  },
  {
    id: "forget_decay",
    label: "清理过期人物印象",
    endpoint: "POST /persons/forget_decay",
    run: () => api("/api/persons/forget_decay", { method: "POST" }),
  },
  {
    id: "compaction_run",
    label: "压缩对话日记",
    endpoint: "POST /memory/compaction/run",
    run: () =>
      api("/api/memory/compaction/run", {
        method: "POST",
        body: JSON.stringify({ stream_id: state.activeStreamId || "web:main" }),
      }),
  },
  {
    id: "onebot_probe",
    label: "QQ 端口探测",
    endpoint: "POST /onebot/probe",
    run: () => api("/api/onebot/probe", { method: "POST" }),
  },
  {
    id: "reset_hot_sessions",
    label: "重置短期热窗口",
    endpoint: "POST /brain/control · reset_hot_sessions",
    run: () => api("/api/brain/control", { method: "POST", body: JSON.stringify({ action: "reset_hot_sessions" }) }),
  },
  {
    id: "clear_risk_breaker",
    label: "解除风控熔断",
    endpoint: "POST /brain/control · clear_risk_breaker",
    cls: "warn",
    run: () => api("/api/brain/control", { method: "POST", body: JSON.stringify({ action: "clear_risk_breaker" }) }),
  },
  {
    id: "clear_flows",
    label: "清空调用流",
    endpoint: "POST /brain/llm_flows/clear",
    cls: "danger",
    run: () => api("/api/brain/llm_flows/clear", { method: "POST" }),
  },
  {
    id: "clear_logs",
    label: "清空日志缓冲",
    endpoint: "POST /logs/clear",
    cls: "danger",
    run: async () => {
      const r = await api("/api/logs/clear", { method: "POST" });
      state.liveEvents = [];
      return r;
    },
  },
];

async function executeDebugAction(actionId, onDone) {
  const act = DEBUG_ACTIONS.find((a) => a.id === actionId);
  if (!act) return;
  const t0 = performance.now();
  toast(`正在执行：${act.label}...`);
  try {
    const res = await act.run();
    state.lastDebugAction = {
      id: act.id,
      label: act.label,
      endpoint: act.endpoint,
      ok: true,
      ms: Math.round(performance.now() - t0),
      at: Date.now(),
      payload: res,
    };
    toast(`${act.label} 完成 (${state.lastDebugAction.ms}ms)`);
  } catch (err) {
    state.lastDebugAction = {
      id: act.id,
      label: act.label,
      endpoint: act.endpoint,
      ok: false,
      ms: Math.round(performance.now() - t0),
      at: Date.now(),
      payload: { error: err.message || String(err) },
    };
    toast(`${act.label} 失败：${err.message || err}`, true);
  }
  if (onDone) await onDone();
}

// =========================================================================
// GLOBAL SLIDE-OVER DEBUG DRAWER (Accessible from any workspace via ⚡ 调试)
// =========================================================================
export async function renderDebugDrawer(container, ctx) {
  if (!container) return;
  const b = state.brain || {};
  const g = b.guard || {};
  const rb = g.risk_breaker || {};
  const paused = Boolean(g.paused_speaking);

  let recentTurns = [];
  try {
    const f = await api("/api/brain/llm_flows?limit=20");
    recentTurns = (f && f.turns) || [];
  } catch {}

  const last = state.lastDebugAction;
  const lastHtml = last
    ? `<div class="panel" style="margin-bottom:0">
        <div class="panel-header" style="padding:7px 10px">
          <div class="row" style="gap:6px">
            <span class="badge ${last.ok ? "green" : "red"}">${last.ok ? "OK" : "ERR"}</span>
            <strong style="font-size:12px">${esc(last.label)}</strong>
          </div>
          <small>${last.ms}ms · ${fmtTime(last.at)}</small>
        </div>
        <pre class="json-viewer" style="max-height:170px;border:none;border-radius:0">${esc(JSON.stringify(last.payload, null, 2))}</pre>
      </div>`
    : `<div class="muted" style="font-size:12px">点击下方任意触发口，返回值会实时显示在这里。</div>`;

  const turnsHtml = recentTurns.length
    ? recentTurns
        .slice(0, 6)
        .map((t) => {
          const hit = t.total_prompt_tokens > 0 ? Math.round((t.total_cached_tokens / t.total_prompt_tokens) * 100) : 0;
          return `<button type="button" class="item-box" data-drawer-jump-turn="${esc(t.turn_id)}" style="width:100%;cursor:pointer;text-align:left">
            <div style="min-width:0;flex:1">
              <div style="font-weight:600;font-size:12px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${esc(t.stream_name || "后台任务")} · ${esc(triggerLabel(t.trigger_type))}</div>
              <small>${(t.steps || []).length}步 · ${t.total_latency_ms}ms · 缓存 ${hit}% · ${fmtTime(t.started_at)}</small>
            </div>
            <span class="badge ${t.all_ok ? "green" : "red"}">${t.all_ok ? "OK" : "ERR"}</span>
          </button>`;
        })
        .join("")
    : `<div class="muted" style="font-size:12px">本进程启动后暂无调用记录。</div>`;

  container.innerHTML = `
    <div>
      <div class="drawer-sec-title">实时发言开关</div>
      <div class="row-between item-box">
        <div>
          <strong>${rb.tripped ? "风控已熔断" : paused ? "发言已暂停" : "发言正常运行"}</strong>
          <div><small>1小时配额 ${g.replies_last_hour ?? 0} / ${g.max_replies_per_hour ?? 0}</small></div>
        </div>
        <button type="button" class="btn small ${paused ? "primary" : "warn"}" id="drawer-toggle-speak">${paused ? "恢复说话" : "暂停说话"}</button>
      </div>
    </div>

    <div>
      <div class="drawer-sec-title">常用调试触发口</div>
      <div class="row" style="gap:6px">
        ${DEBUG_ACTIONS.slice(0, 10)
          .map(
            (a) =>
              `<button type="button" class="btn small ${a.cls || ""}" data-drawer-act="${esc(a.id)}" title="${esc(a.endpoint)}">${esc(a.label)}</button>`,
          )
          .join("")}
      </div>
    </div>

    <div>
      <div class="drawer-sec-title">最近一次调试返回</div>
      ${lastHtml}
    </div>

    <div>
      <div class="row-between" style="margin-bottom:6px">
        <span class="drawer-sec-title" style="margin:0">最近调用回合（显示前 ${Math.min(6, recentTurns.length)} / 共 ${recentTurns.length}）</span>
        <a class="btn xs" href="#debug" data-page="debug" data-subtab="flow" id="drawer-all-flow">透视全部 →</a>
      </div>
      <div class="stack" style="gap:5px">${turnsHtml}</div>
    </div>
  `;

  const toggleBtn = $("drawer-toggle-speak");
  if (toggleBtn) {
    toggleBtn.onclick = async () => {
      await api("/api/brain/control", {
        method: "POST",
        body: JSON.stringify({ action: paused ? "resume_speaking" : "pause_speaking" }),
      });
      toast(paused ? "已恢复说话" : "已暂停说话");
      await ctx.syncTopBar();
      renderDebugDrawer(container, ctx);
    };
  }
  container.querySelectorAll("[data-drawer-act]").forEach((btn) => {
    btn.onclick = () =>
      executeDebugAction(btn.dataset.drawerAct, async () => {
        await ctx.syncTopBar();
        await renderDebugDrawer(container, ctx);
        if (state.page === "debug") ctx.renderPage();
      });
  });
  container.querySelectorAll("[data-drawer-jump-turn]").forEach((btn) => {
    btn.onclick = () => {
      state.activeFlowTurnId = btn.dataset.drawerJumpTurn;
      ctx.closeDebugDrawer();
      ctx.navigate("debug", "flow");
    };
  });
  const allFlow = $("drawer-all-flow");
  if (allFlow) allFlow.onclick = (e) => { e.preventDefault(); ctx.closeDebugDrawer(); ctx.navigate("debug", "flow"); };
}

// =========================================================================
// #debug WORKBENCH (live | flow | traces | raw)
// =========================================================================
export async function renderDebugWorkbench(root, ctx) {
  if (state.debugTab === "flow") {
    state.promptsTab = "flow";
    await renderPrompts(root, ctx, { embeddedMode: "flow" });
    return;
  }
  if (state.debugTab === "traces") {
    await renderLogs(root, ctx);
    return;
  }
  if (state.debugTab === "raw") {
    await renderRawSnapshotTab(root, ctx);
    return;
  }
  await renderLiveControlTab(root, ctx);
}

async function renderLiveControlTab(root, ctx) {
  const b = state.brain || {};
  const st = b.self_state || {};
  const ob = b.onebot || {};
  const g = b.guard || {};
  const mem = b.memory || {};
  const hs = b.hot_sessions || {};
  const m = state.modelsCfg || { providers: [], roles: {} };
  const cacheStats = cacheHitStats((state.usage || {}).items || []);

  const [gInfo, dayStream] = await Promise.all([
    api("/api/guard/status").catch(() => ({ pending_profile_approvals: [] })),
    api("/api/brain/day_stream?limit=8").catch(() => null),
  ]);

  const apps = gInfo.pending_profile_approvals || [];

  const dsEntries = (dayStream && dayStream.entries) || [];
  const DS_KIND = {
    explore: ["独处所见", "accent"],
    bili: ["视频", "gold"],
    social: ["群聊余温", "amber"],
    incubate: ["反刍", "green"],
    thought: ["随想", ""],
  };

  const val = Number(st.mood_valence ?? 0);
  const valSign = val >= 0 ? `+${val.toFixed(2)}` : val.toFixed(2);
  const quotaPct = g.max_replies_per_hour > 0 ? Math.min(100, Math.round(((g.replies_last_hour || 0) / g.max_replies_per_hour) * 100)) : 0;
  const last = state.lastDebugAction;
  const traces = (b.recent_thoughts || []).slice(0, 6);
  const qqTool = b.qq_chat_tool_rate || {};
  const qqToolPct = Number(qqTool.rate_pct || 0);
  const imgSum = ob.image_summary || {};
  const imgSumParts = [
    `图速记 批${Number(imgSum.batch_requests || 0)}/单${Number(imgSum.single_requests || 0)}`,
    `落${Number(imgSum.summaries_written || 0)}`,
    `队${Number(imgSum.pending || 0)}`,
  ];
  if (Number(imgSum.fallback_requests || 0) > 0) imgSumParts.push(`回退${Number(imgSum.fallback_requests)}`);
  if (Number(imgSum.failed || 0) > 0) imgSumParts.push(`败${Number(imgSum.failed)}`);
  const imgSumText = imgSumParts.join(" · ");
  const imgSumTip = `后台图片速记统计：批请求 ${Number(imgSum.batch_requests || 0)}（图 ${Number(imgSum.batch_images || 0)}） / 单图 ${Number(imgSum.single_requests || 0)} / 单图回退 ${Number(imgSum.fallback_requests || 0)} / 写入 ${Number(imgSum.summaries_written || 0)} / 排队 ${Number(imgSum.pending || 0)} / 失败 ${Number(imgSum.failed || 0)}`;

  const qqIssueBanner =
    ob.enabled && !ob.online
      ? `<div class="alert-box warn row-between">
          <div><strong>QQ 未连接 (${esc(ob.status || "离线")})</strong> · ${esc(ob.last_error || "尚未连上协议端")}</div>
          <a class="btn small primary" href="#channels" data-page="channels" data-subtab="qq">去连接 QQ</a>
        </div>`
      : "";

  const approvalsHtml = apps.length
    ? `<section class="panel">
        <div class="panel-header"><h3>待审批陌生人资料查询 (${apps.length})</h3></div>
        <div class="panel-body stack">${apps
          .map(
            (a) => `<div class="item-box">
              <div><strong>QQ ${esc(a.user_id_masked || "未知账号")}</strong><div><small>来源 ${esc(a.requested_from || "未知")}${a.requested_at ? ` · ${esc(fmtTime(a.requested_at))}` : ""}</small></div></div>
              <div class="row">
                <button class="btn small primary" data-approve-id="${esc(a.approval_id || a.id || "")}" data-approve-ok="1">批准一次</button>
                <button class="btn small danger" data-approve-id="${esc(a.approval_id || a.id || "")}" data-approve-ok="0">拒绝</button>
              </div>
            </div>`,
          )
          .join("")}</div>
      </section>`
    : "";

  root.innerHTML = `
    ${qqIssueBanner}
    ${approvalsHtml}

    <div class="metric-grid">
      <div class="metric">
        <div class="metric-head"><span class="metric-label" title="服务商返回的 cached_tokens / prompt_tokens；未上报时显示 0">24h 模型缓存占比（服务商上报）</span><span class="badge accent">${cacheStats.calls || 0} 次调用</span></div>
        <div class="metric-value">${cacheStats.hitPct || 0}<span class="unit">%</span></div>
        <div class="metric-bar"><i style="width:${Math.min(100, cacheStats.hitPct || 0)}%"></i></div>
        <div class="metric-sub">均耗时 ${cacheStats.avgMs || 0}ms</div>
      </div>

      <div class="metric">
        <div class="metric-head"><span class="metric-label">情绪与活跃状态</span><span class="badge ${val >= 0.15 ? "green" : val <= -0.15 ? "amber" : ""}">${esc(st.mood_label || "平静")}</span></div>
        <div class="metric-value">${esc(valSign)}<span class="unit">效价</span></div>
        <div class="metric-sub" title="${esc(st.inner_monologue || "")}" style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${esc(st.inner_monologue || "当前待机中")}</div>
      </div>

      <div class="metric">
        <div class="metric-head"><span class="metric-label">发言配额与记忆</span><span class="badge ${g.paused_speaking ? "amber" : "green"}">${g.paused_speaking ? "暂停" : "正常"}</span></div>
        <div class="metric-value">${g.replies_last_hour ?? 0}<span class="unit">/ ${g.max_replies_per_hour ?? 0} 每时</span></div>
        <div class="metric-bar"><i style="width:${quotaPct}%"></i></div>
        <div class="metric-sub">记忆池 · 窗口 ${state.streams.length} · 热窗 ${hs.enabled ? `${hs.active_count || 0}活/${hs.hits || 0}中` : "关"}</div>
      </div>

      <div class="metric" title="统计最近 50 轮 QQ 聊天里调用工具的轮次占比">
        <div class="metric-head"><span class="metric-label">近 50 轮 QQ 工具调用率</span><span class="badge accent">${Number(qqTool.with_tools || 0)}/${Number(qqTool.sampled || 0)}</span></div>
        <div class="metric-value">${esc(String(qqToolPct))}<span class="unit">%</span></div>
        <div class="metric-bar"><i style="width:${Math.min(100, qqToolPct)}%"></i></div>
        <div class="metric-sub" title="${esc(imgSumTip)}" style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${esc(imgSumText)}</div>
      </div>
    </div>

    <section class="panel">
      <div class="panel-header">
        <div>
          <h2>手动调试触发口</h2>
          <small>直连后台控制接口，点击即执行并在下方回显完整返回 JSON</small>
        </div>
        <div class="row">
          <button class="btn small ${g.paused_speaking ? "primary" : "warn"}" id="dbg-pause-speak" type="button">${g.paused_speaking ? "恢复说话" : "暂停说话"}</button>
          <a class="btn small tonal" href="#debug" data-page="debug" data-subtab="flow">看 LLM 调用流</a>
        </div>
      </div>
      <div class="panel-body">
        <div class="debug-action-grid">
          ${DEBUG_ACTIONS.map(
            (a) => `<button type="button" class="debug-act-btn ${a.cls || ""}" data-dbg-act="${esc(a.id)}">
              <strong>${esc(a.label)}</strong>
              <small>${esc(a.endpoint)}</small>
            </button>`,
          ).join("")}
        </div>
        ${
          last
            ? `<div style="margin-top:10px">
                <div class="row-between" style="margin-bottom:5px">
                  <span class="row" style="gap:6px">
                    <span class="badge ${last.ok ? "green" : "red"}">${last.ok ? "OK" : "ERR"}</span>
                    <strong>${esc(last.label)}</strong>
                    <code>${esc(last.endpoint)}</code>
                  </span>
                  <small>${last.ms}ms · ${fmtTime(last.at)}</small>
                </div>
                <pre class="json-viewer" style="max-height:200px">${esc(JSON.stringify(last.payload, null, 2))}</pre>
              </div>`
            : ""
        }
      </div>
    </section>

    <div class="grid-2">
      <section class="panel">
        <div class="panel-header">
          <div>
            <h3>短期热窗口 (Hot Sessions · ${hs.enabled ? `${hs.active_count || 0} 活跃` : "已关闭"})</h3>
            <small>命中 ${hs.hits || 0} · 冷启 ${hs.misses || 0} · 微压缩 ${hs.micro_compactions || 0} · 滚动换窗 ${hs.rollovers || 0}</small>
          </div>
          <div class="row" style="gap:6px">
            <a class="btn xs" href="#brain" data-page="brain" data-subtab="knobs">调参数</a>
            <button class="btn xs tonal" type="button" data-dbg-act="reset_hot_sessions">全部重置</button>
          </div>
        </div>
        <div class="panel-body stack" style="max-height:240px;overflow:auto;gap:6px">
          ${
            !hs.enabled
              ? `<div class="empty-state" style="padding:16px">热窗口已关闭，可在「模型与设置 → 自主与参数 → 高级参数」中开启。</div>`
              : (hs.sessions || []).length
                ? (hs.sessions || [])
                    .map(
                      (s) => `<div class="item-box">
                        <div style="min-width:0;flex:1">
                          <div><strong>${esc(s.stream_id)}</strong> <span class="badge accent">${s.turns} 轮</span> <span class="badge">~${s.approx_tokens} tok</span></div>
                          <small>${s.messages} 条消息 · ${s.tool_msgs} 工具 · 空闲 ${s.idle_sec}s · 微压缩 ${s.micro_compactions} 次</small>
                        </div>
                        <button class="btn xs" type="button" data-reset-hs-sid="${esc(s.stream_id)}">换新窗</button>
                      </div>`,
                    )
                    .join("")
                : `<div class="empty-state" style="padding:16px">热窗口已就绪，当前暂无活跃会话（发消息后自动建立）</div>`
          }
        </div>
      </section>

      <section class="panel">
        <div class="panel-header">
          <h3>脑区模型状态</h3>
          <a class="btn xs" href="#brain" data-page="brain" data-subtab="routing">去改路由 →</a>
        </div>
        <div class="panel-body stack" style="gap:8px">
          ${ROLE_META.map(([r, label]) => {
            const configuredId = (m.roles || {})[r] || "";
            const fallbackId = r === "consolidator" && !configuredId ? ((m.roles || {}).planner || "") : "";
            const pid = configuredId || fallbackId;
            const fallback = Boolean(fallbackId);
            const p = (m.providers || []).find((x) => x.id === pid);
            const ok = Boolean(p && p.has_api_key && p.base_url && p.model);
            const eff = p && p.parameters && p.parameters.reasoning_effort ? EFFORT_LABELS[p.parameters.reasoning_effort] || p.parameters.reasoning_effort : "";
            return `<div class="item-box">
              <div style="min-width:0">
                <strong>${esc(label.split("（")[0])}</strong>
                <div class="rc-chips" style="margin-top:3px">
                  ${p ? `<span class="rc-chip">${esc(p.name || p.id)}</span><span class="rc-chip">${esc(p.model)}</span>${eff ? `<span class="rc-chip accent">${esc(eff)}</span>` : ""}` : `<span class="rc-chip">未绑定</span>`}
                </div>
              </div>
              <span class="badge ${ok ? "green" : "amber"}">${ok ? (fallback ? "回退主脑" : "就绪") : p ? (p.has_api_key ? "配置不全" : "缺Key") : "待绑"}</span>
            </div>`;
          }).join("")}
        </div>
      </section>
    </div>

    <div class="grid-2">
      <section class="panel">
        <div class="panel-header">
          <h3>近 24 小时意识流 (${dsEntries.length})</h3>
          <button class="btn xs tonal" type="button" data-dbg-act="incubate">触发反刍</button>
        </div>
        <div class="panel-body stack" style="max-height:290px;overflow:auto;gap:6px">
          ${
            dsEntries.length
              ? dsEntries
                  .map((e) => {
                    const meta = DS_KIND[e.kind] || ["记录", ""];
                    return `<div class="ds-item">
                      <div class="ds-item-main">
                        <div class="ds-item-text">${esc(e.text || "")}</div>
                        <div class="ds-item-meta">
                          <span class="badge ${meta[1]}">${esc(meta[0])}</span>
                          <small>${fmtTime(e.ts)}${e.source_stream ? ` · ${esc(e.source_stream)}` : ""}</small>
                        </div>
                      </div>
                      <button class="btn xs danger" type="button" data-ds-del="${esc(e.id)}">删</button>
                    </div>`;
                  })
                  .join("")
              : `<div class="empty-state" style="padding:18px">今日尚无意识流记录</div>`
          }
        </div>
      </section>

      <section class="panel">
        <div class="panel-header">
          <h3>最近思考脉络 (${traces.length})</h3>
          <a class="btn xs" href="#debug" data-page="debug" data-subtab="traces">全部轨迹与日志 →</a>
        </div>
        <div class="panel-body stack" style="max-height:290px;overflow:auto;gap:6px">
          ${
            traces.length
              ? traces
                  .map((t) => {
                    const refs = Array.isArray(t.recalled_refs) ? t.recalled_refs.filter(Boolean) : [];
                    const used = Array.isArray(t.used_refs) ? t.used_refs.filter(Boolean) : [];
                    return `<div class="trace-card" style="margin:0">
                      <div class="row-between">
                        <div>
                          <span class="badge ${t.decision === "spoke" ? "green" : "accent"}">${esc(t.decision || "-")}</span>
                          <strong>${esc(triggerLabel(t.trigger_type))}</strong>
                          <code>${esc(t.stream_id || "")}</code>
                        </div>
                        <small>${fmtTime(t.created_at)}</small>
                      </div>
                      ${t.thought ? `<div class="t-line"><b>心理</b>：${renderInlineMarkdown(t.thought)}</div>` : ""}
                      ${t.mood ? `<div class="t-line"><span class="badge amber">心境 ${esc(t.mood)}</span></div>` : ""}
                      ${(t.bubbles || []).length ? `<div class="t-line"><b>发出</b>：${t.bubbles.map((x) => `<span class="t-bubble">${renderInlineMarkdown(x)}</span>`).join("")}</div>` : ""}
                      ${(t.tools || []).length ? `<div class="t-line"><small>${(t.tools || []).map((x) => `<span class="tool-pill">${esc(x)}</span>`).join(" ")}</small></div>` : ""}
                      ${refs.length ? `<div class="t-line"><small>记忆注入 ${refs.length} 条${used.length ? ` · 引用 ${used.map(esc).join(", ")}` : ""}</small></div>` : ""}
                    </div>`;
                  })
                  .join("")
              : `<div class="empty-state" style="padding:18px">暂无思考轨迹</div>`
          }
        </div>
      </section>
    </div>
  `;

  const pauseBtn = $("dbg-pause-speak");
  if (pauseBtn) {
    pauseBtn.onclick = async () => {
      await api("/api/brain/control", {
        method: "POST",
        body: JSON.stringify({ action: g.paused_speaking ? "resume_speaking" : "pause_speaking" }),
      });
      toast(g.paused_speaking ? "已恢复说话" : "已暂停说话");
      ctx.renderPage();
    };
  }
  root.querySelectorAll("[data-dbg-act]").forEach((btn) => {
    btn.onclick = () => executeDebugAction(btn.dataset.dbgAct, () => ctx.renderPage());
  });
  root.querySelectorAll("[data-reset-hs-sid]").forEach((btn) => {
    btn.onclick = async () => {
      const sid = btn.dataset.resetHsSid;
      await api("/api/brain/control", {
        method: "POST",
        body: JSON.stringify({ action: "reset_hot_sessions", stream_id: sid }),
      });
      toast(`已重置 ${sid} 热窗口`);
      ctx.renderPage();
    };
  });
  root.querySelectorAll("[data-ds-del]").forEach((btn) => {
    btn.onclick = async () => {
      await api(`/api/brain/day_stream/${encodeURIComponent(btn.dataset.dsDel)}`, { method: "DELETE" });
      toast("已移除意识流条目");
      ctx.renderPage();
    };
  });
  root.querySelectorAll("[data-approve-id]").forEach((btn) => {
    btn.onclick = async () => {
      const ok = btn.dataset.approveOk === "1";
      const action = ok ? "approve" : "reject";
      await api(`/api/guard/approvals/${encodeURIComponent(btn.dataset.approveId)}/${action}`, { method: "POST" });
      toast(ok ? "已批准本次查询" : "已拒绝该查询");
      ctx.renderPage();
    };
  });
}

async function renderRawSnapshotTab(root, ctx) {
  const [brainState, guardStat, autoStat, health] = await Promise.all([
    api("/api/brain/state").catch((e) => ({ error: e.message })),
    api("/api/guard/status").catch((e) => ({ error: e.message })),
    api("/api/autonomy/state").catch((e) => ({ error: e.message })),
    api("/api/health").catch((e) => ({ error: e.message })),
  ]);

  const sections = [
    ["health", "GET /api/health", health],
    ["brain", "GET /api/brain/state", brainState],
    ["guard", "GET /api/guard/status", guardStat],
    ["autonomy", "GET /api/autonomy/state", autoStat],
  ];

  root.innerHTML = `
    <div class="row-between" style="margin-bottom:10px">
      <small>只读原始后端状态快照，方便直接比对字段与排查异常。</small>
      <button class="btn small" id="raw-refresh-btn" type="button">↻ 重新拉取</button>
    </div>
    <div class="grid-2">
      ${sections
        .map(
          ([key, title, data]) => `<section class="panel">
            <div class="panel-header">
              <code>${esc(title)}</code>
              <button class="btn xs" type="button" data-copy-raw="${esc(key)}">复制 JSON</button>
            </div>
            <div class="panel-body" style="padding:0">
              <pre class="json-viewer" style="border:none;border-radius:0;max-height:360px">${esc(JSON.stringify(data, null, 2))}</pre>
            </div>
          </section>`,
        )
        .join("")}
    </div>
  `;

  const byKey = { health, brain: brainState, guard: guardStat, autonomy: autoStat };
  const refBtn = $("raw-refresh-btn");
  if (refBtn) refBtn.onclick = () => renderRawSnapshotTab(root, ctx);
  root.querySelectorAll("[data-copy-raw]").forEach((btn) => {
    btn.onclick = async () => {
      try {
        await navigator.clipboard.writeText(JSON.stringify(byKey[btn.dataset.copyRaw], null, 2));
        toast("已复制 JSON");
      } catch {
        toast("复制失败", true);
      }
    };
  });
}
