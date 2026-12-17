# Báo cáo Kiểm thử Tổng hợp (W6 Release Gate)

- **Chủ trì tổng hợp:** TV4 (`@DaoNgocDinh`) · **Issue:** `#24` (`[TV4][W6]`)
- **Commit kiểm chứng nền (`main` sau W5):** `4fb4547` (đã tích hợp toàn bộ W1–W5 của TV1 `#42`, TV2 `#43`, TV3 `#45`, TV4 `#47`)
- **Môi trường kiểm chứng:** Windows 11 (`AMD Ryzen 7 6800H`, RAM 16 GB), Python `3.13.15`, Node.js `v24.21.0`, PowerShell 5.1 / CI `ubuntu-latest` (`Python 3.13`, `pwsh 7`).

---

## 1. Kết quả chạy toàn bộ bộ kiểm thử tự động trên `main` (`4fb4547`)

| Hạng mục | Lệnh thực thi | Kết quả thực tế | Ghi chú |
|---|---|---|---|
| Python Lint | `.\.venv\Scripts\python.exe -m ruff check src tests scripts experiments` | **Pass** (0 lỗi) | Bao phủ toàn bộ backend, test và script thực nghiệm |
| Python Format | `.\.venv\Scripts\python.exe -m ruff format --check src tests scripts experiments` | **Pass** (99 files formatted) | Đồng bộ chuẩn CI |
| Cross-language Wire v1 | `node scripts/verify-wire-v1.mjs` | **Pass** | Xác minh canonical bytes, hash, Ed25519, certificate, state |
| Backend Test Suite | `$env:PYTHONPATH="."; .\.venv\Scripts\python.exe -m pytest -q -rs` | **466 passed, 2 skipped, 0 failed** (141.53 s) | 2 test skip là opt-in: `MINIVOTING_W3_TX_FILE` (live smoke) và `--ui` (T28 browser) |
| Frontend Lint | `cd frontend; npm run lint` | **Pass** (0 lỗi) | ESLint clean |
| Frontend Unit Tests | `cd frontend; npm test` | **16/16 passed** (303.6 ms) | Kiểm tra API adapter, mock, observation, voteView |
| Frontend Production Build | `cd frontend; npm run build` | **Pass** (built in 2.26 s) | Xuất gói tĩnh `frontend/dist/` phục vụ demo offline |
| W5 Raw CSV Verifier | `$env:PYTHONPATH="."; .\.venv\Scripts\python.exe scripts/w5_report.py experiments/runs/w5-main --out experiments/runs/w5-main/report` | **Exit 0** (27/27 runs) | Đối chiếu seed/genesis, quorum ≥ 3, 0 fork, 0 divergence |

---

## 2. Phân bổ kiểm thử theo lớp và phạm vi thành viên

| Lớp kiểm thử | Tệp kiểm thử chính | Chủ trì | Mục tiêu bảo chứng |
|---|---|---|---|
| **Unit — Core & Workload** | `tests/unit/test_core_{primitives,genesis,signing,execution,mempool,wire_fixture,workload}.py`, `test_wallet_cli.py` | TV1 (`@CaoDucDao`) | Canonical bytes (`T01`), chữ ký/amount/chain/nonce/balance (`T02–T04`, `T06–T09`), ví CLI, workload & phân loại lỗi |
| **Unit — Consensus Trace & Analysis** | `tests/unit/test_consensus_trace.py`, `test_consensus_analysis.py` | TV2 (`@germnguyen`) | Đối chiếu 3 lớp log thô (`consensus_trace`, `consensus_dispatch`, `GET /metrics`) |
| **Simulation — Consensus** | `tests/simulation/test_consensus_simulation.py`, `test_wire_fixture_verification.py` | TV2 (`@germnguyen`) | Quorum 2 vs 3 (`T10`), 100 duplicate (`T12`), chữ ký/context giả (`T13–T14`), đảo thứ tự (`T15`), equivocation & split vote (`T16–T17`), leader offline (`T19`), restart lock (`T22`) |
| **Integration — 4 Node & Storage** | `tests/integration/test_{core_mempool_and_committed_state,consensus_three_phase_real,four_node_e2e,network_transport,peer_http_and_storage,storage_sqlite,tv4_w3_live,tv4_w4}.py` | TV1, TV2, TV3, TV4 | 4 tiến trình thật, atomic SQLite commit (`T05`, `T11`), E2E workload & dashboard (`T27`, `T28`) |
| **Fault, Crash & Sync** | `tests/fault/test_{core_recovery_and_tamper,core_sqlite_crash_and_corruption,core_sqlite_process_crash,consensus_equivocation_and_split_vote,consensus_leader_fault_and_recovery,consensus_race_and_reproducibility,tv3_w4_sync_and_faults}.py` | TV1, TV2, TV3 | Follower/leader offline (`T18–T19`), partition `2–2` & `3–1` (`T20–T21`), crash SQLite (`T23`), catch-up (`T24`), chuỗi giả (`T25`), tamper → `SAFETY_HALT` (`T26`), barrier race (`T29`), wire/buffer limits (`T30`) |
| **API, Process & Clean-Checkout Ops** | `tests/test_{health,config,api_schemas,node_endpoints,process_scripts,deployment_ops}.py` | TV3 (`@pvduc05`) | Hợp đồng HTTP v1, dừng an toàn 6 điều kiện (PS 5.1 & `pwsh` 7 UTC), triển khai máy mới, metadata sạch |
| **Unit — W4/W5 Regression & Metrics** | `tests/unit/test_tv4_regression.py`, `test_tv4_w5.py`, `frontend/tests/*.test.js` | TV4 (`@DaoNgocDinh`) | Công thức TPS/latency/nearest-rank, tách `accepted` với `committed`, không che giấu run lỗi |

---

## 3. Đối chiếu Ma trận T01–T30 và Bằng chứng Thực nghiệm W5

- **Ma trận bắt buộc T01–T30:** **30/30 Pass** — chi tiết từng mã, lệnh chạy và artifact nằm tại [docs/test-matrix.md](../test-matrix.md), [docs/demo/w4-evidence/report.json](../demo/w4-evidence/report.json), [docs/demo/w4-evidence/pytest.txt](../demo/w4-evidence/pytest.txt) và 4 ảnh chụp T28 (`offline.png`, `proposed.png`, `committed.png`, `certificate.png`).
- **Thực nghiệm 4 tiến trình thật W5 (TV4):** **27/27 lượt Pass** (9 cấu hình × 3 lượt, 3.240 giao dịch đã ký, `commit = 7354c8d`, `dirty = false`) với **`0` lỗi, `0` fork, `0` state divergence** — dữ liệu thô và biểu đồ tại [experiments/runs/w5-main/](../../experiments/runs/w5-main/) và phân tích tại [docs/report/evaluation.md](evaluation.md).
- **Đối chiếu message count W5 (TV2):** Khớp 100% giữa `consensus_trace`, `consensus_dispatch` và `GET /metrics` trên 7 kịch bản live (`L1–L7`) và 8 kịch bản simulation (`S1–S8`) tại [experiments/runs/w5-consensus-analysis/](../../experiments/runs/w5-consensus-analysis/).

---

## 4. Các lỗi chặn và hạng mục chưa tự động hóa

- **Lỗi chặn release hiện tại:** **0** lỗi chặn trên `main` (`4fb4547`).
- **Hạng mục cần xác nhận thủ công ở W6:**
  1. Hai test opt-in (`MINIVOTING_W3_TX_FILE` và `--ui` T28) chạy trong bước kiểm thử live/demo cùng cụm 4 node và trình duyệt.
  2. Chốt checkout sạch trên máy thứ hai (`#23` TV3-W6), gắn tag release (`v1.0-demo`) sau khi cả nhóm thống nhất và hoàn tất **2 lần tổng duyệt demo** (`docs/demo/w6-demo-script.md`).
