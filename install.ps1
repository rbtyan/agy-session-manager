<#
.SYNOPSIS
    Install AGY Session Manager (agym) natively on Windows.
.DESCRIPTION
    Creates an isolated Python virtual environment in the repository directory,
    installs Python dependencies (textual), creates an `agym.cmd` launcher in
    %USERPROFILE%\.local\bin, and optionally adds that directory to the current
    user's PATH.
.PARAMETER Python
    Optional explicit path to a Python 3.10+ executable.
.PARAMETER NoModifyPath
    Do not automatically add %USERPROFILE%\.local\bin to the User PATH.
#>
[CmdletBinding()]
param(
    [string]$Python = "",
    [switch]$NoModifyPath
)

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$BinDir = Join-Path $env:USERPROFILE ".local\bin"
$VenvDir = Join-Path $ScriptDir ".venv"
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"

Write-Host "==> Installing AGY Session Manager (agym) for Windows from: $ScriptDir"

function Test-Python310 {
    param([string]$ExePath, [string[]]$PrefixArgs = @())
    if (-not $ExePath) { return $false }
    try {
        $out = & $ExePath @PrefixArgs -c "import sys; print(sys.executable); sys.exit(0 if sys.version_info >= (3, 10) else 1)" 2>$null
        return ($LASTEXITCODE -eq 0 -and $out)
    } catch {
        return $false
    }
}

function Resolve-PythonExe {
    param([string]$Requested)
    if ($Requested) {
        if (Test-Python310 -ExePath $Requested) {
            return (& $Requested -c "import sys; print(sys.executable)").Trim()
        }
        throw "Specified Python '$Requested' is not a working Python 3.10+ executable."
    }

    $candidates = @()
    foreach ($name in @("python", "python3")) {
        try {
            $found = & where.exe $name 2>$null
            if ($found) {
                foreach ($line in $found) {
                    if ($line -and ($line -notlike "*\WindowsApps\*")) {
                        $candidates += $line.Trim()
                    }
                }
            }
        } catch {}
    }

    # Check standard Python.org per-user/system install paths
    $localPyRoot = Join-Path $env:LOCALAPPDATA "Programs\Python"
    if (Test-Path $localPyRoot) {
        Get-ChildItem -Path $localPyRoot -Directory -Filter "Python3*" -ErrorAction SilentlyContinue |
            Sort-Object Name -Descending | ForEach-Object {
                $exe = Join-Path $_.FullName "python.exe"
                if (Test-Path $exe) { $candidates += $exe }
            }
    }

    foreach ($cand in ($candidates | Select-Object -Unique)) {
        if (Test-Python310 -ExePath $cand) {
            return (& $cand -c "import sys; print(sys.executable)").Trim()
        }
    }

    # Fallback: py launcher
    try {
        if (Test-Python310 -ExePath "py" -PrefixArgs @("-3")) {
            return (& py -3 -c "import sys; print(sys.executable)").Trim()
        }
    } catch {}

    return $null
}

# 1. Check prerequisites
$PythonExe = Resolve-PythonExe -Requested $Python
if (-not $PythonExe) {
    Write-Error "Python 3.10+ is required but no working installation was found. Install Python 3.10+ or pass -Python <path>."
    exit 1
}
$PyVer = (& $PythonExe --version 2>&1).Trim()
Write-Host "    Python: $PyVer ($PythonExe)"

$AgyFound = $null
try {
    $AgyFound = (& where.exe agy 2>$null | Select-Object -First 1)
} catch {}
if (-not $AgyFound) {
    $defaultAgy = Join-Path $env:LOCALAPPDATA "agy\bin\agy.exe"
    if (Test-Path $defaultAgy) {
        $AgyFound = $defaultAgy
    }
}
if (-not $AgyFound) {
    Write-Warning "'agy' was not found in PATH. Make sure Antigravity CLI is installed."
} else {
    Write-Host "    AGY:    $AgyFound"
}

$WtFound = $null
try {
    $WtFound = (& where.exe wt 2>$null | Select-Object -First 1)
} catch {}
if ($WtFound) {
    Write-Host "    Mode:   Windows Terminal detected (tabs & split panes supported)"
} else {
    Write-Host "    Mode:   Standalone Windows console windows"
}

# 2. Create / update isolated virtualenv
if (-not (Test-Path $VenvPython)) {
    Write-Host "==> Creating Python virtual environment..."
    & $PythonExe -m venv $VenvDir
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to create virtual environment at $VenvDir"
    }
}

Write-Host "==> Installing Python dependencies..."
& $VenvPython -m pip install --quiet --upgrade pip
if ($LASTEXITCODE -ne 0) {
    throw "Failed to upgrade pip"
}
& $VenvPython -m pip install --quiet -r (Join-Path $ScriptDir "requirements.txt")
if ($LASTEXITCODE -ne 0) {
    throw "Failed to install dependencies from requirements.txt"
}

# 3. Create launcher shim in ~/.local/bin (use .cmd so it works regardless of PowerShell ExecutionPolicy)
New-Item -ItemType Directory -Force -Path $BinDir | Out-Null

$CliScript = Join-Path $ScriptDir "agym_cli.py"
$CmdShim = Join-Path $BinDir "agym.cmd"
$OldPs1Shim = Join-Path $BinDir "agym.ps1"
if (Test-Path $OldPs1Shim) {
    Remove-Item -Force $OldPs1Shim -ErrorAction SilentlyContinue
}

$CmdContent = "@echo off`r`nsetlocal`r`n`"$VenvPython`" `"$CliScript`" %*`r`nexit /b %ERRORLEVEL%`r`n"
[System.IO.File]::WriteAllText($CmdShim, $CmdContent, [System.Text.Encoding]::ASCII)

# 4. Ensure ~/.local/bin is in User PATH
$PathUpdated = $false
$InSessionPath = (($env:Path -split ';') | ForEach-Object { $_.TrimEnd('\') }) -contains $BinDir.TrimEnd('\')

if (-not $NoModifyPath) {
    try {
        $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
        $entries = @()
        if ($userPath) {
            $entries = $userPath -split ';' | Where-Object { $_ -and $_.Trim() -ne "" }
        }
        $alreadyInUserPath = ($entries | ForEach-Object { $_.TrimEnd('\') }) -contains $BinDir.TrimEnd('\')
        if (-not $alreadyInUserPath) {
            $newUserPath = if ($entries.Count -gt 0) { ($entries + $BinDir) -join ';' } else { $BinDir }
            [Environment]::SetEnvironmentVariable("Path", $newUserPath, "User")
            $PathUpdated = $true
        }
    } catch {
        Write-Warning "Could not update User PATH automatically: $_"
    }
}

if (-not $InSessionPath) {
    $env:Path = "$BinDir;$env:Path"
}

Write-Host ""
Write-Host "Installed successfully!"
Write-Host "  Launcher: $CmdShim"
if ($PathUpdated) {
    Write-Host "  Added $BinDir to your User PATH (reopen terminals to pick it up automatically)."
} elseif (-not $InSessionPath) {
    Write-Host ""
    Write-Host "Note: $BinDir is not in your PATH. Add it to User PATH or run:"
    Write-Host "  `$env:Path = `"$BinDir;`$env:Path`""
}
Write-Host ""
Write-Host "Run 'agym' to launch AGY Session Manager."
