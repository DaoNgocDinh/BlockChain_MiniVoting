# Data model và genesis · TV1 (W1)

Tài liệu triển khai cho issue #1. Đặc tả gốc là [mô hình wire v1](wire-models.md);
khi có khác biệt, `wire-models.md` là nguồn chuẩn và tài liệu này phải cập nhật theo.

## 1. Bố cục `src/core`

| File | Nội dung |
|---|---|
| `primitives.py` | Kiểu `Version`, `ChainId`, `NodeId`, `UInt` (0…2^53−1, từ chối bool/float), `Hash32`/`Address`/`PublicKey32`, `Signature64`, `View`; `ValidationError(code)` |
| `canonical.py` | `parse_strict_json` (từ chối BOM, UTF-8 sai, khóa lặp kể cả sau escape, phân số/số mũ, `-0`, `NaN`/`Infinity`); `canonical_bytes`; `sha256_hex`; `signing_bytes(domain, fields)` |
| `models.py` | `AccountState`, `Transaction`, `BlockHeader`, `Block`, phép chiếu `TxFields` và `SignedContext`; `compute_tx_id`, `compute_tx_list_hash`, `compute_state_hash`, `compute_block_hash` |
| `genesis.py` | `validate_genesis`, `build_genesis`, `validate_genesis_record(trusted_hash)`, `load_genesis_record`, tra khóa registry và `check_node_key_matches` |
| `keys.py`, `dev_genesis.py` | Sinh khóa Ed25519 raw 32 byte (hex) và genesis phát triển từ `config/nodes.json` |

Các hàm kiểm tra chỉ đọc, không truy cập DB/mạng/đồng hồ. Kiểm số dư, nonce,
chữ ký và thực thi block trên snapshot thuộc issue #5 (W2).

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

## 4. Test vector và bằng chứng

`docs/fixtures/wire-v1.json` là vector công khai dùng chung. `tests/unit/` kiểm:

| Test | Nội dung |
|---|---|
| T01 | Xáo thứ tự khóa đệ quy (genesis, transaction, block) và JSON có khoảng trắng không đổi canonical bytes/hash |
| Fixture | `genesis_hash`, `tx_id`, canonical bytes header/transaction/post-state, `state_hash`, `block_hash` và bytes ký của cả bốn domain khớp fixture |
| Tamper | Sửa amount trong block đính kèm → `TX_ID_MISMATCH`; sửa header → `BLOCK_HASH_MISMATCH` |
| Genesis | 14 biến thể sai bị từ chối; bốn node nạp cùng `genesis_hash`; khóa node khớp registry; genesis công khai không chứa private key; file sinh ra bị git-ignore |

Chạy: `.\.venv\Scripts\python.exe -m pytest tests/unit`.

## 5. Giới hạn hiện tại

- Chưa xác minh chữ ký Ed25519 của giao dịch/vote, chưa kiểm số dư/nonce/`prev_hash`
  theo ledger và chưa có ví CLI — thuộc issue #5.
- Thêm dependency `cryptography` (thư viện chuẩn Python không có Ed25519).
