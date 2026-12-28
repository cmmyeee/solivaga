param(
    [switch]$Full,
    [switch]$RuffStats
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$PyCandidates = @(
    (Join-Path $env:LOCALAPPDATA "Programs\Python\Python312\python.exe"),
    (Join-Path $RepoRoot ".venv\Scripts\python.exe")
)
$PythonExe = $PyCandidates | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
if (-not $PythonExe) {
    $PythonExe = (Get-Command python -ErrorAction Stop).Source
}

Push-Location $RepoRoot
try {
    Write-Host "==> 1/2 ruff check (high-signal bug gate)" -ForegroundColor Cyan
    $ruffCmd = Get-Command ruff -ErrorAction SilentlyContinue
    if ($ruffCmd) {
        if ($RuffStats) {
            ruff check app scripts --select ALL --ignore D,ANN,COM,T20,EM,TRY003,ERA,FIX,TD --statistics
        } else {
            ruff check app scripts --output-format concise
        }
        $ruffRc = $LASTEXITCODE
        if ($ruffRc -ne 0) {
            Write-Host "[WARN/FAIL] ruff found issues (exit $ruffRc)" -ForegroundColor Yellow
            if (-not $RuffStats) {
                exit $ruffRc
            }
        }
    } else {
        Write-Host "[SKIP] ruff not installed in PATH." -ForegroundColor DarkGray
    }

    Write-Host "==> 2/2 memory_bank check" -ForegroundColor Cyan
    $mbScript = Join-Path $RepoRoot "scripts\memory_bank.py"
    if (Test-Path $mbScript) {
        $env:PYTHONDONTWRITEBYTECODE = "1"
        & $PythonExe $mbScript check
        if ($LASTEXITCODE -ne 0) {
            exit $LASTEXITCODE
        }
    } else {
        Write-Host "[SKIP] memory_bank.py absent (public export)." -ForegroundColor DarkGray
    }

    if ($Full) {
        Write-Host "==> Full: pytest" -ForegroundColor Cyan
        $env:PYTHONPATH = "$RepoRoot;$RepoRoot\.venv\Lib\site-packages"
        & $PythonExe -m pytest (Join-Path $RepoRoot "tests") -p no:cacheprovider -q
        if ($LASTEXITCODE -ne 0) {
            exit $LASTEXITCODE
        }

        Write-Host "==> Full: node --check web/app.js" -ForegroundColor Cyan
        node --check (Join-Path $RepoRoot "web\app.js")
        if ($LASTEXITCODE -ne 0) {
            exit $LASTEXITCODE
        }
    }

    Write-Host "[OK] check_repo passed." -ForegroundColor Green
}
finally {
    Pop-Location
}
