# Chương 5: Kiểm thử và Thực nghiệm Đánh giá (W4–W5)

Chủ trì: TV4 (`@DaoNgocDinh`); TV2 review kết luận consensus/safety–liveness; TV3 review môi trường triển khai; TV1 review tính hợp lệ giao dịch/core.

## 1. Tổng hợp kiểm thử đúng đắn (W4)

Bộ chạy hồi quy W4 ([docs/demo/w4-regression.md](../demo/w4-regression.md)) đã thực thi và ghi nhận bằng chứng cho toàn bộ **30/30 kịch bản T01–T30** tại [ma trận kiểm thử](../test-matrix.md) (trên commit `2ab758c`, xem [report.json](../demo/w4-evidence/report.json) và [pytest.txt](../demo/w4-evidence/pytest.txt)):

- **T27 (End-to-end 4 node)**: Ba ví gửi workload đã ký theo seed cố định; sau khi 4 node chốt, đối chiếu `block_hash`, xác minh `CommitCertificate` (3/4 chữ ký) và replay toàn bộ chuỗi từ genesis khớp số dư/nonce.
- **T28 (UI + tích hợp)**: Kiểm chứng bằng trình duyệt trạng thái mất kết nối, `202 accepted / proposed` khi dưới quorum (2 node), rồi chuyển sang `committed` kèm 3 chữ ký `COMMIT` sau khi khôi phục đủ quorum.

## 2. Thiết kế thực nghiệm hiệu năng và chịu lỗi (W5)

Thực nghiệm W5 được chạy bằng [scripts/w5_benchmark.py](../../scripts/w5_benchmark.py) và kiểm chứng độc lập từ CSV thô bằng [scripts/w5_report.py](../../scripts/w5_report.py) theo mục 16–17 của [kế hoạch](../ke-hoach.md).

### 2.1 Môi trường và cấu hình có hiệu lực

Dữ liệu thô lưu tại [experiments/runs/w5-main/](../../experiments/runs/w5-main/) (chi tiết đầy đủ trong [environment.json](../../experiments/runs/w5-main/environment.json)):

| Tham số | Giá trị thực chạy |
|---|---|
| Commit SHA | `7354c8d61abb7711bf935560bdb31581a5fb426b` (`dirty: false`) |
| Hệ điều hành | `Windows-11-10.0.26300-SP0` |
| Phần cứng | `AMD Ryzen 7 6800H`, RAM `16.31 GB` (`16,312,393,728` bytes) |
| Runtime & thư viện | Python `3.13.15`, Node `v24.21.0`, FastAPI `0.115.12`, Uvicorn `0.34.2`, httpx `0.28.1`, cryptography `50.0.2` |
| Topology | 4 tiến trình Uvicorn độc lập trên `127.0.0.1` (IPv4 loopback), DB SQLite và khóa Ed25519 tách biệt, leader cố định `node1`, `quorum = 3` |
| Workload | `count = 120` giao dịch hợp lệ đã ký/lượt, offered load `rate = 10 tx/s` (cửa sổ gửi `window = 12 s`), `warmup = 2` tx, `drain = 5 s` |
| Số lần lặp & seed | `repeat = 3` lượt/cấu hình, `seed = 4200, 4201, 4202` (mỗi lượt dùng `chain_id` và `genesis_hash` riêng) |
| Tham số timeout | `peer_request = 2 s`, `proposal = 2 s`, `prepare = 1 s`, `commit = 1 s`, `stalled_probe = 1 s`, `poll = 25 ms`, `observer = node1` |

> **Điều chỉnh sau pilot:** Kế hoạch mục 16.3 đề xuất khởi đầu 500 tx @ 10 tx/s rồi điều chỉnh sau pilot. Do 9 cấu hình × 3 lượt = 27 lượt chạy tuần tự trên 1 laptop (kèm cấu hình `b1` bị nghẽn 1 tx/block), bộ đo chuẩn chọn `count = 120` @ `10 tx/s` (`window = 12 s`) để vẫn bảo đảm ≥ 100 mẫu cho phân vị `p99` và hoàn tất toàn bộ 27 lượt nhất quán trong ~11 phút. Trong quá trình pilot cũng phát hiện 2 lỗi harness (`b1` dừng giữa chừng khi mempool còn hàng đợi gây lệch 1 block lúc shutdown, và timeout HTTP client 3 s gây 1 lần `ReadTimeout`); cả hai đã được sửa ở commit `7354c8d` (`settle deadline = 60 s` ngoài cửa sổ đo, `client timeout = 6 s`) trước khi chạy bộ dữ liệu chính thức `w5-main`.

### 2.2 Công thức và quy ước đo

- **Tách biệt trạng thái giao dịch**: `submitted` (đã phát HTTP POST), `admitted` (nhận `202`/`200` khớp `tx_id`), `committed_window` (quan sát được `CommitCertificate` hợp lệ trong `[0, window)` — loại trừ biên phải), `committed` (quan sát được `CommitCertificate` trong `[0, window + drain)`), `rejected` (`invalid_input` hoặc `backpressure`), `unfinished` (`submitted - committed - rejected`), `final_committed` (số giao dịch chốt xong sau giai đoạn settle cuối lượt, **không** cộng vào chỉ số đo).
- **TPS (Committed throughput)**: $\text{TPS} = \frac{\text{committed\_window}}{\text{window\_s}}$ (đơn vị: tx/s). Chỉ đếm `tx_id` duy nhất có chứng cứ `CommitCertificate` hợp lệ, không đếm `202 accepted`.
- **End-to-end latency**: $t_{\text{certificate}} - t_{\text{sent}}$ trên cùng đồng hồ đơn điệu (`monotonic_ns`) của client đo, tính cho tập mẫu `committed`.
- **Consensus latency**: $t_{\text{certificate}} - t_{\text{proposal}}$ (mốc `PROPOSE` ghi trước khi tiêm trễ ở `ObserverTransport` của `node1`), lấy đúng 1 mẫu cho mỗi block đã chốt.
- **Phân vị (`p50`, `p95`, `p99`)**: Phương pháp nearest-rank (`ordered[ceil(N * p / 100) - 1]`), đơn vị `ms`. Khi tổng hợp 3 lượt, báo **trung vị (median)** kèm khoảng **min–max**; nếu có lượt lỗi (`errors > 0`), script từ chối tính trung vị lạc quan.
- **Recovery / catch-up time**: Từ thời điểm nối lại mạng / khởi động lại node lỗi đến khi cả 4 node đạt `recovery_target` (height đã chốt của `node1` trước khi nối lại, hoặc `warmup + 1` với `split22`).
- **Kiểm toán hậu kiểm (`audit`)**: Sau khi dừng cả 4 tiến trình, `experiments/w5/measure.py:audit()` mở trực tiếp 4 file SQLite để xác minh genesis, kiểm chứng toàn bộ chữ ký `CommitCertificate` (≥ 3 validator khác nhau), replay toàn bộ chuỗi từ genesis để đối chiếu `state_hash` và số dư/nonce từng tài khoản, đếm `fork_pairs` và `state_divergence`. Ở bước tổng hợp độc lập sau đó, `scripts/w5_report.py` hậu kiểm toàn bộ tính nhất quán của các tệp CSV thô (seed/genesis, cửa sổ đo, quorum ≥ 3, bộ đếm peer/fault và chuỗi đã kiểm toán).

## 3. Kết quả thực nghiệm (27/27 lượt)

Toàn bộ dữ liệu trong bảng dưới đây được tính tự động từ [runs.csv](../../experiments/runs/w5-main/runs.csv) và kiểm chứng bằng [summary.csv](../../experiments/runs/w5-main/report/summary.csv) (`scripts/w5_report.py` trả về mã thoát `0`).

### 3.1 Tổng hợp hiệu năng, hoàn tất và độ an toàn

| Kịch bản | Nhóm | Lượt (lỗi) | Committed / Submitted (3 lượt) | Unfinished (3 lượt) | Commit ratio (med) | TPS med (min–max) | E2E p50 ms (min–max) | E2E p95 ms (min–max) | E2E p99 ms (min–max) | Consensus p95 ms (min–max) | Recovery ms (min–max) | Fork / Div |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `b1` | E1 (batch 1) | 3 (0) | 93 / 360 | 267 | 0.275 | **1.92** (1.67–2.08) | 1770 (1370–2234) | 12183 (8544–12976) | 12576 (10676–14150) | 1963 (1430–2390) | — | 0 / 0 |
| `b10` | E1 (batch 10) | 3 (0) | 360 / 360 | 0 | 1.000 | **9.17** (8.17–9.50) | 1257 (824–1310) | 3340 (1662–4208) | 3812 (1923–5750) | 1547 (993–1693) | — | 0 / 0 |
| `b50` | E1 (batch 50) | 3 (0) | 360 / 360 | 0 | 1.000 | **9.00** (8.58–9.25) | 1282 (1221–1363) | 2947 (2479–3137) | 3212 (2751–3490) | 1181 (1024–1218) | — | 0 / 0 |
| `delay100` | E2 (+100 ms) | 3 (0) | 360 / 360 | 0 | 1.000 | **8.25** (7.83–8.83) | 1961 (1614–2338) | 4280 (2443–8511) | 8029 (2784–10002) | 2248 (1587–2827) | — | 0 / 0 |
| `delay300` | E2 (+300 ms) | 3 (0) | 283 / 360 | 77 | 0.758 | **5.08** (4.25–5.08) | 3250 (3152–3251) | 11704 (10398–11869) | 15174 (15018–15191) | 2425 (2363–2430) | — | 0 / 0 |
| `offline` | E3 (`node4` tắt) | 3 (0) | 360 / 360 | 0 | 1.000 | **9.25** (8.92–9.25) | 1170 (703–1510) | 3145 (2553–3166) | 3675 (2945–3895) | 1604 (971–1807) | **2283** (1387–2565) | 0 / 0 |
| `split22` | E4 (chia 2–2) | 3 (0) | 0 / 360 | 360 | 0.000 | **0.00** (0.00–0.00) | — | — | — | — | **970\*** (758–1196) | 0 / 0 |
| `split31` | E4 (chia 3–1) | 3 (0) | 360 / 360 | 0 | 1.000 | **9.42** (9.25–9.58) | 719 (676–1310) | 2168 (1212–5295) | 2470 (1317–6937) | 969 (408–1653) | **4212** (3662–4644) | 0 / 0 |
| `duplicate` | E5 (nhân đôi phiếu) | 3 (0) | 360 / 360 | 0 | 1.000 | **7.75** (7.58–9.08) | 1025 (903–1676) | 2917 (2636–3194) | 3258 (2840–3511) | 2093 (1832–2221) | — | 0 / 0 |

*Ghi chú:* Mọi cấu hình đều ghi nhận `rejected = 0`, `system_errors = 0`, `fork_pairs = 0`, `state_divergence = 0`, và sau giai đoạn settle cuối lượt `final_committed = 360/360` với cả 4 sổ cái hội tụ (`converged = True`). Với `split22`, mốc `970* ms` là thời gian thoát `STALLED` sau khi nối lại mạng để chốt block đầu tiên (`warmup + 1`), không phải thời gian xả toàn bộ hàng đợi `120 tx` (theo `timeline.csv`, tổng thời gian sau heal để 4 node chốt đủ 15 block / 120 tx là khoảng `6.0–8.5 s`).

### 3.2 Chi phí thông điệp theo phase (tổng 3 lượt từ [messages.csv](../../experiments/runs/w5-main/messages.csv))

| Kịch bản | Tổng gửi / lượt (med, min–max) | Tổng bytes / lượt (med) | `PROPOSE` (tổng 3 lượt) | `PREPARE` (tổng / retry) | `COMMIT` (tổng / retry) | `FINALIZED` (tổng 3 lượt) |
|---|---:|---:|---:|---:|---:|---:|
| `b1` | 1332 (1032–1356) | 1.22 MB | 291 | 1161 / 6 | 1140 / 0 | 1128 |
| `b10` | 861 (858–1287) | 1.58 MB | 231 | 927 / 3 | 924 / 0 | 924 |
| `b50` | 897 (780–975) | 1.60 MB | 204 | 816 / 0 | 816 / 0 | 816 |
| `delay100` | 585 (576–585) | 1.40 MB | 135 | 543 / 3 | 540 / 0 | 528 |
| `delay300` | 423 (408–447) | 1.05 MB | 102 | 420 / 12 | 384 / 0 | 372 |
| `offline` | 714 (630–1080) | 1.28 MB | 243 | 732 / 3 | 729 / 0 | 720 |
| `split22` | 99 (90–99) | 0.04 MB | 9 | 279 / 261 | 0 / 0 | 0 |
| `split31` | 1023 (633–1200) | 1.51 MB | 285 | 861 / 6 | 855 / 0 | 855 |
| `duplicate` | 1170 (855–1305) | 1.76 MB | 222 | 1110 / 0 | 1110 / 0 | 888 |

*Ghi chú:* Đơn vị cột tổng bytes dùng hệ thập phân (`1 MB = 10^6 bytes`, ví dụ `1,216,593 B → 1.22 MB`, `36,720 B → 0.04 MB`). Bộ đếm `messages.csv` được chụp tại mốc `measured` (`scripts/w5_benchmark.py`, **trước khi** nối lại mạng / khởi động lại `node4` và bước settle cuối lượt): vì vậy dòng `split22` phản ánh đúng lưu lượng trong cửa sổ chia cắt `17 s` (`COMMIT = 0`, chưa gồm các gói sau khi nối mạng để đạt `final_committed = 360/360`); tương tự, `offline` và `split31` chưa tính lưu lượng đồng bộ block bù sau khi nối lại, còn ở `b1` số `PROPOSE` (291) nhỉnh hơn `COMMIT`/`FINALIZED` do có block đang dở vòng đồng thuận tại mốc `measured`.

### 3.3 Biểu đồ tái lập từ CSV thô

![Thông lượng và độ trễ đầu cuối theo batch và độ trễ mạng](../../experiments/runs/w5-main/report/performance.svg)

![Số node hoạt động và kích thước nhóm chứa leader theo thời gian](../../experiments/runs/w5-main/report/quorum.svg)

## 4. Phân tích kết quả theo từng nhóm thí nghiệm

1. **Ảnh hưởng của gom lô (`E1: b1 vs b10 vs b50`)**:
   - Với `b1` (1 tx/block), mỗi giao dịch đều phải trả toàn bộ chi phí 3 pha đồng thuận + ghi SQLite bền vững (`persist-before-send` cho `PREPARE`, `COMMIT` và atomic commit block), dẫn đến thông lượng bị nghẽn ở mức **1.92 TPS**, 267/360 giao dịch chưa kịp chốt trong cửa sổ `12 s + 5 s drain` và `p95` tăng lên **12.18 s**.
   - Tăng trần batch lên `b10` giải phóng hoàn toàn nút thắt ở mức tải `10 tx/s`: thông lượng đạt **9.17 TPS** (gần sát trần offered load do các giao dịch gửi cuối cửa sổ 12 s chốt trong pha drain), `commit_ratio = 1.0`, `p95` giảm ~3.6 lần xuống **3.34 s**.
   - Tăng tiếp lên `b50` giữ thông lượng tương đương **9.00 TPS** nhưng giúp giảm nhẹ độ trễ đuôi (`p95 = 2.95 s`, `consensus_p95 = 1.18 s`) và giảm tổng số block phải đồng thuận (204 `PROPOSE` so với 231 ở `b10`, `retry_sent = 0`).

2. **Ảnh hưởng của độ trễ mạng (`E2: b10 vs delay100 vs delay300`)**:
   - Ở `delay100` (mỗi thông điệp peer bị trễ thêm 100 ms), hệ thống vẫn chốt hết 360/360 giao dịch (`commit_ratio = 1.0`), nhưng `p50` tăng từ 1.26 s lên **1.96 s** và `p95` lên **4.28 s**. Số block giảm mạnh (135 `PROPOSE` so với 231 ở `b10`) vì trong lúc chờ đồng thuận, nhiều giao dịch hơn kịp dồn vào cùng một batch.
   - Ở `delay300`, độ trễ đồng thuận tăng lên `consensus_p95 = 2.42 s`, bắt đầu kích hoạt `prepare_timeout_s = 1 s` (12 lượt `PREPARE` retry), thông lượng tụt xuống **5.08 TPS**, `commit_ratio` còn **0.758** (77/360 unfinished trong cửa sổ đo) và `p95` lên **11.70 s**.

3. **Chịu lỗi dừng 1 follower (`E3: offline`)**:
   - Khi dừng hoàn toàn tiến trình `node4`, nhóm 3 validator còn lại (`node1`, `node2`, `node3`) vẫn duy trì quorum 3/4 và tiếp tục chốt 360/360 giao dịch ở **9.25 TPS** (`p95 = 3.14 s`), gần tương đương điều kiện bình thường.
   - Khi `node4` khởi động lại, cơ chế đồng bộ kéo tuần tự các block thiếu kèm xác minh `CommitCertificate` giúp `node4` bắt kịp toàn bộ chuỗi sau trung vị **2.28 s** (1.39–2.56 s) với 0 sai lệch trạng thái.

4. **Phân mảnh mạng (`E4: split22` và `split31`)**:
   - Trong `split22` (`{node1, node2}` tách khỏi `{node3, node4}`), cả hai phía đều dưới ngưỡng quorum 3/4: ghi nhận **0 giao dịch chốt**, **0 thông điệp COMMIT**, **0 TPS** và 360/360 giao dịch giữ ở trạng thái `unfinished` trong suốt phân mảnh (chỉ có 9 `PROPOSE` và 261 lượt `PREPARE` retry). Sau khi nối lại mạng, block mới đầu tiên được chốt sau trung vị **970 ms** và cả 4 node hội tụ cùng 360 giao dịch.
   - Trong `split31` (`{node1, node2, node3}` tách khỏi `node4`), nhóm 3 chứa leader vẫn chốt 360/360 giao dịch (**9.42 TPS**, `p95 = 2.17 s`). Sau khi nối lại, `node4` đồng bộ bù và hội tụ sau trung vị **4.21 s** (3.66–4.64 s).

5. **Thông điệp lặp (`E5: duplicate`)**:
   - Khi `node4` nhân đôi 100% thông điệp `PREPARE` và `COMMIT` gửi ra (số bản tin `PREPARE`/`COMMIT` tăng từ 924–927 lên 1110), bộ đếm định danh duy nhất theo sender loại bỏ phiếu trùng, giữ 0 fork, 0 divergence và `commit_ratio = 1.0`; thông lượng giảm nhẹ từ 9.17 xuống **7.75 TPS** do chi phí xử lý HTTP và xác minh bổ sung.
   - *Phạm vi E5:* `scripts/w5_benchmark.py` đo tác động hiệu năng cho nhánh **nhân đôi phiếu hợp lệ (`duplicate`)** qua `FaultInjector`; hai nhánh còn lại của E5 trong [kế hoạch mục 16.2](../ke-hoach.md) là **sai chữ ký (`T13`)** và **double-sign của follower/leader (`T16`, `T17`)** đã có bằng chứng kiểm thử lỗi riêng tại `tests/fault/test_consensus_equivocation_and_split_vote.py` và [chương đồng thuận của TV2](consensus.md).

## 5. Giới hạn kết luận và phạm vi tuyên bố

- **Môi trường một máy (single-host loopback)**: Cả 4 validator và SQLite chạy chung CPU, ổ đĩa và loopback của một laptop Windows 11. Các con số TPS/latency chỉ phản ánh hành vi tương đối giữa các cấu hình trong môi trường demo, **không** suy diễn thành thông lượng mạng WAN/production.
- **Leader cố định (không có View Change)**: Thực nghiệm W5 không thử nghiệm tự động đổi leader khi `node1` lỗi vì bản lõi cố định leader `node1`; hành vi dừng an toàn khi leader tắt đã được kiểm chứng ở [T19](../test-matrix.md).
- **Ý nghĩa của `0 fork / 0 divergence`**: Kết quả 0 vi phạm safety qua 27 lần chạy (3,240 giao dịch) và 30/30 kịch bản T01–T30 xác nhận hệ thống đạt tiêu chí nghiệm thu trong mô hình lỗi `n = 4, f ≤ 1`, nhưng không thay thế cho chứng minh hình thức trên mọi lịch mạng Byzantine bất kỳ.
- **Đối chiếu dữ liệu**: Mọi con số trong chương này đều có thể tái kiểm trực tiếp từ `experiments/runs/w5-main/*.csv` bằng `scripts/w5_report.py`.
