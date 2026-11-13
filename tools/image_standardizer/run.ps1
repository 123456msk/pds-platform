param(
    [Parameter(Mandatory=$true)][string]$InputPath,
    [Parameter(Mandatory=$true)][string]$OutputPath,
    [string]$Python = 'python',
    [switch]$DryRun,
    [switch]$OverwriteDerived
)
$ErrorActionPreference = 'Stop'
$arguments = @('-B', '-m', 'pds_image_standardizer', $InputPath, $OutputPath)
if ($DryRun) { $arguments += '--dry-run' }
if ($OverwriteDerived) { $arguments += '--overwrite-derived' }
Push-Location $PSScriptRoot
try { & $Python @arguments; exit $LASTEXITCODE }
finally { Pop-Location }
