# Run the cross-platform packager; refuse to ship a stale Firefox build.
$ErrorActionPreference = 'Stop'
& python (Join-Path $PSScriptRoot 'package_extensions.py')
if ($LASTEXITCODE -ne 0) { throw 'Statement2Muster extension packaging failed' }
