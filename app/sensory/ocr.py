from __future__ import annotations

import os
import subprocess
from pathlib import Path


# Force UTF-8 on PowerShell stdout in no-console desktop sidecars. The BOM-less encoder
# avoids json.loads() choking on a leading \ufeff while keeping Chinese OCR text intact.
_PS_UTF8_PRELUDE = (
    "$ErrorActionPreference='Stop';"
    "$utf8=New-Object System.Text.UTF8Encoding($false);"
    "[Console]::OutputEncoding=$utf8;$OutputEncoding=$utf8;"
)
_SUBPROC_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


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

