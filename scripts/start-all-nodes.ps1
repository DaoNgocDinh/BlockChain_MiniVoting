param(
    [switch]$InitGenesis,
    [switch]$ScaffoldOnly,
    [string]$FaultConfigPath = ''
)

# Script khởi động 4 validator nodes của MiniVoting
$ErrorActionPreference = 'Stop'
$projectRoot = [System.IO.Path]::GetFullPath((Split-Path -Parent $PSScriptRoot)).TrimEnd('\', '/')
$pythonPath = [System.IO.Path]::GetFullPath((Join-Path $projectRoot '.venv\Scripts\python.exe'))

. (Join-Path $PSScriptRoot 'node-process-lib.ps1')

if (-not (Test-Path -LiteralPath $pythonPath)) {
    throw 'Môi trường ảo .venv không tồn tại. Hãy cài đặt theo README.md trước.'
}

$configPath = Join-Path $projectRoot 'config\nodes.json'
$genesisPath = Join-Path $projectRoot 'config\genesis.json'
$configuration = Get-Content -LiteralPath $configPath -Raw | ConvertFrom-Json

# Xác minh genesis + 4 khóa validator thật cho chế độ đồng thuận sống (W3)
if (-not $ScaffoldOnly) {
    $needsGenesis = -not (Test-Path -LiteralPath $genesisPath)
    if (-not $needsGenesis) {
        foreach ($node in $configuration.nodes) {
            $nodeKeyPath = [System.IO.Path]::GetFullPath((Join-Path $projectRoot $node.key_path))
            if (-not (Test-Path -LiteralPath $nodeKeyPath)) {
                $needsGenesis = $true
                break
            }
            $keyText = (Get-Content -LiteralPath $nodeKeyPath -Raw -Encoding UTF8).Trim()
            if ([string]::IsNullOrWhiteSpace($keyText) -or $keyText.StartsWith('# Dev key placeholder')) {
                $needsGenesis = $true
                break
            }
        }
    }

    if ($needsGenesis) {
        if ($InitGenesis) {
            Write-Host "Đang khởi tạo genesis và khóa Ed25519 thật cho 4 validator..." -ForegroundColor Cyan
            & $pythonPath (Join-Path $projectRoot 'scripts\generate-genesis.py')
            if ($LASTEXITCODE -ne 0) {
                throw "Khởi tạo genesis thất bại (exit code $LASTEXITCODE)."
            }
        } else {
            throw "Thiếu config/genesis.json hoặc khóa Ed25519 thật cho 4 node. Hãy chạy '.\.venv\Scripts\python.exe scripts/generate-genesis.py' hoặc truyền cờ '-InitGenesis'."
        }
    }
}

$resolvedFaultConfig = ''
if (-not [string]::IsNullOrWhiteSpace($FaultConfigPath)) {
    $candidateFault = if ([System.IO.Path]::IsPathRooted($FaultConfigPath)) {
        $FaultConfigPath
    } else {
        Join-Path $projectRoot $FaultConfigPath
    }
    $resolvedFaultConfig = [System.IO.Path]::GetFullPath($candidateFault)
    if (-not (Test-Path -LiteralPath $resolvedFaultConfig)) {
        throw "Không tìm thấy file cấu hình fault injection tại $resolvedFaultConfig."
    }
}

$runDir = Join-Path $projectRoot '.run'
if (-not (Test-Path -LiteralPath $runDir)) {
    New-Item -ItemType Directory -Path $runDir | Out-Null
}
$logsDir = Join-Path $runDir 'logs'
if (-not (Test-Path -LiteralPath $logsDir)) {
    New-Item -ItemType Directory -Path $logsDir | Out-Null
}

$pidsFile = Join-Path $runDir 'nodes.json'

# Kiểm tra xem có node MiniVoting nào thuộc workspace này đang chạy hay entry chưa xử lý không
if (Test-Path -LiteralPath $pidsFile) {
    try {
        $existing = Get-Content -LiteralPath $pidsFile -Raw -Encoding UTF8 | ConvertFrom-Json
        $stillVerified = @()
        $unverified = @()
        foreach ($item in @($existing.nodes)) {
            $p = Get-Process -Id ([int]$item.pid) -ErrorAction SilentlyContinue
            if ($null -ne $p) {
                $info = Get-MiniVotingLiveProcessInfo -ProcessId ([int]$item.pid)
                $check = Test-MiniVotingNodeProcess -Entry $item -ProcessInfo $info
                if ($check.Verified) {
                    $stillVerified += $item
                } else {
                    $unverified += $item
                }
            }
        }
        if ($stillVerified.Count -gt 0) {
            Write-Warning "Đã có $($stillVerified.Count) node MiniVoting của repo đang chạy. Dùng scripts/stop-all-nodes.ps1 trước."
            exit 1
        }
        if ($unverified.Count -gt 0) {
            Write-Warning "Tồn tại $($unverified.Count) entry chưa xác minh trong .run/nodes.json. Hãy kiểm tra trước khi khởi động lại."
            exit 1
        }
    } catch {
        Write-Warning "File .run/nodes.json cũ không đọc được; sẽ tạo mới sau khi khởi động."
    }
}

# Kiểm tra trước các cổng cấu hình còn trống để tránh khởi động dở dang hoặc đụng tiến trình ngoài repo
foreach ($node in $configuration.nodes) {
    $listener = $null
    try {
        $ipAddr = $null
        if (-not [System.Net.IPAddress]::TryParse([string]$node.host, [ref]$ipAddr)) {
            $ipAddr = [System.Net.IPAddress]::Loopback
        }
        $listener = New-Object System.Net.Sockets.TcpListener($ipAddr, [int]$node.port)
        $listener.Start()
    } catch {
        throw "Cổng $($node.host):$($node.port) dành cho $($node.id) đang bị chiếm dụng. Hãy kiểm tra và giải phóng cổng trước khi khởi động (script không tự kill tiến trình ngoài repo)."
    } finally {
        if ($null -ne $listener) {
            $listener.Stop()
        }
    }
}

$modeLabel = if ($ScaffoldOnly) { "scaffold (W1)" } else { "đồng thuận sống (W3)" }
Write-Host "Khởi động 4 node MiniVoting ở chế độ $modeLabel..." -ForegroundColor Cyan
if (-not [string]::IsNullOrWhiteSpace($resolvedFaultConfig)) {
    Write-Host "  [OPT-IN FAULT] MINIVOTING_FAULT_CONFIG=$resolvedFaultConfig" -ForegroundColor Yellow
}

$startedNodes = @()
$prevEnv = @{
    NODE_ID                 = $env:NODE_ID
    MINIVOTING_LIVE_MODE    = $env:MINIVOTING_LIVE_MODE
    MINIVOTING_CONFIG_PATH  = $env:MINIVOTING_CONFIG_PATH
    MINIVOTING_GENESIS_PATH = $env:MINIVOTING_GENESIS_PATH
    MINIVOTING_FAULT_CONFIG = $env:MINIVOTING_FAULT_CONFIG
}

try {
    foreach ($node in $configuration.nodes) {
        # Đảm bảo thư mục dữ liệu của từng node tồn tại độc lập (không bao giờ xóa DB/keys hiện có)
        $nodeDataDir = [System.IO.Path]::GetFullPath((Join-Path $projectRoot $node.data_dir))
        if (-not (Test-Path -LiteralPath $nodeDataDir)) {
            New-Item -ItemType Directory -Path $nodeDataDir -Force | Out-Null
        }

        $arguments = Get-MiniVotingNodeArguments -Workspace $projectRoot -HostAddress $node.host -Port ([int]$node.port)
        $stdoutLog = Join-Path $logsDir "$($node.id).stdout.log"
        $stderrLog = Join-Path $logsDir "$($node.id).stderr.log"

        $env:NODE_ID = $node.id
        $env:MINIVOTING_LIVE_MODE = if ($ScaffoldOnly) { "0" } else { "1" }
        $env:MINIVOTING_CONFIG_PATH = $configPath
        $env:MINIVOTING_GENESIS_PATH = $genesisPath
        if (-not [string]::IsNullOrWhiteSpace($resolvedFaultConfig)) {
            $env:MINIVOTING_FAULT_CONFIG = $resolvedFaultConfig
        } else {
            Remove-Item Env:MINIVOTING_FAULT_CONFIG -ErrorAction SilentlyContinue
        }

        $process = Start-Process `
            -FilePath $pythonPath `
            -ArgumentList $arguments `
            -WorkingDirectory $projectRoot `
            -WindowStyle Hidden `
            -RedirectStandardOutput $stdoutLog `
            -RedirectStandardError $stderrLog `
            -PassThru
        $startTimeUtc = $process.StartTime.ToUniversalTime().ToString("o")

        $startedNodes += [PSCustomObject]@{
            id             = $node.id
            pid            = $process.Id
            start_time_utc = $startTimeUtc
            interpreter    = $pythonPath
            workspace      = $projectRoot
            host           = $node.host
            port           = [int]$node.port
            data_dir       = $nodeDataDir
            stdout_log     = $stdoutLog
            stderr_log     = $stderrLog
        }

        Write-Host "  -> Đã khởi tạo $($node.id) tại http://$($node.host):$($node.port) (PID: $($process.Id), log: .run/logs/$($node.id).*.log)"
    }
} finally {
    foreach ($k in $prevEnv.Keys) {
        if ($null -eq $prevEnv[$k]) {
            Remove-Item "Env:$k" -ErrorAction SilentlyContinue
        } else {
            Set-Item "Env:$k" -Value $prevEnv[$k]
        }
    }
}

# Lưu đầy đủ dấu vết nhận dạng tiến trình vào .run/nodes.json
$runtimeInfo = [PSCustomObject]@{
    schema_version = 2
    started_at     = (Get-Date).ToUniversalTime().ToString("o")
    workspace      = $projectRoot
    interpreter    = $pythonPath
    nodes          = $startedNodes
}

$jsonText = $runtimeInfo | ConvertTo-Json -Depth 5
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[System.IO.File]::WriteAllText($pidsFile, $jsonText + "`n", $utf8NoBom)

# Chờ và kiểm tra /health (+ /status ở chế độ sống) trên cả 4 node (timeout 20 giây)
Write-Host "`nĐang kiểm tra phản hồi /health của 4 node..." -ForegroundColor Cyan
$timeoutSeconds = 20
$sw = [System.Diagnostics.Stopwatch]::StartNew()
$healthMap = @{}
$statusMap = @{}

while ($sw.Elapsed.TotalSeconds -lt $timeoutSeconds -and $healthMap.Count -lt $startedNodes.Count) {
    foreach ($node in $startedNodes) {
        if (-not $healthMap.ContainsKey($node.id)) {
            try {
                $url = "http://$($node.host):$($node.port)/health"
                $resp = Invoke-RestMethod -Uri $url -Method Get -TimeoutSec 1 -ErrorAction Stop
                $readyOk = if ($ScaffoldOnly) { $true } else { $resp.consensus_ready -eq $true }
                if ($resp.status -eq 'ok' -and $resp.node_id -eq $node.id -and $readyOk) {
                    $healthMap[$node.id] = $resp
                    if (-not $ScaffoldOnly) {
                        try {
                            $stUrl = "http://$($node.host):$($node.port)/status"
                            $statusMap[$node.id] = Invoke-RestMethod -Uri $stUrl -Method Get -TimeoutSec 1 -ErrorAction Stop
                        } catch {
                            # /status có thể chưa sẵn sàng ngay lập tức
                        }
                    }
                }
            } catch {
                # Chờ uvicorn khởi động
            }
        }
    }
    Start-Sleep -Milliseconds 300
}

# In bảng tổng kết
Write-Host "`n=== BẢNG TRẠNG THÁI CÁC NODE ===" -ForegroundColor Green
$table = foreach ($node in $startedNodes) {
    $h = $healthMap[$node.id]
    $st = $statusMap[$node.id]
    [PSCustomObject]@{
        NodeId = $node.id
        Port   = $node.port
        PID    = $node.pid
        Health = if ($null -ne $h) { "OK (200)" } else { "TIMEOUT / CHƯA PHẢN HỒI" }
        Ready  = if ($null -ne $h) { $h.consensus_ready } else { $false }
        Height = if ($null -ne $st) { $st.committed_height } else { "-" }
        State  = if ($null -ne $st) { $st.consensus_state } else { "-" }
        Sync   = if ($null -ne $st) { $st.sync_state } else { "-" }
    }
}
$table | Format-Table -AutoSize

if ($healthMap.Count -eq $startedNodes.Count) {
    Write-Host "Cả 4 node đã khởi động thành công ($modeLabel)!" -ForegroundColor Green
    Write-Host "Chạy 'powershell -File scripts/stop-all-nodes.ps1' để dừng an toàn." -ForegroundColor Gray
} else {
    Write-Warning "Một số node chưa sẵn sàng trong ${timeoutSeconds}s. Kiểm tra log hoặc tiến trình."
    exit 1
}
