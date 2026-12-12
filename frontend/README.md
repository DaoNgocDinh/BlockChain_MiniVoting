# Dashboard · TV4

Node.js **24.21.0** (`.nvmrc`), dòng Node 24.x; máy bàn giao dùng npm **12.2.1**.
`package-lock.json` v3 pin cây phụ thuộc. CI dùng Node từ `.nvmrc` và `npm ci`.

```powershell
cd frontend
npm ci
npm run dev
```

Mở URL Vite in ra, mặc định http://127.0.0.1:5173. Proxy chuyển `/api/node1`…
`/api/node4` tới cổng 8001…8004. Dev proxy không phải cấu hình production.
Nếu dùng nvm, chạy `nvm install 24.21.0` và `nvm use 24.21.0` theo công cụ của bạn.

## Chạy dashboard

- Màn Mạng validator cập nhật health/status của cả bốn node. Chọn **Xem phiếu**
  để mở round hiện tại hoặc nhập height cần đối chiếu. Tab Certificate lấy
  height đã chốt mới nhất từ node đã chọn.
- Chi tiết và cách chạy smoke test bốn node ở [hướng dẫn demo W3](../docs/demo/w3-dashboard.md).

- **Kết nối thật** là mặc định. Chọn node cho giao dịch, tài khoản và block.
  Mạng validator đọc riêng health và status. API scaffold có thể trả 503 dù
  health báo tiến trình đang phản hồi.
- **Dữ liệu mẫu** chạy từ fixture công khai. Chọn **Chờ proposal**, mở Giao dịch
  và điền JSON mẫu để demo HTTP 202. Dùng **Block đã chốt** để xem giao dịch đã
  chốt, snapshot tài khoản và certificate. Màn mẫu luôn hiển thị nhãn nguồn.
- **Ví thật** trên nhánh có CLI của TV1 xuất JSON bằng
  `scripts/wallet.py sign --key-file <wallet-key> --recipient <address> --amount 20 --nonce 1 --output data/tx1.json`.
  Dán nội dung `data/tx1.json` vào dashboard rồi chọn gửi đến node local.
  HTTP 202 hiển thị tiếp nhận. Nút tra cứu đọc kết quả riêng từ node.
- Xem yêu cầu review và các kịch bản tại [docs/ui.md](../docs/ui.md).

```powershell
npm run lint
npm test
npm run build
```

`npm test` kiểm tra adapter, receipt 202, nguồn mô phỏng, round và context
certificate. Kiểm thử T27/T28 cần backend tích hợp và bốn node thật.

Khi đổi dependency, dùng `npm install` có chủ đích, commit cả package/lockfile,
rồi kiểm lại `npm ci`, lint/test/build. Không dùng `npm install` thay `npm ci` trong CI.
