<#
.SYNOPSIS
Prepare a campaign-mailer review batch locally: ledger, import, campaign, render, status, dry run.

.DESCRIPTION
Local writes only. Never reads credentials, never contacts Gmail, never approves
messages, never resumes the mailer and never sends. Safe to rerun after a partial
failure:
  - the ledger is created once by mail-init and otherwise inspected and reused;
  - configuration files are written once and never overwritten silently;
  - the campaign is read from the ledger and reused only if its stored
    configuration matches exactly;
  - re-importing the same CSV changes no lead and records no second eligibility;
  - rendering writes a new review folder and records no approval.
Every package must be named explicitly; nothing defaults to a recipient.
A package whose mockups are part of its content needs its own raster bundle in
-Raster (PACKAGE_ID=BUNDLE_ID:MANIFEST_SHA256, from concept-raster); otherwise
its message is reported as blocked.

.EXAMPLE
$prepare = @{
    Campaign = 'spring-batch-1'; TargetCountry = @('US'); Reviewer = 'Your Name'
    CampaignEvidence = 'Who this campaign targets and why'
    CsvPath = 'input\contacts.csv'
    SenderConfigSource = 'config\sender.json'
    PackageId = @('<package id>', '<package id>')
}
& .\scripts\mailer-prepare.ps1 @prepare
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)] [string] $Campaign,
    [Parameter(Mandatory)] [string[]] $TargetCountry,
    [Parameter(Mandatory)] [string] $Reviewer,
    [Parameter(Mandatory)] [string] $CampaignEvidence,
    [Parameter(Mandatory)] [string] $CsvPath,
    # Optional: a valid email address needs no separate assessment. Give both only if you hold real consent records.
    [string] $ConsentAttestation,
    [string] $AttestedBy,
    [Parameter(Mandatory)] [string] $SenderConfigSource,
    [Parameter(Mandatory)] [string[]] $PackageId,
    # PACKAGE_ID=BUNDLE_ID:MANIFEST_SHA256 for each package whose own mockups are sent inline (concept-raster output).
    [string[]] $Raster = @(),
    [ValidateRange(1, 500)] [int] $DailyLimit = 20,
    [ValidateRange(1, 50)] [int] $WindowLimit = 1,
    [ValidateRange(60, 86400)] [int] $WindowSeconds = 120,
    [ValidateRange(30, 300)] [int] $PollMaxAgeSeconds = 120,
    [ValidateSet('gmail-controlled-test', 'mocked-api')] [string] $EvidenceKind = 'gmail-controlled-test',
    [switch] $AllowRowErrors,
    [switch] $OpenReview,
    [string] $RepoRoot = (Split-Path -Parent $PSScriptRoot),
    [string] $Python
)
Set-StrictMode -Version 3
$ErrorActionPreference = 'Stop'

$RepoRoot = (Resolve-Path -LiteralPath $RepoRoot).Path
if (-not $Python) { $Python = Join-Path $RepoRoot '.venv\Scripts\python.exe' }
if (-not (Test-Path -LiteralPath $Python)) { throw "Python not found: $Python (pass -Python)." }
$Inputs = Join-Path $RepoRoot 'output\mailer-inputs'
$Ledger = Join-Path $RepoRoot 'output\mailer\mail.db'
$Manifest = Join-Path $RepoRoot 'output\mailer\mail.json'
$Utf8 = New-Object System.Text.UTF8Encoding($false)

foreach ($id in $PackageId) {
    if ($id -notmatch '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$') { throw "Not a package id: $id" }
}
if (@($PackageId | Select-Object -Unique).Count -ne $PackageId.Count) { throw 'A package is listed twice.' }
if ([bool]$ConsentAttestation -ne [bool]$AttestedBy) { throw 'Give -ConsentAttestation and -AttestedBy together, or neither.' }
foreach ($item in $Raster) {
    if ($item -notmatch '^([0-9a-f-]{36})=[0-9a-f-]{36}:[0-9a-f]{64}$' -or $PackageId -notcontains $Matches[1]) {
        throw "Not a raster for a listed package (PACKAGE_ID=BUNDLE_ID:MANIFEST_SHA256): $item"
    }
}

function Invoke-App {
    # Runs one CLI command with an argument array; returns parsed JSON; throws on a nonzero exit.
    param([string[]] $Arguments, [switch] $KeepOnFailure)
    $lines = & $Python -B -m app @Arguments
    $code = $LASTEXITCODE
    $text = ($lines -join "`n").Trim()
    $result = $null
    if ($text.StartsWith('{')) { $result = $text | ConvertFrom-Json }
    if ($code -ne 0 -and -not ($KeepOnFailure -and $null -ne $result)) {
        throw "python -m app $($Arguments[0]) stopped (exit $code); see the message above. Nothing was sent."
    }
    return [pscustomobject]@{ Code = $code; Result = $result }
}

function Write-Config {
    # Writes a JSON configuration once. An existing file is reused only when identical; never overwritten.
    param([string] $Path, $Value)
    $json = $Value | ConvertTo-Json -Depth 10
    $wanted = $Value | ConvertTo-Json -Depth 10 -Compress
    if (Test-Path -LiteralPath $Path) {
        $existing = Get-Content -Raw -Encoding utf8 -LiteralPath $Path | ConvertFrom-Json | ConvertTo-Json -Depth 10 -Compress
        if ($existing -ne $wanted) {
            throw "$Path already exists with different content; it was not overwritten. Compare it with the requested values and resolve by hand."
        }
        return 'reused'
    }
    [System.IO.File]::WriteAllText($Path, $json + "`n", $Utf8)
    return 'written'
}

function Get-Status {
    param([string] $Name)
    $arguments = @('mail-status', '--database', $Ledger)
    if ($Name) { $arguments += @('--campaign', $Name) }
    return (Invoke-App $arguments).Result
}

function Assert-Paused {
    param($Status)
    if (-not $Status.paused -or $Status.enabled) {
        # Pausing only adds a stop; this script never resumes.
        $null = Invoke-App @('mail-pause', '--database', $Ledger, '--reason', 'Preparation keeps the mailer paused', '--operator', $Reviewer)
        $Status = Get-Status
    }
    if (-not $Status.paused -or $Status.enabled) { throw 'The mailer is not paused; stopping.' }
    return $Status
}

$savedEncoding = [Console]::OutputEncoding
$savedMode = $env:SEND_MODE
$savedIo = $env:PYTHONIOENCODING
Push-Location -LiteralPath $RepoRoot
try {
    [Console]::OutputEncoding = $Utf8
    $env:PYTHONIOENCODING = 'utf-8'
    $env:SEND_MODE = 'dry-run'
    $summary = [ordered]@{}
    New-Item -ItemType Directory -Force -Path $Inputs | Out-Null

    # 1. Ledger: create once through mail-init, otherwise inspect and reuse.
    $limits = [ordered]@{ version = 1; evidence_kind = $EvidenceKind; daily_limit = $DailyLimit; window_limit = $WindowLimit
                          window_seconds = $WindowSeconds; poll_max_age_seconds = $PollMaxAgeSeconds }
    $mailerConfig = Join-Path $Inputs 'mailer.json'
    $summary.mailer_config = Write-Config $mailerConfig $limits
    $hasLedger = Test-Path -LiteralPath $Ledger
    $hasManifest = Test-Path -LiteralPath $Manifest
    if ($hasLedger -ne $hasManifest) {
        throw "Incomplete mailer ledger ($Ledger / $Manifest). It was not reinitialized; inspect it before continuing."
    }
    if ($hasLedger) {
        $status = Get-Status
        $summary.ledger = 'reused'
    } else {
        $status = (Invoke-App @('mail-init', '--config', $mailerConfig)).Result
        $summary.ledger = 'initialized'
    }
    foreach ($key in 'daily_limit', 'window_limit', 'window_seconds', 'poll_max_age_seconds') {
        if ($status.limits.$key -ne $limits[$key]) {
            throw "The existing ledger has $key=$($status.limits.$key), not $($limits[$key]). Limits were not changed."
        }
    }
    $status = Assert-Paused $status

    # Predecessor evidence must be byte-identical to what mail-init recorded.
    $record = (Get-Content -Raw -Encoding utf8 -LiteralPath $Manifest | ConvertFrom-Json).record
    $pinned = @()
    if ($record.source_database) { $pinned += [pscustomobject]@{ path = $record.source_database; sha256 = $record.source_sha256 } }
    $pinned += @($record.runtimes)
    foreach ($file in $pinned) {
        # Recorded paths are project-relative so a moved project folder keeps working.
        $pinnedPath = if ([System.IO.Path]::IsPathRooted($file.path)) { $file.path } else { Join-Path $RepoRoot $file.path }
        if ((Get-FileHash -Algorithm SHA256 -LiteralPath $pinnedPath).Hash.ToLowerInvariant() -ne $file.sha256) {
            throw "Protected predecessor evidence changed: $($file.path). Stop and investigate."
        }
    }
    $summary.predecessor = if ($record.predecessor) { $record.predecessor.context } else { $null }
    $summary.predecessor_files_unchanged = $pinned.Count

    # 2. Import (a valid address is enough); the optional attestation is recorded only where no record exists.
    $importArgs = @('mail-import', $CsvPath, '--database', $Ledger)
    if ($ConsentAttestation) { $importArgs += @('--consent-attestation', $ConsentAttestation, '--attested-by', $AttestedBy) }
    $import = Invoke-App $importArgs -KeepOnFailure
    $errors = @($import.Result.errors)
    if ($errors.Count -and -not $AllowRowErrors) {
        $errors | ForEach-Object { Write-Warning "CSV row $($_.row): $($_.error)" }
        throw 'The CSV has invalid rows (listed above); valid rows were imported. Fix them, or rerun with -AllowRowErrors.'
    }
    $summary.import = [ordered]@{ inserted = $import.Result.inserted; duplicate = $import.Result.duplicate
                                  row_errors = $errors.Count
                                  eligibility_recorded = @($import.Result.eligibility_recorded).Count
                                  eligibility_unchanged = @($import.Result.eligibility_unchanged).Count }

    # 3. Campaign: read the stored registration; reuse only an exact match, otherwise create it.
    $wantedCampaign = [ordered]@{ campaign = $Campaign; target_countries = @($TargetCountry); reviewer = $Reviewer
                                  purpose = 'commercial'; evidence = $CampaignEvidence }
    $stored = (Get-Status $Campaign).campaigns.$Campaign
    if (-not $stored.registered) {
        $campaignConfig = Join-Path $Inputs "campaign-$Campaign.json"
        $null = Write-Config $campaignConfig $wantedCampaign
        $null = Invoke-App @('campaign-create', '--config', $campaignConfig, '--database', $Ledger)
        $stored = (Get-Status $Campaign).campaigns.$Campaign
        $summary.campaign = 'created'
    } else {
        $summary.campaign = 'reused'
    }
    $config = $stored.configuration
    if (-not $stored.registered -or $config.purpose -ne 'commercial' -or $config.reviewer -ne $Reviewer -or
            $config.evidence -ne $CampaignEvidence -or
            ((@($config.target_countries) | ConvertTo-Json -Compress) -ne (@($TargetCountry | ForEach-Object { $_.ToUpperInvariant() }) | ConvertTo-Json -Compress))) {
        throw "Campaign $Campaign is registered with a different configuration; it is immutable and was not changed. Use a new campaign name."
    }
    $summary.campaign_record_sha256 = $config.record_sha256

    # 4. Sender configuration for this campaign (same identity, footer and signature as the source).
    $source = Get-Content -Raw -Encoding utf8 -LiteralPath $SenderConfigSource | ConvertFrom-Json
    $configuredSender = (& $Python -B -c 'from app import identity; print(identity.load().sender_email)')
    if ($LASTEXITCODE -ne 0) { throw 'The business identity is not configured; fill in config/business.json first.' }
    if ($source.from_email -ne $configuredSender) { throw "The sender configuration must use the configured sender $configuredSender." }
    $sender = [ordered]@{}
    foreach ($property in $source.PSObject.Properties) { $sender[$property.Name] = $property.Value }
    $sender.config_id = "mailer-$Campaign"
    $senderConfig = Join-Path $Inputs "sender-$Campaign.json"
    $summary.sender_config = Write-Config $senderConfig $sender

    # 5. Render one review batch (files only; no approval).
    $packages = @(); foreach ($id in $PackageId) { $packages += @('--package', $id) }
    $rasters = @($Raster | ForEach-Object { '--raster'; $_ })
    $render = (Invoke-App (@('mail-render', '--database', $Ledger, '--campaign', $Campaign, '--sender-config', $senderConfig) + $packages + $rasters)).Result
    $pointer = Join-Path $Inputs "$Campaign-latest-batch.txt"
    [System.IO.File]::WriteAllText($pointer, $render.batch_file + "`n", $Utf8)
    $summary.review_html = $render.review_html
    $summary.batch_file = $render.batch_file
    $summary.batch_sha256 = $render.batch_sha256
    $summary.messages = @($render.messages | ForEach-Object { [ordered]@{ to = $_.to; company = $_.company; blockers = @($_.blockers) } })

    # 6. Offline status and dry run; the mailer stays paused.
    $status = Assert-Paused (Get-Status $Campaign)
    $dry = (Invoke-App @('mail-send', '--database', $Ledger, '--campaign', $Campaign, '--limit', [string]$PackageId.Count)).Result
    if ($dry.mode -ne 'dry-run' -or $dry.submissions -ne 0 -or $dry.gmail_requests -ne 0) { throw 'The dry run did not stay offline.' }
    $summary.status = [ordered]@{ paused = $status.paused; enabled = $status.enabled; global_blockers = @($status.global_blockers)
                                  counts = $status.campaigns.$Campaign.counts; mailbox_coverage = $status.mailbox.coverage
                                  limits = $status.limits }
    $summary.dry_run = [ordered]@{ would_send = @($dry.would_send); global_blockers = @($dry.global_blockers); submissions = 0 }
    $summary.ledger_path = $Ledger
    $summary.emails_sent = 0
    $summary | ConvertTo-Json -Depth 10
    if ($OpenReview) { Start-Process $render.review_html }
} finally {
    Pop-Location
    [Console]::OutputEncoding = $savedEncoding
    $env:SEND_MODE = $savedMode
    $env:PYTHONIOENCODING = $savedIo
}
