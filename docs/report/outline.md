# Khung báo cáo MiniVoting

Bản tổng hợp cuối cùng theo kế hoạch mục 20.1 nằm tại [final-report.md](final-report.md), kèm [báo cáo kiểm thử tổng hợp](test-report.md), [slide thuyết trình offline](../demo/slides.html) và [kịch bản demo 10 phút](../demo/w6-demo-script.md).
Tham khảo 25–40 trang nội dung chính nếu giảng viên không có mẫu riêng.
TV4 tổng hợp, từng người tự viết và chịu trách nhiệm phần mình.

| Chương | Nội dung, người viết và tài liệu nguồn | Bằng chứng đã đối chiếu |
|---|---|---|
| 1. Giới thiệu | Cả nhóm; TV4 tổng hợp bài toán, mục tiêu, phạm vi bốn validator và phân công ([final-report.md](final-report.md)) | 22 PR đã merge (`#25`–`#47`), [phan-cong.md](../phan-cong.md) |
| 2. Cơ sở lý thuyết | TV1: hash/chữ ký/blockchain; TV2: RSM, Byzantine, quorum, so sánh Raft/PBFT vừa đủ | Chứng minh giao quorum `3/4`, nguồn `R1–R16` |
| 3. Phân tích và thiết kế | TV1: [data-model.md](../data-model.md); TV2: [protocol.md](../protocol.md); TV3: [api-contract.md](../api-contract.md), [deployment.md](../deployment.md) | Hợp đồng v1, sơ đồ 11 trạng thái, [wire-v1.json](../fixtures/wire-v1.json) |
| 4. Cài đặt | Bốn phần độc lập: [TV1 core](core.md), [TV2 consensus](consensus.md), [TV3 deployment](deployment.md), [TV4 dashboard](dashboard.md) | Source `main` (`4fb4547`), 466 Python tests + 16 frontend tests |
| 5. Kiểm thử và thực nghiệm | [TV4 đánh giá](evaluation.md) & [test-report.md](test-report.md); TV2 review consensus; TV3 review môi trường | [T01–T30](../test-matrix.md) (30/30 Pass), [w5-main](../../experiments/runs/w5-main/) (27/27 runs), [w5-consensus-analysis](../../experiments/runs/w5-consensus-analysis/) |
| 6. Kết luận | Cả nhóm: đạt/chưa đạt có căn cứ, giới hạn fixed leader/loopback, hướng mở rộng View Change | Đối chiếu 16 tiêu chí mục 23 trong [final-report.md](final-report.md) |
| Phụ lục | TV3/TV4: cài/chạy/dừng, bảng đóng góp thực tế, demo 10 phút, Q&A bảo vệ | [deployment.md](../deployment.md), [w6-demo-script.md](../demo/w6-demo-script.md), [slides.html](../demo/slides.html) |

## Quy tắc viết và tổng hợp

Mỗi phần có: mục tiêu → thiết kế → cài đặt thực tế → kiểm thử/evidence → giới hạn.
Phân biệt thiết kế đề xuất, code đã có và hành vi đã kiểm. Không chép source dài
thay giải thích. Link đến commit/file/artifact và nguồn tham khảo cho khẳng định.
Không gọi hệ thống là PBFT đầy đủ hoặc cam kết phục hồi leader tự động.

## Cổng tổng hợp W5/W6

- [x] Mỗi tác giả cập nhật chương của mình (`core.md`, `consensus.md`, `deployment.md`, `dashboard.md`, `evaluation.md`), reviewer xác nhận phần liên quan.
- [x] Từng claim safety/liveness gắn evidence và giả định; ghi rõ giới hạn fixed leader.
- [x] Chương thực nghiệm khớp CSV, công thức, đơn vị và config thực chạy (`w5-main`, `w5_report.py` exit 0).
- [x] Bảng đóng góp theo module/PR/test/tài liệu đối chiếu trực tiếp từ 22 PR đã merge.
- [ ] Gắn tag release cuối (`v1.0-demo`) sau khi hoàn tất checkout sạch máy thứ hai (`#23`) và 2 lần tổng duyệt toàn nhóm (`#21`–`#24`).
