# Demo W6 (TV3) · Dừng Follower, Khởi động lại, Đồng bộ Catch-up & Checklist Release

- **Phụ trách:** TV3 (`@pvduc05`) · **Issue:** [`#23`](https://github.com/DaoNgocDinh/BlockChain_MiniVoting/issues/23) (`[TV3][W6]`)
- **Review:** TV1 (`@CaoDucDao`), TV2 (`@germnguyen`), TV4 (`@DaoNgocDinh`)
- **Nền kiểm chứng tích hợp:** `main` (`4fb4547` — đã hợp nhất đủ W1–W5: `#42`, `#43`, `#45`, `#46`, `#47`)
- **Liên kết:** [Hướng dẫn triển khai & vận hành](../deployment.md) · [Chương báo cáo TV3](../report/deployment.md) · [Kế hoạch mục 21–23](../ke-hoach.md) · [Kịch bản 10 phút nhóm](w6-demo-script.md)

Tài liệu này chốt phần trình diễn trực tiếp của **TV3** trong kịch bản 10 phút toàn nhóm (mốc **`4:00–5:30`** dừng riêng follower `node4` nhưng cụm 3/4 vẫn chốt, và mốc **`5:30–6:30`** bật lại `node4` để tự đồng bộ catch-up có xác minh `CommitCertificate`), kèm **phương án backup demo**, **bằng chứng thực chạy từ checkout sạch** và **checklist phát hành tag `v1.0-demo`**.

---

## 1. Điều kiện trước khi chạy phần demo TV3 (`4:00`)

Cụm 4 node đã được khởi chạy bằng `scripts/start-all-nodes.ps1 -InitGenesis` (đã chốt `Height = 1` từ giao dịch `tx1` chuyển `40` coin `alice → bob` ở phần TV1/TV2), biến `$alice` và `$bob` đã có sẵn trong PowerShell:

```powershell
$alice = (.\.venv\Scripts\python.exe scripts/wallet.py address --key-file keys/wallets/alice.key | ConvertFrom-Json).address
$bob   = (.\.venv\Scripts\python.exe scripts/wallet.py address --key-file keys/wallets/bob.key   | ConvertFrom-Json).address
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/status-nodes.ps1
```

---

## 2. Kịch bản Demo Trực tiếp phần TV3 (`4:00–6:30`)

### Phần A · Dừng riêng 1 follower (`node4`), 3 validator còn lại vẫn chốt (`4:00–5:30`)

1. **Dừng an toàn riêng tiến trình `node4`** (dùng chính bộ xác minh 6 điều kiện PID/UTC/workspace trong `scripts/node-process-lib.ps1`, tuyệt đối không chạm `node1..node3` hay xóa `data/node4/ledger.sqlite`):
   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File scripts/stop-all-nodes.ps1 -NodeId node4
   powershell -NoProfile -ExecutionPolicy Bypass -File scripts/status-nodes.ps1
   ```
   - **Quan sát mong đợi:** `stop-all-nodes.ps1` báo dừng `node4 [VERIFIED]` và giữ nguyên 3 entry `node1..node3` trong `.run/nodes.json`; trên `status-nodes.ps1` (và Dashboard) `node4` báo `OFFLINE`.

2. **Ký & gửi `tx2` (`alice → bob`, `25` coin, `nonce = 2`) trong lúc `node4` đang tắt:**
   ```powershell
   .\.venv\Scripts\python.exe scripts/wallet.py sign --key-file keys/wallets/alice.key --recipient $bob --amount 25 --nonce 2 --output .run/demo-tx2.json
   .\.venv\Scripts\python.exe scripts/wallet.py send --tx-file .run/demo-tx2.json --node-url http://127.0.0.1:8002
   ```
   *(Gửi thẳng tới follower `node2:8002` để cho thấy follower tự chuyển tiếp sang leader `node1:8001`.)*

3. **Xác nhận 3 node còn lại (`node1..node3`) đạt đủ quorum `3/4` và chốt `Height = 2`:**
   ```powershell
   foreach ($p in @(8001, 8002, 8003)) {
       $s   = Invoke-RestMethod "http://127.0.0.1:$p/status"
       $blk = Invoke-RestMethod "http://127.0.0.1:$p/blocks/2"
       $sig = (($blk.certificate.signatures.PSObject.Properties.Name | Sort-Object) -join ",")
       Write-Output "port=$p node=$($s.node_id) height=$($s.committed_height) tip=$($s.tip_hash.Substring(0,16))... signers=[$sig]"
   }
   ```
   - **Điểm cần chỉ cho hội đồng:** `node4` đang tắt hoàn toàn, nhưng `node1`, `node2`, `node3` vẫn đủ 3 chữ ký `COMMIT` (`signers=[node1,node2,node3]`) nên cụm tiếp tục chốt `Height = 2` (`alice = 935/n2`, `bob = 1065/n0`).

### Phần B · Khởi động lại `node4` & đồng bộ catch-up có xác minh chứng cứ (`5:30–6:30`)

1. **Mở cửa sổ PowerShell phụ** tại thư mục gốc repo và bật lại riêng `node4` (giữ nguyên toàn bộ `data/node4/ledger.sqlite` ở `Height = 1` và `keys/node4.key`):
   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File scripts/run-node.ps1 -NodeId node4
   ```
   - Trên cửa sổ phụ có thể chỉ trực tiếp log `BlockSyncManager` phát hiện khoảng trống chiều cao (`Height 1 → 2`) và thông điệp `Synced committed block node=node4 height=2`.

2. **Quay lại cửa sổ chính đối chiếu cả 4 node sau ~1–2 giây:**
   ```powershell
   foreach ($p in @(8001, 8002, 8003, 8004)) {
       $s   = Invoke-RestMethod "http://127.0.0.1:$p/status"
       $a   = Invoke-RestMethod "http://127.0.0.1:$p/accounts/$alice"
       $b   = Invoke-RestMethod "http://127.0.0.1:$p/accounts/$bob"
       $blk = Invoke-RestMethod "http://127.0.0.1:$p/blocks/2"
       Write-Output "port=$p node=$($s.node_id) height=$($s.committed_height) sync=$($s.sync_state) tip=$($s.tip_hash.Substring(0,16))... state=$($blk.proposal.block.header.state_hash.Substring(0,16))... alice=$($a.account.balance)/n$($a.account.nonce) bob=$($b.account.balance)/n$($b.account.nonce)"
   }
   ```
   - **Điểm cần chỉ cho hội đồng:**
     - `node4` tự chạy `verify_startup_integrity()` trên DB cũ (`Height = 1`), sau đó kéo tuần tự `GET /peer/finalized/2`, tự kiểm tra chữ ký leader `PROPOSE`, xác minh `CommitCertificate` (≥ 3 chữ ký hợp lệ trong genesis) và replay `execute_block()` trước khi ghi nguyên tử vào SQLite.
     - Cả 4/4 node khớp tuyệt đối `height = 2`, `sync_state = SYNCED`, cùng `tip_hash`, cùng `state_hash` và cùng số dư `alice = 935/n2`, `bob = 1065/n0`.
   - **Lưu ý vận hành sau buổi demo:** Nhấn `Ctrl+C` ở cửa sổ phụ đang chạy `run-node.ps1 -NodeId node4` (do chạy foreground nên không ghi đè `.run/nodes.json`), sau đó chạy `powershell -NoProfile -ExecutionPolicy Bypass -File scripts/stop-all-nodes.ps1` để dừng an toàn 3 node còn lại (`3/3 [VERIFIED]`).

---

## 3. Phương án Backup Demo (khi gặp sự cố máy chiếu, cổng TCP hoặc thời gian)

Nếu không thể thao tác trực tiếp trên cụm live 4 cửa sổ, TV3 có sẵn **3 lớp dự phòng hoàn toàn offline**:

1. **Chạy trực tiếp bộ kiểm thử chịu lỗi & đồng bộ thật (`T18`, `T24`, `T25`, `T26`):**
   ```powershell
   .\.venv\Scripts\python.exe -m pytest tests/fault/test_tv3_w4_sync_and_faults.py -k "t18 or t24 or t25 or t26" -v
   ```
2. **Chạy kiểm thử cô lập 4 tiến trình thật + restart giữ trạng thái (tự cấp cổng ephemeral, không đụng `8001–8004`):**
   ```powershell
   .\.venv\Scripts\python.exe -m pytest tests/test_deployment_ops.py -v
   ```
3. **Dẫn chứng số liệu & biểu đồ thực nghiệm W5 đã kiểm toán sẵn trong repo:**
   - Kịch bản `offline` (tắt `node4` trong 27 lượt chạy thật): 3/4 vẫn chốt `360/360` giao dịch ở **9.25 TPS**, `node4` khởi động lại bắt kịp sau trung vị **2.28 s**, `0 fork / 0 state divergence` ([experiments/runs/w5-main/report/quorum.svg](../../experiments/runs/w5-main/report/quorum.svg), [docs/report/evaluation.md](../report/evaluation.md)).
   - Kịch bản `split31` (cô lập `node4` bằng partition 3–1): nhóm 3 chốt **9.42 TPS**, `node4` đồng bộ bù sau **4.21 s** với 0 sai lệch trạng thái.

---

## 4. Bằng chứng thực chạy từ Checkout sạch trên `main` (`4fb4547`)

Thực hiện trực tiếp ngày 17/12/2026 trên Windows 11 (Python `3.12.3`, Windows PowerShell `5.1.26100.10248`, múi giờ UTC+7) trong thư mục xuất độc lập hoàn toàn (`git archive 4fb4547` + lớp bàn giao TV3-W6):

| Hạng mục kiểm chứng | Lệnh chạy thật | Kết quả quan sát | Đánh giá |
|---|---|---|---|
| Kiểm định vệ sinh release (`verify-release.py`) | `.\.venv\Scripts\python.exe scripts/verify-release.py --scan-tree` trên bản export sạch | **PASS (5/5 cổng)**: `no_forbidden_release_artifacts`, `cluster_config_hygiene`, `no_hardcoded_host_paths_or_private_keys`, `gitignore_protection`, `required_release_deliverables` | **Đạt** |
| Khởi chạy 4 node từ checkout sạch | `start-all-nodes.ps1 -InitGenesis` + `status-nodes.ps1` | Sinh `genesis_hash = 79f715742205...`; **4/4 `ĐANG CHẠY`, `ONLINE (200)`, `Ready = True`, `Height = 0`, `WAIT_PROPOSAL`, `SYNCED`** | **Đạt** |
| Chốt `Height = 1` (`tx1: 40 coin`, `nonce = 1`) | `wallet.py sign` + `wallet.py send` tới `node2` (`8002`) | Trả HTTP `202` (`accepted_not_committed`); sau đồng thuận **4/4 node đạt `Height = 1`**, cùng `tip_hash = b79a39f8612c...` | **Đạt** |
| Dừng chọn lọc `node4` (`-NodeId node4`) | `stop-all-nodes.ps1 -NodeId node4` + `status-nodes.ps1` | Dừng **1/1 `node4 [VERIFIED]`**, giữ nguyên `3` entry `node1..node3` trong `.run/nodes.json`; `node4` báo `OFFLINE`, cổng `8004` không kết nối | **Đạt** |
| 3/4 chốt `Height = 2` (`tx2: 25 coin`, `nonce = 2`) khi `node4` tắt | `wallet.py sign` + `wallet.py send` tới `node2` (`8002`) | `node1..node3` đạt **`Height = 2`**, `tip_hash = 77ff95525b2822cb...`, `CommitCertificate` có đúng `signers = [node1,node2,node3]` | **Đạt** |
| Bật lại `node4` & tự đồng bộ catch-up `Height = 2` | `run-node.ps1 -NodeId node4` + đối chiếu 4/4 `/status`, `/blocks/2`, `/accounts/*` | `node4` tự sync từ `Height 1 → 2`; **4/4 node `SYNCED`**, khớp tuyệt đối `tip_hash = 77ff95525b2822cb...`, `state_hash = 098d3be45418e85c...`, `alice = 935/n2`, `bob = 1065/n0` | **Đạt** |
| Thu thập metadata môi trường | `collect-env-metadata.py --run-id w6-clean-demo --seed 42` | `genesis.verified = true`, `fault_injection.enabled = false`, `validator_count = 4`, 0 khóa riêng / 0 đường dẫn máy | **Đạt** |
| Dừng sạch cụm sau demo | Dừng `node4` foreground + `stop-all-nodes.ps1` | Dừng **3/3 `[VERIFIED]`**, `0` bỏ qua, xóa sạch `.run/nodes.json`, bảo toàn nguyên vẹn `data/node1..4/` và `keys/` | **Đạt** |
| Toàn bộ kiểm thử tự động & wire check | `ruff` (101 files), `verify-wire-v1.mjs`, `pytest -q -rs`, `frontend` `npm test` | `ruff check`/`format`: pass; `verify-wire-v1.mjs`: pass; **`477 passed, 2 skipped (opt-in), 0 failed`**; Frontend unit tests: **`16/16 passed`** *(lint/build kiểm đầy đủ trên CI)* | **Đạt** |

---

## 5. Checklist phát hành (`v1.0-demo`) và Nhật ký tổng duyệt phần TV3

### 5.1. Checklist đóng gói & gắn tag release (chỉ gắn tag sau khi cả 4 PR W6 đã merge vào `main`)

- [x] `scripts/verify-release.py` đạt **5/5 cổng** (`PASS`, exit `0`): không có `.key`/`.pem`/`.sqlite`/`.db`/`.env`/`config/genesis.json`/`.run/`/`data/` trong cây phát hành; `config/nodes.json` hợp lệ; `.gitignore` bảo vệ đủ; không lộ đường dẫn tuyệt đối máy tác giả.
- [x] Checkout sạch chạy đầy đủ cài `.venv` từ `requirements-lock.txt`, `start-all-nodes.ps1 -InitGenesis`, gửi giao dịch, dừng chọn lọc `node4`, catch-up đồng bộ, `stop-all-nodes.ps1`, `pytest`, `ruff`, `verify-wire-v1.mjs` và `frontend` (`npm ci`, `lint`, `test`, `build`).
- [x] Quy trình dừng an toàn hỗ trợ cả dừng toàn cụm lẫn dừng chọn lọc `-NodeId` với 6 điều kiện xác minh trên PowerShell 5.1 và PowerShell 7 (`pwsh`).
- [x] Tài liệu hướng dẫn, backup demo và bằng chứng commit SHA đã đầy đủ trong `README.md`, `docs/deployment.md`, `docs/demo/w6-restart-sync-demo.md`.
- [ ] Hợp nhất đầy đủ 4 PR W6 (`#21`, `#22`, `#23`, `#24`) vào `main` và hoàn tất **2 lần tổng duyệt toàn nhóm**.
- [ ] Gắn tag release trên commit `main` cuối sau cổng nghiệm thu toàn nhóm:
  ```powershell
  git switch main
  git pull --ff-only origin main
  .\.venv\Scripts\python.exe scripts/verify-release.py --output .run/release-check.json
  git tag -a v1.0-demo -m "Release v1.0-demo: BlockChain MiniVoting core 6-week milestone"
  git push origin v1.0-demo
  ```

### 5.2. Nhật ký 2 lần tổng duyệt (phần TV3)

| Lần tổng duyệt | Ngày / Giờ | Commit / Tag | Kết quả phần TV3 (`4:00–6:30`) | Ghi chú khắc phục | Trạng thái |
|---|---|---|---|---|---|
| Tổng duyệt 1 | *(chờ họp cả 4 thành viên)* | — | — | — | `Not run` |
| Tổng duyệt 2 | *(chờ họp cả 4 thành viên)* | — | — | — | `Not run` |

---

## 6. Trọng tâm vấn đáp phần TV3 (Mục 22 Kế hoạch)

| Câu hỏi bảo vệ | Ý chính trả lời chính xác theo mã nguồn TV3 |
|---|---|
| **Đồng bộ chọn chuỗi nào? Có theo chuỗi dài nhất không?** | **Không** chọn chuỗi dài nhất mù quáng (`T25`). `BlockSyncManager` kéo tuần tự từng height từ `committed_height + 1` (`GET /peer/finalized/{height}`), xác minh chữ ký leader `PROPOSE`, xác minh `CommitCertificate` (≥ 3 chữ ký validator hợp lệ trong genesis) và gọi `execute_block()` đối chiếu `state_hash` trước khi ghi nguyên tử. Chuỗi dài hơn nhưng thiếu/sai certificate bị bác bỏ ngay và đánh dấu `rejected_peers`. |
| **Tại sao restart phải giữ nguyên SQLite (`height_locks`, `own_votes`) và kiểm tra toàn vẹn lúc khởi động?** | Giữ `height_locks` và `own_votes` bảo đảm invariant *persist-before-send* (node trung thực không ký hai `block_hash` khác nhau sau restart — `T22`, `T29`). Lúc khởi động, `verify_startup_integrity()` kiểm replay toàn bộ chuỗi từ genesis, `state_hash`, `CommitCertificate` và `committed_transactions`; nếu phát hiện sửa trực tiếp DB cục bộ (`T26`), node vào `SAFETY_HALT` (`503 NODE_HALTED`), giữ nguyên DB để điều tra và không bỏ phiếu mù. |
| **Làm sao đảm bảo commit không bị nửa vời nếu tiến trình crash giữa chừng?** | Mọi bản ghi khi chốt block (`blocks`, `certificates`, `committed_transactions`, `accounts`, `node_metadata` và dọn `height_locks`/`pending_proposals` của height vừa chốt) được gói trong **một transaction SQLite `BEGIN IMMEDIATE` duy nhất** với `journal_mode=WAL` và `synchronous=FULL` (`T23`). Không bao giờ giữ khóa DB hay `RLock` trong lúc chờ HTTP. |
| **Chạy 4 node trên 1 laptop có được xem là phân tán thật không?** | 4 validator độc lập ở tầng tiến trình OS, cổng TCP (`8001–8004`), khóa Ed25519 và tệp SQLite (`data/node1..4/`), giao tiếp qua HTTP thật; nhưng vẫn dùng chung miền lỗi vật lý (CPU, RAM, SSD, nguồn điện) và loopback của một máy — nhóm đã công bố rõ giới hạn này trong [docs/deployment.md](../deployment.md#7-giới-hạn-của-mô-hình-chạy-4-node-trên-cùng-một-máy-và-lộ-trình-dockerlan) và báo cáo. |
