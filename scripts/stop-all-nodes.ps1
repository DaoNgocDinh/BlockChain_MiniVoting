param(
    [string[]]$NodeId = @()
)

# Script dừng an toàn 4 validator nodes (hoặc các node chọn lọc qua -NodeId) của MiniVoting
# Đối chiếu đầy đủ PID + thời điểm tạo + interpreter chuẩn hóa + command line node + workspace/port.
# Tuyệt đối không kill tiến trình không xác minh được và giữ lại entry chưa xác minh trong .run/nodes.json.
$ErrorActionPreference = 'Stop'
$projectRoot = [System.IO.Path]::GetFullPath((Split-Path -Parent $PSScriptRoot)).TrimEnd('\', '/')
$pidsFile = Join-Path $projectRoot '.run\nodes.json'

. (Join-Path $PSScriptRoot 'node-process-lib.ps1')

if (-not (Test-Path -LiteralPath $pidsFile)) {
    Write-Host "Không tìm thấy file .run/nodes.json. Không có thông tin tiến trình nào để dừng." -ForegroundColor Yellow
    exit 0
}

if ($NodeId.Count -gt 0) {
    Write-Host "Đang xác minh và dừng các node được chọn ($($NodeId -join ', '))..." -ForegroundColor Cyan
} else {
    Write-Host "Đang xác minh và dừng các tiến trình MiniVoting..." -ForegroundColor Cyan
}

$summary = Stop-MiniVotingNodes -PidsFile $pidsFile -NodeIds $NodeId

foreach ($item in $summary.Results) {
    switch ($item.Action) {
        'STOPPED' {
            Write-Host "  -> Đã dừng $($item.NodeId) (PID: $($item.Pid)) [VERIFIED]" -ForegroundColor Yellow
        }
        'ALREADY_EXITED' {
            Write-Host "  -> $($item.NodeId) (PID: $($item.Pid)) đã thoát từ trước." -ForegroundColor Gray
        }
        'SKIPPED' {
            Write-Warning "BỎ QUA $($item.NodeId) (PID: $($item.Pid)) — Không xác minh được quyền sở hữu ($($item.Reason)). Giữ lại entry trong .run/nodes.json."
        }
    }
}

foreach ($missingId in @($summary.UnmatchedNodeIds)) {
    Write-Warning "Không tìm thấy entry cho '$missingId' trong .run/nodes.json."
}

Write-Host "`nTổng kết: Đã dừng $($summary.StoppedCount), đã thoát trước $($summary.AlreadyExitedCount), bỏ qua an toàn $($summary.SkippedCount)." -ForegroundColor Green
if ($summary.PreservedCount -gt 0) {
    Write-Host "Giữ nguyên $($summary.PreservedCount) node còn lại đang chạy trong .run/nodes.json." -ForegroundColor Gray
}
if ($summary.SkippedCount -gt 0) {
    Write-Warning "Còn $($summary.SkippedCount) entry chưa xác minh được giữ lại tại .run/nodes.json để kiểm tra thủ công."
}
