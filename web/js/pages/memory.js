import { esc, renderInlineMarkdown, renderMarkdown } from "../../md.js";
import { $, api, closeModal, fmtDateTime, showModal, toast, toggleSwitchHtml } from "../api.js";
import { state } from "../state.js";
import { renderGrowthAndSkills } from "./growth_skills.js?v=173";

const POOL_META = {
  knowledge: { label: "通用知识", badge: "accent" },
  episode: { label: "聊天经历", badge: "green" },
  stream_lore: { label: "群内黑话", badge: "gold" },
  self_note: { label: "自我笔记", badge: "green" },
  intention: { label: "待办想法", badge: "amber" },
  skip: { label: "已跳过", badge: "" },
};

const STATUS_META = {
  active: { label: "生效中", badge: "green" },
  superseded: { label: "已覆盖", badge: "amber" },
  archived: { label: "已归档", badge: "" },
};

const REL_LABELS = {
  owner: "主人",
  close_friend: "密友",
  friend: "朋友",
  acquaintance: "熟人",
  stranger: "路人",
  bot: "机器人",
};

const FACT_CAT_LABELS = {
  identity: "身份与关系",
  bot_meta: "对机器人的称呼",
  preference: "喜好与习惯",
  taboo: "雷区与禁忌",
  temporary_state: "近期动态",
  personality: "性格特点",
};

function stripFrontmatter(text) {
  const s = String(text || "");
  const m = /^---\r?\n[\s\S]*?\r?\n---\r?\n?/.exec(s);
  return m ? s.slice(m[0].length) : s;
}

function shortVisibility(v) {
  const s = String(v || "");
  if (!s) return "默认";
  if (s === "global") return "全局可见";
  if (s === "owner_only") return "仅主人";
  if (s.startsWith("stream:")) {
    const rest = s.slice(7);
    if (rest.startsWith("qq:group:")) return "本群可见";
    if (rest.startsWith("qq:private:")) return "仅该私聊";
    if (rest.startsWith("web:")) return "网页对话";
    return "本会话";
  }
  if (s.startsWith("private:")) return "仅私聊";
  return s;
}

export async function renderMemory(root, ctx) {
  if (state.memTab === "growth") {
    await renderGrowthAndSkills(root, ctx);
    return;
  }
  const cfg = await api("/api/config/app");
  state.appCfg = cfg;
  const memCfg = cfg.memory || {};
  const vectorStatus = await api("/api/memory/vector_status").catch(() => null);
  const vecProvider = String(memCfg.embedding_provider || "off");
  const vecText = !vectorStatus
    ? "向量索引：状态未知"
    : vecProvider === "off"
      ? "向量索引：已关闭（仅 FTS5）"
      : vectorStatus.loaded
        ? `向量索引：${vecProvider === "api" ? "API" : "本地"} · ${vectorStatus.cached_vectors ?? 0}/${vectorStatus.total_active ?? 0}`
        : "向量索引：未就绪（FTS5 降级中）";
  const vecBadge = vectorStatus?.loaded ? "green" : (vecProvider === "off" ? "" : "amber");
  const isUnified = memCfg.unified_memory_pool !== false && !memCfg.strict_group_privacy;

  root.innerHTML = `
    <details class="panel" style="margin-bottom:12px">
      <summary class="panel-header" style="cursor:pointer">
        <div class="row" style="gap:8px">
          <strong>记忆设置</strong>
          <span class="badge ${isUnified ? "green" : "amber"}">${isUnified ? "记忆模式：全通道统一（公开评论区除外）" : "记忆模式：按窗口严格隔离"}</span>
          <span class="badge ${vecBadge}">${esc(vecText)}</span>
          <span class="badge">背景记忆召回上限 ${memCfg.max_v2_recall ?? 5} 条</span>
          <small>点击展开调整</small>
        </div>
        <div class="row" onclick="event.stopPropagation()">
          <button class="btn xs" id="mem-decay-persons" type="button">清理过期人物印象</button>
          <button class="btn xs primary" id="mem-consolidate" type="button">立即整理记忆</button>
        </div>
      </summary>
      <div class="panel-body">
        <div class="row-between" style="flex-wrap:wrap;gap:12px">
          ${toggleSwitchHtml("mem-unified-pool", isUnified, "全通道统一记忆（QQ群/私聊/网页共享；B站公开评论区仅读公开内容）")}
          <div class="row" style="flex-wrap:wrap;gap:8px">
            <small>对话上下文上限</small><input id="mem-ctx-budget" type="number" style="width:92px" value="${memCfg.context_budget_tokens ?? 120000}" /><small>tok</small>
            <small>满</small><input id="mem-trig-pct" type="number" style="width:56px" value="${memCfg.compression_trigger_percent ?? 80}" /><small>% 触发压缩，压至</small>
            <input id="mem-targ-pct" type="number" style="width:56px" value="${memCfg.compression_target_percent ?? 50}" /><small>%</small>
            <small>至少留原话</small><input id="mem-min-msgs" type="number" style="width:60px" value="${memCfg.short_term_min_messages ?? 100}" /><small>条</small>
            <button class="btn small primary" id="mem-save-cfg">保存</button>
          </div>
        </div>
        <div class="row" style="flex-wrap:wrap;gap:12px;margin-top:10px">
          <small>自动整理节奏：话题静默 ${memCfg.thread_idle_close_sec ?? 480} 秒或满 ${memCfg.thread_max_pending ?? 16} 条自动归档 · 群聊满 ${memCfg.group_max_verbatim_messages ?? 120} 条压缩至 ${memCfg.group_keep_verbatim_messages ?? 64} 条</small>
        </div>
        <div class="row" style="flex-wrap:wrap;gap:8px;margin-top:10px;align-items:center">
          <strong>向量检索（可选）</strong>
          <select id="mem-embed-provider" title="Embedding 提供方">
            <option value="local" ${vecProvider === "local" ? "selected" : ""}>本地 fastembed（推荐）</option>
            <option value="api" ${vecProvider === "api" ? "selected" : ""}>OpenAI 兼容 Embedding API</option>
            <option value="off" ${vecProvider === "off" ? "selected" : ""}>关闭，仅 FTS5</option>
          </select>
          <input id="mem-embed-base" style="min-width:220px" placeholder="Embedding API Base URL（含 /v1）" value="${esc(memCfg.embedding_api_base_url || "")}" />
          <input id="mem-embed-model" style="width:170px" placeholder="API 模型名" value="${esc(memCfg.embedding_api_model || "")}" />
          <input id="mem-embed-key" type="password" style="width:180px" placeholder="API Key（留空保持原值）" autocomplete="off" />
        </div>
        <div class="row" style="margin-top:6px"><small>本地模型首次在后台按需下载到 user_data/data/models/fastembed，不阻塞聊天；未就绪时自动降级 FTS5。启用 Embedding API 会把记忆摘要、实体与关键词发送给所配置的服务商。修改提供方后需重启生效。</small></div>
      </div>
    </details>

    <div id="mem-workspace"></div>
  `;

  function bindGlobalMemoryActions() {
    $("mem-decay-persons").onclick = async () => {
      const r = await api("/api/persons/forget_decay", { method: "POST" });
      toast(`已清理 ${r.facts_forgotten || 0} 条过期或未证实的人物细节`);
      loadTab();
    };
    $("mem-consolidate").onclick = async () => {
      const r = await api("/api/brain/control", { method: "POST", body: JSON.stringify({ action: "consolidate_now" }) });
      toast(`整理完成：新增记忆 ${r.hot_added || 0} 条，清理人物细节 ${r.facts_forgotten || 0} 条`);
      loadTab();
    };
    $("mem-save-cfg").onclick = async () => {
      const next = structuredClone(state.appCfg);
      const unifiedOn = Boolean($("mem-unified-pool")?.checked);
      next.memory.unified_memory_pool = unifiedOn;
      next.memory.strict_group_privacy = !unifiedOn;
      next.memory.embedding_provider = $("mem-embed-provider")?.value || "off";
      next.memory.embedding_api_base_url = $("mem-embed-base")?.value.trim() || "";
      next.memory.embedding_api_model = $("mem-embed-model")?.value.trim() || "";
      const embedKey = $("mem-embed-key")?.value.trim() || "";
      if (embedKey) next.memory.embedding_api_key = embedKey;
      next.memory.context_budget_tokens = Math.max(2000, Number($("mem-ctx-budget").value) || 120000);
      next.memory.compression_trigger_percent = Math.max(15, Math.min(95, Number($("mem-trig-pct").value) || 80));
      next.memory.compression_target_percent = Math.max(10, Math.min(next.memory.compression_trigger_percent - 5, Number($("mem-targ-pct").value) || 50));
      next.memory.short_term_min_messages = Math.max(4, Number($("mem-min-msgs").value) || 100);
      const res = await api("/api/config/app", { method: "PUT", body: JSON.stringify(next) });
      if (res?.config) state.appCfg = res.config;
      toast("记忆设置已保存；向量提供方变更在重启后生效");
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

    // --- TAB: 入库记录 ---
    if (state.memTab === "routes") {
      const pool = state.memRoutePoolFilter || "";
      const res = await api(`/api/memory/routes?limit=120${pool ? `&pool=${encodeURIComponent(pool)}` : ""}`).catch(() => ({ items: [] }));
      if (seq !== state.memSeq) return;
      const items = res.items || [];

      ws.innerHTML = `
        <div class="panel">
          <div class="panel-header">
            <div>
              <h2>记忆入库记录 (${items.length})</h2>
              <small>查看机器人每次决定「记住」某件事时，把它归到了哪类记忆以及为什么</small>
            </div>
            <div class="filter-pills">
              ${[
                ["", "全部"],
                ["episode", "聊天经历"],
                ["knowledge", "通用知识"],
                ["self_note", "自我笔记"],
                ["intention", "待办想法"],
                ["skip", "已跳过"],
              ]
                .map(([k, lbl]) => `<button type="button" class="filter-pill ${pool === k ? "active" : ""}" data-rpool="${k}">${lbl}</button>`)
                .join("")}
            </div>
          </div>
          <div class="panel-body">
            <div class="list-stack" style="max-height:600px">
              ${
                items.length
                  ? items
                      .map((x) => {
                        const pm = POOL_META[x.pool] || { label: x.pool, badge: "" };
                        return `<div class="item-box">
                          <div style="flex:1;min-width:0">
                            <div class="row" style="gap:6px;margin-bottom:4px">
                              <span class="badge ${pm.badge}">${esc(pm.label)}</span>
                              <small>${fmtDateTime(x.created_at)} · ${esc(x.source_stream || "—")}</small>
                            </div>
                            <div style="font-size:13px">${esc(String(x.content || "").length > 360 ? String(x.content).slice(0, 359) + "…" : String(x.content || ""))}</div>
                            ${x.reason ? `<small style="display:block;margin-top:4px">理由：${esc(x.reason)}</small>` : ""}
                          </div>
                        </div>`;
                      })
                      .join("")
                  : `<div class="empty-state">暂无该分类的入库记录</div>`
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
                <option value="">全部范围</option>
                <option value="public_shared">公开群聊共享</option>
                <option value="private_confidential">仅限私聊可见</option>
              </select>
              <button class="btn small" id="mem-search-btn">搜索</button>
            </div>
          </div>
          <div class="panel-body"><div class="list-stack" id="mem-left-list">加载中...</div></div>
        </div>
        <div class="panel">
          <div class="panel-header">
            <div>
              <h2 id="mem-right-title">详情</h2>
              <small id="mem-cur-ref">点击左侧任意条目查看</small>
            </div>
            <div class="row" id="mem-pane-switch" hidden></div>
            <div class="row" id="mem-view-switcher">
              <button class="btn xs ${state.memViewMode === "preview" ? "primary" : ""}" data-mview="preview">阅读</button>
              <button class="btn xs ${state.memViewMode === "edit" ? "primary" : ""}" data-mview="edit">编辑原文</button>
              <button class="btn xs ${state.memViewMode === "split" ? "primary" : ""}" data-mview="split">分栏</button>
            </div>
          </div>
          <div class="panel-body">
            <div id="mem-person-facts" class="person-facts" hidden></div>
            <div id="mem-right-stage"></div>
            <div class="row" style="justify-content:flex-end;margin-top:10px"><button class="btn primary small" id="mem-save-file">保存修改</button></div>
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
        titleEl.textContent = factsOn ? "记住的细节" : titleEl.dataset.base;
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
      const rowHtml = (f) => {
        const conf = typeof f.confidence === "number" ? `${(f.confidence * 100).toFixed(0)}%` : "";
        const ttl = f.expires_at ? ` · 至 ${new Date(f.expires_at).toLocaleDateString("zh-CN")}` : "";
        const tentative = f.status !== "confirmed";
        const confirmBtn = tentative
          ? `<button class="pf-del" style="color:var(--green);border-color:rgba(52,211,153,.4);background:var(--green-soft)" data-confirm-fact="${esc(f.fact_id)}" title="确认这条细节无误并正式记住">确认</button>`
          : "";
        return `<li class="pf-li${tentative ? " tentative" : ""}">
          <span class="pf-body">
            <span class="pf-txt">
              ${tentative ? `<span class="badge amber" style="margin-right:6px">待确认</span>` : ""}
              ${esc(f.content)}
              <span class="pf-meta"> · ${esc(shortVisibility(f.visibility))}${conf ? ` · 把握 ${esc(conf)}` : ""}${esc(ttl)}</span>
            </span>
            <span class="row" style="gap:4px">${confirmBtn}<button class="pf-del" data-del-fact="${esc(f.fact_id)}" title="记错了或过时了，点此忘掉">遗忘</button></span>
          </span>
        </li>`;
      };
      const catBlock = (catKey, rowsHtml, count) =>
        `<h4 class="md-h3 pf-sec">${esc(FACT_CAT_LABELS[catKey] || catKey)} <small>(${count})</small></h4><ul class="md-ul pf-list">${rowsHtml}</ul>`;
      const groups = catOrder.filter((c) => byCat[c]).map((c) => catBlock(c, byCat[c].map(rowHtml).join(""), byCat[c].length)).join("");
      const persHtml = persFacts.length
        ? catBlock("personality", persFacts.map((f) => `<li class="pf-li"><span class="pf-txt">${esc(f.content)}</span></li>`).join(""), persFacts.length)
        : "";
      const forgottenHtml = forgotten.length
        ? `<details class="pf-forgotten"><summary>已遗忘的旧记录 (${forgotten.length})</summary><ul class="md-ul pf-list">${forgotten.map((f) => `<li class="pf-li"><span class="pf-txt">${esc(f.content)}</span></li>`).join("")}</ul></details>`
        : "";
      const active = facts.filter((f) => f.status === "confirmed").length;
      const tentative = facts.filter((f) => f.status === "tentative").length;
      return `<div class="person-facts-head">
          <div class="pf-head-left">
            <h3>${esc(p.display_name)}</h3>
            <small>已确认 ${active} 条${tentative ? ` · 待确认 ${tentative} 条（群聊听来的先放待确认，点「确认」正式记住）` : ""} · 记错了可直接点「遗忘」</small>
          </div>
        </div>
        <div class="person-facts-body"><div class="md-prose">${!groups && !persHtml ? '<p class="md-empty">暂时还没有记录关于 TA 的具体细节</p>' : ""}${groups}${persHtml}${forgottenHtml}</div></div>`;
    };

    const renderPersonFacts = (person, autoSelectFacts = false) => {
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
      const total = (person.facts_v2 || []).filter((f) => f.status !== "superseded").length + (person.personality_facts || []).length;
      if (paneBox) {
        if (!total) {
          paneBox.hidden = true;
          paneBox.innerHTML = "";
          state.memPane = "md";
        } else {
          if (autoSelectFacts) state.memPane = "facts";
          paneBox.hidden = false;
          paneBox.innerHTML = `<button class="btn xs" data-pane="facts">记住的细节 (${total})</button><button class="btn xs" data-pane="md">档案原文</button>`;
          paneBox.querySelectorAll("[data-pane]").forEach((b) => {
            b.onclick = () => {
              state.memPane = b.dataset.pane;
              applyMemPane();
            };
          });
        }
      }
      applyMemPane();
      box.querySelectorAll("[data-confirm-fact]").forEach((b) => {
        b.onclick = async (e) => {
          e.stopPropagation();
          await api(`/api/persons/facts/${encodeURIComponent(b.dataset.confirmFact)}/confirm`, { method: "POST" });
          toast("已确认记住这条细节");
          loadLeftData();
        };
      });
      box.querySelectorAll("[data-del-fact]").forEach((b) => {
        b.onclick = async (e) => {
          e.stopPropagation();
          await api(`/api/persons/facts/${encodeURIComponent(b.dataset.delFact)}`, { method: "DELETE" });
          toast("已遗忘这条细节");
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
      if (!state.currentMemRef || !state.memEditable) return toast("请先选择左侧可编辑的档案");
      await api("/api/memory/file", { method: "PUT", body: JSON.stringify({ ref: state.currentMemRef, content: state.memPreviewText }) });
      toast("已保存修改");
      renderMemStage(state.memPreviewText, true);
    };

    const loadLeftData = async () => {
      const subSeq = (state.memSeq = (state.memSeq || 0) + 1);
      const q = ($("mem-q") ? $("mem-q").value : "").trim();
      const scope = $("mem-scope") ? $("mem-scope").value : "";
      const box = $("mem-left-list");
      const titleEl = $("mem-right-title");
      if (titleEl) {
        titleEl.textContent = state.memTab === "units" ? "记忆内容" : state.memTab === "persons" ? "人物档案" : "日记原文";
        titleEl.dataset.base = titleEl.textContent;
      }

      if (state.memTab === "units") {
        const f = state.memFilters;
        const qs = new URLSearchParams({ q, category: f.category, status: f.status, visibility: scope, stream: f.stream, limit: "40", offset: String(f.offset || 0) });
        const data = await api(`/api/memory/units?${qs.toString()}`);
        if (subSeq !== state.memSeq) return;
        const items = data.items || [];
        const total = data.total || 0;
        const from = items.length ? (data.offset || 0) + 1 : 0;
        const to = (data.offset || 0) + items.length;
        const opts = (pairs, cur) => pairs.map(([v, lbl]) => `<option value="${esc(v)}" ${v === cur ? "selected" : ""}>${esc(lbl)}</option>`).join("");
        const streams = (data.streams || []).map((s) => [s.stream_id, `${s.stream_id} (${s.count})`]);

        box.innerHTML =
          `<div class="item-box" style="flex-wrap:wrap;gap:8px">
            <div class="row" style="gap:6px;flex-wrap:wrap;flex:1">
              <select data-mf="category">${opts([["", "全部类型"], ["episode", "聊天经历"], ["knowledge", "通用知识"], ["stream_lore", "群内黑话"]], f.category)}</select>
              <select data-mf="status">${opts([["", "全部状态"], ["active", "生效中"], ["superseded", "已覆盖"], ["archived", "已归档"]], f.status)}</select>
              <select data-mf="stream">${opts([["", "全部会话"], ...streams], f.stream)}</select>
              <button class="btn xs" data-mf-reset>重置</button>
            </div>
            <div class="row" style="gap:6px">
              <small>${from}-${to} / 共 ${total} 条</small>
              <button class="btn xs" data-mf-prev ${(data.offset || 0) <= 0 ? "disabled" : ""}>上一页</button>
              <button class="btn xs" data-mf-next ${to >= total ? "disabled" : ""}>下一页</button>
            </div>
          </div>` +
          (items.length
            ? items
                .map((m) => {
                  const pm = POOL_META[m.category] || { label: m.category, badge: "" };
                  const sm = STATUS_META[m.status] || { label: m.status, badge: "" };
                  const showStatus = m.status && m.status !== "active";
                  const cited = Number(m.cited_count || 0);
                  return `<div class="item-box clickable" data-unit-detail="${esc(m.memory_id)}">
                    <div style="flex:1;min-width:0">
                      <div style="margin-bottom:4px;line-height:1.45">
                        <span class="badge ${pm.badge}" style="margin-right:4px">${esc(pm.label)}</span>
                        ${showStatus ? `<span class="badge ${sm.badge}" style="margin-right:4px">${esc(sm.label)}</span>` : ""}
                        <strong>${esc(m.summary)}</strong>
                      </div>
                      <small>${fmtDateTime(m.event_ts)} · ${esc(m.stream_id)} · ${esc(shortVisibility(m.visibility))}${cited > 0 ? ` · 引用 ${cited} 次` : ""}</small>
                    </div>
                    <button class="btn xs danger" data-del-unit="${esc(m.memory_id)}" title="归档后机器人不再回忆这条内容">归档</button>
                  </div>`;
                })
                .join("")
            : `<div class="empty-state">没有匹配的记忆，试试放宽筛选条件</div>`);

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
          const pm = POOL_META[m.category] || { label: m.category };
          const sm = STATUS_META[m.status] || { label: m.status };
          $("mem-cur-ref").textContent = `${pm.label} · ${fmtDateTime(m.event_ts)}`;
          renderPersonFacts(null);
          const metaLines = [
            "---",
            "### 详细信息",
            `- **状态**：${sm.label}${m.superseded_by ? `（已被 \`${m.superseded_by}\` 替代）` : ""}`,
            `- **来源会话**：\`${m.stream_id}\` · **可见范围**：${shortVisibility(m.visibility)}`,
            `- **涉及对象**：${(m.entities || []).join("、") || "—"}`,
            `- **关键词**：${m.keywords_aliases || "—"}`,
            `- **被想起次数**：召回 ${Number(m.recall_count || 0)} 次 · 实际引用 ${Number(m.cited_count || 0)} 次 · 记忆强度 ${Number(m.strength ?? 1).toFixed(2)}`,
            `- **编号**：\`${m.memory_id}\``,
          ];
          const baseMd = `## 记忆摘要\n\n${m.summary || "（无摘要）"}\n\n${metaLines.join("\n")}`;
          renderMemStage(baseMd, false);
          if (m.raw_ref) {
            try {
              const res = await api(`/api/memory/file?ref=${encodeURIComponent(m.raw_ref)}`);
              if (unitSeq !== state.memUnitSeq || state.memTab !== "units") return;
              const body = stripFrontmatter(res.content || "").trim();
              if (body) {
                renderMemStage(`## 记忆摘要\n\n${m.summary || ""}\n\n## 原文记录\n\n${body}\n\n${metaLines.join("\n")}`, false);
              }
            } catch {
              // 关联文件不存在时保留摘要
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
            if (!confirm("归档这条记忆？归档后机器人聊天时不会再想起它。")) return;
            await api(`/api/memory/units/${encodeURIComponent(b.dataset.delUnit)}`, { method: "DELETE" });
            toast("已归档该条记忆");
            loadLeftData();
          };
        });
        if (items.length) {
          openUnit(items[0]);
          const firstEl = box.querySelector("[data-unit-detail]");
          if (firstEl) firstEl.classList.add("selected");
        } else {
          renderMemStage("暂无匹配的记忆。可以放宽左侧筛选条件，或点击右上角「立即整理记忆」。", false);
        }
      } else if (state.memTab === "persons") {
        const ps = await api("/api/persons");
        if (subSeq !== state.memSeq) return;
        const allItems = ps.items || [];
        const kw = q.toLowerCase();
        const items = kw
          ? allItems.filter((p) => {
              const cardText = (p.group_card_entries || []).map((c) => `${c.group_name} ${c.card}`).join(" ");
              const rawCards = Object.values(p.group_cards || {}).join(" ");
              return `${p.display_name} ${p.relationship} ${p.short_gist || ""} ${cardText} ${rawCards}`.toLowerCase().includes(kw);
            })
          : allItems;
        state.personsCache = {};
        allItems.forEach((p) => (state.personsCache[p.person_id] = p));

        const createBar = `<div class="item-box" style="justify-content:space-between;align-items:center">
          <small>共 ${items.length} 位人物 · 点击卡片可查看或编辑档案原文</small>
          <button class="btn xs primary" id="btn-new-person">+ 新建人物</button>
        </div>`;

        box.innerHTML =
          createBar +
          (items.length
            ? items
                .map((p) => {
                  const activeFacts = (p.facts_v2 || []).filter((f) => f.status !== "superseded");
                  const pendingFacts = activeFacts.filter((f) => f.status === "tentative").length;
                  const relText = REL_LABELS[p.relationship] || p.relationship || "熟人";
                  const cardEntries = p.group_card_entries || [];
                  const distinctCards = [...new Set(cardEntries.map((c) => c.card).filter((c) => c && c !== p.display_name))];
                  const cardsLine = distinctCards.length
                    ? `<div style="margin-top:3px"><small>各群名片：${esc(distinctCards.slice(0, 4).join(" / "))}</small></div>`
                    : "";
                  return `<div class="item-box clickable ${state.currentPersonId === p.person_id ? "selected" : ""}" data-open-ref="${esc(p.profile_ref)}" data-person-id="${esc(p.person_id)}">
                    <div style="flex:1;min-width:0">
                      <div><strong>${esc(p.display_name)}</strong> <span class="badge" style="margin-left:4px">${esc(relText)}</span></div>
                      ${cardsLine}
                      <div style="margin-top:3px"><small>${esc(p.short_gist || "暂无总体印象")}</small></div>
                      <div class="row" style="gap:5px;margin-top:5px">
                        <small>已记 ${activeFacts.length} 条细节</small>
                        ${pendingFacts ? `<span class="badge amber">待确认 ${pendingFacts}</span>` : ""}
                      </div>
                    </div>
                    <button class="btn xs" data-edit-person="${esc(p.person_id)}">编辑</button>
                  </div>`;
                })
                .join("")
            : `<div class="empty-state">还没有认识的人</div>`);

        const newBtn = $("btn-new-person");
        if (newBtn) {
          newBtn.onclick = () => {
            showModal(`<div class="panel-header"><h2>新建人物卡片</h2><button class="btn small" id="pn-close">关闭</button></div>
              <div class="panel-body">
                <div class="form-grid">
                  <label class="field"><span>称呼 *</span><input id="pn-name" placeholder="例如：群友昵称或备注名" /></label>
                  <label class="field"><span>关系</span><select id="pn-rel">${["stranger", "acquaintance", "friend", "close_friend", "bot"].map((r) => `<option value="${r}">${REL_LABELS[r] || r}</option>`).join("")}</select></label>
                  <label class="field"><span>平台（可选）</span><select id="pn-plat">
                    <option value="manual">暂不绑定平台</option>
                    <option value="qq">QQ</option>
                    <option value="bilibili">B站</option>
                    <option value="weixin">微信</option>
                  </select></label>
                  <label class="field"><span>平台账号 / UID（可选）</span><input id="pn-uid" placeholder="留空可稍后在编辑里绑定" /></label>
                  <label class="field" style="grid-column:1/-1"><span>一句话印象（可选）</span><input id="pn-gist" placeholder="例如：爱看电影、说话很直接" /></label>
                  <label class="field" style="grid-column:1/-1"><span>初始备注正文（可选，支持 Markdown）</span><textarea id="pn-notes" rows="4" placeholder="可先写一些背景、称呼习惯或注意事项..."></textarea></label>
                </div>
                <div class="row" style="justify-content:flex-end;margin-top:12px"><button class="btn primary" id="pn-submit">创建卡片</button></div>
              </div>`);
            $("pn-close").onclick = closeModal;
            $("pn-submit").onclick = async () => {
              const display_name = $("pn-name").value.trim();
              if (!display_name) {
                toast("请填写人物称呼", true);
                return;
              }
              try {
                const res = await api("/api/persons", {
                  method: "POST",
                  body: JSON.stringify({
                    display_name,
                    relationship: $("pn-rel").value,
                    platform: $("pn-plat").value,
                    platform_uid: $("pn-uid").value.trim(),
                    short_gist: $("pn-gist").value.trim(),
                    notes: $("pn-notes").value.trim(),
                  }),
                });
                const created = res?.person;
                if (created?.person_id) {
                  state.currentPersonId = created.person_id;
                  state.currentMemRef = created.profile_ref || "";
                }
                toast("已新建人物卡片");
                closeModal();
                await loadLeftData();
              } catch (err) {
                toast(`创建失败: ${err.message}`, true);
              }
            };
          };
        }

        renderPersonFacts(state.currentPersonId ? state.personsCache[state.currentPersonId] || null : null);
        if (!state.currentPersonId) {
          renderMemStage("点击左侧任意一位群友或好友，即可查看机器人记住了 TA 的哪些细节，记错了可直接点「遗忘」。", false);
        }

        box.querySelectorAll("[data-open-ref]").forEach((el) => {
          el.onclick = async (e) => {
            if (e.target.closest("button")) return;
            box.querySelectorAll("[data-open-ref]").forEach((x) => x.classList.remove("selected"));
            el.classList.add("selected");
            const ref = el.dataset.openRef;
            const pid = el.dataset.personId || "";
            const pObj = pid ? state.personsCache[pid] || null : null;
            const pSeq = (state.memPersonSeq = (state.memPersonSeq || 0) + 1);
            const res = await api(`/api/memory/file?ref=${encodeURIComponent(ref)}`);
            if (pSeq !== state.memPersonSeq) return;
            state.currentMemRef = ref;
            $("mem-cur-ref").textContent = pObj ? `${pObj.display_name} · ${REL_LABELS[pObj.relationship] || pObj.relationship || ""}` : ref;
            renderMemStage(res.content || "", true);
            state.currentPersonId = pid;
            renderPersonFacts(pObj, true);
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
            const groupCardsHtml = (p.group_card_entries || [])
              .map((c) => `<span class="badge">${esc(c.group_name)}：${esc(c.card)}</span>`)
              .join(" ");
            showModal(`<div class="panel-header"><h2>编辑 · ${esc(p.display_name)}</h2><button class="btn small" id="pe-close">关闭</button></div>
              <div class="panel-body">
                <div class="form-grid">
                  <label class="field"><span>称呼</span><input id="pe-name" value="${esc(p.display_name)}" /></label>
                  <label class="field"><span>关系</span><select id="pe-rel">${["owner", "close_friend", "friend", "acquaintance", "stranger", "bot"].map((r) => `<option value="${r}" ${p.relationship === r ? "selected" : ""}>${REL_LABELS[r] || r}</option>`).join("")}</select></label>
                  <label class="field" style="grid-column:1/-1"><span>一句话印象</span><input id="pe-gist" value="${esc(p.short_gist || "")}" /></label>
                </div>
                ${groupCardsHtml ? `<div style="margin-top:10px"><small style="display:block;margin-bottom:4px">各群名片（自动按群隔离同步）：</small><div class="row" style="gap:6px;flex-wrap:wrap">${groupCardsHtml}</div></div>` : ""}
                <div class="row" style="justify-content:flex-end;margin-top:12px"><button class="btn primary" id="pe-save">保存</button></div>

                <hr style="border:none;border-top:1px solid var(--line);margin:14px 0" />
                <div style="margin-bottom:8px"><strong>绑定跨平台账号</strong><small style="display:block">把同一个人的 QQ 和 B 站号绑到一起，机器人换平台也认得 TA</small></div>
                <div class="row" style="gap:6px;flex-wrap:wrap;margin-bottom:10px" id="pe-idents-list">${identsHtml || "<small>暂无绑定账号</small>"}</div>
                <div class="row" style="gap:6px;flex-wrap:wrap">
                  <select id="pe-link-plat" style="width:110px">
                    <option value="bilibili">B站</option>
                    <option value="qq">QQ</option>
                    <option value="weixin">微信</option>
                  </select>
                  <input id="pe-link-uid" placeholder="该平台的账号 / UID" style="flex:1;min-width:140px" />
                  <input id="pe-link-nick" placeholder="昵称（可选）" style="width:140px" />
                  <button class="btn small tonal" id="pe-link-btn">绑定</button>
                </div>

                ${
                  others.length
                    ? `<div style="margin-top:12px;padding-top:10px;border-top:1px dashed var(--line)">
                        <small>如果同一个人被建成了两份档案，可以把重复的那份合并进来：</small>
                        <div class="row" style="gap:6px;margin-top:6px">
                          <select id="pe-merge-src" style="flex:1">
                            <option value="">选择要合并进来的重复人物...</option>
                            ${others.map((o) => `<option value="${esc(o.person_id)}">${esc(o.display_name)} (${esc(o.platform)} · ${esc(o.uid_masked)})</option>`).join("")}
                          </select>
                          <button class="btn small danger" id="pe-merge-btn">合并档案</button>
                        </div>
                      </div>`
                    : ""
                }
                ${
                  p.relationship !== "owner"
                    ? `<div style="margin-top:14px;padding-top:10px;border-top:1px dashed var(--line);display:flex;justify-content:space-between;align-items:center">
                        <small>删除该人物卡片及槽位事实（历史聊天原话保留）</small>
                        <button class="btn small danger" id="pe-del-btn">删除档案</button>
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
                toast("请填写目标平台的账号/UID", true);
                return;
              }
              try {
                await api(`/api/persons/${encodeURIComponent(p.person_id)}/identities/link`, {
                  method: "POST",
                  body: JSON.stringify({ platform: plat, platform_uid: uid, nickname: nick }),
                });
                toast("已绑定跨平台账号");
                closeModal();
                loadLeftData();
              } catch (err) {
                toast(`绑定失败: ${err.message}`, true);
              }
            };
            if ($("pe-del-btn")) {
              $("pe-del-btn").onclick = async () => {
                if (!confirm(`确认删除人物档案「${p.display_name}」？档案原文与绑定身份将被移除（历史聊天原话保留）。`)) return;
                try {
                  await api(`/api/persons/${encodeURIComponent(p.person_id)}`, { method: "DELETE" });
                  if (state.currentPersonId === p.person_id) {
                    state.currentPersonId = "";
                    state.currentMemRef = "";
                  }
                  toast("人物档案已删除");
                  closeModal();
                  loadLeftData();
                } catch (err) {
                  toast(`删除失败: ${err.message}`, true);
                }
              };
            }
            if ($("pe-merge-btn")) {
              $("pe-merge-btn").onclick = async () => {
                const srcId = $("pe-merge-src").value;
                if (!srcId) return;
                if (!confirm("确认将重复人物的记录合并到当前人物？合并后不可撤销。")) return;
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
        // 长对话摘要 & 整理中的话题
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
          `<div class="mem-sec"><strong>各会话上下文占用</strong> <small>快满时会自动压缩成阶段日记</small></div>` +
          streams
            .map((s) => {
              const pct = Math.min(100, Number(s.pressure_percent || 0));
              return `<div class="item-box">
                <div style="flex:1;min-width:0">
                  <strong>${esc(s.chat_name)}</strong>
                  <div><small>待压缩 ${s.verbatim_count} 条 · 已用 ${pct}%</small></div>
                  <div class="metric-bar" style="max-width:220px"><i style="width:${pct}%"></i></div>
                </div>
                <button class="btn xs" data-compact-stream="${esc(s.stream_id)}">立即压缩</button>
              </div>`;
            })
            .join("") +
          `<div class="mem-sec" style="margin-top:14px"><strong>历史阶段日记 (${diaries.length})</strong> <small>点左侧可在右侧查看或修改</small></div>` +
          (diaries.length
            ? diaries
                .map(
                  (d) => `<div class="item-box clickable" data-open-ref="${esc(d.file_ref)}">
                    <div style="flex:1;min-width:0">
                      <div><strong>${esc(d.time_range_label)}</strong> <small style="margin-left:6px">${esc(d.stream_id)}</small></div>
                      <div class="md-prose" style="font-size:12px;margin-top:4px;color:var(--ink-soft)">${renderInlineMarkdown((d.diary_text || "").slice(0, 120))}</div>
                    </div>
                    <button class="btn xs danger" data-del-diary="${esc(d.diary_id)}">删</button>
                  </div>`,
                )
                .join("")
            : `<small>暂无阶段日记</small>`) +
          `<div class="mem-sec" style="margin-top:14px"><strong>话题归档进度</strong> <small>进行中 ${tOpen.threads} 个（待整理 ${tOpen.pending} 条） · 已完成 ${tClosed.threads} 个</small></div>` +
          (tItems.length
            ? tItems
                .map(
                  (x) => `<div class="item-box">
                    <div style="flex:1;min-width:0">
                      <div>
                        <span class="badge ${x.state === "open" ? "amber" : "green"}">${x.state === "open" ? "进行中" : "已归档"}</span>
                        ${x.pending_count ? `<span class="badge accent">${x.pending_count} 条待整理</span>` : ""}
                        <small style="margin-left:6px">${esc(x.stream_id)} · ${fmtDateTime(x.last_msg_ts)}</small>
                      </div>
                      ${x.last_summary ? `<div style="margin-top:4px"><small>${esc(x.last_summary)}</small></div>` : ""}
                    </div>
                  </div>`,
                )
                .join("")
            : `<small>暂无话题记录</small>`);

        renderPersonFacts(null);
        renderMemStage("点击左侧的「历史阶段日记」，即可在这里阅读或修改摘要原文。", false);

        box.querySelectorAll("[data-compact-stream]").forEach((btn) => {
          btn.onclick = async () => {
            const r = await api("/api/memory/compaction/run", { method: "POST", body: JSON.stringify({ stream_id: btn.dataset.compactStream, force: true }) });
            toast((r.result || {}).compacted ? "已生成阶段日记" : `未生成 (${(r.result || {}).reason || "消息条数还不够"})`);
            loadLeftData();
          };
        });
        box.querySelectorAll("[data-del-diary]").forEach((btn) => {
          btn.onclick = async (ev) => {
            ev.stopPropagation();
            await api(`/api/memory/compaction/diaries/${encodeURIComponent(btn.dataset.delDiary)}`, { method: "DELETE" });
            toast("已删除阶段日记");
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