import { esc } from "../../md.js";
import { $, api, closeModal, fmtDateTime, showModal, toast, toggleSwitchHtml } from "../api.js";
import { state } from "../state.js";

const TIER_LABELS = {
  owner_private: "主人私聊/Web",
  trusted_dm: "白名单私聊",
  group_social: "群聊",
  public_square: "公开评论区",
};

const KIND_META = {
  self_belief: { label: "SELF.md 信念", cls: "accent" },
  skill_create: { label: "新增软技能", cls: "green" },
  skill_update: { label: "升级软技能", cls: "gold" },
};

function renderPayloadPreview(prop) {
  const pl = prop.payload || {};
  if (prop.kind === "self_belief") {
    const deltas = pl.deltas || [];
    if (!deltas.length) return "<small>（无具体信念条目）</small>";
    return `<div class="stack" style="gap:6px">${deltas
      .map(
        (d) => `<div class="item-box" style="padding:8px 10px">
          <div style="flex:1;min-width:0">
            <span class="badge accent">${esc(d.op || "add")}</span>
            <span class="badge">${esc(d.section || "identity")}</span>
            <span style="margin-left:6px;font-size:13px">${esc(d.statement || d.belief_id || "")}</span>
            ${d.trigger ? `<div><small>起因：${esc(d.trigger)}</small></div>` : ""}
          </div>
        </div>`,
      )
      .join("")}</div>`;
  }
  return `<div class="item-box" style="flex-direction:column;align-items:stretch;gap:6px">
    <div class="row" style="gap:6px;flex-wrap:wrap">
      <code>${esc(pl.skill_id || "")}</code>
      <strong>${esc(pl.name || "")}</strong>
      ${(pl.allowed_tiers || []).map((t) => `<span class="stage-pill">${esc(TIER_LABELS[t] || t)}</span>`).join("")}
    </div>
    ${pl.when_to_use ? `<small>触发场景：${esc(pl.when_to_use)}</small>` : ""}
    <pre class="flow-msg-pre" style="max-height:180px">${esc(pl.body || "")}</pre>
  </div>`;
}

export async function renderGrowthAndSkills(root, ctx) {
  const pFilter = state.growthProposalFilter || "pending";
  const [propRes, skillRes, smRes] = await Promise.all([
    api(`/api/growth/proposals?status=${encodeURIComponent(pFilter)}&limit=60`),
    api("/api/skills?include_archived=true"),
    api("/api/self_model").catch(() => ({ retired_beliefs: [] })),
  ]);
  const gcfg = propRes.config || {};
  const proposals = propRes.items || [];
  const pendingCnt = Number(propRes.pending_count || 0);
  const skills = skillRes.items || [];
  const retiredBeliefs = smRes.retired_beliefs || [];

  root.innerHTML = `
    <section class="panel" style="margin-bottom:16px">
      <div class="panel-header">
        <div>
          <h2>🛡️ 受控自我成长策略（Git PR 式护栏）</h2>
          <small>模型永远无权裸写生效大脑，必须过多日多证据核验 + 对抗式 Critic 审稿，由你确认后才合入</small>
        </div>
        <button class="btn small primary" id="gr-save-cfg">保存护栏配置</button>
      </div>
      <div class="panel-body">
        <div class="row" style="gap:16px;flex-wrap:wrap;margin-bottom:12px">
          ${toggleSwitchHtml("gr-pr-req", gcfg.proposal_review_required !== false, "开启 PR 提案审阅制（禁止模型直接改写 SELF.md）")}
          ${toggleSwitchHtml("gr-critic", gcfg.critic_enabled !== false, "对抗式 Critic 二次挑刺审稿")}
          ${toggleSwitchHtml("gr-skills-en", gcfg.skills_enabled !== false, "启用按需 SKILL.md 软技能库")}
        </div>
        <div class="row" style="gap:12px;flex-wrap:wrap">
          <label class="row" style="gap:6px"><small>最少真实消息证据</small><input id="gr-min-ev" type="number" min="0" max="20" style="width:68px" value="${Number(gcfg.min_evidence_count ?? 3)}" /><small>条</small></label>
          <label class="row" style="gap:6px"><small>最少跨越不同日期</small><input id="gr-min-days" type="number" min="0" max="14" style="width:68px" value="${Number(gcfg.min_distinct_days ?? 2)}" /><small>天</small></label>
          <label class="row" style="gap:6px"><small>软技能目录索引上限</small><input id="gr-sk-cap" type="number" min="1" max="40" style="width:68px" value="${Number(gcfg.skill_max_index_items ?? 20)}" /><small>项</small></label>
          <label class="row" style="gap:6px"><small>技能纠偏告警阈值</small><input id="gr-demote" type="number" min="1" max="20" style="width:68px" value="${Number(gcfg.skill_auto_demote_corrections ?? 3)}" /><small>次</small></label>
        </div>
      </div>
    </section>

    <section class="panel" style="margin-bottom:16px">
      <div class="panel-header">
        <div>
          <h2>📮 PR 成长提案箱 ${pendingCnt ? `<span class="badge amber">待审 ${pendingCnt}</span>` : ""}</h2>
          <small>所有睡眠复盘自我变更与新技能提案均先落在这里，附带数据库真实引证与 Critic 审稿意见</small>
        </div>
        <div class="filter-pills">
          ${[
            ["pending", `待审阅 (${pendingCnt})`],
            ["approved", "已批准"],
            ["auto_rejected", "Critic/门禁拦截"],
            ["rejected", "已驳回"],
            ["all", "全部"],
          ]
            .map(([k, lbl]) => `<button type="button" class="filter-pill ${pFilter === k ? "active" : ""}" data-gp-st="${k}">${lbl}</button>`)
            .join("")}
        </div>
      </div>
      <div class="panel-body">
        ${
          proposals.length
            ? `<div class="list-stack" style="max-height:520px">${proposals
                .map((p) => {
                  const km = KIND_META[p.kind] || { label: p.kind, cls: "" };
                  const stCls = p.status === "approved" ? "green" : p.status === "pending" ? "amber" : "red";
                  const stLbl = { pending: "待审阅", approved: "已合入", rejected: "已驳回", auto_rejected: "自动拦截" }[p.status] || p.status;
                  const evList = p.evidence || [];
                  return `<div class="outbox-card">
                    <div class="row-between" style="margin-bottom:6px;gap:8px;flex-wrap:wrap">
                      <div class="row" style="gap:6px;flex-wrap:wrap">
                        <span class="badge ${km.cls}">${esc(km.label)}</span>
                        <span class="badge ${stCls}">${esc(stLbl)}</span>
                        <strong>${esc(p.title)}</strong>
                        <span class="stage-pill">实证 ${p.evidence_count} 条 · 跨 ${p.evidence_days} 天</span>
                        <span class="badge ${p.critic_verdict === "passed" ? "green" : p.critic_verdict === "rejected" ? "red" : ""}">Critic: ${esc(p.critic_verdict)} (${esc(p.critic_risk)})</span>
                      </div>
                      <small>${fmtDateTime(p.created_at)}</small>
                    </div>
                    ${p.summary ? `<div style="font-size:12.5px;color:var(--ink-soft);margin-bottom:6px">${esc(p.summary)}</div>` : ""}
                    ${p.critic_notes ? `<div style="font-size:12px;margin-bottom:8px;color:${p.critic_verdict === "rejected" ? "var(--red)" : "var(--muted)"}"><strong>审稿意见：</strong>${esc(p.critic_notes)}</div>` : ""}
                    ${renderPayloadPreview(p)}
                    ${
                      evList.length
                        ? `<details style="margin-top:8px"><summary style="cursor:pointer;font-size:12px;color:var(--muted)">查看 ${evList.length} 条数据库原始证据</summary>
                            <div class="stack" style="gap:4px;margin-top:6px">${evList
                              .map((e) => `<small>[${esc(e.date)} · ${esc(e.stream)}] <strong>${esc(e.who)}</strong>：${esc(e.snippet)}</small>`)
                              .join("")}</div>
                          </details>`
                        : ""
                    }
                    ${
                      p.status === "pending"
                        ? `<div class="row" style="justify-content:flex-end;gap:8px;margin-top:10px">
                            <button class="btn small danger" data-gp-reject="${esc(p.proposal_id)}">✕ 驳回</button>
                            <button class="btn small primary" data-gp-approve="${esc(p.proposal_id)}">✓ 批准并合入</button>
                          </div>`
                        : ""
                    }
                  </div>`;
                })
                .join("")}</div>`
            : `<div class="empty-state">当前筛选下没有成长提案。下次睡眠复盘或模型提交新技能经验时，通过门禁的提案会自动出现在这里。</div>`
        }

        ${
          retiredBeliefs.length
            ? `<details style="margin-top:14px">
                <summary style="cursor:pointer;font-size:12.5px;font-weight:600;color:var(--ink-soft)">📦 查看历史已退役自我信念（${retiredBeliefs.length} 条 · 可按需一键复活）</summary>
                <div class="list-stack" style="margin-top:8px;max-height:260px">${retiredBeliefs
                  .map(
                    (b) => `<div class="item-box">
                      <div style="flex:1;min-width:0">
                        <span class="badge">${esc(b.section || "identity")}</span>
                        <span style="margin-left:6px;font-size:12.5px">${esc(b.statement || "")}</span>
                      </div>
                      <button class="btn xs tonal" data-restore-belief="${esc(b.belief_id)}">恢复到 SELF.md</button>
                    </div>`,
                  )
                  .join("")}</div>
              </details>`
            : ""
        }
      </div>
    </section>

    <section class="panel">
      <div class="panel-header">
        <div>
          <h2>🧩 按需软技能库 (SKILL.md · ${skills.filter((s) => s.status === "active").length} 个生效 / 共 ${skills.length} 个)</h2>
          <small>仅注入极简目录索引（零 KV-Cache 膨胀），命中场景时主脑调 <code>skill_load</code> 读取步骤；自带效果追踪与版本回滚</small>
        </div>
        <div class="row" style="gap:6px">
          <button class="btn small tonal" id="sk-seed-btn">✨ 导入推荐模板</button>
          <button class="btn small primary" id="sk-new-btn">+ 新建软技能</button>
        </div>
      </div>
      <div class="panel-body">
        ${
          skills.length
            ? `<div class="grid-2">${skills
                .map((s) => {
                  const active = s.status === "active";
                  return `<div class="model-card" style="${active ? "" : "opacity:.68"}">
                    <div class="row-between">
                      <div class="row" style="gap:6px;flex-wrap:wrap">
                        <strong>${esc(s.name)}</strong>
                        <code>${esc(s.skill_id)}</code>
                        <span class="badge accent">v${Number(s.version || 1)}</span>
                        <span class="badge ${active ? "green" : ""}">${active ? "生效中" : "已归档"}</span>
                        ${s.needs_review ? `<span class="badge red">⚠ 纠偏过多建议审查</span>` : ""}
                      </div>
                    </div>
                    <small>${esc(s.description || "")}</small>
                    ${s.when_to_use ? `<small style="color:var(--accent-ink)">触发：${esc(s.when_to_use)}</small>` : ""}
                    <div class="row" style="gap:4px;flex-wrap:wrap">
                      ${(s.allowed_tiers || []).map((t) => `<span class="stage-pill">${esc(TIER_LABELS[t] || t)}</span>`).join("")}
                      <span class="stage-pill">加载 ${s.load_count}</span>
                      <span class="stage-pill">👍 ${s.helpful_count}</span>
                      <span class="stage-pill">👎 ${s.correction_count}</span>
                    </div>
                    <pre class="flow-msg-pre" style="max-height:140px">${esc(s.body || "")}</pre>
                    <div class="row" style="gap:6px;flex-wrap:wrap;justify-content:flex-end">
                      <button class="btn xs" data-sk-fb-ok="${esc(s.skill_id)}" title="标记本次使用有帮助">👍 有用</button>
                      <button class="btn xs" data-sk-fb-bad="${esc(s.skill_id)}" title="标记需要纠偏">👎 纠偏</button>
                      <button class="btn xs tonal" data-sk-edit="${esc(s.skill_id)}">编辑</button>
                      ${(s.history_versions || []).length ? `<button class="btn xs" data-sk-rb="${esc(s.skill_id)}" data-sk-ver="${s.history_versions[0]}">回滚 v${s.history_versions[0]}</button>` : ""}
                      <button class="btn xs ${active ? "danger" : "primary"}" data-sk-status="${esc(s.skill_id)}" data-next-st="${active ? "archived" : "active"}">${active ? "归档停用" : "重新启用"}</button>
                    </div>
                  </div>`;
                })
                .join("")}</div>`
            : `<div class="empty-state">还没有软技能。点击右上角「导入推荐模板」快速体验，或点击「新建软技能」手写你的第一份 <code>SKILL.md</code>。</div>`
        }
      </div>
    </section>
  `;

  window.__sfRefreshGrowth = () => {
    if (state.page === "memory" && state.memTab === "growth") {
      renderGrowthAndSkills(root, ctx);
    }
  };

  $("gr-save-cfg").onclick = async () => {
    await api("/api/growth/config", {
      method: "PUT",
      body: JSON.stringify({
        proposal_review_required: $("gr-pr-req").checked,
        critic_enabled: $("gr-critic").checked,
        skills_enabled: $("gr-skills-en").checked,
        min_evidence_count: Number($("gr-min-ev").value || 0),
        min_distinct_days: Number($("gr-min-days").value || 0),
        skill_max_index_items: Number($("gr-sk-cap").value || 20),
        skill_auto_demote_corrections: Number($("gr-demote").value || 3),
      }),
    });
    toast("受控成长护栏配置已保存");
    renderGrowthAndSkills(root, ctx);
  };

  root.querySelectorAll("[data-gp-st]").forEach((b) => {
    b.onclick = () => {
      state.growthProposalFilter = b.dataset.gpSt;
      renderGrowthAndSkills(root, ctx);
    };
  });

  root.querySelectorAll("[data-gp-approve]").forEach((b) => {
    b.onclick = async () => {
      try {
        await api(`/api/growth/proposals/${encodeURIComponent(b.dataset.gpApprove)}/approve`, { method: "POST", body: "{}" });
        toast("成长提案已批准并合入生效态");
        renderGrowthAndSkills(root, ctx);
      } catch (err) {
        toast(`批准失败: ${err.message}`, true);
      }
    };
  });

  root.querySelectorAll("[data-gp-reject]").forEach((b) => {
    b.onclick = async () => {
      await api(`/api/growth/proposals/${encodeURIComponent(b.dataset.gpReject)}/reject`, {
        method: "POST",
        body: JSON.stringify({ reason: "主人 WebUI 驳回" }),
      });
      toast("提案已驳回");
      renderGrowthAndSkills(root, ctx);
    };
  });

  root.querySelectorAll("[data-restore-belief]").forEach((b) => {
    b.onclick = async () => {
      await api(`/api/self_model/beliefs/${encodeURIComponent(b.dataset.restoreBelief)}/restore`, { method: "POST" });
      toast("已恢复到 SELF.md");
      renderGrowthAndSkills(root, ctx);
    };
  });

  const openSkillModal = (existing = null) => {
    const tiers = new Set((existing && existing.allowed_tiers) || ["owner_private", "trusted_dm", "group_social"]);
    showModal(`<div class="panel-header"><h2>${existing ? `编辑软技能 · ${esc(existing.skill_id)}` : "新建软技能 (SKILL.md)"}</h2><button class="btn small" id="skm-close">关闭</button></div>
      <div class="panel-body">
        <div class="form-grid">
          <label class="field"><span>Skill ID（小写英文/数字/下划线）</span><input id="skm-id" value="${esc(existing ? existing.skill_id : "")}" ${existing ? "readonly" : ""} placeholder="如 fact_check_rumor" /></label>
          <label class="field"><span>显示名称</span><input id="skm-name" value="${esc(existing ? existing.name : "")}" placeholder="如 热点传闻核查三步法" /></label>
          <label class="field" style="grid-column:1/-1"><span>一句话描述</span><input id="skm-desc" value="${esc(existing ? existing.description : "")}" /></label>
          <label class="field" style="grid-column:1/-1"><span>触发场景（放入极简目录索引，帮助主脑判断是否调用）</span><input id="skm-when" value="${esc(existing ? existing.when_to_use : "")}" /></label>
          <div class="field" style="grid-column:1/-1">
            <span>允许使用的信任域</span>
            <div class="row" style="gap:12px;flex-wrap:wrap;margin-top:4px">
              ${Object.entries(TIER_LABELS)
                .map(([k, lbl]) => `<label class="row" style="gap:4px"><input type="checkbox" class="skm-tier" value="${k}" ${tiers.has(k) ? "checked" : ""} /><span>${esc(lbl)}</span></label>`)
                .join("")}
            </div>
          </div>
          <label class="field" style="grid-column:1/-1"><span>操作步骤与经验正文 (Markdown)</span><textarea id="skm-body" rows="7" placeholder="1. 先做什么...\n2. 注意什么避坑点...">${esc(existing ? existing.body : "")}</textarea></label>
        </div>
        <div class="row" style="justify-content:flex-end;margin-top:12px"><button class="btn primary" id="skm-save">保存并生效</button></div>
      </div>`);
    $("skm-close").onclick = closeModal;
    $("skm-save").onclick = async () => {
      const pickedTiers = Array.from(document.querySelectorAll(".skm-tier:checked")).map((x) => x.value);
      try {
        await api("/api/skills", {
          method: "POST",
          body: JSON.stringify({
            skill_id: $("skm-id").value.trim(),
            name: $("skm-name").value.trim(),
            description: $("skm-desc").value.trim(),
            when_to_use: $("skm-when").value.trim(),
            allowed_tiers: pickedTiers,
            body: $("skm-body").value.trim(),
            status: existing ? existing.status : "active",
          }),
        });
        closeModal();
        toast("软技能已保存");
        renderGrowthAndSkills(root, ctx);
      } catch (err) {
        toast(`保存失败: ${err.message}`, true);
      }
    };
  };

  $("sk-new-btn").onclick = () => openSkillModal(null);
  $("sk-seed-btn").onclick = async () => {
    const r = await api("/api/skills/seed_templates", { method: "POST" });
    toast(`已导入 ${(r.created || []).length} 个推荐技能模板`);
    renderGrowthAndSkills(root, ctx);
  };
  root.querySelectorAll("[data-sk-edit]").forEach((b) => {
    b.onclick = () => {
      const sk = skills.find((x) => x.skill_id === b.dataset.skEdit);
      if (sk) openSkillModal(sk);
    };
  });
  root.querySelectorAll("[data-sk-status]").forEach((b) => {
    b.onclick = async () => {
      await api(`/api/skills/${encodeURIComponent(b.dataset.skStatus)}/status`, {
        method: "POST",
        body: JSON.stringify({ status: b.dataset.nextSt }),
      });
      toast("技能状态已更新");
      renderGrowthAndSkills(root, ctx);
    };
  });
  root.querySelectorAll("[data-sk-fb-ok]").forEach((b) => {
    b.onclick = async () => {
      await api(`/api/skills/${encodeURIComponent(b.dataset.skFbOk)}/feedback`, {
        method: "POST",
        body: JSON.stringify({ helpful: true }),
      });
      toast("已记 +1 有用反馈");
      renderGrowthAndSkills(root, ctx);
    };
  });
  root.querySelectorAll("[data-sk-fb-bad]").forEach((b) => {
    b.onclick = async () => {
      await api(`/api/skills/${encodeURIComponent(b.dataset.skFbBad)}/feedback`, {
        method: "POST",
        body: JSON.stringify({ helpful: false }),
      });
      toast("已记 +1 纠偏标记");
      renderGrowthAndSkills(root, ctx);
    };
  });
  root.querySelectorAll("[data-sk-rb]").forEach((b) => {
    b.onclick = async () => {
      await api(`/api/skills/${encodeURIComponent(b.dataset.skRb)}/rollback`, {
        method: "POST",
        body: JSON.stringify({ version: Number(b.dataset.skVer) }),
      });
      toast(`已回滚到 v${b.dataset.skVer}`);
      renderGrowthAndSkills(root, ctx);
    };
  });
}
