<#
.SYNOPSIS
    Build TaroKit Disk Inspector:
      1. Verify all 8 i18n locale files via check_i18n.py
      2. Build PyInstaller --onedir bundle
      3. Package Portable .zip into release/
      4. Build Windows Installer .exe via Inno Setup 6 (if installed)
#>

$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

# Read version from app.py
$versionMatch = Select-String -Path 'app.py' -Pattern "^VERSION\s*=\s*'([^']+)'" | Select-Object -First 1
$version = if ($versionMatch) { $versionMatch.Matches[0].Groups[1].Value } else { '0.0.0' }
Write-Host "=== Building TaroKit Disk Inspector v$version ===" -ForegroundColor Cyan

# 1. Verify i18n
Write-Host "[1/4] Checking i18n translations..." -ForegroundColor Yellow
py -3.12 check_i18n.py
if ($LASTEXITCODE -ne 0) { throw "i18n check failed. Fix missing/mismatched keys before building." }

# 2. PyInstaller --onedir
Write-Host "[2/4] Building PyInstaller --onedir bundle..." -ForegroundColor Yellow
py -3.12 -m PyInstaller --clean --noconfirm disk-inspector.spec
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed." }

# 3. Portable ZIP
Write-Host "[3/4] Packaging Portable ZIP..." -ForegroundColor Yellow
New-Item -ItemType Directory -Force -Path 'release' | Out-Null
$zipPath = Join-Path 'release' "TaroKit-DiskInspector-Portable-$version.zip"
if (Test-Path $zipPath) { Remove-Item $zipPath -Force }
Compress-Archive -Path 'dist\TaroKitDiskInspector\*' -DestinationPath $zipPath -CompressionLevel Optimal
Write-Host "  Created: $zipPath" -ForegroundColor Green

# 4. Inno Setup Installer
Write-Host "[4/4] Building Inno Setup installer..." -ForegroundColor Yellow
$isccCandidates = @(
    (Get-Command iscc -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source -ErrorAction SilentlyContinue),
    "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
    "${env:ProgramFiles}\Inno Setup 6\ISCC.exe",
    "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe"
) | Where-Object { $_ -and (Test-Path $_) }

$iscc = $isccCandidates | Select-Object -First 1
if ($iscc) {
    & $iscc "/DAppVersion=$version" "installer.iss"
    if ($LASTEXITCODE -ne 0) { throw "Inno Setup compilation failed." }
    Write-Host "  Created: release\TaroKit-DiskInspector-Setup-$version.exe" -ForegroundColor Green
} else {
    Write-Host "  [SKIP] Inno Setup 6 (ISCC.exe) not found." -ForegroundColor DarkYellow
    Write-Host "  Install Inno Setup 6 (https://jrsoftware.org/isdl.php) or run: winget install JRSoftware.InnoSetup" -ForegroundColor DarkYellow
    Write-Host "  Then re-run .\build.ps1 to generate release\TaroKit-DiskInspector-Setup-$version.exe" -ForegroundColor DarkYellow
}

Write-Host "=== Build complete ===" -ForegroundColor Cyan
