# Báo cáo Tổng hợp Đồ án: BlockChain MiniVoting

**Môn học:** Chuỗi khối và Công nghệ Sổ cái Phân tán  
**Nhóm thực hiện:** Nhóm 4 thành viên (`@CaoDucDao`, `@germnguyen`, `@pvduc05`, `@DaoNgocDinh`)  
**Repository:** https://github.com/DaoNgocDinh/BlockChain_MiniVoting  
**Mốc mã nguồn tổng hợp:** `main` (`4fb4547` — đã hợp nhất đầy đủ W1–W5 của cả 4 thành viên)

> Tài liệu này tổng hợp 6 chương + Phụ lục theo mục 20.1 của [kế hoạch gốc](../ke-hoach.md) và [khung báo cáo](outline.md), liên kết trực tiếp đến các chương chuyên sâu của từng thành viên, bằng chứng kiểm thử và dữ liệu thực nghiệm thô.

---

## Chương 1. Giới thiệu

### 1.1 Bài toán và mục tiêu
Đồ án xây dựng **BlockChain MiniVoting** — một hệ thống blockchain có cấp quyền (*permissioned blockchain*) gồm **4 validator cố định** (`node1..node4`), xử lý giao dịch chuyển coin giả lập có chữ ký số và đạt đồng thuận chốt khối theo giao thức ba pha lấy cảm hứng từ PBFT (**PROPOSE → PREPARE → COMMIT**) với ngưỡng chốt cố định **$q = 3/4$** chữ ký `COMMIT` hợp lệ từ các validator khác nhau.

Mục tiêu cốt lõi của đồ án:
1. Tự cài đặt hoàn chỉnh luồng **Giao dịch có chữ ký → Mempool → Đồng thuận 3 pha → CommitCertificate 3/4 → Ghi sổ cái SQLite nguyên tử → Đồng bộ/Phục hồi** trên 4 tiến trình hệ điều hành độc lập.
2. Cưỡng chế và kiểm chứng thực nghiệm các bất biến an toàn (**Safety**): không fork, không tiêu đúp (*double-spending*), không đếm trùng phiếu theo danh tính, không quên khóa/phiếu sau restart (*persist-before-send*) và phát hiện sửa dữ liệu cục bộ (*tamper → `SAFETY_HALT`*).
3. Trình bày trung thực phạm vi và giới hạn: *voting* là bỏ phiếu xác nhận block giữa các validator (không phải ứng dụng bầu cử người dùng); bản lõi dùng **leader cố định (`node1`, `view = 0`)** và **không phải PBFT đầy đủ** (không cài View Change).

### 1.2 Phân công nhóm 4 người
Chi tiết phân công nằm tại [docs/phan-cong.md](../phan-cong.md) và [docs/backlog.md](../backlog.md):

| Thành viên | GitHub | Phụ trách chính | Chương báo cáo nguồn |
|---|---|---|---|
| **TV1** | `@CaoDucDao` | Lõi blockchain (`src/core`), canonical bytes, chữ ký, thực thi, mempool, ví CLI, workload/recovery | [docs/report/core.md](core.md) |
| **TV2** | `@germnguyen` | Đặc tả & engine đồng thuận (`src/consensus`), certificate, lock, simulation, phân tích message count | [docs/report/consensus.md](consensus.md) |
| **TV3** | `@pvduc05` | Mạng, API v1, SQLite (`src/network`, `src/storage`, `src/api`), sync, fault injector, script vận hành | [docs/report/deployment.md](deployment.md) |
| **TV4 (Nhóm trưởng)** | `@DaoNgocDinh` | Dashboard (`frontend`), ma trận test T01–T30, thực nghiệm W5 (`experiments`), tổng hợp báo cáo/slide/demo | [docs/report/dashboard.md](dashboard.md), [evaluation.md](evaluation.md) |

---

## Chương 2. Cơ sở lý thuyết

1. **Blockchain, Hàm băm & Chữ ký số (TV1 — [core.md](core.md)):**
   - Dữ liệu giao dịch, header và ngữ cảnh đồng thuận được tuần tự hóa tất định (**Canonical JSON**: sắp xếp key theo mã Unicode, không khoảng trắng thừa, chặn số thực/bool/key lặp) trước khi băm **SHA-256** (`tx_id`, `tx_list_hash`, `state_hash`, `block_hash`).
   - Xác thực danh tính bằng chữ ký bất đối xứng **Ed25519** kèm **phân tách miền ký** (`MINIVOTING-V1/<domain> || 0x00 || canonical_bytes(...)`) để ngăn tái sử dụng chữ ký giữa các pha `TX`, `PROPOSE`, `PREPARE`, `COMMIT` hoặc khác `chain_id`/`height`.
2. **Replicated State Machine (RSM) & Mô hình lỗi Byzantine (TV2 — [consensus.md](consensus.md)):**
   - Các validator chạy cùng hàm chuyển trạng thái tất định `execute_block()` từ cùng `genesis_hash` theo cùng thứ tự block để duy trì số dư và nonce đồng nhất.
   - Theo định lý BFT ($n \ge 3f + 1$), với $n = 4$ hệ thống chịu tối đa $f = 1$ lỗi Byzantine. Hai tập quorum $Q_1, Q_2$ kích thước $q = 3$ luôn thỏa mãn:
     $$|Q_1 \cap Q_2| \ge 3 + 3 - 4 = 2 \implies \text{ít nhất } 2 - f = 1 \text{ validator trung thực ở phần giao.}$$
   - Kết hợp quy tắc *không ký hai `block_hash` khác nhau cùng `(version, chain_id, height, view=0, phase)`* và lưu khóa bền vững trước khi phát mạng, không thể tồn tại hai `CommitCertificate` xung đột tại cùng một chiều cao.
3. **So sánh ngắn gọn với Raft và PBFT chuẩn:**
   - Khác với **Raft** (chỉ chịu lỗi dừng crash-fault $n = 2f + 1$, không xác minh chữ ký/equivocation), MiniVoting kiểm chứng chữ ký từng validator và chịu tối đa $f = 1$ Byzantine.
   - Khác với **PBFT chuẩn** (Castro & Liskov, 1999) có đủ `VIEW-CHANGE`/`NEW-VIEW` và checkpoint đổi leader, bản lõi MiniVoting cố định leader `node1` (`view = 0`), ưu tiên tuyệt đối Safety và chấp nhận dừng tiến triển (*stall*) khi leader lỗi hoặc chia phiếu 2–2.

---

## Chương 3. Phân tích và thiết kế

1. **Kiến trúc tổng thể 4 tiến trình độc lập ([docs/deployment.md](../deployment.md)):**
   - Bốn tiến trình FastAPI/Uvicorn chạy riêng trên `127.0.0.1:8001–8004` ([config/nodes.json](../../config/nodes.json)). Mỗi node sở hữu riêng `data/nodeX/ledger.sqlite` (WAL + `synchronous=FULL`), `keys/nodeX.key` và log `.run/logs/nodeX.*.log`.
2. **Hợp đồng giao tiếp v1 & Mô hình dây ([docs/api-contract.md](../api-contract.md), [docs/wire-models.md](../wire-models.md), [docs/module-interfaces.md](../module-interfaces.md)):**
   - Chuẩn hóa envelope lỗi `{detail: {code, message}}`, kiểm tra kích thước payload streaming (4 KiB cho tx/vote, 512 KiB cho proposal/finalized), tách bạch endpoint quan sát (`/health`, `/status`, `/transactions`, `/accounts`, `/blocks`, `/consensus/{height}`, `/metrics`) với endpoint giữa validator (`/peer/*`, `/consensus/proposal`, `/consensus/status`).
   - Khóa chéo ngôn ngữ Python–Node.js bằng fixture chung [docs/fixtures/wire-v1.json](../fixtures/wire-v1.json) và script [scripts/verify-wire-v1.mjs](../../scripts/verify-wire-v1.mjs).
3. **Máy trạng thái đồng thuận & Lưu trữ bền vững ([docs/protocol.md](../protocol.md), [docs/consensus-state-machine.md](../consensus-state-machine.md)):**
   - 11 trạng thái nội bộ (`INITIALIZING`, `WAIT_PROPOSAL`, `VALIDATING_PROPOSAL`, `PREPARING`, `PREPARED`, `COMMITTING`, `DECIDED`, `SYNCING`, `LEADER_UNAVAILABLE`, `STALLED`, `SAFETY_HALT`).
   - Schema SQLite 10 bảng cưỡng chế `PRIMARY KEY` chống ghi đè lock/own-vote và áp dụng block nguyên tử trong 1 transaction `BEGIN IMMEDIATE` (không bao giờ giữ khóa DB hay `RLock` qua `await` HTTP).

---

## Chương 4. Cài đặt thực tế theo 4 module

Chi tiết thiết kế cài đặt, luồng xử lý và ví dụ tái hiện của từng thành viên được lưu nguyên vẹn tại 4 chương độc lập:

- **4.1 Lõi Blockchain, Giao dịch & Ví CLI (TV1):** [docs/report/core.md](core.md) — `src/core/` (`primitives`, `canonical`, `keys`, `models`, `genesis`, `signing`, `execution`, `mempool`, `recovery`, `wallet_cli`, `workload`), `scripts/generate-genesis.py`, `scripts/wallet.py`, `scripts/generate-workload.py`.
- **4.2 Engine Đồng thuận, Certificate & Raw Trace (TV2):** [docs/report/consensus.md](consensus.md) — `src/consensus/` (`types`, `_wire`, `verification`, `votes`, `engine`, `core_adapter`, `storage_adapter`, `network_adapter`, `ingress`, `observation`, `service`) và `experiments/consensus_analysis.py`.
- **4.3 Mạng, Lưu trữ SQLite, API & Triển khai (TV3):** [docs/report/deployment.md](deployment.md) — `src/network/`, `src/storage/`, `src/api/`, `scripts/{start,status,stop}-all-nodes.ps1`, `node-process-lib.ps1`, `collect-env-metadata.py`.
- **4.4 Dashboard Quan sát & Điều phối Kiểm thử (TV4):** [docs/report/dashboard.md](dashboard.md) — `frontend/` (React + Vite 6 màn hình tách rõ dữ liệu thật vs mock, không giữ khóa validator, chỉ báo `Đã chốt` khi tra cứu HTTP 200 trả `committed` kèm tọa độ block).

---

## Chương 5. Kiểm thử và thực nghiệm đánh giá

### 5.1 Kiểm thử đúng đắn (W1–W6)
Xem đầy đủ tại [docs/report/test-report.md](test-report.md) và [docs/test-matrix.md](../test-matrix.md):
- Toàn bộ **30/30 kịch bản bắt buộc `T01–T30`** đạt **Pass** với bằng chứng lưu trữ công khai tại [docs/demo/w4-evidence/](../demo/w4-evidence/).
- Bộ kiểm thử tự động trên `main` (`4fb4547`) đạt **466 passed, 2 skipped (opt-in), 0 failed** (Python) và **16/16 passed** (Frontend), `ruff` 99/99 file sạch, `verify-wire-v1.mjs` đạt.

### 5.2 Thực nghiệm hiệu năng và chịu lỗi trên 4 validator thật (W5)
Xem phân tích chi tiết, bảng số liệu đầy đủ và 2 biểu đồ SVG tại [docs/report/evaluation.md](evaluation.md) (dữ liệu thô tại [experiments/runs/w5-main/](../../experiments/runs/w5-main/), commit đo `7354c8d`, `dirty: false`, 9 cấu hình × 3 lượt = **27 lượt / 3.240 giao dịch**):

- **An toàn tuyệt đối trong mọi cấu hình:** `0` fork, `0` state divergence, `0` lỗi hệ thống, 100% hội tụ cả 4 sổ cái sau khi kiểm toán trực tiếp 4 file SQLite và replay từ genesis.
- **Tác động của batching (`E1`):** `b1` (1 tx/block) nghẽn ở **1.92 TPS** (`p95 = 12.18 s`, 267/360 unfinished); `b10` đạt **9.17 TPS** (`p95 = 3.34 s`, `commit_ratio = 1.0`); `b50` đạt **9.00 TPS** (`p95 = 2.95 s`, `retry = 0`).
- **Tác động độ trễ mạng (`E2`):** `delay100` đạt **8.25 TPS** (`p95 = 4.28 s`); `delay300` tụt còn **5.08 TPS** (`p95 = 11.70 s`, `commit_ratio = 0.758`).
- **Chịu lỗi & phân mảnh (`E3–E5`):** `offline` (tắt `node4`) giữ **9.25 TPS**, catch-up sau khởi động lại **2.28 s**; `split31` giữ **9.42 TPS**, catch-up **4.21 s**; `split22` chốt **0 block / 0 COMMIT** trong pha chia cắt và thoát `STALLED` sau **970 ms** khi nối mạng; `duplicate` lọc sạch phiếu lặp, giữ `commit_ratio = 1.0` (**7.75 TPS**).
- **Đối chiếu 3 lớp message count (TV2 — [consensus.md](consensus.md)):** Công thức `39` HTTP peer request/block bình thường (`30 sent / 20 received` khi 1 follower offline) khớp 100% với `consensus_trace`, `consensus_dispatch` và `GET /metrics`.

---

## Chương 6. Kết luận, giới hạn và hướng mở rộng

### 6.1 Kết quả đạt được
Hệ thống đã hoàn thành trọn vẹn phạm vi bản lõi 6 tuần: 4 tiến trình validator thật tách biệt khóa và SQLite, giao dịch Ed25519 + canonical serialization, đồng thuận 3 pha với `CommitCertificate` 3/4, persist-before-send, đồng bộ có xác minh chứng cứ, phát hiện tamper (`SAFETY_HALT`), dashboard quan sát trực tiếp, 30/30 kịch bản kiểm thử và bộ thực nghiệm W5 có dữ liệu thô tái lập.

### 6.2 Giới hạn bản lõi (trình bày trung thực)
1. **Leader cố định (`node1`, `view = 0`):** Chưa cài đặt `VIEW-CHANGE`/`NEW-VIEW`. Khi leader tắt (`T19`) hoặc equivocate chia 2–2 (`T16`), hệ thống dừng tiến triển an toàn thay vì tự đổi leader.
2. **Ngưỡng Byzantine ($f \le 1$):** Chỉ bảo đảm BFT với tối đa 1 validator lỗi; nếu $\ge 2$ validator thông đồng hoặc cùng lỗi thì giả định giao quorum không còn đúng.
3. **Môi trường một laptop (IPv4 loopback):** 4 tiến trình độc lập ở tầng OS/cổng/DB nhưng vẫn dùng chung miền lỗi vật lý (CPU/ổ đĩa/nguồn điện); số liệu TPS/latency chỉ mang tính so sánh tương đối trong môi trường demo, không đại diện cho WAN/production.

### 6.3 Hướng mở rộng (W7–W8 nếu phát triển tiếp)
Bổ sung giao thức đổi leader an toàn (`VIEW-CHANGE` / `NEW-VIEW` mang bằng chứng `PreparedCertificate` và lưu bền vững `view` trước khi phát mạng), Merkle proof cho light client, và đóng gói Docker/LAN đa máy.

---

## Phụ lục

### A. Bảng đóng góp thực tế theo lịch sử Pull Request (`main`)

Đối chiếu trực tiếp từ 22 PR đã merge vào `main` tính đến `4fb4547`:

| Thành viên | Số PR đã merge | Danh sách PR theo mốc W1–W5 | Phạm vi bàn giao chính |
|---|---:|---|---|
| **TV1 (`@CaoDucDao`)** | 5 | `#30` (W1), `#36` (W2), `#37` (W3), `#39` (W4), `#42` (W5) | `src/core/*`, `scripts/{generate-genesis,wallet,generate-workload}.py`, `docs/data-model.md`, `docs/report/core.md`, unit/fault core tests |
| **TV2 (`@germnguyen`)** | 5 | `#25` (W1), `#32` (W2), `#34` (W3), `#40` (W4), `#43` (W5) | `src/consensus/*`, `docs/protocol.md`, `docs/consensus-state-machine.md`, `experiments/consensus_analysis.py`, `docs/report/consensus.md`, simulation/fault consensus tests |
| **TV3 (`@pvduc05`)** | 6 | `#28` (W1), `#31` (W2), `#38` (W3), `#41` (W4), `#44` (fix PS7), `#45` (W5) | `src/network/*`, `src/storage/*`, `src/api/*`, `config/nodes.json`, `scripts/*-nodes.ps1`, `collect-env-metadata.py`, `docs/deployment.md`, `docs/report/deployment.md`, sync/fault/ops tests |
| **TV4 (`@DaoNgocDinh`)** | 6 | `#27` (contract v1), `#29` (W1), `#33` (W2), `#35` (W3), `#46` (W4), `#47` (W5) | `frontend/*`, `docs/{api-contract,wire-models,module-interfaces,test-matrix,ui}.md`, `scripts/w4_*.py`, `scripts/w5_*.py`, `experiments/w5/*`, `experiments/runs/w5-main/*`, `docs/report/{outline,dashboard,evaluation,test-report,final-report}.md`, `docs/demo/*` |

### B. Đối chiếu Checklist Nghiệm thu Cuối (Mục 23 Kế hoạch)

| # | Tiêu chí nghiệm thu | Trạng thái | Bằng chứng đối chiếu |
|---|---|---|---|
| 1 | 4 tiến trình thật, cấu hình/khóa/DB riêng | **Đạt** | `scripts/start-all-nodes.ps1`, `tests/test_deployment_ops.py` |
| 2 | Mọi node cùng genesis & public key registry | **Đạt** | `src/core/genesis.py`, `T01`, `T27` |
| 3 | Giao dịch có chữ ký, chain ID, amount nguyên, nonce | **Đạt** | `src/core/signing.py`, `T02–T06` |
| 4 | Node tự thực thi & kiểm block trước khi ký | **Đạt** | `src/core/execution.py`, `T08`, `T09` |
| 5 | 3 chữ ký COMMIT hợp lệ mới tạo finality | **Đạt** | `src/consensus/verification.py`, `T10`, `T11` |
| 6 | Duplicate, forged sender, wrong context không tăng quorum | **Đạt** | `src/consensus/votes.py`, `T12–T14` |
| 7 | Own votes & locks ghi bền vững trước khi phát | **Đạt** | `src/storage/repository.py`, `T22`, `T29` |
| 8 | Block/state/certificate commit nguyên tử & idempotent | **Đạt** | `src/storage/repository.py`, `T05`, `T23` |
| 9 | Partition 2–2 không tạo block mới; không hạ quorum | **Đạt** | `T20`, `experiments/runs/w5-main/` (`split22`) |
| 10 | Không fork / state divergence trong test thuộc mô hình | **Đạt** | `30/30 T01–T30`, `27/27` lượt W5 (`0/0`) |
| 11 | Restart & catch-up không xóa lịch sử ký | **Đạt** | `T22`, `T24`, `T26` (`SAFETY_HALT`) |
| 12 | Dashboard phản ánh dữ liệu thật, tách `accepted`/`committed` | **Đạt** | `frontend/`, `T28`, `frontend/tests/` (16/16) |
| 13 | Báo cáo mô tả chính xác giới hạn leader & view change | **Đạt** | `docs/protocol.md`, `consensus.md`, `evaluation.md`, Chương 6 |
| 14 | Kết quả đo có cấu hình, seed, commit ID & dữ liệu thô | **Đạt** | `experiments/runs/w5-main/`, `experiments/runs/w5-consensus-analysis/` |
| 15 | Người khác cài chạy theo README được | **Đạt** *(chờ chốt máy 2 ở #23)* | `README.md`, `docs/deployment.md`, `test_deployment_ops.py` |
| 16 | Cả 4 thành viên giải thích được luồng tx → consensus → ledger | **Chờ tổng duyệt** | 2 lần tổng duyệt theo [docs/demo/w6-demo-script.md](../demo/w6-demo-script.md) |

### C. Bộ bàn giao cuối cùng & Liên kết nhanh
- **Hướng dẫn cài đặt & vận hành:** [README.md](../../README.md), [docs/deployment.md](../deployment.md)
- **Báo cáo kiểm thử tổng hợp:** [docs/report/test-report.md](test-report.md)
- **Slide thuyết trình offline:** [docs/demo/slides.html](../demo/slides.html)
- **Kịch bản demo 10 phút, dự phòng & câu hỏi bảo vệ:** [docs/demo/w6-demo-script.md](../demo/w6-demo-script.md)
- **Tài liệu tham khảo:** `R1–R16` trong [docs/ke-hoach.md mục 26](../ke-hoach.md#26-tài-liệu-tham-khảo-và-thứ-tự-đọc).
