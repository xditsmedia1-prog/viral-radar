param(
    [int]$Port = 8765
)

$Root = "H:\viral radar"
$Py = Join-Path $Root ".venv\Scripts\python.exe"
$Portal = Join-Path $Root "portal.py"

$client = New-Object System.Net.Sockets.TcpClient
try {
    $iar = $client.BeginConnect("127.0.0.1", $Port, $null, $null)
    if ($iar.AsyncWaitHandle.WaitOne(250, $false) -and $client.Connected) {
        $client.Close()
        Write-Host "Viral Radar Studio already running on http://127.0.0.1:$Port" -ForegroundColor Green
        Start-Process "http://127.0.0.1:$Port"
        exit 0
    }
} catch {}
$client.Close()

Write-Host "Starting Viral Radar Studio on http://127.0.0.1:$Port ..." -ForegroundColor Cyan
& $Py $Portal --port $Port --open
