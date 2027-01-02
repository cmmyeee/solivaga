import { esc, renderMarkdown } from "../../md.js";
import { $, api, computeOnlineDays, toast } from "../api.js";
import { getBotName, loadBranding, openBrandingStudioModal } from "../branding.js";
import { state } from "../state.js";

export async function renderPersona(root, ctx, opts = {}) {
  const rerender = () => renderPersona(root, ctx, opts);
  const [p, cfg, promptsRes] = await Promise.all([
    api("/api/config/persona"),
    api("/api/config/app"),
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
  const plannerRulesItem = ((promptsRes && promptsRes.items) || []).find((x) => x.key === "planner_rules") || null;

  const tabHint =
    state.personaTab === "voice"
      ? "说话风格与规则"
      : `基础人设 (persona.md)${bornDays ? ` · 已运行第 ${bornDays} 天` : ""}`;

  root.innerHTML = `<div class="page-heading">
        <div>
          <h1>人设与自我</h1>
          <p>${esc(tabHint)}</p>
        </div>
        <div class="row">
          <button class="btn small" id="btn-persona-branding">外观与头像</button>
          <button class="btn small" id="btn-goto-prompts-studio">系统提示词</button>
        </div>
      </div>
      <div id="persona-body"></div>`;

  $("btn-persona-branding").onclick = () => openBrandingStudioModal(() => rerender());
  $("btn-goto-prompts-studio").onclick = () => ctx.navigate("brain", "prompts");

  const body = $("persona-body");

  if (state.personaTab !== "voice") {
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
    `;

    $("btn-edit-speaking-style").onclick = () => {
      state.activePromptKey = "planner_rules";
      ctx.navigate("brain", "prompts");
    };
  }
}
