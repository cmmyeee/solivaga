from __future__ import annotations

import asyncio
import json
import os
import shlex
import subprocess
import tempfile
from pathlib import Path
from typing import Callable
from PIL import Image


# Force UTF-8 on PowerShell stdout in no-console desktop sidecars. The BOM-less encoder
# avoids json.loads() choking on a leading \ufeff while keeping Chinese OCR text intact.
_PS_UTF8_PRELUDE = (
    "$ErrorActionPreference='Stop';"
    "$utf8=New-Object System.Text.UTF8Encoding($false);"
    "[Console]::OutputEncoding=$utf8;$OutputEncoding=$utf8;"
)
_SUBPROC_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def bigram_similarity(a: str, b: str) -> float:
    sa = "".join(a.split()).lower()
    sb = "".join(b.split()).lower()
    if not sa or not sb:
        return 0.0
    if sa == sb:
        return 1.0
    if len(sa) == 1 or len(sb) == 1:
        return 1.0 if sa in sb or sb in sa else 0.0
    ba = {sa[i : i + 2] for i in range(len(sa) - 1)}
    bb = {sb[i : i + 2] for i in range(len(sb) - 1)}
    union = len(ba | bb)
    return len(ba & bb) / union if union else 0.0


def _run_windows_ocr_sync(png_path: Path) -> str:
    """Runs built-in Windows.Media.Ocr via PowerShell without extra pip weights."""
    ps_script = (
        _PS_UTF8_PRELUDE
        + "Add-Type -AssemblyName System.Runtime.WindowsRuntime;"
        "$null=[Windows.Storage.StorageFile,Windows.Storage,ContentType=WindowsRuntime];"
        "$null=[Windows.Graphics.Imaging.BitmapDecoder,Windows.Graphics,ContentType=WindowsRuntime];"
        "$null=[Windows.Media.Ocr.OcrEngine,Windows.Foundation,ContentType=WindowsRuntime];"
        "function Await($op,$res){"
        "$m=[System.WindowsRuntimeSystemExtensions].GetMethods()|Where-Object{$_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.IsGenericMethod}|Select-Object -First 1;"
        "$t=$m.MakeGenericMethod($res).Invoke($null,@($op));$t.Wait();return $t.Result};"
        f"$f=Await([Windows.Storage.StorageFile]::GetFileFromPathAsync('{str(png_path).replace(chr(39), chr(39)*2)}'))([Windows.Storage.StorageFile]);"
        "$s=Await($f.OpenAsync([Windows.Storage.FileAccessMode]::Read))([Windows.Storage.Streams.IRandomAccessStream]);"
        "$d=Await([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($s))([Windows.Graphics.Imaging.BitmapDecoder]);"
        "$b=Await($d.GetSoftwareBitmapAsync())([Windows.Graphics.Imaging.SoftwareBitmap]);"
        "$e=[Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages();"
        "if($null -eq $e){''}else{$r=Await($e.RecognizeAsync($b))([Windows.Media.Ocr.OcrResult]);$r.Text}"
    )
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_script],
        capture_output=True,
        text=True,
        timeout=8,
        encoding="utf-8",
        errors="replace",
        creationflags=_SUBPROC_NO_WINDOW,
    )
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


def _run_windows_ocr_lines_sync(png_path: Path) -> list[dict]:
    """逐行 OCR（带行 y/高度），给长截图按行坐标剔掉状态栏用；失败返回空列表。"""
    ps_script = (
        _PS_UTF8_PRELUDE
        + "Add-Type -AssemblyName System.Runtime.WindowsRuntime;"
        "$null=[Windows.Storage.StorageFile,Windows.Storage,ContentType=WindowsRuntime];"
        "$null=[Windows.Graphics.Imaging.BitmapDecoder,Windows.Graphics,ContentType=WindowsRuntime];"
        "$null=[Windows.Media.Ocr.OcrEngine,Windows.Foundation,ContentType=WindowsRuntime];"
        "function Await($op,$res){"
        "$m=[System.WindowsRuntimeSystemExtensions].GetMethods()|Where-Object{$_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.IsGenericMethod}|Select-Object -First 1;"
        "$t=$m.MakeGenericMethod($res).Invoke($null,@($op));$t.Wait();return $t.Result};"
        f"$f=Await([Windows.Storage.StorageFile]::GetFileFromPathAsync('{str(png_path).replace(chr(39), chr(39)*2)}'))([Windows.Storage.StorageFile]);"
        "$s=Await($f.OpenAsync([Windows.Storage.FileAccessMode]::Read))([Windows.Storage.Streams.IRandomAccessStream]);"
        "$d=Await([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($s))([Windows.Graphics.Imaging.BitmapDecoder]);"
        "$b=Await($d.GetSoftwareBitmapAsync())([Windows.Graphics.Imaging.SoftwareBitmap]);"
        "$e=[Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages();"
        "if($null -eq $e){'[]'}else{$r=Await($e.RecognizeAsync($b))([Windows.Media.Ocr.OcrResult]);"
        "$o=@();foreach($ln in $r.Lines){$t=$ln.Text;if(-not $t){continue};$y=0;$hh=0;"
        "foreach($w in $ln.Words){$rc=$w.BoundingRect;$y=[int]$rc.Y;$hh=[int]$rc.Height;break};"
        "$o+=[pscustomobject]@{y=$y;h=$hh;t=$t}};ConvertTo-Json -InputObject @($o) -Compress}"
    )
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_script],
        capture_output=True,
        text=True,
        timeout=12,
        encoding="utf-8",
        errors="replace",
        creationflags=_SUBPROC_NO_WINDOW,
    )
    if proc.returncode != 0:
        return []
    body = proc.stdout.strip()
    if not body:
        return []
    try:
        data = json.loads(body)
    except Exception:
        return []
    if isinstance(data, dict):
        data = [data]
    out: list[dict] = []
    for it in data or []:
        if not isinstance(it, dict):
            continue
        t = str(it.get("t") or "").strip()
        if not t:
            continue
        try:
            y = int(it.get("y") or 0)
        except Exception:
            y = 0
        try:
            hh = int(it.get("h") or 0)
        except Exception:
            hh = 0
        out.append({"y": y, "h": hh, "text": t})
    return out


def _run_windows_ocr_words_sync(png_path: Path) -> list[dict]:
    """逐**词** OCR（带 y/高度）。Windows OCR 常把整屏并成一行，只有词级坐标才能

    把顶部状态栏那种界面噪声按位置剔掉；失败返回空列表。"""
    ps_script = (
        _PS_UTF8_PRELUDE
        + "Add-Type -AssemblyName System.Runtime.WindowsRuntime;"
        "$null=[Windows.Storage.StorageFile,Windows.Storage,ContentType=WindowsRuntime];"
        "$null=[Windows.Graphics.Imaging.BitmapDecoder,Windows.Graphics,ContentType=WindowsRuntime];"
        "$null=[Windows.Media.Ocr.OcrEngine,Windows.Foundation,ContentType=WindowsRuntime];"
        "function Await($op,$res){"
        "$m=[System.WindowsRuntimeSystemExtensions].GetMethods()|Where-Object{$_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.IsGenericMethod}|Select-Object -First 1;"
        "$t=$m.MakeGenericMethod($res).Invoke($null,@($op));$t.Wait();return $t.Result};"
        f"$f=Await([Windows.Storage.StorageFile]::GetFileFromPathAsync('{str(png_path).replace(chr(39), chr(39)*2)}'))([Windows.Storage.StorageFile]);"
        "$s=Await($f.OpenAsync([Windows.Storage.FileAccessMode]::Read))([Windows.Storage.Streams.IRandomAccessStream]);"
        "$d=Await([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($s))([Windows.Graphics.Imaging.BitmapDecoder]);"
        "$b=Await($d.GetSoftwareBitmapAsync())([Windows.Graphics.Imaging.SoftwareBitmap]);"
        "$e=[Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages();"
        "if($null -eq $e){''}else{$r=Await($e.RecognizeAsync($b))([Windows.Media.Ocr.OcrResult]);"
        "foreach($ln in $r.Lines){foreach($w in $ln.Words){$rc=$w.BoundingRect;"
        "if($w.Text -and $w.Text.Trim()){('{0}|||{1}|||{2}' -f [int]$rc.Y,[int]$rc.Height,$w.Text)}}}}"
    )
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_script],
        capture_output=True,
        text=True,
        timeout=12,
        encoding="utf-8",
        errors="replace",
        creationflags=_SUBPROC_NO_WINDOW,
    )
    if proc.returncode != 0:
        return []
    out: list[dict] = []
    for row in proc.stdout.splitlines():
        bits = row.split("|||", 2)
        if len(bits) != 3:
            continue
        txt = bits[2].strip()
        if not txt:
            continue
        try:
            y = int(bits[0])
        except Exception:
            y = 0
        try:
            hh = int(bits[1])
        except Exception:
            hh = 0
        out.append({"y": y, "h": hh, "text": txt})
    return out


class BandSplitOCR:
    """3-band overlapping OCR (0-38% / 32-72% / 66-100%) with double-pass stability filter."""

    BANDS = ((0.0, 0.38, 2), (0.32, 0.72, 2), (0.66, 1.0, 3))

    def __init__(self, custom_cmd: str = "", hook: Callable[[Image.Image], str] | None = None) -> None:
        self.custom_cmd = custom_cmd.strip()
        self.hook = hook
        # line -> (first_seen_ts, best_line)
        self._pending: dict[str, tuple[float, str]] = {}
        self._emitted_recent: dict[str, float] = {}

    def _build_custom_argv(self, file_path: str) -> list[str]:
        """Turn the configured `ocr_cmd` template into an argv list — never a shell string.

        `{file}` is substituted with the temp PNG path (appended when the template has no
        placeholder). Shell metacharacters are intentionally NOT interpreted: this value is
        editable from the console, so `shell=True` would be a remote-code-execution hook.
        """
        template = self.custom_cmd
        if "{file}" in template:
            cmd = template.replace("{file}", file_path)
            append_file = False
        else:
            cmd = template
            append_file = True
        try:
            # posix=False keeps Windows backslashes intact; quotes are stripped below.
            parts = shlex.split(cmd, posix=(os.name != "nt"))
        except ValueError:
            return []
        argv = [p.strip().strip('"').strip("'") for p in parts]
        argv = [p for p in argv if p]
        if append_file and argv:
            argv.append(file_path)
        return argv

    def _recognize_crop_sync(self, crop: Image.Image) -> str:
        if self.hook is not None:
            return str(self.hook(crop) or "").strip()
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
            tmp_path = Path(tf.name)
        try:
            crop.save(tmp_path, format="PNG")
            if self.custom_cmd:
                argv = self._build_custom_argv(str(tmp_path))
                if not argv:
                    return ""
                proc = subprocess.run(
                    argv,
                    shell=False,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=8,
                    creationflags=_SUBPROC_NO_WINDOW,
                )
                out = proc.stdout.strip()
                try:
                    data = json.loads(out)
                    if isinstance(data, dict):
                        return str(data.get("text") or "").strip()
                except Exception:
                    return out
                return out
            return _run_windows_ocr_sync(tmp_path)
        except Exception:
            return ""
        finally:
            tmp_path.unlink(missing_ok=True)

    async def scan_image(self, image: Image.Image) -> list[str]:
        w, h = image.size
        tasks = []
        for top_r, bot_r, scale in self.BANDS:
            y0 = max(0, int(h * top_r))
            y1 = min(h, int(h * bot_r))
            if y1 <= y0:
                continue
            crop = image.crop((0, y0, w, y1))
            if scale > 1 and crop.width * scale <= 3840:
                crop = crop.resize((crop.width * scale, crop.height * scale), Image.Resampling.BILINEAR)
            tasks.append(asyncio.to_thread(self._recognize_crop_sync, crop))

        results = await asyncio.gather(*tasks, return_exceptions=True)
        lines: list[str] = []
        for r in results:
            if isinstance(r, str) and r.strip():
                for ln in r.splitlines():
                    s = ln.strip()
                    if len(s) >= 2 and s not in lines:
                        lines.append(s)
        return lines

    def filter_stable_lines(self, lines: list[str], now_sec: float) -> list[str]:
        """Only emit a line after being recognized twice >=1.2s apart with bigram similarity >=0.85."""
        # Prune stale candidates older than 15s
        for k in [k for k, (ts, _) in self._pending.items() if now_sec - ts > 15.0]:
            self._pending.pop(k, None)
        for k in [k for k, ts in self._emitted_recent.items() if now_sec - ts > 30.0]:
            self._emitted_recent.pop(k, None)

        confirmed: list[str] = []
        for ln in lines:
            if any(bigram_similarity(ln, prev) >= 0.90 for prev in self._emitted_recent):
                continue
            matched_key = None
            for key in self._pending:
                if bigram_similarity(ln, key) >= 0.85:
                    matched_key = key
                    break
            if matched_key is None:
                self._pending[ln] = (now_sec, ln)
            else:
                first_ts, first_txt = self._pending[matched_key]
                if now_sec - first_ts >= 1.2:
                    self._pending.pop(matched_key, None)
                    self._emitted_recent[first_txt] = now_sec
                    confirmed.append(first_txt)
        return confirmed
