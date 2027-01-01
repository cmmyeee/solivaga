import { esc } from "../../md.js";
import { $, api, cacheHitStats, fmtTime, toast } from "../api.js";
import { getBotName, renderAvatarInner } from "../branding.js";
import { openExternalPluginPanelForChannel } from "../ext_panel.js?v=171";
import { openTurnInspectModal } from "../flow_viewer.js?v=171";
import { state, triggerLabel } from "../state.js";
import { channelCard, fmtMs, fmtTokens, kvBar, statCard, uiBus } from "../ui.js";

const FLOW_FILTERS = [
  ["all", "全部"],
  ["planner", "主脑"],
  ["vision", "看图"],
  ["memory", "整编"],
  ["autonomy", "自主"],
];
const STAGE_GROUPS = {
  planner: ["planner"],
  vision: ["vision_first_pass", "vision_read"],
  memory: ["consolidator", "compaction_diary"],
  autonomy: ["autonomy", "constitution_gate"],
};
const FLOW_LIMIT = 20;

function flowMatches(turn, key) {
  if (!key || key === "all") return true;
  const wanted = STAGE_GROUPS[key] || [];
  const stages = new Set(turn.stages || []);
  return wanted.some((s) => stages.has(s));
}

function roleUsage(usageItems) {
  const map = new Map();
  for (const u of usageItems || []) {
    const role = String(u.role || "other");
    if (role === "sensor") continue;
    const cur = map.get(role) || { role, calls: 0, prompt: 0, cached: 0, lat: 0, model: "" };
    const calls = Number(u.calls || 0);
    cur.calls += calls;
    cur.prompt += Number(u.prompt_tokens || 0);
    cur.cached += Number(u.cached_tokens || 0);
    cur.lat += Number(u.avg_latency_ms || 0) * calls;
    if (!cur.model && u.model_name) cur.model = String(u.model_name);
    map.set(role, cur);
  }
  return Array.from(map.values()).map((r) => ({
    ...r,
    hitPct: r.prompt > 0 ? Math.round((r.cached / r.prompt) * 100) : 0,
    avgMs: r.calls > 0 ? Math.round(r.lat / r.calls) : 0,
  }));
}

const ROLE_LABELS = { planner: "Planner", consolidator: "Consolidator", vision: "Vision", embedding: "Embedding" };

export async function renderHome(root, ctx) {
  const [chRes, flowRes, plgRes] = await Promise.all([
    api("/api/channels").catch(() => ({ channels: [], pending_outbox: 0 })),
    api("/api/brain/llm_flows?limit=80").catch(() => ({ turns: [] })),
    api("/api/plugins").catch(() => ({ plugins: [], external_plugins: [] })),
  ]);

  state.channels = chRes.channels || [];
  const channels = state.channels;
  let turns = (flowRes.turns || []).filter((t) => (t.steps || []).length > 0);
  const visionPlugin = (plgRes.plugins || []).find((p) => p.id === "vision") || {};
  const visionCache = visionPlugin.cache || {};
  const externalPlugins = plgRes.external_plugins || [];
  const hot = (state.brain && state.brain.hot_sessions) || {};

  // ------------------------------------------------------------------ builders
  const buildKpis = () => {
    const b = state.brain || {};
    const usageItems = (state.usage && state.usage.items) || [];
    const modelsCfg = state.modelsCfg || {};
    const totalCalls = usageItems.reduce((a, x) => a + Number(x.calls || 0), 0);
    const totalPromptTok = usageItems.reduce((a, x) => a + Number(x.prompt_tokens || 0), 0);
    const totalCompTok = usageItems.reduce((a, x) => a + Number(x.completion_tokens || 0), 0);
    const totalCached = usageItems.reduce((a, x) => a + Number(x.cached_tokens || 0), 0);
    const cacheStats = cacheHitStats(usageItems);
    const kvPct = Math.max(0, Math.min(100, Math.round(Number(cacheStats.hitPct ?? 0))));
    const plannerProvId = (modelsCfg.roles && modelsCfg.roles.planner) || "";
    const plannerProv = (modelsCfg.providers || []).find((p) => p.id === plannerProvId);
    const plannerLabel = (plannerProv && plannerProv.model) || plannerProvId || "未配置模型";
    const roles = roleUsage(usageItems);
    const visionHit = Math.round(Number(visionCache.summary_hit_rate || 0));
    const preparedHit = Math.round(Number(visionCache.prepared_hit_rate || 0));
    const hotActive = Number(hot.active_count || 0);
    const hotTotal = (hot.sessions || []).length;

    const roleRows = roles.length
      ? roles
          .slice(0, 4)
          .map((r) => `<div class="kv-row"><span>${esc(ROLE_LABELS[r.role] || r.role)}</span><b>${r.hitPct}% · ${fmtMs(r.avgMs)}</b></div>`)
          .join("")
      : `<div class="kv-row"><span>暂无调用</span><b>-</b></div>`;

    return [
      statCard({
        id: "wb-kpi-kv",
        label: "KV-Cache 命中率（24h）",
        value: `${kvPct}%`,
        barPct: kvPct,
        sub: `Planner: ${plannerLabel}`,
        foot: `<div class="kv-row"><span>缓存 / Prompt</span><b>${fmtTokens(totalCached)} / ${fmtTokens(totalPromptTok)}</b></div><div class="kv-row"><span>平均耗时</span><b>${fmtMs(cacheStats.avgMs)}</b></div>`,
      }),
      statCard({
        id: "wb-kpi-usage",
        label: "24h 调用与消耗",
        value: String(totalCalls),
        unit: "次",
        sub: `均耗时 ${fmtMs(cacheStats.avgMs)}`,
        foot: `<div class="kv-row"><span>Prompt</span><b>${fmtTokens(totalPromptTok)}</b></div><div class="kv-row"><span>补全</span><b>${fmtTokens(totalCompTok)}</b></div>`,
      }),
      statCard({
        id: "wb-kpi-vision",
        label: "视觉与热窗缓存",
        value: `${visionHit}%`,
        barPct: visionHit,
        sub: `视觉摘要命中 · 预处理命中 ${preparedHit}%`,
        foot: `<div class="kv-row"><span>缓存图</span><b>${Number(visionCache.count || 0)}/${Number(visionCache.max_files || 0)}</b></div><div class="kv-row"><span>${hot.enabled === false ? "热窗已关闭" : "活跃热窗"}</span><b>${hotActive}/${hotTotal || hotActive}</b></div>`,
      }),
      statCard({
        id: "wb-kpi-roles",
        label: "各角色模型缓存明细",
        value: fmtTokens(totalCached),
        unit: "缓存 tok",
        sub: "按角色聚合（命中率 · 平均延迟）",
        foot: roleRows,
      }),
    ].join("");
  };

  const buildFlowRows = () => {
    const filter = state.homeFlowFilter || "all";
    const shown = turns.filter((t) => flowMatches(t, filter)).slice(0, FLOW_LIMIT);
    if (!shown.length) {
      return `<div class="empty-state">当前筛选下暂无模型调用；发一句话或等群聊触发后，这里会实时出现调用记录。</div>`;
    }
    return shown
      .map((t, i) => {
        const hitPct = t.total_prompt_tokens > 0 ? Math.round((Number(t.total_cached_tokens || 0) / Number(t.total_prompt_tokens)) * 100) : 0;
        const tok = Number(t.total_prompt_tokens || 0) + Number(t.total_completion_tokens || 0);
        return `<button type="button" class="flow-row" data-wb-flow="${i}">
          <span class="status-dot ${t.all_ok === false ? "warn" : "ok"}" title="${t.all_ok === false ? "有步骤报错" : "全部成功"}"></span>
          <span class="num">${fmtTime(t.started_at)}</span>
          <span class="grow" title="${esc(t.stream_name || "")} · ${esc(triggerLabel(t.trigger_type))}"><strong>${esc(t.stream_name || "后台任务")}</strong> <span class="muted">· ${esc(triggerLabel(t.trigger_type))}</span></span>
          <span class="num">${(t.steps || []).length}步</span>
          <span class="num">${Number(t.total_latency_ms || 0)}ms</span>
          <span class="num">${hitPct}%</span>
          <span class="num col-tok">${fmtTokens(tok)}</span>
        </button>`;
      })
      .join("");
  };

  const shownTurns = () => turns.filter((t) => flowMatches(t, state.homeFlowFilter || "all")).slice(0, FLOW_LIMIT);

  // ---------------------------------------------------------------- page shell
  const b = state.brain || {};
  const st = b.self_state || {};
  const g = b.guard || {};
  const rb = g.risk_breaker || {};
  const streams = state.streams || [];
  const pendingProposals = Number(state.pendingProposalsCount || 0);
  const pendingOutbox = Number(chRes.pending_outbox ?? state.pendingOutboxCount ?? 0);
  const enabledStreams = streams.filter((s) => s.enabled).length;
  const totalUnread = streams.reduce((acc, s) => acc + Number(s.unread_count || 0), 0);
  const botName = getBotName();
  const speakStatus = rb.tripped
    ? { cls: "red", text: "风控已熔断" }
    : g.paused_speaking
      ? { cls: "amber", text: "发言已暂停" }
      : { cls: "green", text: "运行正常" };
  const val = Number(st.mood_valence ?? 0);
  const valSign = val >= 0 ? `+${val.toFixed(2)}` : val.toFixed(2);

  const alerts = [];
  if (rb.tripped) alerts.push({ level: "danger", text: `风控熔断已触发：${rb.reason || "请检查通道连接和频率设置"}`, cta: "前往解除", action: "goto_qq" });
  if (pendingProposals > 0) alerts.push({ level: "amber", text: `有 ${pendingProposals} 条待你确认的自我认知或技能更新`, cta: "去审阅", action: "goto_growth" });
  if (pendingOutbox > 0) alerts.push({ level: "amber", text: `有 ${pendingOutbox} 条外发草稿等待确认发送`, cta: "去看看", action: "goto_channels" });
  if (g.paused_speaking) alerts.push({ level: "amber", text: "当前处于全局暂停发言状态，所有渠道（含网页直聊）的自动回复都会被拦截", cta: "恢复发言", action: "toggle_speak" });
  channels.forEach((c) => {
    const h = c.health || {};
    if (c.platform_id !== "web" && h.enabled && h.status !== "running") {
      alerts.push({ level: "warn", text: `${c.display_name || c.platform_id} 已启用但当前未在线（${h.status || "unknown"}）`, cta: "检查通道", action: "goto_channels" });
    }
  });
  const hasDanger = alerts.some((a) => a.level === "danger");

  const enabledChannels = channels.filter((c) => c.health && c.health.enabled !== false && c.health.status !== "disabled");
  const runningChannels = enabledChannels.filter((c) => c.health.status === "running");
  const hasExternal = externalPlugins.length > 0 || channels.some((c) => !["web", "qq", "bilibili"].includes(c.platform_id));

  const channelActions = (ch) => {
    const pid = String(ch.platform_id || "");
    if (pid === "web") return `<button type="button" class="btn xs tonal" data-wb-go="chat">进入对话</button>`;
    if (pid === "qq") return `<button type="button" class="btn xs tonal" data-wb-go="channels:qq">配置</button>`;
    if (pid === "bilibili") return `<button type="button" class="btn xs tonal" data-wb-go="channels:bilibili">配置</button>`;
    return `<button type="button" class="btn xs primary" data-wb-ext-panel="${esc(pid)}">⚙️ 配置通道</button>`;
  };

  const topStreams = [...streams]
    .sort((a, c) => Number(c.unread_count || 0) - Number(a.unread_count || 0) || Number(c.last_msg_at || 0) - Number(a.last_msg_at || 0))
    .slice(0, 6);

  root.innerHTML = `
    <div class="wb">
      <section class="panel wb-status" style="margin-bottom:0">
        <div class="wb-status-left">
          <div class="wb-avatar">${renderAvatarInner()}</div>
          <div style="min-width:0">
            <div class="row" style="gap:8px"><h1 class="wb-name">${esc(botName)}</h1><span class="badge ${speakStatus.cls}">${speakStatus.text}</span></div>
            <div class="wb-meta">
              <span>情绪：<b>${esc(st.mood_label || "平静")}</b> (${valSign})</span>
              <span>· 通道 ${runningChannels.length}/${enabledChannels.length} 在线</span>
              <span>· 会话 ${enabledStreams}/${streams.length} 监听</span>
              ${totalUnread ? `<span>· 未读 <b>${totalUnread}</b></span>` : ""}
            </div>
          </div>
        </div>
        <div class="wb-actions">
          <button type="button" class="btn primary" data-wb-go="chat">进入对话</button>
          <button type="button" class="btn small ${g.paused_speaking ? "tonal" : ""}" data-home-act="toggle_speak">${g.paused_speaking ? "恢复发言" : "暂停发言"}</button>
          <button type="button" class="btn small" data-home-act="consolidate_now">整理记忆</button>
        </div>
      </section>

      ${
        alerts.length
          ? `<section class="wb-alerts ${hasDanger ? "danger" : ""}">
              <div class="wb-alert-title">⚠ 待处理 (${alerts.length})</div>
              ${alerts
                .map(
                  (a) => `<div class="wb-alert-row"><span>${esc(a.text)}</span><button type="button" class="btn xs ${a.level === "danger" ? "danger" : "primary"}" data-home-act="${esc(a.action)}">${esc(a.cta)}</button></div>`,
                )
                .join("")}
            </section>`
          : ""
      }

      <section class="wb-kpis" id="wb-kpis">${buildKpis()}</section>

      <section class="panel" style="margin-bottom:0">
        <div class="panel-header">
          <div><h2>全平台状态 (${runningChannels.length}/${enabledChannels.length} 在线)</h2><small>通道与扩展彻底解耦：这里只看连接状态，插件与能力在「插件与能力」</small></div>
          <div class="row" style="gap:6px">
            <button type="button" class="btn small tonal" data-wb-go="channels:hub">外发审阅箱${pendingOutbox ? ` (${pendingOutbox})` : ""} →</button>
            <button type="button" class="btn small" data-wb-go="channels:hub">全部通道 →</button>
          </div>
        </div>
        <div class="panel-body">
          <div class="ch-grid">
            ${channels
              .map((ch) => channelCard(ch, { toggleAttr: "data-wb-ch-toggle", actionsHtml: channelActions(ch) }))
              .join("")}
            ${
              hasExternal
                ? ""
                : `<article class="ch-card" style="border-style:dashed;opacity:.82">
                    <div class="ch-card-top"><div class="ch-card-name"><strong>更多通道</strong></div><span class="badge">可扩展</span></div>
                    <small class="ch-card-desc">外部通道通过通用 ChannelAdapter + Plugin SDK 接入；前往「插件与能力」查看与安装。</small>
                    <div class="ch-card-actions"><button type="button" class="btn xs tonal" data-wb-go="extensions:plugins">前往插件与能力 →</button></div>
                  </article>`
            }
          </div>
        </div>
      </section>

      <div class="wb-grid">
        <section class="panel" style="margin-bottom:0">
          <div class="panel-header">
            <div><h2>实时模型调用记录</h2><small id="wb-flow-count">最近 ${turns.length} 个回合（点击任意一行 → 透视 Prompt / 工具 / 回复）</small></div>
            <div class="row" style="gap:6px">
              <div class="filter-pills" id="wb-flow-filters">
                ${FLOW_FILTERS.map(([k, lbl]) => `<button type="button" class="filter-pill ${(state.homeFlowFilter || "all") === k ? "active" : ""}" data-wb-flow-filter="${k}">${lbl}</button>`).join("")}
              </div>
              <button type="button" class="btn xs" id="wb-flow-refresh" title="重新拉取调用记录">↻</button>
            </div>
          </div>
          <div class="panel-body" style="padding:10px 12px">
            <div class="flow-row head">
              <span></span><span>时间</span><span>会话 / 触发</span><span class="num">步数</span><span class="num">耗时</span><span class="num">缓存</span><span class="num col-tok">Tokens</span>
            </div>
            <div class="flow-table" id="wb-flow-list">${buildFlowRows()}</div>
          </div>
        </section>

        <section class="panel" style="margin-bottom:0">
          <div class="panel-header">
            <div><h2>活跃会话 (${enabledStreams}/${streams.length})</h2><small>按未读与最近活跃排序</small></div>
            <button type="button" class="btn xs" data-wb-go="chat">全部对话 →</button>
          </div>
          <div class="panel-body" style="padding:10px 12px">
            ${
              topStreams.length
                ? topStreams
                    .map((s) => {
                      const tag = s.platform === "bilibili" ? "B站" : s.chat_type === "group" ? "群聊" : s.chat_type === "private" ? "私聊" : "网页";
                      return `<button type="button" class="wb-stream-row" data-jump-stream="${esc(s.stream_id)}">
                        <span class="tag">${tag}</span>
                        <span class="name">${esc(s.chat_name || s.stream_id)}</span>
                        ${s.unread_count ? `<span class="badge amber">未读 ${s.unread_count}</span>` : `<span class="badge ${s.enabled ? "green" : ""}">${s.enabled ? "监听中" : "已静音"}</span>`}
                      </button>`;
                    })
                    .join("")
                : `<div class="empty-state">暂无会话窗口</div>`
            }
          </div>
        </section>
      </div>
    </div>
  `;

  // ---------------------------------------------------------------- handlers
  root.querySelectorAll("[data-wb-go]").forEach((btn) => {
    btn.onclick = () => {
      const [pg, sub] = String(btn.dataset.wbGo || "").split(":");
      if (pg && ctx.navigate) ctx.navigate(pg, sub || "");
    };
  });

  root.querySelectorAll("[data-wb-ext-panel]").forEach((btn) => {
    btn.onclick = async () => {
      const ok = await openExternalPluginPanelForChannel(btn.dataset.wbExtPanel);
      if (!ok && ctx.navigate) ctx.navigate("extensions", "plugins");
    };
  });

  root.querySelectorAll("[data-wb-ch-toggle]").forEach((sw) => {
    sw.onchange = async (e) => {
      const pid = sw.dataset.wbChToggle;
      try {
        await api(`/api/channels/${encodeURIComponent(pid)}/toggle`, {
          method: "POST",
          body: JSON.stringify({ enabled: e.target.checked }),
        });
        toast(`${pid} 通道已${e.target.checked ? "启用" : "停用"}`);
        await ctx.syncTopBar();
        await ctx.renderPage();
      } catch (err) {
        toast(`切换失败: ${err.message || err}`, true);
        e.target.checked = !e.target.checked;
      }
    };
  });

  root.querySelectorAll("[data-jump-stream]").forEach((btn) => {
    btn.onclick = () => {
      state.activeStreamId = btn.dataset.jumpStream;
      if (ctx.navigate) ctx.navigate("chat");
    };
  });

  root.querySelectorAll("[data-wb-flow-filter]").forEach((btn) => {
    btn.onclick = () => {
      state.homeFlowFilter = btn.dataset.wbFlowFilter;
      root.querySelectorAll("[data-wb-flow-filter]").forEach((b) => b.classList.toggle("active", b === btn));
      const list = $("wb-flow-list");
      if (list) list.innerHTML = buildFlowRows();
    };
  });

  // 单一点击委托：局部刷新后无需重复绑定
  const flowHost = $("wb-flow-list");
  if (flowHost) {
    flowHost.onclick = (e) => {
      const row = e.target.closest("[data-wb-flow]");
      if (!row) return;
      const turn = shownTurns()[Number(row.dataset.wbFlow)];
      if (turn) openTurnInspectModal(turn, ctx);
    };
  }

  root.querySelectorAll("[data-home-act]").forEach((btn) => {
    btn.onclick = async () => {
      const act = btn.dataset.homeAct;
      if (act === "goto_growth") return ctx.navigate("memory", "growth");
      if (act === "goto_channels") return ctx.navigate("channels", "hub");
      if (act === "goto_qq") return ctx.navigate("channels", "qq");
      if (act === "toggle_speak") {
        const paused = Boolean(g.paused_speaking);
        await api("/api/brain/control", {
          method: "POST",
          body: JSON.stringify({ action: paused ? "resume_speaking" : "pause_speaking" }),
        });
        toast(paused ? "已恢复说话" : "已暂停说话");
        return ctx.renderPage();
      }
      if (act === "consolidate_now") {
        toast("正在整理记忆...");
        const r = await api("/api/brain/control", { method: "POST", body: JSON.stringify({ action: "consolidate_now" }) });
        toast(`记忆整理完成：新增 ${r.hot_added || 0} 条`);
        return ctx.renderPage();
      }
    };
  });

  // ------------------------------------------------- in-place live refresh
  const refreshLive = async () => {
    const dlg = $("modal-dialog");
    if (dlg && dlg.open) return;
    try {
      const [fRes, uRes] = await Promise.all([
        api("/api/brain/llm_flows?limit=80"),
        api("/api/usage").catch(() => null),
      ]);
      turns = (fRes.turns || []).filter((t) => (t.steps || []).length > 0);
      if (uRes) state.usage = uRes;
      const kpi = $("wb-kpis");
      if (kpi) kpi.innerHTML = buildKpis();
      const cnt = $("wb-flow-count");
      if (cnt) cnt.textContent = `最近 ${turns.length} 个回合（点击任意一行 → 透视 Prompt / 工具 / 回复）`;
      const list = $("wb-flow-list");
      if (list) list.innerHTML = buildFlowRows();
    } catch {
      /* 静默：下次事件再试 */
    }
  };

  const scheduleLive = () => {
    if (state.page !== "home") return;
    if (state._homeFlowTimer) return;
    state._homeFlowTimer = setTimeout(async () => {
      state._homeFlowTimer = null;
      if (state.page !== "home") return;
      await refreshLive();
    }, 1200);
  };

  const rerenderSoon = () => {
    if (state.page !== "home") return;
    const dlg = $("modal-dialog");
    if (dlg && dlg.open) return;
    ctx.renderPage();
  };

  if (ctx.onBus) {
    ctx.onBus("llm:call", scheduleLive);
    ctx.onBus("outbox:changed", rerenderSoon);
    ctx.onBus("growth:changed", rerenderSoon);
    ctx.onBus("channels:changed", () => {
      if (state.page === "home") ctx.renderPage();
    });
  } else {
    state._homeLiveOff = uiBus.on("llm:call", scheduleLive);
  }

  const refreshBtn = $("wb-flow-refresh");
  if (refreshBtn) refreshBtn.onclick = () => refreshLive();
}
