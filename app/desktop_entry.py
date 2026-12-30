from __future__ import annotations

import argparse
import asyncio
from contextlib import asynccontextmanager
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import sys
from typing import Any, AsyncIterator

import uvicorn
from fastapi import FastAPI


def _configure_logging(log_dir: Path) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "sidecar.log"
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    for h in list(root_logger.handlers):
        root_logger.removeHandler(h)
    fh = RotatingFileHandler(
        log_file,
        maxBytes=5 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    fh.setFormatter(fmt)
    root_logger.addHandler(fh)
    # Also emit concise lines to stderr for parent diagnostics (Tauri captures stderr to sidecar_stderr.log)
    sh = logging.StreamHandler(sys.stderr)
    sh.setLevel(logging.WARNING)
    sh.setFormatter(fmt)
    root_logger.addHandler(sh)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "soulflow", "soulflow.desktop"):
        lg = logging.getLogger(name)
        lg.handlers.clear()
        lg.propagate = True
        lg.setLevel(logging.INFO if name != "uvicorn.access" else logging.WARNING)


def _ensure_bootstrap_dirs(data_dir: Path, code_dir: Path) -> None:
    (data_dir / "config").mkdir(parents=True, exist_ok=True)
    (data_dir / "data").mkdir(parents=True, exist_ok=True)
    (data_dir / "plugins").mkdir(parents=True, exist_ok=True)
    (data_dir / "logs").mkdir(parents=True, exist_ok=True)
    (data_dir / "backups").mkdir(parents=True, exist_ok=True)
    # Copy plugin template & developer guide into user plugins dir if missing
    for fname in ("example_hello.py.template", "README_PLUGINS.md"):
        src_tpl = code_dir / "plugins" / fname
        dst_tpl = data_dir / "plugins" / fname
        if src_tpl.is_file() and not dst_tpl.exists():
            try:
                dst_tpl.write_bytes(src_tpl.read_bytes())
            except OSError:
                pass
    try:
        from app.plugins.bundled_seed import seed_bundled_plugins

        seed_bundled_plugins(code_dir, data_dir / "plugins")
    except OSError:
        # Sample plugins are optional; never prevent first-run bootstrap from completing.
        pass


logger = logging.getLogger("soulflow.desktop")


def _install_proactor_disconnect_filter(loop: Any) -> None:
    prev_handler = loop.get_exception_handler()

    def _filtered_exception_handler(loop_obj: Any, context: Any) -> None:
        ctx = context if isinstance(context, dict) else {}
        exc = ctx.get("exception")
        is_windows_disconnect = (
            isinstance(exc, ConnectionResetError) and getattr(exc, "winerror", None) == 10054
        ) or (
            isinstance(exc, ConnectionAbortedError) and getattr(exc, "winerror", None) == 10053
        )
        handle_text = str(ctx.get("handle") or "")
        message_text = str(ctx.get("message") or "")
        is_proactor_pipe = (
            "_ProactorBasePipeTransport._call_connection_lost" in handle_text
            or "_ProactorBasePipeTransport" in message_text
        )
        if is_windows_disconnect and is_proactor_pipe:
            logger.debug("Suppressed Windows Proactor pipe disconnect: %s", type(exc).__name__)
            return
        if prev_handler is not None:
            prev_handler(loop_obj, context)
        else:
            loop_obj.default_exception_handler(context)

    loop.set_exception_handler(_filtered_exception_handler)


def build_desktop_app() -> FastAPI:
    from app.runtime import SoulFlowRuntime
    from app.server.api import create_app

    runtime = SoulFlowRuntime()

    @asynccontextmanager
    async def lifespan(app_inst: FastAPI) -> AsyncIterator[None]:
        _install_proactor_disconnect_filter(asyncio.get_running_loop())
        await runtime.start()
        try:
            yield
        finally:
            stop_anchor = getattr(app_inst.state, "stop_anchor_on_exit", None)
            await runtime.stop(stop_anchor=stop_anchor)

    app = create_app(runtime)
    app.router.lifespan_context = lifespan
    return app


def _backup_sqlite(src: Path, dst: Path) -> int:
    import sqlite3

    if not src.is_file():
        return 0
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.tmp")
    conn_src = sqlite3.connect(str(src), timeout=30.0)
    conn_dst = sqlite3.connect(str(tmp), timeout=30.0)
    try:
        conn_src.backup(conn_dst)
    finally:
        conn_dst.close()
        conn_src.close()
    os.replace(tmp, dst)
    return 0


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    if len(argv) >= 3 and argv[0] == "--backup-db":
        return _backup_sqlite(Path(argv[1]), Path(argv[2]))

    parser = argparse.ArgumentParser(description="SoulFlow Desktop Python Sidecar")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9300)
    parser.add_argument("--code-dir", required=True)
    parser.add_argument("--data-dir", required=True)
    parser.add_argument("--app-root", default="")
    parser.add_argument("--anchor-home", default="")
    parser.add_argument("--version", default="1.0.0")
    parser.add_argument("--no-anchor-autostart", action="store_true")
    args = parser.parse_args(argv)

    code_dir = Path(args.code_dir).resolve()
    data_dir = Path(args.data_dir).resolve()

    os.environ["SOULFLOW_DESKTOP"] = "1"
    os.environ["SOULFLOW_CODE_DIR"] = str(code_dir)
    os.environ["SOULFLOW_DATA_DIR"] = str(data_dir)
    os.environ["SOULFLOW_HOST"] = str(args.host)
    os.environ["SOULFLOW_PORT"] = str(args.port)
    resolved_ver = str(args.version or "").strip()
    ver_json = code_dir / "version.json"
    if ver_json.is_file():
        try:
            vj = json.loads(ver_json.read_text(encoding="utf-8"))
            if isinstance(vj, dict) and str(vj.get("version") or "").strip():
                resolved_ver = str(vj["version"]).strip()
        except Exception:
            pass
    os.environ["SOULFLOW_APP_VERSION"] = resolved_ver
    if args.app_root:
        os.environ["SOULFLOW_APP_ROOT"] = str(Path(args.app_root).resolve())
    if args.anchor_home:
        os.environ["ANCHOR_HOME"] = str(Path(args.anchor_home).resolve())
    if args.no_anchor_autostart:
        os.environ["SOULFLOW_DISABLE_ANCHOR_AUTOSTART"] = "1"

    if str(code_dir) not in sys.path:
        sys.path.insert(0, str(code_dir))

    _ensure_bootstrap_dirs(data_dir, code_dir)
    _configure_logging(data_dir / "logs")

    app = build_desktop_app()
    config = uvicorn.Config(
        app,
        host=args.host,
        port=args.port,
        reload=False,
        log_level="info",
        log_config=None,
        access_log=False,
    )
    server = uvicorn.Server(config)

    def _request_shutdown() -> None:
        server.should_exit = True

    app.state.request_shutdown = _request_shutdown

    logging.getLogger("soulflow.desktop").info(
        "SoulFlow sidecar booting v%s on http://%s:%s (code=%s, data=%s)",
        args.version,
        args.host,
        args.port,
        code_dir,
        data_dir,
    )
    server.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
