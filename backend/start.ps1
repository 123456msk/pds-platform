param([switch]$NoWorker)
$ErrorActionPreference = 'Stop'
$python = Join-Path (Split-Path $PSScriptRoot -Parent) '.venv\python.exe'
if (-not (Test-Path -LiteralPath $python)) { throw '缺少 根目录 .venv 环境，请先按 backend/README.md 安装。' }
if ($NoWorker) { $env:PDS_SKIP_WORKER = '1' }
Push-Location $PSScriptRoot
try { & $python -B -m app.main; exit $LASTEXITCODE }
finally { Pop-Location }
