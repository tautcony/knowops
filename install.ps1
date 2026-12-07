$ErrorActionPreference = 'Stop'
$executable = Join-Path $PSScriptRoot 'kb-cli.exe'
if (-not (Test-Path -LiteralPath $executable -PathType Leaf)) {
    throw 'Place install.ps1 next to the executable extracted from the kb-cli archive.'
}
& $executable _install-binary @args
exit $LASTEXITCODE
