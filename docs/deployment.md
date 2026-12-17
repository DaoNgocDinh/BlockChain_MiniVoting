# Hướng dẫn Triển khai và Vận hành Cụm 4 Node MiniVoting

**Phụ trách:** TV3 (`@pvduc05`) · **Issues:** `#19` (`[TV3][W5]`), `#23` (`[TV3][W6]`) · **Nền mã nguồn đối chiếu:** `main` (`4fb4547` — đã tích hợp đủ W1–W5 của cả 4 thành viên: `#25`–`#47`).

Tài liệu này là sổ tay vận hành chuẩn để bất kỳ thành viên hoặc người đánh giá nào có thể triển khai, kiểm chứng, khởi động lại, xử lý sự cố và chạy thử nghiệm workload/fault trên **một máy mới từ bản checkout sạch**, không phụ thuộc đường dẫn máy tác giả.

---

## 1. Topology cụm 4 validator và tách biệt dữ liệu

Cấu hình chuẩn nằm tại [`config/nodes.json`](../config/nodes.json) (`chain_id = "minivoting-dev"`, `leader_id = "node1"`, `quorum = 3`):

| Validator | Vai trò cố định (`view = 0`) | HTTP Endpoint | Cơ sở dữ liệu SQLite riêng | Khóa Ed25519 riêng | Log chạy nền |
|---|---|---|---|---|---|
| `node1` | **Leader cố định** | `http://127.0.0.1:8001` | `data/node1/ledger.sqlite` | `keys/node1.key` | `.run/logs/node1.{stdout,stderr}.log` |
| `node2` | Follower | `http://127.0.0.1:8002` | `data/node2/ledger.sqlite` | `keys/node2.key` | `.run/logs/node2.{stdout,stderr}.log` |
| `node3` | Follower | `http://127.0.0.1:8003` | `data/node3/ledger.sqlite` | `keys/node3.key` | `.run/logs/node3.{stdout,stderr}.log` |
| `node4` | Follower | `http://127.0.0.1:8004` | `data/node4/ledger.sqlite` | `keys/node4.key` | `.run/logs/node4.{stdout,stderr}.log` |

Các nguyên tắc cách ly bắt buộc:
- **4 tiến trình hệ điều hành độc lập:** Mỗi node chạy một tiến trình `uvicorn src.api.app:app` riêng, không dùng chung bộ nhớ RAM, không chia sẻ kết nối SQLite.
- **Tách biệt khóa tuyệt đối:** Mỗi tiến trình chỉ nạp đúng khóa riêng theo `node_id` và đối chiếu khóa công khai khớp `config/genesis.json` trước khi mở cổng (`load_validator_private_key()`). Không một node nào (kể cả leader `node1`) nắm giữ private key của validator khác.
- **Độ bền lưu trữ SQLite:** Mỗi DB mở với `PRAGMA journal_mode = WAL`, `PRAGMA synchronous = FULL`, `PRAGMA foreign_keys = ON`, `busy_timeout = 2000ms` và được xác minh lại ở mỗi lần khởi động (`verify_durability_pragmas()`).
- **Chính sách không xóa dữ liệu âm thầm:** Không có lệnh `start`, `status`, hay `stop` nào được phép xóa `data/node*`, `keys/` hoặc `config/genesis.json`.

---

## 2. Yêu cầu môi trường trên máy mới

| Thành phần | Phiên bản yêu cầu | Ghi chú |
|---|---|---|
| Hệ điều hành chính | Windows 10/11 (khuyến nghị) | Hỗ trợ đầy đủ script `.ps1`; Linux/macOS chạy trực tiếp qua `uvicorn` |
| Shell trên Windows | Windows PowerShell **5.1** hoặc PowerShell **7 (`pwsh`)** | Đã chuẩn hóa so khớp thời gian UTC trên cả hai shell (PR `#44`) |
| Python | **3.12+** (hỗ trợ 3.12–3.14; CI dùng 3.13) | Dùng lockfile [`requirements-lock.txt`](../requirements-lock.txt) |
| Node.js (nếu chạy UI / kiểm wire JS) | **24.21.0** (`frontend/.nvmrc`) | Dùng `npm ci` trong `frontend/` |
| Cổng TCP | `127.0.0.1:8001–8004` trống | `start-all-nodes.ps1` kiểm tra trước khi spawn; báo lỗi rõ nếu bị chiếm |

---

## 3. Quy trình cài đặt và kiểm chứng từ checkout sạch

Chạy lần lượt các lệnh sau tại **thư mục gốc repository** (không dùng đường dẫn tuyệt đối):

### Bước 1 · Clone và tạo môi trường ảo tái lập
```powershell
git clone https://github.com/DaoNgocDinh/BlockChain_MiniVoting.git
cd BlockChain_MiniVoting
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-lock.txt
```

### Bước 2 · Sinh genesis + khóa cục bộ và khởi chạy 4 node thật
```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/start-all-nodes.ps1 -InitGenesis
```
*(Trên PowerShell 7 thay `powershell -NoProfile -ExecutionPolicy Bypass` bằng `pwsh -NoProfile`.)*

Kết quả mong đợi:
- Sinh `config/genesis.json`, `config/genesis.sha256`, 4 khóa validator (`keys/node1..4.key`) và 3 ví demo (`keys/wallets/{alice,bob,carol}.key`, số dư khởi tạo: `alice = 1000`, `bob = 1000`, `carol = 0`).
- Ghi bảng ánh xạ 4 tiến trình kèm dấu vết nhận dạng vào `.run/nodes.json` (schema v2) và mở log từng node tại `.run/logs/node{1..4}.{stdout,stderr}.log`.
- Cả 4 node báo `Health = OK (200)`, `Ready = True`, `Height = 0`, `State = WAIT_PROPOSAL`, `Sync = SYNCED`.

### Bước 3 · Kiểm tra trạng thái cụm & gửi 1 giao dịch thật
```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/status-nodes.ps1

$bob = (.\.venv\Scripts\python.exe scripts/wallet.py address --key-file keys/wallets/bob.key | ConvertFrom-Json).address
.\.venv\Scripts\python.exe scripts/wallet.py sign --key-file keys/wallets/alice.key --recipient $bob --amount 40 --nonce 1 --output .run/tx1.json
.\.venv\Scripts\python.exe scripts/wallet.py send --tx-file .run/tx1.json --node-url http://127.0.0.1:8002
```

Lưu ý: `POST /transactions` trả `202` (`accepted_not_committed`) mới xác nhận giao dịch đã được tiếp nhận vào mempool/hàng đợi forward, **chưa** phải finality. Sau 1–2 giây, chạy lại `scripts/status-nodes.ps1` để xác nhận cả 4 node đều đạt `Height = 1`, `Sync = SYNCED` và cùng `TipHash`.

### Bước 4 · Dừng an toàn và kiểm tra khởi động lại (persistence)
```powershell
# Dừng an toàn cả 4 node (xác minh 4/4 [VERIFIED], xóa .run/nodes.json, giữ nguyên data/ và keys/)
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/stop-all-nodes.ps1

# Khởi động lại KHÔNG dùng -InitGenesis — 4 node phải đọc lại DB cũ và giữ Height = 1
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/start-all-nodes.ps1
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/status-nodes.ps1

# Dừng sạch cụm sau khi kiểm tra
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/stop-all-nodes.ps1
```

### Bước 5 · Chạy kiểm thử tự động, kiểm định release & kiểm tra chất lượng
```powershell
.\.venv\Scripts\python.exe -m ruff check src tests scripts experiments
.\.venv\Scripts\python.exe -m ruff format --check src tests scripts experiments
node scripts/verify-wire-v1.mjs
.\.venv\Scripts\python.exe scripts/verify-release.py
.\.venv\Scripts\python.exe -m pytest -q
```

---

## 4. Cơ chế an toàn tiến trình, log và xử lý khi có PID bất thường

### 4.1. Quy tắc xác minh quyền sở hữu tiến trình (`scripts/node-process-lib.ps1`)
Trước khi dừng bất kỳ PID nào trong `.run/nodes.json`, `Test-MiniVotingNodeProcess` kiểm tra đồng thời **6 điều kiện**:
1. Đủ toàn bộ trường bắt buộc (`pid`, `start_time_utc`, `interpreter`, `workspace`, `host`, `port`).
2. Truy vấn được thông tin tiến trình sống qua WMI/CIM (`Get-CimInstance Win32_Process`); nếu không đọc được → fail-closed (`UNREADABLE_PROCESS_INFO`).
3. Khớp tuyệt đối `PID`.
4. Khớp thời điểm khởi tạo tiến trình theo **UTC** trong dung sai `±2 giây` (chống PID tái sử dụng sau khi tiến trình cũ thoát). Helper `ConvertTo-MiniVotingUtcDateTime` chuẩn hóa theo kiểu dữ liệu thực tế (`DateTime` với `Utc`/`Local` → `.ToUniversalTime()`, `DateTimeOffset` → `.UtcDateTime`, chuỗi ISO bắt buộc có `Z` hoặc `±HH:MM`; giá trị `Unspecified` hoặc thiếu múi giờ → fail-closed `UNREADABLE_START_TIME`), đảm bảo chạy đúng ở mọi múi giờ (kể cả UTC+7) trên cả PowerShell 5.1 và PowerShell 7.
5. Khớp đường dẫn tuyệt đối đã chuẩn hóa của interpreter `.venv\Scripts\python.exe`.
6. Khớp đầy đủ dòng lệnh `-m uvicorn src.api.app:app --app-dir "<workspace>" --host <host> --port <port>` (phân biệt nhiều bản checkout khác thư mục và từ chối mọi script Python khác dùng cùng `.venv`).

Nếu bất kỳ kiểm tra nào thất bại: script **từ chối kill**, in cảnh báo lý do cụ thể (`START_TIME_MISMATCH`, `WORKSPACE_MISMATCH`, `CMDLINE_NOT_MINIVOTING_NODE`, v.v.) và **giữ lại entry chưa xác minh trong `.run/nodes.json`** để người vận hành tự kiểm tra.

Để dừng riêng một follower trong lúc demo (ví dụ `node4`) mà vẫn giữ nguyên cơ chế xác minh 6 điều kiện và không đụng `node1..node3`:
```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/stop-all-nodes.ps1 -NodeId node4
```

### 4.2. Đọc log khi gặp sự cố khởi động
Mỗi lần chạy `start-all-nodes.ps1`, stdout/stderr của từng node được ghi riêng vào:
- `.run/logs/node1.stdout.log` / `.run/logs/node1.stderr.log`
- `.run/logs/node2.stdout.log` / `.run/logs/node2.stderr.log`
- `.run/logs/node3.stdout.log` / `.run/logs/node3.stderr.log`
- `.run/logs/node4.stdout.log` / `.run/logs/node4.stderr.log`

Để xem nhanh lỗi gần nhất trên 1 node:
```powershell
Get-Content .run/logs/node4.stderr.log -Tail 50
```

---

## 5. Xử lý sự cố khi node vào `SAFETY_HALT` (`503 NODE_HALTED`)

Node tự động chuyển sang `ConsensusState.SAFETY_HALT` khi gặp một trong các sự cố nghiêm trọng sau:
- **Sai lệch toàn vẹn sổ cái lúc khởi động (T26):** phát hiện sửa `accounts`, `node_metadata.state_hash`, `blocks` (`block_json`, `state_hash` ở height 0 hoặc height dương, `timestamp_ms`, `proposer_id`, `tx_list_hash`, `certificate_json`), `committed_transactions` (chỉ mục hoặc `tx_json`), hoặc xung đột recovery lock/vote.
- **Xung đột finality:** nhận hai `FinalizedBlock` đều hợp lệ chữ ký + 3/4 `CommitCertificate` nhưng khác `block_hash` tại cùng một `height` đã chốt.
- **Lỗi I/O ghi DB nghiêm trọng (`StorageUnavailableError`):** không thể ghi nguyên tử block trong lúc đồng bộ.

Biểu hiện quan sát qua API:
- `GET /health` trả HTTP `200` nhưng `consensus_ready = false`.
- `GET /status`, `POST /transactions`, `POST /peer/*` trả HTTP `503` với `detail.code = "NODE_HALTED"`.
- Khi DB cục bộ hỏng (`_storage_corrupted = true`), các route đọc sổ cái (`GET /blocks`, `GET /blocks/{height}`, `GET /accounts/{address}`, `GET /transactions/{tx_id}`) cũng trả `503 NODE_HALTED` để không phục vụ dữ liệu đã bị sửa.
- `GET /metrics` tiếp tục trả `200` để phục vụ điều tra.

Quy trình xử lý đúng cho người vận hành:
1. **Không tự xóa khóa hay DB ngay:** sao lưu lại `data/nodeX/ledger.sqlite` (cùng `-wal`, `-shm`) và `.run/logs/nodeX.*.log` để kiểm tra nguyên nhân và giữ bằng chứng chống ký hai lần (`height_locks`, `own_votes`, `consensus_equivocations`).
2. **Dừng node gặp sự cố** bằng `stop-all-nodes.ps1` (hoặc dừng riêng tiến trình node đó sau khi xác minh đúng PID).
3. **Nếu muốn khởi tạo một mạng thử nghiệm mới sạch từ đầu** (ví dụ chạy lại thí nghiệm khác): tạo thư mục làm việc riêng hoặc chủ động xóa `data/`, `keys/`, `config/genesis.json`, `config/genesis.sha256` bằng tay rồi chạy lại `scripts/start-all-nodes.ps1 -InitGenesis` (sinh `genesis_hash` mới, không trộn chuỗi cũ với chuỗi mới). **Tuyệt đối không** xóa riêng bảng `height_locks`/`own_votes` của một node rồi cho node đó tái tham gia cùng mạng đang chạy.

---

## 6. Tiêm lỗi mạng (opt-in) và thu thập metadata thực nghiệm

### 6.1. Tiêm lỗi mạng (`MINIVOTING_FAULT_CONFIG`)
- **Mặc định tắt hoàn toàn (`enabled = false`):** khi không đặt biến môi trường `MINIVOTING_FAULT_CONFIG` (hoặc `"enabled": false`), `HttpPeerTransport` không kích hoạt bất kỳ luật drop/delay/duplicate/partition nào.
- Khi cần chạy thực nghiệm trễ mạng (E2) hoặc chia cắt mạng (E4), tạo file JSON tạm trong `.run/` (đã nằm trong `.gitignore`), ví dụ `.run/fault-delay.json`:

```json
{
  "enabled": true,
  "seed": 42,
  "delay_ms": 100,
  "delay_jitter_ms": 20,
  "drop_rate": 0.0,
  "duplicate_rate": 0.0,
  "partitions": []
}
```

Khởi chạy cụm với cờ tường minh `-FaultConfigPath`:
```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/start-all-nodes.ps1 -FaultConfigPath .run/fault-delay.json
```
*(Chạy lại `start-all-nodes.ps1` không kèm `-FaultConfigPath` sẽ tự tắt hoàn toàn `MINIVOTING_FAULT_CONFIG`.)*

### 6.2. Xuất metadata môi trường & commit cho mỗi lần chạy
```powershell
.\.venv\Scripts\python.exe scripts/collect-env-metadata.py `
  --run-id w5-e2-delay100 `
  --seed 42 `
  --deployment-mode single-host-local `
  --output .run/env-metadata.json
```

JSON sinh ra lưu đủ `git` (`commit_sha`, `short_sha`, `branch`, `dirty`), `environment` (`os`, `cpu_count`, `python_version`, `timezone`, `shells`), `packages` (`fastapi`, `uvicorn`, `httpx`, `pydantic`, `cryptography`, `pytest`, `ruff`), `cluster` (topology + timeout), `genesis` (`verified`, `genesis_hash`, `validator_count`, giới hạn block) và `fault_injection` (trạng thái bật/tắt + tham số đã chuẩn hóa), không bao giờ chứa private key hay đường dẫn máy cá nhân.

---

## 7. Giới hạn của mô hình chạy 4 node trên cùng một máy (và lộ trình Docker/LAN)

1. **Chung miền lỗi vật lý (Single-Host Failure Domain):** Dù 4 node tách biệt tiến trình, cổng TCP, khóa ký và tệp SQLite, cả 4 vẫn dùng chung CPU, RAM, ổ đĩa và nguồn điện của một laptop. Sự cố phần cứng, treo hệ điều hành hoặc đầy ổ đĩa sẽ ảnh hưởng đồng thời cả 4 validator.
2. **Độ trễ mạng loopback (`127.0.0.1`):** Gói tin HTTP qua loopback có độ trễ dưới 1 ms và không có mất gói vật lý; các phép đo trễ/partition ở E2–E4 được mô phỏng có kiểm soát thông qua `FaultInjector` có seed tất định thay cho đường truyền LAN/WAN thật.
3. **Tranh chấp I/O đĩa khi đo hiệu năng:** 4 tiến trình SQLite cùng bật `synchronous = FULL` (fsync sau mỗi transaction) trên cùng một SSD sẽ cạnh tranh băng thông I/O, do đó số liệu TPS/latency đo được phản ánh môi trường 4-process trên một máy chứ không đại diện trực tiếp cho 4 máy chủ độc lập.
4. **Giới hạn leader cố định (`node1`):** Bản lõi chưa cài đổi leader (`VIEW-CHANGE`); khi `node1` dừng hoặc chia phiếu 2–2, hệ thống dừng tiến triển an toàn theo thiết kế.
5. **Docker / LAN nhiều máy:** Theo phạm vi thống nhất ở `#19`, đóng gói Docker Compose hoặc triển khai LAN nhiều máy chỉ xem xét là bước mở rộng tùy chọn sau khi hoàn tất toàn bộ cổng nghiệm thu bản lõi (W5/W6), không làm chậm tiến độ bảo vệ.

---

## 8. Nhật ký kiểm chứng bản checkout sạch (W5)

- **Nền commit đối chiếu:** `454877f` (sau merge PR `#41` và PR `#44`).
- **Môi trường kiểm chứng cục bộ TV3:** Windows 11 (`AMD64`, 12 CPU, `SE Asia Standard Time` UTC+7), Python `3.12.3`, Windows PowerShell `5.1.26100.10248` (`fastapi 0.115.12`, `uvicorn 0.34.2`, `httpx 0.28.1`, `pydantic 2.14.4`, `cryptography 50.0.2`, `pytest 8.3.5`).
- **Môi trường kiểm chứng PowerShell 7 (`pwsh`):**
  - GitHub Actions CI `ubuntu-latest` (Python `3.13`, `pwsh` 7, `TZ=Asia/Ho_Chi_Minh`): `tests/test_process_scripts.py` đạt **8/8** trên `pwsh` 7 (không skip ca nào).
  - Kiểm chứng cụm 4 node trên Windows UTC+7 với `pwsh 7.6.9` và PowerShell 5.1 đã được TV4 xác nhận ở PR `#44` (`f534e47`).
- **Kết quả chạy sạch trong thư mục xuất độc lập (`git archive` → cài `.venv` → chạy nguyên văn lệnh README):**
  1. `start-all-nodes.ps1 -InitGenesis`: tạo mới `genesis_hash` + 4 khóa validator + 3 ví demo; 4/4 node lên `OK (200)`, `Ready = True`, `Height = 0`, `State = WAIT_PROPOSAL`, `Sync = SYNCED`, tạo đủ `.run/logs/node1..4.{stdout,stderr}.log`.
  2. `status-nodes.ps1`: xác minh 4/4 `ĐANG CHẠY`, `ONLINE (200)`.
  3. `wallet.py sign` + `wallet.py send` tới follower `node2` (`8002`): nhận `202`, forward sang `node1`, 4/4 node cùng chốt `Height = 1` với cùng `TipHash`, `Sync = SYNCED`.
  4. `collect-env-metadata.py --run-id w5-clean-checkout --seed 42`: xuất JSON sạch hợp lệ, `genesis.verified = true`, `fault_injection.enabled = false`, không lộ private key hay đường dẫn máy.
  5. `stop-all-nodes.ps1`: dừng **4/4 `[VERIFIED]`**, 0 bỏ qua, xóa sạch `.run/nodes.json`, bảo toàn nguyên vẹn 4 tệp `data/node*/ledger.sqlite` và 4 khóa `keys/node*.key`.
  6. Khởi động lại (`start-all-nodes.ps1` không `-InitGenesis`) → `status-nodes.ps1`: 4/4 node phục hồi `Height = 1`, `Ready = True`, cùng `TipHash` → dừng lần cuối **4/4 `[VERIFIED]`**.
- **Xác nhận trên máy thành viên khác (W5 `#19`):** TV1 (`@CaoDucDao`), TV2 (`@germnguyen`) và TV4 (`@DaoNgocDinh`) đều đã chạy kiểm chứng trực tiếp trên commit `12a697c`/`bbfda03` (11/11 `test_deployment_ops.py` + `test_process_scripts.py`, CI 2/2 xanh) trước khi hợp nhất PR `#45` (`5480079`).

---

## 9. Checklist đóng gói release (`v1.0-demo`) và kiểm chứng Checkout sạch W6 (`4fb4547`)

Chi tiết kịch bản demo phần TV3 (`4:00–6:30`), phương án dự phòng offline và bảng kết quả thực chạy từng bước xem tại [`docs/demo/w6-restart-sync-demo.md`](demo/w6-restart-sync-demo.md).

### 9.1. Cổng kiểm định vệ sinh release (`scripts/verify-release.py`)
Trước khi đóng gói hoặc gắn tag release, chạy:
```powershell
.\.venv\Scripts\python.exe scripts/verify-release.py --output .run/release-check.json
# Hoặc kiểm tra trên thư mục release đã giải nén (không có .git):
.\.venv\Scripts\python.exe scripts/verify-release.py --root <thu-muc-release> --scan-tree
```
Công cụ trả mã thoát `0` khi và chỉ khi đạt đủ 5 cổng:
1. `no_forbidden_release_artifacts`: không có `.key`, `.pem`, `.sqlite*`, `.db*`, `.env*`, `config/genesis.json`, `config/genesis.sha256`, `.run/`, `keys/`, `data/node*/`, `.venv/`, `node_modules/`.
2. `cluster_config_hygiene`: `config/nodes.json` hợp lệ (`leader_id = "node1"`, `quorum = 3`, 4 cổng loopback phân biệt `8001–8004`, `data_dir` & `key_path` tương đối an toàn).
3. `no_hardcoded_host_paths_or_private_keys`: không chứa đường dẫn máy tác giả hay khóa riêng trong tài liệu, cấu hình, script và metadata thực nghiệm.
4. `gitignore_protection`: `.gitignore` bảo vệ đủ khóa riêng, DB, `.env`, `.run/`, `.venv/`, `node_modules/`, `config/genesis.*`.
5. `required_release_deliverables`: đầy đủ tài liệu vận hành, demo, lockfile và bộ script chuẩn.

### 9.2. Tóm tắt kiểm chứng Checkout sạch W6 (trên nền `main@4fb4547`)
- **Kiểm định vệ sinh trên bản xuất sạch (`git archive 4fb4547` + TV3-W6):** `verify-release.py --scan-tree` đạt **PASS (5/5 cổng)**.
- **Luồng demo trực tiếp 4 node từ checkout sạch:** `start-all-nodes.ps1 -InitGenesis` (4/4 `ONLINE`, `Height = 0`) → `tx1` chốt `Height = 1` trên 4/4 node → `stop-all-nodes.ps1 -NodeId node4` dừng **1/1 `node4 [VERIFIED]`** (giữ nguyên `node1..node3`) → `tx2` chốt `Height = 2` trên 3/4 node (`signers = [node1,node2,node3]`) → `run-node.ps1 -NodeId node4` tự đồng bộ catch-up đạt **4/4 `Height = 2`, `SYNCED`, khớp `tip_hash`, `state_hash` và số dư `alice=935/n2`, `bob=1065/n0`** → dừng sạch **3/3 `[VERIFIED]`**.
- **Bộ kiểm thử tự động toàn repo:** `ruff` (`101 files`) đạt, `node scripts/verify-wire-v1.mjs` đạt, `pytest -q -rs` đạt **477 passed, 2 skipped (opt-in), 0 failed**, `frontend` `npm test` đạt **16/16 passed** (`npm run lint`/`build` kiểm đầy đủ trên CI).
- **Quy tắc gắn tag `v1.0-demo`:** chỉ gắn và đẩy tag sau khi toàn bộ 4 PR W6 (`#21`–`#24`) đã hợp nhất vào `main` và cả 4 thành viên hoàn tất 2 lần tổng duyệt.
