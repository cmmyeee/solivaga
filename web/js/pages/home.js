import { esc } from "../../md.js";
import { $, api, cacheHitStats, fmtTime, toast } from "../api.js";
import { getBotName, getBrandingData, renderAvatarInner } from "../branding.js";
import { openOnboardingModal } from "../onboarding.js";
import { state, triggerLabel } from "../state.js";

function fmtTokens(n) {
  const v = Number(n || 0);
  if (v >= 1_000_000) return `${(v / 1_000_000).toFixed(2)}M`;
  if (v >= 1_000) return `${(v / 1_000).toFixed(1)}K`;
  return String(v);
}

function resolvePortraitUrl(branding) {
  const assets = Array.isArray(branding.local_assets) ? branding.local_assets : [];
  const portraitAsset =
    assets.find((a) => /portrait/i.test(String(a.name || ""))) ||
    assets.find((a) => /starlit|banner/i.test(String(a.name || "")));
  return branding.resolved_banner_url || (portraitAsset && portraitAsset.url) || branding.resolved_avatar_url || "";
}

export async function renderHome(root, ctx) {
  const [chRes, propRes, skRes, mcpRes, smRes] = await Promise.all([
    api("/api/channels").catch(() => ({ channels: [], pending_outbox: 0 })),
    api("/api/growth/proposals?status=pending&limit=5").catch(() => ({ items: [], pending_count: 0, config: {} })),
    api("/api/skills?include_archived=false").catch(() => ({ items: [], enabled: true })),
    api("/api/mcp/servers").catch(() => ({ servers: [], connected_count: 0, total_tools: 0, enabled: true })),
    api("/api/self_model").catch(() => ({ beliefs: [], retired_beliefs: [], markdown: "" })),
  ]);

  const b = state.brain || {};
  const st = b.self_state || {};
  const g = b.guard || {};
  const rb = g.risk_breaker || {};
  const ob = b.onebot || {};
  const hs = b.hot_sessions || {};
  const streams = state.streams || [];
  const modelsCfg = state.modelsCfg || {};
  const usageItems = (state.usage && state.usage.items) || [];

  const pendingProposals = Number(propRes.pending_count || 0);
  const pendingOutbox = Number(chRes.pending_outbox || 0);
  const channels = chRes.channels || [];
  const activeSkills = (skRes.items || []).filter((x) => x.status === "active");
  const activeBeliefs = smRes.beliefs || smRes.active_beliefs || [];
  const retiredBeliefs = smRes.retired_beliefs || [];
  const mcpConnected = Number(mcpRes.connected_count || 0);
  const mcpTools = Number(mcpRes.total_tools || 0);
  const totalUnread = streams.reduce((acc, s) => acc + Number(s.unread_count || 0), 0);
  const enabledStreams = streams.filter((s) => s.enabled).length;
  const activeHotCount = (hs.sessions || []).length;

  const totalCalls = usageItems.reduce((a, x) => a + Number(x.calls || 0), 0);
  const totalPromptTok = usageItems.reduce((a, x) => a + Number(x.prompt_tokens || 0), 0);
  const totalCompTok = usageItems.reduce((a, x) => a + Number(x.completion_tokens || 0), 0);
  const cacheStats = cacheHitStats(usageItems);
  const kvPct = Math.max(0, Math.min(100, Math.round(Number(cacheStats.hitPct ?? cacheStats.ratePct ?? 0))));
  const plannerProvId = (modelsCfg.roles && modelsCfg.roles.planner) || "";
  const plannerProv = (modelsCfg.providers || []).find((p) => p.id === plannerProvId);

  const branding = getBrandingData();
  const botName = getBotName();
  const portraitUrl = resolvePortraitUrl(branding);
  const valence = Number(st.mood_valence ?? 0);
  const litCells = Math.max(1, Math.min(12, Math.round(((valence + 1) / 2) * 12)));
  const valSign = valence >= 0 ? `+${valence.toFixed(2)}` : valence.toFixed(2);

  // Priority alerts (ONLY rendered when action is actually needed)
  const alerts = [];
  if (rb.tripped) {
    alerts.push({
      level: "danger",
      code: "RISK.TRIPPED",
      text: `风控熔断触发：${rb.reason || "请检查通道状态"}`,
      cta: "前往解除",
      action: "goto_qq",
    });
  }
  if (pendingProposals > 0) {
    alerts.push({
      level: "amber",
      code: "PR.PENDING",
      text: `有 ${pendingProposals} 条待审阅的自我成长 / 软技能提案`,
      cta: "立即审阅",
      action: "goto_growth",
    });
  }
  if (pendingOutbox > 0) {
    alerts.push({
      level: "amber",
      code: "OUTBOX.WAIT",
      text: `有 ${pendingOutbox} 条 B站/跨平台外发草稿等待放行`,
      cta: "前往放行",
      action: "goto_channels",
    });
  }
  if (g.paused_speaking) {
    alerts.push({
      level: "amber",
      code: "SPEAK.MUTED",
      text: "全局发言当前处于暂停静默状态",
      cta: "一键恢复",
      action: "toggle_speak",
    });
  }
  if (ob.enabled && !ob.online) {
    alerts.push({
      level: "warn",
      code: "QQ.OFFLINE",
      text: `QQ 通道已启用但未在线 (${ob.status || "disconnected"})`,
      cta: "检查连接",
      action: "goto_qq",
    });
  }

  const hasDanger = alerts.some((a) => a.level === "danger");
  const hasAlert = alerts.length > 0;

  const topStreams = [...streams]
    .sort((a, c) => Number(c.unread_count || 0) - Number(a.unread_count || 0) || Number(c.last_msg_at || 0) - Number(a.last_msg_at || 0))
    .slice(0, 6);
  const recentThoughts = (b.recent_thoughts || []).slice(0, 5);

  const moodCellsHtml = Array.from({ length: 12 }, (_, i) => {
    const lit = i < litCells;
    const tone = i >= 8 ? "gold" : "cyan";
    return `<span class="ak-cell ${lit ? `lit ${tone}` : ""}"></span>`;
  }).join("");

  const channelChipsHtml = channels.length
    ? channels
        .map((c) => {
          const h = c.health || {};
          const cls = h.status === "running" ? "ok" : h.enabled ? "warn" : "";
          return `<span class="ak-ch-tag ${cls}"><i></i>${esc(c.display_name || c.platform_id)}</span>`;
        })
        .join("")
    : `<span class="ak-ch-tag ${ob.online ? "ok" : ""}"><i></i>QQ</span><span class="ak-ch-tag ok"><i></i>Web</span>`;

  root.innerHTML = `
    <div class="ak-home">
      <!-- 1. COMPACT RHODES OPERATOR COMMAND BANNER (Immediate Identity + Live Controls) -->
      <section class="ak-cmd-hero">
        ${
          portraitUrl
            ? `<img class="ak-cmd-hero-bg" src="${esc(portraitUrl)}" alt="" style="object-position:${esc(branding.branding.avatar_focus || "50% 24%")}" onerror="this.remove();" />`
            : ""
        }
        <div class="ak-cmd-hero-halftone" aria-hidden="true"></div>
        <div class="ak-cmd-hero-scrim" aria-hidden="true"></div>
        <span class="ak-reticle tl" aria-hidden="true"></span>
        <span class="ak-reticle tr" aria-hidden="true"></span>
        <span class="ak-reticle bl" aria-hidden="true"></span>
        <span class="ak-reticle br" aria-hidden="true"></span>

        <div class="ak-cmd-hero-inner">
          <div class="ak-cmd-op-left">
            <div class="ak-cmd-av">
              ${renderAvatarInner()}
              <span class="ak-stage-code">OP-01</span>
            </div>
            <div class="ak-cmd-op-meta">
              <div class="row" style="gap:8px;align-items:center">
                <h1 class="ak-cmd-name">${esc(botName)}</h1>
                <span class="ak-stage-pill"><i class="dot"></i>${esc(st.mood_label || "平静")} ${valSign}</span>
                <span class="ak-cmd-stat-pill">热窗 <b>${activeHotCount}</b></span>
                <span class="ak-cmd-stat-pill">未读 <b>${totalUnread}</b></span>
              </div>
              <div class="ak-cmd-subrow">
                <div class="ak-seg-gauge compact" title="情绪稳定度">${moodCellsHtml}</div>
                <div class="ak-tile-pills">${channelChipsHtml}</div>
              </div>
            </div>
          </div>

          <div class="ak-cmd-op-actions">
            <button type="button" class="btn ak-cta-primary ak-cta-inline" data-home-act="goto_chat">
              <span>▶ 进入对话现场</span>
              <span class="ak-mono-code">01 // COMMS</span>
            </button>
            <div class="row" style="gap:6px">
              <button type="button" class="btn small ${g.paused_speaking ? "primary" : "warn"}" data-home-act="toggle_speak">
                ${g.paused_speaking ? "▶ 恢复发言" : "⏸ 暂停发言"}
              </button>
              <button type="button" class="btn small" data-home-act="consolidate_now">⚡ 整理记忆</button>
              <button type="button" class="btn small" data-home-act="sleep_consolidate">🌙 睡眠复盘</button>
            </div>
          </div>
        </div>
      </section>

      <!-- 2. PRIORITY ATTENTION BAR (Only expands into hazard banner when action is needed) -->
      ${
        hasAlert
          ? `<section class="ak-hazard-banner ${hasDanger ? "is-danger" : "is-amber"}">
              <div class="ak-hazard-stripe" aria-hidden="true"></div>
              <div class="ak-hazard-body">
                <div class="ak-hazard-head">
                  <span class="ak-code-tag ${hasDanger ? "danger" : "amber"}">ATTENTION // ${alerts.length} 项待处理</span>
                  <small>需要你确认或处理的优先事项</small>
                </div>
                <div class="ak-alert-list">
                  ${alerts
                    .map(
                      (a) => `<div class="ak-alert-row">
                        <span class="ak-mono-code">[${esc(a.code)}]</span>
                        <span class="ak-alert-text">${esc(a.text)}</span>
                        <button type="button" class="btn xs ${a.level === "danger" ? "danger" : "primary"}" data-home-act="${esc(a.action)}">${esc(a.cta)} →</button>
                      </div>`,
                    )
                    .join("")}
                </div>
              </div>
            </section>`
          : ""
      }

      <!-- 3. ABOVE-THE-FOLD MAIN FOCUS SPLIT: LIVE ACTIVITY (LEFT) + ARKNIGHTS STATUS MATRIX (RIGHT) -->
      <div class="ak-focus-grid">
        <!-- LEFT COLUMN: WHAT IS HAPPENING RIGHT NOW -->
        <div class="ak-focus-col">
          <section class="panel" style="margin-bottom:0">
            <div class="panel-header">
              <div>
                <span class="ak-eyebrow">01 // LIVE CHANNELS</span>
                <h2>活跃会话直达 (${enabledStreams}/${streams.length})</h2>
              </div>
              <button type="button" class="btn xs primary" data-home-act="goto_chat">打开对话现场 →</button>
            </div>
            <div class="panel-body" style="padding:10px 12px">
              ${
                topStreams.length
                  ? `<div class="ak-feed-list">${topStreams
                      .map((s) => {
                        const tag = s.platform === "bilibili" ? "BILI" : s.chat_type === "group" ? "QQ群" : s.chat_type === "private" ? "私聊" : "WEB";
                        return `<button type="button" class="ak-feed-row" data-jump-stream="${esc(s.stream_id)}">
                          <span class="ak-feed-tag">${tag}</span>
                          <span class="ak-feed-main"><strong>${esc(s.chat_name || s.stream_id)}</strong></span>
                          ${s.unread_count ? `<span class="badge amber">未读 ${s.unread_count}</span>` : `<span class="badge ${s.enabled ? "green" : ""}">${s.enabled ? "监听中" : "静音"}</span>`}
                          <span class="ak-mono-code">→</span>
                        </button>`;
                      })
                      .join("")}</div>`
                  : `<div class="empty-state" style="padding:18px">暂无会话窗口</div>`
              }
            </div>
          </section>

          <section class="panel" style="margin-bottom:0">
            <div class="panel-header">
              <div>
                <span class="ak-eyebrow">05 // RECENT DECISIONS</span>
                <h2>最近主脑说了什么</h2>
              </div>
              <button type="button" class="btn xs" data-home-act="goto_debug">LLM 调用流 →</button>
            </div>
            <div class="panel-body" style="padding:10px 12px">
              ${
                recentThoughts.length
                  ? `<div class="ak-feed-list">${recentThoughts
                      .map((t) => {
                        const spoke = t.decision === "spoke";
                        const decision = (t.bubbles && t.bubbles.length ? t.bubbles[0] : "") || t.thought || (spoke ? "已发言" : t.decision || "保持静默");
                        return `<div class="ak-feed-row static">
                          <span class="ak-mono-code">${fmtTime(t.created_at || t.ts)}</span>
                          <span class="badge ${spoke ? "green" : ""}">${spoke ? "已发言" : "静默"}</span>
                          <span class="badge accent">${esc(triggerLabel(t.trigger_type || t.trigger))}</span>
                          <span class="ak-feed-main" title="${esc(String(decision))}">${esc(String(decision).slice(0, 80))}</span>
                        </div>`;
                      })
                      .join("")}</div>`
                  : `<div class="empty-state" style="padding:18px">暂无近期主脑决策记录</div>`
              }
            </div>
          </section>
        </div>

        <!-- RIGHT COLUMN: HIGH-CONTRAST ARKNIGHTS TACTICAL TILES -->
        <div class="ak-focus-col">
          <div class="ak-tile-grid">
            <!-- TILE 01: STARK TITANIUM-WHITE HERO SLAB -->
            <article class="ak-tile ak-tile-hero" role="button" tabindex="0" data-nav-tile="channels:hub">
              <div class="ak-tile-top">
                <span class="ak-tile-idx">01 // COMMS</span>
                <span class="ak-hero-tag ${pendingOutbox > 0 ? "amber" : ""}">${pendingOutbox > 0 ? `草稿 ${pendingOutbox}` : "多通道"}</span>
              </div>
              <div class="ak-tile-kpi">
                <span class="ak-kpi-num">${enabledStreams}</span>
                <span class="ak-kpi-unit">活跃窗口 · ${totalUnread} 未读</span>
              </div>
              <div class="ak-tile-foot">
                <span>平台接入 & 外发草稿箱</span>
                <span class="ak-arrow">OPEN →</span>
              </div>
            </article>

            <!-- TILE 02: ORIGINIUM EVOLUTION SLAB -->
            <article class="ak-tile ak-tile-amber ${pendingProposals > 0 ? "ak-tile-alert" : ""}" role="button" tabindex="0" data-nav-tile="memory:growth">
              <div class="ak-tile-top">
                <span class="ak-tile-idx">02 // GROWTH</span>
                <span class="badge ${pendingProposals > 0 ? "amber" : "accent"}">${pendingProposals > 0 ? `待审 ${pendingProposals}` : "PR 护栏"}</span>
              </div>
              <div class="ak-tile-kpi">
                <span class="ak-kpi-num">${pendingProposals > 0 ? pendingProposals : activeSkills.length}</span>
                <span class="ak-kpi-unit">${pendingProposals > 0 ? "待审 PR 提案" : "生效软技能"}</span>
              </div>
              <div class="ak-tile-foot">
                <span>信念 ${activeBeliefs.length} · 可复活 ${retiredBeliefs.length}</span>
                <span class="ak-arrow">REVIEW →</span>
              </div>
            </article>

            <!-- TILE 03: PRTS CYAN NEURAL & MCP SLAB -->
            <article class="ak-tile ak-tile-cyan" role="button" tabindex="0" data-nav-tile="brain:routing">
              <div class="ak-tile-top">
                <span class="ak-tile-idx">03 // NEURAL</span>
                <span class="badge ${mcpConnected > 0 ? "green" : ""}">MCP ${mcpConnected} 台</span>
              </div>
              <div class="ak-tile-kpi">
                <span class="ak-kpi-num">${totalCalls}</span>
                <span class="ak-kpi-unit">次 · ${fmtTokens(totalPromptTok + totalCompTok)}</span>
              </div>
              <div class="ak-kv-strip">
                <div class="row-between" style="font-size:11px">
                  <span class="muted" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:140px">${esc((plannerProv && plannerProv.model) || plannerProvId || "未绑定")}</span>
                  <span class="ak-mono-code">KV ${kvPct}%</span>
                </div>
                <div class="ak-kv-bar"><i style="width:${kvPct}%"></i></div>
              </div>
              <div class="ak-tile-foot">
                <span>模型路由 · 桥接 ${mcpTools} 工具</span>
                <span class="ak-arrow">CONFIG →</span>
              </div>
            </article>

            <!-- TILE 04: CLASSIFIED SELF-ARCHIVE -->
            <article class="ak-tile ak-tile-archive" role="button" tabindex="0" data-nav-tile="memory:self_model">
              <div class="ak-tile-top">
                <span class="ak-tile-idx">04 // SELF.MD</span>
                <span class="ak-dossier-stamp">${activeBeliefs.length} 信念</span>
              </div>
              <div class="ak-self-preview">
                ${
                  activeBeliefs.length
                    ? activeBeliefs
                        .slice(0, 2)
                        .map(
                          (bl, i) => `<div class="ak-belief-line">
                            <span class="ak-belief-num">0${i + 1}</span>
                            <span>${esc(String(bl.statement || "").slice(0, 56))}</span>
                          </div>`,
                        )
                        .join("")
                    : `<div class="ak-belief-line muted"><span class="ak-belief-num">--</span><span>当前无生效信念，可一键复活历史退役信念</span></div>`
                }
              </div>
              <div class="ak-tile-foot">
                <span>人设与活体自我档案</span>
                <span class="ak-arrow">ARCHIVE →</span>
              </div>
            </article>
          </div>

          <!-- QUICK DIRECT JUMP STRIP (1-Click to Most Used Deep Views) -->
          <section class="panel" style="margin-bottom:0">
            <div class="panel-header" style="padding:8px 14px">
              <span class="ak-eyebrow">QUICK ACCESS // 高频直达</span>
              <button type="button" class="btn xs tonal" data-home-act="open_guide">新人教程 →</button>
            </div>
            <div class="panel-body" style="padding:10px 12px">
              <div class="ak-quick-links">
                <button type="button" class="ak-qlink" data-nav-tile="channels:qq"><strong>QQ 登录与风控</strong><small>Anchor · 群白名单</small></button>
                <button type="button" class="ak-qlink" data-nav-tile="channels:mcp"><strong>MCP 扩展中心</strong><small>${mcpConnected} 台 · ${mcpTools} 工具</small></button>
                <button type="button" class="ak-qlink" data-nav-tile="brain:prompts"><strong>提示词工作室</strong><small>Prompt 热覆盖</small></button>
                <button type="button" class="ak-qlink" data-nav-tile="memory:persons"><strong>人物关系档案</strong><small>槽位 · 跨端绑定</small></button>
              </div>
            </div>
          </section>
        </div>
      </div>
    </div>
  `;

  root.querySelectorAll("[data-nav-tile]").forEach((el) => {
    const activate = () => {
      const [p, sub] = String(el.dataset.navTile || "").split(":");
      if (p) ctx.navigate(p, sub || "");
    };
    el.onclick = activate;
    if (el.tagName !== "BUTTON") {
      el.onkeydown = (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          activate();
        }
      };
    }
  });

  root.querySelectorAll("[data-jump-stream]").forEach((btn) => {
    btn.onclick = () => {
      state.activeStreamId = btn.dataset.jumpStream;
      ctx.navigate("chat");
    };
  });

  root.querySelectorAll("[data-home-act]").forEach((btn) => {
    btn.onclick = async () => {
      const act = btn.dataset.homeAct;
      if (act === "open_guide") return openOnboardingModal(ctx);
      if (act === "goto_chat") return ctx.navigate("chat");
      if (act === "goto_growth") return ctx.navigate("memory", "growth");
      if (act === "goto_channels") return ctx.navigate("channels", "hub");
      if (act === "goto_qq") return ctx.navigate("channels", "qq");
      if (act === "goto_debug") return ctx.navigate("debug", "flow");
      if (act === "toggle_speak") {
        const paused = Boolean(g.paused_speaking);
        await api("/api/brain/control", {
          method: "POST",
          body: JSON.stringify({ action: paused ? "resume_speaking" : "pause_speaking" }),
        });
        toast(paused ? "已恢复全局发言" : "已暂停全局发言");
        return ctx.renderPage();
      }
      if (act === "consolidate_now") {
        toast("正在执行记忆整编...");
        const r = await api("/api/brain/control", { method: "POST", body: JSON.stringify({ action: "consolidate_now" }) });
        toast(`记忆整理完成：新增事件 +${r.hot_added || 0}`);
        return ctx.renderPage();
      }
      if (act === "sleep_consolidate") {
        toast("正在触发睡眠自我复盘（结果将进入 PR 提案箱）...");
        const r = await api("/api/self_model/consolidate", { method: "POST", body: JSON.stringify({}) });
        toast(r.status === "proposed" ? "复盘完成：已提交至 PR 成长提案箱" : `复盘完成 (${r.status || "ok"})`);
        return ctx.renderPage();
      }
    };
  });

  window.__sfRefreshHome = () => {
    if (state.page === "home") renderHome(root, ctx);
  };
}
