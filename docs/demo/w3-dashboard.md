# Demo W3 · Từ giao dịch đến certificate

[Issue #12](https://github.com/DaoNgocDinh/BlockChain_MiniVoting/issues/12)
phụ thuộc vào việc tích hợp backend của #9, #10 và #11. Chạy demo trên cụm
riêng gồm bốn node `node1`…`node4` ở cổng 8001…8004, có cùng genesis và
tip đã chốt. Các ví và khóa dùng riêng cho demo. Đợi node sẵn sàng và tạm
dừng các workload khác trước khi gửi giao dịch.

## Kiểm tra trên dashboard

1. Mở frontend bằng `npm ci` và `npm run dev`, chọn **Kết nối thật**.
   Đối chiếu health, phase, sync, height và tip hash ở màn Mạng validator.
   Dừng một node demo ngoài lúc thử chốt và xác nhận thẻ bỏ dữ liệu cũ.
2. Khởi động lại cụm và ký giao dịch thử bằng CLI của TV1. Lưu JSON đã ký.
   Dán JSON vào Giao dịch, chọn node1 và gửi. Ghi lại biên nhận HTTP 202 và
   ID. Tra cứu ID để phân biệt pending/proposed với committed. Số dư ở màn
   Tài khoản phản ánh snapshot đã chốt của node được chọn.
3. Mở **Xem phiếu** từ node đang quan sát. Xem sender, pha, height, hash và
   thời gian. Ghi lại log liên quan nếu cần chứng minh trình tự. Khi giao
   dịch đã chốt, mở đúng height trong Block explorer và xem ít nhất ba
   danh tính cùng chữ ký trong certificate. Đối chiếu cùng block hash và
   account state ở cả bốn node. Các tập signer hợp lệ có thể khác nhau.

## Smoke test qua HTTP

Trên cụm demo ở trạng thái nghỉ, tạo một **giao dịch mới** đã ký phù hợp với
genesis, số dư và nonce của cụm. Dùng tệp JSON công khai được CLI xuất ra.
Smoke test gửi giao dịch một lần, chờ bốn node cùng báo đã chốt, đối chiếu
chuỗi và số dư, xác minh certificate bằng public key và gửi lại đúng JSON
để kiểm tra tính lặp an toàn. Khi chạy bài test, để bài test gửi giao dịch
thay cho nút gửi trên dashboard.

```powershell
$env:MINIVOTING_W3_TX_FILE = 'C:\path\to\fresh-signed-tx.json'
.\.venv\Scripts\python.exe -m pytest tests/integration/test_tv4_w3_live.py -v
Remove-Item Env:MINIVOTING_W3_TX_FILE
```

Pytest bỏ qua smoke test khi chưa đặt biến môi trường. Test dùng các endpoint
công khai và yêu cầu cả bốn node đã sẵn sàng. Dùng giao dịch mới cho mỗi lần chạy.
Giữ lại commit, genesis, ID giao dịch, log và ảnh ở từng giai đoạn để phục vụ
nghiệm thu. T27 cần thêm workload có seed. T28 cần một lượt kiểm soát được
khoảng chờ dưới quorum, xác nhận UI trong khoảng đó, rồi cho cụm chốt.
