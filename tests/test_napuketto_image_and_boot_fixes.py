from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path

import pytest
from PIL import Image

from app.adapters.napuketto import NapukettoService
from app.brain.turn_ingress import repeat_candidate
from app.config import ConfigManager
from app.runtime import SoulFlowRuntime


def _make_fake_napuketto_with_kernel(root: Path) -> tuple[Path, Path]:
    cli_dir = root / "node_modules" / "@napuketto" / "cli"
    (cli_dir / "dist").mkdir(parents=True, exist_ok=True)
    (cli_dir / "dist" / "index.mjs").write_text("// fake cli\n", encoding="utf-8")
    (cli_dir / "package.json").write_text(json.dumps({"name": "@napuketto/cli", "version": "1.0.1"}), encoding="utf-8")

    kernel_js = root / "node_modules" / "@napuketto" / "kernel" / "dist" / "index.mjs"
    kernel_js.parent.mkdir(parents=True, exist_ok=True)
    kernel_js.write_text(
        'import { existsSync, statSync } from "node:fs";\n'
        'const ElementType = { PIC: 2 };\n'
        'function picLocalCandidates(pic) {\n'
        '\treturn [pic?.picPath, pic?.sourcePath].filter(Boolean);\n'
        '}\n'
        'function replyToCanonical(reply, records) {\n'
        '\tconst rawSeq = validReplyId(reply.replayMsgSeq);\n'
        '\tconst directId = validReplyId(reply.replayMsgId) ?? validReplyId(reply.sourceMsgIdInRecords);\n'
        '\tconst hitRecord = directId === void 0 ? findReplyRecord(records, rawSeq) : void 0;\n'
        '\tconst messageId = directId ?? validReplyId(hitRecord?.msgId);\n'
        '\treturn { type: "reply", messageId: messageId ?? "", msgSeq: rawSeq };\n'
        '}\n'
        '/** 默认宽限上限（毫秒）：覆盖典型原图下载时长，坏路径最多拖慢发射 2s。 */\n'
        'const DEFAULT_TIMEOUT_MS = 2e3;\n'
        '/** 轮询间隔（毫秒）。 */\n'
        'const DEFAULT_INTERVAL_MS = 250;\n'
        '/** 收集一批消息中所有 pic 本地路径候选（去重）。 */\n'
        'function collectCandidates(msgs) {\n'
        '\tconst seen = /* @__PURE__ */ new Set();\n'
        '\tconst out = [];\n'
        '\tfor (const msg of msgs) for (const element of msg.elements ?? []) {\n'
        '\t\tif (element.elementType !== ElementType.PIC || element.picElement == null) continue;\n'
        '\t\tfor (const candidate of picLocalCandidates(element.picElement)) if (!seen.has(candidate)) {\n'
        '\t\t\tseen.add(candidate);\n'
        '\t\t\tout.push(candidate);\n'
        '\t\t}\n'
        '\t}\n'
        '\treturn out;\n'
        '}\n'
        '/**\n'
        '* 是否存在「候选路径全缺失」的 pic（= 需要宽限等待）。\n'
        '* 供桥层做同步快速路径判定：无 pic / 路径已在 → 不进异步等待。\n'
        '*/\n'
        'function hasPendingPicPaths(msgs) {\n'
        '\tconst candidates = collectCandidates(msgs);\n'
        '\treturn candidates.length > 0 && !candidates.some((path) => existsSync(path));\n'
        '}\n'
        'class LoginFailure extends Error {\n'
        '\tconstructor(reason, msg) { super(msg); this.reason = reason; }\n'
        '}\n'
        'function buildQuickLoginOptions(opts) { return opts; }\n'
        'class FakeCore {\n'
        '\tconstructor(qlFn, qrFn) { this._ql = qlFn; this._qr = qrFn; }\n'
        '\tasync loginByQr(opts, signal) { return await this._qr(opts, signal); }\n'
        '\tasync loginQuickFirst(wrapper, opts, signal) {\n'
        '\t\ttry {\n'
        '\t\t\treturn await this._ql(wrapper, {\n'
        '\t\t\t\t...buildQuickLoginOptions(opts),\n'
        '\t\t\t\tsignal\n'
        '\t\t\t});\n'
        '\t\t} catch (err) {\n'
        '\t\t\tsignal.throwIfAborted();\n'
        '\t\t\tif (opts.qrFallback !== true || !(err instanceof LoginFailure) || err.reason !== "LOGIN_NO_HISTORY") throw err;\n'
        '\t\t\treturn await this.loginByQr(opts, signal);\n'
        '\t\t}\n'
        '\t}\n'
        '}\n'
        'export { DEFAULT_TIMEOUT_MS, hasPendingPicPaths, LoginFailure, FakeCore };\n',
        encoding="utf-8",
    )
    return root, kernel_js


def test_kernel_pic_grace_and_qr_fallback_patches_runtime_behavior(tmp_path: Path):
    """Patched @napuketto/kernel must wait per-pic (and >0 bytes) in multi-image batches & fall back to QR on verification errors."""
    npk_root, kernel_js = _make_fake_napuketto_with_kernel(tmp_path / "npk")
    cm = ConfigManager(tmp_path)
    cfg = cm.app.model_copy(deep=True)
    cfg.plugins.napuketto.install_dir = str(npk_root)
    cfg.plugins.napuketto.qq_uin = "2000123456"
    cm.save_app(cfg)
    svc = NapukettoService(cm)
    svc.resolve_node = lambda _root=None: ("node", "v24.16.0", True)  # type: ignore[method-assign]

    # Pre-seed napuketto.toml so needs_reconcile() reflects kernel patch drift
    svc.ensure_config(npk_root, validate=False)

    changed, reasons = NapukettoService.ensure_kernel_patches(npk_root)
    assert changed is True
    assert len(reasons) == 3

    patched_text = kernel_js.read_text(encoding="utf-8")
    assert "solivaga-reply-seq-fix" in patched_text
    assert "solivaga-pic-grace-fix" in patched_text
    assert "solivaga-qr-fallback-fix" in patched_text

    # Strictly idempotent
    changed2, reasons2 = NapukettoService.ensure_kernel_patches(npk_root)
    assert changed2 is False and reasons2 == []
    assert svc.needs_reconcile()[0] is False

    # Execute the patched ESM module directly with Node.js to prove runtime semantics
    node_exe, _, _ = NapukettoService(cm).resolve_node(None)
    if not node_exe:
        pytest.skip("Node.js not available in test environment")

    p1 = tmp_path / "img1.jpg"
    p2 = tmp_path / "img2.jpg"
    p3 = tmp_path / "empty.jpg"
    p1.write_bytes(b"\xff\xd8\xff\xe0" + b"A" * 32)
    p3.write_bytes(b"")  # 0-byte in-progress file

    check_js = (
        f"import {{ DEFAULT_TIMEOUT_MS, hasPendingPicPaths, LoginFailure, FakeCore }} from {json.dumps(kernel_js.as_uri())};\n"
        f"const p1 = {json.dumps(str(p1))};\n"
        f"const p2 = {json.dumps(str(p2))};\n"
        f"const p3 = {json.dumps(str(p3))};\n"
        "if (DEFAULT_TIMEOUT_MS < 5000) throw new Error('timeout too short: ' + DEFAULT_TIMEOUT_MS);\n"
        # Batch with 1 ready image + 1 missing image MUST still be pending (the original bug returned false!)
        "const batchMissing = [\n"
        "  { elements: [{ elementType: 2, picElement: { sourcePath: p1 } }] },\n"
        "  { elements: [{ elementType: 2, picElement: { sourcePath: p2 } }] },\n"
        "];\n"
        "if (!hasPendingPicPaths(batchMissing)) throw new Error('batchMissing should be pending');\n"
        # 0-byte file must also count as pending
        "const batchZero = [\n"
        "  { elements: [{ elementType: 2, picElement: { sourcePath: p1 } }] },\n"
        "  { elements: [{ elementType: 2, picElement: { sourcePath: p3 } }] },\n"
        "];\n"
        "if (!hasPendingPicPaths(batchZero)) throw new Error('batchZero should be pending');\n"
        # Single pic with 1 missing candidate (picPath) + 1 ready candidate (sourcePath) is ready!
        "const singleOneOfTwo = [\n"
        "  { elements: [{ elementType: 2, picElement: { picPath: p2, sourcePath: p1 } }] },\n"
        "];\n"
        "if (hasPendingPicPaths(singleOneOfTwo)) throw new Error('singleOneOfTwo should be ready');\n"
        # loginQuickFirst fallback matrix
        "const ac = new AbortController();\n"
        "let qrCalls = 0;\n"
        "const mkCore = (errToThrow) => new FakeCore(async () => { throw errToThrow; }, async () => { qrCalls++; return { uin: '1', uid: 'u' }; });\n"
        "await mkCore(new LoginFailure('LOGIN_VERIFICATION_REQUIRED', '快速登录未获确认')).loginQuickFirst({}, { qrFallback: true }, ac.signal);\n"
        "const nf = Object.assign(new Error('不在登录列表'), { code: 'NOT_FOUND' });\n"
        "await mkCore(nf).loginQuickFirst({}, { qrFallback: true }, ac.signal);\n"
        "if (qrCalls !== 2) throw new Error('expected 2 qr fallbacks, got ' + qrCalls);\n"
        # LOGIN_NETWORK must NOT trigger QR fallback (let caller retry quick-login)
        "let netThrew = false;\n"
        "try { await mkCore(new LoginFailure('LOGIN_NETWORK', '1006511')).loginQuickFirst({}, { qrFallback: true }, ac.signal); } catch (e) { netThrew = (e.reason === 'LOGIN_NETWORK'); }\n"
        "if (!netThrew) throw new Error('LOGIN_NETWORK should rethrow, not fall back to QR');\n"
        "console.log('KERNEL_PATCH_OK');\n"
    )
    res = subprocess.run([node_exe, "--input-type=module", "-e", check_js], capture_output=True, text=True, timeout=15)
    assert res.returncode == 0, f"node check failed: {res.stderr} {res.stdout}"
    assert "KERNEL_PATCH_OK" in res.stdout


def test_napuketto_launch_retries_transient_network_and_ignores_stale_boot_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Transient network failure (1006511) must retry quick-login (NOT force QR); stale boot log must not trigger QR fallback."""
    npk_root, _ = _make_fake_napuketto_with_kernel(tmp_path / "npk")
    cm = ConfigManager(tmp_path)
    cfg = cm.app.model_copy(deep=True)
    cfg.plugins.napuketto.install_dir = str(npk_root)
    cfg.plugins.napuketto.qq_uin = "2000123456"
    cm.save_app(cfg)
    svc = NapukettoService(cm)

    monkeypatch.setattr(svc, "resolve_node", lambda _root=None: ("node", "v24.16.0", True))
    monkeypatch.setattr(svc, "ensure_config", lambda _root=None, validate=False: npk_root / "data" / "napuketto.toml")
    monkeypatch.setattr(svc, "stop", lambda: {"ok": True, "stopped": True})
    monkeypatch.setattr(
        svc,
        "_read_runtime_processes",
        lambda _droot, _uin: {"serve_pid": 0, "serve_alive": False, "qq_pid": 0, "qq_alive": False},
    )
    monkeypatch.setattr("app.adapters.napuketto.time.sleep", lambda _s: None)

    droot = svc.data_root(npk_root)
    # Plant a stale stop sentinel to confirm launch clears it before spawning
    droot.mkdir(parents=True, exist_ok=True)
    stale_sentinel = droot / "napuketto.stop"
    stale_sentinel.write_text("all\n", encoding="utf-8")

    # Case 1: Transient 1006511 network error on Attempt 1 -> retries quick-login (NO NAPUKETTO_QR_ONLY) and comes online
    seen_envs: list[dict[str, str]] = []
    health_calls = {"n": 0}

    class _FakeProc:
        def __init__(self, pid: int, rc: int | None):
            self.pid = pid
            self._rc = rc

        def poll(self):
            return self._rc

    def fake_health(*_a, **_kw):
        health_calls["n"] += 1
        if len(seen_envs) >= 2:
            return {"ok": True, "online": True, "self": {"user_id": 2000123456, "nickname": "Bot"}}
        return None

    def fake_popen_net(cmd, **kw):
        assert not stale_sentinel.exists(), "stale napuketto.stop sentinel must be cleaned before spawn"
        seen_envs.append(dict(kw.get("env") or {}))
        fh = kw.get("stdout")
        if len(seen_envs) == 1:
            if fh is not None:
                fh.write("[self-host] bootstrap 失败: 快速登录失败: 1006511 网络未就绪\n".encode("utf-8"))
                fh.flush()
            return _FakeProc(2001, 1)
        return _FakeProc(2002, None)

    monkeypatch.setattr(svc, "_onebot_http_health", fake_health)
    monkeypatch.setattr(subprocess, "Popen", fake_popen_net)

    res = svc.launch()
    assert res["ok"] is True
    assert res["qr_needed"] is False
    assert len(seen_envs) == 2
    assert "NAPUKETTO_QR_ONLY" not in seen_envs[0]
    assert "NAPUKETTO_QR_ONLY" not in seen_envs[1], "transient network failure must NOT downgrade to QR-only"

    # Case 2: Stale '快速登录未获确认' in old napuketto-boot.log must NOT trigger QR fallback on an unrelated crash
    boot_log = droot / "2000123456" / "napuketto-boot.log"
    boot_log.parent.mkdir(parents=True, exist_ok=True)
    boot_log.write_text("[old] 快速登录未获确认，请检查原生客户端的登录结果\n", encoding="utf-8")

    seen_envs.clear()
    monkeypatch.setattr(svc, "_onebot_http_health", lambda *_a, **_kw: None)

    def fake_popen_other_err(cmd, **kw):
        seen_envs.append(dict(kw.get("env") or {}))
        fh = kw.get("stdout")
        if fh is not None:
            fh.write("[cli] EADDRINUSE: port 3001 already in use\n".encode("utf-8"))
            fh.flush()
        return _FakeProc(2003, 1)

    monkeypatch.setattr(subprocess, "Popen", fake_popen_other_err)
    with pytest.raises(RuntimeError, match="EADDRINUSE"):
        svc.launch()
    assert len(seen_envs) == 1, "stale boot.log entry must not trigger spurious QR fallback"


async def test_onebot_client_retries_get_msg_on_unavailable_image_and_skips_video_error(tmp_path: Path):
    """When Napuketto sends literal '[图片不可用]' text, client retries get_msg to recover the image once QQ finishes downloading."""
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        cfg = rt.config.app.model_copy(deep=True)
        cfg.onebot.enabled = True
        cfg.onebot.engine_mode = "napuketto"
        cfg.onebot.account_id = "2000123456"
        cfg.onebot.group_enabled = True
        cfg.onebot.allowed_groups = ["90001"]
        rt.config.save_app(cfg)

        adapter = rt.qq_adapter
        adapter.online = True
        adapter._UNAVAILABLE_IMG_RETRY_DELAYS = (0.01, 0.01)  # type: ignore[attr-defined]

        # Prepare local PNG in allowed napuketto cache dir
        img_file = tmp_path / "napuketto" / "data" / "2000123456" / "cache" / "late.png"
        img_file.parent.mkdir(parents=True, exist_ok=True)
        buf = io.BytesIO()
        Image.new("RGB", (24, 24), (200, 50, 80)).save(buf, format="PNG")
        img_file.write_bytes(buf.getvalue())

        captured = []

        async def record(ev):
            captured.append(ev)

        adapter.on_event = record

        calls = {"msg42": 0, "msg55": 0}

        async def fake_request(action: str, params: dict, **_kw):
            assert action == "get_msg"
            mid = int(params.get("message_id") or 0)
            if mid == 42:
                calls["msg42"] += 1
                if calls["msg42"] == 1:
                    return {"message_id": 42, "message": [{"type": "text", "data": {"text": "[图片不可用]"}}]}
                return {
                    "message_id": 42,
                    "message": [{"type": "image", "data": {"file": str(img_file)}}],
                }
            if mid == 55:
                calls["msg55"] += 1
                if calls["msg55"] == 1:
                    return {
                        "message_id": 55,
                        "sender": {"user_id": 88001, "nickname": "群友甲"},
                        "message": [{"type": "text", "data": {"text": "[图片不可用]"}}],
                    }
                return {
                    "message_id": 55,
                    "sender": {"user_id": 88001, "nickname": "群友甲"},
                    "message": [{"type": "image", "data": {"file": str(img_file)}}],
                }
            raise AssertionError(f"unexpected get_msg({mid})")

        adapter.request = fake_request  # type: ignore[method-assign]

        # 1) Direct inbound message with '[图片不可用]' recovers on 2nd get_msg retry
        await adapter.handle_raw_event_for_test({
            "post_type": "message",
            "message_type": "group",
            "group_id": 90001,
            "user_id": 88001,
            "message_id": 42,
            "time": 1798510431,
            "sender": {"user_id": 88001, "nickname": "群友甲"},
            "message": [{"type": "text", "data": {"text": "[图片不可用]"}}],
            "raw_message": "&#91;图片不可用&#93;",
        })
        assert calls["msg42"] == 2
        assert "[图片#img_" in captured[-1].content_text
        assert "图片不可用" not in captured[-1].content_text

        # 2) Quoted message whose initial get_msg returns '[图片不可用]' recovers on retry
        await adapter.handle_raw_event_for_test({
            "post_type": "message",
            "message_type": "group",
            "group_id": 90001,
            "user_id": 88002,
            "message_id": 56,
            "time": 1798510440,
            "sender": {"user_id": 88002, "nickname": "群友乙"},
            "message": [
                {"type": "reply", "data": {"id": "55"}},
                {"type": "text", "data": {"text": "哈哈"}},
            ],
        })
        assert calls["msg55"] == 2
        rq = (captured[-1].raw_meta or {}).get("resolved_quote") or {}
        assert "[图片#img_" in str(rq.get("content_text") or "")

        # 3) Unreadable video segment must NOT append misleading '[图片加载失败:...]'
        await adapter.handle_raw_event_for_test({
            "post_type": "message",
            "message_type": "group",
            "group_id": 90001,
            "user_id": 88001,
            "message_id": 57,
            "time": 1798510450,
            "sender": {"user_id": 88001, "nickname": "群友甲"},
            "message": [{"type": "video", "data": {"file": r"C:\nonexistent\clip.mp4"}}],
        })
        assert "[视频]" in captured[-1].content_text
        assert "图片加载失败" not in captured[-1].content_text
    finally:
        await rt.stop(stop_anchor=False)


def test_repeater_blocks_unavailable_image_and_fullwidth_brackets():
    assert repeat_candidate("〔图片不可用]") is None
    assert repeat_candidate("〔图片不可用〕") is None
    assert repeat_candidate("[图片不可用]") is None
    assert repeat_candidate("〔图片加载失败:图片下载失败]") is None
    assert repeat_candidate("哈哈哈哈") == "哈哈哈哈"


async def test_runtime_autostart_retries_boot_error_recovers_zombie_and_reconnects_qq(tmp_path: Path):
    """Desktop boot autostart must retry transient launch errors, recover stuck serve_alive, and nudge qq_adapter."""
    rt = SoulFlowRuntime(tmp_path)
    cfg = rt.config.app.model_copy(deep=True)
    cfg.onebot.enabled = True
    cfg.onebot.engine_mode = "napuketto"
    cfg.plugins.napuketto.qq_uin = "2000123456"
    cfg.plugins.napuketto.auto_start = True
    rt.config.save_app(cfg)

    rt._AUTOSTART_RETRY_DELAYS = (0.01, 0.01)  # type: ignore[attr-defined]
    rt._BOOT_SETTLE_POLLS = (2, 0.01)  # type: ignore[attr-defined]

    # Case 1: Cold boot fails once with transient network error, succeeds on 2nd try, and nudges qq_adapter
    launch_attempts = {"n": 0}
    qq_restarts = {"stop": 0, "start": 0}

    async def fake_detect_cold():
        return {"installed": True, "node_ok": True, "qq_uin_valid": True, "engine_online": False, "serve_alive": False, "qr_available": False}

    async def fake_launch_flaky(*, stop_desktop_qq=False, qr_only=False):
        launch_attempts["n"] += 1
        if launch_attempts["n"] == 1:
            raise RuntimeError("Napuketto 进程提前退出 (rc=1): 快速登录失败: 1006511")
        return {"ok": True, "qr_needed": False, "pid": 7777, "port": 3001}

    async def fake_qq_stop():
        qq_restarts["stop"] += 1

    async def fake_qq_start():
        qq_restarts["start"] += 1

    rt.napuketto.detect_async = fake_detect_cold  # type: ignore[method-assign]
    rt.napuketto.launch_async = fake_launch_flaky  # type: ignore[method-assign]
    rt.qq_adapter.online = False
    rt.qq_adapter.stop = fake_qq_stop  # type: ignore[method-assign]
    rt.qq_adapter.start = fake_qq_start  # type: ignore[method-assign]

    await rt._autostart_qq_engine_if_needed("napuketto")
    assert launch_attempts["n"] == 2
    assert rt._qq_engine_launched_by_us == "napuketto"
    assert qq_restarts == {"stop": 1, "start": 1}

    # Case 2: Stuck zombie serve_alive=True, engine_online=False, qr_available=False -> auto-relaunch instead of abandoning
    zombie_relaunches = {"n": 0}

    async def fake_detect_zombie():
        return {"installed": True, "node_ok": True, "qq_uin_valid": True, "engine_online": False, "serve_alive": True, "qr_available": False}

    async def fake_launch_recover(*, stop_desktop_qq=False, qr_only=False):
        zombie_relaunches["n"] += 1
        return {"ok": True, "qr_needed": False, "pid": 8888, "port": 3001}

    rt.napuketto.detect_async = fake_detect_zombie  # type: ignore[method-assign]
    rt.napuketto.launch_async = fake_launch_recover  # type: ignore[method-assign]
    rt.napuketto.needs_reconcile = lambda: (False, "")  # type: ignore[method-assign]

    await rt._autostart_qq_engine_if_needed("napuketto")
    assert zombie_relaunches["n"] == 1
