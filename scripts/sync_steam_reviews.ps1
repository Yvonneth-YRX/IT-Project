param(
    [ValidateRange(1, 10000)]
    [int]$Limit = 100,
    [ValidateRange(0, 168)]
    [int]$StaleHours = 24
)

$projectRoot = Split-Path -Parent $PSScriptRoot
$python = Join-Path $projectRoot ".venv\Scripts\python.exe"

if (-not (Test-Path -LiteralPath $python)) {
    throw "Project virtual environment was not found at $python"
}

& $python (Join-Path $projectRoot "manage.py") sync_steam_reviews `
    --limit $Limit `
    --stale-hours $StaleHours

exit $LASTEXITCODE
