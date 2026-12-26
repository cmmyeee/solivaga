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
            ? `自我认知 (SELF.md) · v${Number(sm.version || 0)} · ${Number(sm.char_count || 0)}/${Number(sm.char_budget || 400)} 字`
            : state.personaTab === "voice"
              ? `说话风格与示例 · 自定义 ${customDemos.length} 组`
              : `基础人设 (persona.md)${bornDays ? ` · 已运行第 ${bornDays} 天` : ""}`}
        </span>
        <div class="row">
          <button class="btn small" id="btn-persona-branding">外观与头像</button>
          <button class="btn small" id="btn-goto-prompts-studio">系统提示词 →</button>
        </div>
      </div>
      <div id="persona-body"></div>`
    : `<div class="page-heading">
        <div>
          <h1>人设与自我认知</h1>
          <p>管理基础人设、自我认知和说话风格。</p>
        </div>
        <div class="row">
          <button class="btn small" id="btn-persona-branding">外观与头像</button>
          <button class="btn small" id="btn-goto-prompts-studio">系统提示词</button>
        </div>
      </div>
      <div class="subtabs">
        <button class="subtab ${state.personaTab === "identity" ? "active" : ""}" data-ptab="identity">基础人设</button>
        <button class="subtab ${state.personaTab === "self_model" ? "active" : ""}" data-ptab="self_model">自我认知 <span class="tab-num">v${Number(sm.version || 0)}</span></button>
        <button class="subtab ${state.personaTab === "voice" ? "active" : ""}" data-ptab="voice">说话风格 <span class="tab-num">${customDemos.length}</span></button>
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
              <strong>自我认知档案 (SELF.md)</strong>
              <span class="badge accent">v${Number(sm.version || 0)}</span>
              <span class="badge ${charCnt > charBudget ? "amber" : "green"}">${charCnt} / ${charBudget} 字</span>
              ${sm.last_compiled_at ? `<small>上次更新：${fmtDateTime(sm.last_compiled_at)}</small>` : ""}
            </div>
            <div class="metric-bar" style="max-width:340px"><i style="width:${pct}%"></i></div>
          </div>
          <div class="row">
            <button class="btn small" id="sm-resync-btn" title="根据右侧认知条目直接重新拼出全文，不消耗模型额度">按条目重新生成</button>
            <button class="btn small primary" id="sm-sleep-btn" title="让模型结合最近聊天和临时笔记，总结更新自我认知">立即复盘整理</button>
          </div>
        </div>

        <div class="item-box" style="flex-wrap:wrap;background:var(--surface-2);margin-top:2px">
          <div class="row" style="gap:10px;flex-wrap:wrap;flex:1">
            ${toggleSwitchHtml("sm-sched-en", Boolean(sched.enabled), "定时自动复盘整理")}
            <select id="sm-sched-mode" style="padding:5px 9px;font-size:12px">
              <option value="interval" ${!isDaily ? "selected" : ""}>按间隔自动整理</option>
              <option value="daily_time" ${isDaily ? "selected" : ""}>每天固定时间整理</option>
            </select>
            <span id="sm-sched-interval-wrap" class="row ${isDaily ? "hidden" : ""}" style="gap:5px">
              <small>每</small>
              <input id="sm-sched-hours" type="number" step="0.5" min="0.5" max="168" value="${esc(String(sched.interval_hours ?? 6))}" style="width:74px;padding:5px 8px;font-size:12px" />
              <small>小时一次</small>
            </span>
            <span id="sm-sched-time-wrap" class="row ${isDaily ? "" : "hidden"}" style="gap:5px">
              <small>每天</small>
              <input id="sm-sched-time" type="time" value="${esc(sched.daily_time || "03:30")}" style="padding:4px 8px;font-size:12px" />
              <small>自动整理</small>
            </span>
          </div>
          <button class="btn small primary" id="sm-sched-save">保存定时</button>
        </div>

        ${
          lastSleep
            ? `<div class="alert-box info" style="margin-bottom:0">
                <div><strong>最近一次复盘</strong> · <span class="badge accent">${esc(lastSleep.decision || "完成")}</span>${lastSleep.version ? ` · v${lastSleep.version}` : ""}${lastSleep.reviewed ? ` · 回顾 ${lastSleep.reviewed} 轮对话` : ""}${(lastSleep.retired_notes || []).length ? ` · 吸收 ${(lastSleep.retired_notes || []).length} 条临时笔记` : ""}</div>
                ${lastSleep.thought ? `<div style="margin-top:4px"><small>${renderInlineMarkdown(String(lastSleep.thought).slice(0, 320))}</small></div>` : ""}
                ${lastSleep.reason && !lastSleep.thought ? `<div><small>${esc(lastSleep.reason)}</small></div>` : ""}
              </div>`
            : ""
        }
      </div>

      <div class="grid-2">
        <div class="panel">
          <div class="panel-header">
            <div><h2>当前生效的自我认知</h2><small>每次聊天都会带上这段内容，可直接手写修改或锁定章节</small></div>
            <div class="row">
              <button class="btn small" id="sm-preview-toggle">${state.selfModelPreview ? "编辑全文" : "预览"}</button>
              <button class="btn small primary" id="sm-save-md">保存</button>
            </div>
          </div>
          <div class="panel-body stack">
            ${
              state.selfModelPreview
                ? `<div class="md-preview-box md-prose" style="min-height:360px">${
                    sm.markdown ? renderMarkdown(sm.markdown) : `<p class="muted">当前还没有内容：点上方「立即复盘整理」自动生成，或点「编辑全文」直接填写。</p>`
                  }</div><textarea id="sm-md-ta" class="hidden">${esc(sm.markdown || "")}</textarea>`
                : `<textarea id="sm-md-ta" class="code" style="width:100%;min-height:360px">${esc(sm.markdown || "")}</textarea>`
            }
            <div>
              <small style="display:block;margin-bottom:6px">章节保护锁（锁定后自动整理不会改写该部分）：</small>
              <div class="row">
                ${secs
                  .map(
                    (s) => `<button type="button" class="btn xs ${s.locked ? "warn" : ""}" data-sm-lock="${esc(s.id)}" data-sm-locked="${s.locked ? "1" : "0"}" title="${esc(s.hint)}">
                      ${s.locked ? "已锁" : "未锁"} · ${esc(s.title)} (${s.belief_count})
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
              <div><h2>核心认知条目 (${beliefs.length}/8)</h2><small>机器人沉淀下来的稳定关注点与立场，最多保留 8 条</small></div>
            </div>
            <div class="panel-body stack">
              <div class="row">
                <select id="sm-add-sec" style="max-width:165px">
                  ${secs.map((s) => `<option value="${esc(s.id)}">${esc(s.title)}</option>`).join("")}
                </select>
                <input id="sm-add-stmt" style="flex:1" placeholder="新增一条自我认识或关注点..." />
              </div>
              <div class="row">
                <input id="sm-add-trig" style="flex:1" placeholder="起因或依据（可选）" />
                <button class="btn small primary" id="sm-add-belief-btn">添加</button>
              </div>
              <div class="list-stack" style="max-height:260px">
                ${
                  beliefs.length
                    ? beliefs
                        .map((b) => {
                          const sb = SEC_BADGE[b.section] || { label: b.section, cls: "" };
                          return `<div class="item-box">
                            <div style="flex:1;min-width:0">
                              <div class="row" style="gap:5px;margin-bottom:3px">
                                <span class="badge ${sb.cls}">${esc(sb.label)}</span>
                                <small>印证 ${Number(b.confirmed_count || 1)} 次</small>
                              </div>
                              <div style="font-size:13px">${esc(b.statement)}</div>
                              ${b.trigger ? `<small>起因：${esc(b.trigger)}</small>` : ""}
                            </div>
                            <button class="btn xs danger" data-sm-del-belief="${esc(b.belief_id)}">删</button>
                          </div>`;
                        })
                        .join("")
                    : `<div class="empty-state">暂无认知条目，可手动添加或点上方「立即复盘整理」生成</div>`
                }
              </div>
            </div>
          </div>

          <div class="panel" style="margin-bottom:0">
            <div class="panel-header">
              <div><h2>历史版本 (${snaps.length})</h2><small>改坏了可随时一键回滚</small></div>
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
            <div><h2>基础人设 (persona.md)</h2><small>固定底色：决定名字、性格、口吻和底线，机器人自己不能修改</small></div>
            <div class="row">
              <button class="btn small" id="persona-preview-toggle">${state.personaPreview ? "编辑全文" : "预览"}</button>
              <button class="btn small primary" id="btn-save-persona">保存人设</button>
            </div>
          </div>
          <div class="panel-body">
            <div class="form-grid" style="margin-bottom:12px">
              <label class="field">
                <span>角色名字</span>
                <input id="persona-name" value="${esc(botName)}" placeholder="输入机器人名字" />
              </label>
              <label class="field">
                <span>对你的称呼</span>
                <input id="persona-owner" value="${esc(ownerName)}" placeholder="例如：主人 / 你的昵称" />
              </label>
              <label class="field">
                <span>上线日期${bornDays ? ` · 第 ${bornDays} 天` : ""}</span>
                <input id="persona-born" value="${esc(bornRaw)}" placeholder="YYYY-MM-DD（留空自动填首次启动日）" />
              </label>
              <label class="field">
                <span>常用昵称（逗号分隔，群里喊这些名字也会回应）</span>
                <input id="persona-aliases" value="${esc(botAliases.join(", "))}" placeholder="例如：小星, 星星" />
              </label>
              <label class="field" style="grid-column:1/-1">
                <span>群里其他机器人名字（逗号分隔，避免把别的机器人的话记错到真人头上）</span>
                <input id="persona-other-bots" value="${esc(otherBotAliases.join(", "))}" placeholder="没有可留空" />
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
            <div><h2>成长纪念记录 (timeline.md)</h2><small>切换模型或重要日子会自动记一行，可自由增删</small></div>
            <button class="btn small primary" id="timeline-save-btn">保存</button>
          </div>
          <div class="panel-body stack">
            <div class="row">
              <input id="timeline-add-input" placeholder="补充一条纪念事件..." style="flex:1" />
              <button class="btn small" id="timeline-add-btn">追加</button>
            </div>
            <textarea id="timeline-text" class="code" style="width:100%;min-height:360px">${esc(p.timeline || "")}</textarea>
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
            <h2>说话规则与语气 (planner_rules) <span class="badge green" style="margin-left:6px">生效中</span></h2>
            <small>决定机器人聊天的语气、分寸和回复原则，可在「模型与设置 → 系统提示词」中自由修改。</small>
          </div>
          <div class="row">
            <button class="btn small primary" id="btn-edit-speaking-style">去编辑说话规则</button>
          </div>
        </div>
        <div class="panel-body">
          ${
            rulesText
              ? `<pre class="code" style="white-space:pre-wrap;margin:0;max-height:240px;overflow:auto;padding:10px 12px;border-radius:6px;background:var(--well-bg)">${esc(rulesText)}</pre>`
              : `<div class="empty-state" style="padding:12px">未读取到规则内容，点右上角前往「模型与设置 → 系统提示词」查看。</div>`
          }
        </div>
      </div>

      <div class="panel">
        <div class="panel-header">
          <div>
            <h2>对话示例 (${customDemos.length} 条)
              <span class="badge ${demosOn ? "green" : ""}" style="margin-left:6px">${demosOn ? "已开启" : "默认关闭"}</span>
            </h2>
            <small>${
              demosOn
                ? "已开启：聊天时会把前 8 组问答作为语气参考。如果觉得回复变得像背模板，可随时关闭。"
                : "默认关闭，避免机器人模仿固定句型；如需强行规定某些场景怎么答，可手动开启。"
            }</small>
          </div>
          <div class="row">
            <label class="row" style="gap:6px;cursor:pointer">
              <small>启用示例</small>
              <label class="switch"><input type="checkbox" id="toggle-dialogue-demos" ${demosOn ? "checked" : ""} /><span class="switch-track"></span></label>
            </label>
            <button class="btn small" id="demo-mode-btn">${state.personaDemoView === "cards" ? "编辑 JSON" : "卡片预览"}</button>
            <button class="btn small primary" id="demo-save-btn">保存</button>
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
