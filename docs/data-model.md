# Data model, thực thi và ví CLI · TV1 (W1–W2)

Tài liệu triển khai cho issue #1 và #5. Đặc tả gốc là [mô hình wire v1](wire-models.md);
khi có khác biệt, `wire-models.md` là nguồn chuẩn và tài liệu này phải cập nhật theo.

## 1. Bố cục `src/core`

| File | Nội dung |
|---|---|
| `primitives.py` | Kiểu `Version`, `ChainId`, `NodeId`, `UInt` (0…2^53−1, từ chối bool/float), `Hash32`/`Address`/`PublicKey32`, `Signature64`, `View`; `ValidationError(code)` |
| `canonical.py` | `parse_strict_json` (từ chối BOM, UTF-8 sai, khóa lặp kể cả sau escape, phân số/số mũ, `-0`, `NaN`/`Infinity`); `canonical_bytes`; `sha256_hex`; `signing_bytes(domain, fields)` |
| `models.py` | `AccountState`, `Transaction`, `BlockHeader`, `Block`, phép chiếu `TxFields` và `SignedContext`; `compute_tx_id`, `compute_tx_list_hash`, `compute_state_hash`, `compute_block_hash` |
| `genesis.py` | `validate_genesis`, `build_genesis`, `validate_genesis_record(trusted_hash)`, `load_genesis_record`, tra khóa registry và `check_node_key_matches` |
| `keys.py`, `dev_genesis.py` | Sinh khóa Ed25519 raw 32 byte (hex) và genesis phát triển từ `config/nodes.json` |
| `signing.py` | `sign_message`, `verify_signature` (Ed25519), `transaction_signing_bytes`, `context_signing_bytes`, `build_signed_transaction` |
| `execution.py` | `ChainContext`, `LedgerSnapshot`, `ExecutionResult`, `verify_transaction`, `execute_block`, `validate_block`, `build_block` (thực thi tuần tự thuần trên bản sao snapshot) |
| `wallet_cli.py` | Ví CLI demo (`keygen`, `address`, `sign`, `send`) dùng chung quy tắc serialize/ký với core; không in lộ private key |
| `mempool.py` | `Mempool`, `AdmissionResult`: tối đa 1 tx pending/sender, trần 1.024 tx, TTL 300s, chọn thứ tự xác định cho proposer và đối chiếu sau commit |
| `recovery.py` | `replay_chain`, `verify_snapshot_integrity`, `ReplayReport`: phát lại chuỗi từ genesis, phát hiện dữ liệu cục bộ bị sửa (`CORRUPTED_LEDGER` / T26) |

Các hàm kiểm tra và thực thi hoàn toàn thuần (chỉ đọc snapshot, không truy cập DB/mạng/đồng hồ, không sửa state bền vững trước khi COMMIT).

## 2. Quy tắc chính

- **Canonical bytes:** khóa object sắp tăng theo byte ASCII, giữ thứ tự array, không
  khoảng trắng, ASCII thuần; `null` và số thực không có dạng chuẩn.
- **Hash:** `tx_id = sha256(canonical(TxFields))`; `tx_list_hash` trên danh sách giao
  dịch đầy đủ; `state_hash` trên toàn bộ `AccountState` tăng dần theo `address`;
  `block_hash = sha256(canonical(header))`; `genesis_hash = sha256(canonical(genesis))`.
- **Địa chỉ:** `sha256` trên 32 byte raw của public key, không phải trên chuỗi hex.
- **Miền ký:** `ASCII("MINIVOTING-V1/" + domain) || 0x00 || canonical(fields)` với
  domain `TX` (TxFields) hoặc `PROPOSE`/`PREPARE`/`COMMIT` (đúng bảy trường
  `SignedContext`; `block` và `signature` thuộc envelope).
- **Genesis:** height `0`, `prev_hash` toàn `0`, đúng bốn validator `node1…node4` theo
  thứ tự với khóa khác nhau, `leader_id = node1`, `quorum = 3`, tài khoản tăng dần,
  `nonce = 0`, tổng cung ≤ 2^53−1, `max_block_bytes ≤ 262144`,
  `max_transactions_per_block ≤ 128`.

## 3. Sinh genesis phát triển

```powershell
.\.venv\Scripts\python.exe scripts/generate-genesis.py
```

Script đọc `chain_id` và `key_path` từ `config/nodes.json`, tạo (hoặc dùng lại) khóa
validator tại `keys/nodeN.key` và ví demo `keys/wallets/{alice,bob,carol}.key`, rồi
ghi `config/genesis.json` (chỉ dữ liệu công khai) và `config/genesis.sha256`.
File placeholder do `generate-dev-keys.py` của TV3 tạo sẽ được thay bằng khóa thật;
file khóa hợp lệ được giữ nguyên nên chạy lại cho cùng `genesis_hash`.

`keys/`, `config/genesis.json` và `config/genesis.sha256` đều bị `.gitignore`: genesis
gắn với khóa chỉ có trên máy đã sinh. Khi chạy demo chung, một người sinh genesis rồi
chia sẻ khóa ngoài Git; mọi node so hash tự tính với `genesis.sha256` tin cậy
(`load_genesis_record(path, trusted_hash)`) và đối chiếu khóa riêng với registry
(`check_node_key_matches`) trước khi chạy.

## 4. Ví CLI demo

```powershell
.\.venv\Scripts\python.exe scripts/wallet.py keygen --key-file keys/wallets/alice.key
.\.venv\Scripts\python.exe scripts/wallet.py address --key-file keys/wallets/bob.key
.\.venv\Scripts\python.exe scripts/wallet.py sign --key-file keys/wallets/alice.key --recipient <bob_address> --amount 20 --nonce 1 --output data/tx1.json
.\.venv\Scripts\python.exe scripts/wallet.py send --tx-file data/tx1.json --node-url http://127.0.0.1:8001
```

- Lệnh `send` chỉ cho phép `https://` hoặc loopback (`127.0.0.1`/`localhost`) và trả `finality_note = accepted_not_committed` cho HTTP `202` để không nhầm trạng thái tiếp nhận với đã chốt.

## 5. Test vector và bằng chứng

`docs/fixtures/wire-v1.json` là vector công khai dùng chung. `tests/unit/` kiểm:

| Test | Nội dung |
|---|---|
| T01 | Xáo thứ tự khóa đệ quy (genesis, transaction, block) và JSON có khoảng trắng không đổi canonical bytes/hash |
| Fixture | `genesis_hash`, `tx_id`, canonical bytes header/transaction/post-state, `state_hash`, `block_hash` và bytes ký của cả bốn domain khớp fixture |
| Tamper | Sửa amount trong block đính kèm → `TX_ID_MISMATCH`; sửa header → `BLOCK_HASH_MISMATCH` |
| Genesis | 14 biến thể sai bị từ chối; bốn node nạp cùng `genesis_hash`; khóa node khớp registry; genesis công khai không chứa private key; file sinh ra bị git-ignore |
| T02, T04, T14 | Chữ ký Ed25519 trên fixture `wire-v1.json` (tx, proposal, prepare, commit); sửa chữ ký/amount/tx_id/khóa ký bị loại; chữ ký không tái sử dụng chéo phase/domain/chain/height |
| T03, T06–T09 | Thực thi tuần tự `execute_block` và `validate_block`: tạo tài khoản mới, nhiều giao dịch cùng sender, tự chuyển tiền, không sửa snapshot gốc, chặn sai nonce/chi vượt số dư tích lũy (T07)/sai `prev_hash`/`height`/`proposer_id`/`state_hash` |
| Wallet CLI | Tạo khóa không lộ private seed, xuất địa chỉ, ký giao dịch thực thi được, chặn input/URL không hợp lệ và phân biệt `202 accepted` với `committed` |
| T05, T11 (Mempool & SQLite) | `tests/unit/test_core_mempool.py` và `tests/integration/test_core_mempool_and_committed_state.py`: pending không đổi snapshot SQLite, chọn thứ tự xác định → 3/4 COMMIT → atomic `NodeStorage.apply_committed_block`, retry trả `already-known`/`DUPLICATE` không double-apply, replay ra cùng `state_hash`/balances/nonces |
| T23, T26 (Recovery & Fault) | `tests/fault/test_core_recovery_and_tamper.py` và `tests/fault/test_core_sqlite_crash_and_corruption.py`: crash trước/trong/sau SQLite atomic commit (không trừ tiền thiếu block, không double-apply), phát hiện sửa bảng SQLite/block lịch sử/thiếu block (`CORRUPTED_LEDGER`) |

Chạy: `.\.venv\Scripts\python.exe -m pytest tests/unit tests/fault tests/integration/test_core_mempool_and_committed_state.py`.

## 6. Giới hạn hiện tại

- Phần benchmark/thực nghiệm nhiều tiến trình và chương báo cáo tổng hợp thuộc W5–W6 (`#17`, `#21`).
- Thêm dependency `cryptography` (thư viện chuẩn Python không có Ed25519).
