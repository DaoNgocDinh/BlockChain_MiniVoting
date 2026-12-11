export const screens = [
  ['network', 'Mạng validator'], ['transaction', 'Giao dịch'],
  ['account', 'Tài khoản'], ['block', 'Block explorer'],
  ['certificate', 'Certificate'], ['timeline', 'Vote timeline'],
]
export const txStates = {
  pending: ['Đang chờ', 'Node đã nhận cục bộ; chưa có block chốt. HTTP 202 chỉ xác nhận accepted.'],
  proposed: ['Đã đề xuất', 'Có trong proposal hợp lệ tại node; chưa cập nhật số dư committed.'],
  committed: ['Đã chốt', 'API tra cứu đọc được giao dịch trong block đã chốt kèm certificate.'],
  rejected: ['Đã loại cục bộ', 'Node còn dấu vết loại với mã lý do; đây là quan sát tại node nguồn.'],
  'local-unknown': ['Node chưa biết', 'Node không giữ thông tin ID này; không suy ra cả mạng đã từ chối.'],
}
