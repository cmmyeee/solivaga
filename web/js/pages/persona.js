import { esc, renderInlineMarkdown, renderMarkdown } from "../../md.js";
import { $, api, computeOnlineDays, fmtDateTime, toast, toggleSwitchHtml } from "../api.js";
import { getBotName, loadBranding, openBrandingStudioModal } from "../branding.js";
import { state } from "../state.js";

const SEC_BADGE = {
  identity: { label: "自我认知", cls: "accent" },
  interests_and_life: { label: "近期关注", cls: "gold" },
  social_resonance: { label: "人际体会", cls: "green" },
  voice_awareness: { label: "表达自觉", cls: "" },
};

export async function renderPersona(root, ctx, opts = {}) {
  const embedded = Boolean(opts && opts.embedded);
  if (opts && opts.embeddedTab) {
    state.personaTab = opts.embeddedTab;
  }
  const rerender = () => renderPersona(root, ctx, embedded ? { embedded, embeddedTab: state.personaTab } : { embedded });
  const [p, sm, cfg, demoRes, promptsRes] = await Promise.all([
    api("/api/config/persona"),
    api("/api/self_model").catch(() => ({
      version: 0,
      markdown: "",
      sections: [],
      beliefs: [],
      snapshots: [],
      char_count: 0,
      char_budget: 400,
      schedule: { enabled: true, mode: "daily_time", interval_hours: 24, daily_time: "03:30" },
    })),
    api("/api/config/app"),
    api("/api/config/dialogue_demos").catch(() => ({ custom: [], builtin_count: 0 })),
    api("/api/config/prompts").catch(() => ({ items: [] })),
  ]);
  state.appCfg = cfg;
  const pCfg = cfg.persona || {};
  const bornRaw = String(pCfg.born_date || p.born_date || "");
  const bornDays = computeOnlineDays(bornRaw);
  const botName = String(pCfg.name || getBotName() || "").trim();
  const ownerName = String(pCfg.owner_name || "主人").trim();
  const botAliases = Array.isArray(pCfg.aliases) ? pCfg.aliases : [];
  const otherBotAliases = Array.isArray(pCfg.other_bot_aliases) ? pCfg.other_bot_aliases : [];
  const customDemos = (demoRes && demoRes.custom) || [];
  const plannerRulesItem = ((promptsRes && promptsRes.items) || []).find((x) => x.key === "planner_rules") || null;
  const sched = sm.schedule || { enabled: true, mode: "interval", interval_hours: 6, daily_time: "03:30" };

  root.innerHTML = embedded
    ? `<div class="row-between" style="margin-bottom:10px">
        <span style="padding:2px 0;font-size:12px;color:var(--muted)">
          ${state.personaTab === "self_model"
            ? `SELF.md v${Number(sm.version || 0)} · ${Number(sm.char_count || 0)}/${Number(sm.char_budget || 400)} 字`
            : state.personaTab === "voice"
              ? `常驻对话示范 · 自定义 ${customDemos.length} 组`
              : `核心主干 persona.md${bornDays ? ` · 上线第 ${bornDays} 天` : ""}`}
        </span>
        <div class="row">
          <button class="btn small" id="btn-persona-branding">外观形象</button>
          <button class="btn small tonal" id="btn-goto-prompts-studio">系统提示词 →</button>
        </div>
      </div>
      <div id="persona-body"></div>`
    : `<div class="page-heading">
        <div>
          <h1>活体自我模型、核心主干与示范</h1>
          <p>管理 <code>SELF.md</code>、<code>persona.md</code> 与对话示范。</p>
        </div>
        <div class="row">
          <button class="btn small" id="btn-persona-branding">外观形象</button>
          <button class="btn small tonal" id="btn-goto-prompts-studio">系统提示词</button>
        </div>
      </div>
      <div class="subtabs">
        <button class="subtab ${state.personaTab === "self_model" ? "active" : ""}" data-ptab="self_model">活体自我 SELF.md <span class="tab-num">v${Number(sm.version || 0)}</span></button>
        <button class="subtab ${state.personaTab === "identity" ? "active" : ""}" data-ptab="identity">核心主干与时间线</button>
        <button class="subtab ${state.personaTab === "voice" ? "active" : ""}" data-ptab="voice">常驻对话示范 <span class="tab-num">${customDemos.length}</span></button>
      </div>
      <div id="persona-body"></div>`;

  $("btn-persona-branding").onclick = () => openBrandingStudioModal(() => rerender());
  $("btn-goto-prompts-studio").onclick = () => ctx.navigate("brain", "prompts");
  root.querySelectorAll("[data-ptab]").forEach((btn) => {
    btn.onclick = () => {
      state.personaTab = btn.dataset.ptab;
      rerender();
    };
  });

  const body = $("persona-body");

  if (state.personaTab === "self_model") {
    const secs = sm.sections || [];
    const beliefs = sm.beliefs || [];
    const snaps = sm.snapshots || [];
    const charCnt = Number(sm.char_count || 0);
    const charBudget = Number(sm.char_budget || 400);
    const pct = charBudget > 0 ? Math.min(100, Math.round((charCnt / charBudget) * 100)) : 0;
    const lastSleep = state.lastSleepResult;
    const isDaily = sched.mode === "daily_time";

    body.innerHTML = `
      <div class="panel panel-body stack" style="margin-bottom:16px">
        <div class="row-between" style="gap:12px">
          <div style="flex:1;min-width:220px">
            <div class="row" style="gap:8px;margin-bottom:5px">
              <strong>🪞 活体自我模型 (data/memory/self/SELF.md)</strong>
              <span class="badge accent">v${Number(sm.version || 0)}</span>
              <span class="badge ${charCnt > charBudget ? "amber" : "green"}">${charCnt} / ${charBudget} 字 (${pct}%)</span>
              ${sm.last_compile_source ? `<span class="badge">来源: ${esc(sm.last_compile_source)}</span>` : ""}
              ${sm.last_compiled_at ? `<small>上次编译：${fmtDateTime(sm.last_compiled_at)}</small>` : ""}
            </div>
            <div class="metric-bar" style="max-width:380px"><i style="width:${pct}%"></i></div>
          </div>
          <div class="row">
            <button class="btn small" id="sm-resync-btn" title="从现有记忆确定性重合成（不调模型）">🔄 确定性重合成</button>
            <button class="btn small primary" id="sm-sleep-btn" title="立即运行睡眠期 Reflector + ACE Delta Curator 整合最新对话与草稿">🌙 立即睡眠整合</button>
          </div>
        </div>

        <div class="item-box" style="flex-wrap:wrap;background:var(--surface-2);margin-top:2px">
          <div class="row" style="gap:10px;flex-wrap:wrap;flex:1">
            ${toggleSwitchHtml("sm-sched-en", Boolean(sched.enabled), "⏰ 定时自动整合")}
            <select id="sm-sched-mode" style="padding:5px 9px;font-size:12px">
              <option value="interval" ${!isDaily ? "selected" : ""}>按间隔自动整合</option>
              <option value="daily_time" ${isDaily ? "selected" : ""}>每天固定时间整合</option>
            </select>
            <span id="sm-sched-interval-wrap" class="row ${isDaily ? "hidden" : ""}" style="gap:5px">
              <small>每</small>
              <input id="sm-sched-hours" type="number" step="0.5" min="0.5" max="168" value="${esc(String(sched.interval_hours ?? 6))}" style="width:74px;padding:5px 8px;font-size:12px" />
              <small>小时整合一次</small>
            </span>
            <span id="sm-sched-time-wrap" class="row ${isDaily ? "" : "hidden"}" style="gap:5px">
              <small>每天</small>
              <input id="sm-sched-time" type="time" value="${esc(sched.daily_time || "03:30")}" style="padding:4px 8px;font-size:12px" />
              <small>自动整合（闲时执行，不抢聊天）</small>
            </span>
          </div>
          <button class="btn small primary" id="sm-sched-save">💾 保存定时</button>
        </div>

        ${
          lastSleep
            ? `<div class="alert-box info" style="margin-bottom:0">
                <div><strong>最近一次睡眠整合</strong> · <span class="badge accent">${esc(lastSleep.decision || "ok")}</span>${lastSleep.version ? ` · v${lastSleep.version}` : ""}${lastSleep.reviewed ? ` · 复盘 ${lastSleep.reviewed} 轮` : ""}${(lastSleep.applied || []).length ? ` · Delta ${(lastSleep.applied || []).length} 项` : ""}${(lastSleep.retired_notes || []).length ? ` · 吸收归档 ${(lastSleep.retired_notes || []).length} 条短期草稿` : ""}</div>
                ${lastSleep.thought ? `<div style="margin-top:4px"><small>${renderInlineMarkdown(String(lastSleep.thought).slice(0, 320))}</small></div>` : ""}
                ${lastSleep.reason && !lastSleep.thought ? `<div><small>${esc(lastSleep.reason)}</small></div>` : ""}
              </div>`
            : ""
        }
      </div>

      <div class="grid-2">
        <div class="panel">
          <div class="panel-header">
            <div><h2>📖 喂给主脑的成稿 (SELF.md)</h2><small>整块注入静态系统前缀，白天聊天 0 缓存损耗</small></div>
            <div class="row">
              <button class="btn small" id="sm-preview-toggle">${state.selfModelPreview ? "✏️ 编辑成稿" : "📖 Markdown 预览"}</button>
              <button class="btn small primary" id="sm-save-md">💾 保存成稿</button>
            </div>
          </div>
          <div class="panel-body stack">
            ${
              state.selfModelPreview
                ? `<div class="md-preview-box md-prose" style="min-height:360px">${
                    sm.markdown ? renderMarkdown(sm.markdown) : `<p class="muted">当前 SELF.md 还是空的：点击上方「确定性重合成」或「立即睡眠整合」即可自动生成，也可直接点「编辑成稿」手写。</p>`
                  }</div><textarea id="sm-md-ta" class="hidden">${esc(sm.markdown || "")}</textarea>`
                : `<textarea id="sm-md-ta" class="code" style="width:100%;min-height:360px">${esc(sm.markdown || "")}</textarea>`
            }
            <div>
              <small style="display:block;margin-bottom:6px">章节保护锁（锁定后自动整合与模型自编辑不会改写该章节）：</small>
              <div class="row">
                ${secs
                  .map(
                    (s) => `<button type="button" class="btn xs ${s.locked ? "warn" : ""}" data-sm-lock="${esc(s.id)}" data-sm-locked="${s.locked ? "1" : "0"}" title="${esc(s.hint)}">
                      ${s.locked ? "🔒" : "🔓"} ${esc(s.title)} (${s.belief_count})
                    </button>`,
                  )
                  .join("")}
              </div>
            </div>
          </div>
        </div>

        <div class="stack">
          <div class="panel" style="margin-bottom:0">
            <div class="panel-header">
              <div><h2>🧩 ACE 证据支撑信念 (${beliefs.length}/8)</h2><small>增量代谢 · 仅演化关注与立场，禁写说话规矩（上限 8 条）</small></div>
            </div>
            <div class="panel-body stack">
              <div class="row">
                <select id="sm-add-sec" style="max-width:165px">
                  ${secs.map((s) => `<option value="${esc(s.id)}">${esc(s.title)}</option>`).join("")}
                </select>
                <input id="sm-add-stmt" style="flex:1" placeholder="新增一条自我认识 / 习惯 / 体会..." />
              </div>
              <div class="row">
                <input id="sm-add-trig" style="flex:1" placeholder="起因或依据（可选）" />
                <button class="btn small primary" id="sm-add-belief-btn">+ 添加并重编</button>
              </div>
              <div class="list-stack" style="max-height:260px">
                ${
                  beliefs.length
                    ? beliefs
                        .map((b) => {
                          const sb = SEC_BADGE[b.section] || { label: b.section, cls: "" };
                          const evCnt = (b.evidence_ids || []).length;
                          return `<div class="item-box">
                            <div style="flex:1;min-width:0">
                              <div class="row" style="gap:5px;margin-bottom:3px">
                                <span class="badge ${sb.cls}">${esc(sb.label)}</span>
                                <span class="badge green">印证 ${Number(b.confirmed_count || 1)} 次</span>
                                ${evCnt ? `<span class="badge gold">证据 ${evCnt} 条</span>` : ""}
                              </div>
                              <div style="font-size:13px">${esc(b.statement)}</div>
                              ${b.trigger ? `<small>起因：${esc(b.trigger)}</small>` : ""}
                            </div>
                            <button class="btn xs danger" data-sm-del-belief="${esc(b.belief_id)}">删</button>
                          </div>`;
                        })
                        .join("")
                    : `<div class="empty-state">暂无支撑信念，点上方「确定性重合成」或「立即睡眠整合」自动生成。</div>`
                }
              </div>
            </div>
          </div>

          <div class="panel" style="margin-bottom:0">
            <div class="panel-header">
              <div><h2>⏪ SELF.md 版本快照（自动生效 · 随时回滚）</h2><small>最近 ${snaps.length} 个版本</small></div>
            </div>
            <div class="panel-body">
              <div class="list-stack" style="max-height:175px">
                ${
                  snaps.length
                    ? snaps
                        .slice(0, 8)
                        .map(
                          (sn) => `<div class="item-box">
                            <div style="flex:1;min-width:0">
                              <div><strong>v${Number(sn.version || 0)}</strong> · ${esc(sn.summary || "")}</div>
                              <small>${esc(sn.source || "")} · ${esc(sn.time_str || "")} · ${Number(sn.char_count || 0)} 字</small>
                            </div>
                            <button class="btn xs" data-sm-rollback="${Number(sn.version || 0)}">回滚</button>
                          </div>`,
                        )
                        .join("")
                    : `<div class="empty-state" style="padding:14px">尚无历史快照</div>`
                }
              </div>
            </div>
          </div>
        </div>
      </div>
    `;

    $("sm-sched-mode").onchange = (e) => {
      const daily = e.target.value === "daily_time";
      $("sm-sched-interval-wrap").classList.toggle("hidden", daily);
      $("sm-sched-time-wrap").classList.toggle("hidden", !daily);
    };
    $("sm-sched-save").onclick = async () => {
      try {
        await api("/api/self_model", {
          method: "PUT",
          body: JSON.stringify({
            action: "update_schedule",
            enabled: $("sm-sched-en").checked,
            mode: $("sm-sched-mode").value,
            interval_hours: Number($("sm-sched-hours").value) || 6,
            daily_time: $("sm-sched-time").value || "03:30",
          }),
        });
        toast("定时整合设置已保存并立即生效");
        rerender();
      } catch (e) {
        toast(`保存失败: ${e.message}`, true);
      }
    };
    $("sm-preview-toggle").onclick = () => {
      state.selfModelPreview = !state.selfModelPreview;
      rerender();
    };
    $("sm-save-md").onclick = async () => {
      try {
        await api("/api/self_model", { method: "PUT", body: JSON.stringify({ action: "save_markdown", content: $("sm-md-ta").value }) });
        toast("SELF.md 已保存并生成快照");
        rerender();
      } catch (e) {
        toast(`保存失败: ${e.message}`, true);
      }
    };
    $("sm-resync-btn").onclick = async () => {
      toast("正在确定性重合成...");
      const r = await api("/api/self_model/consolidate", { method: "POST", body: JSON.stringify({ mode: "resync" }) });
      state.lastSleepResult = { decision: "resynced", ...(r.result || {}) };
      toast(`已合成 v${(r.self_model || {}).version || 0}（${(r.result || {}).seeded_count || 0} 条信念）`);
      rerender();
    };
    $("sm-sleep-btn").onclick = async () => {
      $("sm-sleep-btn").disabled = true;
      toast("正在执行睡眠期 Delta 整合与 SELF.md 编译...");
      try {
        const r = await api("/api/self_model/consolidate", { method: "POST", body: JSON.stringify({ mode: "sleep" }) });
        state.lastSleepResult = r.result || {};
        toast(`睡眠整合完成 (${state.lastSleepResult.decision || "ok"})`);
        rerender();
      } catch (e) {
        toast(`睡眠整合失败: ${e.message}`, true);
        $("sm-sleep-btn").disabled = false;
      }
    };
    $("sm-add-belief-btn").onclick = async () => {
      const statement = $("sm-add-stmt").value.trim();
      if (!statement) return toast("请输入自我认识内容", true);
      try {
        await api("/api/self_model", {
          method: "PUT",
          body: JSON.stringify({ action: "add_belief", section: $("sm-add-sec").value, statement, trigger: $("sm-add-trig").value.trim() }),
        });
        toast("已添加并重新编译 SELF.md");
        rerender();
      } catch (e) {
        toast(`添加失败: ${e.message}`, true);
      }
    };
    body.querySelectorAll("[data-sm-lock]").forEach((btn) => {
      btn.onclick = async () => {
        const act = btn.dataset.smLocked === "1" ? "unlock" : "lock";
        await api("/api/self_model", { method: "PUT", body: JSON.stringify({ action: act, section: btn.dataset.smLock }) });
        toast(act === "lock" ? "已锁定该章节" : "已解锁该章节");
        rerender();
      };
    });
    body.querySelectorAll("[data-sm-del-belief]").forEach((btn) => {
      btn.onclick = async () => {
        await api(`/api/self_model/beliefs/${encodeURIComponent(btn.dataset.smDelBelief)}`, { method: "DELETE" });
        toast("已移除并重编 SELF.md");
        rerender();
      };
    });
    body.querySelectorAll("[data-sm-rollback]").forEach((btn) => {
      btn.onclick = async () => {
        const ver = Number(btn.dataset.smRollback || 0);
        if (!ver) return;
        await api("/api/self_model/rollback", { method: "POST", body: JSON.stringify({ version: ver }) });
        toast(`已回滚至 SELF.md v${ver}`);
        rerender();
      };
    });
  } else if (state.personaTab === "identity") {
    body.innerHTML = `
      <div class="grid-2">
        <div class="panel">
          <div class="panel-header">
            <div><h2>🔒 核心人格主干 (config/persona.md)</h2><small>不可变宪法底盘：决定本质性格、口吻与底线分寸</small></div>
            <div class="row">
              <button class="btn small" id="persona-preview-toggle">${state.personaPreview ? "✏️ 编辑原文" : "📖 Markdown 预览"}</button>
              <button class="btn small primary" id="btn-save-persona">💾 保存核心人格</button>
            </div>
          </div>
          <div class="panel-body">
            <div class="form-grid" style="margin-bottom:12px">
              <label class="field">
                <span>自我称呼 (persona.name)</span>
                <input id="persona-name" value="${esc(botName)}" placeholder="输入自定义角色名" />
              </label>
              <label class="field">
                <span>主人称呼 (owner_name)</span>
                <input id="persona-owner" value="${esc(ownerName)}" placeholder="例如：主人 / 你的昵称" />
              </label>
              <label class="field">
                <span>诞生日期${bornDays ? ` · 已在线第 ${bornDays} 天` : ""}</span>
                <input id="persona-born" value="${esc(bornRaw)}" placeholder="YYYY-MM-DD（留空自动取首启日）" />
              </label>
              <label class="field">
                <span>机器人别名（逗号分隔，群里喊昵称也能唤醒）</span>
                <input id="persona-aliases" value="${esc(botAliases.join(", "))}" placeholder="例如：小星, 星星" />
              </label>
              <label class="field" style="grid-column:1/-1">
                <span>群内其他机器人称呼（逗号分隔，防止把别的 Bot 的事记错到自己或真人头上）</span>
                <input id="persona-other-bots" value="${esc(otherBotAliases.join(", "))}" placeholder="例如：小助手, 某机器人名（没有可留空）" />
              </label>
            </div>
            ${
              state.personaPreview
                ? `<div class="md-preview-box md-prose" style="min-height:400px">${renderMarkdown(p.content || "")}</div><textarea id="persona-text" class="hidden">${esc(p.content || "")}</textarea>`
                : `<textarea id="persona-text" class="code" style="width:100%;min-height:400px">${esc(p.content || "")}</textarea>`
            }
          </div>
        </div>

        <div class="panel">
          <div class="panel-header">
            <div><h2>🕯 单一自我成长时间线 (self/timeline.md)</h2><small>换底层模型自动记一行 · 静态区带出生+最近3条</small></div>
            <button class="btn small primary" id="timeline-save-btn">💾 保存时间线</button>
          </div>
          <div class="panel-body stack">
            <div class="row">
              <input id="timeline-add-input" placeholder="追加一条成长里程碑（例如：重要记忆节点 / 换脑纪念）..." style="flex:1" />
              <button class="btn small tonal" id="timeline-add-btn">+ 追加</button>
            </div>
            <textarea id="timeline-text" class="code" style="width:100%;min-height:360px">${esc(p.timeline || "")}</textarea>
            <small>主人可随时编辑全文；该文件位于 <code>data/memory/self/timeline.md</code>。</small>
          </div>
        </div>
      </div>
    `;

    $("persona-preview-toggle").onclick = () => {
      state.personaPreview = !state.personaPreview;
      rerender();
    };
    $("btn-save-persona").onclick = async () => {
      await api("/api/config/persona", { method: "PUT", body: JSON.stringify({ content: $("persona-text").value }) });
      const next = structuredClone(cfg);
      if (!next.persona) next.persona = {};
      const newName = $("persona-name").value.trim();
      if (newName) next.persona.name = newName;
      if ($("persona-owner")) next.persona.owner_name = $("persona-owner").value.trim() || "主人";
      if ($("persona-born")) next.persona.born_date = $("persona-born").value.trim();
      const splitNames = (el) =>
        String((el && el.value) || "")
          .split(/[,，\n]/)
          .map((s) => s.trim())
          .filter(Boolean);
      if ($("persona-aliases")) next.persona.aliases = splitNames($("persona-aliases"));
      if ($("persona-other-bots")) next.persona.other_bot_aliases = splitNames($("persona-other-bots"));
      await api("/api/config/app", { method: "PUT", body: JSON.stringify(next) });
      await loadBranding();
      toast("核心人格与身份信息已保存");
      rerender();
    };
    $("timeline-save-btn").onclick = async () => {
      await api("/api/config/persona/timeline", { method: "PUT", body: JSON.stringify({ content: $("timeline-text").value }) });
      toast("成长时间线已保存");
      rerender();
    };
    $("timeline-add-btn").onclick = async () => {
      const text = ($("timeline-add-input").value || "").trim();
      if (!text) return;
      await api("/api/config/persona/timeline/append", { method: "POST", body: JSON.stringify({ text }) });
      toast("已追加里程碑");
      rerender();
    };
  } else {
    const demosOn = Boolean(((cfg.heartflow || {}).dialogue_demos_enabled));
    const rulesText = String((plannerRulesItem && (plannerRulesItem.content || plannerRulesItem.effective_text || plannerRulesItem.default_text)) || "");
    body.innerHTML = `
      <div class="panel" style="margin-bottom:16px">
        <div class="panel-header">
          <div>
            <h2>🎨 静态 &lt;speaking_style&gt; 说话标尺（planner_rules） <span class="badge green" style="margin-left:6px">当前生效</span></h2>
            <small>位于「大脑与提示词 → 提示词工作室」的 <code>① 主脑 Planner · 说话标尺 (planner_rules)</code>；只写正面说话标尺，不再有代码层近 5 句重复梗/字数猜测。</small>
          </div>
          <div class="row">
            <button class="btn small primary" id="btn-edit-speaking-style">✏️ 去编辑节奏色板</button>
          </div>
        </div>
        <div class="panel-body">
          ${
            rulesText
              ? `<pre class="code" style="white-space:pre-wrap;margin:0;max-height:240px;overflow:auto;padding:10px 12px;border-radius:10px;background:var(--surface-2)">${esc(rulesText)}</pre>`
              : `<div class="empty-state" style="padding:12px">未读取到 planner_rules，点右上角前往「大脑与提示词 → 提示词工作室」查看。</div>`
          }
        </div>
      </div>

      <div class="panel">
        <div class="panel-header">
          <div>
            <h2>🎛 静态场景示范 (dialogue_demos.json · ${customDemos.length}条)
              <span class="badge ${demosOn ? "green" : ""}" style="margin-left:6px">${demosOn ? "已开启注入" : "默认关闭"}</span>
            </h2>
            <small>${
              demosOn
                ? "当前已开启静态示范注入（前 8 条置入 <examples>）。如觉得句式模板化，可关闭右侧开关。"
                : "默认关闭静态 Q→A 注入以避免模型克隆固定两段式句型；下方存档仍可保留编辑，或按需手动开启。"
            }</small>
          </div>
          <div class="row">
            <label class="row" style="gap:6px;cursor:pointer" title="控制是否把前 8 条 dialogue_demos 注入系统提示词 <examples>">
              <small>启用静态示范</small>
              <label class="switch"><input type="checkbox" id="toggle-dialogue-demos" ${demosOn ? "checked" : ""} /><span class="switch-track"></span></label>
            </label>
            <button class="btn small" id="demo-mode-btn">${state.personaDemoView === "cards" ? "编辑 JSON" : "卡片预览"}</button>
            <button class="btn small primary" id="demo-save-btn">保存示范</button>
          </div>
        </div>
        <div class="panel-body">
          ${
            state.personaDemoView === "cards"
              ? `<div class="grid-2">${
                  customDemos.length
                    ? customDemos
                        .map((d, idx) => {
                          const bubbles = d.bot_bubbles || d.assistant_bubbles || [];
                          const isSilent = bubbles.length === 1 && String(bubbles[0]).trim() === "[SILENT]";
                          const replyHtml = isSilent
                            ? `<span class="badge">🤫 action: silent（不硬接）</span>`
                            : esc(bubbles.join(" / "));
                          return `<div class="demo-card">
                            <div class="row-between"><strong>${idx < 8 ? `<span class="badge green" style="margin-right:4px">常驻#${idx + 1}</span>` : ""}${esc(d.situation || d.category)}</strong><span class="badge accent">${esc(d.category)}</span></div>
                            <small>对方：「${esc(d.user_line)}」</small>
                            <div><strong>${esc(botName)} →</strong> ${replyHtml}</div>
                          </div>`;
                        })
                        .join("")
                    : `<div class="empty-state" style="grid-column:1/-1">暂无自定义场景示范</div>`
                }</div>`
              : `<textarea id="demo-json-text" class="code" style="width:100%;min-height:420px">${esc(JSON.stringify(customDemos, null, 2))}</textarea>`
          }
        </div>
      </div>
    `;

    $("btn-edit-speaking-style").onclick = () => {
      state.activePromptKey = "planner_rules";
      ctx.navigate("brain", "prompts");
    };
    $("toggle-dialogue-demos").onchange = async (e) => {
      const next = structuredClone(cfg);
      if (!next.heartflow) next.heartflow = {};
      next.heartflow.dialogue_demos_enabled = Boolean(e.target.checked);
      try {
        await api("/api/config/app", { method: "PUT", body: JSON.stringify(next) });
        toast(e.target.checked ? "已开启静态场景示范注入" : "已关闭静态示范，仅使用静态说话标尺");
        rerender();
      } catch (err) {
        toast("切换失败: " + err.message, true);
        e.target.checked = !e.target.checked;
      }
    };
    $("demo-mode-btn").onclick = () => {
      state.personaDemoView = state.personaDemoView === "cards" ? "json" : "cards";
      rerender();
    };
    $("demo-save-btn").onclick = async () => {
      if (state.personaDemoView === "cards") return toast("请先切到「编辑 JSON」修改后保存");
      try {
        const parsed = JSON.parse($("demo-json-text").value || "[]");
        await api("/api/config/dialogue_demos", { method: "PUT", body: JSON.stringify(parsed) });
        toast("已热更新对话示范");
        state.personaDemoView = "cards";
        rerender();
      } catch (e) {
        toast("保存失败: " + e.message, true);
      }
    };
  }
}
