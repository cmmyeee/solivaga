import { esc, renderInlineMarkdown } from "../../md.js";
import { $, api, cfgGet, cfgSet, closeModal, fmtDateTime, showModal, toast, toggleSwitchHtml } from "../api.js";
import { getBotName } from "../branding.js";
import { EFFORT_LABELS, KNOB_GROUPS, MODEL_TEMPLATES, ROLE_META, state } from "../state.js";
import { renderPrompts } from "./prompts.js?v=164";

export async function renderBrain(root, ctx) {
  if (state.brainTab === "prompts") {
    await renderPrompts(root, ctx, { embeddedMode: "studio" });
    return;
  }
  const [m, cfg, usage, autoRes] = await Promise.all([
    api("/api/config/models"),
    api("/api/config/app"),
    api("/api/usage"),
    api("/api/autonomy/state"),
  ]);
  state.modelsCfg = m;
  state.appCfg = cfg;
  state.usage = usage;

  const providers = m.providers || [];
  const roles = m.roles || {};
  const hf = cfg.heartflow || {};
  const autoCfg = (autoRes && autoRes.config) || cfg.autonomy || {};
  const intentions = (autoRes && autoRes.intentions) || [];
  const botName = getBotName();

  root.innerHTML = `<div id="brain-body"></div>`;

  const body = $("brain-body");

  if (state.brainTab === "routing") {
    const optionsFor = (selected, emptyLabel = "未绑定 / 留空") =>
      `<option value="">${esc(emptyLabel)}</option>` +
      providers.map((p) => `<option value="${esc(p.id)}" ${p.id === selected ? "selected" : ""}>${esc(p.name || p.id)} (${esc(p.model)})</option>`).join("");

    const usageRows = (usage.items || [])
      .filter((u) => String(u.role || "") !== "sensor")
      .map((u) => {
        const pt = Number(u.prompt_tokens || 0);
        const cached = Number(u.cached_tokens || 0);
        const pct = pt > 0 ? Math.round((cached / pt) * 100) : 0;
        return `<div class="item-box">
          <div>
            <strong>${esc(u.role)}</strong> · <small>${esc(u.model_name)}</small>
            <div><small>${u.calls}次 · Prompt ${pt.toLocaleString()} (缓存占比 <b>${pct}%</b>，服务商上报) · 生成 ${Number(u.completion_tokens || 0).toLocaleString()}</small></div>
          </div>
          <span class="badge ${pct >= 60 ? "green" : "accent"}">~${u.avg_latency_ms}ms</span>
        </div>`;
      })
      .join("");

    const memCfg = cfg.memory || {};
    const visCfg = (cfg.plugins || {}).vision || {};
    const effortOptions = (cur, defaultLabel, recVal = "") =>
      [
        ["", defaultLabel],
        ["none", "关闭 (none)"],
        ["low", "低 (low)"],
        ["high", recVal === "high" ? "高 (high · 推荐)" : "高 (high)"],
        ["max", "最大 (max)"],
      ]
        .map(([v, lbl]) => `<option value="${v}" ${cur === v ? "selected" : ""}>${lbl}</option>`)
        .join("");

    body.innerHTML = `
      <div class="grid-2">
        <div class="panel">
          <div class="panel-header">
            <h2>模型分工</h2>
            <button class="btn small primary" id="btn-save-roles">保存</button>
          </div>
          <div class="panel-body">
            ${ROLE_META.map(
              ([key, title, desc]) => `<div class="setting-row">
                <div style="flex:1">
                  <strong>${esc(title)}</strong>
                  <div><small>${esc(desc)}</small></div>
                </div>
                <div class="row">
                  <select id="role-${key}" style="min-width:185px">${optionsFor(roles[key] || "", "未绑定 / 留空")}</select>
                  <button class="btn small" data-test-role="${key}">测试</button>
                </div>
              </div>`,
            ).join("")}
            <div id="role-test-msg" class="muted" style="margin-top:10px"></div>
            <h3 style="margin:18px 0 8px">近 24 小时用量与缓存占比（服务商上报）</h3>
            <div class="list-stack" style="max-height:220px">${usageRows || `<div class="empty-state" style="padding:16px">暂无调用记录</div>`}</div>
          </div>
        </div>

        <div class="panel">
          <div class="panel-header">
            <h2>回复节奏与防打断</h2>
            <button class="btn small primary" id="btn-save-hf">保存</button>
          </div>
          <div class="panel-body">
            <div class="setting-row">
              <div><strong>叫名字立即关注 (${esc(botName)})</strong><div><small>群里提到名字即使没点 @ 也进快速防抖队列</small></div></div>
              ${toggleSwitchHtml("hf-wake-name", hf.wake_on_name !== false)}
            </div>
            <div class="form-grid" style="margin-top:12px">
              <label class="field"><span>私聊防抖等待 (ms)</span><input id="hf-private-debounce" type="number" value="${hf.private_debounce_ms ?? 1000}" /></label>
              <label class="field"><span>群聊 @ 防抖窗 (ms)</span><input id="hf-debounce" type="number" value="${hf.fast_debounce_ms ?? 2000}" /></label>
              <label class="field"><span>刚说完专注跟聊窗 (秒)</span><input id="hf-followup" type="number" value="${hf.focus_followup_sec ?? 40}" /></label>
              <label class="field"><span>追问回复冷却 (秒)</span><input id="hf-followup-gap" type="number" min="0" step="1" value="${hf.followup_min_gap_sec ?? 15}" title="普通 followup 的最小间隔：接话回复后多少秒内不再次接话；期间有人接话会顺延到冷却结束再处理，不丢弃；@ 和叫名字不受限" /></label>
              <label class="field"><span>Planner 工具循环上限（普通群聊封顶 5 步）</span><input id="hf-max-steps" type="number" value="${hf.max_planner_tool_steps ?? 4}" /></label>
            </div>
          </div>
        </div>
      </div>

      <section class="panel" style="margin-top:14px">
        <div class="panel-header">
          <div>
            <h2>各场景思考强度</h2>
            <small>设置主脑对话、记忆整编、视觉、自主探索与睡眠整合的思考强度；日记压缩固定低档，人格/自我认知审校固定关闭、成长提案审校跟随模型默认，留空则跟随模型默认。</small>
          </div>
          <button class="btn small primary" id="btn-save-efforts">保存</button>
        </div>
        <div class="panel-body">
          <div class="form-grid">
            <label class="field"><span>主脑对话 (planner)</span>
              <select id="eff-planner">${effortOptions(String(hf.planner_reasoning_effort || ""), "跟随主脑模型默认（推荐）")}</select>
            </label>
            <label class="field"><span>后台记忆整编 (consolidator)</span>
              <select id="eff-consolidator">${effortOptions(String(memCfg.consolidator_reasoning_effort ?? "high"), "跟随整编模型默认", "high")}</select>
            </label>
            <label class="field"><span>视觉看图理解 (vision)</span>
              <select id="eff-vision">${effortOptions(String(visCfg.reasoning_effort ?? "high"), "跟随视觉模型默认", "high")}</select>
            </label>
            <label class="field"><span>自主探索 / 反刍 (explore)</span>
              <select id="eff-explore">${effortOptions(String(autoCfg.explore_reasoning_effort || ""), "跟随主脑模型默认（推荐）")}</select>
            </label>
            <label class="field"><span>睡眠期 SELF.md 整合 (sleep)</span>
              <select id="eff-sleep">${effortOptions(String(autoCfg.sleep_reasoning_effort ?? "high"), "跟随模型默认", "high")}</select>
            </label>
            <div class="setting-row" style="align-self:end;margin:0;padding:6px 0">
              <div><strong>工具返回直塞原图</strong><div><small>vision_read 等工具直接附带原图给主脑直看</small></div></div>
              ${toggleSwitchHtml("eff-vis-mm", visCfg.multimodal_tool_output !== false)}
            </div>
          </div>
        </div>
      </section>
    `;

    $("btn-save-roles").onclick = async () => {
      const nextRoles = {};
      ROLE_META.forEach(([k]) => (nextRoles[k] = $(`role-${k}`).value));
      await api("/api/config/models", { method: "PUT", body: JSON.stringify({ providers, roles: nextRoles }) });
      toast("脑区绑定已保存");
      renderBrain(root, ctx);
    };
    body.querySelectorAll("[data-test-role]").forEach((btn) => {
      btn.onclick = async () => {
        const r = btn.dataset.testRole;
        $("role-test-msg").textContent = `正在测试 ${r}...`;
        const res = await api("/api/config/models/test", { method: "POST", body: JSON.stringify({ role: r }) });
        $("role-test-msg").textContent = res.ok ? `[${r}] 成功 (${res.latency_ms}ms): ${res.reply}` : `[${r}] 失败: ${res.error}`;
      };
    });
    $("btn-save-hf").onclick = async () => {
      const next = structuredClone(state.appCfg);
      const _num = (id, fb) => {
        const raw = ($(id)?.value ?? "").trim();
        const n = Number(raw);
        return raw !== "" && Number.isFinite(n) ? n : fb;
      };
      next.heartflow.wake_on_name = $("hf-wake-name").checked;
      next.heartflow.private_debounce_ms = Math.max(200, _num("hf-private-debounce", 1000));
      next.heartflow.fast_debounce_ms = _num("hf-debounce", 2000);
      next.heartflow.focus_followup_sec = Math.max(0, _num("hf-followup", 0));
      next.heartflow.followup_min_gap_sec = Math.max(0, Math.round(_num("hf-followup-gap", 15)));
      next.heartflow.max_planner_tool_steps = _num("hf-max-steps", 4);
      const res = await api("/api/config/app", { method: "PUT", body: JSON.stringify(next) });
      if (res?.config) state.appCfg = res.config;
      toast("心流参数已保存");
    };
    $("btn-save-efforts").onclick = async () => {
      const next = structuredClone(state.appCfg);
      if (!next.heartflow) next.heartflow = {};
      if (!next.memory) next.memory = {};
      if (!next.autonomy) next.autonomy = {};
      if (!next.plugins) next.plugins = {};
      if (!next.plugins.vision) next.plugins.vision = {};
      next.heartflow.planner_reasoning_effort = String($("eff-planner")?.value ?? "").trim();
      next.memory.consolidator_reasoning_effort = String($("eff-consolidator")?.value ?? "high").trim();
      next.plugins.vision.reasoning_effort = String($("eff-vision")?.value ?? "high").trim();
      next.plugins.vision.multimodal_tool_output = Boolean($("eff-vis-mm")?.checked);
      next.autonomy.explore_reasoning_effort = String($("eff-explore")?.value ?? "").trim();
      next.autonomy.sleep_reasoning_effort = String($("eff-sleep")?.value ?? "high").trim();
      const res = await api("/api/config/app", { method: "PUT", body: JSON.stringify(next) });
      if (res?.config) state.appCfg = res.config;
      toast("各场景思考强度已保存");
    };
  } else if (state.brainTab === "models") {
    body.innerHTML = `
      <div class="row-between" style="margin-bottom:12px">
        <h3>从模板快速新增</h3>
        <button class="btn primary small" id="btn-add-custom-model">+ 添加自定义模型</button>
      </div>
      <div class="tpl-grid">
        ${MODEL_TEMPLATES.map((t) => `<button class="tpl-card" data-tpl="${esc(t.id)}"><strong>${esc(t.label)}</strong><div><small>${esc(t.model || "自定义")}</small></div></button>`).join("")}
      </div>
      <h3 style="margin-bottom:10px">已配置服务商 (${providers.length})</h3>
      <div class="grid-3">
        ${
          providers.length
            ? providers
                .map(
                  (p) => `<div class="model-card">
                    <div class="row-between">
                      <div><strong>${esc(p.name || p.id)}</strong><div><code>${esc(p.id)}</code></div></div>
                      <span class="badge ${p.has_api_key ? "green" : "amber"}">${p.has_api_key ? "Key 已填" : "缺 Key"}</span>
                    </div>
                    <div><small>Model: ${esc(p.model)}</small></div>
                    <div><small style="word-break:break-all">URL: ${esc(p.base_url)}</small></div>
                    <div class="row">
                      ${p.reasoning_compatibility ? `<span class="badge accent">思考回传</span>` : ""}
                      ${(p.capabilities || {}).reasoning_effort_mode && p.capabilities.reasoning_effort_mode !== "auto" ? `<span class="badge">方言:${esc(p.capabilities.reasoning_effort_mode)}</span>` : ""}
                      ${(p.capabilities || {}).supports_vision === false ? `<span class="badge">纯文本</span>` : ""}
                      ${(p.parameters || {}).reasoning_effort ? `<span class="badge green">思考:${esc(EFFORT_LABELS[p.parameters.reasoning_effort] || p.parameters.reasoning_effort)}</span>` : ""}
                      ${(p.parameters || {}).top_p != null ? `<span class="badge">top_p:${esc(p.parameters.top_p)}</span>` : ""}
                      <span class="badge">${p.timeout_seconds}s</span>
                    </div>
                    <div class="row" style="margin-top:4px">
                      <button class="btn small tonal" data-edit-model="${esc(p.id)}">编辑</button>
                      <button class="btn small danger" data-del-model="${esc(p.id)}">删除</button>
                    </div>
                  </div>`,
                )
                .join("")
            : `<div class="empty-state" style="grid-column:1/-1">尚未配置模型服务商，点击上方模板快速添加。</div>`
        }
      </div>
    `;

    function openModelModal(existing, tpl = null) {
      const isNew = !existing;
      const item = existing || {
        id: `${tpl?.id || "custom"}-${Math.random().toString(36).slice(2, 6)}`,
        name: tpl?.label || "新模型",
        base_url: tpl?.base_url || "",
        api_key: "",
        model: tpl?.model || "",
        timeout_seconds: 45,
        proxy_url: "",
        reasoning_compatibility: tpl?.reasoning
          ? { response_field: "reasoning_content", request_field: "reasoning_content", fill_missing: true }
          : null,
        capabilities: { reasoning_effort_mode: "auto", max_tokens_field: "auto", sampling_params_mode: "auto", supports_vision: null, ...(tpl?.capabilities || {}) },
        parameters: { temperature: tpl?.temp ?? 0.7 },
      };
      const caps = item.capabilities || {};
      const visMode = caps.supports_vision === true ? "true" : caps.supports_vision === false ? "false" : "auto";
      showModal(`<div class="panel-header">
          <h2>${isNew ? "添加模型" : `编辑 · ${esc(item.name || item.id)}`}</h2>
          <button class="btn small" id="m-close">关闭</button>
        </div>
        <div class="panel-body">
          <div class="form-grid">
            <label class="field"><span>配置 ID</span><input id="m-id" value="${esc(item.id)}" ${isNew ? "" : "readonly"} /></label>
            <label class="field"><span>显示名称</span><input id="m-name" value="${esc(item.name)}" /></label>
            <label class="field" style="grid-column:1/-1"><span>Base URL (含 /v1)</span><input id="m-url" value="${esc(item.base_url)}" /></label>
            <label class="field" style="grid-column:1/-1"><span>API Key (保留 *** 不改)</span><input id="m-key" type="password" value="${esc(item.api_key || "")}" /></label>
            <div class="field" style="grid-column:1/-1">
              <span>Model 名称</span>
              <div class="row">
                <input id="m-model" style="flex:1" value="${esc(item.model)}" />
                <button class="btn small tonal" type="button" id="m-fetch-btn">🔍 拉取模型</button>
              </div>
              <div id="m-fetched-box" style="margin-top:6px"></div>
            </div>
            <label class="field"><span>Temperature（采样温度，可选）</span><input id="m-temp" type="number" step="0.1" placeholder="留空默认" value="${esc((item.parameters || {}).temperature ?? "")}" /></label>
            <label class="field"><span>Top-P（核采样，可选）</span><input id="m-top-p" type="number" step="0.01" min="0.05" max="1" placeholder="留空默认" value="${esc((item.parameters || {}).top_p ?? "")}" /></label>
            <label class="field"><span>默认思考强度 (reasoning_effort)</span>
              <select id="m-effort">
                <option value="">默认（不传 / 跟随服务端）</option>
                ${Object.entries(EFFORT_LABELS)
                  .map(([v, l]) => `<option value="${v}" ${(item.parameters || {}).reasoning_effort === v ? "selected" : ""}>${l}</option>`)
                  .join("")}
              </select>
            </label>
            <label class="field"><span>超时 (秒)</span><input id="m-timeout" type="number" value="${esc(item.timeout_seconds || 45)}" /></label>
            <label class="field"><span>思考参数方言</span>
              <select id="m-cap-effort">
                <option value="auto" ${(caps.reasoning_effort_mode || "auto") === "auto" ? "selected" : ""}>自动识别（推荐）</option>
                <option value="omit" ${caps.reasoning_effort_mode === "omit" ? "selected" : ""}>不传 reasoning_effort</option>
                <option value="openai" ${caps.reasoning_effort_mode === "openai" ? "selected" : ""}>OpenAI / Gemini 档位 (low/medium/high)</option>
                <option value="qwen" ${caps.reasoning_effort_mode === "qwen" ? "selected" : ""}>Qwen (enable_thinking)</option>
                <option value="raw" ${caps.reasoning_effort_mode === "raw" ? "selected" : ""}>原样透传 (none/low/high/max)</option>
              </select>
            </label>
            <label class="field"><span>多模态视觉能力</span>
              <select id="m-cap-vision">
                <option value="auto" ${visMode === "auto" ? "selected" : ""}>自动识别（推荐）</option>
                <option value="true" ${visMode === "true" ? "selected" : ""}>支持直接看图</option>
                <option value="false" ${visMode === "false" ? "selected" : ""}>纯文本（自动省略图片）</option>
              </select>
            </label>
            <label class="field"><span>Token 上限字段</span>
              <select id="m-cap-tokens">
                <option value="auto" ${(caps.max_tokens_field || "auto") === "auto" ? "selected" : ""}>自动识别（o1/o3/GPT-5 用 max_completion_tokens）</option>
                <option value="max_tokens" ${caps.max_tokens_field === "max_tokens" ? "selected" : ""}>max_tokens</option>
                <option value="max_completion_tokens" ${caps.max_tokens_field === "max_completion_tokens" ? "selected" : ""}>max_completion_tokens</option>
              </select>
            </label>
            <label class="field"><span>采样参数模式</span>
              <select id="m-cap-sampling">
                <option value="auto" ${(caps.sampling_params_mode || "auto") === "auto" ? "selected" : ""}>自动识别（推理模型自动省略）</option>
                <option value="always" ${caps.sampling_params_mode === "always" ? "selected" : ""}>始终发送</option>
                <option value="omit" ${caps.sampling_params_mode === "omit" ? "selected" : ""}>省略 temperature/top_p</option>
              </select>
            </label>
            <div class="field" style="grid-column:1/-1"><small>提示：绝大多数模型保持「自动识别」即可（含 HTTP 400 参数自愈降级）；DeepSeek / OpenAI o3 / Gemini / 百炼 Qwen / Claude / 本地 Ollama 均可直接接入。</small></div>
            <label class="field" style="grid-column:1/-1"><span>HTTP 代理 (可选)</span><input id="m-proxy" value="${esc(item.proxy_url || "")}" /></label>
          </div>
          <div class="setting-row" style="margin-top:10px">
            <div><strong>启用思考字段兼容</strong><div><small>工具续轮回传 reasoning_content（DeepSeek 思考模式开启，其余关闭）</small></div></div>
            ${toggleSwitchHtml("m-reasoning", Boolean(item.reasoning_compatibility))}
          </div>
          <div class="row" style="justify-content:flex-end;margin-top:14px">
            <button class="btn" id="m-cancel">取消</button>
            <button class="btn primary" id="m-save">保存</button>
          </div>
        </div>`);
      $("m-close").onclick = $("m-cancel").onclick = closeModal;
      $("m-fetch-btn").onclick = async () => {
        const box = $("m-fetched-box");
        $("m-fetch-btn").disabled = true;
        box.innerHTML = `<small>读取中...</small>`;
        try {
          const res = await api("/api/config/models/fetch", {
            method: "POST",
            body: JSON.stringify({
              provider_id: $("m-id").value.trim(),
              base_url: $("m-url").value.trim(),
              api_key: $("m-key").value.trim(),
              proxy_url: $("m-proxy").value.trim(),
            }),
          });
          if (!res.ok) box.innerHTML = `<small style="color:var(--red)">${esc(res.error)}</small>`;
          else if (!(res.models || []).length) box.innerHTML = `<small>空列表</small>`;
          else {
            box.innerHTML = `<select id="m-fetched-sel" style="width:100%">
              <option value="">共 ${(res.models || []).length} 个 · 点选填入</option>
              ${res.models.map((mid) => `<option value="${esc(mid)}">${esc(mid)}</option>`).join("")}
            </select>`;
            $("m-fetched-sel").onchange = (e) => {
              if (e.target.value) $("m-model").value = e.target.value;
            };
          }
        } catch (e) {
          box.innerHTML = `<small style="color:var(--red)">${esc(e.message)}</small>`;
        } finally {
          $("m-fetch-btn").disabled = false;
        }
      };
      $("m-save").onclick = async () => {
        const params = { ...(item.parameters || {}) };
        const effort = ($("m-effort")?.value || "").trim();
        if (effort) params.reasoning_effort = effort;
        else delete params.reasoning_effort;
        const rawTemp = ($("m-temp")?.value ?? "").trim();
        if (rawTemp !== "" && Number.isFinite(Number(rawTemp))) params.temperature = Number(rawTemp);
        else delete params.temperature;
        const rawTopP = ($("m-top-p")?.value || "").trim();
        if (rawTopP !== "" && Number.isFinite(Number(rawTopP))) params.top_p = Number(rawTopP);
        else delete params.top_p;
        const visSel = ($("m-cap-vision")?.value || "auto").trim();
        const nextCaps = {
          ...(item.capabilities || {}),
          reasoning_effort_mode: ($("m-cap-effort")?.value || "auto").trim(),
          max_tokens_field: ($("m-cap-tokens")?.value || "auto").trim(),
          sampling_params_mode: ($("m-cap-sampling")?.value || "auto").trim(),
          supports_vision: visSel === "true" ? true : visSel === "false" ? false : null,
        };
        const nextItem = {
          id: $("m-id").value.trim(),
          name: $("m-name").value.trim(),
          base_url: $("m-url").value.trim(),
          api_key: $("m-key").value.trim(),
          model: $("m-model").value.trim(),
          timeout_seconds: Number($("m-timeout").value) || 45,
          proxy_url: $("m-proxy").value.trim(),
          reasoning_compatibility: $("m-reasoning").checked
            ? { response_field: "reasoning_content", request_field: "reasoning_content", fill_missing: true }
            : null,
          capabilities: nextCaps,
          parameters: params,
        };
        if (!nextItem.id || !nextItem.base_url || !nextItem.model) return toast("请补全 ID/URL/Model", true);
        const nextList = [...providers];
        const idx = nextList.findIndex((x) => x.id === nextItem.id);
        if (idx >= 0) nextList[idx] = nextItem;
        else nextList.push(nextItem);
        await api("/api/config/models", { method: "PUT", body: JSON.stringify({ providers: nextList, roles: m.roles }) });
        closeModal();
        toast("模型已保存");
        renderBrain(root, ctx);
      };
    }

    $("btn-add-custom-model").onclick = () => openModelModal(null);
    body.querySelectorAll("[data-tpl]").forEach((btn) => {
      btn.onclick = () => openModelModal(null, MODEL_TEMPLATES.find((t) => t.id === btn.dataset.tpl));
    });
    body.querySelectorAll("[data-edit-model]").forEach((btn) => {
      btn.onclick = () => openModelModal(providers.find((x) => x.id === btn.dataset.editModel));
    });
    body.querySelectorAll("[data-del-model]").forEach((btn) => {
      btn.onclick = async () => {
        const id = btn.dataset.delModel;
        if (!confirm(`确定删除模型配置 ${id} 吗？`)) return;
        await api("/api/config/models", { method: "PUT", body: JSON.stringify({ providers: providers.filter((x) => x.id !== id), roles: m.roles }) });
        toast("已删除 " + id);
        renderBrain(root, ctx);
      };
    });
  } else if (state.brainTab === "knobs") {
    const b = state.brain || {};
    const live = {
      "heartflow.planner_temperature": (b.planner || {}).temperature,
    };
    let missing = 0;
    const sectionsHtml = KNOB_GROUPS.map((grp) => {
      const rows = grp.fields
        .map(([path, label, type, fallback, opts]) => {
          const raw = cfgGet(cfg, path);
          const blank = raw === undefined || raw === null || raw === "";
          if (blank) missing += 1;
          const liveVal = live[path];
          const v = blank ? (liveVal !== undefined && liveVal !== null ? liveVal : fallback) : raw;
          const tag = blank ? `<i class="knob-tag">默认</i>` : "";
          if (type === "bool") {
            return `<label class="knob-row"><span>${esc(label)}${tag}</span><input type="checkbox" data-knob="${path}" ${v ? "checked" : ""} /></label>`;
          }
          if (type === "select") {
            const cur = String(v ?? "");
            const options = (opts || [])
              .map(([val, txt]) => `<option value="${esc(val)}" ${val === cur ? "selected" : ""}>${esc(txt)}</option>`)
              .join("");
            return `<label class="knob-row"><span>${esc(label)}${tag}</span><select data-knob="${path}">${options}</select></label>`;
          }
          if (type === "nullable_number") {
            return `<label class="knob-row"><span>${esc(label)}${tag}</span><input data-knob="${path}" data-knob-nullable="1" placeholder="留空=默认" value="${esc(v === undefined || v === null ? "" : String(v))}" /></label>`;
          }
          return `<label class="knob-row"><span>${esc(label)}${tag}</span><input data-knob="${path}" value="${esc(v === undefined || v === null ? "" : String(v))}" /></label>`;
        })
        .join("");
      return `<div class="knob-section">
        <div class="knob-section-title">${esc(grp.title)}</div>
        <div class="knob-grid">${rows}</div>
      </div>`;
    }).join("");

    body.innerHTML = `<section class="panel">
      <div class="panel-header">
        <div><h2>分组运行时进阶参数</h2><small>按模块分类；保存时与当前配置深合并</small></div>
        <button class="btn primary small" id="knobs-save">💾 保存全部参数</button>
      </div>
      <div class="panel-body">
        ${sectionsHtml}
        <div style="margin-top:12px"><small>${missing ? `有 ${missing} 项沿用源码默认值（带「默认」标记）` : "全部来自当前 app.yaml 配置"}；仅后端已定义字段会持久化至 app.yaml</small></div>
      </div>
    </section>`;

    $("knobs-save").onclick = async () => {
      const merged = structuredClone(cfg || {});
      body.querySelectorAll("[data-knob]").forEach((el) => {
        const path = el.dataset.knob;
        if (el.type === "checkbox") {
          cfgSet(merged, path, el.checked);
          return;
        }
        const rawText = String(el.value || "").trim();
        if (el.dataset.knobNullable === "1" && rawText === "") {
          cfgSet(merged, path, null);
          return;
        }
        const num = Number(rawText);
        const isNum = rawText !== "" && !Number.isNaN(num) && /^-?\d+(\.\d+)?$/.test(rawText);
        cfgSet(merged, path, isNum ? num : rawText);
      });
      await api("/api/config/app", { method: "PUT", body: JSON.stringify(merged) });
      toast("进阶参数已保存");
      ctx.renderPage();
    };
  } else {
    const lastRes = state.lastAutonomyResult;
    const streamOpts = (state.streams || [])
      .map((s) => `<option value="${esc(s.stream_id)}">${esc(s.chat_name || s.stream_id)} (${esc(s.stream_id)})</option>`)
      .join("");

    body.innerHTML = `
      <div class="grid-2">
        <div class="panel">
          <div class="panel-header">
            <div><h2>自主活动与作息</h2><small>冷场时机器人可以自己逛 B 站、查资料或离线反刍；有人聊天时会立刻让路</small></div>
            <button class="btn small primary" id="btn-save-auto">保存</button>
          </div>
          <div class="panel-body">
            <div class="setting-row">
              <div><strong>启用后台自主活动</strong><div><small>闲暇时按随机间隔自主探索、主动搭话或离线反刍</small></div></div>
              ${toggleSwitchHtml("auto-enabled", Boolean(autoCfg.enabled !== false))}
            </div>
            <div class="setting-row">
              <div><strong>允许向 QQ 主动发话（含私聊与群聊）</strong><div><small>建议关闭，避免冷场时突然打扰好友或群友</small></div></div>
              ${toggleSwitchHtml("auto-qq", Boolean(autoCfg.allow_qq_proactive))}
            </div>
            <div class="setting-row">
              <div><strong>夜间安静时段不主动发消息</strong><div><small>休息时段只浏览内容或离线反刍，不主动发消息</small></div></div>
              ${toggleSwitchHtml("auto-quiet", Boolean(autoCfg.respect_quiet_hours !== false))}
            </div>
            <div class="form-grid" style="margin-top:10px">
              <label class="field"><span>平均活动间隔 (秒)</span><input id="auto-interval" type="number" value="${autoCfg.proactive_interval_sec ?? 420}" /></label>
              <label class="field"><span>自主浏览倾向 (0~1；0=关闭该项)</span><input id="auto-exp-prob" type="number" step="0.05" min="0" max="1" value="${autoCfg.explore_prob ?? 0.5}" title="0 = 关闭该项，非零按比例抽签；双 0 仅保留安静反刍" /></label>
              <label class="field"><span>主动搭话倾向 (0~1；0=关闭该项)</span><input id="auto-chat-prob" type="number" step="0.05" min="0" max="1" value="${autoCfg.proactive_chat_prob ?? 0.45}" title="0 = 关闭该项，非零按比例抽签；双 0 仅保留安静反刍" /></label>
            </div>
            <small class="muted" style="display:block;margin-top:8px">证据复盘由「复盘最近对话」或睡眠整合触发，不参与随机活动权重。</small>
            <small class="muted" style="display:block;margin-top:4px">可设置的思考强度在「模型与设置 → 模型与回复 → 模型分工与节奏」；日记压缩固定低档，人格/自我认知审校固定关闭、成长提案审校跟随模型默认。</small>
            <div class="row" style="margin-top:14px">
              <button class="btn small" id="auto-run-explore">立即逛逛</button>
              <button class="btn small" id="auto-run-incubate">反刍群聊余温</button>
              <button class="btn small primary" id="auto-run-reflect">复盘最近对话</button>
              <button class="btn small" id="auto-run-auto">随机活动一次</button>
            </div>
            ${
              lastRes
                ? `<div class="alert-box info" style="margin-top:12px;margin-bottom:0">
                    <div><strong>最近一次手动触发 (${esc(lastRes.mode || "auto")})</strong> · <span class="badge accent">${esc(lastRes.decision || "ok")}</span>${lastRes.reviewed ? ` · 复盘 ${lastRes.reviewed} 轮` : ""}</div>
                    ${lastRes.reason ? `<div><small>原因：${esc(lastRes.reason)}</small></div>` : ""}
                    ${lastRes.thought ? `<div style="margin-top:4px"><small>反思：${renderInlineMarkdown(String(lastRes.thought).slice(0, 260))}</small></div>` : ""}
                  </div>`
                : ""
            }
          </div>
        </div>

        <div class="panel">
          <div class="panel-header">
            <div><h2>待办想法</h2><small>机器人记下来以后想查或想跟进的事；可绑定到指定会话，留空为全局，供自主活动可见</small></div>
          </div>
          <div class="panel-body">
            <div class="stack" style="margin-bottom:10px">
              <div class="row">
                <input id="int-new-txt" style="flex:1" placeholder="记一条想查或后续要跟进的事..." />
                <button class="btn small primary" id="int-add-btn">添加</button>
              </div>
              <div class="row">
                <select id="int-target-stream" style="flex:1;font-size:12px;padding:6px 9px">
                  <option value="">作用域：全局 / 自主活动可见</option>
                  ${streamOpts}
                </select>
                <select id="int-kind" style="font-size:12px;padding:6px 9px">
                  <option value="explore">explore 探索</option>
                  <option value="chat_followup">chat_followup 群聊跟进</option>
                  <option value="reminder">reminder 定时提醒</option>
                  <option value="evolution_idea">evolution_idea 自我想法（仅作便签参考，不自动转提案）</option>
                </select>
              </div>
            </div>
            <div class="list-stack" style="max-height:310px">
              ${
                intentions.length
                  ? intentions
                      .map(
                        (x) => `<div class="item-box">
                          <div style="min-width:0;flex:1">
                            <div>
                              <span class="badge ${x.status === "open" ? "green" : "accent"}">${esc(x.status)}</span>
                              ${x.kind ? `<span class="badge">${esc(x.kind)}</span>` : ""}
                              ${x.target_stream_id ? `<span class="badge gold">限定: ${esc(x.target_stream_id)}</span>` : `<span class="badge">全局</span>`}
                              ${esc(x.content)}
                            </div>
                            <small>${fmtDateTime(x.created_at)}</small>
                          </div>
                          <button class="btn small danger" data-del-int="${esc(x.intention_id)}">删</button>
                        </div>`,
                      )
                      .join("")
                  : `<div class="empty-state">暂无未闭环的小念头</div>`
              }
            </div>
          </div>
        </div>
      </div>
    `;

    $("btn-save-auto").onclick = async () => {
      const next = structuredClone(state.appCfg);
      const _num = (id, fb) => {
        const raw = ($(id)?.value ?? "").trim();
        const n = Number(raw);
        return raw !== "" && Number.isFinite(n) ? n : fb;
      };
      next.autonomy = {
        ...(next.autonomy || {}),
        enabled: $("auto-enabled").checked,
        allow_qq_proactive: $("auto-qq").checked,
        respect_quiet_hours: $("auto-quiet").checked,
        proactive_interval_sec: Math.max(90, _num("auto-interval", 420)),
        explore_prob: Math.max(0, Math.min(1, _num("auto-exp-prob", 0))),
        proactive_chat_prob: Math.max(0, Math.min(1, _num("auto-chat-prob", 0))),
      };
      const res = await api("/api/config/app", { method: "PUT", body: JSON.stringify(next) });
      if (res?.config) state.appCfg = res.config;
      toast("自主探索参数已保存");
    };
    const triggerMode = async (mode, label) => {
      toast(`正在触发${label}...`);
      const r = await api("/api/autonomy/trigger", { method: "POST", body: JSON.stringify({ mode }) });
      state.lastAutonomyResult = { mode, ...(r.result || {}) };
      toast(`${label}完成 (${state.lastAutonomyResult.decision || "ok"})`);
      renderBrain(root, ctx);
    };
    $("auto-run-explore").onclick = () => triggerMode("explore", "自主探索");
    $("auto-run-incubate").onclick = () => triggerMode("incubate", "离线余温反刍");
    $("auto-run-reflect").onclick = () => triggerMode("self_evolve", "证据复盘");
    $("auto-run-auto").onclick = () => triggerMode("auto", "随机醒来");

    $("int-add-btn").onclick = async () => {
      const content = $("int-new-txt").value.trim();
      if (!content) return;
      await api("/api/autonomy/intentions", {
        method: "POST",
        body: JSON.stringify({
          content,
          kind: $("int-kind").value,
          target_stream_id: $("int-target-stream").value,
        }),
      });
      toast("已添加开放环念头");
      renderBrain(root, ctx);
    };
    body.querySelectorAll("[data-del-int]").forEach((b) => {
      b.onclick = async () => {
        await api(`/api/autonomy/intentions/${b.dataset.delInt}`, { method: "DELETE" });
        renderBrain(root, ctx);
      };
    });
  }
}
