param(
    [ValidateSet('node1', 'node2', 'node3', 'node4')]
    [string]$NodeId = 'node1',
    [switch]$ScaffoldOnly
)

$ErrorActionPreference = 'Stop'
$projectRoot = [System.IO.Path]::GetFullPath((Split-Path -Parent $PSScriptRoot)).TrimEnd('\', '/')
$pythonPath = Join-Path $projectRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $pythonPath)) {
    throw 'Create .venv and install requirements-lock.txt first; see README.md.'
}

$configPath = Join-Path $projectRoot 'config\nodes.json'
$genesisPath = Join-Path $projectRoot 'config\genesis.json'
$configuration = Get-Content -LiteralPath $configPath -Raw | ConvertFrom-Json
$nodeConfig = $configuration.nodes | Where-Object { $_.id -eq $NodeId }

$nodeDataDir = [System.IO.Path]::GetFullPath((Join-Path $projectRoot $nodeConfig.data_dir))
if (-not (Test-Path -LiteralPath $nodeDataDir)) {
    New-Item -ItemType Directory -Path $nodeDataDir -Force | Out-Null
}

if (-not $ScaffoldOnly) {
    if (-not (Test-Path -LiteralPath $genesisPath)) {
        throw "Không tìm thấy $genesisPath. Hãy chạy '.\.venv\Scripts\python.exe scripts/generate-genesis.py' trước."
    }
    $nodeKeyPath = [System.IO.Path]::GetFullPath((Join-Path $projectRoot $nodeConfig.key_path))
    if (-not (Test-Path -LiteralPath $nodeKeyPath)) {
        throw "Không tìm thấy khóa validator $nodeKeyPath. Hãy chạy '.\.venv\Scripts\python.exe scripts/generate-genesis.py' trước."
    }
    $keyPreview = (Get-Content -LiteralPath $nodeKeyPath -Raw -Encoding UTF8).Trim()
    if ($keyPreview.StartsWith('# Dev key placeholder')) {
        throw "Khóa $nodeKeyPath vẫn là placeholder. Hãy chạy '.\.venv\Scripts\python.exe scripts/generate-genesis.py' để sinh khóa Ed25519 thật."
    }
}

$prevNodeId = $env:NODE_ID
$prevLiveMode = $env:MINIVOTING_LIVE_MODE
$prevConfigPath = $env:MINIVOTING_CONFIG_PATH
$prevGenesisPath = $env:MINIVOTING_GENESIS_PATH

Push-Location $projectRoot
try {
    $env:NODE_ID = $NodeId
    $env:MINIVOTING_LIVE_MODE = if ($ScaffoldOnly) { '0' } else { '1' }
    $env:MINIVOTING_CONFIG_PATH = $configPath
    $env:MINIVOTING_GENESIS_PATH = $genesisPath

    & $pythonPath -m uvicorn src.api.app:app --app-dir "$projectRoot" --host $nodeConfig.host --port $nodeConfig.port
    if ($LASTEXITCODE -ne 0) { throw ('Node exited with code ' + $LASTEXITCODE) }
} finally {
    $env:NODE_ID = $prevNodeId
    $env:MINIVOTING_LIVE_MODE = $prevLiveMode
    $env:MINIVOTING_CONFIG_PATH = $prevConfigPath
    $env:MINIVOTING_GENESIS_PATH = $prevGenesisPath
    Pop-Location
}
