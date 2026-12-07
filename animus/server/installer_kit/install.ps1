[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'

$kit = Join-Path $PSScriptRoot 'peer.env'
$bootstrap = Join-Path $PSScriptRoot 'bootstrap.py'
$temporary = $null
$installDir = if ($env:ANIMUS_INSTALL_DIR) { $env:ANIMUS_INSTALL_DIR } else { Join-Path $env:LOCALAPPDATA 'animus' }
$candidates = @((Join-Path $installDir '.venv\Scripts\python.exe'), $env:ANIMUS_PYTHON)
$candidates += @(Get-Command py.exe,python.exe -CommandType Application -All -ErrorAction SilentlyContinue |
    ForEach-Object { $_.Source })
$python = $null
foreach ($candidate in $candidates) {
    if (!$candidate -or !(Test-Path -LiteralPath $candidate)) { continue }
    $resolved = & $candidate -c 'import sys; print(sys._base_executable if (3,11) <= sys.version_info[:2] <= (3,14) else "")'
    if ($LASTEXITCODE -eq 0 -and $resolved -and (Test-Path -LiteralPath $resolved)) {
        $python = $resolved
        break
    }
}
if (!$python) { throw 'Install 64-bit Python 3.11 through 3.14, then run the Animus installer again.' }

try {
    if (Test-Path -LiteralPath $kit -PathType Leaf) {
        if (!(Test-Path -LiteralPath $bootstrap -PathType Leaf)) { throw 'Extract the full Animus ZIP and retry.' }
        & $python $bootstrap $kit
    } else {
        $hub = [uri]($env:ANIMUS_HUB_URL)
        if (!$hub.IsAbsoluteUri -or $hub.Scheme -ne 'https' -or $hub.UserInfo -or
            $hub.AbsolutePath -ne '/' -or $hub.Query -or $hub.Fragment) { throw 'Enter the HTTPS origin of your Animus Hub.' }
        $temporary = Join-Path $env:TEMP ("animus-bootstrap-{0}.py" -f [guid]::NewGuid())
        Invoke-WebRequest -UseBasicParsing -MaximumRedirection 0 -Uri ($hub.AbsoluteUri + 'api/peers/bootstrap/bootstrap.py') -OutFile $temporary
        & $python $temporary
    }
    exit $LASTEXITCODE
} finally {
    if ($temporary -and (Test-Path -LiteralPath $temporary)) { Remove-Item -LiteralPath $temporary -Force }
}
