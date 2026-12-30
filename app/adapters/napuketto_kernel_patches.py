"""Idempotent compatibility patches for the bundled @napuketto/kernel build."""
from __future__ import annotations

from pathlib import Path

from app.utils.fs import atomic_write_text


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


def ensure_kernel_patches(root: Path | None) -> tuple[bool, list[str]]:
    """Apply all idempotent Solivaga compatibility patches to `@napuketto/kernel`."""
    reasons: list[str] = []
    if ensure_kernel_reply_patch(root):
        reasons.append("引用消息解析")
    if ensure_kernel_pic_grace_patch(root):
        reasons.append("入站图片落盘等待")
    if ensure_kernel_qr_fallback_patch(root):
        reasons.append("登录自动回退扫码")
    return bool(reasons), reasons
