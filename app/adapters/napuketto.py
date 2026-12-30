"""Napuketto (MIT open-source) QQ OneBot v11 protocol engine manager.

Napuketto runs QQ's official wrapper.node in an isolated Node.js (>= 24.11)
process and exposes OneBot v11 HTTP + forward WebSocket endpoints. This service
handles installation/Node detection, `napuketto.toml` generation & validation,
lifecycle start/stop, QR code inspection, and `doctor --json` diagnostics.
"""

from __future__ import annotations

import asyncio
import atexit
import json
import os
import platform as _platform
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from app.adapters.anchor import qr_is_stale
from app.config import ConfigManager, mask_account
from app.utils.fs import atomic_write_text

_CREATE_NO_WINDOW = 0x08000000
_DETACHED_PROCESS = 0x00000008
_CREATE_NEW_PROCESS_GROUP = 0x00000200
_ENGINE_HOST = "127.0.0.1"
_QR_DEFAULT_TTL_SEC = 150.0
MIN_NODE_VERSION = (24, 11, 0)

_NODE_VER_RE = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")
_QQ_VER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:-(\d+))?$")
_QR_URL_RE = re.compile(r"(?:URL\s+|qrcodeUrl[\"']?\s*[:=]\s*[\"']?)(https?://[^\s\"'<>]+)", re.IGNORECASE)
_QQ_QR_URL_RE = re.compile(r"(https?://(?:xui\.ptlogin2\.qq\.com|ssl\.ptlogin2\.qq\.com|graph\.qq\.com|ti\.qq\.com)/[^\s\"'<>]+)")
_UIN_IN_TEXT_RE = re.compile(r"(?<!\d)(\d{5,11})(?!\d)")

_PLACEHOLDER_UINS = frozenset({
    "10000", "10001", "12345", "123456", "654321", "1234567", "12345678",
    "123456789", "1234567890", "987654321", "100000", "1000000", "10000000",
    "100000000", "1000000000", "100010001",
})

# @napuketto/kernel `loginQuickFirst()` fails on transient boot network issues (e.g. 1006511 / timeout)
# vs. real quick-login rejections (e.g. `快速登录未获确认` / account missing from Windows QQ history).
# Transient network failures MUST retry quick-login (never force QR scan), while non-network rejections
# fall back cleanly to QR login (`NAPUKETTO_QR_ONLY=1`).
_QUICK_LOGIN_TRANSIENT_HINTS = (
    "1006511",
    "LOGIN_NETWORK",
    "LOGIN_TIMEOUT",
    "快速登录超时",
    "登录系统连接异常",
    "网络未就绪",
    "网络异常",
    "ECONNRESET",
    "ETIMEDOUT",
    "ENOTFOUND",
)

_QUICK_LOGIN_FALLBACK_HINTS = (
    "快速登录未获确认",
    "不在登录列表",
    "无历史登录账号",
    "无可用登录账号",
    "LOGIN_VERIFICATION_REQUIRED",
    "LOGIN_NO_HISTORY",
    "LOGIN_REJECTED",
)


def _is_quick_login_transient_text(text: str) -> bool:
    s = str(text or "")
    return any(tok in s for tok in _QUICK_LOGIN_TRANSIENT_HINTS)


def _is_quick_login_failure_text(text: str) -> bool:
    s = str(text or "")
    if _is_quick_login_transient_text(s):
        return False
    return any(tok in s for tok in _QUICK_LOGIN_FALLBACK_HINTS)


def parse_node_version(raw: str) -> tuple[int, int, int] | None:
    m = _NODE_VER_RE.search(str(raw or "").strip())
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def parse_qq_version(raw: str) -> tuple[int, int, int, int] | None:
    """Parse QQNT artifact version like `9.9.38-55723` or `9.9.38` into a comparable 4-tuple."""
    m = _QQ_VER_RE.match(str(raw or "").strip())
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4) or 0))


def _qq_platform_arch() -> tuple[str, str]:
    plat = "win32" if os.name == "nt" else ("linux" if sys.platform.startswith("linux") else sys.platform)
    mach = (_platform.machine() or "").lower()
    arch = "arm64" if mach in ("arm64", "aarch64") else "x64"
    return plat, arch


def node_version_supported(ver: tuple[int, int, int] | None) -> bool:
    return ver is not None and ver >= MIN_NODE_VERSION


def is_valid_qq_uin(raw: str) -> bool:
    s = str(raw or "").strip()
    if not re.fullmatch(r"[1-9]\d{4,10}", s):
        return False
    if s in _PLACEHOLDER_UINS:
        return False
    if len(set(s)) == 1:
        return False
    return True


def _port_open(host: str, port: int, timeout: float = 0.35) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except Exception:
        return False


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            out = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=4,
                creationflags=_CREATE_NO_WINDOW,
            ).stdout
            return f'"{pid}"' in (out or "")
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _toml_str(val: str) -> str:
    return json.dumps(str(val or ""), ensure_ascii=False)


class NapukettoService:
    """Detect / configure / launch / stop / diagnose the MIT Napuketto engine."""

    def __init__(self, config: ConfigManager) -> None:
        self.config = config
        self._node_ver_cache: dict[str, tuple[float, str, tuple[int, int, int] | None]] = {}
        self._proc: subprocess.Popen[Any] | None = None
        self._qq_update_lock = threading.Lock()
        self._qq_update_state: dict[str, Any] = {
            "running": False,
            "status": "idle",
            "stage": "",
            "version": "",
            "dir": "",
            "error": "",
            "started_at": 0.0,
            "finished_at": 0.0,
            "auto_enabled": False,
        }
        atexit.register(self._atexit_cleanup)

    def has_owned_process(self) -> bool:
        proc = self._proc
        if proc is None:
            return False
        try:
            return proc.poll() is None
        except Exception:
            return False

    def detach_owned_process(self) -> None:
        """Detach the managed Napuketto process so Python shutdown (hot-update/restart) keeps QQ online."""
        self._proc = None

    def _atexit_cleanup(self) -> None:
        """Safety net: if Python exits unexpectedly while owning a real managed Napuketto subprocess, terminate it."""
        proc = self._proc
        self._proc = None
        if not isinstance(proc, subprocess.Popen):
            return
        try:
            if proc.poll() is None:
                self._force_kill_pid(proc.pid)
        except Exception:
            pass

    @staticmethod
    def _force_kill_pid(pid: int) -> None:
        if pid <= 0:
            return
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=8,
                    creationflags=_CREATE_NO_WINDOW,
                )
            except Exception:
                pass
        else:
            try:
                os.kill(pid, 15)
            except Exception:
                pass

    @property
    def cfg(self):
        return self.config.app.plugins.napuketto

    # ------------------------------------------------------------ path & node discovery

    def _candidates(self) -> list[Path]:
        out: list[Path] = []
        configured = str(getattr(self.cfg, "install_dir", "") or "").strip()
        if configured:
            p_cfg = Path(configured)
            out.append(p_cfg if p_cfg.is_absolute() else self.config.resolve_path(p_cfg))
        env_home = os.environ.get("NAPUKETTO_HOME", "").strip()
        if env_home:
            out.append(Path(env_home))
        data_npk = getattr(self.config, "napuketto_dir", None) or (self.config.root_dir / "napuketto")
        code_npk = (getattr(self.config, "code_dir", None) or self.config.root_dir) / "napuketto"
        app_root = os.environ.get("SOULFLOW_APP_ROOT", "").strip()
        if app_root:
            out.append(Path(app_root) / "user_data" / "napuketto")
            out.append(Path(app_root) / "napuketto")
        out.extend([Path(data_npk), Path(code_npk), Path.home() / ".napuketto"])
        seen: set[str] = set()
        deduped: list[Path] = []
        for cand in out:
            key = str(cand).lower()
            if key not in seen:
                seen.add(key)
                deduped.append(cand)
        return deduped

    @staticmethod
    def _cli_entry_for_root(cand: Path) -> Path | None:
        for rel in (
            Path("node_modules") / "@napuketto" / "cli" / "dist" / "index.mjs",
            Path("dist") / "index.mjs",
            Path("packages") / "cli" / "dist" / "index.mjs",
        ):
            p = cand / rel
            try:
                if p.is_file():
                    return p
            except Exception:
                continue
        return None

    def _install_root_and_entry(self) -> tuple[Path | None, Path | None]:
        for cand in self._candidates():
            entry = self._cli_entry_for_root(cand)
            if entry is not None:
                return cand, entry
        return None, None

    def _cli_version(self, root: Path | None) -> str:
        if root is None:
            return ""
        for pkg in (
            root / "node_modules" / "@napuketto" / "cli" / "package.json",
            root / "package.json",
        ):
            data = _read_json(pkg)
            ver = str(data.get("version") or "").strip()
            if ver:
                return ver
        return ""

    def _probe_node_binary(self, exe: str) -> tuple[str, tuple[int, int, int] | None]:
        key = str(exe).lower()
        now = time.time()
        cached = self._node_ver_cache.get(key)
        if cached and (now - cached[0]) < 60.0:
            return cached[1], cached[2]
        try:
            res = subprocess.run(
                [exe, "-v"],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=5,
                creationflags=_CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            raw = (res.stdout or res.stderr or "").strip()
            parsed = parse_node_version(raw) if res.returncode == 0 else None
            ver_str = f"v{parsed[0]}.{parsed[1]}.{parsed[2]}" if parsed else raw[:40]
            self._node_ver_cache[key] = (now, ver_str, parsed)
            return ver_str, parsed
        except Exception:
            self._node_ver_cache[key] = (now, "", None)
            return "", None

    def resolve_node(self, root: Path | None = None) -> tuple[str, str, bool]:
        """Return `(node_exe_path, version_str, version_ok)` preferring Node >= 24.11."""
        cands: list[str] = []
        cfg_node = str(getattr(self.cfg, "node_path", "") or "").strip()
        if cfg_node:
            p = Path(cfg_node)
            cands.append(str(p if p.is_absolute() else self.config.resolve_path(p)))
        env_node = os.environ.get("NAPUKETTO_NODE", "").strip()
        if env_node:
            cands.append(env_node)
        exe_name = "node.exe" if os.name == "nt" else "node"
        if root is not None:
            cands.extend([str(root / "node" / exe_name), str(root / exe_name)])
        app_root = os.environ.get("SOULFLOW_APP_ROOT", "").strip()
        if app_root:
            cands.append(str(Path(app_root) / "runtime" / "node" / exe_name))
        if self.config.root_dir.name.lower() == "user_data":
            cands.append(str(self.config.root_dir.parent / "runtime" / "node" / exe_name))
        code_dir = getattr(self.config, "code_dir", self.config.root_dir)
        cands.append(str(Path(code_dir) / "runtime" / "node" / exe_name))
        which_node = shutil.which("node")
        if which_node:
            cands.append(which_node)
        if os.name == "nt":
            cands.extend([
                r"C:\Program Files\nodejs\node.exe",
                r"D:\node\node.exe",
                r"D:\nodejs\node.exe",
            ])

        seen: set[str] = set()
        fallback: tuple[str, str, bool] = ("", "", False)
        for cand in cands:
            if not cand:
                continue
            key = cand.lower()
            if key in seen:
                continue
            seen.add(key)
            if not Path(cand).is_file():
                continue
            ver_str, parsed = self._probe_node_binary(cand)
            if node_version_supported(parsed):
                return cand, ver_str, True
            if not fallback[0]:
                fallback = (cand, ver_str, False)
        return fallback

    def data_root(self, root: Path | None = None) -> Path:
        configured = str(getattr(self.cfg, "data_dir", "") or "").strip()
        if configured:
            p = Path(configured)
            return (p if p.is_absolute() else self.config.resolve_path(p)).resolve()
        if root is not None:
            return (root / "data").resolve()
        base = getattr(self.config, "napuketto_dir", None) or (self.config.root_dir / "napuketto")
        return (Path(base) / "data").resolve()

    def config_path(self, root: Path | None = None) -> Path:
        return self.data_root(root) / "napuketto.toml"

    def effective_qq_uin(self) -> str:
        raw = str(getattr(self.cfg, "qq_uin", "") or "").strip()
        if raw:
            return raw
        return str(getattr(self.config.app.onebot, "account_id", "") or "").strip()

    def ports(self) -> tuple[int, int]:
        http_port = int(getattr(self.cfg, "http_port", 3000) or 3000)
        ws_port = int(getattr(self.cfg, "ws_port", 3001) or 3001)
        return http_port, ws_port

    def read_token(self) -> str:
        tok = str(getattr(self.cfg, "token", "") or "").strip()
        if tok:
            return tok
        root, _ = self._install_root_and_entry()
        toml_p = self.config_path(root)
        if toml_p.is_file():
            try:
                text = toml_p.read_text(encoding="utf-8")
                m = re.search(r'(?m)^\s*token\s*=\s*"([^"]*)"', text)
                if m:
                    return m.group(1).strip()
            except Exception:
                pass
        return ""

    # ------------------------------------------------------------ config generation

    def render_toml(self, root: Path | None = None) -> str:
        uin = self.effective_qq_uin()
        if not is_valid_qq_uin(uin):
            raise RuntimeError(
                "请先在 Napuketto 设置中填写要登录的 Bot QQ 号（5~11 位真实数字 QQ 号，不可使用 123456 等占位符）"
            )
        droot = self.data_root(root)
        http_port, ws_port = self.ports()
        token = str(getattr(self.cfg, "token", "") or "").strip()
        native_media_patch = bool(getattr(self.cfg, "native_media_patch", True))
        lines = [
            "# Auto-generated by Solivaga for Napuketto OneBot v11",
            f"dataDir = {_toml_str(droot.as_posix())}",
            "autoRestart = true",
            "restartDelayMs = 3000",
            f"nativeMediaPatch = {'true' if native_media_patch else 'false'}",
            "",
            "[[accounts]]",
            f"qq = {_toml_str(uin)}",
            "enabled = true",
            "",
            "[accounts.onebot11]",
            f"token = {_toml_str(token)}",
            'messagePostFormat = "array"',
            "heartbeatInterval = 3000",
            "reportSelfMessage = false",
            "",
            "[[accounts.onebot11.httpServers]]",
            "enabled = true",
            f"host = {_toml_str(_ENGINE_HOST)}",
            f"port = {int(http_port)}",
            "",
            "[[accounts.onebot11.wsServers]]",
            "enabled = true",
            f"host = {_toml_str(_ENGINE_HOST)}",
            f"port = {int(ws_port)}",
            "heartbeatInterval = 30000",
            "",
        ]
        return "\n".join(lines)

    @staticmethod
    def ensure_kernel_reply_patch(root: Path | None) -> bool:
        """Idempotently fix @napuketto/kernel v1.0.1 `replyToCanonical` synthetic ID bug.

        In QQNT, incoming `replyElement.replayMsgId` is often `"0"` while `sourceMsgIdInRecords`
        is a synthetic non-existent ID and `replayMsgSeq` is the real target message sequence.
        Kernel v1.0.1 prioritized `sourceMsgIdInRecords` ahead of `replayMsgSeq`, causing
        OneBot `reply.data.id` to point to a phantom ID that `get_msg` cannot resolve (`retcode=102`).
        When `replayMsgId` is `"0"` and `replayMsgSeq` is valid, leaving `messageId` empty lets
        `@napuketto/adapter`'s built-in `resolveReplySeqs()` map `msgSeq` to the real message ID.
        Returns True if the patch was newly applied (no-op if already patched or fixed upstream).
        """
        if root is None:
            return False
        kernel_js = root / "node_modules" / "@napuketto" / "kernel" / "dist" / "index.mjs"
        if not kernel_js.is_file():
            return False
        try:
            text = kernel_js.read_text(encoding="utf-8")
        except Exception:
            return False
        if "solivaga-reply-seq-fix" in text:
            return False
        old_block = (
            "\tconst rawSeq = validReplyId(reply.replayMsgSeq);\n"
            "\tconst directId = validReplyId(reply.replayMsgId) ?? validReplyId(reply.sourceMsgIdInRecords);\n"
            "\tconst hitRecord = directId === void 0 ? findReplyRecord(records, rawSeq) : void 0;\n"
            "\tconst messageId = directId ?? validReplyId(hitRecord?.msgId);"
        )
        new_block = (
            "\t/* solivaga-reply-seq-fix: prefer replayMsgSeq resolution over synthetic sourceMsgIdInRecords */\n"
            "\tconst rawSeq = validReplyId(reply.replayMsgSeq);\n"
            "\tconst replayId = validReplyId(reply.replayMsgId);\n"
            "\tconst hitRecord = replayId === void 0 && rawSeq === void 0 ? findReplyRecord(records, rawSeq) : void 0;\n"
            "\tconst messageId = replayId ?? (rawSeq !== void 0 ? void 0 : validReplyId(hitRecord?.msgId) ?? validReplyId(reply.sourceMsgIdInRecords));"
        )
        if old_block not in text:
            return False
        patched = text.replace(old_block, new_block, 1)
        try:
            atomic_write_text(kernel_js, patched)
            return True
        except Exception:
            return False

    @staticmethod
    def ensure_kernel_pic_grace_patch(root: Path | None) -> bool:
        """Idempotently fix @napuketto/kernel v1.0.1 `pic-path-grace` batch & timeout bugs.

        Kernel v1.0.1 had three inbound-image bugs causing probabilistic `[图片不可用]`:
        1. `hasPendingPicPaths` checked `!candidates.some(existsSync)` across ALL messages in a batch:
           whenever 1 cached/fast image existed, images #2..N got 0ms wait and turned into `[图片不可用]`.
        2. `existsSync` passed on 0-byte files still being written by QQNT's worker.
        3. `DEFAULT_TIMEOUT_MS = 2000` was too short for large GIFs / wake-from-sleep bursts.
        """
        if root is None:
            return False
        kernel_js = root / "node_modules" / "@napuketto" / "kernel" / "dist" / "index.mjs"
        if not kernel_js.is_file():
            return False
        try:
            text = kernel_js.read_text(encoding="utf-8")
        except Exception:
            return False
        if "solivaga-pic-grace-fix" in text:
            return False
        old_timeout = (
            "const DEFAULT_TIMEOUT_MS = 2e3;\n"
            "/** 轮询间隔（毫秒）。 */\n"
            "const DEFAULT_INTERVAL_MS = 250;"
        )
        new_timeout = (
            "/* solivaga-pic-grace-fix: wait per-picElement for non-empty downloaded files (6s max) */\n"
            "const DEFAULT_TIMEOUT_MS = 6e3;\n"
            "/** 轮询间隔（毫秒）。 */\n"
            "const DEFAULT_INTERVAL_MS = 200;"
        )
        old_pending = (
            "function hasPendingPicPaths(msgs) {\n"
            "\tconst candidates = collectCandidates(msgs);\n"
            "\treturn candidates.length > 0 && !candidates.some((path) => existsSync(path));\n"
            "}"
        )
        new_pending = (
            "function _solivagaPicReady(path) {\n"
            "\ttry {\n"
            "\t\tconst st = statSync(path, { throwIfNoEntry: false });\n"
            "\t\treturn st?.isFile() === true && st.size > 0;\n"
            "\t} catch {\n"
            "\t\treturn false;\n"
            "\t}\n"
            "}\n"
            "function hasPendingPicPaths(msgs) {\n"
            "\tfor (const msg of msgs) for (const element of msg.elements ?? []) {\n"
            "\t\tif (element.elementType !== ElementType.PIC || element.picElement == null) continue;\n"
            "\t\tconst cands = picLocalCandidates(element.picElement);\n"
            "\t\tif (cands.length > 0 && !cands.some(_solivagaPicReady)) return true;\n"
            "\t}\n"
            "\treturn false;\n"
            "}"
        )
        if old_timeout not in text or old_pending not in text:
            return False
        patched = text.replace(old_timeout, new_timeout, 1).replace(old_pending, new_pending, 1)
        try:
            atomic_write_text(kernel_js, patched)
            return True
        except Exception:
            return False

    @staticmethod
    def ensure_kernel_qr_fallback_patch(root: Path | None) -> bool:
        """Idempotently fix @napuketto/kernel v1.0.1 `loginQuickFirst` so non-network rejections fall back to QR.

        Preserves throwing on transient `LOGIN_NETWORK` / `LOGIN_TIMEOUT` so boot-time network retries keep
        using quick-login, while `LOGIN_VERIFICATION_REQUIRED` (`快速登录未获确认`), `LOGIN_REJECTED`, and
        `NOT_FOUND`/`NOT_LOGIN` fall back cleanly to `loginByQr` in-process instead of crashing with rc=1.
        """
        if root is None:
            return False
        kernel_js = root / "node_modules" / "@napuketto" / "kernel" / "dist" / "index.mjs"
        if not kernel_js.is_file():
            return False
        try:
            text = kernel_js.read_text(encoding="utf-8")
        except Exception:
            return False
        if "solivaga-qr-fallback-fix" in text:
            return False
        old_line = '\t\t\tif (opts.qrFallback !== true || !(err instanceof LoginFailure) || err.reason !== "LOGIN_NO_HISTORY") throw err;'
        new_line = (
            '\t\t\t/* solivaga-qr-fallback-fix: fall back to QR on non-network quick-login rejection/missing-history */\n'
            '\t\t\tconst _canQr = (err instanceof LoginFailure && (err.reason === "LOGIN_NO_HISTORY" || err.reason === "LOGIN_VERIFICATION_REQUIRED" || err.reason === "LOGIN_REJECTED")) || (err?.code === "NOT_FOUND" || err?.code === "NOT_LOGIN");\n'
            '\t\t\tif (opts.qrFallback !== true || !_canQr) throw err;'
        )
        if old_line not in text:
            return False
        patched = text.replace(old_line, new_line, 1)
        try:
            atomic_write_text(kernel_js, patched)
            return True
        except Exception:
            return False

    @classmethod
    def ensure_kernel_patches(cls, root: Path | None) -> tuple[bool, list[str]]:
        """Apply all idempotent Solivaga compatibility patches to `@napuketto/kernel`."""
        reasons: list[str] = []
        if cls.ensure_kernel_reply_patch(root):
            reasons.append("引用消息解析")
        if cls.ensure_kernel_pic_grace_patch(root):
            reasons.append("入站图片落盘等待")
        if cls.ensure_kernel_qr_fallback_patch(root):
            reasons.append("登录自动回退扫码")
        return bool(reasons), reasons

    def ensure_config(self, root: Path | None = None, *, validate: bool = False) -> Path:
        if root is None:
            root, entry = self._install_root_and_entry()
        else:
            entry = self._cli_entry_for_root(root)
        droot = self.data_root(root)
        droot.mkdir(parents=True, exist_ok=True)
        toml_path = droot / "napuketto.toml"
        content = self.render_toml(root)
        atomic_write_text(toml_path, content)
        if validate and entry is not None:
            node_exe, ver_str, node_ok = self.resolve_node(root)
            if not node_ok:
                raise RuntimeError(
                    f"需要 Node.js >= 24.11 才能运行 Napuketto（当前检测：{ver_str or '未找到 Node'}）"
                )
            env = {**os.environ, "NAPUKETTO_CONFIG": str(toml_path)}
            res = subprocess.run(
                [node_exe, str(entry), "-d", str(droot), "config", "validate", "--config", str(toml_path)],
                cwd=str(root or droot),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                creationflags=_CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            if res.returncode != 0:
                detail = ((res.stderr or "") + "\n" + (res.stdout or "")).strip()
                raise RuntimeError(f"Napuketto 配置校验失败 (rc={res.returncode}): {detail[:260]}")
        return toml_path

    # ------------------------------------------------------------ runtime, QR & health

    def _read_runtime_processes(self, droot: Path, uin: str) -> dict[str, Any]:
        sup = _read_json(droot / "supervisor.json")
        sup_pid = int(sup.get("pid") or 0) if sup else 0
        sup_alive = _pid_alive(sup_pid)

        acct_pid = 0
        acct_alive = False
        self_host_pid = 0
        self_host_alive = False
        acct_uin = uin
        acct_entries: list[Path] = []
        if uin and (droot / uin / "runtime.json").is_file():
            acct_entries.append(droot / uin / "runtime.json")
        elif droot.is_dir():
            for child in sorted(droot.iterdir()):
                if child.is_dir() and (child / "runtime.json").is_file():
                    acct_entries.append(child / "runtime.json")
        for rt_file in acct_entries:
            rt = _read_json(rt_file)
            pid = int(rt.get("pid") or 0)
            sh_pid = int(rt.get("selfHostPid") or 0)
            status = str(rt.get("status") or "")
            pid_ok = _pid_alive(pid)
            sh_ok = _pid_alive(sh_pid)
            if (status == "running" and pid_ok) or sh_ok:
                acct_pid = pid
                acct_alive = pid_ok
                self_host_pid = sh_pid
                self_host_alive = sh_ok
                acct_uin = str(rt.get("uin") or rt_file.parent.name)
                break
            if not acct_pid and pid > 0:
                acct_pid = pid
                acct_uin = str(rt.get("uin") or rt_file.parent.name)
            if not self_host_pid and sh_pid > 0:
                self_host_pid = sh_pid

        return {
            "supervisor_pid": sup_pid,
            "supervisor_alive": sup_alive,
            "account_pid": acct_pid,
            "account_alive": acct_alive,
            "self_host_pid": self_host_pid,
            "self_host_alive": self_host_alive,
            "account_uin": acct_uin,
            "serve_pid": acct_pid or self_host_pid or sup_pid,
            "serve_alive": bool(acct_alive or self_host_alive or sup_alive or self.has_owned_process()),
        }

    def _onebot_http_health(self, http_port: int, ws_port: int, token: str = "") -> dict[str, Any] | None:
        if not _port_open(_ENGINE_HOST, http_port):
            return None
        try:
            import httpx

            headers: dict[str, str] = {}
            if token:
                headers["Authorization"] = f"Bearer {token}"
            base = f"http://{_ENGINE_HOST}:{int(http_port)}"
            with httpx.Client(trust_env=False, timeout=2.5, headers=headers) as client:
                r_stat = client.post(f"{base}/get_status", json={})
                if r_stat.status_code != 200:
                    return None
                stat_j = r_stat.json()
                if not isinstance(stat_j, dict) or stat_j.get("status") != "ok":
                    return None
                stat_d = stat_j.get("data") if isinstance(stat_j.get("data"), dict) else {}

                self_uid = 0
                self_nick = ""
                try:
                    r_login = client.post(f"{base}/get_login_info", json={})
                    if r_login.status_code == 200:
                        ld = (r_login.json() or {}).get("data") or {}
                        self_uid = ld.get("user_id") or 0
                        self_nick = str(ld.get("nickname") or "")
                except Exception:
                    pass

                app_name = "napuketto"
                app_ver = ""
                try:
                    r_ver = client.post(f"{base}/get_version_info", json={})
                    if r_ver.status_code == 200:
                        vd = (r_ver.json() or {}).get("data") or {}
                        app_name = str(vd.get("app_name") or app_name)
                        app_ver = str(vd.get("app_version") or "")
                except Exception:
                    pass

            ws_ready = _port_open(_ENGINE_HOST, ws_port)
            online = bool(stat_d.get("online", True)) and bool(stat_d.get("good", True)) and ws_ready
            return {
                "ok": True,
                "backend": "napuketto",
                "app_name": app_name,
                "version": app_ver,
                "online": online,
                "httpPort": int(http_port),
                "wsPort": int(ws_port),
                "self": {
                    "user_id": self_uid,
                    "nickname": self_nick,
                },
            }
        except Exception:
            return None

    def _find_qr_png(self, droot: Path, uin: str) -> Path | None:
        if uin:
            # Strict account isolation: when a specific UIN is configured, NEVER fall back
            # to another account's subdirectory (prevents displaying a different account's QR).
            cand = droot / uin / "cache" / "qr" / "qrcode.png"
            try:
                if cand.is_file() and cand.stat().st_size > 100:
                    return cand
            except Exception:
                return None
            return None
        if not droot.is_dir():
            return None
        best: tuple[float, Path] | None = None
        for child in droot.iterdir():
            if not child.is_dir():
                continue
            cand = child / "cache" / "qr" / "qrcode.png"
            try:
                if cand.is_file() and cand.stat().st_size > 100:
                    mt = cand.stat().st_mtime
                    if best is None or mt > best[0]:
                        best = (mt, cand)
            except Exception:
                continue
        return best[1] if best is not None else None

    def _extract_qr_url_from_logs(self, droot: Path, uin: str) -> str:
        log_files: list[Path] = []
        if uin:
            log_files.extend([
                droot / uin / "logs" / "napuketto.log",
                droot / uin / "napuketto-boot.log",
            ])
        log_files.append(droot / "soulflow-launch.log")
        for lp in log_files:
            if not lp.is_file():
                continue
            try:
                with lp.open("rb") as fh:
                    fh.seek(0, os.SEEK_END)
                    size = fh.tell()
                    fh.seek(max(0, size - 16384))
                    tail = fh.read().decode("utf-8", errors="ignore")
                found = ""
                for line in tail.splitlines():
                    m = _QR_URL_RE.search(line) or _QQ_QR_URL_RE.search(line)
                    if m:
                        found = m.group(1).strip()
                if found:
                    return found
            except Exception:
                continue
        return ""

    def qr_info(self, *, _procs: dict[str, Any] | None = None) -> dict[str, Any]:
        root, _ = self._install_root_and_entry()
        droot = self.data_root(root)
        uin = self.effective_qq_uin()
        procs = _procs if _procs is not None else self._read_runtime_processes(droot, uin)

        qr_path = self._find_qr_png(droot, uin)
        has_png = False
        qr_mtime = 0.0
        if qr_path is not None:
            try:
                if qr_path.is_file() and qr_path.stat().st_size > 100:
                    has_png = True
                    qr_mtime = qr_path.stat().st_mtime
            except Exception:
                pass

        try:
            ttl = float(getattr(self.cfg, "qr_ttl_sec", _QR_DEFAULT_TTL_SEC) or _QR_DEFAULT_TTL_SEC)
        except Exception:
            ttl = _QR_DEFAULT_TTL_SEC
        qr_age_sec = max(0, int(time.time() - qr_mtime)) if qr_mtime else 0
        qr_stale = bool(has_png and qr_mtime and qr_is_stale(qr_age_sec, ttl))
        qr_available = bool(has_png and not qr_stale)
        qr_url = self._extract_qr_url_from_logs(droot, uin) if qr_available else ""

        return {
            "qr_available": qr_available,
            "qr_stale": qr_stale,
            "qr_link_only": False,
            "qr_has_image": has_png,
            "qr_mtime": qr_mtime,
            "qr_age_sec": qr_age_sec,
            "qr_ttl_sec": int(ttl),
            "qr_url": qr_url,
            "qr_path": str(qr_path) if (qr_available and qr_path is not None) else "",
            "serve_pid": procs["serve_pid"],
            "serve_alive": procs["serve_alive"],
        }

    def _qq_running_pids(self) -> list[int]:
        if os.name != "nt":
            return []
        pids: list[int] = []
        try:
            out = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq QQ.exe", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=8,
                creationflags=_CREATE_NO_WINDOW,
            ).stdout
        except Exception:
            return pids
        for line in (out or "").splitlines():
            parts = [p.strip('"') for p in line.split('","')]
            if len(parts) >= 2 and parts[0].lower().startswith("qq.exe"):
                try:
                    pids.append(int(parts[1]))
                except ValueError:
                    continue
        return pids

    def _kill_qq(self, wait_sec: float = 10.0) -> None:
        if os.name != "nt":
            return
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/IM", "QQ.exe"],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=15,
                creationflags=_CREATE_NO_WINDOW,
            )
        except Exception:
            pass
        deadline = time.time() + wait_sec
        while time.time() < deadline:
            if not self._qq_running_pids():
                return
            time.sleep(0.4)

    # ------------------------------------------------------------ QQ artifact version & managed cache

    @staticmethod
    def _load_qq_releases(root: Path | None) -> dict[str, Any]:
        """Read `@napuketto/loader/releases.json` known QQ versions for current platform/arch."""
        empty = {"min_known": "", "recommended": "", "known_versions": []}
        if root is None:
            return empty
        plat, arch = _qq_platform_arch()
        for rel in (
            Path("node_modules") / "@napuketto" / "loader" / "releases.json",
            Path("packages") / "loader" / "releases.json",
        ):
            p = root / rel
            if not p.is_file():
                continue
            data = _read_json(p)
            known = data.get("known")
            if not isinstance(known, list):
                continue
            matched: list[tuple[tuple[int, int, int, int], str]] = []
            for item in known:
                if not isinstance(item, dict):
                    continue
                item_plat = str(item.get("platform") or "win32")
                item_arch = str(item.get("arch") or "x64")
                if item_plat != plat or item_arch != arch:
                    continue
                ver = str(item.get("version") or "").strip()
                parsed = parse_qq_version(ver)
                if parsed is not None:
                    matched.append((parsed, ver))
            if not matched:
                return empty
            matched.sort(key=lambda x: x[0])
            return {
                "min_known": matched[0][1],
                "recommended": matched[-1][1],
                "known_versions": [v for _, v in matched],
            }
        return empty

    @staticmethod
    def _valid_version_app_dir(app_dir: Path) -> bool:
        try:
            return (app_dir / "wrapper.node").is_file() and (app_dir / "major.node").is_file()
        except Exception:
            return False

    @classmethod
    def _read_app_package_version(cls, app_dir: Path) -> str:
        pkg = _read_json(app_dir / "package.json")
        ver = str(pkg.get("version") or "").strip()
        if not ver or parse_qq_version(ver) is None:
            return ""
        build = str(pkg.get("buildVersion") or "").strip()
        if "-" not in ver and build.isdigit():
            return f"{ver}-{build}"
        return ver

    @classmethod
    def _probe_versions_root(cls, root_dir: Path) -> tuple[str, Path] | None:
        """Scan `<root_dir>/versions/<ver>/resources/app/wrapper.node` descending by version."""
        versions_dir = root_dir / "versions"
        if not versions_dir.is_dir():
            return None
        cands: list[tuple[tuple[int, int, int, int], str, Path]] = []
        try:
            entries = list(versions_dir.iterdir())
        except Exception:
            return None
        for child in entries:
            if not child.is_dir():
                continue
            parsed = parse_qq_version(child.name)
            if parsed is None:
                continue
            app_dir = child / "resources" / "app"
            if cls._valid_version_app_dir(app_dir):
                cands.append((parsed, child.name, app_dir / "wrapper.node"))
        if not cands:
            return None
        cands.sort(key=lambda x: x[0], reverse=True)
        return cands[0][1], cands[0][2]

    @classmethod
    def _find_managed_qq_cache(cls, droot: Path) -> dict[str, Any]:
        """Locate highest valid Napuketto managed QQ cache under `<droot>/qq-files`."""
        cache_root = droot / "qq-files"
        empty = {"ready": False, "version": "", "dir": "", "wrapper_path": ""}
        if not cache_root.is_dir():
            return empty
        plat, arch = _qq_platform_arch()
        managed_parent = cache_root / f"{plat}-{arch}"
        cands: list[tuple[tuple[int, int, int, int], int, str, Path, Path]] = []
        for prio, parent, require_inv in ((1, managed_parent, True), (0, cache_root, False)):
            if not parent.is_dir():
                continue
            try:
                children = list(parent.iterdir())
            except Exception:
                continue
            for child in children:
                if not child.is_dir():
                    continue
                parsed = parse_qq_version(child.name)
                if parsed is None:
                    continue
                if require_inv and not (child / "runtime-inventory.sha256").is_file():
                    continue
                app_dir = child / "versions" / child.name / "resources" / "app"
                if cls._valid_version_app_dir(app_dir):
                    cands.append((parsed, prio, child.name, child, app_dir / "wrapper.node"))
        if not cands:
            return empty
        cands.sort(key=lambda x: (x[0], x[1]), reverse=True)
        _, _, ver, target_dir, wrapper = cands[0]
        return {
            "ready": True,
            "version": ver,
            "dir": str(target_dir),
            "wrapper_path": str(wrapper),
        }

    @staticmethod
    def _find_windows_qq_root() -> Path | None:
        """Mirror `@napuketto/loader`'s L1 Windows QQ install probe (registry -> common paths)."""
        if os.name != "nt":
            return None
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\QQ",
            ) as key:
                val, _ = winreg.QueryValueEx(key, "UninstallString")
            raw = str(val or "").strip()
            m = re.search(r'"([^"]+)"', raw)
            exe_str = m.group(1) if m else raw
            if exe_str:
                cand_dir = Path(exe_str).parent
                if (cand_dir / "QQ.exe").is_file():
                    return cand_dir
        except Exception:
            pass
        local_app = os.environ.get("LOCALAPPDATA", "")
        common = [
            Path(r"C:\Program Files\Tencent\QQNT"),
            Path(r"C:\Program Files (x86)\Tencent\QQNT"),
        ]
        if local_app:
            common.append(Path(local_app) / "Programs" / "Tencent" / "QQNT")
        for cand in common:
            try:
                if (cand / "QQ.exe").is_file():
                    return cand
            except Exception:
                continue
        return None

    @classmethod
    def _probe_local_qq_install(cls, explicit_qq_path: str = "") -> dict[str, Any]:
        """Probe either an explicit `qq_path` or the OS-installed desktop QQNT version."""
        empty = {"found": False, "version": "", "install_dir": "", "wrapper_path": ""}
        req = str(explicit_qq_path or "").strip()
        if req:
            p = Path(req)
            if p.name.lower() == "wrapper.node" and p.is_file():
                app_dir = p.parent
                ver_dir = app_dir.parent.parent
                ver = ver_dir.name if parse_qq_version(ver_dir.name) else cls._read_app_package_version(app_dir)
                return {
                    "found": cls._valid_version_app_dir(app_dir),
                    "version": ver,
                    "install_dir": str(ver_dir.parent.parent if ver_dir.parent.name == "versions" else ver_dir),
                    "wrapper_path": str(p),
                }
            root_dir = p if p.is_dir() else p.parent
            found = cls._probe_versions_root(root_dir)
            if found is not None:
                return {"found": True, "version": found[0], "install_dir": str(root_dir), "wrapper_path": str(found[1])}
            flat_app = root_dir / "resources" / "app"
            if cls._valid_version_app_dir(flat_app):
                return {
                    "found": True,
                    "version": cls._read_app_package_version(flat_app),
                    "install_dir": str(root_dir),
                    "wrapper_path": str(flat_app / "wrapper.node"),
                }
            return empty

        if os.name == "nt":
            win_root = cls._find_windows_qq_root()
            if win_root is None:
                return empty
            found = cls._probe_versions_root(win_root)
            if found is None:
                return empty
            return {"found": True, "version": found[0], "install_dir": str(win_root), "wrapper_path": str(found[1])}

        if sys.platform.startswith("linux"):
            linux_root = Path(os.environ.get("NAPUKETTO_QQ_DIR") or "/opt/QQ")
            flat_app = linux_root / "resources" / "app"
            if cls._valid_version_app_dir(flat_app):
                return {
                    "found": True,
                    "version": cls._read_app_package_version(flat_app),
                    "install_dir": str(linux_root),
                    "wrapper_path": str(flat_app / "wrapper.node"),
                }
        return empty

    def _inspect_qq_artifact(self, root: Path | None, droot: Path) -> dict[str, Any]:
        """Resolve which QQ artifact Napuketto will use and classify version compatibility."""
        explicit_qq_path = str(getattr(self.cfg, "qq_path", "") or "").strip()
        use_managed_qq = bool(getattr(self.cfg, "use_managed_qq", False))
        releases = self._load_qq_releases(root)
        min_known = releases["min_known"]
        recommended = releases["recommended"]
        managed = self._find_managed_qq_cache(droot)
        local = self._probe_local_qq_install(explicit_qq_path)

        source = "none"
        active_version = ""
        active_dir = ""
        env_qq_files = ""

        local_v = parse_qq_version(local["version"]) if local["found"] else None
        managed_v = parse_qq_version(managed["version"]) if managed["ready"] else None
        min_v = parse_qq_version(min_known)
        rec_v = parse_qq_version(recommended)

        # Auto-isolate with managed cache whenever it is explicitly enabled OR strictly newer/more compatible than local QQ
        managed_preferred = bool(
            managed["ready"]
            and (
                use_managed_qq
                or not local["found"]
                or (local_v is not None and min_v is not None and local_v < min_v)
                or (local_v is not None and managed_v is not None and managed_v > local_v)
            )
        )

        if explicit_qq_path:
            source = "explicit"
            active_version = local["version"]
            active_dir = local["install_dir"] or explicit_qq_path
        elif managed_preferred:
            source = "managed"
            active_version = managed["version"]
            active_dir = managed["dir"]
            env_qq_files = managed["dir"]
        elif use_managed_qq:
            source = "managed_missing"
        elif local["found"]:
            source = "local"
            active_version = local["version"]
            active_dir = local["install_dir"]

        cur_v = parse_qq_version(active_version)

        status = "ok"
        message = ""
        if source == "managed_missing":
            status = "managed_missing"
            message = "已开启「使用受管新版 QQ 构件」，但尚未下载缓存；请先点击「下载推荐 QQ 构件」。"
        elif source == "none":
            status = "missing"
            message = (
                f"未检测到本机 QQ 构件；可点击「下载推荐 QQ 构件」预拉取 {recommended or '官方新版'}，"
                "或由 Napuketto 首次启动时自动下载。"
            )
        elif cur_v is not None and min_v is not None and cur_v < min_v:
            status = "outdated"
            message = (
                f"检测到本机桌面 QQ 版本 ({active_version}) 低于兼容要求 ({min_known})，"
                f"启动 QQ 时将自动准备内置兼容组件 ({recommended}) 隔离运行（不影响本机 QQ）。"
            )
        elif cur_v is not None and rec_v is not None and cur_v < rec_v:
            status = "behind"
            message = (
                f"当前 QQ 构件为 {active_version}（推荐最新 {recommended}）；"
                "若登录异常可升级桌面 QQ 或切换到受管新版构件。"
            )
        elif active_version:
            src_label = "受管隔离缓存" if source == "managed" else ("手动路径" if source == "explicit" else "本机桌面 QQ")
            message = f"QQ 构件 {active_version}（{src_label}）处于推荐兼容范围。"

        return {
            "status": status,
            "source": source,
            "active_version": active_version,
            "active_dir": active_dir,
            "env_qq_files": env_qq_files,
            "local_found": bool(local["found"]) if not explicit_qq_path else False,
            "local_version": local["version"] if not explicit_qq_path else "",
            "managed_ready": bool(managed["ready"]),
            "managed_version": managed["version"],
            "managed_dir": managed["dir"],
            "min_known_version": min_known,
            "recommended_version": recommended,
            "use_managed_qq": use_managed_qq,
            "explicit_qq_path": explicit_qq_path,
            "message": message,
        }

    def qq_update_status(self) -> dict[str, Any]:
        with self._qq_update_lock:
            return dict(self._qq_update_state)

    def start_qq_update(self, *, enable_after: bool = True) -> dict[str, Any]:
        """Launch `napuketto qq update` in a background thread to download & extract the recommended QQ artifact."""
        root, entry = self._install_root_and_entry()
        if root is None or entry is None:
            raise RuntimeError("未找到 Napuketto (@napuketto/cli) 安装目录，请先安装或配置 install_dir")
        node_exe, node_ver, node_ok = self.resolve_node(root)
        if not node_ok:
            raise RuntimeError(
                f"需要 Node.js >= 24.11.0 才能下载 QQ 构件（当前：{node_ver or '未检测到 Node'}）"
            )
        droot = self.data_root(root)
        droot.mkdir(parents=True, exist_ok=True)

        with self._qq_update_lock:
            if self._qq_update_state.get("running"):
                return {"already_running": True, "qq_update": dict(self._qq_update_state)}
            self._qq_update_state = {
                "running": True,
                "status": "running",
                "stage": "正在启动官方 QQ 构件下载与校验（约 313 MB，请耐心等待）…",
                "version": "",
                "dir": "",
                "error": "",
                "started_at": time.time(),
                "finished_at": 0.0,
                "auto_enabled": False,
            }

        cmd = [node_exe, str(entry), "-d", str(droot), "qq", "update"]
        env = dict(os.environ)
        env["NAPUKETTO_NO_BANNER"] = "1"

        def _worker() -> None:
            tail_lines: list[str] = []
            proc: subprocess.Popen[str] | None = None
            try:
                popen_kwargs: dict[str, Any] = {
                    "cwd": str(root),
                    "env": env,
                    "stdin": subprocess.DEVNULL,
                    "stdout": subprocess.PIPE,
                    "stderr": subprocess.STDOUT,
                    "text": True,
                    "encoding": "utf-8",
                    "errors": "replace",
                }
                if os.name == "nt":
                    popen_kwargs["creationflags"] = _CREATE_NO_WINDOW
                proc = subprocess.Popen(cmd, **popen_kwargs)
                deadline = time.time() + 600.0
                assert proc.stdout is not None
                for raw_line in proc.stdout:
                    line = raw_line.strip()
                    if line:
                        tail_lines.append(line)
                        if len(tail_lines) > 30:
                            tail_lines.pop(0)
                        with self._qq_update_lock:
                            self._qq_update_state["stage"] = line[:200]
                    if time.time() > deadline:
                        proc.kill()
                        raise TimeoutError("下载或解包 QQ 构件超时（超过 10 分钟），请检查网络连接后重试")
                rc = proc.wait(timeout=15)
                if rc != 0:
                    err_txt = "\n".join(tail_lines[-6:]) or f"napuketto qq update 退出码 {rc}"
                    raise RuntimeError(err_txt[:400])

                managed = self._find_managed_qq_cache(droot)
                if not managed.get("ready"):
                    raise RuntimeError("napuketto qq update 已结束，但未在受管缓存目录检测到完整的 QQ 构件")

                auto_enabled = False
                if enable_after:
                    try:
                        next_cfg = self.config.app.model_copy(deep=True)
                        next_cfg.plugins.napuketto.use_managed_qq = True
                        self.config.save_app(next_cfg)
                        auto_enabled = True
                    except Exception:
                        auto_enabled = False

                ver = managed["version"]
                with self._qq_update_lock:
                    self._qq_update_state.update({
                        "running": False,
                        "status": "done",
                        "stage": (
                            f"已就绪：推荐 QQ 构件 {ver}"
                            + ("（已自动开启隔离模式，不影响本机桌面 QQ）" if auto_enabled else "")
                        ),
                        "version": ver,
                        "dir": managed["dir"],
                        "error": "",
                        "finished_at": time.time(),
                        "auto_enabled": auto_enabled,
                    })
            except Exception as exc:
                if proc is not None and proc.poll() is None:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                with self._qq_update_lock:
                    self._qq_update_state.update({
                        "running": False,
                        "status": "error",
                        "stage": "下载或解包失败",
                        "error": str(exc)[:400],
                        "finished_at": time.time(),
                    })

        t = threading.Thread(target=_worker, name="napuketto-qq-update", daemon=True)
        t.start()
        return {"already_running": False, "qq_update": self.qq_update_status()}

    async def start_qq_update_async(self, *, enable_after: bool = True) -> dict[str, Any]:
        return await asyncio.to_thread(self.start_qq_update, enable_after=enable_after)

    def detect(self) -> dict[str, Any]:
        root, entry = self._install_root_and_entry()
        installed = root is not None and entry is not None
        droot = self.data_root(root)
        node_exe, node_ver, node_ok = self.resolve_node(root)
        http_port, ws_port = self.ports()
        uin = self.effective_qq_uin()
        uin_valid = is_valid_qq_uin(uin)
        version = self._cli_version(root)
        token = self.read_token()
        procs = self._read_runtime_processes(droot, uin)
        qr = self.qr_info(_procs=procs)
        qq_art = self._inspect_qq_artifact(root, droot)
        qq_upd = self.qq_update_status()

        info: dict[str, Any] = {
            "installed": installed,
            "backend": "napuketto",
            "license": "MIT",
            "version": version,
            "install_dir": str(root) if root is not None else "",
            "data_dir": str(droot),
            "cli_entry": str(entry) if entry is not None else "",
            "node_path": node_exe,
            "node_version": node_ver,
            "node_ok": node_ok,
            "qq_uin_set": bool(uin),
            "qq_uin_valid": uin_valid,
            "qq_uin_masked": mask_account(uin) if uin else "",
            "port": ws_port,
            "http_port": http_port,
            "ws_url": f"ws://{_ENGINE_HOST}:{ws_port}",
            "engine_online": False,
            "engine": None,
            "manage_lifecycle": bool(getattr(self.cfg, "manage_lifecycle", True)),
            "use_managed_qq": bool(getattr(self.cfg, "use_managed_qq", False)),
            "qq_artifact": {k: v for k, v in qq_art.items() if k != "env_qq_files"},
            "qq_update": qq_upd,
            "token_present": bool(token),
            "onebot_mode": self.config.app.onebot.connection_mode,
            "onebot_ws_url": self.config.app.onebot.ws_url,
            "qr_available": qr["qr_available"],
            "qr_stale": qr["qr_stale"],
            "qr_link_only": False,
            "qr_age_sec": qr["qr_age_sec"],
            "qr_ttl_sec": qr["qr_ttl_sec"],
            "qr_url": qr["qr_url"],
            "serve_pid": procs["serve_pid"],
            "serve_alive": procs["serve_alive"],
            "login_phase": "stopped",
            "desktop_qq_running": bool(self._qq_running_pids()),
            "issues": [],
        }

        if not installed:
            info["issues"].append(
                "未找到 Napuketto (@napuketto/cli) 安装目录：可在 user_data/napuketto 下执行 "
                "`npm install @napuketto/cli`，或设置环境变量 NAPUKETTO_HOME / 配置 plugins.napuketto.install_dir。"
            )
        if not node_ok:
            if node_exe:
                info["issues"].append(f"当前 Node.js 版本为 {node_ver or '未知'}，Napuketto 要求 Node.js >= 24.11.0。")
            else:
                info["issues"].append("未检测到 Node.js (>= 24.11.0)，请安装 Node.js 24+ 并在设置中指定路径或加入 PATH。")
        if not uin_valid:
            info["issues"].append("尚未填写有效的 Bot QQ 号（5~11 位真实数字 QQ 号）；请先填写并保存后再启动。")
        if qq_art["status"] == "outdated" and qq_art.get("message"):
            info["issues"].append(qq_art["message"])

        health = self._onebot_http_health(http_port, ws_port, token)
        if health and health.get("ok"):
            info["engine_online"] = True
            info["login_phase"] = "online" if health.get("online") else "connecting"
            raw_self = dict(health.get("self") or {})
            raw_uid = str(raw_self.pop("user_id", "") or "")
            if raw_uid and raw_uid != "0":
                raw_self["user_id_masked"] = mask_account(raw_uid)
            info["engine"] = {
                "pid": procs["serve_pid"] or None,
                "online": bool(health.get("online")),
                "version": str(health.get("version") or version),
                "app_name": str(health.get("app_name") or "napuketto"),
                "self": raw_self,
            }
        else:
            if procs["serve_alive"] and qr["qr_available"]:
                info["login_phase"] = "waiting_qr"
                info["issues"].append(
                    "Napuketto 已启动并在等待扫码登录：请用手机 QQ 扫描下方二维码（注意同号不可与桌面 QQ 同时在线）。"
                )
            elif procs["serve_alive"] and qr["qr_stale"]:
                info["login_phase"] = "qr_expired"
                info["issues"].append(
                    f"二维码已过期（{qr['qr_age_sec']} 秒前生成），请稍等自动换码或点「启动 Napuketto」重新拉起。"
                )
            elif procs["serve_alive"]:
                info["login_phase"] = "starting"
                info["issues"].append("Napuketto 正在初始化 QQ 运行环境与登录态，请稍候几秒刷新。")
            elif installed and node_ok and uin_valid:
                info["login_phase"] = "stopped"
                info["issues"].append(f"Napuketto (:{ws_port}) 尚未运行：点击「启动 Napuketto」即可后台拉起。")

        return info

    # ------------------------------------------------------------ doctor & lifecycle

    @staticmethod
    def _mask_uins_in_text(text: str, raw_uin: str) -> str:
        out = str(text or "")
        if raw_uin and raw_uin in out:
            out = out.replace(raw_uin, mask_account(raw_uin))
        return out

    def doctor(self) -> dict[str, Any]:
        root, entry = self._install_root_and_entry()
        if root is None or entry is None:
            return {
                "ok": False,
                "status": "fail",
                "summary": {"pass": 0, "warn": 0, "fail": 1},
                "checks": [
                    {
                        "group": "install",
                        "id": "napuketto-cli",
                        "status": "fail",
                        "message": "未找到 @napuketto/cli 安装目录",
                    }
                ],
            }
        node_exe, node_ver, node_ok = self.resolve_node(root)
        if not node_ok:
            return {
                "ok": False,
                "status": "fail",
                "summary": {"pass": 0, "warn": 0, "fail": 1},
                "checks": [
                    {
                        "group": "runtime",
                        "id": "node-version",
                        "status": "fail",
                        "message": f"需要 Node.js >= 24.11.0（当前：{node_ver or '未检测到'}）",
                    }
                ],
            }
        droot = self.data_root(root)
        uin = self.effective_qq_uin()
        toml_path = self.config_path(root)
        if is_valid_qq_uin(uin):
            try:
                toml_path = self.ensure_config(root, validate=False)
            except Exception:
                pass
        cmd = [node_exe, str(entry), "-d", str(droot)]
        qq_path = str(getattr(self.cfg, "qq_path", "") or "").strip()
        qq_art = self._inspect_qq_artifact(root, droot)
        env = dict(os.environ)
        if qq_path:
            cmd.extend(["--qq-path", qq_path])
            env.pop("NAPUKETTO_QQ_FILES", None)
        elif qq_art.get("env_qq_files"):
            env["NAPUKETTO_QQ_FILES"] = str(qq_art["env_qq_files"])
        else:
            env.pop("NAPUKETTO_QQ_FILES", None)
        cmd.extend(["doctor", "--json"])
        if toml_path.is_file():
            env["NAPUKETTO_CONFIG"] = str(toml_path)
        proc = subprocess.run(
            cmd,
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=25,
            creationflags=_CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        raw_out = (proc.stdout or "").strip()
        parsed: dict[str, Any] = {}
        try:
            parsed = json.loads(raw_out) if raw_out else {}
        except Exception:
            # Try to locate JSON object if prefixed by banner lines
            idx = raw_out.find("{")
            if idx >= 0:
                try:
                    parsed = json.loads(raw_out[idx:])
                except Exception:
                    parsed = {}
        if not isinstance(parsed, dict) or "checks" not in parsed:
            err_msg = self._mask_uins_in_text(((proc.stderr or "") + " " + raw_out).strip()[:300], uin)
            return {
                "ok": False,
                "status": "fail",
                "summary": {"pass": 0, "warn": 0, "fail": 1},
                "checks": [{"group": "doctor", "id": "parse", "status": "fail", "message": err_msg or "doctor 无输出"}],
            }
        checks = []
        for item in parsed.get("checks") or []:
            if not isinstance(item, dict):
                continue
            checks.append({
                "group": str(item.get("group") or ""),
                "id": str(item.get("id") or ""),
                "status": str(item.get("status") or ""),
                "message": self._mask_uins_in_text(str(item.get("message") or ""), uin),
            })
        summary = dict(parsed.get("summary") or {})
        doc_status = str(parsed.get("status") or "unknown")
        if qq_art["status"] in ("outdated", "managed_missing", "behind") and qq_art.get("message"):
            checks.append({
                "group": "qq",
                "id": "qq-version-compat",
                "status": "warn",
                "message": qq_art["message"],
            })
            summary["warn"] = int(summary.get("warn") or 0) + 1
            if doc_status == "pass":
                doc_status = "warn"
        return {
            "ok": doc_status != "fail",
            "status": doc_status,
            "summary": summary,
            "checks": checks,
            "qq_artifact": {k: v for k, v in qq_art.items() if k != "env_qq_files"},
        }

    def needs_reconcile(self) -> tuple[bool, str]:
        """Detect whether a running Napuketto process has drifted from Solivaga's current config or kernel patch.

        Used on app startup / after hot-update so the user never has to manually stop & restart Napuketto
        when a new version updates `napuketto.toml` (e.g., `nativeMediaPatch = true`) or kernel patches.
        """
        root, entry = self._install_root_and_entry()
        if root is None or entry is None:
            return False, ""
        _, _, node_ok = self.resolve_node(root)
        if not node_ok or not is_valid_qq_uin(self.effective_qq_uin()):
            return False, ""
        patched, reasons = self.ensure_kernel_patches(root)
        if patched:
            return True, f"内置 QQ 引擎补丁已更新（{'、'.join(reasons)}）"
        toml_p = self.config_path(root)
        try:
            desired = self.render_toml(root).replace("\r\n", "\n").strip()
        except Exception:
            return False, ""
        if not toml_p.is_file():
            return True, "内置 QQ 引擎配置缺失"
        try:
            current = toml_p.read_text(encoding="utf-8").replace("\r\n", "\n").strip()
        except Exception:
            return True, "内置 QQ 引擎配置不可读"
        if current != desired:
            return True, "内置 QQ 引擎配置已同步更新"
        return False, ""

    def _run_qq_update_sync(self, root: Path, droot: Path, node_exe: str, entry: Path, *, enable_after: bool = True) -> dict[str, Any]:
        """Synchronously download & extract Napuketto's recommended QQ artifact, updating live progress state."""
        droot.mkdir(parents=True, exist_ok=True)
        with self._qq_update_lock:
            self._qq_update_state = {
                "running": True,
                "status": "running",
                "stage": "检测到本机 QQ 版本偏旧，正在自动准备兼容运行组件（约 313 MB，仅首次需要）…",
                "version": "",
                "dir": "",
                "error": "",
                "started_at": time.time(),
                "finished_at": 0.0,
                "auto_enabled": False,
            }
        cmd = [node_exe, str(entry), "-d", str(droot), "qq", "update"]
        env = dict(os.environ)
        env["NAPUKETTO_NO_BANNER"] = "1"
        tail_lines: list[str] = []
        proc: subprocess.Popen[str] | None = None
        try:
            popen_kwargs: dict[str, Any] = {
                "cwd": str(root),
                "env": env,
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.STDOUT,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
            }
            if os.name == "nt":
                popen_kwargs["creationflags"] = _CREATE_NO_WINDOW
            proc = subprocess.Popen(cmd, **popen_kwargs)
            deadline = time.time() + 600.0
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if line:
                    tail_lines.append(line)
                    if len(tail_lines) > 30:
                        tail_lines.pop(0)
                    with self._qq_update_lock:
                        self._qq_update_state["stage"] = line[:200]
                if time.time() > deadline:
                    proc.kill()
                    raise TimeoutError("准备兼容 QQ 运行组件超时（超过 10 分钟），请检查网络后重试")
            rc = proc.wait(timeout=15)
            if rc != 0:
                err_txt = "\n".join(tail_lines[-6:]) or f"napuketto qq update 退出码 {rc}"
                raise RuntimeError(err_txt[:400])
            managed = self._find_managed_qq_cache(droot)
            if not managed.get("ready"):
                raise RuntimeError("兼容 QQ 组件下载结束但未检测到完整缓存")
            auto_enabled = False
            if enable_after:
                try:
                    next_cfg = self.config.app.model_copy(deep=True)
                    next_cfg.plugins.napuketto.use_managed_qq = True
                    self.config.save_app(next_cfg)
                    auto_enabled = True
                except Exception:
                    auto_enabled = False
            ver = managed["version"]
            with self._qq_update_lock:
                self._qq_update_state.update({
                    "running": False,
                    "status": "done",
                    "stage": f"兼容 QQ 组件 {ver} 已就绪",
                    "version": ver,
                    "dir": managed["dir"],
                    "error": "",
                    "finished_at": time.time(),
                    "auto_enabled": auto_enabled,
                })
            return managed
        except Exception as exc:
            if proc is not None and proc.poll() is None:
                try:
                    proc.kill()
                except Exception:
                    pass
            with self._qq_update_lock:
                self._qq_update_state.update({
                    "running": False,
                    "status": "error",
                    "stage": "准备兼容 QQ 组件失败",
                    "error": str(exc)[:400],
                    "finished_at": time.time(),
                })
            raise

    def stop(self) -> dict[str, Any]:
        root, entry = self._install_root_and_entry()
        droot = self.data_root(root)
        uin = self.effective_qq_uin()
        if root is None or entry is None:
            procs = self._read_runtime_processes(droot, uin)
            alive = bool(procs.get("serve_alive") or procs.get("qq_alive"))
            return {
                "ok": not alive,
                "backend": "napuketto",
                "stopped": not alive,
                "error": "未找到 Napuketto 安装目录" if alive else "",
                "detail": "未安装 Napuketto（无运行中进程）" if not alive else "进程仍在运行但缺少 CLI 入口",
            }
        node_exe, node_ver, node_ok = self.resolve_node(root)
        if not node_exe or not node_ok:
            procs = self._read_runtime_processes(droot, uin)
            alive = bool(procs.get("serve_alive") or procs.get("qq_alive"))
            return {
                "ok": False,
                "backend": "napuketto",
                "stopped": not alive,
                "error": f"未检测到可用 Node.js >= 24.11（当前：{node_ver or '未安装'}）",
            }

        env = dict(os.environ)
        toml_p = self.config_path(root)
        if toml_p.is_file():
            env["NAPUKETTO_CONFIG"] = str(toml_p)
        rc: int | None = None
        err = ""
        combined = ""
        try:
            cp = subprocess.run(
                [node_exe, str(entry), "--no-interactive", "-d", str(droot), "stop"],
                cwd=str(root),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
                creationflags=_CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            rc = int(cp.returncode)
            combined = ((cp.stderr or "") + "\n" + (cp.stdout or "")).strip()
            if rc != 0:
                err = self._mask_uins_in_text(combined[:400], uin) or f"napuketto stop exit={rc}"
        except subprocess.TimeoutExpired:
            err = "napuketto stop 执行超时 (20s)"
        except Exception as exc:
            err = f"napuketto stop 执行异常：{type(exc).__name__}: {exc}"

        procs_after = self._read_runtime_processes(droot, uin)
        still_alive = bool(
            procs_after.get("serve_alive")
            or procs_after.get("qq_alive")
            or procs_after.get("supervisor_alive")
            or procs_after.get("self_host_alive")
        )
        # If CLI graceful stop succeeded (rc==0) or left our own managed child/recorded PIDs lingering,
        # cleanly terminate the owned/recorded process tree so no zombie process survives stop().
        if still_alive and (rc == 0 or self.has_owned_process()):
            time.sleep(0.6)
            for stray_pid in {
                int(self._proc.pid) if self._proc is not None and self.has_owned_process() else 0,
                int(procs_after.get("supervisor_pid") or 0),
                int(procs_after.get("account_pid") or 0),
                int(procs_after.get("self_host_pid") or 0),
            }:
                if stray_pid > 0 and _pid_alive(stray_pid):
                    self._force_kill_pid(stray_pid)
            time.sleep(0.3)
            procs_after = self._read_runtime_processes(droot, uin)
            still_alive = bool(
                procs_after.get("serve_alive")
                or procs_after.get("qq_alive")
                or procs_after.get("supervisor_alive")
                or procs_after.get("self_host_alive")
            )
        if not still_alive:
            self._proc = None
        already_stopped_msg = any(tok in combined.lower() for tok in ("not running", "no running", "already stopped")) or ("未运行" in combined)
        ok = (not still_alive) and (not err or (rc not in (None, 0) and already_stopped_msg))
        res: dict[str, Any] = {
            "ok": ok,
            "backend": "napuketto",
            "stopped": not still_alive,
            "returncode": rc,
        }
        if not ok:
            res["error"] = err or "Napuketto 进程仍在运行"
        return res

    _QUICK_RETRY_DELAY_SEC: float = 3.0

    def launch(self, *, stop_desktop_qq: bool = False, qr_only: bool = False) -> dict[str, Any]:
        """Configure and launch Napuketto in background, waiting for online or fresh QR.

        - Transient boot/network errors (e.g. `1006511` / `LOGIN_TIMEOUT`) retry quick-login once
          without throwing away quick-login history.
        - Non-network quick-login rejections (e.g. `快速登录未获确认` or account missing from
          Windows QQ history) automatically retry once with `NAPUKETTO_QR_ONLY=1` so the user
          gets a scannable QR code instead of an early rc=1 crash.
        """
        if not bool(getattr(self.cfg, "manage_lifecycle", True)):
            raise RuntimeError("配置里关闭了 plugins.napuketto.manage_lifecycle，SoulFlow 不会自动拉起 Napuketto")
        root, entry = self._install_root_and_entry()
        if root is None or entry is None:
            raise RuntimeError("未找到 Napuketto (@napuketto/cli) 安装目录，请先安装或配置 install_dir")
        node_exe, node_ver, node_ok = self.resolve_node(root)
        if not node_ok:
            raise RuntimeError(
                f"需要 Node.js >= 24.11.0 才能运行 Napuketto（当前：{node_ver or '未检测到 Node'}）"
            )

        toml_path = self.ensure_config(root, validate=True)
        self.ensure_kernel_patches(root)
        droot = self.data_root(root)
        uin = self.effective_qq_uin()
        http_port, ws_port = self.ports()
        token = self.read_token()
        qq_art = self._inspect_qq_artifact(root, droot)
        # Transparently auto-download & isolate a compatible QQ artifact if local desktop QQ is outdated
        # (or managed mode requested without cache yet), so users never need manual compatibility toggles.
        if qq_art["status"] in ("outdated", "managed_missing") and not qq_art.get("explicit_qq_path"):
            try:
                self._run_qq_update_sync(root, droot, node_exe, entry, enable_after=True)
                qq_art = self._inspect_qq_artifact(root, droot)
            except Exception as upd_exc:
                if qq_art["status"] == "managed_missing":
                    raise RuntimeError(f"自动准备兼容 QQ 组件失败：{upd_exc}") from upd_exc

        boot_log_path = droot / uin / "napuketto-boot.log"

        def _read_launch_tail(launch_log: Path, boot_offset: int) -> str:
            parts: list[str] = []
            if launch_log.is_file():
                try:
                    chunk = launch_log.read_text(encoding="utf-8", errors="ignore")[-1600:].strip()
                    if chunk:
                        parts.append(chunk)
                except Exception:
                    pass
            if boot_log_path.is_file():
                try:
                    with boot_log_path.open("rb") as fh:
                        fh.seek(0, os.SEEK_END)
                        sz = fh.tell()
                        start = boot_offset if 0 <= boot_offset <= sz else max(0, sz - 1600)
                        fh.seek(max(start, sz - 1600))
                        chunk = fh.read().decode("utf-8", errors="ignore").strip()
                        if chunk:
                            parts.append(chunk)
                except Exception:
                    pass
            return "\n".join(parts)

        def _clear_stale_stop_sentinels() -> None:
            for sname in ("napuketto.stop", f"napuketto.stop.{uin}" if uin else ""):
                if not sname:
                    continue
                sp = droot / sname
                try:
                    if sp.is_file():
                        sp.unlink()
                except Exception:
                    pass

        def _launch_attempt(*, use_qr_only: bool, do_kill_qq: bool) -> tuple[str, Any]:
            self.stop()
            if do_kill_qq:
                self._kill_qq()
            _clear_stale_stop_sentinels()
            time.sleep(0.5)

            prev_qr = self.qr_info()
            prev_qr_mtime = float(prev_qr.get("qr_mtime") or 0.0)
            try:
                boot_offset = boot_log_path.stat().st_size if boot_log_path.is_file() else 0
            except Exception:
                boot_offset = 0

            cmd = [node_exe, str(entry), "--no-interactive", "--data-dir", str(droot)]
            qq_path = str(getattr(self.cfg, "qq_path", "") or "").strip()
            env = {**os.environ, "NAPUKETTO_CONFIG": str(toml_path)}
            if qq_path:
                cmd.extend(["--qq-path", qq_path])
                env.pop("NAPUKETTO_QQ_FILES", None)
            elif qq_art.get("env_qq_files"):
                env["NAPUKETTO_QQ_FILES"] = str(qq_art["env_qq_files"])
            else:
                env.pop("NAPUKETTO_QQ_FILES", None)
            if use_qr_only:
                env["NAPUKETTO_QR_ONLY"] = "1"
            else:
                env.pop("NAPUKETTO_QR_ONLY", None)

            launch_log = droot / "soulflow-launch.log"
            droot.mkdir(parents=True, exist_ok=True)
            log_fh = launch_log.open("wb")
            try:
                popen_kwargs: dict[str, Any] = {
                    "cwd": str(root),
                    "env": env,
                    "stdin": subprocess.DEVNULL,
                    "stdout": log_fh,
                    "stderr": subprocess.STDOUT,
                }
                if os.name == "nt":
                    # Stay cleanly attached inside Solivaga's Windows Job Object (NO _DETACHED_PROCESS),
                    # silent/no console window, so quitting or crashing Solivaga closes Napuketto too.
                    popen_kwargs["creationflags"] = _CREATE_NEW_PROCESS_GROUP | _CREATE_NO_WINDOW
                else:
                    popen_kwargs["start_new_session"] = True
                proc = subprocess.Popen(cmd, **popen_kwargs)
                self._proc = proc
            finally:
                log_fh.close()

            timeout_s = min(60.0, float(getattr(self.cfg, "launch_timeout_sec", 90.0) or 90.0))
            deadline = time.time() + max(10.0, timeout_s)
            while time.time() < deadline:
                time.sleep(1.2)
                h = self._onebot_http_health(http_port, ws_port, token)
                if h and h.get("ok"):
                    procs = self._read_runtime_processes(droot, uin)
                    return ("ok", {
                        "ok": True,
                        "backend": "napuketto",
                        "pid": procs["serve_pid"] or proc.pid,
                        "port": ws_port,
                        "http_port": http_port,
                        "qr_needed": False,
                        "health": h,
                    })
                qr = self.qr_info()
                if qr["qr_available"] and float(qr.get("qr_mtime") or 0.0) > prev_qr_mtime:
                    return ("ok", {
                        "ok": True,
                        "backend": "napuketto",
                        "pid": qr.get("serve_pid") or proc.pid,
                        "port": ws_port,
                        "http_port": http_port,
                        "qr_needed": True,
                        "qr_url": qr.get("qr_url") or "",
                        "health": {"ok": False, "self": {}},
                    })
                rc = proc.poll()
                if rc is not None:
                    procs = self._read_runtime_processes(droot, uin)
                    if not procs["serve_alive"]:
                        raw_tail = _read_launch_tail(launch_log, boot_offset)
                        if not use_qr_only and _is_quick_login_transient_text(raw_tail):
                            return ("transient_retry", self._mask_uins_in_text(raw_tail[-300:].strip(), uin))
                        if not use_qr_only and _is_quick_login_failure_text(raw_tail):
                            return ("qr_fallback", "")
                        short_tail = self._mask_uins_in_text(raw_tail[-400:].strip(), uin)
                        if "登录账号与指定账号不一致" in raw_tail:
                            short_tail += "（提示：手机扫码的 QQ 号须与上方填写的 Bot QQ 号一致）"
                        if qq_art["status"] == "outdated":
                            short_tail += (
                                f"（提示：检测到本机 QQ 构件 {qq_art['active_version']} 低于推荐最低版本 "
                                f"{qq_art['min_known_version']}，请点击「下载推荐 QQ 构件」隔离运行或升级桌面 QQ）"
                            )
                        raise RuntimeError(f"Napuketto 进程提前退出 (rc={rc}): {short_tail or '请查看日志'}")
                elif not use_qr_only:
                    # Even if supervisor autoRestart keeps proc alive after quick-login rejection,
                    # detect non-network rejection in fresh launch_log and immediately switch to QR-only mode.
                    try:
                        live_log = launch_log.read_text(encoding="utf-8", errors="ignore")
                    except Exception:
                        live_log = ""
                    if _is_quick_login_failure_text(live_log):
                        return ("qr_fallback", "")

            qr_final = self.qr_info()
            if qr_final["serve_alive"] and qr_final["qr_available"]:
                return ("ok", {
                    "ok": True,
                    "backend": "napuketto",
                    "pid": qr_final.get("serve_pid") or proc.pid,
                    "port": ws_port,
                    "http_port": http_port,
                    "qr_needed": True,
                    "qr_url": qr_final.get("qr_url") or "",
                    "health": {"ok": False, "self": {}},
                })
            raise RuntimeError(
                f"Napuketto 在限时内未就绪（HTTP :{http_port} 无响应且未生成扫码图）；请查看 {launch_log}"
            )

        status, payload = _launch_attempt(use_qr_only=bool(qr_only), do_kill_qq=bool(stop_desktop_qq))
        if status == "transient_retry":
            time.sleep(max(0.0, float(self._QUICK_RETRY_DELAY_SEC)))
            status, payload = _launch_attempt(use_qr_only=False, do_kill_qq=False)
            if status == "transient_retry":
                raise RuntimeError(
                    f"Napuketto 快速登录网络未就绪（已重试）：{payload or '请检查网络连接后重试'}"
                )
        if status == "qr_fallback":
            status, payload = _launch_attempt(use_qr_only=True, do_kill_qq=False)
            assert status == "ok" and isinstance(payload, dict)
            payload["qr_fallback_used"] = True
            return payload
        assert status == "ok" and isinstance(payload, dict)
        return payload

    async def launch_async(self, *, stop_desktop_qq: bool = False, qr_only: bool = False) -> dict[str, Any]:
        return await asyncio.to_thread(self.launch, stop_desktop_qq=stop_desktop_qq, qr_only=qr_only)

    async def stop_async(self) -> dict[str, Any]:
        return await asyncio.to_thread(self.stop)

    async def detect_async(self) -> dict[str, Any]:
        return await asyncio.to_thread(self.detect)

    async def doctor_async(self) -> dict[str, Any]:
        return await asyncio.to_thread(self.doctor)
