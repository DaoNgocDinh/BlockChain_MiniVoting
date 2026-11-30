# Chương TV2 · Đồng thuận

Tác giả: @germnguyen. Review TV1/TV3. Trạng thái: khung W1, chờ tác giả viết.

Khung này thuộc bộ bàn giao TV4-W1 tại PR #29, chưa phải chương hoàn chỉnh hoặc
đặc tả TV2-W1. Phần đặc tả do TV2 phụ trách ở
[PR #25](https://github.com/DaoNgocDinh/BlockChain_MiniVoting/pull/25)
theo [issue #2](https://github.com/DaoNgocDinh/BlockChain_MiniVoting/issues/2).
TV2 bổ sung nội dung và bằng chứng theo module của mình trước khi TV4 tổng hợp báo cáo.

## Thiết kế cần giải thích

n=4, q=3, tối đa một Byzantine; giao quorum; PROPOSE/PREPARE/COMMIT,
mọi validator kể cả leader bỏ phiếu; context ký, unique sender, prepared/lock,
persist-before-send, early votes, timeout/retry và state machine.

## Cài đặt và ví dụ cần bổ sung

Link đặc tả đã thống nhất, source/commit `src/consensus`, transport giả và lịch
messages có seed; phân biệt local counts với certificate được verify toàn bộ.

## Bằng chứng và giới hạn

Gắn run T10–T17, T19/T22/T29 và message counts thật; hiện **Not run**.
Tách safety/liveness. Fixed leader lỗi hoặc split vote có thể stall; không phải
PBFT đầy đủ, không khẳng định chống hai Byzantine hoặc view change tự động.
