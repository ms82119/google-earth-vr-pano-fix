# Build the standalone GitHub release zip: avrt.dll + EarthVR-PanoBridge.exe + installers + docs.
param(
    [string]$Version = 'v1.0.1'
)
$ErrorActionPreference = 'Stop'
$pluginDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoRoot = Split-Path -Parent $pluginDir
$distDir = Join-Path $pluginDir 'dist'
$stageName = "EarthVR-PanoFix-$Version"
$releaseRoot = Join-Path $pluginDir 'release'
$stageDir = Join-Path $releaseRoot $stageName
$zipPath = Join-Path $releaseRoot "$stageName.zip"

# 1. Build avrt.dll (Zig)
Write-Host "==> Building avrt.dll..."
& powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $pluginDir 'build.ps1')
if ($LASTEXITCODE -ne 0) { throw "avrt.dll build failed" }

# 2. Build standalone EarthVR-PanoBridge.exe (PyInstaller, zero CDB imports)
Write-Host "==> Building EarthVR-PanoBridge.exe..."
$workDir = Join-Path $pluginDir 'build_pyi'
$specDir = $workDir
New-Item -ItemType Directory -Force -Path $workDir | Out-Null

$extraPaths = @($pluginDir, (Join-Path $repoRoot 'scripts'))
$vrdeps = Join-Path $repoRoot 'diagnostics\vrdeps'
if (Test-Path $vrdeps) { $extraPaths += $vrdeps }

$pyArgs = @(
    '-m', 'PyInstaller',
    '--noconfirm',
    '--clean',
    '--onefile',
    '--windowed',
    '--name', 'EarthVR-PanoBridge',
    '--distpath', $distDir,
    '--workpath', (Join-Path $workDir 'work'),
    '--specpath', $specDir,
    '--exclude-module', 'openvr',
    '--exclude-module', 'numpy'
)
foreach ($p in $extraPaths) {
    $pyArgs += @('--paths', $p)
}
$pyArgs += (Join-Path $pluginDir 'bridge_app.py')

& python @pyArgs
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed" }

# 3. Assemble clean release folder + SHA256SUMS.txt + zip
if (Test-Path $stageDir) { Remove-Item -Recurse -Force $stageDir }
if (Test-Path $zipPath) { Remove-Item -Force $zipPath }
New-Item -ItemType Directory -Force -Path $stageDir | Out-Null

Copy-Item (Join-Path $distDir 'avrt.dll') $stageDir
Copy-Item (Join-Path $distDir 'EarthVR-PanoBridge.exe') $stageDir
Copy-Item (Join-Path $pluginDir 'install.ps1') $stageDir
Copy-Item (Join-Path $pluginDir 'uninstall.ps1') $stageDir
Copy-Item (Join-Path $pluginDir 'Install.bat') $stageDir
Copy-Item (Join-Path $pluginDir 'Uninstall.bat') $stageDir
Copy-Item (Join-Path $pluginDir 'README.md') $stageDir
Copy-Item (Join-Path $repoRoot 'LICENSE') $stageDir

$sums = Get-ChildItem $stageDir -File | Sort-Object Name | ForEach-Object {
    $h = (Get-FileHash $_.FullName -Algorithm SHA256).Hash
    "$h  $($_.Name)"
}
$sumsPath = Join-Path $stageDir 'SHA256SUMS.txt'
[System.IO.File]::WriteAllLines($sumsPath, $sums, (New-Object System.Text.UTF8Encoding($false)))

Compress-Archive -Path (Join-Path $stageDir '*') -DestinationPath $zipPath -CompressionLevel Optimal
$zipInfo = Get-Item $zipPath
Write-Host ""
Write-Host "Release bundle ready: $zipPath ($([math]::Round($zipInfo.Length / 1MB, 2)) MB)"
Write-Host "Contents:"
$sums | ForEach-Object { Write-Host "  $_" }
