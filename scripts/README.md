# Bộ script vận hành và phát triển MiniVoting

Thư mục này chứa các script PowerShell và Python phục vụ khởi tạo genesis/khóa Ed25519, khởi chạy 4 validator thật (W3), gửi giao dịch ví CLI, theo dõi trạng thái đồng thuận và dừng an toàn cụm node.

## Danh sách scripts

| Script | Ngôn ngữ | Chức năng | Lưu ý an toàn |
|---|---|---|---|
| `scripts/generate-genesis.py` | Python | Sinh khóa Ed25519 thật cho 4 validator + ví demo (`alice`, `bob`, `carol`) trong `keys/` và tạo `config/genesis.json`, `config/genesis.sha256` | Không commit `keys/` (đã có trong `.gitignore`) |
| `scripts/generate-dev-keys.py` | Python | Khởi tạo 4 thư mục `data/node1..4/` độc lập và placeholder khóa (W1) | Được thay thế bằng khóa thật khi chạy `generate-genesis.py` |
| `scripts/run-node.ps1` | PowerShell | Khởi chạy 1 node ở foreground (`-NodeId node1..node4`, mặc định bật `MINIVOTING_LIVE_MODE=1`; hỗ trợ `-ScaffoldOnly`) | Kiểm tra sẵn `config/genesis.json` và khóa thật trước khi chạy |
| `scripts/start-all-nodes.ps1` | PowerShell | Khởi chạy cùng lúc 4 node ở background (`MINIVOTING_LIVE_MODE=1`), lưu dấu vết tiến trình vào `.run/nodes.json`, chờ `/health` (`consensus_ready=true`) và đọc `/status` | Hỗ trợ `-InitGenesis` để tự gọi `generate-genesis.py` nếu chưa có; hỗ trợ `-ScaffoldOnly` cho kiểm tra W1 |
| `scripts/status-nodes.ps1` | PowerShell | Báo cáo trạng thái tiến trình (PID xác minh), `/health` và `/status` (`committed_height`, `consensus_state`, `sync_state`, `tip_hash`) của 4 node | Dùng theo dõi cụm node trực tiếp |
| `scripts/stop-all-nodes.ps1` | PowerShell | Dừng an toàn 4 tiến trình node theo `.run/nodes.json` | **Đối chiếu đủ PID + thời điểm tạo + interpreter + command line (`uvicorn`, `--app-dir`, `--host`, `--port`)**; bỏ qua và giữ lại entry nếu không xác minh được |
| `scripts/node-process-lib.ps1` | PowerShell | Thư viện xác minh quyền sở hữu tiến trình dùng chung cho `start`/`stop`/`status` | Hỗ trợ tiêm process double trong kiểm thử tự động |
| `scripts/wallet.py` | Python | Ví CLI ký và gửi giao dịch Ed25519 thật tới bất kỳ node nào (`keygen`, `address`, `sign`, `send`) | Không in private key ra stdout |
| `scripts/setup-github.ps1` | PowerShell | Thiết lập labels, milestones và protection rules trên GitHub | Dùng cho nhóm trưởng khi khởi tạo repo |

## Hướng dẫn chạy 4 node đồng thuận thật (W3)

### 1. Sinh genesis và khóa Ed25519 cục bộ (chỉ cần làm lần đầu hoặc khi tạo mạng mới)
```powershell
.\.venv\Scripts\python.exe scripts/generate-genesis.py
```

### 2. Khởi chạy toàn bộ 4 node thật
```powershell
powershell -ExecutionPolicy Bypass -File scripts/start-all-nodes.ps1
```
*(Hoặc truyền `-InitGenesis` để tự động tạo genesis nếu chưa tồn tại.)*

### 3. Kiểm tra trạng thái đồng thuận của cả 4 node
```powershell
powershell -ExecutionPolicy Bypass -File scripts/status-nodes.ps1
```

### 4. Gửi giao dịch ký thật bằng ví CLI (tới leader `8001` hoặc follower `8002..8004`)
```powershell
$bob = (.\.venv\Scripts\python.exe scripts/wallet.py address --key-file keys/wallets/bob.key | ConvertFrom-Json).address
.\.venv\Scripts\python.exe scripts/wallet.py sign --key-file keys/wallets/alice.key --recipient $bob --amount 25 --nonce 1 --output .run/tx1.json
.\.venv\Scripts\python.exe scripts/wallet.py send --tx-file .run/tx1.json --node-url http://127.0.0.1:8001
```

### 5. Chạy live smoke test 4 node thật (TV4 W3)
```powershell
$bob = (.\.venv\Scripts\python.exe scripts/wallet.py address --key-file keys/wallets/bob.key | ConvertFrom-Json).address
.\.venv\Scripts\python.exe scripts/wallet.py sign --key-file keys/wallets/alice.key --recipient $bob --amount 10 --nonce 2 --output .run/smoke-tx.json
$env:MINIVOTING_W3_TX_FILE = ".run/smoke-tx.json"
.\.venv\Scripts\python.exe -m pytest tests/integration/test_tv4_w3_live.py -v
Remove-Item Env:MINIVOTING_W3_TX_FILE
```

### 6. Dừng an toàn toàn bộ cụm
```powershell
powershell -ExecutionPolicy Bypass -File scripts/stop-all-nodes.ps1
```

## Nguyên tắc thiết kế (Design Guidelines)
- Không kill tiến trình chung theo tên `python`. Mọi thao tác dừng đều dựa trên PID được lưu tại `.run/nodes.json` kết hợp kiểm tra đường dẫn thực thi và command line.
- 4 validator sở hữu 4 thư mục cơ sở dữ liệu (`data/node1/` .. `data/node4/`) và khóa riêng biệt (`keys/node1.key` .. `keys/node4.key`), tuyệt đối không chia sẻ bộ nhớ hoặc database.
- Mỗi node chỉ bật chế độ đồng thuận thật khi `MINIVOTING_LIVE_MODE=1` và xác minh khớp `genesis_hash` + `chain_id` + public key validator trước khi mở cổng phục vụ.
- Khi khởi động lại từ DB đã có dữ liệu, `NodeRuntime` tự động replay toàn bộ chuỗi block đã commit từ genesis, đối chiếu `state_hash`, `CommitCertificate` (quorum 3/4) và chỉ mục `committed_transactions` trước khi mở bỏ phiếu; nếu phát hiện sai lệch cục bộ (T26), node chuyển ngay sang `SAFETY_HALT` (`503 NODE_HALTED`, không ký/vote mù, giữ `GET /metrics` trả `200`).
- Lớp tiêm lỗi mạng (`src/network/faults.py` — drop, delay, duplicate, partition) **mặc định tắt hoàn toàn (`enabled=False`)** trong vận hành thường và chỉ kích hoạt tường minh trong kiểm thử/thực nghiệm fault (hoặc khi đặt biến môi trường opt-in `MINIVOTING_FAULT_CONFIG` có `"enabled": true`).

## Chạy bộ kiểm thử đồng bộ, phục hồi và tiêm lỗi (W4 — Issue #15)
```powershell
.\.venv\Scripts\python.exe -m pytest tests/fault/ -v
```
