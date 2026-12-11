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
    $url = "http://$($node.host):$($node.port)/health"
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
    try {
        $resp = Invoke-RestMethod -Uri $url -Method Get -TimeoutSec 1 -ErrorAction Stop
        $healthStatus = "ONLINE (200)"
        $consensusReady = $resp.consensus_ready
    } catch {
        $healthStatus = "OFFLINE / KHÔNG KẾT NỐI"
    }

    [PSCustomObject]@{
        NodeId         = $node.id
        Port           = $node.port
        PID            = $pidVal
        Process        = $procAlive
        Health         = $healthStatus
        ConsensusReady = $consensusReady
    }
}

$statusList | Format-Table -AutoSize
