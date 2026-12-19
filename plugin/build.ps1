# Build the reversible avrt.dll proxy hook using Zig (x86_64-windows-gnu).
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$dist = Join-Path $root 'dist'
New-Item -ItemType Directory -Force -Path $dist | Out-Null

$zig = (Get-Command zig -ErrorAction SilentlyContinue).Source
if (-not $zig) {
    $cand = Get-ChildItem "$env:LOCALAPPDATA\Microsoft\WinGet\Packages" -Filter zig.exe -Recurse -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($cand) { $zig = $cand.FullName }
}
if (-not $zig) {
    throw "Zig compiler not found. Install via: winget install --id zig.zig --exact --scope user"
}

$outDll = Join-Path $dist 'avrt.dll'
& $zig cc -target x86_64-windows-gnu -O2 -Wall -Wextra -shared `
    (Join-Path $root 'avrt_proxy.c') `
    (Join-Path $root 'avrt.def') `
    -lbcrypt `
    -o $outDll

if ($LASTEXITCODE -ne 0) {
    throw "Build failed with exit code $LASTEXITCODE"
}
$info = Get-Item $outDll
$hash = (Get-FileHash $outDll -Algorithm SHA256).Hash
Write-Host "Built $outDll ($($info.Length) bytes) SHA-256: $hash"
