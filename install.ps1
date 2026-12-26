#Requires -Version 5.1
<#
.SYNOPSIS
    One-shot installer for Hex CLI on Snapdragon X Elite ARM64 Windows.

.DESCRIPTION
    Walks the full setup: ARM64 + Python 3.11+ checks, pip dependencies,
    Qualcomm's GenieX runtime and the Hex model (2.7 GB together), config
    scaffold, Start Menu shortcut, and a final `hexcli --doctor` check.

    Every step that finds its work already done skips it, so re-running
    after fixing one prerequisite is cheap and safe.

.PARAMETER InstallDir
    Where Hex CLI lives. Default: the directory containing this script
    (assumes you already cloned the repo here).

.PARAMETER NoStartMenu
    Skip creating the Start Menu shortcut.

.PARAMETER PullModel
    Install GenieX and the model without asking (for unattended installs).

.PARAMETER SkipModel
    Install neither GenieX nor the model.

.EXAMPLE
    Set-Location Hex-CLI
    .\install.ps1
#>
[CmdletBinding()]
param(
    [string]  $InstallDir    = $PSScriptRoot,
    [switch]  $NoStartMenu,
    [switch]  $PullModel,
    [switch]  $SkipModel
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

# $PSScriptRoot is not reliably available in param() defaults on 5.1.
if (-not $InstallDir) {
    $InstallDir = Split-Path -Parent $MyInvocation.MyCommand.Path
}

function Write-Step  { param([string]$Msg) Write-Host "  > $Msg" -ForegroundColor Cyan   }
function Write-Ok    { param([string]$Msg) Write-Host "  + $Msg" -ForegroundColor Green  }
function Write-Warn  { param([string]$Msg) Write-Host "  ! $Msg" -ForegroundColor Yellow }
function Write-Fail  { param([string]$Msg) Write-Host "  x $Msg" -ForegroundColor Red    }

$script:CanPrompt = -not [Console]::IsInputRedirected

Write-Host ""
Write-Host "  Hex CLI - installer" -ForegroundColor White
Write-Host ""

# ---------------------------------------------------------------------------
# 1. Architecture
# ---------------------------------------------------------------------------
Write-Step "Checking CPU architecture ..."
# The machine's architecture, not the shell's: an x64 PowerShell (a Git Bash
# or an x64 VS Code terminal on an ARM64 laptop) would otherwise warn that
# the NPU path will not work on a machine where it does.
$isArm64 = $false
$archText = ""
try {
    $cpuArch = (Get-CimInstance Win32_Processor -ErrorAction Stop | Select-Object -First 1).Architecture
    $isArm64 = ($cpuArch -eq 12)   # 12 = ARM64 in Win32_Processor
    $archText = "Win32_Processor.Architecture=$cpuArch"
} catch {
    $arch = [System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture
    $isArm64 = ($arch -eq [System.Runtime.InteropServices.Architecture]::Arm64)
    $archText = "$arch"
}
if ($isArm64) {
    Write-Ok "ARM64 confirmed."
} else {
    Write-Warn "This machine reports architecture '$archText'."
    Write-Warn "Hex CLI targets Snapdragon X Elite ARM64; the NPU path will not work here."
}

# ---------------------------------------------------------------------------
# 2. Python 3.11+
# ---------------------------------------------------------------------------
Write-Step "Checking Python ..."
$pythonExe = $null
foreach ($candidate in @("py", "python3", "python")) {
    $found = Get-Command $candidate -ErrorAction SilentlyContinue
    if ($found) {
        # Windows PowerShell 5.1 turns native stderr under `2>&1` into a
        # TERMINATING RemoteException while $ErrorActionPreference is Stop.
        # The default WindowsApps python3.exe stub writes "Python was not
        # found..." to stderr, so probing it killed the whole installer
        # instead of falling through to the next candidate.
        $verStr = try { & $candidate --version 2>&1 | Out-String } catch { "" }
        if ($verStr -match "Python (\d+)\.(\d+)") {
            $major = [int]$Matches[1]; $minor = [int]$Matches[2]
            if ($major -eq 3 -and $minor -ge 11) {
                $pythonExe = $candidate
                Write-Ok "Found: $verStr"
                break
            }
        }
    }
}
if (-not $pythonExe) {
    Write-Fail "Python 3.11+ not found. Install from https://python.org (ARM64 build) and re-run."
    exit 1
}

# ---------------------------------------------------------------------------
# 3. The package: `pip install .` gives the `hex` and `hexcli` commands and
#    pulls numpy + onnxruntime (memory's embedder). A checkout keeps working
#    through Hex CLI.cmd / launcher.py even if this step fails.
# ---------------------------------------------------------------------------
Write-Step "Installing the hexcli package (pip install .) ..."
# A native command's nonzero exit does NOT throw, even under
# $ErrorActionPreference = "Stop", so a try/catch here is dead code that
# reports a failed pip install as success. Check $LASTEXITCODE.
$hexExe = $null
& $pythonExe -m pip install --quiet $InstallDir
if ($LASTEXITCODE -eq 0) {
    $scriptsDir = & $pythonExe -c "import sysconfig; print(sysconfig.get_path('scripts'))"
    $candidate = Join-Path $scriptsDir "hex.exe"
    if (Test-Path $candidate) { $hexExe = $candidate }
    Write-Ok "Package installed$(if ($hexExe) { ": $hexExe" })."
} else {
    Write-Warn "pip install failed (exit $LASTEXITCODE); trying the two dependencies alone."
    & $pythonExe -m pip install --quiet numpy onnxruntime
    if ($LASTEXITCODE -eq 0) {
        Write-Ok "Dependencies installed (the checkout runs through Hex CLI.cmd)."
    } else {
        Write-Warn "pip install failed (exit $LASTEXITCODE). The agent still runs without them (semantic memory stays disabled)."
    }
}

# ---------------------------------------------------------------------------
# 4. The NPU runtime (Qualcomm's GenieX, 75 MB) and the model (2.6 GB).
#    hexcli.geniex_setup downloads both, checks them and skips what is there.
# ---------------------------------------------------------------------------
Write-Step "Checking the NPU runtime and the model ..."
$modelOk = $false
if ($SkipModel) {
    Write-Warn "Skipped (-SkipModel)."
} else {
    $setupArgs = @("-m", "hexcli.geniex_setup")
    if ($PullModel) { $setupArgs += "--yes" }
    Push-Location $InstallDir
    try {
        & $pythonExe @setupArgs
        $modelOk = ($LASTEXITCODE -eq 0)
    } finally {
        Pop-Location
    }
    if ($modelOk) { Write-Ok "GenieX and the model are ready." }
    else { Write-Warn "Not finished. Run  hexcli --update  to continue; a stopped download resumes." }
}

# ---------------------------------------------------------------------------
# 5. Config scaffold
# ---------------------------------------------------------------------------
Write-Step "Creating the data directory (~\.shellai) ..."
$shellaiDir = Join-Path $env:USERPROFILE ".shellai"   # hexcli.paths.data_dir()
foreach ($sub in @("", "logs", "chatlog")) {
    $p = Join-Path $shellaiDir $sub
    if (-not (Test-Path $p)) { New-Item -ItemType Directory -Path $p | Out-Null }
}
Write-Ok "$shellaiDir ready."

$configSrc  = Join-Path $InstallDir "shellai.example.json"
$configDest = Join-Path $shellaiDir "shellai.json"
$configOld  = Join-Path $InstallDir "shellai.json"   # where older versions kept it
if (-not (Test-Path $configDest)) {
    if (Test-Path $configOld) {
        Copy-Item $configOld $configDest
        Write-Ok "Moved your settings to $configDest (from the checkout's shellai.json)."
    } elseif (Test-Path $configSrc) {
        Copy-Item $configSrc $configDest
        Write-Ok "Created $configDest from the template."
    }
}

# ---------------------------------------------------------------------------
# 6. Embedding model for semantic memory (MiniLM, ~23 MB). Without these two
# files memory is silently off; the doctor used to be the only thing that
# said so, after the fact.
# ---------------------------------------------------------------------------
Write-Step "Checking the embedding model for memory ..."
$onnxDir   = Join-Path $env:USERPROFILE ".shellai\onnx"   # hexcli.paths.embedding_dir(for_download=True)
$embedBase = "https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2/resolve/main"
$embedFiles = @(
    @{ name = "model_qint8_arm64.onnx"; url = "$embedBase/onnx/model_qint8_arm64.onnx"; min = 1000000 },
    @{ name = "tokenizer.json";         url = "$embedBase/tokenizer.json";             min = 1000 }
)
if (-not (Test-Path $onnxDir)) { New-Item -ItemType Directory -Path $onnxDir | Out-Null }
$embedOk = $true
foreach ($f in $embedFiles) {
    $dest = Join-Path $onnxDir $f.name
    if ((Test-Path $dest) -and ((Get-Item $dest).Length -ge $f.min)) { continue }
    try {
        Invoke-WebRequest -Uri $f.url -OutFile $dest -UseBasicParsing
        if ((Get-Item $dest).Length -lt $f.min) { throw "download too small" }
    } catch {
        $embedOk = $false
        Write-Warn "Could not download $($f.name): $_"
    }
}
if ($embedOk) {
    Write-Ok "Embedding model ready ($onnxDir)."
} else {
    Write-Warn "Semantic memory stays off until both files are in $onnxDir; --doctor prints the download commands."
}

# ---------------------------------------------------------------------------
# 7. Start Menu shortcut
# ---------------------------------------------------------------------------
if (-not $NoStartMenu) {
    Write-Step "Creating Start Menu shortcut ..."
    $startMenu  = [System.Environment]::GetFolderPath("Programs")
    $lnkPath    = Join-Path $startMenu "Hex CLI.lnk"
    $targetCmd  = Join-Path $InstallDir "Hex CLI.cmd"
    # The installed `hex` command when pip put it there; the checkout's
    # wrapper otherwise. Both start the server and the REPL.
    $launch = if ($hexExe -and (Test-Path $hexExe)) { "`"$hexExe`"" } else { "cmd.exe /c `"$targetCmd`"" }
    if (($hexExe -and (Test-Path $hexExe)) -or (Test-Path $targetCmd)) {
        try {
            $icon    = Join-Path $InstallDir "hexcli\assets\hexcli.ico"
            $iconPng = Join-Path $InstallDir "hexcli\assets\hexcli.png"
            # Windows Terminal when it is installed: text selection works
            # there whatever the console mode (Hex turns QuickEdit off, which
            # kills drag-select in the classic console), the status bar's
            # gauge glyphs render, and redraws are smoother. The profile is
            # registered as a fragment (the supported way for an app to add
            # one) unless the user already has a "Hex CLI" profile of their
            # own. Classic conhost is the fallback; it keeps the taskbar icon
            # launcher.py stamps on the window.
            $wt = Join-Path $env:LOCALAPPDATA "Microsoft\WindowsApps\wt.exe"
            $useTerminal = Test-Path $wt
            if ($useTerminal) {
                $wtSettings = Join-Path $env:LOCALAPPDATA "Packages\Microsoft.WindowsTerminal_8wekyb3d8bbwe\LocalState\settings.json"
                $hasOwnProfile = (Test-Path $wtSettings) -and ((Get-Content $wtSettings -Raw) -match '"name"\s*:\s*"Hex CLI"')
                if ($hasOwnProfile -and (Test-Path $iconPng)) {
                    # The user's own copy of the profile is left alone, except
                    # for an icon path that no longer exists (2.8.0 moved the
                    # icon into the package): Terminal falls back to its own
                    # logo on a missing file. A targeted text edit, so the
                    # user's comments and formatting survive.
                    $raw = Get-Content $wtSettings -Raw
                    $m = [regex]::Match($raw, '"icon"\s*:\s*"((?:[^"\\]|\\.)*hexcli\.png)"')
                    if ($m.Success) {
                        $current = $m.Groups[1].Value.Replace('\\', '\')
                        if (-not (Test-Path $current)) {
                            $raw = $raw.Replace($m.Groups[1].Value, $iconPng.Replace('\', '\\'))
                            [IO.File]::WriteAllText($wtSettings, $raw, (New-Object Text.UTF8Encoding $false))
                            Write-Ok "Windows Terminal profile icon repaired: $iconPng"
                        }
                    }
                }
                if (-not $hasOwnProfile) {
                    $fragmentDir = Join-Path $env:LOCALAPPDATA "Microsoft\Windows Terminal\Fragments\Hex CLI"
                    New-Item -ItemType Directory -Force -Path $fragmentDir | Out-Null
                    $fragment = @{
                        profiles = @(@{
                            name                     = "Hex CLI"
                            commandline              = $launch
                            # Start where a shell would, not inside the Hex CLI
                            # checkout: its AGENTS.md would otherwise ride along
                            # into every casual session's prompt.
                            startingDirectory        = "%USERPROFILE%"
                            icon                     = $(if (Test-Path $iconPng) { $iconPng } else { $null })
                            tabTitle                 = "Hex CLI"
                            suppressApplicationTitle = $true
                            colorScheme              = "One Half Dark"
                            font                     = @{ face = "Cascadia Mono"; size = 11 }
                            padding                  = "10"
                            opacity                  = 96
                            cursorShape              = "bar"
                        })
                    }
                    $fragment | ConvertTo-Json -Depth 4 | Set-Content (Join-Path $fragmentDir "hexcli.json") -Encoding UTF8
                    Write-Ok "Windows Terminal profile registered: Hex CLI"
                }
            }
            $shell    = New-Object -ComObject WScript.Shell
            $shortcut = $shell.CreateShortcut($lnkPath)
            if ($useTerminal) {
                # A compact window: 92 columns fits the 76-column help with
                # the side padding; 28 rows leaves room above the input box.
                $shortcut.TargetPath = $wt
                $shortcut.Arguments  = '--size 92,28 -p "Hex CLI"'
            } else {
                $shortcut.TargetPath = "$env:SystemRoot\System32\conhost.exe"
                $shortcut.Arguments  = $launch
            }
            $shortcut.WorkingDirectory = $env:USERPROFILE   # a shell's start, not the checkout
            $shortcut.Description      = "Hex CLI - local NPU terminal agent"
            $shortcut.IconLocation = if (Test-Path $icon) { "$icon,0" } else { "powershell.exe,0" }
            $shortcut.Save()
            Write-Ok "Shortcut created: $lnkPath $(if ($useTerminal) { '(Windows Terminal)' } else { '(classic console)' })"
        } catch {
            Write-Warn "Could not create shortcut: $_"
        }
    } else {
        Write-Warn "Neither the hex command nor 'Hex CLI.cmd' was found - shortcut skipped."
    }
}

# ---------------------------------------------------------------------------
# 8. Doctor
# ---------------------------------------------------------------------------
Write-Step "Running hexcli --doctor ..."
Push-Location $InstallDir
try {
    & $pythonExe -m hexcli.agent --doctor
    # Same dead-catch trap as the pip step: a nonzero native exit does not
    # throw. --doctor exits 1 when a required check fails.
    if ($LASTEXITCODE -ne 0) {
        Write-Warn "Doctor reported unmet requirements (exit $LASTEXITCODE) - see above."
    }
} catch {
    Write-Warn "Doctor run failed: $_"
} finally {
    Pop-Location
}

# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------
Write-Host ""
Write-Host "  Installation finished." -ForegroundColor Green
Write-Host ""
$remaining = @()
if (-not $modelOk) { $remaining += "Get GenieX and the model: hexcli --update" }
if ($remaining.Count -gt 0) {
    Write-Host "  Remaining steps:" -ForegroundColor White
    $i = 1
    foreach ($r in $remaining) { Write-Host "    $i. $r"; $i++ }
} else {
    if ($NoStartMenu) {
        Write-Host "  Everything is in place. Run:" -ForegroundColor White
    } else {
        Write-Host "  Everything is in place. Start Hex CLI from the Start Menu, or run:" -ForegroundColor White
    }
    if ($hexExe) { Write-Host "    hex" } else { Write-Host "    python launcher.py" }
    if (-not $embedOk) {
        Write-Host "  Semantic memory is off until the embedding model is in $onnxDir (see above)." -ForegroundColor Yellow
    }
}
Write-Host ""
