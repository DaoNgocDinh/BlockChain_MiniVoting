# Chương TV2 · Đồng thuận

- **Tác giả:** TV2 (`@germnguyen`)
- **Review:** TV1 (`@CaoDucDao` — validity, hash, state execution); TV4 (`@DaoNgocDinh` — báo cáo, thực nghiệm & đối chiếu số liệu); TV3 (`@pvduc05` — persist-before-send & recovery)
- **Trạng thái:** Hoàn thiện bàn giao **TV2-W5 (`#43`)** và phần nghiệm thu kỹ thuật **TV2-W6 (`[TV2][W6]` — Issue `#22`)**, đối chiếu trực tiếp với mã nguồn `main` (`4fb4547`, đã hợp nhất `#25`, `#32`, `#34`, `#40`, `#41`, `#42`, `#43`, `#45`, `#46`, `#47`) cùng bản gia cố `SAFETY_HALT`/`SYNCING` trace trên nhánh `feat/consensus-w6` và demo tái lập `scripts/w6_consensus_demo.py`. Tag release toàn nhóm (`v1.0-demo`) sẽ chỉ gắn sau khi hoàn tất báo cáo tổng hợp, slide, video dự phòng, kiểm tra máy sạch thứ hai và 2 lần tổng duyệt.

---

## 1. Mục tiêu và định vị giao thức

Module `src/consensus` triển khai giao thức đồng thuận ba pha **PROPOSE → PREPARE → COMMIT** cho mạng permissioned gồm **4 validator cố định** (`node1..node4`), ngưỡng chốt **$q = 3/4$** chữ ký `COMMIT` hợp lệ từ các validator khác nhau, và **`view = 0`**.

Định vị phạm vi thiết kế:
- **Lấy cảm hứng từ PBFT (PBFT-inspired), không phải PBFT đầy đủ:** Giao thức sử dụng **Leader cố định (`node1`)** trong toàn bộ bản lõi; không cài đặt thuật toán tự động đổi Leader (*View Change*) khi leader gặp sự cố.
- **Ưu tiên tuyệt đối cho Safety:** Khi điều kiện tiến triển bị phá vỡ (leader mất kết nối hoặc leader gửi hai đề xuất cạnh tranh gây chia phiếu), các node trung thực giữ nguyên khóa đã lưu, chuyển sang trạng thái cảnh báo (`LEADER_UNAVAILABLE` hoặc `STALLED`) và từ chối chốt xung đột thay vì hạ ngưỡng quorum hoặc tự mở khóa.

---

## 2. Cơ sở lý thuyết, mô hình lỗi và bất biến an toàn

### 2.1. Chứng minh giao quorum ($n = 4, q = 3, f = 1$)
Theo mô hình BFT kinh điển với số lượng node $n = 3f + 1$, khi $n = 4$ thì số lỗi Byzantine tối đa nằm trong phạm vi bảo đảm là $f = 1$. Xét hai tập quorum bất kỳ $Q_1, Q_2 \subseteq \{\text{node1}, \text{node2}, \text{node3}, \text{node4}\}$ có kích thước $|Q_1| \ge 3$ và $|Q_2| \ge 3$:

$$|Q_1 \cap Q_2| \ge |Q_1| + |Q_2| - n = 3 + 3 - 4 = 2$$

Do có tối đa $f = 1$ validator Byzantine, trong phần giao $Q_1 \cap Q_2$ luôn tồn tại ít nhất $2 - f = 1$ **validator trung thực**. Vì một validator trung thực tuân thủ quy tắc *không bao giờ ký hai `block_hash` khác nhau cho cùng `(protocol_version, chain_id, height, view=0, phase)`* (và lưu khóa bền vững trước khi phát mạng), không thể có hai `PreparedCertificate` hoặc `CommitCertificate` xung đột cùng tồn tại ở một `height`.

### 2.2. Phân tách Safety và Liveness theo mã nguồn

| Tình huống thực tế | Safety (Không fork / Không double-apply) | Liveness (Tiếp tục chốt block mới) | Hành vi cài đặt trong `src/consensus/` |
|---|---|---|---|
| 4 node trung thực, mạng ổn định / có trễ | **Đạt** | **Đạt** | Đạt quorum `PREPARE` → `COMMIT` → atomic SQLite commit |
| 1 follower sập / mất kết nối | **Đạt** | **Đạt** (nếu leader + 2 follower liên lạc được) | 3 node còn lại vẫn đủ $q = 3$; follower chậm sync sau |
| 1 follower gửi chữ ký giả / sai context / lặp 100 lần | **Đạt** | **Đạt** | `verify_vote()` bác bỏ (`422`/`409`); `VoteSet` đếm mỗi `sender_id` tối đa 1 phiếu |
| 1 follower double-sign (`A→B` hoặc `B→A`) | **Đạt** | **Đạt** (với 3 node trung thực còn lại) | `VoteSet.add_vote()` loại `sender_id` khỏi `quorum_votes`, lưu `EquivocationEvidence` (`409 VOTE_CONFLICT`) |
| Mạng chia **3–1** (nhóm 3 chứa leader) | **Đạt** | **Đạt** (nhóm 3) | Nhóm 3 đạt $q=3$ tiếp tục chốt; node lẻ không chốt và catch-up khi nối lại |
| Mạng chia **2–2** rồi nối lại | **Đạt** | **Phục hồi sau nối lại** | Không bên nào đủ 3 phiếu khi chia cắt → rơi vào `STALLED`; nối lại thì Slow Probe (`10 ± 2s`) phát lại kép `PREPARE`+`COMMIT` và chốt tiếp |
| Leader (`node1`) sập / ngừng phản hồi | **Đạt** | **Không đảm bảo (Stall có chủ đích)** | Follower hết `PROPOSAL_TIMEOUT` vào `LEADER_UNAVAILABLE`, gửi `REQ_PROPOSAL`, **không** tự bầu leader mới hay hạ quorum |
| Leader ký hai đề xuất cạnh tranh (split vote 2–2) | **Đạt** | **Không đảm bảo (Stall có chủ đích)** | Node giữ lock đầu tiên, lưu `ProposalEquivocationEvidence`, trả `409 PROPOSAL_CONFLICT`, tất cả vào `STALLED` với `committed_height` không đổi |
| $f \ge 2$ validator Byzantine (ví dụ 1 double-sign + 1 offline) | **Bảo vệ không chốt sai** | **Dừng tiến triển** | Còn $\le 2$ phiếu trung thực nên không đạt $q=3$; **ngoài mô hình bảo đảm BFT** nếu có $\ge 2$ key bị thông đồng ký |

### 2.3. Các bất biến an toàn được cưỡng chế trong code
1. **Phân tách miền ký (`_wire.py`):** Mọi thông điệp ký trên đúng 7 trường `SignedContext` với tiền tố `MINIVOTING-V1/{PROPOSE,PREPARE,COMMIT} || 0x00 || canonical_bytes(...)`, chặn tái sử dụng chữ ký chéo pha, chéo `height`, `chain_id` hoặc `view != 0`.
2. **Xác minh độc lập toàn phần (`verification.py`):** `verify_certificate()` luôn kiểm tra đủ $3 \le |\text{signatures}| \le 4$ validator phân biệt thuộc genesis **và xác minh từng chữ ký có mặt** (nếu có 3 chữ ký đúng và chữ ký thứ tư sai thì bác bỏ toàn bộ certificate).
3. **Persist-Before-Send (`engine.py`, `storage_adapter.py`):** Tại `on_proposal()` và `_advance_to_commit_phase()`, SQLite transaction ghi `pending_proposals` + `height_locks` + `own_votes` (hoặc `certificates` + `own_votes` cho `COMMIT`) phải commit xong **trước** khi gọi `transport.broadcast_vote(...)`, và không bao giờ giữ lock/transaction SQLite qua `await` HTTP.
4. **Kiểm tra toàn vẹn phục hồi lúc khởi động (`ConsensusEngine.start()` & `_validate_recovery_state()`):** Khi restart, node kiểm tra lại toàn bộ chữ ký, `prev_hash`, `node_id` và sự khớp nhau giữa `pending_proposal`, `height_locks`, `own_prepare_vote`, `prepared_certificate`, `own_commit_vote`. Bất kỳ sai lệch/tamper nào đều đẩy node vào **`SAFETY_HALT`** (`503 NODE_HALTED`) trước khi phát một byte nào ra mạng.
5. **Tuần tự hóa xử lý đồng thời (`ingress.py`):** `ConsensusPeerIngress` bảo vệ mọi callback (`handle_propose`, `handle_vote`, `handle_finalized`, `handle_timer`, `handle_fetched_proposal`) bằng `threading.RLock`, phối hợp với khóa ghi SQLite `PRIMARY KEY` ở tầng lưu trữ (`T29`).

---

## 3. Thiết kế máy trạng thái và cài đặt thực tế (`src/consensus/`)

Đặc tả chi tiết nằm tại [protocol.md](../protocol.md) và [consensus-state-machine.md](../consensus-state-machine.md).

### 3.1. Sơ đồ chuyển dịch trạng thái (khớp `ConsensusState` thực tế)

```mermaid
stateDiagram-v2
    [*] --> INITIALIZING
    INITIALIZING --> WAIT_PROPOSAL: Dữ liệu hợp lệ, chưa có own vote
    INITIALIZING --> PREPARING: Phục hồi own PREPARE hợp lệ (retransmit)
    INITIALIZING --> COMMITTING: Phục hồi own COMMIT hợp lệ (retransmit)
    INITIALIZING --> SAFETY_HALT: Dữ liệu phục hồi hỏng hoặc mâu thuẫn lock/vote

    WAIT_PROPOSAL --> VALIDATING_PROPOSAL: on_proposal (leader ký, đúng target_height)
    WAIT_PROPOSAL --> LEADER_UNAVAILABLE: PROPOSAL_TIMEOUT (5s) -> REQ_PROPOSAL
    WAIT_PROPOSAL --> WAIT_PROPOSAL: Phiếu đến sớm -> EarlyVoteBuffer (max 50) & REQ_PROPOSAL
    LEADER_UNAVAILABLE --> VALIDATING_PROPOSAL: Nhận proposal hợp lệ

    VALIDATING_PROPOSAL --> WAIT_PROPOSAL: Lỗi block/chữ ký/state_hash
    VALIDATING_PROPOSAL --> PREPARING: Persist Lock + Own PREPARE -> Broadcast PREPARE

    PREPARING --> PREPARING: on_vote(PREPARE) / PREPARE_TIMEOUT & retry < 5
    PREPARING --> STALLED: Hết 5 fast retry PREPARE -> Slow Probe (10s +/- 2s)
    PREPARING --> PREPARED: Đạt 3 PREPARE hợp lệ -> build PreparedCertificate

    PREPARED --> COMMITTING: Persist PreparedCert + Own COMMIT -> Broadcast COMMIT

    COMMITTING --> COMMITTING: on_vote(COMMIT) / COMMIT_TIMEOUT & retry < 5
    COMMITTING --> STALLED: Hết 5 fast retry COMMIT -> Slow Probe (10s +/- 2s)
    COMMITTING --> DECIDED: Đạt 3 COMMIT hợp lệ -> Atomic DB commit

    STALLED --> PREPARED: Nhận đủ 3 PREPARE sau nối mạng
    STALLED --> DECIDED: Nhận đủ 3 COMMIT sau nối mạng
    STALLED --> STALLED: STALLED_PROBE -> phát lại kép PREPARE + COMMIT

    WAIT_PROPOSAL --> DECIDED: on_finalized (Fast-path kiểm đủ proof + execute)
    PREPARING --> DECIDED: on_finalized (Fast-path)
    COMMITTING --> DECIDED: on_finalized (Fast-path)
    STALLED --> DECIDED: on_finalized (Fast-path)

    DECIDED --> WAIT_PROPOSAL: advance_to_next_height (committed_height++, clear locks)
    DECIDED --> SAFETY_HALT: CONFLICTING_FINALIZED ở height đã chốt
```

### 3.2. Bố cục mã nguồn `src/consensus/`

| File | Trách nhiệm chính trong cài đặt thực tế |
|---|---|
| `src/consensus/types.py` | Định nghĩa 11 trạng thái `ConsensusState` (gồm `SAFETY_HALT`), `ConsensusChainContext`, `ConsensusRuntimeConfig`, `EquivocationEvidence`, `ProposalEquivocationEvidence`, `ConsensusTraceEvent`, và các Port (`ConsensusStoragePort`, `ConsensusTransportPort`) |
| `src/consensus/_wire.py`, `verification.py` | `canonical_bytes`, `sha256_hex`, `context_signing_bytes`, `verify_proposal`, `verify_vote`, `build_certificate`, `verify_certificate` |
| `src/consensus/votes.py` | `VoteSet` (tách `seen_votes`, `quorum_votes`, `equivocation_evidence` độc lập thứ tự `A→B` / `B→A`) và `EarlyVoteBuffer` (giới hạn 50 phiếu, tối đa 2 hash/(sender, phase)) |
| `src/consensus/engine.py` | `ConsensusEngine`: máy trạng thái tuần tự, persist-before-send, fast-path `on_finalized`, timeout/retry/slow-probe, `ProposalEquivocationEvidence`, `_validate_recovery_state()`, `enter_safety_halt()` / `enter_syncing()` / `exit_syncing()` / `rearm_active_timer()`, và truy vết raw log `consensus_trace` + `get_message_counts()` |
| `src/consensus/core_adapter.py`, `storage_adapter.py` | Chuyển đổi thuần `src/core` (`CoreBlockValidatorAdapter`, `build_v1_block`, `execute_v1_block`) và `SqliteConsensusStorageAdapter` ánh xạ lỗi SQLite (`STORAGE_BUSY` → 503, `NODE_HALTED` → 503) |
| `src/consensus/network_adapter.py`, `ingress.py` | `AsyncConsensusTransportAdapter` (fan-out bất đồng bộ tới 3 peer, khử trùng `request_proposal`, log `consensus_dispatch` & `get_dispatch_counts()`) và `ConsensusPeerIngress` (`RLock`) |
| `src/consensus/observation.py`, `service.py` | Dựng DTO `NodeStatus`, `RoundStatus`, `ConsensusView` và ghép `ConsensusNodeService` dùng chung cho runtime/tests |

---

## 4. Phân tích Message Count theo pha và đối chiếu log thô (W5)

### 4.1. Công thức số lượng thông điệp lý thuyết (1 block, không retry)
Gọi $n_{\text{total}} = 4$ là số validator trong genesis (mỗi node gửi broadcast tới $n_{\text{total}} - 1 = 3$ peer) và $N_{\text{on}} \in \{3, 4\}$ là số validator đang online. Khi mạng không chia cắt và không kích hoạt fast-path sớm:

- **Pha `PROPOSE`:** Duy nhất leader phát $1$ lượt $\Rightarrow$ $3$ HTTP request gửi đi, $N_{\text{on}} - 1$ request đến đích.
- **Pha `PREPARE`:** Mỗi node online phát $1$ lượt $\Rightarrow$ $N_{\text{on}}$ lượt broadcast, $3 N_{\text{on}}$ HTTP request gửi đi, $N_{\text{on}}(N_{\text{on}} - 1)$ request đến đích.
- **Pha `COMMIT`:** Mỗi node online sau khi đạt `PreparedCertificate` phát $1$ lượt $\Rightarrow$ thông thường $N_{\text{on}}$ lượt broadcast ($3 N_{\text{on}}$ gửi đi); nếu một follower chậm hơn nhận `FinalizedBlock` (fast-path) khi đang ở `PREPARING` thì nó bỏ qua pha `COMMIT`, nên số node phát `COMMIT` nằm trong $[q, N_{\text{on}}]$.
- **Thông báo `FINALIZED`:** Mỗi node khi vào `_finalize_round()` phát $1$ lượt $\Rightarrow$ $N_{\text{on}}$ lượt broadcast ($3 N_{\text{on}}$ gửi đi, $N_{\text{on}}(N_{\text{on}} - 1)$ đến đích).
- **Tổng hợp 1 block bình thường ($n_{\text{total}} = N_{\text{on}} = 4$):**
  $$M_{\text{sent}} = 3 + 12 + 12 + 12 = 39 \text{ HTTP peer requests} \quad (M_{\text{received}} = 39)$$
  Khi 1 follower offline ($N_{\text{on}} = 3$): $M_{\text{sent}} = 3 + 9 + 9 + 9 = 30$ lượt gửi (vì 3 node online vẫn thử gửi tới `node4`), nhưng chỉ $M_{\text{received}} = 2 + 6 + 6 + 6 = 20$ request tới được peer online; chênh lệch $10$ request khớp đúng $1$ `PROPOSE` + $3$ `PREPARE` + $3$ `COMMIT` + $3$ `FINALIZED` gửi thất bại tới `node4`.

### 4.2. Cơ chế đối chiếu 3 lớp với log thô
Script phân tích [experiments/consensus_analysis.py](../../experiments/consensus_analysis.py) đối chiếu trực tiếp 3 nguồn độc lập trong cùng một lần chạy:
1. **Engine raw trace (`src.consensus.engine` · `consensus_trace`):** Ghi từng sự kiện `OUT` (`PROPOSE`, `PREPARE`, `COMMIT`, `FINALIZED`, `REQ_PROPOSAL`, kèm cờ `is_retry`), `IN` (kèm `peer_id`, `outcome`, `reason`) và `STATE` (`PREPARING`, `PREPARED`, `COMMITTING`, `DECIDED`, `LEADER_UNAVAILABLE`, `STALLED`, `SAFETY_HALT`) — không bị mất khi chuyển height như `VoteEventRecord` trong RAM.
2. **Transport dispatch raw log (`src.consensus.network_adapter` · `consensus_dispatch`):** Ghi từng HTTP request rời `AsyncConsensusTransportAdapter` tới từng `peer_id`, kèm `sent_bytes`, `received_bytes`, `status_code`, `error_code` và `req_proposal`.
3. **Bộ đếm HTTP `GET /metrics` (`PeerCounters`):** Đối chiếu khớp từng node và từng loại thông điệp:
   - `metrics.sent == count(consensus_dispatch) == 3 * count(consensus_trace OUT)`
   - `metrics.retry_sent == count(consensus_dispatch is_retry=True) == 3 * count(consensus_trace OUT is_retry=True)`
   - `metrics.sent_bytes == sum(consensus_dispatch.sent_bytes)`
   - `metrics.received == count(consensus_trace IN với peer_id=None)` (tương ứng đúng các request đi qua route `/peer/*`, tách biệt với self-proposal cục bộ trên leader và kéo proposal qua `GET /consensus/proposal`).

### 4.3. Kết quả đo thực tế và đối chiếu trên commit `9fa5b2c` (+ W5 trace)

Toàn bộ dữ liệu thô, `message_counts.csv`, `timeline.csv`, `raw_events.jsonl` và `summary.json` đã được xuất tái lập tại [experiments/runs/w5-consensus-analysis/](../../experiments/runs/w5-consensus-analysis/summary.json) (môi trường: Python `3.13.2`, Windows 11, 12 CPU, chạy in-process ASGI + SQLite WAL).

#### Bảng A · Thực nghiệm 4 node thật (SQLite WAL + FastAPI/HTTPX + `GET /metrics`)

| Kịch bản | Seed | Giao dịch / Fault | Height chốt (`n1..n4`) | `sent` / `received` / `retry` | Tổng bytes gửi | `REQ_PROPOSAL` (out / dispatch) | Consensus latency (ms) | Khớp log thô / Fork |
|---|---|---|---|---:|---:|---:|---:|:---:|
| `L1_normal_1tx` | 5101 | 1 tx, delay 0 ms | `1, 1, 1, 1` | `39 / 39 / 0` | 35,409 | `0 / 0` | 232.566 | **Khớp** / 0 fork |
| `L2_normal_batch10` | 5102 | 10 tx trong 1 block | `1, 1, 1, 1` | `39 / 39 / 0` | 108,378 | `0 / 0` | 166.226 | **Khớp** / 0 fork |
| `L3_delay_100ms` | 5103 | 1 tx, delay `80–120 ms` | `1, 1, 1, 1` | `39 / 39 / 0` | 35,490 | `2 / 2` | 423.254 | **Khớp** / 0 fork |
| `L4_follower_offline` | 5104 | `node4` offline | `1, 1, 1, 0` | `30 / 20 / 0` | 27,939 | `0 / 0` | 127.605 | **Khớp** / 0 fork |
| `L5_follower_equivocation` | 5105 | `node4` ký 2 `PREPARE` trước `PROPOSE` | `1, 1, 1, 1` | `39 / 42 / 0` | 36,300 | `3 / 2` | 169.156 | **Khớp** / 0 fork |
| `L6_leader_offline_stall` | 5106 | `node1` offline (`PROPOSAL_TIMEOUT=0.18s`) | `0, 0, 0, 0` | `0 / 0 / 0` | 0 | `6 / 6` | — *(Stall)* | **Khớp** / 0 fork |
| `L7_partition_2_2_heal` | 5107 | Partition `2–2` → `STALLED` → nối lại | `1, 1, 1, 1` | `93 / 79 / 54` | 54,453 | `8 / 7` | 1360.635 | **Khớp** / 0 fork |

Nhận xét đối chiếu từ số liệu thực tế:
- **Hiệu quả gom lô (`L1` vs `L2`):** Khi tăng batch từ `1` lên `10` giao dịch, tổng số thông điệp đồng thuận **giữ nguyên 39** (`39` → `3.9` message/tx, giảm 10 lần overhead thông điệp), trong khi `sent_bytes` chỉ tăng khoảng `3.06×` (`35,409 B` → `108,378 B`) vì các phiếu `PREPARE`/`COMMIT` không mang thân giao dịch (~333 B/phiếu ở `L1`, ~337 B/phiếu ở `L2`).
- **Tác động trễ mạng & đảo thứ tự (`L3`):** Khi trễ `80–120 ms`, hai phiếu `PREPARE` tới sớm trước `PROPOSE` làm phát sinh `2` lần kéo `REQ_PROPOSAL` (`GET /consensus/proposal`), không ảnh hưởng số lượng `sent/received` (`39/39`) và latency tăng lên `423.254 ms` (tương ứng khoảng 3–4 bước trễ tuần tự qua `PROPOSE` → `PREPARE` → `COMMIT` → `FINALIZED`).
- **Equivocation tăng đúng 3 inbound (`L5`):** 3 phiếu `PREPARE` sai hash do `node4` tiêm trước `PROPOSE` tạo thêm đúng `3` lượt nhận (`42` so với `39`), kích hoạt `3` yêu cầu `REQ_PROPOSAL` được `AsyncConsensusTransportAdapter` khử trùng còn `2` lượt HTTP `GET /consensus/proposal` thật (`req_proposal_dispatched = 2`), trong khi số lượng gửi đi không đổi (`39`) và cả 3 node trung thực vẫn chốt sạch.
- **Chi phí retry khi partition 2–2 hồi phục (`L7`):** `{node1, node2}` phát fast retry và slow probe tạo ra `54` lượt `retry_sent` (gồm `9` `PREPARE` retry + `9` `COMMIT` retry trên mỗi node `node1, node2`, cộng `9` `PREPARE` retry trên mỗi node `node3, node4` khi `node3, node4` mới chỉ nhận `PROPOSE` qua `REQ_PROPOSAL` sau lúc nối lại), nâng tổng `sent` lên `93` và `received` lên `79` (14 gói rơi khi đang cắt mạng). Từng con số khớp 100% với `message_counts.csv` và `raw_events.jsonl`.

#### Bảng B · Tổng hợp kịch bản Simulation tất định (`SimulationCluster`, seed `4101..4108`)

| Kịch bản (`Seed`) | Height chốt | `delivered` (`PROPOSE / PREPARE / COMMIT / FINALIZED / REQ_PROPOSAL`) | `retry_sent` | Kết quả & trạng thái cuối |
|---|---|---|---|---|
| `S1_normal_1block` (`4101`) | `1, 1, 1, 1` | `5 / 12 / 12 / 12 / 2` | `0` | Chốt 1 block (`67.517 ms` sim), 0 fork |
| `S2_normal_5blocks` (`4102`) | `5, 5, 5, 5` | `22 / 60 / 60 / 60 / 7` | `0` | Tuyến tính đúng $5 \times 12 = 60$ cho `PREPARE/COMMIT/FINALIZED`, 0 fork |
| `S3_delay_100_300ms` (`4103`) | `1, 1, 1, 1` | `6 / 12 / 12 / 12 / 3` | `0` | Trễ lớn gây 3 `REQ_PROPOSAL` (`597.365 ms` sim), chốt bình thường |
| `S4_follower_offline` (`4104`) | `1, 1, 1, 0` | `4 / 6 / 6 / 6 / 2` | `0` | 3 node online chốt (`78.719 ms` sim), đúng công thức $3 \times 2 = 6$ |
| `S5_partition_2_2_heal` (`4105`) | `1, 1, 1, 1` | `3 / 39 / 45 / 12 / 4` | `PREPARE: 25, COMMIT: 11` | Cả 4 node vào `STALLED` lúc cắt mạng, hồi phục sau khi nối (`40.307s` sim) |
| `S6_follower_equivocation` (`4106`) | `1, 1, 1, 1` | `6 / 15 / 12 / 12 / 3` | `0` | Loại `node4`, 3 honest chốt (`62.668 ms` sim) |
| `S7_leader_offline_stall` (`4107`) | `0, 0, 0, 0` | `0 / 0 / 0 / 0 / 0` *(6 `REQ_PROPOSAL` bị drop)* | `0` | `node2..4` giữ `LEADER_UNAVAILABLE`, không tự bầu leader |
| `S8_leader_equivocation_split` (`4108`) | `0, 0, 0, 0` | `4 / 72 / 0 / 0 / 0` | `PREPARE: 20` | Cả 4 node khóa chéo 2–2 và vào `STALLED`, `COMMIT = 0`, 0 fork |

### 4.4. Đối chiếu số liệu W5 trên cụm 4 tiến trình thật (`experiments/runs/w5-main/`)

Bộ thực nghiệm chính thức `w5-main` của TV4 ([evaluation.md](evaluation.md), commit `7354c8d`, 27 lượt chạy trên 4 tiến trình Uvicorn + SQLite WAL, kiểm toán độc lập bởi `scripts/w5_report.py`) củng cố trực tiếp mô hình message count và cơ chế safety/liveness của `src/consensus/`:

- **Gom lô (`b1` vs `b10` vs `b50`):** Ở `b1` (1 tx/block), mỗi giao dịch đều phải trả trọn 39 HTTP requests + 3 bước fsync SQLite (`persist_prepare`, `persist_commit`, `apply_committed_block`) nên nghẽn ở `1.92 TPS` (`267/360` unfinished). Tăng batch lên `b10`/`b50` đạt `9.17`/`9.00 TPS` (`commit_ratio = 1.0`) và giảm số vòng đồng thuận (`231` xuống `204 PROPOSE`), khớp nhận định tách overhead cố định của mỗi vòng đồng thuận ở Mục 4.1–4.3.
- **Độ trễ mạng (`delay100` vs `delay300`):** Với `delay100`, hệ thống giữ `commit_ratio = 1.0` (`8.25 TPS`, ít vòng `PROPOSE` hơn vì nhiều giao dịch gom chung trong khi chờ). Khi lên `delay300`, `consensus_p95` (`2425 ms`) vượt ngưỡng `prepare_timeout_s = 1 s`, kích hoạt `12` lượt `PREPARE` retry trên 3 lượt và hạ thông lượng xuống `5.08 TPS` (`commit_ratio = 0.758`).
- **Mất 1 follower & phân mảnh 3–1 (`offline`, `split31`):** Nhóm 3 validator có leader (`node1..3`) duy trì quorum 3/4 với thông lượng `9.25` / `9.42 TPS` (`commit_ratio = 1.0`), và sau khi `node4` nối lại thì đồng bộ tuần tự qua `BlockSyncManager` (trung vị `2.28 s` / `4.21 s`) với `0 fork / 0 state_divergence`.
- **Phân mảnh 2–2 (`split22`):** Trong cửa sổ phân mảnh `17 s`, cả hai phía chỉ có `2` node (< quorum 3): ghi nhận `0` giao dịch chốt, `0` thông điệp `COMMIT`, `9` `PROPOSE` và `261` lượt `PREPARE` retry/probe. Sau khi nối lại mạng, Slow Probe giúp thoát `STALLED` để chốt block đầu tiên (`warmup + 1`) sau trung vị `970 ms` (và xả hết 120 tx trong `~6.0–8.5 s`), đạt `0 fork / 0 divergence`.
- **Thông điệp lặp (`duplicate`):** Khi `node4` nhân đôi 100% gói `PREPARE` và `COMMIT` gửi ra (`1110` so với `924–927`), `VoteSet` khử trùng theo `sender_id` giữ `commit_ratio = 1.0` và `0 fork`, chỉ giảm nhẹ thông lượng từ `9.17` xuống `7.75 TPS` do chi phí HTTP/Ed25519 bổ sung.

---

## 5. Bằng chứng kiểm thử (`T08`, `T10–T17`, `T19`, `T22`, `T29`, W5 & W6)

Toàn bộ các ca kiểm thử thuộc phạm vi TV2 đã có trên `main` (`4fb4547`) cùng bộ kiểm chứng trace/demo W5–W6:

| Mã test | Nội dung kiểm chứng | Nguồn bằng chứng (file test thật) |
|---|---|---|
| **T08** | Proposal sai `prev_hash`, sai `height` hoặc sai proposer bị từ chối, không tạo `PREPARE` | `tests/simulation/test_consensus_simulation.py` |
| **T10** | Chỉ 2 `PREPARE` hoặc 2 `COMMIT` không chốt; certificate `< 3` chữ ký bị loại | `tests/simulation/test_consensus_simulation.py`, `tests/simulation/test_wire_fixture_verification.py` |
| **T11** | 3 `COMMIT` hợp lệ tạo `CommitCertificate`, chốt tối đa 1 lần, 4 tiến trình thật đồng nhất | `tests/integration/test_consensus_three_phase_real.py`, `tests/integration/test_four_node_e2e.py` |
| **T12** | 1 sender phát lặp 100 bản cùng phiếu chỉ tính 1 danh tính trong `VoteSet` | `tests/simulation/test_consensus_simulation.py` |
| **T13** | Sender ngoài genesis hoặc chữ ký Ed25519 sai bị bác bỏ, không tăng quorum | `tests/simulation/test_consensus_simulation.py`, `tests/simulation/test_wire_fixture_verification.py` |
| **T14** | Trộn `PREPARE`/`COMMIT`, sai `height`/`chain_id`/`view`/`protocol_version` bị bác bỏ | `tests/simulation/test_consensus_simulation.py`, `tests/simulation/test_wire_fixture_verification.py` |
| **T15** | Phiếu `PREPARE`/`COMMIT` tới sớm hoặc đảo thứ tự được buffer có giới hạn, kéo proposal và không chốt sớm | `tests/simulation/test_consensus_simulation.py`, `tests/fault/test_consensus_equivocation_and_split_vote.py` |
| **T16** | Leader gửi 2 proposal cạnh tranh → lưu `ProposalEquivocationEvidence`, khóa chặt 2–2 và stall an toàn | `tests/simulation/test_consensus_simulation.py`, `tests/fault/test_consensus_equivocation_and_split_vote.py` |
| **T17** | Follower double-sign theo cả thứ tự `A→B` và `B→A` (trong `PREPARE`, `COMMIT`, early buffer) → lưu `consensus_equivocations`, loại khỏi quorum; nếu thêm 1 node offline thì stall an toàn | `tests/simulation/test_consensus_simulation.py`, `tests/fault/test_consensus_equivocation_and_split_vote.py` |
| **T19** | Tắt leader cố định → `LEADER_UNAVAILABLE`, từ chối proposal giả từ follower (`422 UNAUTHORIZED_VALIDATOR`), phục hồi khi leader quay lại | `tests/simulation/test_consensus_simulation.py`, `tests/fault/test_consensus_leader_fault_and_recovery.py` |
| **T22** | Crash sau `persist_prepare` / sau `persist_commit` trước broadcast → restart phát lại đúng byte/chữ ký cũ (`is_retry=True`); recovery bị tamper → `SAFETY_HALT` (`503 NODE_HALTED`) | `tests/simulation/test_consensus_simulation.py`, `tests/fault/test_consensus_leader_fault_and_recovery.py` |
| **T29** | Barrier race đồng thời trên `ConsensusPeerIngress`, `ConsensusNodeService` và `SqliteConsensusStorageAdapter` → đúng 1 lock/own vote, bên thua nhận `409` | `tests/fault/test_consensus_race_and_reproducibility.py` |
| **W5 Trace & Analysis** | Truy vết raw log (`consensus_trace`, `consensus_dispatch`), đếm `REQ_PROPOSAL` và đối chiếu khớp `GET /metrics` across `S1–S8` và `L1–L7` | `tests/unit/test_consensus_trace.py`, `tests/unit/test_consensus_analysis.py`, `experiments/consensus_analysis.py` |
| **W6 Hardening & Demo** | Truy vết `on_vote` khi `SAFETY_HALT`, đồng bộ `enter_syncing`/`exit_syncing` khôi phục timer khi sync abort (`STORAGE_BUSY`), và demo tái lập chữ ký/log thật cho 2 phiếu chờ → 3 phiếu chốt, 100× duplicate, forged/equivocation, leader offline/split-vote | `tests/unit/test_consensus_trace.py`, `tests/integration/test_w6_consensus_demo.py`, `scripts/w6_consensus_demo.py`, [w6-consensus-demo.md](../demo/w6-consensus-demo.md) |

Lệnh tái hiện toàn bộ phần đồng thuận, phân tích W5 và demo W6:
```powershell
.\.venv\Scripts\python.exe -m pytest tests/unit/test_consensus_trace.py tests/unit/test_consensus_analysis.py tests/simulation tests/fault/test_consensus_equivocation_and_split_vote.py tests/fault/test_consensus_leader_fault_and_recovery.py tests/fault/test_consensus_race_and_reproducibility.py tests/integration/test_consensus_three_phase_real.py tests/integration/test_w6_consensus_demo.py -v
.\.venv\Scripts\python.exe experiments/consensus_analysis.py
.\.venv\Scripts\python.exe scripts/w6_consensus_demo.py --seed 6101
```

---

## 6. Giới hạn hiện tại và hướng mở rộng

1. **Leader cố định (`node1`):** Bản lõi không có `VIEW-CHANGE` hay `NEW-VIEW`. Khi `node1` ngừng hoạt động dài hạn (`T19`/`L6`), hoặc khi `node1` equivocate chia 4 node thành 2–2 (`T16`/`S8`), hệ thống dừng tiến triển tại `height` đó để bảo toàn safety; mọi kết luận trong báo cáo **không** khẳng định khả năng tự phục hồi leader của PBFT đầy đủ.
2. **Ngưỡng Byzantine ($f \le 1$):** Với $n = 4, q = 3$, nếu có $\ge 2$ validator đồng thời có hành vi Byzantine hoặc thông đồng ký hai giá trị khác nhau, giả định giao quorum bị phá vỡ; hệ thống chỉ bảo đảm BFT trong phạm vi $f \le 1$.
3. **Phạm vi môi trường đo W5:** Thực nghiệm trong chương này chạy 4 node trên cùng một máy (in-process ASGI + SQLite WAL và `SimulationCluster`) nhằm tách bạch overhead giao thức và đối chiếu chính xác message count với log thô; chưa phản ánh độ trễ vật lý NIC/LAN nhiều máy.
4. **Hướng mở rộng (W7–W8 nếu nâng cấp):** Nếu mở rộng đổi leader an toàn theo [kế hoạch mục 18](../ke-hoach.md#18-mở-rộng-đổi-leader-an-toàn), cần bổ sung giao thức `VIEW-CHANGE` / `NEW-VIEW` mang bằng chứng `PreparedCertificate` / lock cao nhất, lưu bền vững `view` trước khi gửi, và kiểm thử đối kháng leader mới Byzantine thay vì chỉ tăng chỉ số `leader_id` khi timeout.

---

## 7. Rà soát claim báo cáo, slide & cổng nghiệm thu TV2-W6

### 7.1. Kết quả rà soát liên chương từ góc độ đồng thuận (TV2 Review)

| Tài liệu / hạng mục | Phạm vi kiểm tra | Kết quả rà soát |
|---|---|---|
| [core.md](core.md) | Ranh giới mempool (`202` không sửa số dư), replay `state_hash`, khóa `view=0` & domain `TX`/`PROPOSE`/`PREPARE`/`COMMIT` | **Khớp mã nguồn** (`src/core` không tự xác nhận finality) |
| [deployment.md](deployment.md) | Thứ tự khóa (`consensus.lock -> _tx_coord_lock -> mempool._lock`), persist-before-send, không tin longest chain khi sync, `SAFETY_HALT` không tự xóa DB | **Khớp mã nguồn** (`src/network/sync.py`, `src/storage/repository.py`) |
| [dashboard.md](dashboard.md) | Phân biệt `accepted` vs `committed`, `STALLED` đọc từ node, 2 node có thể giữ 2 tập 3/4 signer hợp lệ khác nhau, không dùng chu kỳ polling làm latency | **Khớp đặc tả** (`frontend/src/App.jsx`, `observation.js`) |
| [evaluation.md](evaluation.md) | Tách `committed_window` vs `final_committed`, phạm vi `split22` (`970* ms` block đầu vs `6.0–8.5 s` drain), phạm vi `E5` (`duplicate` vs `T13`/`T16`/`T17`), `0 fork` trong $n=4, f \le 1$ | **Khớp dữ liệu** (`experiments/runs/w5-main/`, `scripts/w5_report.py`) |

### 7.2. Quy tắc bắt buộc cho Slide & Tổng duyệt W6

- **Định vị đúng giao thức:** Ghi rõ **giao thức ba pha lấy cảm hứng từ PBFT (PBFT-inspired)** với **leader cố định (`node1`, `view = 0`)**; **không** gọi là PBFT đầy đủ và **không** trình bày là có tự động đổi leader (`VIEW-CHANGE`).
- **Trình bày đúng giới hạn liveness & mô hình lỗi:** Nêu rõ hệ thống chịu được tối đa $f = 1$ follower lỗi dừng hoặc Byzantine khi `node1` hoạt động; nếu `node1` sập (`T19`), `node1` gửi 2 proposal chia phiếu 2–2 (`T16`), hoặc mạng chia 2–2 (`T20`), hệ thống dừng tiến triển an toàn (`LEADER_UNAVAILABLE`/`STALLED`) để giữ safety.
- **Trạng thái cổng W6 toàn nhóm:** Phần kỹ thuật, demo tái lập và tài liệu vấn đáp của TV2 ([w6-consensus-demo.md](../demo/w6-consensus-demo.md)) đã sẵn sàng; các đầu việc ghép chương tổng hợp (`Chương 1, 2, 3, 6, Phụ lục` theo [outline.md](outline.md)), slide bảo vệ, video dự phòng, kiểm tra máy sạch thứ hai và 2 lần tổng duyệt tiếp tục phối hợp theo cổng nghiệm thu chung của nhóm (`TV4-W6`).
