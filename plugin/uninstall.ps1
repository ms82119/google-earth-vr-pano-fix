# Cleanly remove the reversible avrt.dll proxy and optional local bridge files/state.
param(
    [string]$EarthDir = '',
    [switch]$RemoveState
)
$ErrorActionPreference = 'Stop'

if (-not $EarthDir) {
    $candidates = @('C:\Program Files (x86)\Steam\steamapps\common\EarthVR')
    $steamPath = (Get-ItemProperty 'HKCU:\Software\Valve\Steam' -ErrorAction SilentlyContinue).SteamPath
    if ($steamPath) {
        $steamPath = $steamPath -replace '/', '\'
        $candidates += (Join-Path $steamPath 'steamapps\common\EarthVR')
        $vdf = Join-Path $steamPath 'steamapps\libraryfolders.vdf'
        if (Test-Path $vdf) {
            $text = Get-Content $vdf -Raw -ErrorAction SilentlyContinue
            foreach ($m in [regex]::Matches($text, '"path"\s+"([^"]+)"')) {
                $lib = $m.Groups[1].Value -replace '\\\\', '\'
                $candidates += (Join-Path $lib 'steamapps\common\EarthVR')
            }
        }
    }
    foreach ($c in $candidates) {
        if (Test-Path (Join-Path $c 'Earth.exe')) {
            $EarthDir = $c
            break
        }
    }
}

if ($EarthDir) {
    foreach ($name in @('avrt.dll', 'version.dll')) {
        $dst = Join-Path $EarthDir $name
        if (Test-Path $dst) {
            Remove-Item -Path $dst -Force
            Write-Host "Removed $dst"
        }
    }
}

if ($RemoveState) {
    $stateDir = Join-Path $env:LOCALAPPDATA 'GoogleEarthVRRestoration'
    foreach ($name in @('bridge.cfg', 'bridge_launch.cfg', 'hook.log', 'bridge.log', 'bridge.prev.log', 'EarthVR-PanoBridge.exe')) {
        $f = Join-Path $stateDir $name
        if (Test-Path $f) {
            Remove-Item -Path $f -Force
            Write-Host "Removed $f"
        }
    }
}
Write-Host "Google Earth VR is back to stock."
