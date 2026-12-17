# Chương TV3 · Mạng, lưu trữ, triển khai và phục hồi

- **Tác giả:** TV3 (`@pvduc05`)
- **Review:** TV4 (`@DaoNgocDinh` — API, triển khai, vận hành); TV1 (`@CaoDucDao` — atomic state update & integrity replay); TV2 (`@germnguyen` — persist-before-send, lock ordering & recovery)
- **Trạng thái:** Hoàn thiện bàn giao **TV3-W5 (`[TV3][W5]` — Issue `#19`)**, đối chiếu trực tiếp với mã nguồn đã hợp nhất trên `main` (`454877f`: PR `#28`, `#31`, `#38`, `#41`, `#44`) và bổ sung hoàn thiện vận hành/metadata W5. Bản chốt commit release cuối sẽ đóng băng ở W6 (`#23`).

---

## 1. Mục tiêu và phạm vi phụ trách

Tầng mạng, lưu trữ và triển khai (`src/network/`, `src/storage/`, `src/api/`, `config/`, `scripts/`) có nhiệm vụ hiện thực hóa hệ thống MiniVoting thành **bốn tiến trình validator độc lập thực thụ**, đảm bảo mọi bảo chứng an toàn của lõi blockchain (TV1) và máy trạng thái đồng thuận (TV2) được duy trì qua lỗi mạng, lỗi tiến trình và khởi động lại:

1. **Cách ly tiến trình và tài nguyên:** Bốn validator `node1..node4` chạy ở 4 tiến trình hệ điều hành riêng biệt trên `127.0.0.1:8001–8004`, mỗi node sở hữu tệp SQLite riêng (`data/nodeX/ledger.sqlite`), khóa riêng Ed25519 (`keys/nodeX.key`) và file log riêng (`.run/logs/nodeX.*.log`).
2. **Giao tiếp HTTP chặt chẽ và chống quá tải:** Thi hành đúng hợp đồng dây MiniVoting v1 ([`docs/api-contract.md`](../api-contract.md)), giới hạn kích thước payload streaming, retry có backoff cho follower forwarding, idempotency và không bao giờ giữ khóa DB/consensus trong lúc chờ HTTP.
3. **Lưu trữ bền vững và nguyên tử (ACID):** Thực thi quy tắc **persist-before-send** (lưu `height_locks` + `pending_proposals` + `own_votes` trước khi gửi phiếu) và cập nhật sổ cái nguyên tử một giao dịch SQLite (`blocks`, `certificates`, `committed_transactions`, `accounts`, `node_metadata`).
4. **Phục hồi sau restart, đồng bộ tuần tự và phòng vệ tamper (T21–T26):** Tự phát hiện dữ liệu cục bộ bị sửa trước khi ký phiếu (`SAFETY_HALT`), kéo và xác minh độc lập từng block/certificate khi tụt hậu mà không tin chuỗi dài hơn nếu thiếu chứng cứ 3/4.
5. **Vận hành an toàn trên máy mới:** Cài đặt tái lập bằng lockfile, khởi chạy/kiểm tra/dừng đúng 4 tiến trình thuộc repo trên cả Windows PowerShell 5.1 và PowerShell 7, tiêm lỗi mạng opt-in (`enabled = false` mặc định) và thu thập metadata môi trường/commit sạch.

---

## 2. Thiết kế kiến trúc triển khai, mạng và lưu trữ

### 2.1. Kiến trúc cụm 4 tiến trình và luồng dữ liệu

```text
  Wallet CLI / Dashboard (TV1/TV4)
          │  POST /transactions, GET /status, /blocks, /consensus, /metrics
          ▼
 ┌──────────────────────────────────────────────────────────────────────────┐
 │  NodeRuntime (4 tiến trình độc lập: node1:8001 .. node4:8004)            │
 │                                                                          │
 │  FastAPI + MiniVotingWireGuardMiddleware (src/api/app.py)                │
 │     ├── _SyncAwarePeerIngress (consensus.lock RLock) ──► ConsensusEngine │
 │     ├── Mempool + Follower Forwarder ──► Leader node1 (POST /tx)         │
 │     ├── BlockSyncManager (single-flight asyncio.Lock + _SyncRunBudget)   │
 │     └── HttpPeerTransport + FaultInjector (OFF by default)               │
 │                                                                          │
 │  NodeStorage (SQLite WAL + synchronous=FULL, 1 DB/node)                  │
 │     └── data/nodeX/ledger.sqlite   +   keys/nodeX.key (chỉ 1 khóa/node)  │
 └──────────────────────────────────────────────────────────────────────────┘
```

Cấu hình chuẩn [`config/nodes.json`](../config/nodes.json) định nghĩa topology tĩnh gồm `chain_id`, `leader_id = "node1"`, `quorum = 3` và 4 validator (`node1..node4`). Bộ tham số timeout mặc định (`peer_request_timeout_s = 1.0`, `proposal_timeout_s = 5.0`, `prepare_timeout_s = 2.0`, `commit_timeout_s = 2.0`, `stalled_probe_interval_s = 10.0`, `stalled_probe_jitter_s = 2.0`) được định nghĩa trong `RuntimeTimeouts` tại [`src/network/config.py`](../../src/network/config.py) và có thể ghi đè tùy chọn qua trường `"runtime"` trong JSON cấu hình hoặc biến môi trường `MINIVOTING_*_TIMEOUT_S`.

### 2.2. Thiết kế tầng API & HTTP Wire Guard (`src/api/`)

| Thành phần | Tệp nguồn | Trách nhiệm cốt lõi |
|---|---|---|
| Wire Middleware | [`src/api/app.py`](../../src/api/app.py) | Thêm `Cache-Control: no-store`; chặn body/query lạ trên `GET` (`422`); chặn `Content-Type` / `Content-Encoding` sai (`415`); đọc chunk giới hạn **4 KiB** (`/transactions`, `/peer/prepare`, `/peer/commit`) và **512 KiB** (`/peer/propose`, `/peer/finalized`) kể cả khi thiếu `Content-Length` (`413`); phát hiện UTF-8 BOM, key JSON lặp (`400 MALFORMED_JSON`), `-0`/số thực/lũy thừa (`422 INVALID_REQUEST`). |
| Wire Schemas | [`src/api/schemas.py`](../../src/api/schemas.py) | Định nghĩa Pydantic strict (`extra="forbid"`, phân biệt `bool` và `int`) khớp 100% fixture `docs/fixtures/wire-v1.json`. |
| Runtime Điều phối | [`src/api/runtime.py`](../../src/api/runtime.py) | Nạp & xác minh `genesis.json` (+ `.sha256`), khóa validator khớp public key; kiểm tra toàn vẹn sổ cái lúc khởi động (`verify_startup_integrity`); điều phối `POST /transactions`, follower forward retry (tối đa 5 lần, backoff `0.5s → 5s`, tôn trọng `Retry-After`), vòng đề xuất của leader (`_leader_proposer_loop`) và giám sát đồng bộ (`_sync_monitor_loop`). |

**Thứ tự khóa chống deadlock (Lock Ordering):** Mọi đường thực thi trong `NodeRuntime` tuân thủ nghiêm ngặt thứ tự:
`consensus.lock (RLock)` → `_tx_coord_lock (RLock)` → `mempool._lock`, và **tuyệt đối không giữ bất kỳ khóa hay SQLite transaction nào qua `await` HTTP**.

### 2.3. Thiết kế lưu trữ SQLite bền vững (`src/storage/`)

Schema v1 ([`src/storage/schema.py`](../../src/storage/schema.py)) gồm 10 bảng trong mỗi tệp `data/nodeX/ledger.sqlite`:

| Bảng | Khóa chính / Ràng buộc chính | Vai trò bảo vệ safety |
|---|---|---|
| `node_metadata` | `PRIMARY KEY (key)` | Lưu `schema_version`, `chain_id`, `genesis_hash`, `committed_height`, `tip_hash`, `state_hash` |
| `blocks` | `PRIMARY KEY (chain_id, height)`, `UNIQUE (chain_id, block_hash)` | Lưu dòng genesis (`height = 0`, `timestamp_ms = NULL`) và từng block đã chốt kèm `proposal_json`, `block_json`, `certificate_json` |
| `committed_transactions` | `PRIMARY KEY (chain_id, tx_id)`, `UNIQUE (chain_id, height, tx_index)` | Bảo đảm mỗi `tx_id` áp dụng tối đa một lần (at-most-once) và tra cứu `O(1)` |
| `accounts` | `PRIMARY KEY (chain_id, address)`, `CHECK (balance >= 0 AND nonce >= 0)` | Trạng thái số dư/nonce đã chốt (không cộng giao dịch đang chờ) |
| `height_locks` | `PRIMARY KEY (chain_id, height, view)` | Khóa bền vững theo chiều cao chống ký hai block khác nhau sau restart |
| `pending_proposals` | `PRIMARY KEY (chain_id, height, view)` | Đề xuất đã xác thực của vòng đang chạy |
| `own_votes` | `PRIMARY KEY (chain_id, height, view, phase)` | Bản gốc phiếu `PREPARE`/`COMMIT` đã ký để phát lại đúng từng byte sau retry/restart |
| `certificates` | `PRIMARY KEY (chain_id, height, view, phase)` | Lưu `PreparedCertificate` và `CommitCertificate` đã xác minh |
| `received_votes` | `PRIMARY KEY (chain_id, height, view, phase, sender_id)` | Chống đếm trùng theo danh tính validator |
| `consensus_equivocations` | `PRIMARY KEY (chain_id, height, view, phase, sender_id)` | Lưu bằng chứng cặp phiếu double-sign Byzantine bền vững |

**Độ bền và điểm ghi nguyên tử ([`src/storage/repository.py`](../../src/storage/repository.py)):**
- Mọi kết nối mở với `PRAGMA journal_mode = WAL`, `PRAGMA synchronous = FULL`, `PRAGMA foreign_keys = ON`, `PRAGMA busy_timeout = 2000`.
- `persist_prepare()` ghi `pending_proposals` + `height_locks` + `own_votes(PREPARE)` trong một transaction `BEGIN IMMEDIATE` **trước khi** broadcast `PREPARE`.
- `persist_commit()` yêu cầu có sẵn `height_locks` và `own_votes(PREPARE)` khớp cùng `block_hash`, sau đó ghi `certificates(PREPARE)` + `own_votes(COMMIT)` nguyên tử **trước khi** broadcast `COMMIT`.
- `apply_committed_block()` thực hiện trong **một transaction `BEGIN IMMEDIATE` duy nhất**: kiểm tra `DUPLICATE` / `CONFLICTING_FINALIZED` / `STALE_SNAPSHOT`, ghi `blocks`, `certificates(COMMIT)`, `committed_transactions`, cập nhật `accounts` và `node_metadata`, rồi chỉ dọn `height_locks` và `pending_proposals` cho chiều cao vừa chốt (giữ lại `own_votes`, `received_votes` và `consensus_equivocations` để lưu vết kiểm toán lịch sử). Listener cập nhật mempool (`_on_block_committed`) chỉ chạy **sau khi** SQLite đã `COMMIT` thành công.
- Phân tách rõ lỗi SQLite: `SQLITE_BUSY` → `StorageBusyError` (`503 STORAGE_BUSY`, `Retry-After: 2`, cho phép retry) khác với lỗi đĩa/hỏng nghiêm trọng → `StorageUnavailableError` (`503 NODE_HALTED`).

---

## 3. Quy trình khởi động lại, đồng bộ tuần tự và xử lý `SAFETY_HALT`

### 3.1. Kiểm tra toàn vẹn lúc khởi động (T26 — `verify_startup_integrity()`)
Trước khi cho phép consensus ký hoặc phát bất kỳ phiếu nào, `NodeRuntime.start()` chạy chuỗi xác minh trên cùng một read snapshot nguyên tử (`NodeStorage.load_integrity_bundle()`):
1. Xác minh PRAGMA độ bền (`WAL`, `FULL`) và khớp `chain_id`, `genesis_hash`.
2. Kiểm tra dòng genesis `height = 0`: đối chiếu `block_hash`, `prev_hash`, `state_hash == compute_accounts_state_hash(genesis.accounts)`, các cột `proposer_id` / `timestamp_ms` / `tx_list_hash` / `proposal_json` / `certificate_json` đều `NULL`, `transaction_count == 0` và khớp toàn bộ JSON genesis.
3. Với mỗi block `height = 1..committed_height`: kiểm tra liên tục chiều cao, parse JSON chặt, đối chiếu `proposal_json.block == block_json`, đối chiếu đầy đủ mọi cột metadata bảng `blocks` (`block_hash`, `prev_hash`, `proposer_id`, `timestamp_ms`, `tx_list_hash`, `state_hash`, `transaction_count`), xác minh lại chữ ký leader (`verify_proposal`) và quorum 3/4 chữ ký `CommitCertificate` (`verify_certificate`).
4. Gọi `verify_snapshot_integrity()` (TV1 `src/core/recovery.py`) truyền nguyên `snap.state_hash` đã lưu trong `node_metadata` để phát hiện sửa trực tiếp `accounts` hoặc `node_metadata.state_hash`.
5. Đối chiếu bảng `committed_transactions`: kiểm tra khớp số lượng, thứ tự `(tx_id, height, block_hash, tx_index)`, đồng thời parse chặt từng `tx_json` (`StoredCommittedTxRow`) và so khớp `canonical_bytes` với giao dịch chuẩn trong block đã ký (phát hiện `{}`, JSON lỗi, sửa `amount`, tráo thứ tự 2 giao dịch cùng block).
6. Kiểm tra toàn bộ dữ liệu phục hồi vòng dở dang (`pending_proposal`, `height_locks`, `own_prepare_vote`, `prepared_certificate`, `own_commit_vote`) trước khi phát lại phiếu đã lưu.
7. Lỗi `StorageBusyError` thoáng qua được ném lại để retry; mọi sai lệch toàn vẹn đều đưa node vào `ConsensusState.SAFETY_HALT` (`_storage_corrupted = True`) và **giữ nguyên DB** để điều tra.

### 3.2. Đồng bộ tuần tự block/certificate (`BlockSyncManager` — [`src/network/sync.py`](../../src/network/sync.py))
- **Single-flight & có chặn tài nguyên:** Serialize bằng `asyncio.Lock` (chỉ một lượt sync chạy tại một thời điểm). `_SyncRunBudget` tính `deadline = monotonic_s() + run_deadline_s` ngay từ đầu và đếm/giới hạn mọi lời gọi transport (`fetch_peer_status`, fallback `fetch_node_status`, `fetch_finalized`) theo `max_requests_per_run` và `asyncio.wait_for(..., timeout=remaining)`, tự hủy các task probe quá hạn để giải phóng `_sync_lock`.
- **Không tin status chưa ký, không chọn chuỗi dài mù quáng (T25):** Height đọc qua `GET /consensus/status` hoặc `GET /status` chỉ là gợi ý định tuyến. Node kéo từng chiều cao nối tiếp `local_committed_height + 1` qua `GET /blocks/{height}`, tự xác minh chữ ký leader + 3/4 `CommitCertificate` trước khi chuyển `ConsensusState.SYNCING` và áp dụng qua `engine.on_finalized()` (thực thi lại trên snapshot cha và ghi nguyên tử). Peer gửi certificate giả hoặc thiếu chữ ký bị đưa vào `rejected_peers` và chuyển ngay sang peer khác.
- **Tách biệt trạng thái có proof xác minh:** `verified_target_height` chỉ tăng khi nhận `FinalizedBlock` có chữ ký + 3/4 certificate hợp lệ ở height cao hơn (`202 sync-required`). Khi `committed_height < verified_target_height`, `BlockSyncManager` trả `PARTIAL`/`FAILED` (không bao giờ báo `SYNCED`) và `GET /status` giữ `sync_state = "SYNCING"` đúng đặc tả `NodeStatus` trong `docs/api-contract.md`.
- **Chống race ký phiếu trong lúc sync:** `_SyncAwarePeerIngress` giữ chung `consensus.lock` từ lúc kiểm tra `SYNCING` tới lúc gọi handler bên trong (`503 NODE_SYNCING`), đồng thời bọc cả callback `on_proposal_fetched` và `on_timer_fire` dưới cùng khóa. Nếu ghi block trong lúc sync gặp `StorageUnavailableError` / `NODE_HALTED`, engine giữ chặt `SAFETY_HALT` xuyên qua `finally`.

### 3.3. Phân biệt `health`, `consensus_ready`, `sync_state` và `quorum`

| Tín hiệu quan sát | Endpoint | Ý nghĩa chính xác | Điều **không** được suy ra |
|---|---|---|---|
| `status = "ok"` | `GET /health` | Tiến trình HTTP đang sống và phản hồi | Không suy ra node sẵn sàng đồng thuận, đã đồng bộ hay mạng đủ quorum |
| `consensus_ready` | `GET /health` | Node đã mở DB hợp lệ và không ở `INITIALIZING`/`SYNCING`/`SAFETY_HALT` | Không suy ra mạng có đủ 3/4 validator online |
| `sync_state` | `GET /status` | `"SYNCED"` khi không đang sync và không biết proof hợp lệ nào cao hơn `committed_height`; ngược lại `"SYNCING"` | Status chưa ký từ peer không đổi `sync_state` và không dừng vote |
| `503 NODE_HALTED` | `GET /status` (và `/blocks` khi DB hỏng) | Node đã dừng an toàn (`SAFETY_HALT`), từ chối ký/vote mới | `GET /metrics` vẫn trả `200` để điều tra |
| Quorum `3/4` | `GET /consensus/{height}` | Phải kiểm đủ `>= 3` chữ ký `COMMIT` hợp lệ từ các validator khác nhau trong genesis | Không thay thế bằng màu xanh của 3 thẻ `/health` |

---

## 4. Cài đặt và bảng ánh xạ bàn giao mã nguồn TV3

| Gói / Tệp | Chức năng cài đặt thực tế | PR hợp nhất |
|---|---|---|
| `requirements-lock.txt`, `config/nodes.json`, `scripts/start-all-nodes.ps1`, `status-nodes.ps1`, `stop-all-nodes.ps1`, `node-process-lib.ps1`, `run-node.ps1` | Lockfile tái lập, topology 4 node, vòng đời 4 tiến trình xác minh chặt 6 điều kiện, log từng node `.run/logs/`, tương thích PowerShell 5.1 & 7 (UTC) | `#28`, `#38`, `#44`, PR W5 |
| `src/network/config.py`, `transport.py`, `peer_ingress.py` | `ClusterConfig`, `HttpPeerTransport` (HTTPX async, `PeerCounters` đếm chính xác sent/received/retry/bytes, follower tx forwarding retry + `Retry-After`) | `#31`, `#38` |
| `src/storage/schema.py`, `types.py`, `errors.py`, `repository.py` | Schema SQLite v1 (10 bảng), WAL + `synchronous=FULL`, `persist_prepare`, `persist_commit`, `apply_committed_block` nguyên tử, `load_integrity_bundle` (kèm `StoredBlockRow` và `StoredCommittedTxRow`) | `#31`, `#38`, `#41` |
| `src/api/app.py`, `schemas.py`, `runtime.py` | Wire guard middleware (4 KiB / 512 KiB, strict JSON), tất cả endpoint v1, `NodeRuntime` tích hợp TV1+TV2+TV3, `verify_startup_integrity`, `_SyncAwarePeerIngress` | `#31`, `#38`, `#41` |
| `src/network/faults.py`, `src/network/sync.py` | `FaultInjector` opt-in (`enabled=False` mặc định: drop, delay+jitter, duplicate, partition, blocked links), `BlockSyncManager` single-flight + `_SyncRunBudget` | `#41` |
| `scripts/collect-env-metadata.py`, `docs/deployment.md`, `docs/report/deployment.md`, `README.md`, `tests/test_deployment_ops.py` | Thu thập metadata môi trường/commit sạch, hướng dẫn cài máy mới, chương báo cáo triển khai/phục hồi và kiểm thử tự động clean-workspace | PR W5 (`#19`) |

---

## 5. Bằng chứng kiểm thử thực tế (W3–W5)

Môi trường chạy kiểm chứng nền trên `main` (`454877f` + W5): **Windows 11 (`AMD64`, 12 CPU, UTC+7)**, Python **3.12.3**, Windows PowerShell **5.1.26100.10248**; đối chiếu song song trên **GitHub Actions CI (`ubuntu-latest`, Python 3.13, `pwsh` 7)** và kiểm chứng `pwsh 7.6.9` của TV4 trên Windows UTC+7 (`#44`).

### 5.1. Bảng kết quả thực chạy theo ma trận kiểm thử (phạm vi TV3 và phối hợp)

| Mã | Kịch bản kiểm chứng | Tệp kiểm thử thật | Kết quả thực chạy |
|---|---|---|---|
| **T05** *(phối hợp TV1)* | Gửi lại giao dịch đã chốt / redelivery sau commit không áp dụng lần hai | `tests/integration/test_four_node_e2e.py`, `tests/fault/test_tv3_w4_sync_and_faults.py` | **Pass** (idempotent `200 already-known/committed` & `duplicate`) |
| **T11** *(phối hợp TV2)* | 4 tiến trình thật ký 3 pha, tạo `CommitCertificate` 3/4, chốt tối đa 1 lần | `tests/integration/test_four_node_e2e.py`, `tests/integration/test_tv4_w3_live.py` | **Pass** (4/4 cùng `tip_hash` & `state_hash`) |
| **T15** *(phối hợp TV2)* | Phiếu tới sớm / đảo thứ tự / trễ mạng được buffer có giới hạn và không chốt sớm | `tests/fault/test_tv3_w4_sync_and_faults.py`, `tests/integration/test_storage_sqlite.py`, `tests/integration/test_network_transport.py`, `tests/simulation/test_consensus_simulation.py` | **Pass** |
| **T18** | Tắt 1 follower (`node4` offline) → 3 validator còn lại đủ quorum 3/4 chốt block | `test_t18_one_follower_offline_quorum_three_of_four_commits` | **Pass** (`node1..3` chốt height 1, số dư khớp) |
| **T19** | Tắt leader cố định (`node1`) → follower vào `LEADER_UNAVAILABLE`, không đổi leader hay hạ quorum | `test_t19_fixed_leader_offline_stalls_without_leader_election` | **Pass** (height giữ 0, không commit) |
| **T20 (E4)** | Chia cắt mạng **2–2** (`{n1,n2}` vs `{n3,n4}`) → không bên nào chốt; nối lại → phục hồi và chốt | `test_t20_two_two_partition_blocks_commits_then_heals_and_commits` | **Pass** (0 commit khi chia cắt; 4/4 đồng nhất sau nối lại) |
| **T21 (E4)** | Chia cắt mạng **3–1** (`{n1,n2,n3}` vs `{n4}`) → nhóm 3 chốt height 1–2; nối lại → `node4` tự sync tuần tự khớp từng block & số dư | `test_t21_three_one_partition_commits_and_isolated_follower_syncs_after_heal` | **Pass** (`node4` bắt kịp height 2, `state_hash` và `metrics.transactions.committed == 2` khớp tuyệt đối) |
| **T22** | Restart giữa vòng giữ nguyên khóa bền vững, phát lại đúng từng byte phiếu `PREPARE` cũ, từ chối proposal xung đột (`409 PROPOSAL_CONFLICT`) | `test_t22_restart_preserves_lock_and_rebroadcasts_exact_signed_vote_bytes` | **Pass** |
| **T23** | Crash/rollback giữa SQLite transaction + restart và redelivery `FinalizedBlock` không mất nửa trạng thái hay double-apply | `test_t23_runtime_restart_after_mid_commit_rollback_and_post_commit_redelivery` | **Pass** |
| **T24** | Follower chậm tụt 3 block trên **4 tiến trình Uvicorn thật** khởi động lại và đồng bộ đầy đủ | `test_t24_lagging_follower_catches_up_multi_block_real_processes` | **Pass** (4 tiến trình thật đồng nhất height 3) |
| **T25** | Peer độc hại khai chuỗi dài hơn kèm certificate giả / chỉ 2 chữ ký / sai block bị bác bỏ; hai `FinalizedBlock` hợp lệ xung đột gây `SAFETY_HALT` | `test_t25_rejects_longer_chain_with_forged_or_insufficient_certificate` | **Pass** |
| **T26** | Sửa trực tiếp DB cục bộ (`accounts.balance`, `node_metadata.state_hash`, `blocks.state_hash` ở genesis, `blocks.timestamp_ms`, `blocks.certificate_json`, xóa `committed_transactions`, sửa `committed_transactions.tx_json` thành `{}` / JSON lỗi / sửa `amount` / tráo 2 tx) → `SAFETY_HALT` trước khi ký | `test_t26_local_sqlite_tampering_halts_node_runtime_on_startup` (4 ca) + `test_p2_t26_tampered_blocks_timestamp_ms_triggers_safety_halt` + `test_p2_t26_tampered_genesis_state_hash_triggers_safety_halt` + `test_p2_t26_tampered_committed_tx_json_triggers_safety_halt` (4 ca) | **Pass** (10/10 ca tamper vào `SAFETY_HALT` `503 NODE_HALTED`; DB nguyên vẹn khởi động bình thường) |
| **T29** *(phối hợp TV2)* | Race đồng thời `handle_propose` / `handle_vote` / `on_proposal_fetched` lúc `SYNCING` và khóa DB | `test_p1_concurrent_propose_vote_and_fetched_proposal_blocked_during_sync`, `test_p1_sync_storage_unavailable_keeps_safety_halt_and_storage_busy_recovers` | **Pass** (0 phiếu ký trong lúc `SYNCING`/`HALTED`, `STORAGE_BUSY` hồi phục khi hết bận) |
| **T30** | Giới hạn 4 KiB / 512 KiB (kể cả chunked), `409 HEIGHT_AHEAD`, trần buffer 50 phiếu (`429 EARLY_BUFFER_FULL` + `Retry-After: 2`), ngân sách request & deadline đồng bộ | `test_t30_wire_limits_future_height_early_buffer_cap_and_middleware_tx_counters`, `test_p2_sync_request_budget_enforced_across_probe_fallback_and_fetch`, `test_p2_sync_run_deadline_aborts_hung_probe_and_releases_sync_lock`, `test_p2_verified_gap_never_reports_synced_until_missing_block_commits` | **Pass** |
| **W5 Ops & PS7** | An toàn script dừng tiến trình (PS 5.1 & `pwsh` 7 ở UTC+7), không hardcode đường dẫn máy, metadata sạch không lộ khóa, 4 node độc lập + restart | `tests/test_process_scripts.py` (8 ca), `tests/test_deployment_ops.py` (3 ca), kiểm chứng clean-checkout thực tế | **Pass** (CI `pwsh` 7 xanh 2/2; Windows PS 5.1 xanh 4/4 `start→tx→stop→restart→stop`) |

### 5.2. Lệnh tái hiện toàn bộ phần TV3 (W3–W5)

```powershell
# 1. Lint, format và đối chiếu fixture wire v1
.\.venv\Scripts\python.exe -m ruff check src tests scripts
.\.venv\Scripts\python.exe -m ruff format --check src tests scripts
node scripts/verify-wire-v1.mjs

# 2. Bộ kiểm thử W4 (đồng bộ, phân vùng 2-2/3-1, restart, T25, T26, T30 — 29 tests)
.\.venv\Scripts\python.exe -m pytest tests/fault/test_tv3_w4_sync_and_faults.py -v

# 3. Bộ kiểm thử an toàn tiến trình PowerShell & triển khai máy mới W5 (11 tests)
.\.venv\Scripts\python.exe -m pytest tests/test_process_scripts.py tests/test_deployment_ops.py -v

# 4. Toàn bộ test suite của repository (408+ tests)
.\.venv\Scripts\python.exe -m pytest -q -rs

# 5. Kiểm chứng triển khai 4 node thật end-to-end (start -> status -> wallet -> metadata -> stop -> restart -> stop)
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/start-all-nodes.ps1 -InitGenesis
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/status-nodes.ps1
.\.venv\Scripts\python.exe scripts/collect-env-metadata.py --run-id w5-verify --seed 42 --output .run/env-metadata.json
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/stop-all-nodes.ps1
```

---

## 6. Giới hạn hiện tại và hướng phát triển

1. **Chạy 4 tiến trình trên cùng một laptop so với hệ phân tán thật:** Các node cách ly tiến trình, khóa và SQLite nhưng dùng chung CPU, ổ cứng, đồng hồ hệ thống và loopback `127.0.0.1`. Các phép đo latency/TPS và tiêm lỗi trễ/partition mang ý nghĩa minh họa cơ chế giao thức và định lượng chi phí trên 1 máy, không thay thế benchmark nhiều máy chủ qua mạng LAN/WAN thật.
2. **Leader cố định (`node1`, `view = 0`):** Tầng mạng/đồng bộ giữ đúng nguyên tắc không tự đổi leader khi `node1` sập (`T19`) và không hạ quorum dưới 3/4.
3. **Phục hồi sau `SAFETY_HALT` yêu cầu can thiệp có chủ đích:** Node khi phát hiện tamper cục bộ hoặc xung đột finality sẽ dừng hẳn ở `SAFETY_HALT` và giữ nguyên bằng chứng trong SQLite để người vận hành kiểm tra; hệ thống cố ý không tự động xóa dữ liệu để tránh che giấu sự cố hoặc phá bỏ lịch sử chống double-signing.
4. **Đóng gói container (Docker Compose) và triển khai đa máy LAN:** Được giữ là phần mở rộng sau khi nghiệm thu xong bản lõi W5/W6 theo phạm vi Issue `#19`.
