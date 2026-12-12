# Dashboard MiniVoting · TV4

## W3 · Explorer và vote timeline

[Issue #12](https://github.com/DaoNgocDinh/BlockChain_MiniVoting/issues/12)
mở rộng dashboard W2 theo [hợp đồng API v1](api-contract.md).

- Mỗi thẻ node đọc `/health` và `/status` độc lập. Dashboard đọc lại khoảng
  1,5 giây sau mỗi phản hồi. Khi health báo lỗi, thẻ hạ trạng thái kết nối và
  bỏ height, tip và phase cũ. Khi health còn đáp ứng nhưng status trả 503,
  thẻ vẫn báo API có phản hồi và hiện mã lỗi từ status.
- Chọn **Xem phiếu** trên một thẻ để theo dõi `/consensus/{height}` của node
  đó. Mặc định dùng target height từ status. Có thể nhập height cụ thể hoặc
  quay về round hiện tại. Bảng gồm thứ tự, thời điểm node quan sát, peer,
  sender, pha, block hash, kết quả và lý do. Sender của phiếu invalid được
  ghi là danh tính khai báo. Round đã chốt có thể trả lịch sử sự kiện trống.
- Explorer hiện các giao dịch trong block và certificate đã trả về từ node.
  Tab Certificate mặc định mở height đã chốt mới nhất của node nguồn.
  UI kiểm tra height, hash, context và cấu trúc danh sách người ký trước khi
  hiện certificate. Node xác minh chữ ký, và smoke test kiểm tra lại bằng
  public key trong genesis.
- Màn giao dịch đọc trạng thái từ lookup. Biên nhận POST ghi node xử lý và
  cho biết giao dịch mới hay đã biết. Số dư và nonce lấy từ snapshot đã chốt.
  Khi API trả `Retry-After` theo v1, UI hiện thời gian chờ.

Xem điều kiện chạy và quy trình đối chiếu trên bốn node trong
[hướng dẫn demo W3](demo/w3-dashboard.md).

## W2 · Hồ sơ dashboard và ví demo

Phần dưới ghi lại phạm vi bàn giao W2.

[Issue #8](https://github.com/DaoNgocDinh/BlockChain_MiniVoting/issues/8) mở rộng
[wireframe W1 đã merge](https://github.com/DaoNgocDinh/BlockChain_MiniVoting/pull/29)
theo [hợp đồng API v1](api-contract.md).

- **Kết nối thật** gửi request qua proxy Vite đến node local được chọn. Màn tổng
  quan đọc health và status riêng cho cả bốn node. Màn giao dịch đọc trạng thái
  theo ID, màn tài khoản lấy số dư và nonce đã chốt, explorer đọc trang block và
  chi tiết block đã chốt. Certificate lấy từ chi tiết block dương. UI gắn node
  nguồn cho account và block theo request và hiển thị trực tiếp phase của
  `NodeStatus`, gồm cả khi STALLED ở PREPARE hoặc COMMIT.
- **Dữ liệu mẫu** dùng adapter riêng và fixture wire công khai. UI luôn gắn nhãn
  mẫu. Thay kịch bản đặt lại trạng thái mô phỏng. Mô phỏng có tình huống health
  còn phản hồi khi status trả 503, mất kết nối, chờ hai COMMIT và block đã chốt.
- **Ví CLI** xuất JSON giao dịch qua `wallet.py sign --output data/tx1.json`.
  Dán JSON vào màn Giao dịch, chọn node rồi bấm gửi. Frontend kiểm tra cấu trúc
  và kích thước, chuyển nguyên văn JSON đến `POST /transactions` mỗi lần bấm.
  Khóa ví ở CLI. Node chịu trách nhiệm xác minh chữ ký. Với HTTP 202, UI báo đã
  tiếp nhận và cho tra cứu ID. Badge đã chốt đến từ GET lookup đã báo committed
  có height/hash. Số dư đến từ GET account của node nguồn.
- Đọc và gửi thực có thể trả `CONSENSUS_NOT_READY` khi backend còn là scaffold.
  Adapter hiện mã lỗi, không tự tiếp tục gửi lại và không lấy dữ liệu mẫu thay
  response thật. Vote timeline thật tiếp tục theo issue #12 (W3).

### Kịch bản review W2

1. Chạy `npm ci` rồi `npm run dev` trong frontend. Mở ở chế độ Kết nối thật,
   đối chiếu lỗi mạng hoặc 503 với API local.
2. Chọn Dữ liệu mẫu → Chờ proposal → Giao dịch → Điền giao dịch mẫu → Gửi vào
   mô phỏng. Xác nhận HTTP 202 rồi tra cứu thấy đang chờ. Mở Tài khoản và đối
   chiếu số dư/nonce không giảm sau submit.
3. Chọn Block đã chốt. So sánh giao dịch đã chốt với chi tiết height 1 và
   certificate trong fixture. Height 0 hiển thị genesis.
4. Xem hai tình huống STALLED ở PREPARE/COMMIT và đối chiếu phase trên thẻ node.
   Chuyển lại Kết nối thật để kiểm tra toàn bộ dữ liệu mẫu biến mất.

TV3 review máy khách HTTP, DTO và luồng lỗi. TV2 review cách hiển thị phase,
trạng thái giao dịch và certificate. Cần backend tích hợp để kiểm tra gửi thật
xuyên suốt và nghiệm thu trên bốn node.

## W1 · Hồ sơ wireframe

Phần dưới ghi lại thiết kế tại thời điểm bàn giao W1.

Phạm vi: [issue #4](https://github.com/DaoNgocDinh/BlockChain_MiniVoting/issues/4).
Chủ trì @DaoNgocDinh; review API @pvduc05, diễn giải consensus @germnguyen,
đối chiếu dữ liệu core @CaoDucDao. Trạng thái: **sẵn sàng review, chưa được nhóm thông qua**.

## Chạy và review

Tại `frontend`, dùng Node 24.21.0 (`.nvmrc`), `npm ci`, `npm run dev`.
Mở URL Vite hiển thị. Chọn từng màn ở menu; mọi điều khiển dùng được bằng Tab,
Enter/Space và phím mũi tên của select. Hash có thể mở đầy đủ và chọn để sao chép.
Kiểm tra ở desktop, 375px và ngang điện thoại; bảng dài cuộn trong khung.

- **Kết nối thật** là mặc định: chỉ màn mạng đọc GET `/health` và `/status`
  của bốn node qua proxy local. Timeout 3 giây; đọc lúc mở màn/nhấn Kiểm tra lại,
  không polling nền ở W1. Có nguồn node và thời gian hoàn tất quan sát. Khi kiểm tra lại,
  xóa snapshot cũ để tránh hiển thị online từ dữ liệu cũ.
- **Wireframe mẫu**: nhãn cố định trên mọi màn; dữ liệu bố cục chỉ nằm trong module
  `src/wireframe.js` và component mẫu. Chuyển sang mẫu unmount màn thật và hủy request
  đang chờ. Không có fallback từ lỗi API sang dữ liệu mẫu. Request đã gửi có thể đã tới server.
- Màn ledger thật chưa tích hợp hiển thị lời giải thích và nút mở wireframe.
  Đây là wireframe W1, chưa phải dashboard tích hợp W2/W3. Không có POST, ký phiếu,
  nút commit, private key validator hoặc chứng chỉ giả có chữ ký.

## Bố cục và hợp đồng trường

Menu trái trên desktop, lưới menu trên điện thoại; tiêu đề → nguồn dữ liệu →
điều khiển kịch bản → nội dung → chú thích. Dùng màu kèm nhãn chữ, focus rõ,
heading theo cấp, label cho select, caption cho bảng và liên kết bỏ qua menu.

| Màn | Thành phần wireframe | Nguồn API dự kiến khi tích hợp |
|---|---|---|
| Mạng validator | 4 node, vai trò, health, consensus_ready; committed_height, target_height, phase, sync_state, tip_hash mẫu; PREPARE/COMMIT theo round | `/health`, `/status`, `/consensus/{height}` |
| Giao dịch | tx_id, status, observed_node_id, height/block_hash có thể null, reason; select 5 trạng thái | `/transactions/{tx_id}`, phản hồi POST `/transactions` từ ví TV1 |
| Tài khoản | address, balance nguyên, nonce, committed_height, tip_hash của snapshot | `/accounts/{address}` |
| Block explorer | height, proposer_id, timestamp_ms, transaction_count, block_hash, prev_hash, state_hash, hướng đọc certificate | `/blocks`, `/blocks/{height}` |
| Certificate | context version/chain/height/view/COMMIT/hash, danh tính signer, vị trí chữ ký và kết quả xác minh từ node | `FinalizedBlock.certificate` hoặc `ConsensusView.certificate` |
| Timeline | seq, observed_at_ms, peer_id, sender_id, phase, block_hash, outcome, reason | `ConsensusView.events` |

Block list dự kiến tăng theo height, `from_height` bao gồm, limit mặc định 20 (1–50).
Height 0 dùng genesis, `timestamp_ms=null`; block dương dùng proposal + certificate.
W1 chỉ review bố cục và quy tắc trang, chưa thực hiện truy vấn/phân trang.
Node nguồn/timestamp không được lấy từ dữ liệu mẫu khi ở chế độ thật.

`observed_node_id` là trường payload của `TxSubmission` và `TxLookup`.
`AccountView`, `BlockPage` và `BlockRecord` không có trường này: nhãn node nguồn
trên màn Tài khoản/Block do frontend gắn theo node được gọi (`readNode.nodeId`),
không yêu cầu backend bổ sung field. Khi tích hợp, giữ metadata nguồn này cùng
snapshot của response, không đổi nhãn nguồn theo node đang chọn cho request khác.

## Quy tắc trạng thái cần nhóm xác nhận

| Trạng thái | Cách trình bày và giới hạn |
|---|---|
| accepted / HTTP 202 | Đã nhận cục bộ; không phải trạng thái committed, không đổi balance |
| pending | Trong mempool cục bộ, height/block_hash null |
| proposed | Trong proposal; có height/hash nhưng chưa ghi sổ |
| committed | Đọc được bản ghi đã chốt kèm certificate; không suy từ timer hoặc count |
| rejected | Dấu vết loại tại node, kèm reason; không kết luận toàn mạng |
| local-unknown | Node không biết ID; không đổi thành rejected |
| COMMITTING, 2 COMMIT | Chờ chữ ký thứ ba hợp lệ, chưa chốt |
| STALLED | Hiển thị pha kẹt và count cục bộ; không giảm quorum hay mở khóa |
| LEADER_UNAVAILABLE | Chờ leader cố định; không hứa tự bầu leader |
| SYNCING | Health ready=false; ledger chỉ đọc snapshot chốt an toàn nếu có |
| DECIDED | Mẫu thể hiện điều kiện chốt, không tự xác minh proof ở trình duyệt |
| 503 CONSENSUS_NOT_READY | Hiện mã lỗi, để trống ledger; health vẫn có thể phản hồi |
| NETWORK_OR_INVALID_RESPONSE | Không đọc được API; có thể là lỗi mạng, timeout hoặc dữ liệu sai, không khẳng định process đã chết |

Timeline phân biệt valid, invalid, duplicate, buffered, equivocation. Sender trên
event invalid là danh tính **khai báo**. Chỉ unique valid sender đúng context tăng
quorum; event buffered/duplicate không tự tăng count. Events có thể rỗng sau restart.
Peer giao nhận và sender ký là hai trường riêng, phải tách khi tích hợp.

## Đối chiếu hợp đồng và phạm vi review W1

Căn cứ W1: kế hoạch mục 7–11, 15, 17 và hợp đồng ở
[PR #27](https://github.com/DaoNgocDinh/BlockChain_MiniVoting/pull/27), đã merge vào
`main` tại commit `2557e6b`. Đối chiếu dưới đây dùng bản hợp đồng `2d86602`
và nhánh API của [PR #28 tại c23b76c](https://github.com/DaoNgocDinh/BlockChain_MiniVoting/tree/c23b76c22312fdacd90744df3be4a41ec38338f7).
Việc đọc nhánh API và phản hồi reviewer không thay thế kiểm thử tích hợp bốn node.

| Nội dung | Kết quả đối chiếu / trách nhiệm frontend |
|---|---|
| Envelope lỗi | Hợp đồng v1 và scaffold cùng dùng `detail.code`. Adapter vẫn đọc `error.code` để tương thích với response ngoài hợp đồng; đây không phải schema v1 thứ hai. |
| Hạn mức từng route | Bản API `c23b76c` đã dùng 4 KiB cho tx/vote, 512 KiB cho proposal/finalized, mempool 1.024 và early votes 50. Các mức 64 KiB/1 MiB/1.000 trong ghi chú W1 ban đầu đã lỗi thời. |
| Wire và định tuyến | API `c23b76c` dùng protocol_version = 1, `Cache-Control: no-store`, hai route tĩnh `/consensus/proposal`, `/consensus/status` trước `/consensus/{height}`. |
| DTO ledger | Bố cục dựa trên `NodeStatus`, `TxLookup`, `BlockRecord`, `ConsensusView`. Adapter W1 chỉ đọc health/status; ledger/round thật còn thuộc W2/W3. |
| Nguồn quan sát | TxLookup/TxSubmission có observed_node_id; account/block dùng metadata của adapter như mô tả ở trên. |

PR #29 bàn giao **TV4-W1 theo issue #4**: wireframe, ma trận test và khung báo cáo.
Đặc tả consensus TV2-W1 thuộc
[issue #2](https://github.com/DaoNgocDinh/BlockChain_MiniVoting/issues/2) và
[PR #25](https://github.com/DaoNgocDinh/BlockChain_MiniVoting/pull/25).
`docs/report/consensus.md` là khung chương để TV2 viết, không phải bằng chứng đã
bàn giao đặc tả hoặc cài đặt consensus. Nhờ TV2 review trong phạm vi dashboard:
accepted/committed, quorum, phase/counts, certificate, stall/sync và sender khai báo.
TV1 tiếp tục review account/block/genesis và ranh giới ví/CLI; TV3 review DTO/API.

## Checklist review trên PR

- [ ] TV3 review sáu màn và bảng endpoint/trường, lỗi 503, source node, nullable fields.
- [ ] TV2 review accepted ≠ committed, quorum 3 danh tính, hai COMMIT còn chờ,
  fixed leader, trạng thái stall/sync và sender khai báo.
- [ ] TV1 đối chiếu account/block/genesis và ranh giới ví với validator keys.
- [ ] Cả nhóm xem mẫu rồi chuyển về thật, xác nhận lỗi API không nhận mẫu thay thế.

Các ô này cần phản hồi thực của thành viên; chỉ merge sau review theo CONTRIBUTING.
