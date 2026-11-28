$ErrorActionPreference = "Stop"
$Root = "H:\viral radar"
$Py = Join-Path $Root ".venv\Scripts\python.exe"
$Script = Join-Path $Root "repos\last30days-skill\skills\last30days\scripts\last30days.py"

if (-not (Test-Path $Py)) {
    throw "Isolated venv not found at $Py"
}

& $Py $Script @args
exit $LASTEXITCODE
