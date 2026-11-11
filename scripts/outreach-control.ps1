<#
.SYNOPSIS
  Start, stop and check the outreach dashboard in the background (no terminal or browser tab needs to stay open).

.DESCRIPTION
  Without -Action a small window opens with Start, Stop and Open dashboard buttons and a live status line; closing
  the window leaves the dashboard running. The dashboard itself runs the automatic-campaign scheduler, keeps one
  instance per workspace (a second start is refused) and keeps campaign progress and pauses across restarts.

  -Action Start    start the dashboard hidden, with sending unlocked unless -NoSending
  -Action Stop     ask it to stop gracefully (a waiting send stops at its pacing wait, never mid-submission)
  -Action Status   print whether it runs (process, port, sending)
  -Action Open     open the dashboard in the browser (private sign-in link)
  -Action EnableAutostart / DisableAutostart   start it at Windows sign-in (a shortcut in the Startup folder)

  -DemoFolder runs the synthetic automatic-campaign demo in that folder instead (scripts\dashboard_demo.py), on
  -Port (default 8769).
  The computer must stay on, awake and online for campaigns to progress.

  The project folder is taken from this script's own location, never from the current folder, so the launcher works
  from Explorer, a shortcut, the Startup folder or any console folder, including paths that contain spaces.
#>
param(
    [ValidateSet('Gui', 'Start', 'Stop', 'Status', 'Open', 'EnableAutostart', 'DisableAutostart')]
    [string]$Action = 'Gui',
    [switch]$NoSending,
    [switch]$Force,
    [string]$DemoFolder,
    [int]$Port = 8769
)
$ErrorActionPreference = 'Stop'
$Project = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$Python = Join-Path $Project '.venv\Scripts\python.exe'
$Workspace = if ($DemoFolder) { [IO.Path]::GetFullPath($DemoFolder) } else { $Project }
# Every Python process started here imports the application from $Project: the module search path is set for this
# launcher process only (an unrelated global PYTHONPATH/PYTHONHOME is ignored) and each process runs in $Project.
$env:PYTHONPATH = $Project
Remove-Item Env:PYTHONHOME -ErrorAction SilentlyContinue
Remove-Item Env:PYTHONSAFEPATH -ErrorAction SilentlyContinue
$script:InstanceDir = $null

function ConvertTo-Argument([string]$value) {
    # Quote one argument for the Windows command line (CommandLineToArgvW rules), so paths with spaces survive.
    if ($value -and $value -notmatch '[\s"]') { return $value }
    $escaped = [regex]::Replace($value, '(\\*)"', { param($m) $m.Groups[1].Value * 2 + '\"' })
    $escaped = [regex]::Replace($escaped, '(\\+)$', { param($m) $m.Groups[1].Value * 2 })
    return '"' + $escaped + '"'
}

function Assert-Python {
    if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
        throw "The project's Python environment was not found at $Python. Create it as described in SETUP_AND_USAGE.md (python -m venv .venv, then install requirements.lock.txt)."
    }
}

function Invoke-ProjectPython([string[]]$Arguments) {
    # Run a short project helper with the project interpreter in the project folder; returns its standard output.
    Assert-Python
    $info = New-Object Diagnostics.ProcessStartInfo
    $info.FileName = $Python
    $info.Arguments = ($Arguments | ForEach-Object { ConvertTo-Argument $_ }) -join ' '
    $info.WorkingDirectory = $Project
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    $info.EnvironmentVariables['PYTHONPATH'] = $Project
    $process = [Diagnostics.Process]::Start($info)
    $errorTask = $process.StandardError.ReadToEndAsync()
    $output = $process.StandardOutput.ReadToEnd()
    $process.WaitForExit()
    $errors = $errorTask.Result
    if ($process.ExitCode -ne 0) {
        $last = ($errors.Trim() -split "`r?`n" | Select-Object -Last 1) -replace '^.*?python\.exe: ', ''
        throw "The project's Python helper failed (exit code $($process.ExitCode)): $last"
    }
    return $output
}

function Get-InstanceDir {
    if ($script:InstanceDir) { return $script:InstanceDir }
    $dir = (Invoke-ProjectPython @('-B', '-m', 'app.instance', $Workspace)).Trim()
    if (-not $dir) { throw 'The project helper did not report the instance folder.' }
    $script:InstanceDir = $dir
    return $dir
}

function Get-State {
    $dir = Get-InstanceDir
    $file = Join-Path $dir 'instance.json'
    if (-not (Test-Path -LiteralPath $file)) { return @{ Running = $false; Text = 'Not running.'; Dir = $dir } }
    $info = Get-Content -LiteralPath $file -Raw | ConvertFrom-Json
    $process = Get-Process -Id $info.pid -ErrorAction SilentlyContinue
    if (-not $process -or $process.ProcessName -notlike 'python*') {
        return @{ Running = $false; Text = 'Not running (the last run ended unexpectedly).'; Dir = $dir }
    }
    $alive = $false
    try {
        Invoke-WebRequest -Uri "$($info.url)/api/session" -UseBasicParsing -TimeoutSec 5 -ErrorAction Stop | Out-Null
        $alive = $true
    } catch {
        if ($_.Exception.Response) { $alive = $true }   # 401 without a session: the server answers
    }
    $sending = if ($info.enable_sending) { 'sending unlocked' } else { 'sending locked' }
    $since = [DateTimeOffset]::FromUnixTimeSeconds([int64]$info.written_at).LocalDateTime.ToString('g')
    $state = if ($alive) { 'Running' } else { 'Starting or not answering' }
    $stopping = if (Test-Path -LiteralPath (Join-Path $dir 'stop.request')) { ' - stopping' } else { '' }
    return @{ Running = $true; Info = $info; Dir = $dir;
              Text = "$state$stopping (process $($info.pid), $($info.url), $sending, since $since)." }
}

function Start-Dashboard {
    Assert-Python
    $state = Get-State
    if ($state.Running) { return "Already running: $($state.Text)" }
    $dir = $state.Dir
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
    if ($DemoFolder) {
        $arguments = @('-B', (Join-Path $Project 'scripts\dashboard_demo.py'), '--folder', $Workspace, '--port', [string]$Port,
                       '--automation', '--background')
    } else {
        $arguments = @('-B', '-m', 'app', 'dashboard', '--background')
        if (-not $NoSending) { $arguments += '--enable-sending' }
    }
    $errorLog = Join-Path $dir 'dashboard-error.log'
    $logged = if (Test-Path -LiteralPath $errorLog) { @(Get-Content -LiteralPath $errorLog).Count } else { 0 }
    # No output redirection here: Start-Process then uses ShellExecute, which never hands the launcher's own
    # handles to the long-running dashboard (a caller capturing this launcher's output is not held open). In
    # --background mode the dashboard appends its output to dashboard.log / dashboard-error.log in $dir itself.
    $process = Start-Process -FilePath $Python -ArgumentList (($arguments | ForEach-Object { ConvertTo-Argument $_ }) -join ' ') `
        -WorkingDirectory $Project -WindowStyle Hidden -PassThru
    for ($i = 0; $i -lt 90; $i++) {
        Start-Sleep -Seconds 1
        $state = Get-State
        if ($state.Running) { return "Started: $($state.Text)" }
        if ($process.HasExited) { break }
    }
    $err = (@(Get-Content -LiteralPath $errorLog -ErrorAction SilentlyContinue) | Select-Object -Skip $logged |
            Where-Object { $_ -and $_ -notlike '--- *' } | Select-Object -Last 4) -join ' '
    if ($process.HasExited) { return "Did not start (exit $($process.ExitCode)): $err Log: $errorLog" }
    return "Did not start within 90 seconds. $err Log: $errorLog"
}

function Stop-Dashboard {
    $state = Get-State
    if (-not $state.Running) { return 'Not running.' }
    New-Item -ItemType File -Force -Path (Join-Path $state.Dir 'stop.request') | Out-Null
    for ($i = 0; $i -lt 180; $i++) {
        Start-Sleep -Seconds 1
        if (-not (Get-Process -Id $state.Info.pid -ErrorAction SilentlyContinue)) { return 'Stopped.' }
    }
    if ($Force) {
        Stop-Process -Id $state.Info.pid -Force
        return 'Stopped by force (an interrupted send, if any, is reconciled before anything else is sent).'
    }
    return 'Still finishing a running step after 3 minutes; run Stop again, or Stop -Force.'
}

function Open-Dashboard {
    $state = Get-State
    if (-not $state.Running) { return 'Not running; start it first.' }
    Start-Process $state.Info.login
    return 'Opened in the browser.'
}

function Set-Autostart([bool]$enable) {
    $link = Join-Path ([Environment]::GetFolderPath('Startup')) 'Outreach dashboard.lnk'
    if (-not $enable) { Remove-Item -LiteralPath $link -ErrorAction SilentlyContinue; return 'Autostart removed.' }
    $shell = New-Object -ComObject WScript.Shell
    $shortcut = $shell.CreateShortcut($link)
    $shortcut.TargetPath = 'powershell.exe'
    $shortcut.Arguments = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$PSCommandPath`" -Action Start"
    $shortcut.WorkingDirectory = $Project
    $shortcut.WindowStyle = 7
    $shortcut.Save()
    return "Autostart enabled: the dashboard starts at Windows sign-in ($link)."
}

function Show-Gui {
    Add-Type -AssemblyName System.Windows.Forms
    Add-Type -AssemblyName System.Drawing
    # A failure inside a button or timer callback becomes one status line, never an unhandled-exception dialog.
    [Windows.Forms.Application]::SetUnhandledExceptionMode([Windows.Forms.UnhandledExceptionMode]::CatchException)
    $form = New-Object Windows.Forms.Form
    $form.Text = if ($DemoFolder) { 'Outreach dashboard (demo)' } else { 'Outreach dashboard' }
    $form.Size = New-Object Drawing.Size(560, 280)
    $form.FormBorderStyle = 'FixedDialog'; $form.MaximizeBox = $false
    $status = New-Object Windows.Forms.Label
    $status.Location = New-Object Drawing.Point(16, 16); $status.Size = New-Object Drawing.Size(520, 92)
    $note = New-Object Windows.Forms.Label
    $note.Location = New-Object Drawing.Point(16, 164); $note.Size = New-Object Drawing.Size(520, 56)
    $note.Text = "Closing this window keeps the dashboard running. The computer must stay awake and online.`nProject: $Project"
    $timer = New-Object Windows.Forms.Timer
    $timer.Interval = 4000
    $script:Busy = $false
    $show = {
        param([scriptblock]$Body)
        try { $status.Text = [string](& $Body) }
        catch { $status.Text = "Problem: $($_.Exception.Message)" }
    }
    $run = {
        param([string]$Pending, [scriptblock]$Body)
        if ($script:Busy) { return }
        $script:Busy = $true; $timer.Stop()
        try {
            if ($Pending) { $status.Text = $Pending; $form.Refresh() }
            & $show $Body
        } finally { $script:Busy = $false; $timer.Start() }
    }
    [Windows.Forms.Application]::add_ThreadException({ param($source, $e) $status.Text = "Problem: $($e.Exception.Message)" })
    $buttons = @(
        @('Start', { & $run 'Starting...' { Start-Dashboard } }),
        @('Stop', { & $run 'Stopping (a running step finishes first)...' { Stop-Dashboard } }),
        @('Open dashboard', { & $run '' { Open-Dashboard } })
    )
    $x = 16
    foreach ($b in $buttons) {
        $button = New-Object Windows.Forms.Button
        $button.Text = $b[0]; $button.Location = New-Object Drawing.Point($x, 116); $button.Size = New-Object Drawing.Size(150, 34)
        $button.Add_Click($b[1]); $form.Controls.Add($button); $x += 165
    }
    $form.Controls.AddRange(@($status, $note))
    $timer.Add_Tick({ if (-not $script:Busy) { & $show { (Get-State).Text } } })
    $form.Add_Shown({ & $show { (Get-State).Text }; $timer.Start() })
    [void]$form.ShowDialog()
    $timer.Stop()
}

try {
    switch ($Action) {
        'Start' { Start-Dashboard; break }
        'Stop' { Stop-Dashboard; break }
        'Status' { (Get-State).Text; break }
        'Open' { Open-Dashboard; break }
        'EnableAutostart' { Set-Autostart $true; break }
        'DisableAutostart' { Set-Autostart $false; break }
        'Gui' { Show-Gui }
    }
} catch {
    $message = "Outreach launcher problem: $($_.Exception.Message)"
    if ($Action -eq 'Gui') {
        # The window runs without a console; show the one message instead of failing silently.
        Add-Type -AssemblyName System.Windows.Forms
        [void][Windows.Forms.MessageBox]::Show($message, 'Outreach dashboard', 'OK', 'Error')
    }
    [Console]::Error.WriteLine($message)
    exit 1
}
