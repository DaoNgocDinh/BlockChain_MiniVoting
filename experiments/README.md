# Thực nghiệm hiệu năng và chịu lỗi W5 · TV4

Chủ trì: TV4 (`@DaoNgocDinh`), phối hợp TV2 (review kết luận consensus/safety–liveness), TV3 (review môi trường/triển khai) và TV1 (validity/core).

## Cấu trúc mã và dữ liệu

- `experiments/w5/cluster.py`: Khởi chạy 4 tiến trình Uvicorn độc lập trên `127.0.0.1` (cổng động), điều khiển qua IPC cục bộ (không mở admin HTTP route), gắn `ObserverTransport` để ghi mốc phát `PROPOSE` trước khi tiêm trễ.
- `experiments/w5/measure.py`: Sinh workload đã ký Ed25519 xác định theo `(chain_id, seed, count, batch)` (mỗi sender gửi đúng 1 giao dịch), gửi open-loop theo lịch, quan sát `CommitCertificate` theo đồng hồ đơn điệu và kiểm toán toàn bộ SQLite của 4 node sau khi dừng.
- `experiments/w5/results.py`: Hàm tổng hợp thuần (`summarize`, `percentiles` nearest-rank, `write_csv`).
- `scripts/w5_benchmark.py`: Runner chạy ma trận 9 cấu hình (`b1`, `b10`, `b50`, `delay100`, `delay300`, `offline`, `split22`, `split31`, `duplicate`) và xuất dữ liệu thô.
- `scripts/w5_report.py`: Bộ kiểm chứng độc lập dữ liệu CSV thô (đối chiếu seed/genesis, cửa sổ đo, quorum ≥ 3, 0 fork, 0 divergence, bộ đếm peer/fault) và sinh `summary.csv`, `performance.svg`, `quorum.svg`.
- `experiments/runs/w5-main/`: Bộ dữ liệu thực chạy chuẩn W5 (27 lần chạy, commit `7354c8d`, `dirty: false`):
  - `environment.json`: Commit SHA, trạng thái git, OS/CPU/RAM, phiên bản Python/Node/gói, cấu hình workload, timeout và bảng fault.
  - `runs.csv`, `transactions.csv`, `messages.csv`, `ledgers.csv`, `timeline.csv`, `faults.csv`: Dữ liệu thô cấp lần chạy, giao dịch, thông điệp theo phase, sổ cái 4 node và mốc thời gian lỗi.
  - `report/summary.csv`, `report/performance.svg`, `report/quorum.svg`: Bảng tổng hợp và biểu đồ tái lập từ CSV thô.

## Lệnh tái lập

Chạy tại thư mục gốc repository (sau khi cài môi trường theo `README.md`):

```powershell
$env:PYTHONPATH = "."
# 1. Chạy bộ unit test cho công thức đo và bộ kiểm chứng báo cáo
.\.venv\Scripts\python.exe -m pytest tests/unit/test_tv4_w5.py -v

# 2. Chạy lại toàn bộ ma trận 9 cấu hình x 3 lượt (xuất ra thư mục mới)
.\.venv\Scripts\python.exe scripts/w5_benchmark.py --out experiments/runs/w5-repro --count 120 --rate 10 --repeat 3 --warmup 2 --drain 5 --seed 4200

# 3. Kiểm chứng CSV thô và tái sinh bảng tổng hợp + biểu đồ SVG
.\.venv\Scripts\python.exe scripts/w5_report.py experiments/runs/w5-main --out experiments/runs/w5-main/report
```

## Quy ước dữ liệu

- Chỉ commit dữ liệu thực nghiệm đã chọn, không commit khóa riêng, database SQLite hoặc log chứa thông tin nhạy cảm.
- Không tính HTTP `202 accepted` là `committed`; mọi giao dịch `committed` phải có `CommitCertificate` hợp lệ từ ≥ 3 validator khác nhau.
- Không loại bỏ giao dịch chưa hoàn tất (`unfinished`), bị từ chối (`rejected`) hoặc lượt chạy lỗi (`error`) để làm đẹp latency/TPS. Xem phân tích chi tiết tại [docs/report/evaluation.md](../docs/report/evaluation.md).
