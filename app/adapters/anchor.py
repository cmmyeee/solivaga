"""Anchor（锚）QQ OneBot protocol engine manager.

Anchor runs QQ's wrapper.node in an isolated Node process with QQNT.dll, exposing
OneBot v11 HTTP (:3000) and forward WebSocket (:3001). This service detects, launches,
stops and health-checks Anchor. It is the only supported protocol engine: the legacy
WhaleBridge desktop-injection backend has been retired.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import subprocess
import time
from pathlib import Path
from typing import Any

from app.config import ConfigManager, mask_account

_CREATE_NO_WINDOW = 0x08000000
_ENGINE_HOST = "127.0.0.1"
_QR_LINK_RE = re.compile(r"二维码链接：(https?://\S+)")
# 日志行前缀形如 [2026-12-02T05:06:26.050Z]，用来判断这张码是什么时候由 QQ 发出来的
_LOG_TS_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z)\]")
_QR_DEFAULT_TTL_SEC = 150.0


def qr_is_stale(age_sec: float, ttl_sec: float = _QR_DEFAULT_TTL_SEC) -> bool:
    """登录码超过 ttl 就算过期。QQ 扫码码会轮换；不能把旧图当作当前可用码。"""
    try:
        return float(age_sec) > max(30.0, float(ttl_sec))
    except (TypeError, ValueError):
        return True


def _parse_log_ts(line: str) -> float:
    """解析锚日志行首的 UTC 时间戳，返回 epoch 秒；解析不出来返回 0。"""
    m = _LOG_TS_RE.match(str(line or ""))
    if not m:
        return 0.0
    from datetime import datetime, timezone

    raw = m.group(1).rstrip("Z")
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(raw, fmt).replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            continue
    return 0.0


def _port_open(host: str, port: int, timeout: float = 0.35) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except Exception:
        return False


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=4,
        ).stdout
        return str(pid) in (out or "")
    except Exception:
        return False


class AnchorService:
    """Detect / launch / stop / health-check the standalone Anchor engine."""

    def __init__(self, config: ConfigManager) -> None:
        self.config = config

    @property
    def cfg(self):
        return self.config.app.plugins.anchor

    def _candidates(self) -> list[Path]:
        out: list[Path] = []
        configured = str(getattr(self.cfg, "install_dir", "") or "").strip()
        if configured:
            p_cfg = Path(configured)
            out.append(p_cfg if p_cfg.is_absolute() else self.config.resolve_path(p_cfg))
        anchor_env = os.environ.get("ANCHOR_HOME", "").strip()
        if anchor_env:
            out.append(Path(anchor_env))
        data_anchor = getattr(self.config, "anchor_dir", None) or (self.config.root_dir / "anchor")
        code_anchor = (getattr(self.config, "code_dir", None) or self.config.root_dir) / "anchor"
        out.extend([Path(data_anchor), Path(code_anchor), Path.home() / ".anchor", Path(r"D:\Anchor")])
        seen: set[str] = set()
        deduped: list[Path] = []
        for cand in out:
            key = str(cand).lower()
            if key not in seen:
                seen.add(key)
                deduped.append(cand)
        return deduped

    @staticmethod
    def _is_anchor_root(cand: Path) -> bool:
        try:
            return (
                (cand / "standalone.cjs").exists()
                or (cand / "serve.mjs").exists()
                or (cand / "onebot.cjs").exists()
            )
        except Exception:
            return False

    def _install_root(self) -> Path | None:
        for cand in self._candidates():
            if self._is_anchor_root(cand):
                return cand
        return None

    @staticmethod
    def _read_json(path: Path) -> dict[str, Any]:
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _anchor_ports(self, root: Path | None) -> tuple[int, int]:
        cfg_json = self._read_json(root / "config.json") if root else {}
        default_http = int(getattr(self.cfg, "http_port", 3000) or 3000)
        default_ws = int(getattr(self.cfg, "ws_port", 3001) or 3001)
        http_port = int(cfg_json.get("httpPort") or default_http)
        ws_port = int(cfg_json.get("wsPort") or default_ws)
        return http_port, ws_port

    def read_token(self) -> str:
        """Read the per-machine Anchor OneBot WS token (empty means no auth required)."""
        root = self._install_root()
        if root is None:
            return ""
        cfg = self._read_json(root / "config.json")
        for key in ("wsToken", "ws_token", "accessToken", "access_token", "token"):
            val = str(cfg.get(key) or "").strip()
            if val:
                return val
        return ""

    def _anchor_health(self, http_port: int, ws_port: int) -> dict[str, Any] | None:
        if not _port_open(_ENGINE_HOST, http_port):
            return None
        try:
            import httpx

            with httpx.Client(trust_env=False, timeout=3.0) as client:
                resp = client.get(f"http://{_ENGINE_HOST}:{http_port}/status.json")
            if resp.status_code != 200:
                return None
            data = resp.json()
            if not isinstance(data, dict):
                return None
            login = data.get("login") if isinstance(data.get("login"), dict) else {}
            me = data.get("me") if isinstance(data.get("me"), dict) else {}
            watch = login.get("watch") if isinstance(login.get("watch"), dict) else {}
            ws_val = int(data.get("wsPort") or ws_port)
            # Anchor 刚扫码登录时 watch.online 可能仍为 false；以 user_id + WS 就绪 + 非断线判断在线。
            ws_ready = _port_open(_ENGINE_HOST, ws_val)
            qq_online = bool(login.get("online")) or (
                bool(login.get("user_id"))
                and ws_ready
                and not bool(watch.get("needHuman"))
                and not int(watch.get("disconnectedAt") or 0)
            )
            return {
                "ok": bool(data.get("ok", True)),
                "backend": "anchor",
                "version": str(data.get("anchorVersion") or data.get("packageVersion") or ""),
                "pid": me.get("pid"),
                "online": qq_online,
                "clients": int(data.get("clients") or 0),
                "groups": int(data.get("groups") or 0),
                "httpPort": int(data.get("httpPort") or http_port),
                "wsPort": ws_val,
                "self": {
                    "user_id": login.get("user_id") or 0,
                    "nickname": str(login.get("nickname") or ""),
                },
            }
        except Exception:
            return None

    def health(self) -> dict[str, Any] | None:
        root = self._install_root()
        if root is None:
            return None
        http_port, ws_port = self._anchor_ports(root)
        return self._anchor_health(http_port, ws_port)

    def qr_info(self) -> dict[str, Any]:
        """Inspect Anchor QR image / log state without touching credentials."""
        root = self._install_root()
        if root is None:
            return {
                "qr_available": False,
                "qr_url": "",
                "qr_path": "",
                "serve_pid": 0,
                "serve_alive": False,
            }

        qr_path = root / "扫码.png"
        has_png = False
        qr_mtime = 0.0
        try:
            if qr_path.is_file() and qr_path.stat().st_size > 100:
                has_png = True
                qr_mtime = qr_path.stat().st_mtime
        except Exception:
            pass

        # 链接与时间戳一起取：QQ 发出链接的时刻才是这张码的出生时间。
        qr_url = ""
        qr_link_ts = 0.0
        log_path = root / "anchor.log"
        try:
            if log_path.is_file():
                with log_path.open("rb") as fh:
                    fh.seek(0, os.SEEK_END)
                    size = fh.tell()
                    fh.seek(max(0, size - 16384))
                    tail = fh.read().decode("utf-8", errors="ignore")
                for line in tail.splitlines():
                    m = _QR_LINK_RE.search(line)
                    if m:
                        qr_url = m.group(1).strip()
                        qr_link_ts = _parse_log_ts(line) or qr_link_ts
        except Exception:
            pass

        ttl = _QR_DEFAULT_TTL_SEC
        try:
            ttl = float(getattr(self.cfg, "qr_ttl_sec", _QR_DEFAULT_TTL_SEC) or _QR_DEFAULT_TTL_SEC)
        except Exception:
            ttl = _QR_DEFAULT_TTL_SEC
        png_age_sec = max(0, int(time.time() - qr_mtime)) if qr_mtime else 0
        link_age_sec = max(0, int(time.time() - qr_link_ts)) if qr_link_ts else 0
        qr_stale = bool(has_png and qr_mtime and qr_is_stale(png_age_sec, ttl))
        qr_available = bool(has_png and not qr_stale)
        # 有新链接却没有对应新图 = 写图失败，不能拿旧图糊弄。
        qr_link_only = bool(
            not qr_available and qr_url and qr_link_ts and not qr_is_stale(link_age_sec, ttl)
        )
        qr_age_sec = png_age_sec if has_png else link_age_sec

        serve_pid = 0
        try:
            pid_file = root / "serve.pid"
            if pid_file.is_file():
                serve_pid = int(pid_file.read_text(encoding="utf-8").strip() or "0")
        except Exception:
            serve_pid = 0
        serve_alive = _pid_alive(serve_pid)

        return {
            "qr_available": qr_available,
            "qr_stale": qr_stale,
            "qr_link_only": qr_link_only,
            "qr_has_image": has_png,
            "qr_mtime": qr_mtime,
            "qr_age_sec": qr_age_sec,
            "qr_ttl_sec": int(ttl),
            "qr_url": qr_url if qr_available else "",
            "qr_path": str(qr_path) if qr_available else "",
            "serve_pid": serve_pid,
            "serve_alive": serve_alive,
        }

    @staticmethod
    def _detect_qq_app_dir() -> str:
        """Find QQNT's `resources/app` (the folder holding wrapper.node) on this machine.

        Newer installs look like `<root>\\versions\\<ver>\\resources\\app`; older ones `<root>\\resources\\app`.
        Returns "" when nothing is found (the user then points Anchor at it by hand).
        """
        roots: list[Path] = []
        for env_key in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
            v = str(os.environ.get(env_key) or "").strip()
            if v:
                roots.append(Path(v) / "Tencent" / "QQNT")
        la = str(os.environ.get("LOCALAPPDATA") or "").strip()
        if la:
            roots.extend([Path(la) / "Programs" / "Tencent" / "QQNT", Path(la) / "Tencent" / "QQNT"])
        for drive in "CDEFG":
            roots.extend(
                Path(f"{drive}:/{sub}")
                for sub in (
                    "Program Files/Tencent/QQNT",
                    "Program Files (x86)/Tencent/QQNT",
                    "Tencent/QQNT",
                    "QQNT",
                    "QQ",
                )
            )
        try:  # registry uninstall entries (InstallLocation) — best effort, Windows only
            import winreg  # type: ignore[import-not-found]

            for hive, sub in (
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
                (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
            ):
                try:
                    with winreg.OpenKey(hive, sub) as k:
                        for i in range(winreg.QueryInfoKey(k)[0]):
                            try:
                                with winreg.OpenKey(k, winreg.EnumKey(k, i)) as sk:
                                    name = str(winreg.QueryValueEx(sk, "DisplayName")[0] or "")
                                    if name.strip().lower() in {"qq", "腾讯 qq", "qqnt"} or name.strip().startswith("QQ"):
                                        loc = str(winreg.QueryValueEx(sk, "InstallLocation")[0] or "").strip()
                                        if loc:
                                            roots.append(Path(loc))
                            except OSError:
                                continue
                except OSError:
                    continue
        except Exception:
            pass

        def _ver_key(p: Path) -> tuple[int, ...]:
            return tuple(int(x) for x in re.findall(r"\d+", p.name)[:4])

        seen: set[str] = set()
        for root in roots:
            key = str(root).lower()
            if key in seen:
                continue
            seen.add(key)
            try:
                versions_dir = root / "versions"
                if versions_dir.is_dir():
                    for vd in sorted((d for d in versions_dir.iterdir() if d.is_dir()), key=_ver_key, reverse=True):
                        app_dir = vd / "resources" / "app"
                        if (app_dir / "wrapper.node").is_file():
                            return str(app_dir)
                app_dir = root / "resources" / "app"
                if (app_dir / "wrapper.node").is_file():
                    return str(app_dir)
            except Exception:
                continue
        return ""

    def _ensure_engine_config(self, root: Path) -> None:
        """First-run bootstrap: create/repair `config.json` so a fresh install needs no manual editing.

        Never overwrites a valid `appDir`; only fills a missing file or a missing/invalid `appDir`.
        """
        cfg_file = root / "config.json"
        data = self._read_json(cfg_file) if cfg_file.is_file() else {}
        if not data:
            data = self._read_json(root / "config.example.json") or {
                "mode": "protocol",
                "httpPort": int(getattr(self.cfg, "http_port", 3000) or 3000),
                "wsPort": int(getattr(self.cfg, "ws_port", 3001) or 3001),
                "login": {"qr": True},
            }
            fresh = True
        else:
            fresh = False
        app_dir = str(data.get("appDir") or "").strip()
        if app_dir and (Path(app_dir) / "wrapper.node").is_file():
            if not fresh:
                return
        else:
            detected = self._detect_qq_app_dir()
            if not detected and not fresh:
                return
            if detected:
                data["appDir"] = detected
        try:
            cfg_file.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        except Exception:
            pass

    @staticmethod
    def _detect_qq_data_path() -> str:
        """Locate the active QQNT data directory containing global/nt_db/login.db."""
        cands: list[Path] = []
        for env_key in ("APPDATA", "LOCALAPPDATA"):
            v = str(os.environ.get(env_key) or "").strip()
            if v:
                cands.append(Path(v) / "Tencent" / "QQNT")
        cands.extend(
            [
                Path.home() / "AppData" / "Roaming" / "Tencent" / "QQNT",
                Path.home() / "AppData" / "Local" / "Tencent" / "QQNT",
                Path.home() / "Documents" / "Tencent Files" / "nt_qq",
                Path.home() / "Documents" / "Tencent Files",
            ]
        )
        seen: set[str] = set()
        for c in cands:
            key = str(c).lower()
            if key in seen:
                continue
            seen.add(key)
            try:
                if (c / "global" / "nt_db" / "login.db").is_file():
                    return str(c.resolve())
            except Exception:
                continue
        return ""

    def _sync_autologin_config(self, root: Path, *, detected_uin: str = "") -> str:
        """Persist uin & QQNT dataPath into anchor/config.json so reboots use quickLoginWithUin."""
        cfg_file = root / "config.json"
        cfg_data = self._read_json(cfg_file) if cfg_file.is_file() else {}
        if not isinstance(cfg_data, dict):
            return ""
        changed = False
        cur_uin = str(cfg_data.get("uin") or "").strip()
        wanted_uin = (
            cur_uin
            or str(detected_uin or "").strip()
            or str(getattr(self.config.app.onebot, "account_id", "") or "").strip()
        )
        if wanted_uin.isdigit() and cur_uin != wanted_uin:
            cfg_data["uin"] = wanted_uin
            changed = True
        if not str(cfg_data.get("dataPath") or "").strip():
            dp = self._detect_qq_data_path()
            if dp:
                cfg_data["dataPath"] = dp
                changed = True
        login_sec = cfg_data.setdefault("login", {})
        if isinstance(login_sec, dict) and login_sec.get("qr") is None:
            login_sec["qr"] = True
            changed = True
        if changed and cfg_file.parent.is_dir():
            try:
                cfg_file.write_text(json.dumps(cfg_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            except Exception:
                pass
        return wanted_uin if wanted_uin.isdigit() else ""

    def _detect_anchor(self, root: Path) -> dict[str, Any]:
        self._ensure_engine_config(root)
        http_port, ws_port = self._anchor_ports(root)
        cfg_json = self._read_json(root / "config.json")
        ver_json = self._read_json(root / "version.json")
        qq_app = str(cfg_json.get("appDir") or "")
        version = str(ver_json.get("version") or cfg_json.get("version") or "2.5.30")

        info: dict[str, Any] = {
            "installed": True,
            "backend": "anchor",
            "version": version,
            "install_dir": str(root),
            "port": ws_port,
            "http_port": http_port,
            "ws_url": f"ws://{_ENGINE_HOST}:{ws_port}",
            "engine_online": False,
            "engine": None,
            "manage_lifecycle": bool(getattr(self.cfg, "manage_lifecycle", True)),
            "token_present": bool(self.read_token()),
            "onebot_mode": self.config.app.onebot.connection_mode,
            "onebot_ws_url": self.config.app.onebot.ws_url,
            "qq_app_dir": qq_app,
            "qq_exe_exists": bool(qq_app) and (Path(qq_app) / "wrapper.node").exists(),
            "has_node": (root / "node.exe").exists(),
            "has_shim": (root / "QQNT.dll").exists(),
            "has_standalone": (root / "standalone.cjs").exists(),
            "has_serve": (root / "serve.mjs").exists(),
            "has_onebot": (root / "onebot.cjs").exists(),
            "desktop_qq_running": bool(self._qq_running_pids()),
            "issues": [],
        }

        for flag, msg in (
            ("has_node", "缺少 node.exe"),
            ("has_shim", "缺少 QQNT.dll 垫片"),
            ("has_standalone", "缺少 standalone.cjs"),
            ("has_serve", "缺少 serve.mjs 守护脚本"),
            ("has_onebot", "缺少 onebot.cjs 协议层"),
            ("qq_exe_exists", "config.json 的 appDir 下未找到 QQ wrapper.node"),
        ):
            if not info.get(flag):
                info["issues"].append(msg)

        qr = self.qr_info()
        info.update(
            {
                "qr_available": qr["qr_available"],
                "qr_stale": qr.get("qr_stale", False),
                "qr_link_only": qr.get("qr_link_only", False),
                "qr_age_sec": qr["qr_age_sec"],
                "qr_ttl_sec": qr.get("qr_ttl_sec", int(_QR_DEFAULT_TTL_SEC)),
                "qr_url": qr["qr_url"],
                "serve_pid": qr["serve_pid"],
                "serve_alive": qr["serve_alive"],
            }
        )

        health = self._anchor_health(http_port, ws_port)
        if health and health.get("ok"):
            info["engine_online"] = True
            info["login_phase"] = "online" if health.get("online") else "connecting"
            raw_self = dict(health.get("self") or {})
            raw_uid = str(raw_self.pop("user_id", "") or "")
            if raw_uid and raw_uid != "0":
                raw_self["user_id_masked"] = mask_account(raw_uid)
                if raw_uid.isdigit():
                    self._sync_autologin_config(root, detected_uin=raw_uid)
            info["engine"] = {
                "pid": health.get("pid"),
                "online": health.get("online"),
                "version": health.get("version") or version,
                "groups": health.get("groups"),
                "clients": health.get("clients"),
                "self": raw_self,
            }
        else:
            if qr["serve_alive"] and qr["qr_available"]:
                info["login_phase"] = "waiting_qr"
                info["issues"].append("锚已启动并在等待扫码登录：请用手机 QQ 扫描下方二维码（注意同号不可与桌面 QQ 同时在线）。")
            elif qr["serve_alive"] and qr.get("qr_link_only"):
                info["login_phase"] = "qr_write_failed"
                info["issues"].append(
                    "锚已经拿到新码，但没能把二维码图写出来（常见于 扫码.png 被占用或杀软拦截）："
                    "点「🚀 启动锚引擎」重新拉一张；如果反复失败，先删掉 %USERPROFILE%\\.anchor\\扫码.png 再试。"
                )
            elif qr["serve_alive"] and qr.get("qr_stale"):
                info["login_phase"] = "qr_expired"
                info["issues"].append(
                    f"那张二维码已过期（{qr['qr_age_sec']} 秒前生成，有效期约 {qr.get('qr_ttl_sec', 150)} 秒）："
                    "锚每约 100 秒会换一张新码，稍等几秒页面会自动同步；"
                    "若一直不出新码，说明引擎写图失败（常见于文件被占用），点「🚀 启动锚引擎」重新拉一张。"
                )
            elif qr["serve_alive"]:
                info["login_phase"] = "starting"
                info["issues"].append("锚进程正在登录初始化中，请稍候几秒刷新状态。")
            else:
                info["login_phase"] = "stopped"
                info["issues"].append(f"锚引擎 (:{ws_port}) 尚未运行：点击「启动锚引擎」即可后台拉起。")
        return info

    def detect(self) -> dict[str, Any]:
        root = self._install_root()
        if root is not None:
            return self._detect_anchor(root)

        http_port, ws_port = self._anchor_ports(None)
        info: dict[str, Any] = {
            "installed": False,
            "backend": "anchor",
            "version": "",
            "install_dir": "",
            "port": ws_port,
            "http_port": http_port,
            "ws_url": f"ws://{_ENGINE_HOST}:{ws_port}",
            "engine_online": False,
            "engine": None,
            "manage_lifecycle": bool(getattr(self.cfg, "manage_lifecycle", True)),
            "token_present": False,
            "onebot_mode": self.config.app.onebot.connection_mode,
            "onebot_ws_url": self.config.app.onebot.ws_url,
            "qr_available": False,
            "qr_stale": False,
            "qr_link_only": False,
            "qr_age_sec": 0,
            "qr_ttl_sec": int(getattr(self.cfg, "qr_ttl_sec", _QR_DEFAULT_TTL_SEC) or _QR_DEFAULT_TTL_SEC),
            "qr_url": "",
            "serve_pid": 0,
            "serve_alive": False,
            "login_phase": "stopped",
            "desktop_qq_running": bool(self._qq_running_pids()),
            "issues": [],
        }
        info["issues"].append(
            "未找到锚 Anchor 安装目录（可用 ANCHOR_HOME、%USERPROFILE%\\.anchor、D:\\Anchor，或在配置 plugins.anchor.install_dir 指定）。"
        )
        return info

    # ------------------------------------------------------------ process control

    def _qq_running_pids(self) -> list[int]:
        pids: list[int] = []
        try:
            out = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq QQ.exe", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=8,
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
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/IM", "QQ.exe"],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=15,
            )
        except Exception:
            pass
        deadline = time.time() + wait_sec
        while time.time() < deadline:
            if not self._qq_running_pids():
                return
            time.sleep(0.4)

    def stop(self) -> dict[str, Any]:
        root = self._install_root()
        if root is not None:
            node_exe = root / "node.exe"
            serve_js = root / "serve.mjs"
            if node_exe.exists() and serve_js.exists():
                env = {**os.environ, "ANCHOR_HOME": str(root)}
                subprocess.run(
                    [str(node_exe), str(serve_js), "--stop"],
                    cwd=str(root),
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=15,
                    creationflags=_CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
        return {"ok": True, "backend": "anchor", "stopped": True}

    def _launch_anchor(self, root: Path, *, stop_desktop_qq: bool = False) -> dict[str, Any]:
        node_exe = root / "node.exe"
        serve_js = root / "serve.mjs"
        for f, label in ((node_exe, "node.exe"), (serve_js, "serve.mjs"), (root / "standalone.cjs", "standalone.cjs")):
            if not f.exists():
                raise RuntimeError(f"锚安装不完整：缺少 {label}")

        self.stop()
        if stop_desktop_qq:
            self._kill_qq()
        time.sleep(0.5)

        # Sync uin + QQNT dataPath + QR fallback so reboots use quickLoginWithUin instead of forcing QR scan
        auto_uin = self._sync_autologin_config(root)

        qr_path = root / "扫码.png"
        prev_qr_mtime = qr_path.stat().st_mtime if qr_path.is_file() else 0.0
        env = {**os.environ, "ANCHOR_HOME": str(root)}
        if auto_uin:
            env["ANCHOR_UIN"] = auto_uin
        proc = subprocess.run(
            [str(node_exe), str(serve_js), "--daemon"],
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            creationflags=_CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if proc.returncode != 0:
            detail = (proc.stdout or "") + (proc.stderr or "")
            raise RuntimeError(f"启动锚守护失败 rc={proc.returncode}: {detail.strip()[:240]}")

        http_port, ws_port = self._anchor_ports(root)
        deadline = time.time() + min(45.0, float(getattr(self.cfg, "launch_timeout_sec", 90.0) or 90.0))
        while time.time() < deadline:
            time.sleep(1.5)
            h = self._anchor_health(http_port, ws_port)
            if h and h.get("ok"):
                return {
                    "ok": True,
                    "backend": "anchor",
                    "pid": h.get("pid"),
                    "port": ws_port,
                    "http_port": http_port,
                    "qr_needed": False,
                    "health": h,
                }
            qr = self.qr_info()
            if qr["qr_available"] and qr["qr_mtime"] > prev_qr_mtime:
                return {
                    "ok": True,
                    "backend": "anchor",
                    "pid": qr.get("serve_pid") or 0,
                    "port": ws_port,
                    "http_port": http_port,
                    "qr_needed": True,
                    "qr_url": qr.get("qr_url") or "",
                    "health": {"ok": False, "self": {}},
                }

        qr_final = self.qr_info()
        if qr_final["serve_alive"] and qr_final["qr_available"]:
            return {
                "ok": True,
                "backend": "anchor",
                "pid": qr_final.get("serve_pid") or 0,
                "port": ws_port,
                "http_port": http_port,
                "qr_needed": True,
                "qr_url": qr_final.get("qr_url") or "",
                "health": {"ok": False, "self": {}},
            }
        raise RuntimeError(
            f"锚在限时内未就绪（HTTP :{http_port} 无响应且未生成扫码图）；请查看 {root / 'anchor.log'}"
        )

    def launch(self, *, stop_desktop_qq: bool = False) -> dict[str, Any]:
        """Start/relaunch Anchor and wait for readiness."""
        if not bool(getattr(self.cfg, "manage_lifecycle", True)):
            raise RuntimeError("配置里关闭了 manage_lifecycle，SoulFlow 不会自动拉起锚")
        info = self.detect()
        if not info.get("installed"):
            raise RuntimeError("未找到锚 Anchor 安装目录")
        return self._launch_anchor(Path(info["install_dir"]), stop_desktop_qq=stop_desktop_qq)

    async def launch_async(self, *, stop_desktop_qq: bool = False) -> dict[str, Any]:
        return await asyncio.to_thread(self.launch, stop_desktop_qq=stop_desktop_qq)

    async def stop_async(self) -> dict[str, Any]:
        return await asyncio.to_thread(self.stop)

    async def detect_async(self) -> dict[str, Any]:
        return await asyncio.to_thread(self.detect)
