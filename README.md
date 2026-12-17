# BlockChain MiniVoting

Đồ án Chuỗi khối và công nghệ sổ cái phân tán, nhóm 4 thành viên.
Xây dựng blockchain permissioned với bốn validator cố định (`node1..node4`), giao dịch chuyển coin giả lập và giao thức đồng thuận ba pha **PROPOSE → PREPARE → COMMIT**; ngưỡng chốt là **3/4** chữ ký `COMMIT` hợp lệ từ các validator khác nhau (`view = 0`).

Đây là thiết kế **lấy cảm hứng từ PBFT (PBFT-inspired)**, không phải PBFT đầy đủ. Bản lõi dùng **leader cố định (`node1`)**; leader lỗi hoặc chia phiếu 2–2 sẽ làm hệ thống dừng tiến triển an toàn (`LEADER_UNAVAILABLE` / `STALLED`) để bảo toàn safety thay vì tự bầu leader mới hay hạ quorum. *Voting* ở đây là bỏ phiếu xác nhận block giữa các validator, không phải ứng dụng bầu cử người dùng.

## Trạng thái hiện tại (W6 — đóng băng bản lõi & nghiệm thu)

Trên `main` (từ commit `4fb4547`, đã tích hợp đầy đủ W1–W5 của cả 4 thành viên):
- **Lõi blockchain (`src/core` — TV1):** canonical JSON, SHA-256, chữ ký Ed25519 tách miền, thực thi giao dịch tuần tự, mempool 1 giao dịch chờ/sender, sinh genesis/ví CLI, workload tái lập và kiểm tra replay sổ cái (`verify_snapshot_integrity`).
- **Đồng thuận (`src/consensus` — TV2):** máy trạng thái 11 trạng thái nội bộ (trong đó `GET /status` trả 10 trạng thái gồm `SYNCING`, `STALLED`, còn `SAFETY_HALT` trả HTTP `503 NODE_HALTED`), persist-before-send, chống duplicate, phát hiện equivocation độc lập thứ tự, phục hồi khóa/phiếu sau restart và đối chiếu 3 lớp message count.
- **Mạng, lưu trữ, API & vận hành (`src/network`, `src/storage`, `src/api`, `scripts/` — TV3):** 4 tiến trình HTTP thật (`8001–8004`), SQLite tách biệt từng node (`journal_mode=WAL`, `synchronous=FULL`), commit nguyên tử, đồng bộ tuần tự `BlockSyncManager`, kiểm tra toàn vẹn lúc khởi động (T26 → `SAFETY_HALT`), tiêm lỗi mạng opt-in (`FaultInjector`, mặc định tắt), kiểm định vệ sinh release (`verify-release.py`) và bộ script PowerShell tương thích cả **Windows PowerShell 5.1** lẫn **PowerShell 7 (`pwsh`)**.
- **Giao diện & thực nghiệm (`frontend/`, `experiments/` — TV4):** React 6 màn hình tách rõ trạng thái thật từ API và dữ liệu mẫu, ma trận 30/30 `T01–T30` Pass và bộ dữ liệu thực nghiệm W5 (`experiments/runs/w5-main/`, 27/27 lượt, 0 fork/0 divergence).

Chi tiết kiến trúc triển khai, checklist release, demo restart/sync và nhật ký kiểm thử máy mới xem tại [Hướng dẫn triển khai & vận hành (docs/deployment.md)](docs/deployment.md), [Kịch bản demo restart/sync & checklist release (docs/demo/w6-restart-sync-demo.md)](docs/demo/w6-restart-sync-demo.md) và [Chương báo cáo TV3 (docs/report/deployment.md)](docs/report/deployment.md).

## Cài đặt từ bản checkout sạch trên Windows

Yêu cầu: **Python 3.12+** (hỗ trợ 3.12–3.14, CI chạy Python 3.13), **Git**, **Windows PowerShell 5.1** hoặc **PowerShell 7 (`pwsh`)**, và **Node.js 24** (`frontend/.nvmrc`) nếu chạy frontend.
Đảm bảo các cổng `127.0.0.1:8001–8004` đang trống. Các lệnh dưới đây chạy tại **thư mục gốc repository**:

```powershell
git clone https://github.com/DaoNgocDinh/BlockChain_MiniVoting.git
cd BlockChain_MiniVoting
py -3.12 -m venv .venv
# Cài đặt từ lockfile tái lập của nhóm:
.\.venv\Scripts\python.exe -m pip install -r requirements-lock.txt
```

*(Nếu dùng Python 3.13, thay `py -3.12` bằng `py -3.13`.)*

### 1. Sinh genesis + khóa Ed25519 cục bộ và khởi chạy 4 validator

Chạy một lệnh để tự khởi tạo `config/genesis.json`, `config/genesis.sha256` + khóa riêng cục bộ trong `keys/` (nếu chưa có) và bật đồng thời 4 node đồng thuận thật:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/start-all-nodes.ps1 -InitGenesis
```

Hoặc trên PowerShell 7 (`pwsh`):

```powershell
pwsh -NoProfile -File scripts/start-all-nodes.ps1 -InitGenesis
```

- Mỗi node chạy độc lập trên cổng riêng (`node1:8001`, `node2:8002`, `node3:8003`, `node4:8004`), sở hữu thư mục database riêng (`data/node1..4/ledger.sqlite`), khóa riêng (`keys/node1..4.key`) và log riêng (`.run/logs/node1..4.{stdout,stderr}.log`).
- Các lần khởi động lại sau khi đã có `config/genesis.json` và `keys/`, chỉ cần chạy không cần `-InitGenesis` (dữ liệu sổ cái và khóa đã lưu được giữ nguyên):

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/start-all-nodes.ps1
```

### 2. Kiểm tra trạng thái cụm 4 node

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/status-nodes.ps1
```

Script đối chiếu xác minh từng PID trong `.run/nodes.json` với tiến trình đang chạy và gọi `GET /health` + `GET /status` (`committed_height`, `consensus_state`, `sync_state`, `tip_hash`).

### 3. Gửi giao dịch Ed25519 thật bằng ví CLI

```powershell
$bob = (.\.venv\Scripts\python.exe scripts/wallet.py address --key-file keys/wallets/bob.key | ConvertFrom-Json).address
.\.venv\Scripts\python.exe scripts/wallet.py sign --key-file keys/wallets/alice.key --recipient $bob --amount 25 --nonce 1 --output .run/tx1.json
# Gửi tới leader (8001) hoặc bất kỳ follower nào (ví dụ node2: 8002 — follower sẽ tự chuyển tiếp tới leader):
.\.venv\Scripts\python.exe scripts/wallet.py send --tx-file .run/tx1.json --node-url http://127.0.0.1:8002
```

Chạy lại `scripts/status-nodes.ps1` để xác nhận cả 4 node cùng chốt `Height = 1` với cùng `TipHash`.

### 4. Thu thập metadata môi trường / commit (phục vụ workload & báo cáo)

```powershell
.\.venv\Scripts\python.exe scripts/collect-env-metadata.py --run-id local-smoke --seed 42 --output .run/env-metadata.json
```

File JSON xuất ra chỉ chứa thông tin công khai (OS, CPU, Python, PowerShell, phiên bản thư viện, commit Git, topology `config/nodes.json`, `genesis_hash`, trạng thái fault injection) — **không** ghi private key hay đường dẫn tuyệt đối của máy.

### 5. Dừng an toàn 4 node (hoặc dừng riêng 1 follower khi demo)

```powershell
# Dừng toàn bộ 4 node:
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/stop-all-nodes.ps1

# Hoặc dừng riêng 1 follower (ví dụ node4 trong demo restart/sync):
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/stop-all-nodes.ps1 -NodeId node4
```

- Script **tuyệt đối không** kill tiến trình ngoài repo (đối chiếu đủ PID, thời điểm khởi tạo theo UTC trong ngưỡng 2 giây, interpreter `.venv`, `--app-dir`, `--host`, `--port`). Nếu thiếu thông tin xác minh thì bỏ qua an toàn và giữ nguyên entry trong `.run/nodes.json`.
- Lệnh dừng **không bao giờ** xóa `data/node*`, `keys/` hay `config/genesis.json`. Khi truyền `-NodeId`, các node còn lại được giữ nguyên trong `.run/nodes.json`.

### 6. Chạy đơn lẻ 1 node ở foreground (debug) hoặc Linux/macOS

```powershell
powershell -NoProfile -File scripts/run-node.ps1 -NodeId node1
```

Mở `http://127.0.0.1:8001/health`, `http://127.0.0.1:8001/status` hoặc `http://127.0.0.1:8001/docs`. Nhấn `Ctrl+C` để dừng.

Trên Linux/macOS:

```bash
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements-lock.txt
.venv/bin/python scripts/generate-genesis.py
NODE_ID=node1 MINIVOTING_LIVE_MODE=1 .venv/bin/python -m uvicorn src.api.app:app --app-dir . --host 127.0.0.1 --port 8001
```

*(Mở 4 terminal tương ứng `node1..node4` trên các cổng `8001..8004`.)*

### 7. Tiêm lỗi mạng (opt-in cho thử nghiệm fault)

Lớp tiêm lỗi (`src/network/faults.py`) **mặc định tắt hoàn toàn (`enabled=false`)**. Chỉ khi thử nghiệm fault mới truyền tường minh `-FaultConfigPath`:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/start-all-nodes.ps1 -FaultConfigPath .run/fault-delay.json
```

Xem định dạng file JSON và các quy tắc an toàn tại [docs/deployment.md](docs/deployment.md#6-tiêm-lỗi-mạng-opt-in-và-thu-thập-metadata-thực-nghiệm).

## Chạy frontend

Yêu cầu Node.js `24.21.0` (`frontend/.nvmrc`, npm lockfile v3):

```powershell
cd frontend
npm ci
npm run dev
```

Mở URL Vite hiển thị. Dev proxy kết nối bốn API local `8001–8004`; frontend không lưu khóa validator. Xem thêm [frontend/README.md](frontend/README.md) và [docs/ui.md](docs/ui.md).

## Kiểm thử và kiểm tra trước khi mở pull request / release

```powershell
.\.venv\Scripts\python.exe -m ruff check src tests scripts experiments
.\.venv\Scripts\python.exe -m ruff format --check src tests scripts experiments
node scripts/verify-wire-v1.mjs
.\.venv\Scripts\python.exe scripts/verify-release.py
.\.venv\Scripts\python.exe -m pytest -q
cd frontend
npm run lint
npm test
npm run build
```

Chạy riêng bộ kiểm thử triển khai, đồng bộ, tiêm lỗi & vệ sinh release (TV3 W4–W6):

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_process_scripts.py tests/test_deployment_ops.py tests/test_release_readiness.py tests/fault/test_tv3_w4_sync_and_faults.py -v
```

Chạy live smoke test 4 node thật (khi 4 node đang chạy trên `8001–8004`):

```powershell
$bob = (.\.venv\Scripts\python.exe scripts/wallet.py address --key-file keys/wallets/bob.key | ConvertFrom-Json).address
.\.venv\Scripts\python.exe scripts/wallet.py sign --key-file keys/wallets/alice.key --recipient $bob --amount 10 --nonce 2 --output .run/smoke-tx.json
$env:MINIVOTING_W3_TX_FILE = ".run/smoke-tx.json"
.\.venv\Scripts\python.exe -m pytest tests/integration/test_tv4_w3_live.py -v
Remove-Item Env:MINIVOTING_W3_TX_FILE
```

GitHub Actions chạy lint, format, toàn bộ `pytest` (kể cả kiểm thử script PowerShell trên `pwsh` 7) và lint/test/build frontend trên mọi push vào `main` và pull request.

## Tài liệu dự án

- [Hướng dẫn triển khai & vận hành (TV3)](docs/deployment.md): cài máy mới, topology, log, xử lý `SAFETY_HALT`, fault opt-in, checklist release và giới hạn chạy cùng máy.
- [Demo W6 · Dừng follower, restart, đồng bộ catch-up & backup demo (TV3)](docs/demo/w6-restart-sync-demo.md).
- [Chương báo cáo TV3 · Mạng, lưu trữ, triển khai và phục hồi](docs/report/deployment.md).
- [Hướng dẫn chi tiết thư mục scripts/](scripts/README.md).
- [Kế hoạch gốc](docs/ke-hoach.md): phạm vi, protocol đề xuất, 30 kịch bản test, phương pháp đo và tiến độ 6 tuần.
- [Hợp đồng giao tiếp v1](docs/api-contract.md), [Mô hình wire](docs/wire-models.md), [Interface giữa các module](docs/module-interfaces.md).
- [Mô hình dữ liệu, thực thi và ví CLI (TV1)](docs/data-model.md).
- [Đặc tả đồng thuận (TV2)](docs/protocol.md) và [Máy trạng thái](docs/consensus-state-machine.md).
- [Ma trận kiểm thử T01–T30](docs/test-matrix.md) và [Khung báo cáo](docs/report/outline.md).
- [Chạy W4 với bốn node và kiểm tra dashboard](docs/demo/w4-regression.md).
- [Demo đồng thuận W6 · quorum 3/4, phiếu lặp/giả, leader lỗi và vấn đáp (TV2)](docs/demo/w6-consensus-demo.md).
- [Wireframe và checklist review W1](docs/ui.md), [Thiết lập bảo vệ main](docs/github-setup.md), [Issues](https://github.com/DaoNgocDinh/BlockChain_MiniVoting/issues).
- [Phân công](docs/phan-cong.md), [Backlog](docs/backlog.md), [Quy trình Git](CONTRIBUTING.md).

## Lưu ý bảo mật và giới hạn

- Private keys (`keys/`, `*.key`), `.env`, `.venv/`, `node_modules/`, `data/`, `.run/` và `config/genesis.json` cục bộ đều nằm trong `.gitignore`; **không bao giờ commit private key hay DB chạy thật**.
- Chạy 4 tiến trình trên cùng một laptop mô phỏng độc lập ở tầng tiến trình, cổng TCP, khóa ký và tệp SQLite, nhưng vẫn chia sẻ cùng miền lỗi vật lý (CPU, ổ đĩa, RAM, nguồn điện) của một máy. Các cấu hình nâng cao (Docker/LAN) chỉ xem xét sau khi hoàn tất nghiệm thu lõi.
