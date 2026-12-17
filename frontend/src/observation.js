import { txStates } from './wireframe.js'

const disconnected = new Set(['OFFLINE', 'TIMEOUT', 'HTTP_502', 'HTTP_504'])

export function nodeSignal(health, status) {
  if (disconnected.has(health?.error) || disconnected.has(status?.error)) {
    return ['Mất kết nối', 'offline']
  }
  if (status?.error === 'NODE_HALTED') return ['Đã dừng an toàn', 'offline']
  if (health?.error) return ['Lỗi kiểm tra API', 'attention']
  if (status?.error === 'NODE_SYNCING') return ['Đang đồng bộ', 'sync']
  if (status?.error) return ['Không đọc được trạng thái', 'attention']
  const state = status?.data?.consensus_state
  if (state === 'SYNCING' || status?.data?.sync_state === 'SYNCING') return ['Đang đồng bộ', 'sync']
  if (state === 'STALLED') return ['Chờ đủ phiếu', 'attention']
  if (state === 'LEADER_UNAVAILABLE') return ['Chưa nhận đề xuất', 'attention']
  if (!health || !status) return ['Đang kiểm tra', 'neutral']
  if (!health.data?.consensus_ready || !state || status.data.sync_state !== 'SYNCED') {
    return ['Chưa sẵn sàng', 'attention']
  }
  return ['Sẵn sàng', 'good']
}

// Only a GET lookup from the selected node can establish finality on this screen.
export function lookupCopy(result, nodeId, txId) {
  const tx = result?.data
  if (result?.status !== 200 || !tx || tx.observed_node_id !== nodeId || tx.tx_id !== txId
      || typeof tx.status !== 'string' || !Object.hasOwn(txStates, tx.status)) return null
  if (tx.status === 'committed' && (!Number.isSafeInteger(tx.height) || tx.height < 1
      || typeof tx.block_hash !== 'string' || !/^[0-9a-f]{64}$/.test(tx.block_hash))) return null
  return txStates[tx.status]
}
