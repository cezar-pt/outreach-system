<#
.SYNOPSIS
Capture public website evidence for 1-3 imported contacts, with a transcript log.

.DESCRIPTION
Runs a read-only preflight (selected businesses and capture runtime verification),
then queue-captures, run-captures, capture-report and status. It never sends email.
Capture visits the selected public websites from an isolated Docker browser.
The CSV rows must match imported contacts exactly (company, website, country).

.EXAMPLE
& .\scripts\capture-websites.ps1 -CsvPath 'input\capture-1.csv' -Campaign 'spring-batch-1' -Count 2
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)] [string] $CsvPath,
    [Parameter(Mandatory)] [string] $Campaign,
    [ValidateRange(1, 3)] [int] $Count = 3,
    [string] $Company
)
$ErrorActionPreference = 'Stop'
$captureTranscriptStarted = $false
Push-Location (Split-Path -Parent $PSScriptRoot)
try {
    $capturePython = Join-Path (Get-Location).Path '.venv\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $capturePython)) { throw 'Project Python environment is missing (.venv).' }
    if (-not (Test-Path -LiteralPath $CsvPath)) { throw "Capture CSV not found: $CsvPath" }
    $captureRunDirectory = Join-Path (Get-Location).Path ('output\capture-run-' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $captureRunDirectory | Out-Null
    Start-Transcript -LiteralPath (Join-Path $captureRunDirectory 'transcript.txt') | Out-Null
    $captureTranscriptStarted = $true

    # Read-only preflight before creating requests or claiming network work. Values are passed as
    # arguments, never spliced into Python source.
    $preflight = @'
import json, sys
from pathlib import Path
from app.capture import select_pilot
from app.capture_runtime import require_verified_runtime
from app.config import Settings
from app.db import make_engine
csv_path, campaign, count = sys.argv[1], sys.argv[2], int(sys.argv[3])
settings = Settings.load()
engine = make_engine(settings.database_url)
try:
    selected = select_pilot(engine, Path(csv_path), count, campaign=campaign, active_countries=settings.active_countries)
    require_verified_runtime()
    print(json.dumps({'ready': True, 'companies': [item['company'] for item in selected], 'send_mode': 'dry-run'}))
finally:
    engine.dispose()
'@
    $preflight | & $capturePython - $CsvPath $Campaign $Count
    if ($LASTEXITCODE -ne 0) { throw 'Selection/readiness preflight failed. No requests were queued or claimed.' }

    $scope = @('--pilot-csv', $CsvPath, '--campaign', $Campaign)
    if ($Company) { $scope += @('--company', $Company) }
    $queueArgs = @('-m', 'app', 'queue-captures', '--limit', [string]$Count) + $scope
    & $capturePython @queueArgs
    if ($LASTEXITCODE -ne 0) { throw 'Queueing failed; no captures were started.' }

    $runLimit = if ($Company) { 1 } else { $Count }
    $runArgs = @('-m', 'app', 'run-captures', '--limit', [string]$runLimit) + $scope
    & $capturePython @runArgs
    $captureWorkerExit = $LASTEXITCODE
    & $capturePython -m app capture-report
    $captureReportExit = $LASTEXITCODE
    & $capturePython -m app status
    Write-Host "Capture log: $captureRunDirectory"
    Write-Host 'Review: output\capture-review.html; screenshots/text/manifests: output\captures\<capture-id>\'
    if ($captureWorkerExit -ne 0 -or $captureReportExit -ne 0) {
        throw 'Capture worker or report failed. Inspect the transcript and report; no protections were bypassed.'
    }
    Write-Host 'Capture pass finished. Check per-business results; blocked/timeout/error outcomes are not successes.'
} finally {
    if ($captureTranscriptStarted) { Stop-Transcript | Out-Null }
    Pop-Location
}
