# Run only on a disposable Windows CI runner. The upgrade touches the current user's uninstall registry.
$ErrorActionPreference = 'Stop'
if ($env:GITHUB_ACTIONS -ne 'true') { throw 'Run the installer smoke test in Windows CI.' }
$version = (Select-String -LiteralPath 'app.py' -Pattern "^VERSION\s*=\s*'([^']+)'$").Matches[0].Groups[1].Value
$scratch = Join-Path $env:RUNNER_TEMP 'disk-inspector-smoke'
$installDir = Join-Path $scratch 'installed'
$portableDir = Join-Path $scratch 'portable'
New-Item -ItemType Directory -Path $scratch | Out-Null

function Invoke-Package([string]$File, [string[]]$Arguments) {
    $start = [Diagnostics.ProcessStartInfo]::new($File)
    $start.UseShellExecute = $false
    foreach ($argument in $Arguments) { $start.ArgumentList.Add($argument) }
    $process = [Diagnostics.Process]::Start($start)
    if (-not $process.WaitForExit(120000)) {
        $process.Kill($true)
        throw "$File did not exit within two minutes."
    }
    if ($process.ExitCode -ne 0) { throw "$File exited with code $($process.ExitCode)." }
}

$release = Join-Path (Get-Location) 'release'
$hashes = Get-Content -LiteralPath (Join-Path $release "SHA256SUMS-$version.txt")
if ($hashes.Count -ne 2) { throw 'Expected a checksum for both Windows packages.' }
foreach ($entry in $hashes) {
    $hash, $file = $entry -split ' \*', 2
    if ((Get-FileHash -LiteralPath (Join-Path $release $file)).Hash -ne $hash) {
        throw "Checksum verification failed for $file."
    }
}
Expand-Archive -LiteralPath (Join-Path $release "TaroKit-DiskInspector-Portable-$version.zip") -DestinationPath $portableDir
Invoke-Package (Join-Path $portableDir 'TaroKitDiskInspector.exe') @('--smoke-test')

$oldSetup = Join-Path $scratch 'TaroKit-DiskInspector-Setup-0.2.2.exe'
Invoke-WebRequest -Uri 'https://github.com/usetarokit/disk-inspector/releases/download/v0.2.2/TaroKit-DiskInspector-Setup-0.2.2.exe' -OutFile $oldSetup
if ((Get-FileHash -LiteralPath $oldSetup).Hash -ne '72fa44cc2c32e323c7f3069ae92db5e299a143c0babade354891db4a7aa6011d') {
    throw 'Previous installer did not match its published SHA-256.'
}
$installArgs = @('/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/SP-', '/CURRENTUSER')
Invoke-Package $oldSetup ($installArgs + "/DIR=$installDir")

$data = Join-Path $env:LOCALAPPDATA 'TaroKit\DiskInspector'
New-Item -ItemType Directory -Force -Path (Join-Path $data 'baselines') | Out-Null
$settings = Join-Path $data 'settings.json'
$index = Join-Path $data 'scan-fixture.sqlite'
$baseline = Join-Path $data 'baselines\fixture.sqlite'
'{"language":"ja","update_check":false}' | Set-Content -LiteralPath $settings -Encoding utf8
python -c "import sqlite3, sys; [sqlite3.connect(path).execute('CREATE TABLE fixture(id INTEGER)').connection.close() for path in sys.argv[1:]]" $index $baseline
if ($LASTEXITCODE -ne 0) { throw 'Could not write upgrade fixtures.' }
$original = Get-FileHash -LiteralPath @($settings, $index, $baseline)

# Leave /DIR unset during the upgrade so the unchanged AppId must recover the existing location.
Invoke-Package (Join-Path $release "TaroKit-DiskInspector-Setup-$version.exe") $installArgs
$entry = Get-ItemProperty -LiteralPath 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\{8E7B4F2A-6C3D-4F1E-9A5B-2D8C1E7F4A90}_is1'
if ($entry.DisplayVersion -ne $version) { throw 'The upgrade did not replace the existing uninstall entry.' }
foreach ($file in $original) {
    if ((Get-FileHash -LiteralPath $file.Path).Hash -ne $file.Hash) {
        throw "Installer changed user data: $($file.Path)."
    }
}
$app = Join-Path $installDir 'TaroKitDiskInspector.exe'
if ((Get-FileHash -LiteralPath $app).Hash -ne (Get-FileHash -LiteralPath (Join-Path $portableDir 'TaroKitDiskInspector.exe')).Hash) {
    throw 'The installer did not update the executable in the original install location.'
}
Invoke-Package $app @('--smoke-test')
