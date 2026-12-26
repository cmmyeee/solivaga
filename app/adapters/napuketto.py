"""Napuketto (MIT open-source) QQ OneBot v11 protocol engine manager.

Napuketto runs QQ's official wrapper.node in an isolated Node.js (>= 24.11)
process and exposes OneBot v11 HTTP + forward WebSocket endpoints. This service
handles installation/Node detection, `napuketto.toml` generation & validation,
lifecycle start/stop, QR code inspection, and `doctor --json` diagnostics.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import socket
import subprocess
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
_QR_URL_RE = re.compile(r"(?:URL\s+|qrcodeUrl[\"']?\s*[:=]\s*[\"']?)(https?://[^\s\"'<>]+)", re.IGNORECASE)
_QQ_QR_URL_RE = re.compile(r"(https?://(?:xui\.ptlogin2\.qq\.com|ssl\.ptlogin2\.qq\.com|graph\.qq\.com|ti\.qq\.com)/[^\s\"'<>]+)")
_UIN_IN_TEXT_RE = re.compile(r"(?<!\d)(\d{5,11})(?!\d)")

_PLACEHOLDER_UINS = frozenset({
    "10000", "10001", "12345", "123456", "654321", "1234567", "12345678",
    "123456789", "1234567890", "987654321", "100000", "1000000", "10000000",
    "100000000", "1000000000", "100010001",
})


def parse_node_version(raw: str) -> tuple[int, int, int] | None:
    m = _NODE_VER_RE.search(str(raw or "").strip())
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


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
        lines = [
            "# Auto-generated by Solivaga for Napuketto OneBot v11",
            f"dataDir = {_toml_str(droot.as_posix())}",
            "autoRestart = true",
            "restartDelayMs = 3000",
            "nativeMediaPatch = false",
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
            status = str(rt.get("status") or "")
            if status == "running" and _pid_alive(pid):
                acct_pid = pid
                acct_alive = True
                acct_uin = str(rt.get("uin") or rt_file.parent.name)
                break
            if not acct_pid and pid > 0:
                acct_pid = pid
                acct_uin = str(rt.get("uin") or rt_file.parent.name)

        return {
            "supervisor_pid": sup_pid,
            "supervisor_alive": sup_alive,
            "account_pid": acct_pid,
            "account_alive": acct_alive,
            "account_uin": acct_uin,
            "serve_pid": acct_pid or sup_pid,
            "serve_alive": bool(acct_alive or sup_alive),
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
            info["issues"].append("尚未填写有效的 Bot QQ 号（5~11 位真实数字 QQ 号）；请先填写并保存后再启动 Napuketto。")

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
        if qq_path:
            cmd.extend(["--qq-path", qq_path])
        cmd.extend(["doctor", "--json"])
        env = dict(os.environ)
        if toml_path.is_file():
            env["NAPUKETTO_CONFIG"] = str(toml_path)
        proc = subprocess.run(
            cmd,
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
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
        return {
            "ok": parsed.get("status") != "fail",
            "status": str(parsed.get("status") or "unknown"),
            "summary": parsed.get("summary") or {},
            "checks": checks,
        }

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
        still_alive = bool(procs_after.get("serve_alive") or procs_after.get("qq_alive"))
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

    def launch(self, *, stop_desktop_qq: bool = False) -> dict[str, Any]:
        """Configure and launch Napuketto in background, waiting for online or fresh QR."""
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
        droot = self.data_root(root)
        uin = self.effective_qq_uin()
        http_port, ws_port = self.ports()
        token = self.read_token()

        self.stop()
        if stop_desktop_qq:
            self._kill_qq()
        time.sleep(0.5)

        prev_qr = self.qr_info()
        prev_qr_mtime = float(prev_qr.get("qr_mtime") or 0.0)

        cmd = [node_exe, str(entry), "--no-interactive", "--data-dir", str(droot)]
        qq_path = str(getattr(self.cfg, "qq_path", "") or "").strip()
        if qq_path:
            cmd.extend(["--qq-path", qq_path])

        env = {**os.environ, "NAPUKETTO_CONFIG": str(toml_path)}
        launch_log = droot / "soulflow-launch.log"
        droot.mkdir(parents=True, exist_ok=True)
        log_fh = launch_log.open("ab")
        try:
            popen_kwargs: dict[str, Any] = {
                "cwd": str(root),
                "env": env,
                "stdin": subprocess.DEVNULL,
                "stdout": log_fh,
                "stderr": subprocess.STDOUT,
            }
            if os.name == "nt":
                popen_kwargs["creationflags"] = _DETACHED_PROCESS | _CREATE_NEW_PROCESS_GROUP | _CREATE_NO_WINDOW
            else:
                popen_kwargs["start_new_session"] = True
            proc = subprocess.Popen(cmd, **popen_kwargs)
        finally:
            log_fh.close()

        timeout_s = min(60.0, float(getattr(self.cfg, "launch_timeout_sec", 90.0) or 90.0))
        deadline = time.time() + max(10.0, timeout_s)
        while time.time() < deadline:
            time.sleep(1.2)
            h = self._onebot_http_health(http_port, ws_port, token)
            if h and h.get("ok"):
                procs = self._read_runtime_processes(droot, uin)
                return {
                    "ok": True,
                    "backend": "napuketto",
                    "pid": procs["serve_pid"] or proc.pid,
                    "port": ws_port,
                    "http_port": http_port,
                    "qr_needed": False,
                    "health": h,
                }
            qr = self.qr_info()
            if qr["qr_available"] and float(qr.get("qr_mtime") or 0.0) > prev_qr_mtime:
                return {
                    "ok": True,
                    "backend": "napuketto",
                    "pid": qr.get("serve_pid") or proc.pid,
                    "port": ws_port,
                    "http_port": http_port,
                    "qr_needed": True,
                    "qr_url": qr.get("qr_url") or "",
                    "health": {"ok": False, "self": {}},
                }
            rc = proc.poll()
            if rc is not None:
                procs = self._read_runtime_processes(droot, uin)
                if not procs["serve_alive"]:
                    tail = ""
                    try:
                        tail = launch_log.read_text(encoding="utf-8", errors="ignore")[-400:].strip()
                    except Exception:
                        pass
                    tail = self._mask_uins_in_text(tail, uin)
                    raise RuntimeError(f"Napuketto 进程提前退出 (rc={rc}): {tail or '请查看日志'}")

        qr_final = self.qr_info()
        if qr_final["serve_alive"] and qr_final["qr_available"]:
            return {
                "ok": True,
                "backend": "napuketto",
                "pid": qr_final.get("serve_pid") or proc.pid,
                "port": ws_port,
                "http_port": http_port,
                "qr_needed": True,
                "qr_url": qr_final.get("qr_url") or "",
                "health": {"ok": False, "self": {}},
            }
        raise RuntimeError(
            f"Napuketto 在限时内未就绪（HTTP :{http_port} 无响应且未生成扫码图）；请查看 {launch_log}"
        )

    async def launch_async(self, *, stop_desktop_qq: bool = False) -> dict[str, Any]:
        return await asyncio.to_thread(self.launch, stop_desktop_qq=stop_desktop_qq)

    async def stop_async(self) -> dict[str, Any]:
        return await asyncio.to_thread(self.stop)

    async def detect_async(self) -> dict[str, Any]:
        return await asyncio.to_thread(self.detect)

    async def doctor_async(self) -> dict[str, Any]:
        return await asyncio.to_thread(self.doctor)
