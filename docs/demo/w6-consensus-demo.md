# Demo W6 (TV2) · Quorum 3/4, Phiếu Lặp/Giả, Leader Lỗi và Luyện Vấn Đáp

- **Phụ trách:** TV2 (`@germnguyen`) · **Mốc:** `TV2-W6` (`[TV2][W6]` — Issue `#22`)
- **Review:** TV1 (`@CaoDucDao`), TV3 (`@pvduc05`), TV4 (`@DaoNgocDinh`)
- **Liên kết kịch bản nhóm 10 phút ([kế hoạch §21](../ke-hoach.md#21-kịch-bản-demo-khoảng-10-phút)):** Khung `1:00–3:00` (gửi giao dịch thật và theo dõi 3 pha + 3 chữ ký), `6:30–8:00` (dưới quorum / partition 2–2), `8:00–9:00` (phiếu lặp/giả và giới hạn leader lỗi).

---

## 1. Demo tự động bằng chữ ký Ed25519 và log thật (`scripts/w6_consensus_demo.py`)

Script chạy trực tiếp trên 4 `ConsensusNodeService` độc lập với SQLite WAL, khóa Ed25519 thật (tạm trong `TemporaryDirectory`, **không** commit private key) và đối chiếu trực tiếp `consensus_trace` / `consensus_dispatch` / `GET /metrics`:

```powershell
.\.venv\Scripts\python.exe scripts/w6_consensus_demo.py --seed 6101 --output .run/w6-consensus-demo.json
.\.venv\Scripts\python.exe -m pytest tests/integration/test_w6_consensus_demo.py -v
```

JSON xuất ra (`.run/w6-consensus-demo.json`) có `"public_only": true` (không chứa private key) và cung cấp bằng chứng tái lập cho cả 4 tình huống TV2:

| Kịch bản trong `w6_consensus_demo.py` | Hành vi được chứng minh bằng chữ ký & log thật | Mã kiểm chứng |
|---|---|---|
| `quorum_wait_then_commit` | Với 2/4 node (`node1`, `node2`), vòng dừng ở `PREPARING` (`prepare_count = 2/3`, `committed_height = 0`, số dư Alice giữ nguyên `100,000`). Khi `node3` nối lại (`node4` vẫn tắt), `node1..3` ký thật, tạo `CommitCertificate` 3 chữ ký hợp lệ qua `verify_certificate()`, chốt `height = 1` và khớp 100% `GET /metrics` với raw log | `T10`, `T11`, `T18`, `T28` |
| `duplicate_and_forged_votes` | Phiếu sai chữ ký trả `422 INVALID_SIGNATURE`; sender ngoài genesis (`node5`) trả `422`; **100 bản sao** cùng phiếu `PREPARE` của `node1` chỉ tính `1` danh tính (`prepare_count` giữ nguyên `2/3`); follower `node4` ký hai hash đối lập theo 2 thứ tự ngược (`A→B` trên `node2`, `B→A` trên `node1`) đều bị chặn `409 VOTE_CONFLICT`, lưu `consensus_equivocations` và loại khỏi quorum trong khi 3 node trung thực vẫn chốt | `T12`, `T13`, `T17` |
| `leader_offline_stall` | Tắt `node1` làm `node2..4` hết `proposal_timeout_s` chuyển sang `LEADER_UNAVAILABLE`, phát `REQ_PROPOSAL`; mọi đề xuất giả mạo do `node2` ký bị bác bỏ `422 UNAUTHORIZED_VALIDATOR`; `committed_height = 0` trên cả 4 node | `T19` |
| `leader_equivocation_split` | Leader `node1` ký 2 block cạnh tranh cho `{node1, node2}` và `{node3, node4}`: node giữ khóa đầu tiên, lưu `ProposalEquivocationEvidence`, trả `409 PROPOSAL_CONFLICT`, cả 4 node vào `STALLED` với `committed_height = 0` và `0` fork | `T16` |

---

## 2. Kịch bản demo trực tiếp trên cụm 4 tiến trình (Live Cluster + Dashboard)

> **Lưu ý vận hành:** Luôn chạy các tình huống cố ý làm kẹt chuỗi (`node1` tắt hoặc chia mạng 2–2) ở **cuối buổi demo** hoặc trong một thư mục/cổng riêng. Tuyệt đối **không** xóa `height_locks` / `own_votes` để "cứu" cùng một `chain_id` sau khi đã khóa.

### Bước A · Kiểm tra nền sạch và 2 phiếu chờ → 3 phiếu chốt (`1:00–3:00`)

1. Khởi tạo genesis + khóa mới (chỉ làm lần đầu cho mạng demo):
   ```powershell
   .\.venv\Scripts\python.exe scripts/generate-genesis.py
   ```
2. **Minh họa 2 phiếu chờ (chỉ bật 2/4 node `node1` và `node2` — dưới quorum 3):**
   - Mở 2 cửa sổ terminal riêng chạy trực tiếp `node1` và `node2` (giữ `node3` và `node4` tắt để kiểm soát chính xác số node online):
     ```powershell
     # Terminal 1:
     powershell -NoProfile -ExecutionPolicy Bypass -File scripts/run-node.ps1 -NodeId node1
     # Terminal 2:
     powershell -NoProfile -ExecutionPolicy Bypass -File scripts/run-node.ps1 -NodeId node2
     ```
   - Ký và gửi giao dịch thật tới `node1`:
     ```powershell
     $bob = (.\.venv\Scripts\python.exe scripts/wallet.py address --key-file keys/wallets/bob.key | ConvertFrom-Json).address
     .\.venv\Scripts\python.exe scripts/wallet.py sign --key-file keys/wallets/alice.key --recipient $bob --amount 25 --nonce 1 --output .run/demo-tx1.json
     .\.venv\Scripts\python.exe scripts/wallet.py send --tx-file .run/demo-tx1.json --node-url http://127.0.0.1:8001
     ```
   - Quan sát trên Dashboard và API `GET http://127.0.0.1:8001/consensus/1`:
     ```powershell
     Invoke-RestMethod http://127.0.0.1:8001/status | ConvertTo-Json -Depth 4
     Invoke-RestMethod http://127.0.0.1:8001/consensus/1 | ConvertTo-Json -Depth 5
     ```
   - **Điểm chỉ cho giảng viên:** `HTTP 202` chỉ là `accepted`; `prepare_count = 2` (`node1`, `node2`) `< quorum = 3`, `committed_height` vẫn là `0`, số dư `alice` trên `/accounts/{address}` không đổi, và sau 5 fast retry cả 2 node chuyển sang `STALLED` (không tự hạ quorum xuống 2).
3. **Minh họa 3 phiếu chốt (bật thêm `node3`, giữ `node4` tắt để chứng minh đúng ngưỡng 3/4):**
   - Mở Terminal 3 khởi chạy `node3`:
     ```powershell
     powershell -NoProfile -ExecutionPolicy Bypass -File scripts/run-node.ps1 -NodeId node3
     ```
   - `Slow Probe` trên `node1` và `node2` tự phát lại phiếu `PREPARE` đã lưu trong `own_votes`; khi nhận phiếu `PREPARE`, `node3` kéo `GET /consensus/proposal`, tự thực thi kiểm tra block và ký phát phiếu `PREPARE` thứ 3 → cả 3 node (`node1..3`) đạt 3/4 `PREPARE` → ký `COMMIT` → đạt 3/4 `COMMIT` → `CommitCertificate` hợp lệ.
   - Kiểm tra chứng nhận 3 chữ ký thật trên `GET /blocks/1` (lưu ý: `uvicorn` mặc định chỉ xuất `INFO` HTTP access + `WARNING`/`STALLED`; muốn đối chiếu chi tiết raw `INFO consensus_trace` và `consensus_dispatch`, dùng file JSON/logCapture từ `scripts/w6_consensus_demo.py`):
     ```powershell
     Invoke-RestMethod http://127.0.0.1:8001/blocks/1 | ConvertTo-Json -Depth 6
     Invoke-RestMethod http://127.0.0.1:8001/metrics | ConvertTo-Json -Depth 5
     ```

### Bước B · Phiếu lặp, chữ ký giả và leader cố định lỗi (`8:00–9:00`)

1. **Chữ ký giả & phiếu lặp:** Chạy `scripts/w6_consensus_demo.py --seed 6101` (hoặc gửi lại `.run/demo-tx1.json` lần 2 để thấy idempotency `already-known / committed` và `pytest tests/fault/test_consensus_equivocation_and_split_vote.py -v`). Chỉ rõ:
   - `VoteSet.seen_votes` tách khỏi `VoteSet.quorum_votes` trong `src/consensus/votes.py`.
   - 100 bản sao cùng phiếu chỉ tính 1 `sender_id`.
   - Double-sign từ `node4` kích hoạt `409 VOTE_CONFLICT`, ghi bảng `consensus_equivocations` và loại `node4` khỏi tập hợp lệ.
2. **Leader cố định (`node1`) lỗi (`T19`) và chia phiếu 2–2 (`T16`):**
   - Nhấn `Ctrl+C` tại Terminal 1 để dừng riêng tiến trình `node1` (sau đó mở Terminal 4 chạy `scripts/run-node.ps1 -NodeId node4` nếu muốn thấy đủ 3 follower chờ leader, hoặc trình bày qua `test_t19_fixed_leader_offline_stalls_without_leader_election` / `scripts/w6_consensus_demo.py`).
   - Chỉ rõ trên `GET http://127.0.0.1:8002/status`: các follower giữ trạng thái `LEADER_UNAVAILABLE`, phát `REQ_PROPOSAL`, **không** tự bầu `node2` làm leader mới và **không** hạ quorum.
   - Dừng các node còn lại bằng `Ctrl+C` tại từng terminal (hoặc dùng `scripts/stop-all-nodes.ps1` nếu khởi chạy cụm qua `scripts/start-all-nodes.ps1`).

---

## 3. Luyện vấn đáp TV2 (trọng tâm đồng thuận & giới hạn)

Đối chiếu đầy đủ 12 câu hỏi trong [kế hoạch §22](../ke-hoach.md#22-câu-hỏi-bảo-vệ-nên-luyện), nhấn mạnh các câu thuộc phần đồng thuận của TV2:

| Câu hỏi bảo vệ | Ý chính trả lời ngắn gọn & chính xác theo mã nguồn |
|---|---|
| **Tại sao chọn $n=4, q=3$ mà không chọn $2/4$?** | Hai tập quorum $Q_1, Q_2$ kích thước $\ge 3$ trong 4 validator giao nhau ít nhất $3+3-4 = 2$ thành viên. Với tối đa $f=1$ validator Byzantine, phần giao luôn còn ít nhất $1$ validator trung thực không ký hai giá trị khác nhau cho cùng `(height, view=0, phase)` nên không tạo được hai certificate xung đột. Nếu chọn $2/4$, hai nhóm 2–2 có thể chốt hai block khác nhau. |
| **Leader (`node1`) có quyền tự quyết chốt block không?** | Không. Leader chỉ đóng vai trò đề xuất (`PROPOSE`) qua `propose_block()`. Mọi validator đều tự gọi `validate_block()` / `execute_block()` tính lại `state_hash`, tự ký `PREPARE`/`COMMIT` bằng khóa riêng của mình và tự gọi `verify_certificate()` kiểm đủ $\ge 3$ chữ ký hợp lệ trong genesis. |
| **Khác nhau giữa `PREPARE` và `COMMIT`?** | `PREPARE` xác nhận validator chấp nhận tính hợp lệ của block tại `target_height` và khóa `height_locks` vào `block_hash` đó. `COMMIT` chỉ được validator trung thực phát sau khi đã thu đủ `PreparedCertificate` (3 `PREPARE` hợp lệ), để khóa tính finality: 3 chữ ký `COMMIT` tạo `CommitCertificate` giúp mọi node (kể cả node đồng bộ sau) tin cậy áp dụng block nguyên tử. |
| **Tại sao phải lưu `own_votes` và `height_locks` vào SQLite trước khi gửi ra mạng (Persist-Before-Send)?** | Nếu gửi phiếu xong mới lưu rồi tiến trình crash trước khi ghi đĩa, khi khởi động lại node sẽ quên mình đã ký block A và có thể ký tiếp block B tại cùng `(height, phase)` — tự biến validator trung thực thành double-signer và phá giả định $f \le 1$. Trong `engine.py`, `persist_prepare` / `persist_commit` luôn hoàn tất transaction `BEGIN IMMEDIATE` trước khi gọi `broadcast_vote`. |
| **Hệ thống có phải PBFT đầy đủ không? Khi leader tắt hoặc bị lỗi thì sao?** | Không. Đây là giao thức 3 pha **lấy cảm hứng từ PBFT (PBFT-inspired)** với **leader cố định (`node1`, `view = 0`)**. Bản lõi không cài `VIEW-CHANGE` / `NEW-VIEW`: khi `node1` tắt (`T19`) hoặc `node1` phát hai proposal cạnh tranh gây chia phiếu 2–2 (`T16`), các node trung thực giữ khóa và dừng tiến triển ở `LEADER_UNAVAILABLE` / `STALLED` để **ưu tiên tuyệt đối cho safety** thay vì tự bầu leader thiếu bằng chứng. |
| **Node khởi động lại phát hiện dữ liệu local bị sửa hoặc 2 certificate xung đột thì làm gì?** | `NodeRuntime.verify_startup_integrity()` và `ConsensusEngine._validate_recovery_state()` kiểm tra chữ ký, `prev_hash`, `state_hash`, `committed_transactions` và tính nhất quán `height_locks`/`own_votes` trước khi ký bất kỳ byte nào. Nếu phát hiện sai lệch hoặc `CONFLICTING_FINALIZED`, node chuyển vào `SAFETY_HALT` (`503 NODE_HALTED`), giữ nguyên bằng chứng SQLite để điều tra và không bỏ phiếu mù. |
| **Test pass 30/30 và 0 fork trong 27 lượt đo có chứng minh an toàn tuyệt đối không?** | Không. Kết quả thực nghiệm và kiểm thử chứng minh hành vi đúng trên các kịch bản đã chạy trong phạm vi giả định ($n=4, f \le 1$, Ed25519/SHA-256 an toàn, genesis tin cậy), không thay thế chứng minh hình thức trên mọi lịch mạng bất đồng bộ tùy ý hay trường hợp $f \ge 2$ Byzantine. |
