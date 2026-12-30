import { esc } from "../../md.js";
import { $, api, closeModal, showModal, toast, toggleSwitchHtml } from "../api.js";

const TIER_LABELS = {
  owner_private: "主人私聊/Web",
  trusted_dm: "白名单私聊",
  group_social: "群聊",
  public_square: "公开评论区",
};

export async function renderMCPHub(root) {
  const res = await api("/api/mcp/servers");
  const servers = res.servers || [];

  root.innerHTML = `
    <section class="panel">
      <div class="panel-header">
        <div>
          <h2>🔌 标准 MCP Client 扩展中心（已连 ${Number(res.connected_count || 0)} 台 · 桥接 ${Number(res.total_tools || 0)} 个工具）</h2>
          <small>支持本地 <code>stdio</code> 与远端 <code>Streamable HTTP</code> MCP Server；默认仅主人私聊可用且按需展开，绝不拖慢日常闲聊</small>
        </div>
        <div class="row" style="gap:10px">
          ${toggleSwitchHtml("mcp-global-en", Boolean(res.enabled !== false), "启用 MCP")}
          <button class="btn small primary" id="mcp-add-btn">+ 添加 MCP Server</button>
        </div>
      </div>
      <div class="panel-body">
        ${
          servers.length
            ? `<div class="grid-2">${servers
                .map(
                  (s) => `<div class="model-card">
                    <div class="row-between">
                      <div class="row" style="gap:6px;flex-wrap:wrap">
                        <strong>${esc(s.name || s.server_id)}</strong>
                        <code>${esc(s.server_id)}</code>
                        <span class="badge">${esc(s.transport)}</span>
                        <span class="badge ${s.connected ? "green" : s.enabled ? "amber" : ""}">${s.connected ? "已连接" : s.enabled ? "未连接" : "已停用"}</span>
                      </div>
                    </div>
                    <small>${s.transport === "stdio" ? `命令：<code>${esc(`${s.command} ${(s.args || []).join(" ")}`.trim())}</code>` : `地址：<code>${esc(s.url || "")}</code>`}</small>
                    ${s.last_error ? `<small style="color:var(--red)">错误：${esc(s.last_error)}</small>` : ""}
                    <div class="row" style="gap:4px;flex-wrap:wrap">
                      ${(s.allowed_tiers || []).map((t) => `<span class="stage-pill">${esc(TIER_LABELS[t] || t)}</span>`).join("")}
                      ${s.deferred ? `<span class="stage-pill">按需展开</span>` : `<span class="stage-pill">常驻展开</span>`}
                      ${s.read_only ? `<span class="stage-pill">只读</span>` : ""}
                    </div>
                    ${
                      (s.tools || []).length
                        ? `<div class="row" style="gap:4px;flex-wrap:wrap;margin-top:4px">${s.tools.map((t) => `<code>${esc(t)}</code>`).join("")}</div>`
                        : `<small class="muted">暂无桥接工具</small>`
                    }
                    <div class="row" style="justify-content:flex-end;gap:6px;margin-top:6px">
                      <button class="btn xs tonal" data-mcp-conn="${esc(s.server_id)}">重连</button>
                      ${s.connected ? `<button class="btn xs" data-mcp-disc="${esc(s.server_id)}">断开</button>` : ""}
                      <button class="btn xs" data-mcp-edit="${esc(s.server_id)}">编辑</button>
                      <button class="btn xs danger" data-mcp-del="${esc(s.server_id)}">删除</button>
                    </div>
                  </div>`,
                )
                .join("")}</div>`
            : `<div class="empty-state">尚未配置外部 MCP Server。点击右上角「+ 添加 MCP Server」即可接入本地 stdio 或远程 HTTP MCP 工具生态。</div>`
        }
      </div>
    </section>
  `;

  $("mcp-global-en").onchange = async (e) => {
    await api("/api/mcp/enabled", { method: "PUT", body: JSON.stringify({ enabled: e.target.checked }) });
    toast(e.target.checked ? "MCP 客户端已启用" : "MCP 客户端已关闭");
    renderMCPHub(root);
  };

  const openModal = (existing = null) => {
    const tiers = new Set((existing && existing.allowed_tiers) || ["owner_private"]);
    const tr = (existing && existing.transport) || "stdio";
    showModal(`<div class="panel-header"><h2>${existing ? `编辑 MCP · ${esc(existing.server_id)}` : "添加 MCP Server"}</h2><button class="btn small" id="mcpm-close">关闭</button></div>
      <div class="panel-body">
        <div class="form-grid">
          <label class="field"><span>Server ID（英文标识）</span><input id="mcpm-id" value="${esc(existing ? existing.server_id : "")}" ${existing ? "readonly" : ""} placeholder="如 weather 或 notion" /></label>
          <label class="field"><span>显示名称</span><input id="mcpm-name" value="${esc(existing ? existing.name : "")}" placeholder="如 天气查询 MCP" /></label>
          <label class="field"><span>传输协议</span>
            <select id="mcpm-tr">
              <option value="stdio" ${tr === "stdio" ? "selected" : ""}>stdio（本地命令子进程）</option>
              <option value="http" ${tr === "http" ? "selected" : ""}>http（Streamable HTTP 远程接口）</option>
            </select>
          </label>
          <label class="field"><span>超时（秒）</span><input id="mcpm-to" type="number" min="2" max="120" value="${Number((existing && existing.timeout_sec) || 20)}" /></label>
          <label class="field" id="mcpm-cmd-wrap" style="grid-column:1/-1;${tr === "http" ? "display:none" : ""}"><span>启动命令 (command)</span><input id="mcpm-cmd" value="${esc(existing ? existing.command : "")}" placeholder="如 npx 或 python" /></label>
          <label class="field" id="mcpm-args-wrap" style="grid-column:1/-1;${tr === "http" ? "display:none" : ""}"><span>参数 (args，空格分隔)</span><input id="mcpm-args" value="${esc(existing ? (existing.args || []).join(" ") : "")}" placeholder="如 -y @modelcontextprotocol/server-filesystem D:\\docs" /></label>
          <label class="field" id="mcpm-url-wrap" style="grid-column:1/-1;${tr === "stdio" ? "display:none" : ""}"><span>HTTP Endpoint URL</span><input id="mcpm-url" value="${esc(existing ? existing.url : "")}" placeholder="https://example.com/mcp" /></label>
          <div class="field" style="grid-column:1/-1">
            <span>允许调用的信任域（默认仅主人私聊，安全起见勿随意放开公开区）</span>
            <div class="row" style="gap:12px;flex-wrap:wrap;margin-top:4px">
              ${Object.entries(TIER_LABELS)
                .map(([k, lbl]) => `<label class="row" style="gap:4px"><input type="checkbox" class="mcpm-tier" value="${k}" ${tiers.has(k) ? "checked" : ""} /><span>${esc(lbl)}</span></label>`)
                .join("")}
            </div>
          </div>
          <div class="row" style="grid-column:1/-1;gap:16px;flex-wrap:wrap">
            ${toggleSwitchHtml("mcpm-en", existing ? Boolean(existing.enabled) : true, "保存后立即连接")}
            ${toggleSwitchHtml("mcpm-def", existing ? Boolean(existing.deferred) : true, "按需展开 schema（减少常态 token）")}
            ${toggleSwitchHtml("mcpm-ro", existing ? Boolean(existing.read_only) : false, "只读安全工具")}
          </div>
        </div>
        <div class="row" style="justify-content:flex-end;margin-top:12px"><button class="btn primary" id="mcpm-save">保存并连接</button></div>
      </div>`);
    $("mcpm-close").onclick = closeModal;
    $("mcpm-tr").onchange = () => {
      const isHttp = $("mcpm-tr").value === "http";
      $("mcpm-cmd-wrap").style.display = isHttp ? "none" : "";
      $("mcpm-args-wrap").style.display = isHttp ? "none" : "";
      $("mcpm-url-wrap").style.display = isHttp ? "" : "none";
    };
    $("mcpm-save").onclick = async () => {
      const picked = Array.from(document.querySelectorAll(".mcpm-tier:checked")).map((x) => x.value);
      try {
        const r = await api("/api/mcp/servers", {
          method: "POST",
          body: JSON.stringify({
            server_id: $("mcpm-id").value.trim(),
            name: $("mcpm-name").value.trim(),
            transport: $("mcpm-tr").value,
            command: $("mcpm-cmd").value.trim(),
            args: $("mcpm-args").value.trim(),
            url: $("mcpm-url").value.trim(),
            timeout_sec: Number($("mcpm-to").value || 20),
            allowed_tiers: picked.length ? picked : ["owner_private"],
            enabled: $("mcpm-en").checked,
            deferred: $("mcpm-def").checked,
            read_only: $("mcpm-ro").checked,
          }),
        });
        closeModal();
        const connOk = !r.connect || r.connect.ok;
        toast(connOk ? "MCP Server 已保存并连接" : `已保存，但连接失败: ${r.connect.error}`, !connOk);
        renderMCPHub(root);
      } catch (err) {
        toast(`保存失败: ${err.message}`, true);
      }
    };
  };

  $("mcp-add-btn").onclick = () => openModal(null);
  root.querySelectorAll("[data-mcp-edit]").forEach((b) => {
    b.onclick = () => {
      const s = servers.find((x) => x.server_id === b.dataset.mcpEdit);
      if (s) openModal(s);
    };
  });
  root.querySelectorAll("[data-mcp-conn]").forEach((b) => {
    b.onclick = async () => {
      const r = await api(`/api/mcp/servers/${encodeURIComponent(b.dataset.mcpConn)}/connect`, { method: "POST" });
      toast(r.ok ? `已连接，桥接 ${(r.tools || []).length} 个工具` : `连接失败: ${r.error}`, !r.ok);
      renderMCPHub(root);
    };
  });
  root.querySelectorAll("[data-mcp-disc]").forEach((b) => {
    b.onclick = async () => {
      await api(`/api/mcp/servers/${encodeURIComponent(b.dataset.mcpDisc)}/disconnect`, { method: "POST" });
      toast("已断开连接");
      renderMCPHub(root);
    };
  });
  root.querySelectorAll("[data-mcp-del]").forEach((b) => {
    b.onclick = async () => {
      if (!confirm(`确认删除 MCP Server "${b.dataset.mcpDel}"？`)) return;
      await api(`/api/mcp/servers/${encodeURIComponent(b.dataset.mcpDel)}`, { method: "DELETE" });
      toast("已删除 MCP Server");
      renderMCPHub(root);
    };
  });
}
