import { esc } from "../md.js";
import { $, api, closeModal, readFileAsDataUrl, showModal, toast } from "./api.js";
import { ACCENT_PRESETS, state } from "./state.js";

const DEFAULT_BRANDING = {
  console_title: "Solivaga",
  subtitle: "多平台单一自我数字生命控制台",
  tagline: "SOLIVAGA · MULTI-PLATFORM LIVING AGENT",
  hero_badge: "✦ LIVE CONSOLE",
  hero_description: "统一多通道感知、双轨分层记忆、单脑直出与实时可观测控制面板。",
  avatar_url: "",
  banner_url: "",
  avatar_focus: "50% 28%",
  banner_focus: "50% 24%",
  accent_preset: "starlit",
};

export function getBrandingData() {
  const raw = state.branding || {};
  const br = { ...DEFAULT_BRANDING, ...(raw.branding || {}) };
  return {
    bot_name: String(raw.bot_name || "").trim() || "Solivaga",
    born_date: String(raw.born_date || "").trim(),
    branding: br,
    resolved_avatar_url: String(raw.resolved_avatar_url || br.avatar_url || "").trim(),
    resolved_banner_url: String(raw.resolved_banner_url || br.banner_url || "").trim(),
    has_custom_avatar: Boolean(raw.has_custom_avatar),
    has_custom_banner: Boolean(raw.has_custom_banner),
    local_assets: Array.isArray(raw.local_assets) ? raw.local_assets : [],
  };
}

export function getBotName() {
  return getBrandingData().bot_name;
}

export function getMonogram(name) {
  const s = String(name || "").trim();
  if (!s) return "✦";
  const first = Array.from(s)[0] || "✦";
  return first.toUpperCase();
}

export function renderAvatarInner(sizeClass = "") {
  const b = getBrandingData();
  const mono = esc(getMonogram(b.bot_name));
  if (b.resolved_avatar_url) {
    const pos = esc(b.branding.avatar_focus || "50% 28%");
    return `<img src="${esc(b.resolved_avatar_url)}" alt="${esc(b.bot_name)}" style="object-position:${pos}" onerror="this.remove();" />`;
  }
  return `<span class="avatar-monogram ${sizeClass}">${mono}</span>`;
}

export function renderBannerInner() {
  const b = getBrandingData();
  if (b.resolved_banner_url) {
    const pos = esc(b.branding.banner_focus || "50% 24%");
    return `<img src="${esc(b.resolved_banner_url)}" alt="${esc(b.branding.console_title || b.bot_name)}" style="object-position:${pos}" onerror="this.remove();" />`;
  }
  return `<div class="starlit-canvas" aria-hidden="true"></div>`;
}

export function applyAccentPreset(preset) {
  const valid = ACCENT_PRESETS.some((p) => p.id === preset) ? preset : "starlit";
  if (valid === "starlit") document.documentElement.removeAttribute("data-accent");
  else document.documentElement.setAttribute("data-accent", valid);
  try {
    localStorage.setItem("sf_accent", valid);
  } catch {}
}

const WP_PREFS_KEY = "sf_wallpaper_prefs_v4";

function loadWallpaperPrefs() {
  const fallback = { mode: "mesh", url: "", blur: 2, glassAlpha: 82, scrim: 36, focus: "50% 24%" };
  try {
    const raw = localStorage.getItem(WP_PREFS_KEY);
    if (!raw) return fallback;
    const parsed = JSON.parse(raw);
    return {
      mode: ["auto", "custom", "mesh"].includes(parsed.mode) ? parsed.mode : "auto",
      url: String(parsed.url || "").trim(),
      blur: Math.max(0, Math.min(28, Number(parsed.blur ?? 2))),
      glassAlpha: Math.max(42, Math.min(94, Number(parsed.glassAlpha ?? 68))),
      scrim: Math.max(0, Math.min(72, Number(parsed.scrim ?? 18))),
      focus: String(parsed.focus || "50% 24%"),
    };
  } catch {
    return fallback;
  }
}

function saveWallpaperPrefs(prefs) {
  try {
    localStorage.setItem(WP_PREFS_KEY, JSON.stringify(prefs));
  } catch {}
}

function resolveDefaultWallpaperUrl(b) {
  if (b.resolved_banner_url) return b.resolved_banner_url;
  const assets = Array.isArray(b.local_assets) ? b.local_assets : [];
  const preferred =
    assets.find((a) => /starlit|banner|bg|wall|portrait/i.test(String(a.name || ""))) ||
    assets.find((a) => !/avatar/i.test(String(a.name || ""))) ||
    assets[0];
  return preferred ? String(preferred.url || "") : "";
}

export function applyWallpaperToStage(overridePrefs = null) {
  const b = getBrandingData();
  const prefs = overridePrefs || loadWallpaperPrefs();
  const rootEl = document.documentElement;
  const imgEl = $("sf-wallpaper-img");
  const stageEl = $("sf-wallpaper-stage");

  rootEl.style.setProperty("--wp-blur", `${prefs.blur}px`);
  rootEl.style.setProperty("--glass-alpha", String((prefs.glassAlpha / 100).toFixed(2)));
  rootEl.style.setProperty("--wp-scrim", String((prefs.scrim / 100).toFixed(2)));

  let targetUrl = "";
  if (prefs.mode === "custom" && prefs.url) {
    targetUrl = prefs.url;
  } else if (prefs.mode === "auto") {
    targetUrl = resolveDefaultWallpaperUrl(b);
  }

  if (imgEl && stageEl) {
    if (targetUrl) {
      if (imgEl.getAttribute("src") !== targetUrl) imgEl.setAttribute("src", targetUrl);
      imgEl.style.objectPosition = prefs.focus || b.branding.banner_focus || "50% 24%";
      imgEl.onload = () => stageEl.classList.add("has-wallpaper");
      imgEl.onerror = () => stageEl.classList.remove("has-wallpaper");
      if (imgEl.complete && imgEl.naturalWidth > 0) stageEl.classList.add("has-wallpaper");
    } else {
      imgEl.removeAttribute("src");
      stageEl.classList.remove("has-wallpaper");
    }
  }
}

export function applyBrandingToShell() {
  const b = getBrandingData();
  const title = b.branding.console_title || "SoulFlow";
  document.title = `${b.bot_name} · ${title}`;
  applyAccentPreset(b.branding.accent_preset || "starlit");
  applyWallpaperToStage();

  const avSlot = $("brand-avatar-slot");
  if (avSlot) avSlot.innerHTML = renderAvatarInner();

  const titleEl = $("brand-title");
  if (titleEl) titleEl.textContent = title;

  const subEl = $("brand-subtitle");
  if (subEl) subEl.textContent = b.branding.subtitle || "单一自我数字生命控制台";

  const bcRoot = $("brand-breadcrumb-root");
  if (bcRoot) bcRoot.textContent = title;

  const sbBanner = $("sb-banner-slot");
  if (sbBanner) sbBanner.innerHTML = renderBannerInner();

  const sbBot = $("sb-bot-label");
  if (sbBot) sbBot.textContent = `✦ ${b.bot_name}`;

  const sbFoot = $("sb-footer-sub");
  if (sbFoot) sbFoot.textContent = `${title} · Live Sync`;
}

export async function loadBranding() {
  try {
    state.branding = await api("/api/branding");
  } catch {
    if (!state.branding) {
      const h = await api("/api/health").catch(() => ({ name: "SoulFlow" }));
      state.branding = {
        bot_name: h.name || "SoulFlow",
        branding: { ...DEFAULT_BRANDING },
        resolved_avatar_url: "",
        resolved_banner_url: "",
        local_assets: [],
      };
    }
  }
  applyBrandingToShell();
  return state.branding;
}

export function openBrandingStudioModal(onSaved = null) {
  const b = getBrandingData();
  const br = b.branding;
  const focusOpts = [
    ["50% 18%", "偏上 (人像优先)"],
    ["50% 35%", "中上"],
    ["50% 50%", "居中"],
    ["50% 75%", "偏下"],
  ];

  const presetBtns = (slot) => {
    if (!b.local_assets.length) return "";
    return `<div class="asset-preset-strip">
      <small style="width:100%">检测到本地 <code>web/assets/</code> 图像，可一键选用：</small>
      ${b.local_assets
        .map(
          (a) => `<button type="button" class="asset-preset-chip" data-pick-asset="${slot}" data-asset-url="${esc(a.url)}">
            <img src="${esc(a.url)}" alt="${esc(a.name)}" />
            <span>${esc(a.name)}</span>
          </button>`,
        )
        .join("")}
    </div>`;
  };

  showModal(`
    <div class="panel-header">
      <div>
        <h2>🎨 控制台外观与形象自定义</h2>
        <small>所有名称、头像、封面与主题色均持久化到配置，不写死任何角色或图片</small>
      </div>
      <button class="btn small" id="br-close">关闭</button>
    </div>
    <div class="panel-body stack">
      <div class="branding-preview-banner" id="br-live-preview">
        ${b.resolved_banner_url ? `<img class="bp-bg" src="${esc(b.resolved_banner_url)}" style="object-position:${esc(br.banner_focus)}" />` : ""}
        <div class="bp-overlay">
          <div class="bp-av" id="br-live-av">${renderAvatarInner()}</div>
          <div>
            <strong id="br-live-name" style="font-size:17px">${esc(b.bot_name)}</strong>
            <div style="font-size:12px;opacity:.88" id="br-live-title">${esc(br.console_title)} · ${esc(br.subtitle)}</div>
          </div>
        </div>
      </div>

      <div class="form-grid">
        <label class="field">
          <span>角色 / 助手名称 (persona.name)</span>
          <input id="br-bot-name" value="${esc(b.bot_name)}" placeholder="例如：小星 / Nova" />
        </label>
        <label class="field">
          <span>控制台品牌标题</span>
          <input id="br-console-title" value="${esc(br.console_title)}" placeholder="SoulFlow" />
        </label>
        <label class="field">
          <span>侧栏副标题</span>
          <input id="br-subtitle" value="${esc(br.subtitle)}" placeholder="单一自我数字生命控制台" />
        </label>
        <label class="field">
          <span>顶部标语 (Eyebrow)</span>
          <input id="br-tagline" value="${esc(br.tagline)}" placeholder="SINGLE-EGO · MULTIMODAL" />
        </label>
        <label class="field">
          <span>封面角标</span>
          <input id="br-hero-badge" value="${esc(br.hero_badge)}" placeholder="✦ LIVE CONSOLE" />
        </label>
        <label class="field">
          <span>诞生日期 (可选)</span>
          <input id="br-born-date" value="${esc(b.born_date)}" placeholder="YYYY-MM-DD" />
        </label>
        <label class="field" style="grid-column:1/-1">
          <span>概览页简介</span>
          <input id="br-hero-desc" value="${esc(br.hero_description)}" />
        </label>
      </div>

      <div>
        <div style="font-size:12.5px;font-weight:600;color:var(--ink-soft);margin-bottom:7px">主题强调色</div>
        <div class="accent-swatch-row" id="br-accent-row">
          ${ACCENT_PRESETS.map(
            (p) => `<button type="button" class="accent-swatch ${br.accent_preset === p.id ? "active" : ""}" data-accent-pick="${p.id}">
              <i style="background:${p.color}"></i>${esc(p.label)}
            </button>`,
          ).join("")}
        </div>
      </div>

      <div class="grid-2">
        <div class="panel" style="margin-bottom:0">
          <div class="panel-header">
            <h3>头像 (Avatar)</h3>
            ${b.resolved_avatar_url ? `<button type="button" class="btn xs danger" id="br-clear-avatar">恢复首字母徽标</button>` : `<span class="badge">当前：首字母徽标</span>`}
          </div>
          <div class="panel-body stack">
            <div class="row">
              <input id="br-avatar-file" type="file" accept="image/png,image/jpeg,image/webp,image/gif" style="flex:1;padding:5px" />
              <button type="button" class="btn small primary" id="br-upload-avatar">上传头像</button>
            </div>
            <label class="field">
              <span>或填写图片 URL（留空用首字母徽标）</span>
              <input id="br-avatar-url" value="${esc(br.avatar_url)}" placeholder="/static/assets/... 或 https://..." />
            </label>
            <label class="field">
              <span>裁切焦点</span>
              <select id="br-avatar-focus">${focusOpts.map(([v, l]) => `<option value="${v}" ${br.avatar_focus === v ? "selected" : ""}>${l}</option>`).join("")}</select>
            </label>
            ${presetBtns("avatar")}
          </div>
        </div>

        <div class="panel" style="margin-bottom:0">
          <div class="panel-header">
            <h3>封面 / 侧栏背景 (Banner)</h3>
            ${b.resolved_banner_url ? `<button type="button" class="btn xs danger" id="br-clear-banner">恢复星海渐变</button>` : `<span class="badge">当前：星海渐变画布</span>`}
          </div>
          <div class="panel-body stack">
            <div class="row">
              <input id="br-banner-file" type="file" accept="image/png,image/jpeg,image/webp,image/gif" style="flex:1;padding:5px" />
              <button type="button" class="btn small primary" id="br-upload-banner">上传封面</button>
            </div>
            <label class="field">
              <span>或填写封面 URL（留空用星海渐变画布）</span>
              <input id="br-banner-url" value="${esc(br.banner_url)}" placeholder="/static/assets/... 或 https://..." />
            </label>
            <label class="field">
              <span>裁切焦点</span>
              <select id="br-banner-focus">${focusOpts.map(([v, l]) => `<option value="${v}" ${br.banner_focus === v ? "selected" : ""}>${l}</option>`).join("")}</select>
            </label>
            ${presetBtns("banner")}
          </div>
        </div>
      </div>

      <div class="row-between" style="padding-top:6px;border-top:1px dashed var(--line)">
        <small>上传的自定义头像/封面保存在 <code>data/branding/</code>（不污染代码仓库）。</small>
        <div class="row">
          <button type="button" class="btn" id="br-cancel">取消</button>
          <button type="button" class="btn primary" id="br-save">💾 保存外观设置</button>
        </div>
      </div>
    </div>
  `);

  let selectedAccent = br.accent_preset || "starlit";

  const refreshLivePreview = () => {
    const nm = $("br-bot-name").value.trim() || "SoulFlow";
    const ct = $("br-console-title").value.trim() || "SoulFlow";
    const sub = $("br-subtitle").value.trim();
    if ($("br-live-name")) $("br-live-name").textContent = nm;
    if ($("br-live-title")) $("br-live-title").textContent = `${ct}${sub ? ` · ${sub}` : ""}`;
    applyAccentPreset(selectedAccent);
  };

  $("br-close").onclick = $("br-cancel").onclick = () => {
    applyBrandingToShell();
    closeModal();
  };
  $("br-bot-name").oninput = refreshLivePreview;
  $("br-console-title").oninput = refreshLivePreview;
  $("br-subtitle").oninput = refreshLivePreview;

  document.querySelectorAll("[data-accent-pick]").forEach((btn) => {
    btn.onclick = () => {
      selectedAccent = btn.dataset.accentPick;
      document.querySelectorAll("[data-accent-pick]").forEach((x) => x.classList.toggle("active", x === btn));
      refreshLivePreview();
    };
  });

  document.querySelectorAll("[data-pick-asset]").forEach((btn) => {
    btn.onclick = () => {
      const slot = btn.dataset.pickAsset;
      const url = btn.dataset.assetUrl;
      if (slot === "avatar" && $("br-avatar-url")) $("br-avatar-url").value = url;
      if (slot === "banner" && $("br-banner-url")) $("br-banner-url").value = url;
      toast(`已填入${slot === "avatar" ? "头像" : "封面"}路径，点「保存外观设置」生效`);
    };
  });

  const handleUpload = async (slot, fileInputId) => {
    const inp = $(fileInputId);
    const file = inp && inp.files && inp.files[0];
    if (!file) return toast("请先选择一张图片文件", true);
    try {
      const b64 = await readFileAsDataUrl(file);
      state.branding = await api(`/api/branding/asset/${slot}`, {
        method: "POST",
        body: JSON.stringify({ content_base64: b64 }),
      });
      applyBrandingToShell();
      toast(slot === "avatar" ? "自定义头像已上传并生效" : "自定义封面已上传并生效");
      openBrandingStudioModal(onSaved);
      if (typeof onSaved === "function") onSaved();
    } catch (e) {
      toast(`上传失败: ${e.message}`, true);
    }
  };

  $("br-upload-avatar").onclick = () => handleUpload("avatar", "br-avatar-file");
  $("br-upload-banner").onclick = () => handleUpload("banner", "br-banner-file");

  if ($("br-clear-avatar")) {
    $("br-clear-avatar").onclick = async () => {
      state.branding = await api("/api/branding/asset/avatar", { method: "DELETE" });
      applyBrandingToShell();
      toast("已恢复首字母徽标头像");
      openBrandingStudioModal(onSaved);
      if (typeof onSaved === "function") onSaved();
    };
  }
  if ($("br-clear-banner")) {
    $("br-clear-banner").onclick = async () => {
      state.branding = await api("/api/branding/asset/banner", { method: "DELETE" });
      applyBrandingToShell();
      toast("已恢复星海渐变封面");
      openBrandingStudioModal(onSaved);
      if (typeof onSaved === "function") onSaved();
    };
  }

  $("br-save").onclick = async () => {
    try {
      state.branding = await api("/api/branding", {
        method: "PUT",
        body: JSON.stringify({
          bot_name: $("br-bot-name").value.trim(),
          born_date: $("br-born-date").value.trim(),
          branding: {
            console_title: $("br-console-title").value.trim() || "SoulFlow",
            subtitle: $("br-subtitle").value.trim(),
            tagline: $("br-tagline").value.trim(),
            hero_badge: $("br-hero-badge").value.trim(),
            hero_description: $("br-hero-desc").value.trim(),
            avatar_url: $("br-avatar-url").value.trim(),
            banner_url: $("br-banner-url").value.trim(),
            avatar_focus: $("br-avatar-focus").value,
            banner_focus: $("br-banner-focus").value,
            accent_preset: selectedAccent,
          },
        }),
      });
      applyBrandingToShell();
      closeModal();
      toast("外观与形象设置已保存");
      if (typeof onSaved === "function") onSaved();
    } catch (e) {
      toast(`保存失败: ${e.message}`, true);
    }
  };
}

export function openWallpaperStudioModal() {
  const b = getBrandingData();
  const prefs = loadWallpaperPrefs();
  const activeUrl =
    prefs.mode === "mesh" ? "" : prefs.mode === "custom" && prefs.url ? prefs.url : resolveDefaultWallpaperUrl(b);
  const assets = b.local_assets || [];
  const focusOpts = [
    ["50% 18%", "偏上 (人物优先)"],
    ["50% 35%", "中上"],
    ["50% 50%", "居中"],
    ["50% 75%", "偏下"],
  ];

  showModal(`
    <div class="panel-header">
      <div>
        <h2>背景壁纸与材质通透度</h2>
        <small>支持上传任意壁纸或一键切换本地画作，实时调节景深与玻璃通透度</small>
      </div>
      <button class="btn small" id="wp-close">关闭</button>
    </div>
    <div class="panel-body stack">
      <div class="wp-gallery">
        <button type="button" class="wp-tile ${prefs.mode === "mesh" ? "active" : ""}" data-wp-pick="__mesh__">
          <div class="wp-tile-thumb starlit-canvas"></div>
          <span>PRTS 战术网格（默认）</span>
        </button>
        ${b.has_custom_banner
          ? `<button type="button" class="wp-tile ${prefs.mode === "auto" || activeUrl === b.resolved_banner_url ? "active" : ""}" data-wp-pick="__auto__">
              <img class="wp-tile-thumb" src="${esc(b.resolved_banner_url)}" alt="已上传壁纸" />
              <span>已上传壁纸</span>
            </button>`
          : ""}
        ${assets
          .map(
            (a) => `<button type="button" class="wp-tile ${activeUrl === a.url && prefs.mode !== "mesh" ? "active" : ""}" data-wp-pick="${esc(a.url)}">
              <img class="wp-tile-thumb" src="${esc(a.url)}" alt="${esc(a.name)}" />
              <span>${esc(a.name)}</span>
            </button>`,
          )
          .join("")}
      </div>

      <div class="item-box" style="flex-wrap:wrap;gap:10px">
        <input id="wp-upload-file" type="file" accept="image/png,image/jpeg,image/webp,image/gif" style="flex:1;min-width:200px;padding:5px" />
        <button type="button" class="btn small primary" id="wp-upload-btn">上传并设为壁纸</button>
      </div>

      <div class="form-grid">
        <label class="field">
          <span>外部 / 本地壁纸 URL</span>
          <input id="wp-custom-url" value="${esc(prefs.mode === "custom" ? prefs.url : "")}" placeholder="/static/assets/... 或 https://..." />
        </label>
        <label class="field">
          <span>构图焦点</span>
          <select id="wp-focus">${focusOpts.map(([v, l]) => `<option value="${v}" ${prefs.focus === v ? "selected" : ""}>${l}</option>`).join("")}</select>
        </label>
      </div>

      <div class="wp-sliders">
        <label class="wp-slider-row">
          <span>背景景深模糊</span>
          <input id="wp-blur" type="range" min="0" max="24" step="1" value="${prefs.blur}" />
          <code id="wp-blur-val">${prefs.blur}px</code>
        </label>
        <label class="wp-slider-row">
          <span>玻璃面板不透明度</span>
          <input id="wp-alpha" type="range" min="48" max="92" step="2" value="${prefs.glassAlpha}" />
          <code id="wp-alpha-val">${prefs.glassAlpha}%</code>
        </label>
        <label class="wp-slider-row">
          <span>背景柔光压暗遮罩</span>
          <input id="wp-scrim" type="range" min="0" max="68" step="2" value="${prefs.scrim}" />
          <code id="wp-scrim-val">${prefs.scrim}%</code>
        </label>
      </div>

      <div class="row-between" style="padding-top:6px;border-top:1px dashed var(--line)">
        <button type="button" class="btn small" id="wp-reset-btn">恢复推荐参数</button>
        <div class="row">
          <button type="button" class="btn small tonal" id="wp-open-branding">更多形象/配色设置</button>
          <button type="button" class="btn small primary" id="wp-apply-url">应用并完成</button>
        </div>
      </div>
    </div>
  `);

  let cur = { ...prefs };
  const syncLive = () => {
    saveWallpaperPrefs(cur);
    applyWallpaperToStage(cur);
    if ($("wp-blur-val")) $("wp-blur-val").textContent = `${cur.blur}px`;
    if ($("wp-alpha-val")) $("wp-alpha-val").textContent = `${cur.glassAlpha}%`;
    if ($("wp-scrim-val")) $("wp-scrim-val").textContent = `${cur.scrim}%`;
  };

  $("wp-close").onclick = closeModal;
  $("wp-blur").oninput = (e) => {
    cur.blur = Number(e.target.value);
    syncLive();
  };
  $("wp-alpha").oninput = (e) => {
    cur.glassAlpha = Number(e.target.value);
    syncLive();
  };
  $("wp-scrim").oninput = (e) => {
    cur.scrim = Number(e.target.value);
    syncLive();
  };
  $("wp-focus").onchange = (e) => {
    cur.focus = e.target.value;
    syncLive();
  };

  document.querySelectorAll("[data-wp-pick]").forEach((btn) => {
    btn.onclick = () => {
      const val = btn.dataset.wpPick;
      if (val === "__mesh__") {
        cur.mode = "mesh";
        cur.url = "";
      } else if (val === "__auto__") {
        cur.mode = "auto";
        cur.url = "";
      } else {
        cur.mode = "custom";
        cur.url = val;
        if ($("wp-custom-url")) $("wp-custom-url").value = val;
      }
      document.querySelectorAll("[data-wp-pick]").forEach((x) => x.classList.toggle("active", x === btn));
      syncLive();
    };
  });

  $("wp-upload-btn").onclick = async () => {
    const inp = $("wp-upload-file");
    const file = inp && inp.files && inp.files[0];
    if (!file) return toast("请先选择一张壁纸图片", true);
    try {
      const b64 = await readFileAsDataUrl(file);
      state.branding = await api("/api/branding/asset/banner", {
        method: "POST",
        body: JSON.stringify({ content_base64: b64 }),
      });
      cur.mode = "auto";
      cur.url = "";
      saveWallpaperPrefs(cur);
      applyBrandingToShell();
      toast("新壁纸已上传并生效");
      openWallpaperStudioModal();
    } catch (e) {
      toast(`上传失败: ${e.message}`, true);
    }
  };

  $("wp-reset-btn").onclick = () => {
    cur = { mode: "mesh", url: "", blur: 2, glassAlpha: 82, scrim: 36, focus: "50% 24%" };
    saveWallpaperPrefs(cur);
    applyWallpaperToStage(cur);
    toast("已恢复 PRTS 立体战术推荐参数");
    openWallpaperStudioModal();
  };

  $("wp-open-branding").onclick = () => openBrandingStudioModal();
  $("wp-apply-url").onclick = () => {
    const custom = ($("wp-custom-url").value || "").trim();
    if (custom) {
      cur.mode = "custom";
      cur.url = custom;
    }
    syncLive();
    closeModal();
    toast("壁纸与玻璃效果已保存");
  };
}
