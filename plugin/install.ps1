# Install the reversible avrt.dll proxy next to Earth.exe (never modifies Earth.exe).
# Auto-detects Steam's EarthVR folder (including secondary Steam libraries) and prefers
# the standalone EarthVR-PanoBridge.exe when present.
param(
    [string]$EarthDir = ''
)
$ErrorActionPreference = 'Stop'
$expectedHash = 'B07109D7A394BA011BD7AA5D27BF05F41B9954346E11AC8DE2073FBD326A1DA7'

function Find-EarthVRDir {
    $candidates = New-Object System.Collections.Generic.List[string]
    $candidates.Add('C:\Program Files (x86)\Steam\steamapps\common\EarthVR')

    $steamPath = (Get-ItemProperty 'HKCU:\Software\Valve\Steam' -ErrorAction SilentlyContinue).SteamPath
    if ($steamPath) {
        $steamPath = $steamPath -replace '/', '\'
        $candidates.Add((Join-Path $steamPath 'steamapps\common\EarthVR'))
        $vdf = Join-Path $steamPath 'steamapps\libraryfolders.vdf'
        if (Test-Path $vdf) {
            $text = Get-Content $vdf -Raw -ErrorAction SilentlyContinue
            foreach ($m in [regex]::Matches($text, '"path"\s+"([^"]+)"')) {
                $lib = $m.Groups[1].Value -replace '\\\\', '\'
                $candidates.Add((Join-Path $lib 'steamapps\common\EarthVR'))
            }
        }
    }

    foreach ($c in $candidates) {
        if (Test-Path (Join-Path $c 'Earth.exe')) {
            return $c
        }
    }
    return ''
}

if (-not $EarthDir) {
    $EarthDir = Find-EarthVRDir
}
if (-not $EarthDir -or -not (Test-Path (Join-Path $EarthDir 'Earth.exe'))) {
    throw "Could not find Earth.exe automatically. Pass -EarthDir '<path to EarthVR>'."
}

$earthExe = Join-Path $EarthDir 'Earth.exe'
$actualHash = (Get-FileHash $earthExe -Algorithm SHA256).Hash
if ($actualHash -ne $expectedHash) {
    throw "Unrecognized Earth.exe SHA-256 ($actualHash). Refusing to install."
}

# Support both release zip layout (avrt.dll next to install.ps1) and source layout (dist\avrt.dll).
$srcDll = Join-Path $PSScriptRoot 'avrt.dll'
if (-not (Test-Path $srcDll)) {
    $srcDll = Join-Path $PSScriptRoot 'dist\avrt.dll'
}
if (-not (Test-Path $srcDll)) {
    throw "avrt.dll not found next to install.ps1 or in dist\avrt.dll."
}

# Close warning if Earth VR is currently running.
if (Get-Process Earth -ErrorAction SilentlyContinue) {
    Write-Warning "Earth.exe is currently running. Close Google Earth VR before installing if copying fails."
}

# Clean up superseded version.dll proxy if present.
$oldVer = Join-Path $EarthDir 'version.dll'
if (Test-Path $oldVer) {
    Remove-Item -Path $oldVer -Force
    Write-Host "Removed superseded $oldVer"
}

$dstDll = Join-Path $EarthDir 'avrt.dll'
Copy-Item -Path $srcDll -Destination $dstDll -Force
Write-Host "Installed reversible hook: $dstDll"

# Prefer standalone EarthVR-PanoBridge.exe (no Python needed); fall back to pythonw + bridge_app.py.
$stateDir = Join-Path $env:LOCALAPPDATA 'GoogleEarthVRRestoration'
New-Item -ItemType Directory -Force -Path $stateDir | Out-Null
$launchCfg = Join-Path $stateDir 'bridge_launch.cfg'

$bridgeExe = Join-Path $PSScriptRoot 'EarthVR-PanoBridge.exe'
if (-not (Test-Path $bridgeExe)) {
    $bridgeExe = Join-Path $PSScriptRoot 'dist\EarthVR-PanoBridge.exe'
}

if (Test-Path $bridgeExe) {
    # Copy standalone bridge into LocalAppData so the extracted zip folder can even be deleted.
    $installedBridge = Join-Path $stateDir 'EarthVR-PanoBridge.exe'
    Copy-Item -Path $bridgeExe -Destination $installedBridge -Force
    $line = "cmd=`"$installedBridge`" --auto-exit --start-minimized`n"
    [System.IO.File]::WriteAllText($launchCfg, $line, (New-Object System.Text.UTF8Encoding($false)))
    Write-Host "Installed standalone bridge: $installedBridge"
    Write-Host "Configured auto-start: $launchCfg"
} else {
    $pythonw = (Get-Command pythonw -ErrorAction SilentlyContinue).Source
    if (-not $pythonw) {
        $py = (Get-Command python -ErrorAction SilentlyContinue).Source
        if ($py) {
            $cand = Join-Path (Split-Path -Parent $py) 'pythonw.exe'
            $pythonw = if (Test-Path $cand) { $cand } else { $py }
        }
    }
    if ($pythonw) {
        $bridgePy = Join-Path $PSScriptRoot 'bridge_app.py'
        $line = "cmd=`"$pythonw`" -B `"$bridgePy`" --auto-exit --start-minimized`n"
        [System.IO.File]::WriteAllText($launchCfg, $line, (New-Object System.Text.UTF8Encoding($false)))
        Write-Host "Configured auto-start (Python): $launchCfg"
    } else {
        Write-Warning "Neither EarthVR-PanoBridge.exe nor Python was found; auto-start skipped."
    }
}

Write-Host ""
Write-Host "Done! Earth.exe was NOT modified (SHA-256 verified unchanged)."
Write-Host "Just launch Google Earth VR from Steam. On first launch, paste your Google Map Tiles API key."
Write-Host "To uninstall anytime, run Uninstall.bat (or plugin\uninstall.ps1 -RemoveState)."
