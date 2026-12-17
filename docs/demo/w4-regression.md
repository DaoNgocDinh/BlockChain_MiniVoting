# W4 · Chạy lại T01–T30 và kiểm tra dashboard trên bốn node

[Issue #16](https://github.com/DaoNgocDinh/BlockChain_MiniVoting/issues/16) · [Ma trận](../test-matrix.md)

## Chuẩn bị

Dùng Python 3.12–3.14, Node 24 và Chrome. Chạy từ thư mục gốc, trong môi trường
Python riêng đã kích hoạt. Playwright chỉ cần cho T28 trên trình duyệt.

```powershell
python -m pip install -r requirements-lock.txt
python -m pip install playwright==1.66.0
npm ci --prefix frontend
python -m scripts.w4_regression --ui --runner DaoNgocDinh
```

Thay tên người chạy khi bàn giao. Nếu máy chỉ có Edge, đặt
`$env:W4_BROWSER = "msedge"`. Có thể dùng Chromium do Playwright cài bằng
`python -m playwright install chromium` và đặt `$env:W4_BROWSER = "chromium"`.
T28 tự build rồi chạy Vite preview và trình duyệt headless.

## Chạy từng phần

```powershell
python -m scripts.w4_regression --cases T27 --seed 42 --count 6 --interval-ms 250 --max-amount 25
python -m scripts.w4_regression --cases T28 --ui
python -m scripts.w4_regression --cases T22 T23 T24 T25 T26
```

Mỗi lần chạy tạo thư mục mới trong `.run/w4/` và in đường dẫn ngay khi bắt đầu.
`report.json` ghi commit, cờ thay đổi chưa commit, người chạy, môi trường, lệnh,
thời gian có múi giờ và từng pytest node ID. `pytest.log` giữ kết quả chi tiết.
Bộ chạy ghép mã Txx trong tên hàm, kể cả khi một hàm kiểm nhiều mã, và
bổ sung các ca không có mã qua bảng `EXTRA` trong `scripts/w4_regression.py`.
Mỗi hàm chỉ chạy một lần. Các test không có ánh xạ vẫn thuộc bộ `python -m pytest`.

- `pass` khi có test tương ứng và mọi ca đã đạt.
- `fail` khi có lỗi, kể cả lỗi thiết lập hoặc dọn dẹp.
- `not-run` khi không chọn, thiếu ca hoặc có ca bị bỏ qua mà chưa có lỗi.
  Thiếu `--ui` thì T28 vẫn là `not-run` dù kiểm tra API đã đạt.
- Thoát 0 khi mọi mã được chọn đã đạt. Nếu pytest báo lỗi, giữ mã thoát của
  pytest. Nếu pytest thành công nhưng còn mã được chọn chưa chạy đủ, thoát 2.

## T27 · Tái tạo đầu vào và kiểm tra ledger

Bộ chạy khởi tạo riêng bốn tiến trình Uvicorn trên cổng loopback tạm, bốn DB,
ba ví và genesis thử nghiệm. Các danh tính cố định có thể suy ra từ mã test,
chỉ dùng trong cụm tạm. Không cần chạy script khởi tạo ví hoặc node trên máy.
Các tiến trình được dừng khi thoát bài test.

`T27/plan.json` ghi cấu hình, ID chuỗi, genesis hash, lịch gửi tính từ lúc bắt đầu,
giao dịch ký bằng hàm của TV1, state hash dự kiến từng bước và số dư/nonce cuối.
Cùng phiên bản, seed và cấu hình cho cùng byte của tệp. So sánh hai bản bằng
`Get-FileHash` hoặc trường `digest` (SHA-256 phần kế hoạch trước khi thêm digest).
Seed điều khiển chọn ví và số tiền, không điều khiển thời gian thật, cổng hay
timestamp block. Giá trị hash block có thể khác giữa hai lần chạy.

Mỗi lần gửi một giao dịch tới node1 sau mốc dự kiến và sau khi cả bốn node đã
chốt giao dịch trước. Lịch là tải mục tiêu, không phải cam kết TPS. Ghi thời điểm
UTC, độ lệch và thời gian chờ bằng đồng hồ đơn điệu trong `events.jsonl`.
Kiểm tra mọi height từ genesis, xác minh proposal và COMMIT theo registry, so
khớp từng hash và giao dịch, replay lại chuỗi và so mọi tài khoản ở cả bốn node.
Xem địa chỉ cổng và genesis công khai trong `topology.json` và `genesis.json`.

## T28 · Từ HTTP 202 đến khi chốt

1. Đợi bốn thẻ hiển thị tip, dừng node3 và node4. Kiểm tra hai thẻ mất
   kết nối và không còn tip cũ.
2. Gửi một giao dịch ký qua giao diện. Ở ngưỡng 2/4, kiểm tra biên nhận 202,
   trạng thái đề xuất và STALLED, height 0, số dư và nonce vẫn như genesis.
3. Khởi động lại node3 và node4. Chờ cả bốn API xác nhận cùng block,
   kiểm tra giao diện tự chuyển sang Đã chốt và đối chiếu lại ledger.
4. Đọc Vote timeline ở height 1. Đối chiếu các chữ ký hiện trên giao diện
   với dữ liệu của node1. Lưu các ảnh PNG và phản hồi HTTP trong `T28/`.

T28 dùng một giao dịch với cùng seed và giới hạn số tiền như T27. Lỗi kết nối
trong `vite.log` lúc hai node ngừng là tín hiệu dự kiến của kịch bản này.
Ảnh và log chỉ phản ánh lần chạy ghi trong báo cáo. Kiểm tra tệp trước khi
chia sẻ và không đưa khóa, DB hay toàn bộ thư mục tạm lên Git.
