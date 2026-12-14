# Script kiểm tra trạng thái 4 validator nodes của MiniVoting
$ErrorActionPreference = 'Stop'
$projectRoot = [System.IO.Path]::GetFullPath((Split-Path -Parent $PSScriptRoot)).TrimEnd('\', '/')
$configPath = Join-Path $projectRoot 'config\nodes.json'
$configuration = Get-Content -LiteralPath $configPath -Raw | ConvertFrom-Json

. (Join-Path $PSScriptRoot 'node-process-lib.ps1')

$pidsFile = Join-Path $projectRoot '.run\nodes.json'
$entriesMap = @{}

if (Test-Path -LiteralPath $pidsFile) {
    try {
        $runtimeInfo = Get-Content -LiteralPath $pidsFile -Raw -Encoding UTF8 | ConvertFrom-Json
        foreach ($item in @($runtimeInfo.nodes)) {
            $entriesMap[$item.id] = $item
        }
    } catch {}
}

Write-Host "=== KIỂM TRA TRẠNG THÁI 4 NODE MINIVOTING ===" -ForegroundColor Cyan

$statusList = foreach ($node in $configuration.nodes) {
    $healthUrl = "http://$($node.host):$($node.port)/health"
    $statusUrl = "http://$($node.host):$($node.port)/status"
    $entry = if ($entriesMap.ContainsKey($node.id)) { $entriesMap[$node.id] } else { $null }
    $pidVal = if ($null -ne $entry) { $entry.pid } else { "N/A" }

    $procAlive = "KHÔNG CHẠY"
    if ($null -ne $entry) {
        $numericPid = [int]$entry.pid
        $p = Get-Process -Id $numericPid -ErrorAction SilentlyContinue
        if ($null -eq $p) {
            $procAlive = "ĐÃ THOÁT"
        } else {
            $info = Get-MiniVotingLiveProcessInfo -ProcessId $numericPid
            $check = Test-MiniVotingNodeProcess -Entry $entry -ProcessInfo $info
            if ($check.Verified) {
                $procAlive = "ĐANG CHẠY"
            } else {
                $procAlive = "PID KHÔNG KHỚP ($($check.Reason))"
            }
        }
    }

    $healthStatus = "OFFLINE"
    $consensusReady = "N/A"
    $committedHeight = "-"
    $consensusState = "-"
    $syncState = "-"
    $tipShort = "-"

    try {
        $resp = Invoke-RestMethod -Uri $healthUrl -Method Get -TimeoutSec 1 -ErrorAction Stop
        $healthStatus = "ONLINE (200)"
        $consensusReady = $resp.consensus_ready
        try {
            $st = Invoke-RestMethod -Uri $statusUrl -Method Get -TimeoutSec 1 -ErrorAction Stop
            $committedHeight = $st.committed_height
            $consensusState = $st.consensus_state
            $syncState = $st.sync_state
            if ($st.tip_hash) {
                $tipShort = ([string]$st.tip_hash).Substring(0, [Math]::Min(12, ([string]$st.tip_hash).Length))
            }
        } catch {
            $consensusState = "503"
        }
    } catch {
        $healthStatus = "OFFLINE / KHÔNG KẾT NỐI"
    }

    [PSCustomObject]@{
        NodeId         = $node.id
        Port           = $node.port
        PID            = $pidVal
        Process        = $procAlive
        Health         = $healthStatus
        Ready          = $consensusReady
        Height         = $committedHeight
        ConsensusState = $consensusState
        Sync           = $syncState
        TipHash        = $tipShort
    }
}

$statusList | Format-Table -AutoSize
