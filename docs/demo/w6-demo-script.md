# Kịch bản Demo 10 phút, Tổng duyệt & Câu hỏi Bảo vệ (W6)

- **Chủ trì điều phối:** TV4 (`@DaoNgocDinh`) · **Issue:** `#24` (`[TV4][W6]`), phối hợp `#21` (TV1), `#22` (TV2), `#23` (TV3).
- **Nguồn:** [docs/ke-hoach.md mục 21–22](../ke-hoach.md#21-kịch-bản-demo-khoảng-10-phút).

---

## 1. Chuẩn bị trước buổi bảo vệ (5 phút trước giờ trình bày)

1. Mở 2 cửa sổ PowerShell tại thư mục gốc repo `BlockChain_MiniVoting` (đã cài `.venv` và `frontend/node_modules` sẵn, **không phụ thuộc Internet**).
2. Khởi chạy sạch 4 node và frontend:
   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File scripts/start-all-nodes.ps1 -InitGenesis
   powershell -NoProfile -ExecutionPolicy Bypass -File scripts/status-nodes.ps1
   ```
   *(Cửa sổ 2 — chạy dashboard):*
   ```powershell
   cd frontend
   npm run dev
   ```
3. Mở sẵn 2 tab trình duyệt:
   - Tab 1: Dashboard (`http://localhost:5173`) — kiểm tra cả 4 thẻ node `node1..node4` báo `Height = 0`, `SYNCED`.
   - Tab 2: Slide thuyết trình offline [docs/demo/slides.html](slides.html).
4. Chuẩn bị sẵn biến địa chỉ ví Bob để thao tác nhanh:
   ```powershell
   $bob = (.\.venv\Scripts\python.exe scripts/wallet.py address --key-file keys/wallets/bob.key | ConvertFrom-Json).address
   ```

---

## 2. Kịch bản Demo trực tiếp (10 phút)

| Thời gian | Nội dung | Trình bày | Thao tác / Lệnh chạy thật | Bằng chứng cần chỉ cho hội đồng |
|---|---|---|---|---|
| **0:00–1:00** | Kiến trúc 4 node độc lập & ngưỡng 3/4 | **TV1** (`@CaoDucDao`) | `scripts/status-nodes.ps1`; mở `config/nodes.json` và thư mục `data/node1..4/` | 4 PID thật (`8001–8004`), cùng `genesis_hash`, 4 DB SQLite + 4 key tách biệt |
| **1:00–3:00** | Gửi giao dịch hợp lệ & theo dõi đồng thuận 3 pha | **TV2** (`@germnguyen`) | `.\.venv\Scripts\python.exe scripts/wallet.py sign --key-file keys/wallets/alice.key --recipient $bob --amount 40 --nonce 1 --output .run/demo-tx1.json` rồi `send --node-url http://127.0.0.1:8002` | `202 accepted` → `PROPOSE`/`PREPARE`/`COMMIT`, **3 chữ ký COMMIT** trong `CommitCertificate` trên Dashboard, 4 node cùng `Height = 1` và `tip_hash` |
| **3:00–4:00** | Chặn giao dịch sai chữ ký / replay / thiếu tiền | **TV1** (`@CaoDucDao`) | Gửi lại `.run/demo-tx1.json` (replay `T05`) hoặc sửa `amount` sau khi ký (`T02`) | Mã lỗi `422 INVALID_SIGNATURE` hoặc `200 already-known/committed`; số dư Alice/Bob không bị trừ lần hai |
| **4:00–5:30** | Dừng 1 follower (`node4`), 3 node còn lại vẫn chốt | **TV3** (`@pvduc05`) | Dừng riêng tiến trình `node4` (từ PID trong `.run/nodes.json`), gửi `tx2` (`nonce=2`, `amount=25`) | `node4` báo offline trên Dashboard; `node1..3` vẫn đủ quorum 3/4 chốt `Height = 2` |
| **5:30–6:30** | Khởi động lại `node4` & đồng bộ catch-up | **TV3** (`@pvduc05`) | Bật lại `node4` (`scripts/run-node.ps1 -NodeId node4` ở cửa sổ phụ), kiểm `status-nodes.ps1` | `node4` tải block 2, xác minh certificate 3/4, đạt cùng `Height = 2` và `state_hash` |
| **6:30–8:00** | Dưới quorum (tắt 2 follower / partition 2–2) | **TV2 & TV4** | Tắt thêm `node3` (hoặc minh họa qua bằng chứng `T20`/`T28`), gửi `tx3` (`nonce=3`) | API trả `202 accepted / pending`, Dashboard giữ trạng thái đang chờ (`STALLED`), **không** chốt height mới, **không** hạ quorum |
| **8:00–9:00** | Phiếu lặp/giả & giới hạn leader cố định | **TV2** (`@germnguyen`) | Chiếu bảng kết quả `T12/T13/T16/T19` và `experiments/runs/w5-consensus-analysis/` | 100 phiếu lặp chỉ tính 1 sender; leader tắt → `LEADER_UNAVAILABLE` (stall an toàn, không tự bầu mới) |
| **9:00–10:00** | Kết quả thực nghiệm W5 & giới hạn | **TV4** (`@DaoNgocDinh`) | Mở slide biểu đồ `performance.svg` & `quorum.svg`, dẫn `docs/report/evaluation.md` | 27/27 lượt (`0` fork / `0` divergence), `b1` 1.92 TPS vs `b10` 9.17 TPS, `split22` 0 TPS & phục hồi 970 ms, nêu đúng giới hạn loopback/fixed leader |

*Lưu ý sau buổi demo:* Dừng sạch cụm bằng `powershell -NoProfile -ExecutionPolicy Bypass -File scripts/stop-all-nodes.ps1`. **Tuyệt đối không xóa lock SQLite** để cứu demo trên cùng chain.

---

## 3. Phương án dự phòng (Backup Plan)

Nếu máy chiếu/máy demo gặp sự cố cổng TCP, thiếu mạng hoặc thời gian bị rút ngắn:
1. **Không cần Internet:** Slide [docs/demo/slides.html](slides.html) và bộ ảnh/biểu đồ đều chạy 100% offline; frontend đã có thể chạy từ bản build tĩnh `frontend/dist/`.
2. **Bằng chứng tĩnh đã kiểm chứng sẵn trong repo:**
   - 4 ảnh chụp luồng T28 thật trên trình duyệt: `docs/demo/w4-evidence/T28/{offline,proposed,committed,certificate}.png`.
   - 2 biểu đồ SVG thật từ 27 lượt W5: `experiments/runs/w5-main/report/{performance,quorum}.svg`.
   - Log & bảng tổng hợp thật: `docs/demo/w4-evidence/report.json`, `experiments/runs/w5-main/runs.csv`, `experiments/runs/w5-consensus-analysis/summary.json`.
3. **Video dự phòng:** Nhóm quay sẵn 1 video ~5–8 phút ghi lại đúng chuỗi 8 bước ở mục 2 trên bản tag release (`v1.0-demo`) trước buổi bảo vệ và công bố rõ với hội đồng nếu phải phát video dự phòng.

---

## 4. Nhật ký 2 lần tổng duyệt (Bắt buộc trước bảo vệ)

| Lần tổng duyệt | Ngày / Giờ | Commit / Tag | Thành viên tham gia | Thời lượng thực tế | Lỗi phát hiện & khắc phục | Kết quả |
|---|---|---|---|---|---|---|
| Tổng duyệt 1 | *(chưa chạy)* | — | TV1, TV2, TV3, TV4 | — | — | `Not run` |
| Tổng duyệt 2 | *(chưa chạy)* | — | TV1, TV2, TV3, TV4 | — | — | `Not run` |

---

## 5. Bộ 12 câu hỏi bảo vệ trọng tâm (Mục 22 Kế hoạch)

| # | Câu hỏi | Ý chính trả lời | Phụ trách chính |
|---|---|---|---|
| 1 | Blockchain khác danh sách block lưu JSON ở đâu? | Có kiểm chứng chữ ký giao dịch, liên kết hash mật mã, nhiều bản sao độc lập (4 tiến trình/4 DB) và quy tắc đồng thuận 3/4 có certificate. | TV1 |
| 2 | Vì sao băm lại cả chuỗi vẫn chưa đủ chống sửa? | Kẻ tấn công có thể băm lại chuỗi cục bộ; node trung thực còn xác minh `CommitCertificate` (3/4 chữ ký Ed25519 của validator trong genesis) và replay state từ genesis (`T25`, `T26`). | TV1 / TV3 |
| 3 | Tại sao ngưỡng chốt là 3/4? | Theo $n = 3f + 1$ ($f = 1$), hai quorum 3 giao nhau ít nhất $3 + 3 - 4 = 2$ node → luôn có ít nhất $2 - 1 = 1$ validator trung thực không ký hai giá trị xung đột. | TV2 |
| 4 | Chữ ký Ed25519 chứng minh điều gì? | Chứng minh chủ khóa riêng ký đúng thông điệp/ngữ cảnh (`MINIVOTING-V1/<domain>`); **không** tự chứng minh số dư đủ hay nonce đúng (phải kiểm nghiệp vụ riêng). | TV1 |
| 5 | Leader có quyền tự quyết chốt block không? | Không. Leader chỉ đề xuất (`PROPOSE`); mọi validator tự thực thi lại block, đối chiếu `state_hash` và phải đủ 3/4 chữ ký `COMMIT` mới tạo finality. | TV2 |
| 6 | `PREPARE` khác `COMMIT` thế nào? | `PREPARE` xác nhận đồng ý thứ tự đề xuất và khóa `block_hash`; node chỉ phát `COMMIT` sau khi có `PreparedCertificate` (3 `PREPARE`); finality chỉ xảy ra khi có `CommitCertificate` (3 `COMMIT`). | TV2 |
| 7 | Hệ thống có phải PBFT đầy đủ không? | Không — đây là bản lõi giáo dục lấy cảm hứng PBFT (PBFT-inspired), cố định leader `node1` (`view = 0`), chưa cài `VIEW-CHANGE`/`NEW-VIEW` hay checkpoint. | TV2 / TV4 |
| 8 | Một node hỏng thì mạng còn chạy không? | Nếu **1 follower** hỏng và leader + 2 follower còn lại liên lạc tốt → vẫn đủ 3/4 để chốt (`T18`, E3 `offline`). Nếu **leader** hỏng → bản lõi dừng an toàn (`T19`), không hạ quorum. | TV2 / TV3 |
| 9 | Vì sao restart phải nhớ phiếu đã ký? | Nếu quên phiếu/lock cũ, node trung thực có thể ký cho hash khác cùng height sau khi khởi động lại, phá vỡ giả định không ký hai lần và gây fork (`T22`, `T29`). | TV2 / TV3 |
| 10 | Đồng bộ chọn chuỗi nào? | Không chọn chuỗi dài nhất mù quáng (`T25`); kéo tuần tự từ `committed_height + 1`, xác minh chữ ký leader + 3/4 `CommitCertificate` và replay từng block từ trạng thái tin cậy. | TV3 |
| 11 | 4 node chạy trên 1 máy có phải phân tán không? | Mô phỏng độc lập ở tầng tiến trình OS, cổng TCP, khóa ký và file SQLite; tuy nhiên vẫn chung miền lỗi vật lý (CPU/ổ đĩa/nguồn) của một laptop — đã nêu rõ giới hạn trong báo cáo. | TV3 / TV4 |
| 12 | Test pass 100% có chứng minh an toàn tuyệt đối không? | Không. 30/30 `T01–T30`, 466 tests và 27/27 lượt W5 (`0` fork) chỉ chứng thực trong phạm vi kịch bản và giả định mô hình `n = 4, f ≤ 1`, không thay thế chứng minh hình thức trên mọi lịch mạng. | TV4 / TV2 |
