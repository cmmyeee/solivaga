from __future__ import annotations

import ast
import inspect
import json
import re
import shutil
import subprocess
import textwrap
from pathlib import Path

from app.config import AppConfig
from app.brain.autonomy import INTENTION_KINDS


ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web"
ROUTE_TABLE = ROOT / "tests" / "fixtures" / "phase5_route_table.json"

CONFIG_ALIASES = {
    "js/onboarding.js": {"pCfg": "persona", "ob": "onebot"},
    "js/pages/brain.js": {
        "hf": "heartflow",
        "memCfg": "memory",
        "visCfg": "plugins.vision",
        "autoCfg": "autonomy",
    },
    "js/pages/memory.js": {"memCfg": "memory"},
    "js/pages/ext_network.js": {
        "surfCfg": "plugins.surf",
        "mwCfg": "plugins.memewiki",
    },
    "js/pages/ext_memes.js": {"memeCfg": "plugins.memes"},
    "js/pages/channel_bilibili.js": {
        "biliToolCfg": "plugins.bilibili",
        "biliChCfg": "channels.bilibili",
    },
    "js/pages/persona.js": {"pCfg": "persona"},
    "js/pages/qq.js": {
        "ob": "onebot",
        "g": "guard",
        "npkCfg": "plugins.napuketto",
    },
    # 只拉 /api/plugins 的页面，没有页面级 config 别名
    "js/pages/plugins.js": {},
}


def _web_text(rel: str = "") -> str:
    base = WEB / rel if rel else WEB
    files = [base] if base.is_file() else sorted(base.rglob("*.js"))
    # 曾经因为别名少了 js/ 前缀导致静默扫到 0 字节：这里必须硬断言
    assert files, f"no web source files matched: {rel or 'web/**/*.js'}"
    return "\n".join(p.read_text(encoding="utf-8") for p in files)

def _knob_groups() -> list[dict]:
    """Ask Node to evaluate the existing ES module; no browser or network needed."""
    node = shutil.which("node")
    assert node, "node is required for the WebUI/js contract tests"
    state_url = (WEB / "js" / "state.js").as_uri()
    script = f"import({json.dumps(state_url)}).then(m => process.stdout.write(JSON.stringify(m.KNOB_GROUPS)));"
    proc = subprocess.run(
        [node, "--input-type=module", "--eval", script],
        capture_output=True, text=True, encoding="utf-8", check=True, timeout=20,
    )
    return json.loads(proc.stdout)


def _config_parent(path: str):
    obj = AppConfig()
    for part in path.split(".")[:-1]:
        assert part in type(obj).model_fields, f"frontend config path does not exist: {path}"
        obj = getattr(obj, part)
    return obj, path.split(".")[-1]


def _config_value(path: str):
    parent, leaf = _config_parent(path)
    assert leaf in type(parent).model_fields, f"frontend config path does not exist: {path}"
    return getattr(parent, leaf)


def _validator_allowed_values(model_cls, field: str) -> set[str]:
    """Read the whitelist literal from the model's field_validator (source only)."""
    validators = getattr(model_cls, "__pydantic_decorators__").field_validators.values()
    for deco in validators:
        if field not in deco.info.fields:
            continue
        tree = ast.parse(textwrap.dedent(inspect.getsource(deco.func)))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Compare) or not isinstance(node.left, ast.Name) or node.left.id != "s":
                continue
            if not any(isinstance(op, ast.In) for op in node.ops):
                continue
            comp = node.comparators[0]
            if isinstance(comp, (ast.Tuple, ast.Set, ast.List)):
                return {str(ast.literal_eval(elt)) for elt in comp.elts}
    raise AssertionError(f"cannot locate enum whitelist for {model_cls.__name__}.{field}")


def test_knob_groups_paths_defaults_and_enums_match_app_config():
    groups = _knob_groups()
    assert groups, "KNOB_GROUPS must not be empty"
    seen: set[str] = set()
    for group in groups:
        for path, _label, kind, front_default, *rest in group["fields"]:
            assert path not in seen, f"duplicate KNOB_GROUPS path: {path}"
            seen.add(path)
            parent, leaf = _config_parent(path)
            assert leaf in type(parent).model_fields, f"frontend config path does not exist: {path}"
            backend_default = getattr(parent, leaf)
            expected = None if kind == "nullable_number" and front_default == "" else front_default
            assert backend_default == expected, (
                f"default drift at {path}: frontend={front_default!r}, backend={backend_default!r}"
            )
            if kind == "bool":
                assert isinstance(backend_default, bool), f"{path} should be bool"
            elif kind == "number":
                assert isinstance(backend_default, (int, float)) and not isinstance(backend_default, bool), f"{path} should be numeric"
            if kind == "select":
                options = rest[0] if rest else []
                front_values = {str(item[0]) for item in options}
                assert front_values == _validator_allowed_values(type(parent), leaf), (
                    f"enum drift at {path}: frontend={sorted(front_values)}"
                )


def test_page_config_writes_and_alias_reads_reference_real_fields():
    for rel, aliases in CONFIG_ALIASES.items():
        text = _web_text(rel)
        for alias, prefix in aliases.items():
            for match in re.finditer(rf"\b{re.escape(alias)}\.([A-Za-z_]\w*)", text):
                _config_value(f"{prefix}.{match.group(1)}")

    all_js = _web_text()
    for match in re.finditer(r"\bnext((?:\.[A-Za-z_]\w*){2,})\s*=", all_js):
        _config_value(match.group(1).lstrip("."))
    for match in re.finditer(r"\b(?:cfg|appCfg)((?:\.[A-Za-z_]\w*)+)", all_js):
        path = match.group(1).lstrip(".")
        try:
            _config_value(path)
        except AssertionError as exc:
            raise AssertionError(f"frontend direct config reference is invalid: {path}") from exc

    # These config keys were retired; no stale control/path may remain in WebUI JS.
    for retired in (
        "first_pass_max_tokens",
        "self_evolution_prob",
        "archive_scan_interval_sec",
        "dialogue_demos_enabled",
        "stream_vision",
        "push_highlights_to_day_stream",
        "hot_hours",
        "max_hot_recall",
        "max_pointer_recall",
        "max_core_highlights",
        "submit_nickname",
        "feedback_contact",
        "sleep_reasoning_effort",
        "sleep_consolidate_enabled",
        "max_active_self_notes",
        "proposal_review_required",
        "private_self_policy",
    ):
        assert retired not in all_js, f"retired config field still referenced by frontend: {retired}"


def _split_segments(path: str) -> list[str]:
    return [part for part in path.split("/") if part]


def _client_segment_matches(client_seg: str, route_seg: str) -> bool:
    if "${" in client_seg:
        pieces = re.split(r"\$\{[^}]*\}", client_seg)
        if route_seg.startswith("{") and route_seg.endswith("}"):
            return True
        pattern = "^" + "[^/]*".join(re.escape(p) for p in pieces) + "$"
        return re.match(pattern, route_seg) is not None
    if route_seg.startswith("{") and route_seg.endswith("}"):
        return True
    return client_seg == route_seg


def _route_matches(client_path: str, route_path: str) -> bool:
    client_segs = _split_segments(client_path)
    route_segs = _split_segments(route_path)
    ci = ri = 0
    while ci < len(client_segs) and ri < len(route_segs):
        route_seg = route_segs[ri]
        if route_seg.endswith(":path}"):
            return True
        if not _client_segment_matches(client_segs[ci], route_seg):
            return False
        ci += 1
        ri += 1
    return ci == len(client_segs) and ri == len(route_segs)


def test_frontend_api_paths_are_all_present_in_route_snapshot():
    routes = json.loads(ROUTE_TABLE.read_text(encoding="utf-8"))
    api_routes = [r["path"] for r in routes if str(r.get("path", "")).startswith("/api/")]
    text = _web_text()
    calls = {m.group(2) for m in re.finditer(r"([\"'`])(/api/[^\"'`\s]*)\1", text)}
    assert calls, "expected frontend API calls"
    unmatched = []
    for raw in sorted(calls):
        path = raw.split("?", 1)[0].split("#", 1)[0]
        if not any(_route_matches(path, route_path) for route_path in api_routes):
            unmatched.append(raw)
    assert not unmatched, f"frontend calls retired/unknown API routes: {unmatched}"
    for retired in (
        "/api/dsh/",
        "/api/onebot/attach/scan",
        "/api/onebot/attach/connect",
        "/api/backends/anchor",
        "/api/plugins/stream_vision",
        "/api/brain/day_stream",
        "/api/brain/social_outcomes",
        "/api/growth/",
        "/api/skills",
        "/api/self_model",
        "/api/memory/self_notes",
        "/api/brain/expressions",
        "/api/persona/evolution",
    ):
        assert retired not in text, f"retired API route still referenced by frontend: {retired}"


def test_brain_intention_select_matches_backend_enum():
    text = (WEB / "js" / "pages" / "brain.js").read_text(encoding="utf-8")
    block = re.search(r'<select id="int-kind"[^>]*>(.*?)</select>', text, re.S)
    assert block, "brain.js must keep the #int-kind selector"
    values = re.findall(r'<option value="([^"]+)"', block.group(1))
    assert set(values) == set(INTENTION_KINDS)
    assert len(values) == len(INTENTION_KINDS)
