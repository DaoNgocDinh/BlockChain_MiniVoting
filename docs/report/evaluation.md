# Khung kiểm thử và thực nghiệm

Chủ trì TV4; TV2 review kết luận consensus, TV3 review môi trường, TV1 validity.
W4 kiểm tra tính đúng đắn. Thực nghiệm hiệu năng và biểu đồ thuộc W5.

## Phương pháp W4–W5

[Bộ chạy W4](../demo/w4-regression.md) ghi các kết quả theo mã kiểm thử
và commit. T27 dùng ba ví, tải tuần tự và một giao dịch mỗi block. Kế hoạch
được ký và tính sẵn trạng thái mong đợi trước lúc gửi. Sau khi cả bốn node chốt,
bộ chạy đối chiếu block hash ở từng height, xác minh certificate và phát lại
giao dịch từ genesis. T28 dùng trình duyệt theo dõi một giao dịch khi chỉ có
hai node hoạt động rồi khôi phục đủ bốn node. Các mốc thời gian bao gồm
chi phí quan sát qua API. Kết quả từng lần chạy ở [ma trận](../test-matrix.md).

Theo kế hoạch mục 16–17: baseline, tắt follower/leader, duplicate, partition,
restart/sync, workload và tham số batch/timeout. Ghi seed, warm-up, cửa sổ đo,
số lần lặp, toàn bộ config có hiệu lực, commit, OS/CPU/RAM và phiên bản thư viện.

## Chỉ số và dữ liệu đầu vào

- TPS: số ID tx duy nhất committed trong cửa sổ / số giây cửa sổ; không đếm accepted.
- Latency: từ lần gửi đầu đến quan sát committed trên cùng đồng hồ đơn điệu client;
  báo p50/p95/p99, định nghĩa chính xác tập mẫu và phương pháp percentile khi có script.
- Báo riêng submitted, accepted, committed, rejected và unfinished; giữ run lỗi.
- Consistency: hash mọi height chung, balances/nonces của bốn node; không chỉ so tip height.
- Message count/bytes theo phase và số lần retry, đối chiếu log thô; môi trường cùng
  laptop có giới hạn, không suy ra thông lượng mạng production.

## Bảng kết quả chờ thực chạy

| Kịch bản / run | Seed/config/commit | Committed/rejected/unfinished | TPS / latency | Artifact | Kết quả |
|---|---|---|---|---|---|
| Baseline và fault runs W5 | Chưa có | Chưa đo | Chưa đo | — | Not run |

Bổ sung raw CSV, script tính và biểu đồ có đơn vị, nhãn run/commit, độ biến thiên
khi có lần lặp. Mỗi kết luận phải dẫn run và nêu giới hạn; liên kết [ma trận](../test-matrix.md).
