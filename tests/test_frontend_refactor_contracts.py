"""前端全站重构（方案一）结构契约：路由兼容、扁平导航、模块拆分与缓存版本。"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web"


def _node_eval(js: str) -> str:
    node = shutil.which("node")
    assert node, "node is required for the WebUI contract tests"
    proc = subprocess.run(
        [node, "--input-type=module", "--eval", js],
        capture_output=True, text=True, encoding="utf-8", check=True, timeout=20,
    )
    return proc.stdout


def _state_eval(expr: str):
    state_url = (WEB / "js" / "state.js").as_uri()
    out = _node_eval(f"import({json.dumps(state_url)}).then(m => process.stdout.write(JSON.stringify({expr})));")
    return json.loads(out)


# 交接文档 §2.3 的完整旧路由 → 新规范路由映射表
ROUTE_CASES = [
    (("home", ""), ["home", ""]),
    (("terminal", ""), ["home", ""]),
    (("dashboard", ""), ["home", ""]),
    (("chat", ""), ["chat", ""]),
    (("channels", "hub"), ["channels", "hub"]),
    (("channels", ""), ["channels", "hub"]),
    (("channels", "qq"), ["channels", "qq"]),
    (("qq", ""), ["channels", "qq"]),
    (("channels", "bilibili"), ["channels", "bilibili"]),
    (("channels", "overview"), ["extensions", "plugins"]),
    (("plugins", ""), ["extensions", "plugins"]),
    (("plugins", "overview"), ["extensions", "plugins"]),
    (("channels", "network"), ["extensions", "network"]),
    (("plugins", "network"), ["extensions", "network"]),
    (("channels", "media"), ["extensions", "memes"]),
    (("plugins", "media"), ["extensions", "memes"]),
    (("channels", "mcp"), ["extensions", "mcp"]),
    (("memory", "identity"), ["persona", "identity"]),
    (("persona", ""), ["persona", "identity"]),
    (("personas", ""), ["persona", "identity"]),
    (("memory", "self_model"), ["persona", "self_model"]),
    (("memory", "voice"), ["persona", "voice"]),
    (("memory", "self_notes"), ["persona", "self_notes"]),
    (("memory", "units"), ["memory", "units"]),
    (("memory", ""), ["memory", "units"]),
    (("memory", "persons"), ["memory", "persons"]),
    (("memory", "diaries"), ["memory", "diaries"]),
    (("memory", "routes"), ["memory", "routes"]),
    (("memory", "growth"), ["memory", "growth"]),
    (("brain", "prompts"), ["brain", "prompts"]),
    (("prompts", ""), ["brain", "prompts"]),
    (("prompts", "studio"), ["brain", "prompts"]),
    (("models", ""), ["brain", "models"]),
    (("bindings", ""), ["brain", "routing"]),
    (("prompts", "flow"), ["debug", "flow"]),
    (("flow", ""), ["debug", "flow"]),
    (("overview", ""), ["debug", "live"]),
    (("logs", ""), ["debug", "traces"]),
    (("extensions", "plugins"), ["extensions", "plugins"]),
]


def test_resolve_route_maps_every_legacy_alias_and_is_idempotent():
    cases = [list(pair) for pair, _ in ROUTE_CASES]
    results = _state_eval(f"(() => {{ const cases = {json.dumps(cases)}; return cases.map(([p, s]) => m.resolveRoute(p, s)); }})()")
    for (pair, expected), got in zip(ROUTE_CASES, results):
        assert got == expected, f"{pair} -> {got}, expected {expected}"
    # 规范输出再次解析必须完全不变（严格幂等）
    again = _state_eval(f"(() => {{ const rs = {json.dumps(results)}; return rs.map(([p, s]) => m.resolveRoute(p, s)); }})()")
    assert again == results


def test_prompt_static_nav_targets_all_resolve_to_real_pages():
    src = (ROOT / "app" / "brain" / "prompt_static.py").read_text(encoding="utf-8")
    targets = sorted(set(re.findall(r'nav_target="([^"]+)"', src)))
    assert targets, "prompt_static.py should expose nav_target for assembled segments"
    expected = {
        "memory:identity": ["persona", "identity"],
        "memory:voice": ["persona", "voice"],
        "memory:self_model": ["persona", "self_model"],
        "channels:media": ["extensions", "memes"],
    }
    cases = [t.split(":", 1) if ":" in t else [t, ""] for t in targets]
    results = _state_eval(f"(() => {{ const cases = {json.dumps(cases)}; return cases.map(([p, s]) => m.resolveRoute(p, s)); }})()")
    for t, got in zip(targets, results):
        assert t in expected, f"unexpected nav_target: {t}"
        assert got == expected[t], f"{t} -> {got}"


def test_workspace_subtabs_flat_two_level_navigation():
    data = _state_eval("({ tabs: m.WORKSPACE_SUBTABS, titles: Object.keys(m.PAGE_TITLES) })")
    tabs = data["tabs"]
    assert set(tabs) == {"home", "chat", "channels", "persona", "memory", "brain", "extensions", "debug"}
    assert set(data["titles"]) == set(tabs), "PAGE_TITLES 必须与 8 个一级入口一一对应"
    for page, items in tabs.items():
        assert isinstance(items, list), page
        for it in items:
            assert isinstance(it, list) and len(it) == 2, f"{page}: subtab 必须是扁平 [id, label]"
            assert not isinstance(it[1], (list, dict)), f"{page}: 不允许再嵌套 children"
    assert tabs["home"] == [] and tabs["chat"] == []
    assert [t[0] for t in tabs["channels"]] == ["hub", "qq", "bilibili"]
    assert [t[0] for t in tabs["persona"]] == ["identity", "self_model", "voice", "self_notes"]
    assert [t[0] for t in tabs["extensions"]] == ["plugins", "network", "memes", "mcp"]
    assert [t[0] for t in tabs["debug"]] == ["flow", "live", "traces", "raw"]


def test_knob_groups_drop_duplicate_meme_controls():
    paths = _state_eval("m.KNOB_GROUPS.flatMap(g => g.fields.map(f => f[0]))")
    assert "plugins.memes.auto_steal" not in paths
    assert "plugins.memes.send_probability" not in paths
    assert "plugins.memes.cooldown_turns" in paths
    assert "plugins.memes.max_library_size" in paths


def test_app_shell_has_no_inner_seg_bar():
    app_js = (WEB / "app.js").read_text(encoding="utf-8")
    assert "mountInnerSegBar" not in app_js
    assert "findSubtabGroup" not in app_js
    assert "ak-seg-bar" not in app_js
    css = (WEB / "styles.css").read_text(encoding="utf-8")
    assert ".ak-seg-bar" not in css and ".ak-seg-tabs" not in css and ".ak-seg-btn" not in css
    # 旧战术大厅样式已随主页重构清理
    assert ".ak-cmd-hero" not in css and ".ak-tile-grid" not in css
    # 统一圆角阶梯
    for token in ("--radius-xs:", "--radius-sm:", "--radius:", "--radius-lg:", "--radius-pill:"):
        assert token in css


def test_shared_ui_modules_export_expected_api():
    ui_js = (WEB / "js" / "ui.js").read_text(encoding="utf-8")
    for name in ("uiBus", "statusBadge", "statCard", "channelCard", "emptyState", "fmtTokens", "kvBar"):
        assert f"export " in ui_js and name in ui_js, name
    flow_js = (WEB / "js" / "flow_viewer.js").read_text(encoding="utf-8")
    for fn in ("renderFlowStepCard", "renderTurnRowHtml", "renderTurnDetailHtml", "openTurnInspectModal"):
        assert f"export function {fn}" in flow_js or f"export async function {fn}" in flow_js, fn
    ext_js = (WEB / "js" / "ext_panel.js").read_text(encoding="utf-8")
    assert "export function openExternalPluginPanel" in ext_js
    assert "export async function openExternalPluginPanelForChannel" in ext_js
    assert "uiBus.emit(\"channels:changed\")" in ext_js


def test_plugins_page_is_decoupled_from_bilibili_and_memes():
    plugins_js = (WEB / "js" / "pages" / "plugins.js").read_text(encoding="utf-8")
    assert "/api/plugins" in plugins_js
    assert "/api/memes" not in plugins_js
    assert "/api/plugins/bilibili/status" not in plugins_js
    assert "/api/plugins/memewiki" not in plugins_js
    assert "/api/config/app" not in plugins_js
    hub_js = (WEB / "js" / "pages" / "channels_hub.js").read_text(encoding="utf-8")
    assert "/api/channels/bilibili/config" not in hub_js
    assert "B 站双向互动配置" not in hub_js
    assert "/api/channels/outbox" in hub_js
    bili_js = (WEB / "js" / "pages" / "channel_bilibili.js").read_text(encoding="utf-8")
    assert "/api/channels/bilibili/config" in bili_js
    assert "/api/plugins/bilibili/login/start" in bili_js
    assert "biliToolCfg" in bili_js and "biliChCfg" in bili_js
    assert "state.channelsTab !== \"bilibili\"" in bili_js
    net_js = (WEB / "js" / "pages" / "ext_network.js").read_text(encoding="utf-8")
    assert "/api/plugins/memewiki/state" in net_js
    assert "/api/plugins/bilibili/status" not in net_js
    memes_js = (WEB / "js" / "pages" / "ext_memes.js").read_text(encoding="utf-8")
    assert "/api/memes" in memes_js
    assert "/api/plugins/memewiki" not in memes_js


def test_home_is_observability_workbench():
    home_js = (WEB / "js" / "pages" / "home.js").read_text(encoding="utf-8")
    assert "/api/channels" in home_js
    assert "/api/brain/llm_flows?limit=80" in home_js
    assert "/api/plugins" in home_js
    assert "openTurnInspectModal" in home_js
    assert "openExternalPluginPanelForChannel" in home_js
    assert "1200" in home_js, "llm_call 局部刷新必须 1200ms 节流"
    assert "wb-kpis" in home_js and "wb-flow-list" in home_js
    assert "ak-cmd-hero" not in home_js and "ak-tile-grid" not in home_js and "ak-quick-links" not in home_js
    assert "B 站评论草稿" not in home_js, "Needs-You 文案必须通用化"


def test_persona_owns_self_notes_and_memory_no_longer_proxies_persona():
    persona_js = (WEB / "js" / "pages" / "persona.js").read_text(encoding="utf-8")
    assert "/api/memory/self_notes" in persona_js
    assert "renderSelfNotes" in persona_js
    memory_js = (WEB / "js" / "pages" / "memory.js").read_text(encoding="utf-8")
    assert "renderPersona" not in memory_js
    assert "/api/memory/self_notes" not in memory_js
    assert "state.memTab === \"growth\"" in memory_js
    # 进入 growth 直接转交 growth_skills，不白拉 vector_status
    growth_guard = memory_js.split("state.memTab === \"growth\"", 1)[1][:200]
    assert "renderGrowthAndSkills" in growth_guard
    assert growth_guard.index("renderGrowthAndSkills") < growth_guard.find("vector_status") if "vector_status" in growth_guard else True


def test_desktop_and_branding_dom_contract_preserved():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    for dom_id in (
        "btn-desktop-hub", "desktop-ver-label", "btn-desktop-quit", "modal-dialog", "modal-body",
        "sf-wallpaper-stage", "sf-wallpaper-img", "sf-wallpaper-scrim", "brand-avatar-slot",
        "brand-title", "brand-subtitle", "btn-open-branding", "btn-brand-quick-edit",
        "btn-wallpaper-quick", "top-channels-pill", "toast",
    ):
        assert f'id="{dom_id}"' in html, dom_id
    assert "top-qq-pill" not in html, "QQ 特权胶囊已被统一通道胶囊取代"
    desktop_js = (WEB / "js" / "desktop.js").read_text(encoding="utf-8")
    assert "__sfOpenCloseDialog" in desktop_js
    assert "SoulBot" not in html.lower()
    # 4 组 8 个一级入口
    nav_links = re.findall(r'class="nav-link[^"]*" data-page="([a-z_]+)"', html)
    assert nav_links == ["home", "chat", "channels", "persona", "memory", "brain", "extensions", "debug"]


def test_refresh_globals_replaced_by_ui_bus():
    for rel in ("app.js", "js/pages/chat.js", "js/pages/growth_skills.js", "js/pages/prompts.js", "js/pages/home.js"):
        text = (WEB / rel).read_text(encoding="utf-8")
        assert "__sfRefresh" not in text, f"{rel} 仍依赖全局刷新钩子（应改用 uiBus）"
    app_js = (WEB / "app.js").read_text(encoding="utf-8")
    assert "uiBus.emit(" in app_js
    assert "onBus(" in app_js


def test_ext_panel_and_flow_viewer_are_single_source_of_truth():
    prompts_js = (WEB / "js" / "pages" / "prompts.js").read_text(encoding="utf-8")
    assert "function renderFlowStepCard" not in prompts_js, "flow_viewer.js 应为唯一实现"
    assert "from \"../flow_viewer.js?v=172\"" in prompts_js
    home_js = (WEB / "js" / "pages" / "home.js").read_text(encoding="utf-8")
    assert "from \"../flow_viewer.js?v=172\"" in home_js
    hub_js = (WEB / "js" / "pages" / "channels_hub.js").read_text(encoding="utf-8")
    assert "from \"../ext_panel.js?v=172\"" in hub_js
    assert "from \"./plugins.js" not in hub_js


def test_review_regressions_unique_surf_ids_bus_dedup_and_modal_prompt_jump():
    net_js = (WEB / "js" / "pages" / "ext_network.js").read_text(encoding="utf-8")
    assert net_js.count('toggleSwitchHtml("surf-en"') == 1
    assert net_js.count('toggleSwitchHtml("surf-read-en"') == 1
    flow_js = (WEB / "js" / "flow_viewer.js").read_text(encoding="utf-8")
    assert "[data-jump-prompt]" in flow_js and "_inspectModalSeq" in flow_js
    app_js = (WEB / "app.js").read_text(encoding="utf-8")
    assert "_pageBusMap" in app_js
    home_js = (WEB / "js" / "pages" / "home.js").read_text(encoding="utf-8")
    assert 'ctx.onBus("channels:changed"' in home_js
    assert 'role === "sensor"' in home_js
    # 外部插件面板防 flex 压缩裁剪 + 多面板标签页 + 吸底保存栏
    ext_js = (WEB / "js" / "ext_panel.js").read_text(encoding="utf-8")
    css = (WEB / "styles.css").read_text(encoding="utf-8")
    assert "ep-shell" in ext_js and "ep-tabs" in ext_js and "ep-scroll" in ext_js and "ep-foot" in ext_js
    assert ".ep-scroll > * { flex-shrink: 0; }" in css
    assert ".stack > .panel, .stack > .card { flex-shrink: 0; }" in css

