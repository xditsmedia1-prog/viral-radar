param(
    [Parameter(Mandatory=$true, Position=0)]
    [string]$Source,

    [ValidateSet("tiny","base","small","medium","large-v3")]
    [string]$Model = "small",

    [string]$Language = "",

    [double]$Threshold = 0.28
)

$ErrorActionPreference = "Stop"
$Root = "H:\viral radar"
$Py = Join-Path $Root ".venv\Scripts\python.exe"
$Scripts = Join-Path $Root "repos\analyzer-skill\skills\analyzer\scripts"
$OutDir = Join-Path $Root "workspace\analyzer"

if (-not (Test-Path $Py)) {
    throw "Isolated venv not found at $Py"
}
New-Item -ItemType Directory -Path $OutDir -Force | Out-Null

Write-Host "[1/3] Fetching video into $OutDir..." -ForegroundColor Cyan
$fetchOutput = & $Py (Join-Path $Scripts "fetch.py") $Source --out $OutDir
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$videoPath = ($fetchOutput | Select-Object -Last 1).Trim()
if (-not (Test-Path -LiteralPath $videoPath)) {
    throw "Video path not found: $videoPath"
}

$baseName = [System.IO.Path]::GetFileNameWithoutExtension($videoPath)
$workDir = Join-Path $OutDir ($baseName + "-analysis")
New-Item -ItemType Directory -Path $workDir -Force | Out-Null

Write-Host "[2/3] Transcribing with Whisper ($Model)..." -ForegroundColor Cyan
$trArgs = @((Join-Path $Scripts "transcribe.py"), $videoPath, $workDir, "--model", $Model)
if ($Language) { $trArgs += @("--language", $Language) }
& $Py @trArgs
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host "[3/3] Extracting shots, cuts, WPM & contact sheets (threshold=$Threshold)..." -ForegroundColor Cyan
& $Py (Join-Path $Scripts "shots.py") $videoPath $workDir --threshold $Threshold
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host ""
Write-Host "DONE! Analysis outputs saved in:" -ForegroundColor Green
Write-Host "  $workDir"
Write-Host "  - transcript.md"
Write-Host "  - pacing.md"
Write-Host "  - sheet-1.jpg (contact sheet)"
Write-Host "  - shots\*.jpg (individual cut frames)"
