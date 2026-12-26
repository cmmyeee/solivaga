import { esc, renderInlineMarkdown, renderMarkdown } from "../../md.js";
import { $, api, closeModal, fmtDateTime, showModal, toast, toggleSwitchHtml } from "../api.js";
import { state } from "../state.js";
import { renderGrowthAndSkills } from "./growth_skills.js";
import { renderPersona } from "./persona.js";

const POOL_META = {
  knowledge: { label: "知识池 knowledge", badge: "accent" },
  episode: { label: "现场池 episode", badge: "green" },
  stream_lore: { label: "群梗池 stream_lore", badge: "gold" },
  self_note: { label: "自我池 self_note", badge: "green" },
  intention: { label: "待跟进 intention", badge: "amber" },
  skip: { label: "跳过 skip", badge: "" },
};

function stripFrontmatter(text) {
  const s = String(text || "");
  const m = /^---\r?\n[\s\S]*?\r?\n---\r?\n?/.exec(s);
  return m ? s.slice(m[0].length) : s;
}

export async function renderMemory(root, ctx) {
  if (state.memTab === "growth") {
    await renderGrowthAndSkills(root, ctx);
    return;
  }
  if (state.memTab === "self_model" || state.memTab === "identity" || state.memTab === "voice") {
    await renderPersona(root, ctx, { embedded: true, embeddedTab: state.memTab });
    return;
  }
  const cfg = await api("/api/config/app");
  state.appCfg = cfg;
  const memCfg = cfg.memory || {};

  root.innerHTML = `
    <details class="panel" style="margin-bottom:10px">
      <summary class="panel-header" style="cursor:pointer">
        <div class="row" style="gap:8px">
          <strong>记忆策略</strong>
          <span class="badge ${memCfg.strict_group_privacy ? "green" : "amber"}">群隐私 ${memCfg.strict_group_privacy ? "严" : "松"}</span>
          <span class="badge">预算 ${memCfg.context_budget_tokens ?? 120000}</span>
          <span class="badge">召回 ${memCfg.max_v2_recall ?? 5}</span>
          <span class="badge ${(memCfg.private_self_policy || "abstracted") === "isolated" ? "green" : memCfg.private_self_policy === "open" ? "amber" : ""}">私域 ${{ isolated: "隔离", abstracted: "脱敏", open: "放行" }[memCfg.private_self_policy || "abstracted"] || "脱敏"}</span>
        </div>
        <div class="row" onclick="event.stopPropagation()">
          <button class="btn xs tonal" id="mem-decay-persons" type="button">清理过期人物</button>
          <button class="btn xs primary" id="mem-consolidate" type="button">立即整理记忆</button>
        </div>
      </summary>
      <div class="panel-body">
        <div class="row-between" style="flex-wrap:wrap;gap:10px">
          ${toggleSwitchHtml("mem-strict-privacy", Boolean(memCfg.strict_group_privacy), "严格群聊隐私（群内禁碰私密档案）")}
          <div class="row" style="flex-wrap:wrap;gap:8px">
            <small>活跃预算</small><input id="mem-ctx-budget" type="number" style="width:92px" value="${memCfg.context_budget_tokens ?? 120000}" /><small>tok</small>
            <small>触发水位</small><input id="mem-trig-pct" type="number" style="width:58px" value="${memCfg.compression_trigger_percent ?? 80}" /><small>%</small>
            <small>压至</small><input id="mem-targ-pct" type="number" style="width:58px" value="${memCfg.compression_target_percent ?? 50}" /><small>%</small>
            <small>保底原话</small><input id="mem-min-msgs" type="number" style="width:62px" value="${memCfg.short_term_min_messages ?? 100}" /><small>条</small>
            <button class="btn small primary" id="mem-save-cfg">保存策略</button>
          </div>
        </div>
        <div class="row" style="flex-wrap:wrap;gap:12px;margin-top:10px">
          <small>整编周期：</small>
          <span><small>静默收口</small> <code>${memCfg.thread_idle_close_sec ?? 480}s</code></span>
          <span><small>线程压阈</small> <code>${memCfg.thread_max_pending ?? 40}条</code></span>
          <span><small>线程跨度</small> <code>${memCfg.thread_max_span_sec ?? 1800}s</code></span>
          <span><small>覆盖窗口</small> <code>${memCfg.supersede_window_sec ?? 7200}s</code></span>
          <span><small>群原文上限</small> <code>${memCfg.group_max_verbatim_messages ?? 120}→${memCfg.group_keep_verbatim_messages ?? 64}条</code></span>
        </div>
      </div>
    </details>

    <div id="mem-workspace"></div>
  `;

  function bindGlobalMemoryActions() {
    $("mem-decay-persons").onclick = async () => {
      const r = await api("/api/persons/forget_decay", { method: "POST" });
      toast(`已清理人物记忆：共 ${r.facts_forgotten || 0} 条（过期 ${r.facts_expired || 0} / 猜测 ${r.facts_tentative_forgotten || 0}）`);
      loadTab();
    };
    $("mem-consolidate").onclick = async () => {
      const r = await api("/api/brain/control", { method: "POST", body: JSON.stringify({ action: "consolidate_now" }) });
      toast(`整理完成：事件 +${r.hot_added}，人物遗忘 ${r.facts_forgotten || 0} 条`);
      loadTab();
    };
    $("mem-save-cfg").onclick = async () => {
      const next = structuredClone(state.appCfg);
      next.memory.strict_group_privacy = $("mem-strict-privacy").checked;
      next.memory.context_budget_tokens = Math.max(2000, Number($("mem-ctx-budget").value) || 120000);
      next.memory.compression_trigger_percent = Math.max(15, Math.min(95, Number($("mem-trig-pct").value) || 80));
      next.memory.compression_target_percent = Math.max(10, Math.min(next.memory.compression_trigger_percent - 5, Number($("mem-targ-pct").value) || 50));
      next.memory.short_term_min_messages = Math.max(4, Number($("mem-min-msgs").value) || 100);
      const res = await api("/api/config/app", { method: "PUT", body: JSON.stringify(next) });
      if (res?.config) state.appCfg = res.config;
      toast("记忆策略已保存");
    };
    root.querySelectorAll("[data-mtab]").forEach((b) => {
      b.onclick = () => {
        state.memTab = b.dataset.mtab;
        state.currentMemRef = "";
        state.currentPersonId = "";
        root.querySelectorAll("[data-mtab]").forEach((x) => x.classList.toggle("active", x === b));
        loadTab();
      };
    });
  }

  function fitColumns() {
    const grid = root.querySelector(".grid-2.mem-split");
    if (!grid) return;
    if (window.innerWidth <= 960) {
      grid.style.height = "";
      return;
    }
    const top = grid.getBoundingClientRect().top;
    grid.style.height = Math.max(400, window.innerHeight - top - 20) + "px";
  }

  if (state.memResizeHandler) window.removeEventListener("resize", state.memResizeHandler);
  state.memResizeHandler = () => fitColumns();
  window.addEventListener("resize", state.memResizeHandler);

  async function loadTab() {
    const seq = (state.memSeq = (state.memSeq || 0) + 1);
    const ws = $("mem-workspace");
    if (!ws) return;

    // --- TAB 3: SELF NOTES (L4) ---
    if (state.memTab === "self_notes") {
      const sn = await api("/api/memory/self_notes");
      if (seq !== state.memSeq) return;
      const active = sn.active || [];
      const archived = sn.archived || [];

      ws.innerHTML = `
        <div class="panel">
          <div class="panel-header">
            <div>
              <h2>📝 短期自我草稿（待整合进 SELF.md）</h2>
              <small>${active.length} 条活跃草稿（带使用回执，已吸收进 SELF.md 的不会重复注入） · ${archived.length} 条已整合归档</small>
            </div>
            <button class="btn small primary" id="sn-consolidate-into-self">🌙 立即整合进 SELF.md</button>
          </div>
          <div class="panel-body stack">
            <div class="item-box" style="flex-wrap:wrap;background:var(--surface-2)">
              <input id="sn-new-txt" style="flex:2;min-width:220px" placeholder="写一条自我叙事 / 近况认识（进 system prompt）..." />
              <input id="sn-new-trigger" style="flex:1;min-width:160px" placeholder="起因 trigger（可选，记录由哪件事触发）" />
              <input id="sn-new-weight" type="number" step="0.1" min="0.1" max="2.0" value="1.0" style="width:76px" title="权重 (0.1~2.0)" />
              <button class="btn small primary" id="sn-add-btn">+ 写入自我池</button>
            </div>

            <div class="list-stack" style="max-height:520px">
              ${
                active.length
                  ? active
                      .map((n) => {
                        const evid = (() => {
                          try {
                            return JSON.parse(n.evidence_json || "[]");
                          } catch {
                            return [];
                          }
                        })();
                        const used = Number(n.used_count || 0);
                        return `<div class="item-box">
                          <div style="flex:1;min-width:0">
                            <div class="row" style="gap:6px;margin-bottom:4px">
                              <span class="badge green">权重 ${Number(n.weight || 1).toFixed(1)}</span>
                              <span class="badge ${used > 0 ? "accent" : ""}">${used > 0 ? `✓ 真实引用 ${used} 次` : "尚未被引用"}</span>
                              <span class="badge">${esc(n.source_stream || "unknown")}</span>
                              ${evid.length ? `<span class="badge gold">证据 ${evid.length} 条</span>` : ""}
                            </div>
                            <div class="md-prose" style="font-size:13.5px">${renderInlineMarkdown(n.narrative || "")}</div>
                            <div style="margin-top:4px">
                              <small>${n.trigger_text ? `起因：${esc(n.trigger_text)}` : "⚠ 无起因记录（旧笔记或手动未填）"} · 创建于 ${fmtDateTime(n.created_at)}</small>
                            </div>
                          </div>
                          <button class="btn small danger" data-del-sn="${esc(n.note_id)}">删</button>
                        </div>`;
                      })
                      .join("")
                  : `<div class="empty-state">暂无活跃自我叙事</div>`
              }
            </div>

            ${
              archived.length
                ? `<details class="mem-archived">
                    <summary>已归档自我叙事 (${archived.length} 条)</summary>
                    <div class="list-stack" style="max-height:220px;margin-top:8px">
                      ${archived.map((n) => `<div class="item-box"><small>[归档 · ${fmtDateTime(n.created_at)}] ${esc(n.narrative)}</small></div>`).join("")}
                    </div>
                  </details>`
                : ""
            }
          </div>
        </div>
      `;

      $("sn-consolidate-into-self").onclick = async () => {
        $("sn-consolidate-into-self").disabled = true;
        toast("正在执行睡眠整合，将有效草稿吸收进 SELF.md...");
        try {
          const r = await api("/api/self_model/consolidate", { method: "POST", body: JSON.stringify({ mode: "sleep" }) });
          const res = r.result || {};
          toast(`整合完成：${res.decision || "ok"}（归档 ${(res.retired_notes || []).length} 条）`);
          loadTab();
        } catch (e) {
          toast(`整合失败: ${e.message}`, true);
          $("sn-consolidate-into-self").disabled = false;
        }
      };
      $("sn-add-btn").onclick = async () => {
        const txt = $("sn-new-txt").value.trim();
        if (!txt) return toast("请输入自我叙事内容", true);
        await api("/api/memory/self_notes", {
          method: "POST",
          body: JSON.stringify({
            narrative: txt,
            trigger: $("sn-new-trigger").value.trim(),
            weight: Number($("sn-new-weight").value) || 1.0,
          }),
        });
        toast("已写入自我池");
        loadTab();
      };
      ws.querySelectorAll("[data-del-sn]").forEach((btn) => {
        btn.onclick = async () => {
          await api(`/api/memory/self_notes/${encodeURIComponent(btn.dataset.delSn)}`, { method: "DELETE" });
          toast("已删除自我叙事");
          loadTab();
        };
      });
      return;
    }

    // --- TAB 4: MEMORY ROUTING AUDIT ---
    if (state.memTab === "routes") {
      const pool = state.memRoutePoolFilter || "";
      const res = await api(`/api/memory/routes?limit=120${pool ? `&pool=${encodeURIComponent(pool)}` : ""}`).catch(() => ({ items: [] }));
      if (seq !== state.memSeq) return;
      const items = res.items || [];
      const counts = { knowledge: 0, episode: 0, self_note: 0, intention: 0, skip: 0 };
      items.forEach((r) => {
        if (r.pool in counts) counts[r.pool] += 1;
      });

      ws.innerHTML = `
        <div class="panel">
          <div class="panel-header">
            <div>
              <h2>🧭 记忆分池审计 (memory_routes · ${items.length} 条)</h2>
              <small>记录 <code>remember</code> 的选池理由与整编写入（含知识池同题材合并）；理由空洞或把读到的当经历是分池退化信号</small>
            </div>
            <div class="filter-pills">
              ${[
                ["", `全部 (${items.length})`],
                ["knowledge", "知识池"],
                ["episode", "现场池"],
                ["self_note", "自我池"],
                ["intention", "待跟进"],
                ["skip", "跳过 skip"],
              ]
                .map(([k, lbl]) => `<button type="button" class="filter-pill ${pool === k ? "active" : ""}" data-rpool="${k}">${lbl}</button>`)
                .join("")}
            </div>
          </div>
          <div class="panel-body">
            ${
              !pool && items.length
                ? `<div class="row" style="margin-bottom:12px">
                    <span class="badge accent">知识 ${counts.knowledge}</span>
                    <span class="badge green">现场 ${counts.episode}</span>
                    <span class="badge gold">自我 ${counts.self_note}</span>
                    <span class="badge amber">待跟进 ${counts.intention}</span>
                    <span class="badge">跳过 ${counts.skip}</span>
                  </div>`
                : ""
            }
            <div class="list-stack" style="max-height:600px">
              ${
                items.length
                  ? items
                      .map((x) => {
                        const pm = POOL_META[x.pool] || { label: x.pool, badge: "" };
                        const evid = (() => {
                          try {
                            return JSON.parse(x.evidence_json || "[]");
                          } catch {
                            return [];
                          }
                        })();
                        const noReason = !String(x.reason || "").trim();
                        return `<div class="item-box">
                          <div style="flex:1;min-width:0">
                            <div class="row" style="gap:6px;margin-bottom:4px">
                              <span class="badge ${pm.badge}">${esc(pm.label)}</span>
                              <small>${fmtDateTime(x.created_at)} · <code>${esc(x.source_stream || "—")}</code></small>
                              ${evid.length ? `<span class="badge gold">证据 ${evid.length} 条</span>` : ""}
                              ${x.target_ref ? `<span class="rc-chip">→ ${esc(String(x.target_ref).slice(0, 22))}</span>` : ""}
                            </div>
                            <div style="font-size:13px">${esc(String(x.content || "").length > 600 ? String(x.content).slice(0, 599) + "…" : String(x.content || ""))}</div>
                            <div style="margin-top:4px">
                              <small style="${noReason ? "color:var(--red)" : ""}"><strong>选池理由：</strong>${esc(x.reason || "（未提供理由）")}</small>
                            </div>
                          </div>
                        </div>`;
                      })
                      .join("")
                  : `<div class="empty-state">暂无该池子的分池审计记录；模型下次调用 remember 时，选池决策与理由会自动记录在这里。</div>`
              }
            </div>
          </div>
        </div>
      `;

      ws.querySelectorAll("[data-rpool]").forEach((btn) => {
        btn.onclick = () => {
          state.memRoutePoolFilter = btn.dataset.rpool;
          loadTab();
        };
      });
      return;
    }

    // --- SPLIT VIEW TABS: units | persons | diaries ---
    ws.innerHTML = `
      <div class="grid-2 mem-split">
        <div class="panel">
          <div class="panel-header">
            <div class="row" style="flex:1">
              <input id="mem-q" placeholder="搜索关键词..." style="flex:1" />
              <select id="mem-scope">
                <option value="">全部</option>
                <option value="public_shared">public_shared</option>
                <option value="private_confidential">private_confidential</option>
              </select>
              <button class="btn small" id="mem-search-btn">筛选</button>
            </div>
          </div>
          <div class="panel-body"><div class="list-stack" id="mem-left-list">加载中...</div></div>
        </div>
        <div class="panel">
          <div class="panel-header">
            <div>
              <h2 id="mem-right-title">详情预览</h2>
              <code id="mem-cur-ref">点左侧条目查看</code>
            </div>
            <div class="row" id="mem-pane-switch" hidden></div>
            <div class="row" id="mem-view-switcher">
              <button class="btn small ${state.memViewMode === "preview" ? "primary" : ""}" data-mview="preview">📖 渲染</button>
              <button class="btn small ${state.memViewMode === "edit" ? "primary" : ""}" data-mview="edit">✏️ 原文</button>
              <button class="btn small ${state.memViewMode === "split" ? "primary" : ""}" data-mview="split">◫ 分栏</button>
            </div>
          </div>
          <div class="panel-body">
            <div id="mem-person-facts" class="person-facts" hidden></div>
            <div id="mem-right-stage"></div>
            <div class="row" style="justify-content:flex-end;margin-top:10px"><button class="btn primary small" id="mem-save-file">💾 保存 Markdown 文件</button></div>
          </div>
        </div>
      </div>
    `;
    fitColumns();

    const applyMemPane = () => {
      const box = $("mem-person-facts");
      const stage = $("mem-right-stage");
      const sw = $("mem-view-switcher");
      const save = $("mem-save-file");
      const factsOn = Boolean(box && !box.hidden && state.memPane === "facts");
      if (box) box.style.display = factsOn ? "" : "none";
      if (stage) stage.style.display = factsOn ? "none" : "";
      if (sw) sw.style.display = factsOn ? "none" : "";
      if (save) save.style.display = factsOn || !state.memEditable ? "none" : "";
      const paneBox = $("mem-pane-switch");
      if (paneBox) {
        paneBox.querySelectorAll("[data-pane]").forEach((b) => b.classList.toggle("primary", b.dataset.pane === state.memPane));
      }
      const titleEl = $("mem-right-title");
      if (titleEl) {
        if (!titleEl.dataset.base) titleEl.dataset.base = titleEl.textContent;
        titleEl.textContent = factsOn ? "人物槽位事实" : titleEl.dataset.base;
      }
    };

    const renderMemStage = (text = state.memPreviewText, editable = state.memEditable) => {
      state.memPreviewText = String(text || "");
      state.memEditable = Boolean(editable);
      const stage = $("mem-right-stage");
      if (!stage) return;
      const mdHtml = `<div class="md-preview-box md-prose" id="mem-md-render">${renderMarkdown(stripFrontmatter(state.memPreviewText))}</div>`;
      const taHtml = `<textarea id="mem-editor" class="code" rows="16" style="width:100%" ${state.memEditable ? "" : "readonly"}>${esc(state.memPreviewText)}</textarea>`;
      if (state.memViewMode === "preview") stage.innerHTML = mdHtml;
      else if (state.memViewMode === "edit") stage.innerHTML = taHtml;
      else stage.innerHTML = `<div class="md-split">${taHtml}${mdHtml}</div>`;
      const ed = $("mem-editor");
      if (ed) {
        ed.oninput = () => {
          state.memPreviewText = ed.value;
          const previewEl = $("mem-md-render");
          if (previewEl) previewEl.innerHTML = renderMarkdown(stripFrontmatter(ed.value));
        };
      }
      applyMemPane();
    };

    const personFactsHtml = (p) => {
      const facts = (p && p.facts_v2) || [];
      const persFacts = (p && p.personality_facts) || [];
      const catOrder = ["identity", "bot_meta", "preference", "taboo", "temporary_state"];
      const byCat = {};
      const forgotten = [];
      facts.forEach((f) => {
        if (f.status === "superseded") forgotten.push(f);
        else (byCat[f.category] = byCat[f.category] || []).push(f);
      });
      const shortVis = (v) => {
        const s = String(v || "");
        if (!s) return "—";
        if (s === "global") return "全局";
        if (s === "owner_only") return "主人";
        if (s.startsWith("stream:")) {
          const rest = s.slice(7);
          if (rest.startsWith("qq:group:")) return `群 ${rest.slice(9)}`;
          if (rest.startsWith("qq:private:")) return `私聊 ${rest.slice(11)}`;
          if (rest.startsWith("web:")) return "网页";
          return rest;
        }
        if (s.startsWith("private:")) return "私聊";
        return s;
      };
      const rowHtml = (f) => {
        const conf = typeof f.confidence === "number" ? `${(f.confidence * 100).toFixed(0)}%` : "—";
        const vis = String(f.visibility || "—");
        const ttl = f.expires_at ? ` · 至 ${new Date(f.expires_at).toLocaleDateString("zh-CN")}` : "";
        const tentative = f.status !== "confirmed";
        return `<li class="pf-li${tentative ? " tentative" : ""}" title="${tentative ? "待确认" : "已确认"}"><span class="pf-body"><span class="pf-txt"><span class="pf-tag">[${esc(f.slot_key)}]</span> ${esc(f.content)}<span class="pf-meta" title="${esc(vis)}${esc(ttl)}"> · ${esc(conf)} · ${esc(shortVis(vis))}</span></span><button class="pf-del" data-del-fact="${esc(f.fact_id)}" title="遗忘这条错误或过期事实">遗忘</button></span></li>`;
      };
      const catBlock = (name, rowsHtml, count) => `<h4 class="md-h3 pf-sec">${esc(name)}<small>${count}</small></h4><ul class="md-ul pf-list">${rowsHtml}</ul>`;
      const groups = catOrder.filter((c) => byCat[c]).map((c) => catBlock(c, byCat[c].map(rowHtml).join(""), byCat[c].length)).join("");
      const persHtml = persFacts.length
        ? catBlock("personality", persFacts.map((f) => `<li class="pf-li"><span class="pf-meta">${esc(f.category || "性格")} ·</span> ${esc(f.content)}</li>`).join(""), persFacts.length)
        : "";
      const forgottenHtml = forgotten.length
        ? `<details class="pf-forgotten"><summary>已失效 / 已遗忘 (${forgotten.length})</summary><ul class="md-ul pf-list">${forgotten.map((f) => `<li class="pf-li"><span class="pf-tag">[${esc(f.slot_key)}]</span> ${esc(f.content)}<span class="pf-meta"> · 已遗忘</span></li>`).join("")}</ul></details>`
        : "";
      const active = facts.filter((f) => f.status === "confirmed").length;
      const tentative = facts.filter((f) => f.status === "tentative").length;
      return `<div class="person-facts-head">
          <div class="pf-head-left">
            <h3>${esc(p.display_name)} · 槽位事实</h3>
            <small>已确认 ${active} · 待确认 ${tentative}（主观性格与低置信禁忌需二次印证晋升）· 已遗忘 ${forgotten.length}</small>
          </div>
        </div>
        <div class="person-facts-body"><div class="md-prose">${!groups && !persHtml ? '<p class="md-empty">暂无活跃槽位事实</p>' : ""}${groups}${persHtml}${forgottenHtml}</div></div>`;
    };

    const renderPersonFacts = (person) => {
      const box = $("mem-person-facts");
      const paneBox = $("mem-pane-switch");
      if (!box) return;
      if (!person) {
        box.hidden = true;
        box.innerHTML = "";
        if (paneBox) {
          paneBox.hidden = true;
          paneBox.innerHTML = "";
        }
        state.memPane = "md";
        applyMemPane();
        return;
      }
      box.hidden = false;
      box.innerHTML = personFactsHtml(person);
      const total = (person.facts_v2 || []).filter((f) => f.status !== "superseded").length;
      if (paneBox) {
        if (!total) {
          paneBox.hidden = true;
          paneBox.innerHTML = "";
          state.memPane = "md";
        } else {
          paneBox.hidden = false;
          paneBox.innerHTML = `<button class="btn small" data-pane="facts">槽位事实 ${total}</button><button class="btn small" data-pane="md">Markdown</button>`;
          paneBox.querySelectorAll("[data-pane]").forEach((b) => {
            b.onclick = () => {
              state.memPane = b.dataset.pane;
              applyMemPane();
            };
          });
        }
      }
      applyMemPane();
      box.querySelectorAll("[data-del-fact]").forEach((b) => {
        b.onclick = async (e) => {
          e.stopPropagation();
          await api(`/api/persons/facts/${encodeURIComponent(b.dataset.delFact)}`, { method: "DELETE" });
          toast("已遗忘该条人物事实");
          loadLeftData();
        };
      });
    };

    ws.querySelectorAll("[data-mview]").forEach((btn) => {
      btn.onclick = () => {
        state.memViewMode = btn.dataset.mview;
        ws.querySelectorAll("[data-mview]").forEach((x) => x.classList.toggle("primary", x === btn));
        renderMemStage(state.memPreviewText, state.memEditable);
      };
    });

    $("mem-save-file").onclick = async () => {
      if (!state.currentMemRef || !state.memEditable) return toast("请先从左侧选择可编辑档案");
      await api("/api/memory/file", { method: "PUT", body: JSON.stringify({ ref: state.currentMemRef, content: state.memPreviewText }) });
      toast("Markdown 文件已保存");
      renderMemStage(state.memPreviewText, true);
    };

    const loadLeftData = async () => {
      const subSeq = (state.memSeq = (state.memSeq || 0) + 1);
      const q = ($("mem-q") ? $("mem-q").value : "").trim();
      const scope = $("mem-scope") ? $("mem-scope").value : "";
      const box = $("mem-left-list");
      const titleEl = $("mem-right-title");
      if (titleEl) {
        titleEl.textContent = state.memTab === "units" ? "事件详情 (Markdown)" : "Markdown 预览与编辑";
        titleEl.dataset.base = titleEl.textContent;
      }

      if (state.memTab === "units") {
        const f = state.memFilters;
        const qs = new URLSearchParams({ q, category: f.category, status: f.status, visibility: scope, stream: f.stream, limit: "40", offset: String(f.offset || 0) });
        const [ov, data] = await Promise.all([
          api(`/api/memory/overview?q=${encodeURIComponent(q)}&scope=${encodeURIComponent(scope)}`),
          api(`/api/memory/units?${qs.toString()}`),
        ]);
        if (subSeq !== state.memSeq) return;
        const items = data.items || [];
        const total = data.total || 0;
        const from = items.length ? (data.offset || 0) + 1 : 0;
        const to = (data.offset || 0) + items.length;
        const opts = (pairs, cur) => pairs.map(([v, lbl]) => `<option value="${esc(v)}" ${v === cur ? "selected" : ""}>${esc(lbl)}</option>`).join("");
        const streams = (data.streams || []).map((s) => [s.stream_id, `${s.stream_id} (${s.count})`]);

        box.innerHTML =
          `<div class="item-box" style="flex-wrap:wrap">
            <div style="flex:1">
              <div class="row" style="gap:6px;flex-wrap:wrap">
                <select data-mf="category">${opts([["", "全部池子"], ["episode", "现场池 episode"], ["knowledge", "知识池 knowledge"], ["stream_lore", "群梗池 stream_lore"]], f.category)}</select>
                <select data-mf="status">${opts([["", "全部状态"], ["active", "active"], ["superseded", "superseded"], ["archived", "archived"]], f.status)}</select>
                <select data-mf="stream">${opts([["", "全部流"], ...streams], f.stream)}</select>
                <button class="btn small" data-mf-reset>重置</button>
              </div>
              <small>共 <strong>${total}</strong> 条 · 当前 ${from}-${to} · 引擎 ${esc(ov.engine || "v2")}</small>
            </div>
            <div class="row" style="gap:6px">
              <button class="btn small" data-mf-prev ${(data.offset || 0) <= 0 ? "disabled" : ""}>上一页</button>
              <button class="btn small" data-mf-next ${to >= total ? "disabled" : ""}>下一页</button>
            </div>
          </div>` +
          (items.length
            ? items
                .map((m) => {
                  const badge = m.status === "active" ? "green" : m.status === "superseded" ? "amber" : "red";
                  const sc = m.source_scope === "autonomy" ? "自主" : m.source_scope === "private" ? "私聊" : "群聊";
                  const vis = String(m.visibility || "");
                  const visShort = vis === "global" ? "全局" : vis === "owner_only" ? "主人可见" : vis.startsWith("stream:") ? "本流" : vis.startsWith("private:") ? "私聊专属" : vis;
                  return `<div class="item-box clickable" data-unit-detail="${esc(m.memory_id)}">
                    <div style="flex:1;min-width:0">
                      <div><span class="badge ${badge}">${esc(m.status)}</span> <span class="badge">${esc(sc)}</span> <span class="badge">${esc(m.category)}</span> <span class="badge accent">${esc(visShort)}</span>${m.raw_ref ? ` <span class="badge gold" title="${esc(m.raw_ref)}">📄 原档</span>` : ""} <strong>${esc(m.summary)}</strong></div>
                      <small>${fmtDateTime(m.event_ts)} · ${esc(m.stream_id)}${m.thread_id ? " · 线 " + esc(m.thread_id) : ""}${m.superseded_by ? " · 被 " + esc(m.superseded_by) + " 取代" : ""}</small>
                      <small style="display:block">实体: ${esc((m.entities || []).join("、") || "—")} · 关键词: ${esc(m.keywords_aliases || "—")}</small>
                      <small style="display:block">强度 ${Number(m.strength ?? 1).toFixed(2)} · 被引用 ${Number(m.cited_count || 0)} 次 · 召回 ${Number(m.recall_count || 0)} 次${m.category === "episode" && Number(m.recall_count || 0) >= 5 && Number(m.cited_count || 0) === 0 ? ` · <span class="badge amber">高召回零引用·加速衰减</span>` : ""}</small>
                    </div>
                    <button class="btn small danger" data-del-unit="${esc(m.memory_id)}">归档</button>
                  </div>`;
                })
                .join("")
            : `<div class="empty-state">没有符合条件的事件</div>`);

        box.querySelectorAll("[data-mf]").forEach((el) => {
          el.onchange = () => {
            state.memFilters[el.dataset.mf] = el.value;
            state.memFilters.offset = 0;
            loadLeftData();
          };
        });
        if (box.querySelector("[data-mf-reset]")) {
          box.querySelector("[data-mf-reset]").onclick = () => {
            state.memFilters = { category: "", status: "active", visibility: "", stream: "", offset: 0 };
            loadLeftData();
          };
        }
        if (box.querySelector("[data-mf-prev]")) {
          box.querySelector("[data-mf-prev]").onclick = () => {
            state.memFilters.offset = Math.max(0, (state.memFilters.offset || 0) - 40);
            loadLeftData();
          };
        }
        if (box.querySelector("[data-mf-next]")) {
          box.querySelector("[data-mf-next]").onclick = () => {
            state.memFilters.offset = (state.memFilters.offset || 0) + 40;
            loadLeftData();
          };
        }
        const openUnit = async (m) => {
          const unitSeq = (state.memUnitSeq = (state.memUnitSeq || 0) + 1);
          state.currentMemRef = m.memory_id;
          $("mem-cur-ref").textContent = m.raw_ref ? `${m.memory_id} · ${m.raw_ref}` : m.memory_id;
          renderPersonFacts(null);
          const baseLines = [
            `# ${m.memory_id}`,
            `- **状态**: \`${m.status}\`${m.superseded_by ? `（被 \`${m.superseded_by}\` 取代）` : ""}`,
            `- **类别 / 来源 / 可见域**: \`${m.category}\` · \`${m.source_scope}\` · \`${m.visibility}\``,
            `- **所属池**: ${(POOL_META[m.category] || {}).label || m.category}`,
            `- **流 / 线程**: \`${m.stream_id}\`${m.thread_id ? ` · 线程 \`${m.thread_id}\`` : ""}`,
            `- **时间 / 重要性**: ${fmtDateTime(m.event_ts)} · ${m.importance}`,
            `- **强度 / 使用回执**: ${Number(m.strength ?? 1).toFixed(2)} · 被引用 ${Number(m.cited_count || 0)} 次（引用会让衰减变慢）· 召回 ${Number(m.recall_count || 0)} 次`,
            m.last_cited_at ? `- **上次被引用**: ${fmtDateTime(m.last_cited_at)}` : `- **上次被引用**: 从未`,
            `- **归档规则**: ① 强度<0.12 且重要性<0.5 且超 30 天零引用；② episode 被召回 ≥10 次且 0 引用且超 7 天加速归档（不删除，knowledge/主人专属豁免）`,
            `- **实体**: ${(m.entities || []).join("、") || "—"}`,
            `- **关键词**: ${m.keywords_aliases || "—"}`,
            `- **原话消息号**: ${(m.source_msg_ids || []).map((x) => `\`${x}\``).join(", ") || "—"}`,
            ...(m.raw_ref ? [`- **关联完整档案**: \`${m.raw_ref}\``] : []),
            "",
            "## 事件摘要",
            m.summary || "",
          ];
          const baseMd = baseLines.join("\n");
          renderMemStage(baseMd, false);
          if (m.raw_ref) {
            try {
              const res = await api(`/api/memory/file?ref=${encodeURIComponent(m.raw_ref)}`);
              if (unitSeq !== state.memUnitSeq || state.memTab !== "units") return;
              const body = stripFrontmatter(res.content || "").trim();
              if (body) {
                renderMemStage(`${baseMd}\n\n---\n\n## 关联完整档案 (\`${m.raw_ref}\`)\n\n${body}`, false);
              }
            } catch {
              // 关联文件可能已被手动清理，保留摘要视图即可
            }
          }
        };
        box.querySelectorAll("[data-unit-detail]").forEach((el) => {
          el.onclick = (ev) => {
            if (ev.target.closest("button")) return;
            box.querySelectorAll("[data-unit-detail]").forEach((x) => x.classList.remove("selected"));
            el.classList.add("selected");
            const m = items.find((x) => x.memory_id === el.dataset.unitDetail);
            if (m) openUnit(m);
          };
        });
        box.querySelectorAll("[data-del-unit]").forEach((b) => {
          b.onclick = async () => {
            if (!confirm("归档这条记忆事件？（软失效，可在数据库里回溯）")) return;
            await api(`/api/memory/units/${encodeURIComponent(b.dataset.delUnit)}`, { method: "DELETE" });
            loadLeftData();
          };
        });
        if (items.length) {
          openUnit(items[0]);
          const firstEl = box.querySelector("[data-unit-detail]");
          if (firstEl) firstEl.classList.add("selected");
        } else {
          renderMemStage("### 暂无匹配记忆事件\n尝试放宽筛选条件或点击「立即整理记忆」。", false);
        }
      } else if (state.memTab === "persons") {
        const ps = await api("/api/persons");
        if (subSeq !== state.memSeq) return;
        const allItems = ps.items || [];
        const kw = q.toLowerCase();
        const items = kw ? allItems.filter((p) => `${p.display_name} ${p.relationship} ${p.short_gist || ""}`.toLowerCase().includes(kw)) : allItems;
        state.personsCache = {};
        allItems.forEach((p) => (state.personsCache[p.person_id] = p));

        box.innerHTML = items.length
          ? items
              .map((p) => {
                const activeFacts = (p.facts_v2 || []).filter((f) => f.status !== "superseded");
                const pendingFacts = activeFacts.filter((f) => f.status === "tentative").length;
                const persCount = (p.personality_facts || []).length;
                const idents = (p.identities || []).map((i) => `${i.platform}:${i.latest_nickname || "?"}`).join(" · ");
                // 关系态徽章：只在真有区分度时出现（一句分寸提示，或摩擦过线），最多两个窗口。
                const relBadges = (p.rel_states || [])
                  .filter((r) => String(r.stance_hint || "").trim() || Number(r.friction || 0) >= 0.25)
                  .slice(0, 2)
                  .map((r) => {
                    const hint = String(r.stance_hint || "").trim();
                    const hot = Number(r.friction || 0) >= 0.25 || hint.includes("摩擦");
                    const label = (hint ? hint.split(/[（(]/)[0] : "刚有小摩擦").slice(0, 12);
                    const title = `${esc(r.stream_id)} · 亲疏 ${Number(r.warmth || 0).toFixed(2)} · 摩擦 ${Number(r.friction || 0).toFixed(2)}${hint ? ` · ${esc(hint)}` : ""}`;
                    return `<span class="badge ${hot ? "red" : "green"}" title="${title}">${hot ? "⚡" : "🤝"} ${esc(label)}</span>`;
                  })
                  .join("");
                return `<div class="item-box clickable ${state.currentPersonId === p.person_id ? "selected" : ""}" data-open-ref="${esc(p.profile_ref)}" data-person-id="${esc(p.person_id)}">
                  <div style="flex:1;min-width:0">
                    <div><strong>${esc(p.display_name)}</strong> <small>(${esc(p.uid_masked)} · ${esc(p.relationship)})</small></div>
                    <div><small>身份：${esc(idents || "—")}</small></div>
                    <div style="margin-top:2px"><small>${esc(p.short_gist || "暂无印象")}</small></div>
                    <div style="margin-top:6px">
                      <span class="badge accent">槽位 ${activeFacts.length}</span>
                      ${pendingFacts ? `<span class="badge amber">待确认 ${pendingFacts}</span>` : ""}
                      ${persCount ? `<span class="badge gold">性格 ${persCount}</span>` : ""}
                      ${relBadges}
                    </div>
                  </div>
                  <button class="btn small tonal" data-edit-person="${esc(p.person_id)}">编辑</button>
                </div>`;
              })
              .join("")
          : `<div class="empty-state">还没有人物档案</div>`;

        renderPersonFacts(state.currentPersonId ? state.personsCache[state.currentPersonId] || null : null);
        if (!state.currentPersonId) {
          renderMemStage("### 人物与槽位档案\n点击左侧任意人物，在右侧查看或遗忘结构化槽位事实，并可切换 Markdown 原文编辑。", false);
        }

        box.querySelectorAll("[data-open-ref]").forEach((el) => {
          el.onclick = async (e) => {
            if (e.target.closest("button")) return;
            box.querySelectorAll("[data-open-ref]").forEach((x) => x.classList.remove("selected"));
            el.classList.add("selected");
            const ref = el.dataset.openRef;
            const seq = (state.memPersonSeq = (state.memPersonSeq || 0) + 1);
            const res = await api(`/api/memory/file?ref=${encodeURIComponent(ref)}`);
            if (seq !== state.memPersonSeq) return;
            state.currentMemRef = ref;
            $("mem-cur-ref").textContent = ref;
            renderMemStage(res.content || "", true);
            const pid = el.dataset.personId || "";
            state.currentPersonId = pid;
            renderPersonFacts(pid ? state.personsCache[pid] || null : null);
          };
        });
        box.querySelectorAll("[data-edit-person]").forEach((b) => {
          b.onclick = (e) => {
            e.stopPropagation();
            const p = state.personsCache[b.dataset.editPerson];
            if (!p) return;
            const others = Object.values(state.personsCache || {}).filter((x) => x.person_id !== p.person_id);
            const identsHtml = (p.identities || [])
              .map(
                (i) => `<span class="badge accent">${esc(i.platform)}:${esc(i.uid_masked || i.latest_nickname || "?")}${i.latest_nickname ? ` (${esc(i.latest_nickname)})` : ""}</span>`,
              )
              .join(" ");
            showModal(`<div class="panel-header"><h2>编辑 · ${esc(p.display_name)}</h2><button class="btn small" id="pe-close">关闭</button></div>
              <div class="panel-body">
                <div class="form-grid">
                  <label class="field"><span>称呼</span><input id="pe-name" value="${esc(p.display_name)}" /></label>
                  <label class="field"><span>关系</span><select id="pe-rel">${["owner", "close_friend", "friend", "acquaintance", "stranger", "bot"].map((r) => `<option value="${r}" ${p.relationship === r ? "selected" : ""}>${r}</option>`).join("")}</select></label>
                  <label class="field" style="grid-column:1/-1"><span>一句话印象</span><input id="pe-gist" value="${esc(p.short_gist || "")}" /></label>
                </div>
                <div class="row" style="justify-content:flex-end;margin-top:12px"><button class="btn primary" id="pe-save">保存基本档案</button></div>

                <hr style="border:none;border-top:1px solid var(--line);margin:14px 0" />
                <div style="margin-bottom:8px"><strong>🔗 跨平台账号关联（关系底色随人走，私聊记忆跨端贯通）</strong></div>
                <div class="row" style="gap:6px;flex-wrap:wrap;margin-bottom:10px" id="pe-idents-list">${identsHtml || "<small>暂无跨平台身份</small>"}</div>
                <div class="row" style="gap:6px;flex-wrap:wrap">
                  <select id="pe-link-plat" style="width:110px">
                    <option value="bilibili">bilibili</option>
                    <option value="qq">qq</option>
                    <option value="weixin">weixin</option>
                  </select>
                  <input id="pe-link-uid" placeholder="该平台的 UID" style="flex:1;min-width:140px" />
                  <input id="pe-link-nick" placeholder="该平台昵称（可选）" style="width:140px" />
                  <button class="btn small tonal" id="pe-link-btn">+ 绑定账号</button>
                </div>

                ${
                  others.length
                    ? `<div style="margin-top:12px;padding-top:10px;border-top:1px dashed var(--line)">
                        <small>如果同一个人在不同平台已经被建成了两份档案，可以把另一份合并进当前人物：</small>
                        <div class="row" style="gap:6px;margin-top:6px">
                          <select id="pe-merge-src" style="flex:1">
                            <option value="">选择要合并进来的重复档案...</option>
                            ${others.map((o) => `<option value="${esc(o.person_id)}">${esc(o.display_name)} (${esc(o.platform)} · ${esc(o.uid_masked)})</option>`).join("")}
                          </select>
                          <button class="btn small danger" id="pe-merge-btn">合并档案</button>
                        </div>
                      </div>`
                    : ""
                }
              </div>`);
            $("pe-close").onclick = closeModal;
            $("pe-save").onclick = async () => {
              await api(`/api/persons/${p.person_id}`, {
                method: "PATCH",
                body: JSON.stringify({ display_name: $("pe-name").value.trim(), relationship: $("pe-rel").value, short_gist: $("pe-gist").value.trim() }),
              });
              closeModal();
              loadLeftData();
            };
            $("pe-link-btn").onclick = async () => {
              const plat = $("pe-link-plat").value;
              const uid = $("pe-link-uid").value.trim();
              const nick = $("pe-link-nick").value.trim();
              if (!uid) {
                toast("请填写目标平台的 UID", true);
                return;
              }
              try {
                await api(`/api/persons/${encodeURIComponent(p.person_id)}/identities/link`, {
                  method: "POST",
                  body: JSON.stringify({ platform: plat, platform_uid: uid, nickname: nick }),
                });
                toast(`已关联 ${plat} 账号`);
                closeModal();
                loadLeftData();
              } catch (err) {
                toast(`关联失败: ${err.message}`, true);
              }
            };
            if ($("pe-merge-btn")) {
              $("pe-merge-btn").onclick = async () => {
                const srcId = $("pe-merge-src").value;
                if (!srcId) return;
                if (!confirm("确认将该重复档案的身份、聊天记录与私聊记忆全部合并到当前人物？此操作不可撤销。")) return;
                try {
                  await api("/api/persons/merge", {
                    method: "POST",
                    body: JSON.stringify({ target_person_id: p.person_id, source_person_id: srcId }),
                  });
                  toast("人物档案已合并");
                  closeModal();
                  loadLeftData();
                } catch (err) {
                  toast(`合并失败: ${err.message}`, true);
                }
              };
            }
          };
        });
      } else {
        // diaries + thread watermarks
        const [comp, threadsRes] = await Promise.all([
          api("/api/memory/compaction"),
          api(`/api/memory/threads?limit=100${q ? `&q=${encodeURIComponent(q)}` : ""}`),
        ]);
        if (subSeq !== state.memSeq) return;
        const streams = comp.streams || [];
        const diaries = comp.diaries || [];
        const tCounts = threadsRes.counts || {};
        const tOpen = tCounts.open || { threads: 0, pending: 0 };
        const tClosed = tCounts.closed || { threads: 0, pending: 0 };
        const tItems = (threadsRes.items || []).slice(0, 60);

        box.innerHTML =
          `<div class="mem-sec"><strong>📊 各窗口上下文水位</strong><small>超过阈值自动触发经历日记压缩</small></div>` +
          streams
            .map((s) => {
              const pct = Math.min(100, Number(s.pressure_percent || 0));
              return `<div class="item-box">
                <div style="flex:1;min-width:0">
                  <strong>${esc(s.chat_name)}</strong>
                  <div><small>未压 ${s.verbatim_count} 条 · ${s.used_tokens}/${s.budget_tokens} tok (${pct}%)</small></div>
                  <div class="metric-bar" style="max-width:220px"><i style="width:${pct}%"></i></div>
                </div>
                <button class="btn small tonal" data-compact-stream="${esc(s.stream_id)}">压缩日记</button>
              </div>`;
            })
            .join("") +
          `<div class="mem-sec"><strong>📔 经历压缩日记 (${diaries.length})</strong><small>点击在右侧阅读或编辑</small></div>` +
          (diaries.length
            ? diaries
                .map(
                  (d) => `<div class="item-box clickable" data-open-ref="${esc(d.file_ref)}">
                    <div style="flex:1;min-width:0">
                      <div><span class="badge green">${esc(d.stream_id)}</span> <strong>${esc(d.time_range_label)}</strong></div>
                      <div class="md-prose" style="font-size:12px;margin-top:4px">${renderInlineMarkdown((d.diary_text || "").slice(0, 140))}</div>
                    </div>
                    <button class="btn small danger" data-del-diary="${esc(d.diary_id)}">删</button>
                  </div>`,
                )
                .join("")
            : `<small>暂无压缩日记</small>`) +
          `<div class="mem-sec"><strong>🧵 话题线程水位线</strong><small>open ${tOpen.threads} 条 (${tOpen.pending} 待整编) · closed ${tClosed.threads} 条</small></div>` +
          (tItems.length
            ? tItems
                .map(
                  (x) => `<div class="item-box">
                    <div style="flex:1;min-width:0">
                      <div><span class="badge ${x.state === "open" ? "amber" : "green"}">${esc(x.state)}</span> <code>${esc(x.thread_id)}</code> ${x.pending_count ? `<span class="badge accent">${x.pending_count} 条待整编</span>` : ""}</div>
                      <small>${esc(x.stream_id)} · ${fmtDateTime(x.last_msg_ts)}${x.last_memory_id ? ` · 末事件 ${esc(x.last_memory_id)}` : ""}</small>
                      ${x.last_summary ? `<div><small>${esc(x.last_summary)}</small></div>` : ""}
                    </div>
                  </div>`,
                )
                .join("")
            : `<small>暂无线程水位记录</small>`);

        renderPersonFacts(null);
        renderMemStage("### 经历日记与线程水位\n- 点击左侧任意一条压缩日记，即可在此预览或编辑其 Markdown 原文。\n- `open` 线程正在累积对话，静默 480 秒或达到上限后自动整编进入事件池 V2。", false);

        box.querySelectorAll("[data-compact-stream]").forEach((btn) => {
          btn.onclick = async () => {
            const r = await api("/api/memory/compaction/run", { method: "POST", body: JSON.stringify({ stream_id: btn.dataset.compactStream, force: true }) });
            toast((r.result || {}).compacted ? "已生成经历日记" : `未生成 (${(r.result || {}).reason || "消息不足"})`);
            loadLeftData();
          };
        });
        box.querySelectorAll("[data-del-diary]").forEach((btn) => {
          btn.onclick = async (ev) => {
            ev.stopPropagation();
            await api(`/api/memory/compaction/diaries/${encodeURIComponent(btn.dataset.delDiary)}`, { method: "DELETE" });
            toast("已删除压缩日记");
            loadLeftData();
          };
        });
        box.querySelectorAll("[data-open-ref]").forEach((el) => {
          el.onclick = async (e) => {
            if (e.target.closest("button")) return;
            const ref = el.dataset.openRef;
            const res = await api(`/api/memory/file?ref=${encodeURIComponent(ref)}`);
            state.currentMemRef = ref;
            $("mem-cur-ref").textContent = ref;
            renderMemStage(res.content || "", true);
          };
        });
      }
    };

    $("mem-search-btn").onclick = loadLeftData;
    $("mem-q").onkeydown = (e) => {
      if (e.key === "Enter") loadLeftData();
    };
    $("mem-scope").onchange = loadLeftData;
    await loadLeftData();
  }

  bindGlobalMemoryActions();
  await loadTab();
}
