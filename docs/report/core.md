# Chương TV1 · Lõi blockchain

- **Tác giả:** TV1 (`@CaoDucDao`)
- **Review:** TV2 (`@germnguyen` — hash, validity, serialization); TV4 (`@DaoNgocDinh` — báo cáo & benchmark); TV3 (`@pvduc05` — persistence & recovery)
- **Trạng thái:** Hoàn thiện nghiệm thu **TV1-W6 ([Issue `#21`](https://github.com/DaoNgocDinh/BlockChain_MiniVoting/issues/21))**, đối chiếu mã nguồn đã hợp nhất trọn vẹn W1–W5 trên `main` (`4fb4547`: PR `#30`, `#36`, `#37`, `#39`, `#42` của TV1 cùng `#43`, `#45`, `#47` của toàn nhóm) và kịch bản demo thực chạy [w6-core-demo.md](../demo/w6-core-demo.md).

---

## 1. Mục tiêu và phạm vi của `src/core`

Module `src/core` chịu trách nhiệm toàn bộ phần **xác định (deterministic)** của sổ cái MiniVoting v1: định nghĩa cấu trúc dữ liệu, chuẩn hóa byte JSON, băm SHA-256, ký và xác minh chữ ký Ed25519, thực thi giao dịch tuần tự trên trạng thái tạm, kiểm tra hợp lệ block, quản lý mempool cục bộ và phát hiện dữ liệu sổ cái bị sửa đổi khi khởi động lại.

Nguyên tắc thiết kế cốt lõi:
- **Hàm thuần (pure functions):** Mọi hàm kiểm tra và thực thi trong `src/core` chỉ đọc tham số đầu vào và `LedgerSnapshot` bất biến; tuyệt đối không truy cập SQLite, không gọi mạng HTTP và không đọc đồng hồ hệ thống.
- **Tách biệt ranh giới trạng thái:** Tiếp nhận giao dịch vào mempool (`HTTP 202 accepted`) hoặc thực thi thử một block đề xuất **không bao giờ** thay đổi số dư/nonce chính thức. Số dư và nonce chỉ được cập nhật nguyên tử bởi tầng lưu trữ (`src/storage`) sau khi có `CommitCertificate` hợp lệ (3/4 chữ ký COMMIT khác danh tính).
- **Bảo mật khóa:** Không đưa private key, `.env` hay file genesis sinh cục bộ lên Git; mọi ví dụ trong báo cáo chỉ dùng public key và fixture công khai.

---

## 2. Thiết kế dữ liệu, chuẩn hóa và mật mã

Đặc tả đầy đủ nằm tại [mô hình wire v1](../wire-models.md) và [tài liệu data model](../data-model.md).

### 2.1. Kiểu dữ liệu cơ bản và đọc JSON nghiêm ngặt
- `Version = 1`, `View = 0`, `NodeId ∈ {node1, node2, node3, node4}`, `ChainId` khớp `[a-z0-9][a-z0-9_-]{0,63}`.
- `UInt` là số nguyên trong `[0, 2^53 - 1]` (`9007199254740991`), tránh tràn độ chính xác số nguyên trên JavaScript frontend; `PositiveUInt ≥ 1`. Từ chối tường minh `bool` (vì `bool` là lớp con của `int` trong Python), số thực (`float`), số mũ khoa học và `-0`.
- `Hash32`, `Address`, `PublicKey32` là đúng 64 ký tự hex thường `[0-9a-f]` (không có `0x`); `Signature64` là 128 ký tự hex thường (64 byte chữ ký Ed25519 `R || S`).
- Bộ đọc `parse_strict_json` kiểm tra UTF-8 nghiêm ngặt, từ chối BOM, `NaN`/`Infinity`, số thực, `-0` và từ chối **khóa JSON lặp ở mọi cấp lồng nhau** (kể cả sau khi giải mã escape như `"a"` và `"\u0061"`).

### 2.2. Genesis và Registry 4 Validator
- `Genesis` chốt tại `height = 0`, `prev_hash = "0" * 64`, `leader_id = "node1"`, `quorum = 3`, danh sách `validators` cố định đúng 4 mục theo thứ tự `node1..node4` với 4 public key Ed25519 khác nhau, `accounts` sắp tăng dần theo `address` với `nonce = 0`, tổng cung không vượt `2^53 - 1`, `max_block_bytes ≤ 262144` và `max_transactions_per_block ≤ 128`.
- `GenesisRecord` gồm `genesis` và `genesis_hash = sha256_hex(canonical_bytes(genesis))`. Khi khởi động, mỗi validator tự tính lại `genesis_hash`, so sánh với hash tin cậy cấp ngoài tệp (`trusted_hash`), đồng thời đối chiếu public key cục bộ với registry (`check_node_key_matches`).

### 2.3. Canonical Bytes, Băm SHA-256 và Phân tách Miền ký
- **Canonical bytes:** `canonical_bytes(value)` sắp xếp khóa object tăng dần theo thứ tự byte ASCII, giữ nguyên thứ tự phần tử mảng, không khoảng trắng thừa, xuất UTF-8/ASCII thuần. Mọi nút và ví đều dựng lại byte chuẩn từ dữ liệu đã validate trước khi băm hoặc ký, không dùng chuỗi HTTP thô.
- **Địa chỉ tài khoản:** `sender = sha256_hex(bytes.fromhex(sender_public_key))` — băm trực tiếp trên **32 byte raw** của public key (không băm trên 64 ký tự chuỗi hex).
- **Quy tắc băm:**
  - `tx_id = sha256_hex(canonical_bytes(TxFields))` (gồm 7 trường, không chứa `tx_id` và `signature`).
  - `tx_list_hash = sha256_hex(canonical_bytes(transactions))` (danh sách đầy đủ giao dịch theo thứ tự trong block).
  - `state_hash = sha256_hex(canonical_bytes(accounts))` (toàn bộ `AccountState` sau thực thi, tăng dần theo `address`, giữ cả tài khoản có `balance = 0`).
  - `block_hash = sha256_hex(canonical_bytes(header))` (`CommitCertificate` đứng ngoài `Block` để tránh phụ thuộc vòng).
- **Phân tách miền ký Ed25519 (RFC 8032):** Chuỗi byte cần ký có dạng:
  `ASCII("MINIVOTING-V1/" + domain) || 0x00 || canonical_bytes(fields)`
  - Domain `TX` ký trên 7 trường `TxFields` bằng khóa ví của người gửi.
  - Các domain `PROPOSE`, `PREPARE`, `COMMIT` ký trên đúng **7 trường `SignedContext`** (`protocol_version`, `chain_id`, `height`, `view`, `phase`, `block_hash`, `sender_id`) bằng khóa validator trong genesis; loại trừ `signature` và `block` đính kèm khỏi byte ký, còn `block` được xác minh thông qua chuỗi cam kết `tx_list_hash`, `state_hash`, `block_hash`.

### 2.4. Thực thi tuần tự trên State tạm và Luồng Giao dịch → Block

```mermaid
flowchart LR
    W["Ví CLI (scripts/wallet.py)"] -->|"1. Ký Ed25519 (domain TX)"| TX["Transaction JSON"]
    TX -->|"2. POST /transactions"| MP["Mempool (max 1024, 1 tx/sender)"]
    MP -->|"3. select_for_proposal"| EX["execute_block trên bản sao LedgerSnapshot"]
    EX -->|"4. Kiểm chữ ký, nonce, số dư, tổng cung"| BLK["Block (tx_list_hash, state_hash, block_hash)"]
    BLK -->|"5. Đồng thuận 3/4 COMMIT (TV2)"| ST["Atomic Commit vào SQLite (TV3)"]
```

Khi thực thi một block gồm `k` giao dịch:
1. Tạo bản sao cục bộ `state` từ `LedgerSnapshot` (snapshot gốc được bọc bất biến bằng `MappingProxyType`).
2. Với từng giao dịch theo đúng thứ tự trong block: xác minh chữ ký và `tx_id`, kiểm tra không trùng `tx_id`, kiểm `nonce == current_nonce + 1` và `amount ≤ balance`.
3. Trừ `amount` và tăng `nonce` của `sender`, sau đó mới cộng `amount` cho `recipient` (tự động khởi tạo `balance = 0, nonce = 0` nếu `recipient` xuất hiện lần đầu; trường hợp tự chuyển cho chính mình vẫn phải đủ số dư, tăng `nonce` và giữ nguyên số dư ròng).
4. Kiểm tra bất biến **bảo toàn tổng cung** (`supply_after == supply_before ≤ 2^53 - 1`), xuất `ExecutionResult` chứa `state_hash`, `accounts`, `changed_accounts` và `tx_ids`.

---

## 3. Cài đặt thực tế và ví dụ tái hiện

### 3.1. Bố cục mã nguồn `src/core`

| File | Vai trò chính | Trạng thái / PR |
|---|---|---|
| `src/core/primitives.py` | Kiểu v1, `ValidationError(code)`, `api_error_code()` (gồm `UNAUTHORIZED_VALIDATOR`, `PENDING_CONFLICT`, `MEMPOOL_FULL`) | `#30`, `#36`, `#37` |
| `src/core/canonical.py` | `parse_strict_json`, `canonical_bytes`, `sha256_hex`, `signing_bytes` | `#30` |
| `src/core/models.py` | Validate `AccountState`, `Transaction`, `BlockHeader`, `Block`, `signed_context` (chuẩn hóa `INVALID_SCHEMA`) | `#30`, `#36` |
| `src/core/genesis.py`, `keys.py`, `dev_genesis.py` | Validate/sinh genesis công khai, đối chiếu khóa node với registry | `#30` |
| `src/core/signing.py` | `sign_message`, `verify_signature`, `build_signed_transaction` | `#36` |
| `src/core/execution.py` | `ChainContext`, `LedgerSnapshot`, `ExecutionResult`, `verify_transaction`, `execute_block`, `validate_block`, `build_block` (kiểm `max_block_bytes`) | `#36`, `#37` |
| `src/core/wallet_cli.py`, `scripts/wallet.py` | Ví CLI (`keygen`, `address`, `sign`, `send`), giới hạn đọc HTTP 64 KiB, không lộ private key | `#36`, `#37` |
| `src/core/mempool.py` | `Mempool`, `AdmissionResult`, TTL 300s, chọn thứ tự xác định theo kích thước `Block` thật (`build_block`), đối chiếu sau commit | `#37` |
| `src/core/recovery.py` | `replay_chain`, `verify_snapshot_integrity`, chuẩn hóa mọi sai lệch snapshot về `CORRUPTED_LEDGER` | `#39` |
| `src/core/workload.py`, `scripts/generate-workload.py` | Sinh workload hợp lệ tái lập theo `seed` + `expected_state_hash`, mẫu `invalid_samples` và `classify_benchmark_outcome()` phân biệt `invalid_input` với `system_error` | `#42` |

### 3.2. Ví dụ tái hiện công khai (Fixture & Ví CLI)
- **Đối chiếu test vector công khai (`docs/fixtures/wire-v1.json`):** Genesis mẫu có `chain_id = "minivoting-wire-test-1"`, `genesis_hash = 73f1c186...c24d376`, giao dịch Alice (số dư 100) chuyển 20 coin với `nonce = 1` tạo `tx_id = 3fe169de...af529f3`, sau thực thi Alice còn `balance = 80, nonce = 1`, người nhận có `balance = 20, nonce = 0`, `state_hash = c3539664...462042a5`, `block_hash = 4aa84739...69eed930`. Bộ unit test đối chiếu khớp từng byte canonical và chữ ký Ed25519 của cả 4 domain.
- **Tạo ví và ký giao dịch cục bộ bằng Ví CLI (không lưu private key vào Git):**
  ```powershell
  .\.venv\Scripts\python.exe scripts/generate-genesis.py
  .\.venv\Scripts\python.exe scripts/wallet.py address --key-file keys/wallets/bob.key
  .\.venv\Scripts\python.exe scripts/wallet.py sign --key-file keys/wallets/alice.key --recipient <bob_address> --amount 20 --nonce 1 --output data/tx1.json
  .\.venv\Scripts\python.exe scripts/wallet.py send --tx-file data/tx1.json --node-url http://127.0.0.1:8001
  ```
  Lệnh `send` chỉ chấp nhận `https://` hoặc loopback (`127.0.0.1`/`localhost`) và in rõ `finality_note = "accepted_not_committed"` khi nhận HTTP `202` để tránh nhầm với trạng thái đã chốt.

### 3.3. Cơ chế chống Tamper, Replay, Double Spend và Local Corruption
- **Sửa dữ liệu (Tamper):** Thay đổi bất kỳ trường nào trong giao dịch làm lệch `tx_id` hoặc sai chữ ký Ed25519; sửa `tx_list` hoặc `header` làm lệch `tx_list_hash`, `state_hash` hoặc `block_hash`.
- **Phát lại (Replay):** `nonce` phải khớp chính xác `current_nonce + 1`; `chain_id` và `protocol_version` nằm trong byte ký nên giao dịch không thể phát lại trên chain khác hoặc sau khi đã commit.
- **Chi tiêu hai lần (Double Spend):** Trong mempool MVP, mỗi sender chỉ có tối đa 1 giao dịch chờ (`PENDING_CONFLICT`). Trong cùng 1 block có nhiều giao dịch của cùng sender, `execute_block` trừ số dư tuần tự sau từng giao dịch nên giao dịch thứ hai vượt số dư còn lại bị chặn (`INSUFFICIENT_FUNDS`).
- **Hỏng dữ liệu cục bộ (Local Corruption — T26):** Khi khởi động, `verify_snapshot_integrity` phát lại chuỗi từ genesis qua `replay_chain`, kiểm tra tính duy nhất của `tx_id` xuyên suốt các block và so khớp `committed_height`, `tip_hash`, `state_hash`. Mọi sai lệch (ví dụ: DB bị sửa trừ tiền nhưng không có block tương ứng, hoặc sửa block lịch sử) đều trả `CORRUPTED_LEDGER` để node dừng ký thay vì bỏ phiếu mù.

### 3.4. Hỗ trợ Benchmark và Phân biệt `invalid_input` với Lỗi Hệ Thống (W5)
- `generate_valid_workload(..., count, seed)` tạo chuỗi giao dịch Ed25519 hợp lệ tái lập theo `seed` với số dư/nonce kiểm chứng tuần tự, đồng thời tính trước `expected_accounts` và `expected_state_hash` để đối chiếu sau thực nghiệm qua `verify_accounts_match_expected()`.
- `generate_invalid_samples()` cung cấp 5 mẫu lỗi đầu vào có nhãn (`bad_signature`, `wrong_chain`, `nonce_gap`, `overspend`, `zero_amount`) và `classify_benchmark_outcome(http_status, error_code)` tách rõ 4 nhóm: `committed` (`200`), `accepted` (`202`), `invalid_input` (`400`/`409`/`413`/`415`/`422` mã lỗi nghiệp vụ) và `system_error` (`429`/`5xx`/timeout/lỗi mạng).
- Xuất file JSON workload công khai (không chứa private key):
  ```powershell
  .\.venv\Scripts\python.exe scripts/generate-workload.py --count 20 --seed 42 --output data/workload-seed42.json
  ```

---

## 4. Bằng chứng kiểm thử

Toàn bộ kịch bản phần lõi (`T01–T09`, `T14`, `T23`, `T26`, `Workload W5`) đã hợp nhất và chạy hồi quy đạt trên `main` (`4fb4547` / `103c061`): **182/182** test TV1 (gồm **171** test lõi `test_core_*` + **11** test ví CLI `test_wallet_cli.py`), **466 passed / 2 skipped** toàn repo (`52.16s`, 2 ca skip là opt-in `MINIVOTING_W3_TX_FILE` và `T28 --ui`), `ruff check` & `ruff format --check` (**99 files**) và `node scripts/verify-wire-v1.mjs` đều xanh. Bằng chứng chạy trực tiếp trên 4 node thật cho chuyển coin, chặn lỗi đầu vào và tamper `T26 → SAFETY_HALT` được ghi nhận chi tiết tại [w6-core-demo.md](../demo/w6-core-demo.md).

| Mã test | Nội dung kiểm chứng | Trạng thái & Nguồn bằng chứng |
|---|---|---|
| **T01** | Xáo thứ tự khóa đệ quy & khoảng trắng không đổi canonical bytes/hash | **Pass (PR `#30`):** `tests/unit/test_core_wire_fixture.py` |
| **T02** | Sửa chữ ký, sửa `amount`/`tx_id` hoặc ký nhầm khóa bị chặn (`INVALID_SIGNATURE`) | **Pass (PR `#36`):** `tests/unit/test_core_signing.py` |
| **T03** | Amount `0`, âm, `float`, `bool`, vượt `2^53 - 1` bị loại | **Pass (PR `#36`):** `tests/unit/test_core_primitives.py`, `test_core_execution.py` |
| **T04** | Giao dịch sai `chain_id` bị chặn (`WRONG_CHAIN`) | **Pass (PR `#36`):** `tests/unit/test_core_signing.py` |
| **T05** | Gửi lại giao dịch đã commit trả `already-known`/`committed`, không áp dụng lặp | **Pass (PR `#37`, `#38`):** `tests/unit/test_core_mempool.py`, `tests/integration/test_core_mempool_and_committed_state.py`, `tests/integration/test_four_node_e2e.py` |
| **T06** | Sai nonce, replay giao dịch đã commit, chi vượt số dư bị chặn | **Pass (PR `#36`):** `tests/unit/test_core_execution.py` |
| **T07** | Hai giao dịch cùng sender trong 1 block có tổng vượt số dư bị chặn ở giao dịch thứ 2 | **Pass (PR `#36`):** `tests/unit/test_core_execution.py` |
| **T08** | Block sai `prev_hash`, sai `height` hoặc sai `proposer_id` bị chặn | **Pass (PR `#36`, `#37`):** `tests/unit/test_core_execution.py` |
| **T09** | Block có `state_hash` sai khác kết quả tái thực thi bị chặn (`STATE_HASH_MISMATCH`) | **Pass (PR `#36`):** `tests/unit/test_core_execution.py` |
| **T14 (phần core)** | Chữ ký không tái sử dụng chéo domain `TX`/`PROPOSE`/`PREPARE`/`COMMIT`, `height`, `chain_id` | **Pass (PR `#36`):** `tests/unit/test_core_signing.py` |
| **T23** | Crash trước/giữa/sau giao dịch SQLite (gồm cả trigger rollback và tiến trình con dừng đột ngột bằng `os._exit` tại lệnh `UPDATE node_metadata`) | **Pass (PR `#39`):** `tests/fault/test_core_sqlite_crash_and_corruption.py`, `tests/fault/test_core_sqlite_process_crash.py` |
| **T26** | Phát hiện sửa trực tiếp `node_metadata.state_hash`, `accounts.balance`, `blocks.block_json` hoặc xóa block lịch sử (`CORRUPTED_LEDGER`) | **Pass (PR `#39`):** `tests/fault/test_core_recovery_and_tamper.py`, `tests/fault/test_core_sqlite_crash_and_corruption.py`, `tests/fault/test_core_sqlite_process_crash.py` |
| **Workload W5** | Sinh workload tái lập theo `seed`, khớp `expected_state_hash`, 5 mẫu invalid bị chặn đúng mã và phân biệt `invalid_input` vs `system_error` | **Pass (PR `#42` / `#17`):** `tests/unit/test_core_workload.py` |

Lệnh tái hiện bộ kiểm thử phần lõi và phục hồi:
```powershell
.\.venv\Scripts\python.exe -m pytest tests/unit/test_core_wire_fixture.py tests/unit/test_core_primitives.py tests/unit/test_core_genesis.py tests/unit/test_core_signing.py tests/unit/test_core_execution.py tests/unit/test_core_mempool.py tests/unit/test_wallet_cli.py tests/unit/test_core_workload.py tests/fault/test_core_recovery_and_tamper.py tests/fault/test_core_sqlite_crash_and_corruption.py tests/fault/test_core_sqlite_process_crash.py tests/integration/test_core_mempool_and_committed_state.py -q
node scripts/verify-wire-v1.mjs
```

---

## 5. Bảng đóng góp thực tế của TV1 (`@CaoDucDao`)

| Mốc | Issue / PR | Phạm vi đóng góp chính | Bằng chứng kiểm thử & tài liệu |
|---|---|---|---|
| **W1** | `#1` / PR `#30` | Mô hình dữ liệu v1, `parse_strict_json`, canonical bytes, SHA-256, sinh genesis & kiểm khóa validator | `docs/data-model.md`, `test_core_wire_fixture.py`, `test_core_primitives.py`, `test_core_genesis.py` (`T01`) |
| **W2** | `#5` / PR `#36` | Ký/xác minh Ed25519 tách miền, thực thi tuần tự `execute_block`/`validate_block`, ví CLI `scripts/wallet.py` | `test_core_signing.py`, `test_core_execution.py`, `test_wallet_cli.py` (`T02–T04`, `T06–T09`, `T14`) |
| **W3** | `#9` / PR `#37` | `Mempool` chống trùng, chọn thứ tự xác định theo kích thước `Block` thật, tích hợp committed state | `test_core_mempool.py`, `test_core_mempool_and_committed_state.py` (`T05`, `T11`) |
| **W4** | `#13` / PR `#39` | `replay_chain`, `verify_snapshot_integrity`, phát hiện local corruption (`CORRUPTED_LEDGER`) và crash SQLite | `test_core_recovery_and_tamper.py`, `test_core_sqlite_crash_and_corruption.py`, `test_core_sqlite_process_crash.py` (`T23`, `T26`) |
| **W5** | `#17` / PR `#42` | Bộ sinh workload tái lập `src/core/workload.py`, `scripts/generate-workload.py`, phân loại lỗi benchmark và chương báo cáo `docs/report/core.md` | `test_core_workload.py`, `docs/report/core.md` |
| **W6** | `#21` / PR `#49` | Nghiệm thu core trên `main` (`4fb4547`), rà không còn lỗi chặn release, kịch bản + bằng chứng demo 4 node thật & vấn đáp, chốt chương báo cáo + bảng đóng góp | `docs/demo/w6-core-demo.md`, `docs/report/core.md` (182/182 TV1, 466/466 repo) |
| **Review chéo** | PR `#27`, `#28`, `#29`, `#31`, `#33`, `#34`, `#35`, `#38`, `#41`, `#43`, `#45`, `#46`, `#47`, `#48` | Rà hợp đồng wire v1, tích hợp consensus/storage/network/workload và báo cáo các thành viên TV2, TV3, TV4 | Lịch sử review trên GitHub repository |

---

## 6. Giới hạn hiện tại

- Bản lõi không có phí giao dịch, không phát hành coin sau genesis, không hỗ trợ smart contract và không dùng Merkle proof (chỉ dùng `tx_list_hash` trên danh sách đầy đủ theo phạm vi môn học).
- Mempool MVP giới hạn tối đa **1 giao dịch pending mỗi tài khoản** (chưa mở rộng hàng đợi future nonce), trong khi `execute_block` vẫn hỗ trợ đầy đủ nhiều giao dịch liên tiếp của cùng sender trong một block.
- Thư viện chuẩn Python không có sẵn Ed25519 nên `src/core` sử dụng dependency trực tiếp `cryptography==50.0.2` (đã chốt trong `requirements-lock.txt`).
- Các số liệu đo TPS/latency thực nghiệm nhiều tiến trình thuộc chương đánh giá [evaluation.md](evaluation.md) do TV4 chủ trì; kết quả chạy demo chuyển coin và tamper trên 4 node tại commit nền release xem tại [w6-core-demo.md](../demo/w6-core-demo.md).
