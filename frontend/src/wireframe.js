export const screens = [
  ['network', 'Mạng validator'], ['transaction', 'Giao dịch'],
  ['account', 'Tài khoản'], ['block', 'Block explorer'],
  ['certificate', 'Certificate'], ['timeline', 'Vote timeline'],
]
export const txStates = {
  pending: ['Đang chờ', 'Node đã tiếp nhận giao dịch. Số dư trên sổ cái chưa thay đổi.'],
  proposed: ['Đã đề xuất', 'Giao dịch đang chờ đồng thuận. Block chưa chốt nên số dư trên sổ cái chưa thay đổi.'],
  committed: ['Đã chốt', 'API tra cứu đọc được giao dịch trong block đã chốt kèm certificate.'],
  rejected: ['Đã loại cục bộ', 'Node còn dấu vết loại với mã lý do; đây là quan sát tại node nguồn.'],
  'local-unknown': ['Node chưa biết', 'Node không giữ thông tin ID này; không suy ra cả mạng đã từ chối.'],
}
