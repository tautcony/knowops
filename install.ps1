param(
    [switch]$Check,
    [switch]$Uninstall
)

$ErrorActionPreference = 'Stop'
$arch = if ($env:PROCESSOR_ARCHITEW6432) { $env:PROCESSOR_ARCHITEW6432 } else { $env:PROCESSOR_ARCHITECTURE }
if ($arch -ne 'AMD64') {
    throw 'This release requires Windows x64.'
}
if ($Check -and $Uninstall) {
    throw 'Choose either -Check or -Uninstall.'
}

$python = Join-Path $PSScriptRoot 'python\python.exe'
$platform = Join-Path $PSScriptRoot 'bundle-platform'
if (-not (Test-Path -LiteralPath $python -PathType Leaf) -or
    -not (Test-Path -LiteralPath $platform -PathType Leaf) -or
    (Get-Content -LiteralPath $platform -Raw).Trim() -ne 'windows-x64') {
    throw 'Run install.ps1 from the extracted Windows offline release.'
}

$action = @()
if ($Check) { $action = @('--check') }
if ($Uninstall) { $action = @('--uninstall') }
& $python -I -X utf8 (Join-Path $PSScriptRoot 'install_bundle.py') @action
exit $LASTEXITCODE
