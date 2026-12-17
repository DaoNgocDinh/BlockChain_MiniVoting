# Chương TV4 · Dashboard và điều phối kiểm thử

Tác giả: @DaoNgocDinh. Review TV3 về API, TV2 về diễn giải consensus.
Phạm vi W4 gồm giao diện theo dõi trạng thái và kiểm thử trên cụm cục bộ bốn node.

## Thiết kế và cài đặt W1

[Sáu màn wireframe](../ui.md) tách nguồn mẫu khỏi kết nối health/status thật,
hiển thị nguồn node/thời điểm, accepted/pending/proposed/committed/rejected/local-unknown,
snapshot tài khoản đã chốt, signer/certificate và timeline outcomes.
Frontend chỉ quan sát; không giữ validator key, ký phiếu hoặc chốt block.

## Quan sát giao dịch trong W2–W4

Ví ký bên ngoài trình duyệt. Dashboard gửi JSON một lần đến node đã chọn, giữ
biên nhận ban đầu và tự tra cứu đúng ID tại node đó. Chỉ kết quả tra cứu HTTP 200
có trạng thái committed, height dương và block hash hợp lệ mới hiển thị Đã chốt.
Khi chờ đồng thuận, nhãn STALLED đến từ trạng thái node. Giao diện không suy ra
giao dịch thất bại vì chờ lâu. Nếu node đang đồng bộ, số liệu có thể chậm hơn
các node khác. Lỗi kết nối thay thế dữ liệu trên thẻ để tránh hiện tip cũ.

Màn Vote timeline hiển thị sự kiện và chữ ký do API trả về. Dashboard kiểm tra
cấu trúc và ngữ cảnh, còn validator và bài kiểm thử xác minh chữ ký. Hai node
có thể có tập người ký khác nhau cho cùng một block.

## Bằng chứng và giới hạn

[Ma trận](../test-matrix.md) có T01–T30, chủ trì/review và evidence yêu cầu.
[Kịch bản W4](../demo/w4-regression.md) dùng trình duyệt với API trên loopback.
T27 kiểm tra ledger và T28 kiểm tra mất kết nối, dừng đồng thuận và khôi phục.
Kịch bản dừng hai tiến trình khác với phân vùng mạng 2–2 ở T20. Không lấy
chu kỳ cập nhật giao diện để tính độ trễ đồng thuận.
