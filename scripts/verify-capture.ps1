# Controlled fixtures only. Does not claim capture jobs or visit public websites.
$ErrorActionPreference = 'Stop'
$capturePreviousBrowserFlag = $env:OUTREACH_TEST_CAPTURE_BROWSER
$capturePreviousSendMode = $env:SEND_MODE
$captureTranscriptStarted = $false
Push-Location (Split-Path -Parent $PSScriptRoot)
try {
    $capturePython = Join-Path (Get-Location).Path '.venv\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $capturePython)) { throw 'Project Python environment is missing.' }
    if ($env:TEST_DATABASE_URL) { throw 'Unset TEST_DATABASE_URL for this local SQLite fixture verification.' }
    $captureRunDirectory = Join-Path (Get-Location).Path ('output\browser-verification-' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $captureRunDirectory | Out-Null
    # Nested immutable MIME-export paths exceed Windows path limits beneath the
    # long log directory. Create a separate short, exclusive disposable root.
    $captureTestRoot = Join-Path (Get-Location).Path ('output\ct-' + [guid]::NewGuid().ToString('N').Substring(0, 8))
    New-Item -ItemType Directory -Path $captureTestRoot | Out-Null
    Start-Transcript -LiteralPath (Join-Path $captureRunDirectory 'transcript.txt') | Out-Null
    $captureTranscriptStarted = $true
    Write-Host "Logs, diagnostics and disposable test artifacts: $captureRunDirectory"
    Write-Host "Disposable test root: $captureTestRoot"
    $captureDockerOS = & docker --context default info --format '{{.OSType}}'
    if ($LASTEXITCODE -ne 0 -or $captureDockerOS -ne 'linux') { throw 'The default Docker context must access a healthy Linux engine.' }

    & docker --context default build --pull -t outreach-capture:1 .\capture-runtime
    if ($LASTEXITCODE -ne 0) { throw 'Capture image build failed; no tests or captures started.' }
    $env:OUTREACH_TEST_CAPTURE_BROWSER = '1'
    $env:SEND_MODE = 'dry-run'

    # Every temp/cache path is new. Never clear a cache or reuse --basetemp,
    # which pytest would delete. Cache warnings remain visible and fail the run.
    $redirectArgs = @('-m', 'pytest', 'tests/test_capture.py::test_controlled_chromium_capture[redirect-success]',
                      '--basetemp', (Join-Path $captureTestRoot 'r'), '-o', "cache_dir=$captureRunDirectory\redirect-cache",
                      '-W', 'error::pytest.PytestCacheWarning', '--tb=short', '--junitxml', (Join-Path $captureRunDirectory 'redirect.xml'))
    & $capturePython @redirectArgs
    if ($LASTEXITCODE -ne 0) { throw 'Redirect fixture failed; see its runtime-diagnostics directory. Full suite and doctor were not run.' }

    $suiteArgs = @('-m', 'pytest', '--basetemp', (Join-Path $captureTestRoot 's'), '-o', "cache_dir=$captureRunDirectory\suite-cache",
                   '-W', 'error::pytest.PytestCacheWarning', '--tb=short', '--junitxml', (Join-Path $captureRunDirectory 'suite.xml'))
    & $capturePython @suiteArgs
    if ($LASTEXITCODE -ne 0) { throw 'Full browser-enabled suite failed; capture-doctor was not run.' }

    & $capturePython -m app capture-doctor --verify
    if ($LASTEXITCODE -ne 0) { throw 'Capture doctor failed. External capture remains disabled.' }
    Write-Host "Verification passed. No capture jobs were run. Logs: $captureRunDirectory"
} finally {
    $env:OUTREACH_TEST_CAPTURE_BROWSER = $capturePreviousBrowserFlag
    $env:SEND_MODE = $capturePreviousSendMode
    if ($captureTranscriptStarted) { Stop-Transcript | Out-Null }
    Pop-Location
}
