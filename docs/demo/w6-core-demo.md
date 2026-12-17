# W6 · Kịch bản Demo Phần Lõi (Chuyển Coin, Chặn Lỗi & Chống Tamper)

- **Phụ trách:** TV1 (`@CaoDucDao`) · **Issue:** [`#21`](https://github.com/DaoNgocDinh/BlockChain_MiniVoting/issues/21) (`[TV1][W6]`)
- **Review:** TV2 (`@germnguyen`), TV4 (`@DaoNgocDinh`)
- **Nền kiểm chứng thực chạy:** `main` (`4fb4547` — đã tích hợp đủ W1–W5 của cả 4 thành viên: `#42`, `#43`, `#45`, `#47`)
- **Liên kết:** [Chương báo cáo TV1](../report/core.md) · [Kế hoạch mục 21–22](../ke-hoach.md) · [Hướng dẫn triển khai](../deployment.md)

Tài liệu này mô tả kịch bản demo phần **TV1** trong buổi trình bày 10 phút (mốc `0:00–1:00` kiến trúc 4 node/genesis/quorum 3 và mốc `3:00–4:00` chuyển coin hợp lệ, chặn sai chữ ký/replay/overspend và phát hiện tamper SQLite `T26`), kèm lệnh chạy lại từ checkout sạch và bằng chứng thực chạy.

---

## 1. Chuẩn bị trước khi demo

Chạy tại **thư mục gốc repository** trên Windows PowerShell 5.1 (hoặc `pwsh` 7), đảm bảo các cổng `127.0.0.1:8001–8004` đang trống và chưa có dữ liệu hỏng từ lần chạy trước:

```powershell
# 1. Cài môi trường (nếu là máy mới)
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-lock.txt

# 2. Sinh genesis công khai, 4 khóa validator và 3 ví demo (alice=1000, bob=1000, carol=0)
#    đồng thời khởi chạy 4 tiến trình Uvicorn độc lập trên 8001–8004
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/start-all-nodes.ps1 -InitGenesis
```

*(Nếu đã sinh `config/genesis.json` và `keys/` trước đó, bỏ cờ `-InitGenesis`.)*

---

## 2. Kịch bản chạy từng bước (Live Demo)

### Phần A · Kiến trúc 4 node, cùng `genesis_hash` và ngưỡng quorum 3 (`0:00–1:00`)

Kiểm tra 4 tiến trình độc lập có cùng `genesis_hash`, `quorum = 3`, `height = 0` và 4 tệp SQLite riêng tại `data/node{1..4}/ledger.sqlite`:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/status-nodes.ps1
foreach ($p in @(8001, 8002, 8003, 8004)) {
    $g = Invoke-RestMethod "http://127.0.0.1:$p/blocks/0"
    $s = Invoke-RestMethod "http://127.0.0.1:$p/status"
    Write-Output "port=$p node=$($s.node_id) quorum=$($g.genesis.quorum) height=$($s.committed_height) genesis=$($g.genesis_hash.Substring(0,16))..."
}
```

### Phần B · Chuyển coin hợp lệ & chứng minh Atomic Apply sau 3/4 `COMMIT`

Ký giao dịch chuyển `40` coin từ `alice` sang `bob` (`nonce = 1`) bằng khóa Ed25519 (miền `MINIVOTING-V1/TX`), gửi tới `node1` và đối chiếu trạng thái trên cả 4 node sau khi đồng thuận chốt block 1:

```powershell
$alice = (.\.venv\Scripts\python.exe scripts/wallet.py address --key-file keys/wallets/alice.key | ConvertFrom-Json).address
$bob   = (.\.venv\Scripts\python.exe scripts/wallet.py address --key-file keys/wallets/bob.key   | ConvertFrom-Json).address

.\.venv\Scripts\python.exe scripts/wallet.py sign --key-file keys/wallets/alice.key --recipient $bob --amount 40 --nonce 1 --output .run/demo-tx1.json
.\.venv\Scripts\python.exe scripts/wallet.py send --tx-file .run/demo-tx1.json --node-url http://127.0.0.1:8001
```

- **Điểm cần chỉ cho giảng viên:** phản hồi ngay lập tức là HTTP **`202`** kèm `"finality_note": "accepted_not_committed"` — giao dịch mới vào mempool, **chưa** thay đổi số dư.
- Sau ~2–3 giây, kiểm tra cả 4 node đều có cùng `tip_hash`, cùng `state_hash`, `CommitCertificate` gồm ≥ 3 chữ ký validator khác nhau và số dư đã cập nhật nguyên tử (`alice = 960, nonce = 1`; `bob = 1040, nonce = 0`):

```powershell
foreach ($p in @(8001, 8002, 8003, 8004)) {
    $s   = Invoke-RestMethod "http://127.0.0.1:$p/status"
    $a   = Invoke-RestMethod "http://127.0.0.1:$p/accounts/$alice"
    $b   = Invoke-RestMethod "http://127.0.0.1:$p/accounts/$bob"
    $blk = Invoke-RestMethod "http://127.0.0.1:$p/blocks/1"
    $sig = (($blk.certificate.signatures.PSObject.Properties.Name | Sort-Object) -join ",")
    Write-Output "port=$p height=$($s.committed_height) tip=$($s.tip_hash.Substring(0,16))... state=$($blk.proposal.block.header.state_hash.Substring(0,16))... alice=$($a.account.balance)/n$($a.account.nonce) bob=$($b.account.balance)/n$($b.account.nonce) signers=[$sig]"
}
```

### Phần C · Chặn giao dịch giả mạo, phát lại và chi vượt số dư (`3:00–4:00`)

```powershell
# 1. Phát lại đúng giao dịch đã chốt (T05) -> HTTP 200 already-known / committed, không trừ tiền lần 2
.\.venv\Scripts\python.exe scripts/wallet.py send --tx-file .run/demo-tx1.json --node-url http://127.0.0.1:8001

# 2. Sửa 1 ký tự hex trong chữ ký Ed25519 (T02) -> HTTP 422 INVALID_SIGNATURE
#    Lưu ý: dùng Python ghi UTF-8 không BOM (tránh Set-Content -Encoding UTF8 trên PowerShell 5.1 thêm BOM)
.\.venv\Scripts\python.exe scripts/wallet.py sign --key-file keys/wallets/alice.key --recipient $bob --amount 15 --nonce 2 --output .run/demo-tx-badsig.json
.\.venv\Scripts\python.exe -c "import json, pathlib; p = pathlib.Path('.run/demo-tx-badsig.json'); d = json.loads(p.read_text(encoding='utf-8')); d['signature'] = ('b' if d['signature'][0] == 'a' else 'a') + d['signature'][1:]; p.write_text(json.dumps(d), encoding='utf-8')"
.\.venv\Scripts\python.exe scripts/wallet.py send --tx-file .run/demo-tx-badsig.json --node-url http://127.0.0.1:8001

# 3. Tái dùng nonce cũ với số tiền khác (T06) -> HTTP 409 NONCE_CONFLICT
.\.venv\Scripts\python.exe scripts/wallet.py sign --key-file keys/wallets/alice.key --recipient $bob --amount 50 --nonce 1 --output .run/demo-tx-nonce.json
.\.venv\Scripts\python.exe scripts/wallet.py send --tx-file .run/demo-tx-nonce.json --node-url http://127.0.0.1:8001

# 4. Chi vượt số dư hiện có 960 (T06) -> HTTP 409 INSUFFICIENT_FUNDS
.\.venv\Scripts\python.exe scripts/wallet.py sign --key-file keys/wallets/alice.key --recipient $bob --amount 5000 --nonce 2 --output .run/demo-tx-overspend.json
.\.venv\Scripts\python.exe scripts/wallet.py send --tx-file .run/demo-tx-overspend.json --node-url http://127.0.0.1:8001
```

Kiểm tra lại `/accounts/$alice` và `/status`: `height` vẫn là `1`, `alice = 960 (nonce = 1)`, `bob = 1040 (nonce = 0)`.

> **Lưu ý khi chạy trực tiếp:** 3 lệnh `wallet.py send` cho các ca lỗi (`INVALID_SIGNATURE`, `NONCE_CONFLICT`, `INSUFFICIENT_FUNDS`) trả `$LASTEXITCODE = 1` (hành vi kỳ vọng của CLI khi node từ chối giao dịch) dù vẫn in đầy đủ JSON phản hồi ra màn hình.

### Phần D · Demo sửa trực tiếp SQLite (`T26 → SAFETY_HALT`) *(chạy ở cuối buổi)*

> **Cảnh báo:** Luôn chạy phần sửa DB ở **cuối buổi demo** (hoặc trên thư mục thử nghiệm riêng) và không xóa riêng bảng `height_locks`/`own_votes` để cứu chuỗi cũ.

```powershell
# 1. Dừng an toàn 4 node
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/stop-all-nodes.ps1

# 2. Cố tình sửa trực tiếp số dư của alice trong SQLite của node4 mà không có block/certificate hợp lệ
.\.venv\Scripts\python.exe -c "import sqlite3, sys; c = sqlite3.connect('data/node4/ledger.sqlite'); c.execute('UPDATE accounts SET balance = 999999 WHERE address = ?', (sys.argv[1],)); c.commit(); c.close()" $alice

# 3. Khởi động lại cụm: node1..node3 lên Height = 1 bình thường; node4 phát hiện CORRUPTED_LEDGER -> SAFETY_HALT
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/start-all-nodes.ps1

# 4. Xác nhận node4 từ chối bỏ phiếu & từ chối phục vụ dữ liệu đã sửa (503 NODE_HALTED), giữ /metrics = 200
.\.venv\Scripts\python.exe -c "import httpx, sys; a = sys.argv[1]; print('health:', httpx.get('http://127.0.0.1:8004/health').json()); print('status:', httpx.get('http://127.0.0.1:8004/status').status_code); print('account:', httpx.get(f'http://127.0.0.1:8004/accounts/{a}').status_code); print('metrics:', httpx.get('http://127.0.0.1:8004/metrics').status_code)" $alice

# 5. Dừng sạch cụm sau buổi demo
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/stop-all-nodes.ps1
```

> **Lưu ý hành vi kỳ vọng ở bước 3:** Do `node4` đã vào `SAFETY_HALT` (`consensus_ready = false`), `scripts/start-all-nodes.ps1` sẽ chờ hết `20s`, in `WARNING` cho `node4` và thoát với `exit code 1` dù cả 4 tiến trình (gồm `node4` trả `/health = 200`) vẫn đang chạy bình thường; đây là tín hiệu dự kiến trước khi chạy bước 4.

---

## 3. Bằng chứng thực chạy trên `main` (`4fb4547`)

Thực hiện trực tiếp trên Windows 11 (Python `3.14.8`, Windows PowerShell 5.1) ngày 17/12/2026 trên 4 tiến trình thật `127.0.0.1:8001–8004`:

| Bước kiểm chứng | Kết quả quan sát thật | Đánh giá |
|---|---|---|
| Khởi chạy 4 node (`start-all-nodes.ps1`) | 4/4 `OK (200)`, `Ready = True`, `Height = 0`, `WAIT_PROPOSAL`, `SYNCED`, cùng `genesis_hash` (`7c5b9dab5cd3852b...`), `quorum = 3` | **Đạt** |
| Ký & gửi `tx1` (`alice → bob`, `40`, `nonce = 1`) | `wallet.py send` trả HTTP `202` (`"finality_note": "accepted_not_committed"`); sau 3/4 `COMMIT`, cả 4 node đạt `height = 1`, cùng `tip_hash` (`3f205f58833b359c...`), cùng `state_hash` (`bddc820e22b29da2...`), `alice = 960/n1`, `bob = 1040/n0`, chứng chỉ có 3 chữ ký validator khác nhau | **Đạt** |
| Phát lại đúng `tx1` (`T05`) | HTTP `200`, `"admission": "already-known"`, `"status": "committed"`, số dư giữ nguyên `960 / 1040` | **Đạt** |
| Sửa 1 ký tự chữ ký (`T02`) | HTTP `422`, `detail.code = "INVALID_SIGNATURE"` (`bad signature for tx ...`) | **Đạt** |
| Tái dùng `nonce = 1` (`amount = 50`, `T06`) | HTTP `409`, `detail.code = "NONCE_CONFLICT"` (`tx 0: expected nonce 2, got 1`) | **Đạt** |
| Chi vượt số dư (`amount = 5000 > 960`, `T06`) | HTTP `409`, `detail.code = "INSUFFICIENT_FUNDS"` (`tx 0: balance 960 < amount 5000`) | **Đạt** |
| Sửa trực tiếp `data/node4/ledger.sqlite` (`balance = 999999`, `T26`) | Sau restart: `node1..node3` giữ `Height = 1`, `Ready = True`; `node4` tự vào `SAFETY_HALT` (`/health` trả `consensus_ready = false`, `/status` và `/accounts/{alice}` trả HTTP `503 NODE_HALTED`, `/metrics` giữ `200`) | **Đạt** |
| Dừng cụm (`stop-all-nodes.ps1`) | Dừng **4/4 `[VERIFIED]`**, 0 bỏ qua an toàn | **Đạt** |
| Bộ kiểm thử tự động trên `4fb4547` / `103c061` | Bộ test TV1 (12 file): **182 passed** (**171** core + **11** ví CLI); toàn bộ repo: **466 passed, 2 skipped** (52.16s); `ruff check` & `ruff format --check` (**99 files**): pass; `node scripts/verify-wire-v1.mjs`: pass | **Đạt** |

---

## 4. Điểm nhấn vấn đáp phần Lõi (Mục 22 Kế hoạch)

| Chủ đề | Ý chính cần trình bày ngắn gọn |
|---|---|
| **Canonical bytes & SHA-256** | Mọi node/ví dựng lại JSON chuẩn (`sort_keys=True`, không khoảng trắng, không float/bool/BOM/khóa lặp) trước khi băm nên thứ tự khóa khác nhau vẫn sinh cùng `tx_id`, `tx_list_hash`, `state_hash`, `block_hash`. |
| **Chữ ký Ed25519 tách miền** | Byte ký luôn gắn tiền tố `MINIVOTING-V1/<DOMAIN>\x00` (`TX`, `PROPOSE`, `PREPARE`, `COMMIT`) + `chain_id` + `protocol_version`. Chữ ký chứng minh đúng chủ khóa ký thông điệp đó, còn tính hợp lệ nghiệp vụ (số dư, nonce, quorum) do từng validator tự kiểm. |
| **Nonce, số dư & Atomic Apply** | `nonce` tăng liên tục (`current_nonce + 1`) chặn replay; `execute_block` chạy trên bản sao bất biến `LedgerSnapshot` nên `202 accepted` chưa đổi số dư; chỉ sau khi xác minh đủ 3/4 chữ ký `COMMIT`, tầng SQLite mới ghi nguyên tử cả `block`, `certificate`, `accounts` và `committed_transactions` trong 1 transaction. |
| **Chống sửa chuỗi cục bộ (T26)** | Băm lại chuỗi cục bộ không đủ qua mặt honest node vì lúc khởi động `verify_snapshot_integrity()` phát lại từ `genesis` tin cậy, đối chiếu `state_hash` và `CommitCertificate` 3/4 chữ ký; bất kỳ sai lệch nào đều đẩy node vào `SAFETY_HALT` (`503 NODE_HALTED`) để không bỏ phiếu mù. |
