import fixture from '../../docs/fixtures/wire-v1.json' with { type: 'json' }
import { nodes, parseSignedTransaction } from './api.js'

const { genesis_record: genesisRecord, finalized_block: finalizedBlock } = fixture
const { genesis, genesis_hash: genesisHash } = genesisRecord
const { proposal, certificate } = finalizedBlock
const { block } = proposal
const transaction = Object.freeze(fixture.transaction)
const observedAt = block.header.timestamp_ms + 1000
const hashPattern = /^[0-9a-f]{64}$/
const prepareVoters = fixture.prepare_votes.map((vote) => vote.sender_id).sort()
const commitVoters = Object.keys(certificate.signatures).sort()
const demoEvents = [
  ['node2', 'node2', 'PREPARE', 'valid', null],
  ['node2', 'node2', 'PREPARE', 'duplicate', null],
  ['node3', 'node3', 'COMMIT', 'buffered', null],
  ['node3', 'node4', 'COMMIT', 'invalid', 'INVALID_SIGNATURE'],
  ['node4', 'node4', 'PREPARE', 'equivocation', 'VOTE_CONFLICT'],
].map(([peerId, senderId, phase, outcome, reason], index) => ({
  seq: index + 1,
  observed_at_ms: observedAt + index,
  peer_id: peerId,
  sender_id: senderId,
  phase,
  block_hash: block.block_hash,
  outcome,
  reason,
}))

export const mockExamples = Object.freeze({
  transaction,
  accountAddress: transaction.sender,
  pendingTxId: '1'.repeat(64),
  rejectedTxId: '2'.repeat(64),
  unknownTxId: '3'.repeat(64),
  blockHeight: block.header.height,
})

const scenarios = {
  DECIDED: { label: 'Block đã chốt', state: 'WAIT_PROPOSAL', phase: 'PROPOSE' },
  WAIT_PROPOSAL: { label: 'Chờ proposal · gửi thử JSON mẫu', state: 'WAIT_PROPOSAL', phase: 'PROPOSE' },
  PREPARING: { label: 'Đang gom PREPARE', state: 'PREPARING', phase: 'PREPARE', prepares: 2 },
  COMMITTING: { label: 'Đang gom COMMIT', state: 'COMMITTING', phase: 'COMMIT', prepares: 3, commits: 2 },
  STALLED_PREPARE: { label: 'STALLED ở PREPARE', state: 'STALLED', phase: 'PREPARE', prepares: 2 },
  STALLED: { label: 'STALLED ở COMMIT', state: 'STALLED', phase: 'COMMIT', prepares: 3, commits: 2 },
  LEADER_UNAVAILABLE: { label: 'Leader không sẵn sàng', state: 'LEADER_UNAVAILABLE', phase: 'PROPOSE' },
  SYNCING: { label: 'Đang đồng bộ', state: 'SYNCING', phase: null },
  NOT_READY: { label: 'API trả 503 · chưa sẵn sàng', state: 'INITIALIZING', phase: null },
  OFFLINE: { label: 'Node mất kết nối', state: 'INITIALIZING', phase: null },
}

export const mockScenarios = Object.freeze(Object.fromEntries(
  Object.entries(scenarios).map(([name, { label }]) => [name, label]),
))

const blockSummaries = [
  { height: 0, block_hash: genesisHash, timestamp_ms: null, transaction_count: 0 },
  {
    height: block.header.height,
    block_hash: block.block_hash,
    timestamp_ms: block.header.timestamp_ms,
    transaction_count: block.transactions.length,
  },
]

const ok = (data, status = 200) => ({ data: structuredClone(data), status })
const fail = (error, status) => ({ error, status })
const invalidRequest = () => fail('INVALID_REQUEST', 422)

function parseUInt(value) {
  return /^\d+$/.test(value) && Number.isSafeInteger(Number(value)) ? Number(value) : null
}

// Mô phỏng tại chỗ bằng fixture công khai. Adapter không gọi mạng hoặc ký giao dịch.
export function createMockApi({ round = 'DECIDED' } = {}) {
  if (!Object.hasOwn(scenarios, round)) throw new Error('Unknown mock scenario')
  const scenario = scenarios[round]
  const finalized = round === 'DECIDED'
  const syncing = round === 'SYNCING'
  const hasProposal = Boolean(scenario.prepares)
  const committedHeight = finalized ? block.header.height : 0
  const tipHash = finalized ? block.block_hash : genesisHash
  const accounts = finalized ? fixture.post_state : genesis.accounts
  const targetHeight = committedHeight + 1
  const acceptedBy = new Set()

  function lookupTransaction(nodeId, id) {
    let status = 'local-unknown'
    let reason = null
    if (id === transaction.tx_id) {
      if (finalized) status = 'committed'
      else if (hasProposal) status = 'proposed'
      else if (acceptedBy.has(nodeId)) status = 'pending'
    } else if (id === mockExamples.pendingTxId) {
      status = 'pending'
    } else if (id === mockExamples.rejectedTxId) {
      status = 'rejected'
      reason = 'MEMPOOL_EXPIRED'
    }
    const inBlock = status === 'committed' || status === 'proposed'
    return {
      tx_id: id,
      status,
      observed_node_id: nodeId,
      height: inBlock ? block.header.height : null,
      block_hash: inBlock ? block.block_hash : null,
      reason,
    }
  }

  function submitTransaction(nodeId, body) {
    if (syncing) return fail('NODE_SYNCING', 503)
    let signedTransaction
    try {
      signedTransaction = parseSignedTransaction(body)
    } catch (exception) {
      const code = exception.message
      const status = { MALFORMED_JSON: 400, PAYLOAD_TOO_LARGE: 413 }[code] ?? 422
      return fail(code, status)
    }
    // Chỉ phát lại giao dịch đã ký trong fixture. Việc kiểm chữ ký thuộc API thật.
    if (!Object.entries(transaction).every(([key, value]) => signedTransaction[key] === value)) {
      return fail('INVALID_TRANSACTION', 422)
    }
    const previous = lookupTransaction(nodeId, transaction.tx_id).status
    acceptedBy.add(nodeId)
    return ok({
      tx_id: transaction.tx_id,
      admission: previous === 'local-unknown' ? 'accepted' : 'already-known',
      status: previous === 'local-unknown' ? 'pending' : previous,
      observed_node_id: nodeId,
    }, previous === 'committed' ? 200 : 202)
  }

  function listBlocks(query) {
    if ([...query.keys()].some((key) => !['from_height', 'limit'].includes(key))) return invalidRequest()
    if (query.getAll('from_height').length > 1 || query.getAll('limit').length > 1) return invalidRequest()
    const fromHeight = parseUInt(query.get('from_height') ?? '0')
    const limit = parseUInt(query.get('limit') ?? '20')
    if (fromHeight === null || limit === null || limit < 1 || limit > 50) return invalidRequest()
    const items = blockSummaries.filter(({ height }) => height >= fromHeight && height <= committedHeight).slice(0, limit)
    const last = items.at(-1)
    return ok({
      items,
      next_from_height: last && last.height < committedHeight ? last.height + 1 : null,
      committed_height: committedHeight,
    })
  }

  function inspectRound(nodeId, height) {
    const decided = finalized && height === block.header.height
    if (!decided && height !== targetHeight) return fail('ROUND_NOT_FOUND', 404)
    const currentProposal = decided || hasProposal ? proposal : null
    const prepares = decided ? prepareVoters : prepareVoters.slice(0, scenario.prepares ?? 0)
    const commits = decided ? commitVoters : commitVoters.slice(0, scenario.commits ?? 0)
    return ok({
      round: {
        node_id: nodeId,
        height,
        committed_height: committedHeight,
        target_height: targetHeight,
        consensus_state: decided ? 'DECIDED' : scenario.state,
        phase: decided ? 'COMMIT' : scenario.phase,
        proposal_hash: currentProposal?.block_hash ?? null,
        prepare_count: prepares.length,
        commit_count: commits.length,
        is_locked: !decided && hasProposal,
        observed_at_ms: observedAt,
      },
      proposal: currentProposal,
      prepare_voter_ids: prepares,
      commit_voter_ids: commits,
      certificate: decided ? certificate : null,
      events: !decided && hasProposal ? demoEvents : [],
    })
  }

  async function request(nodeId, path, { body, signal } = {}) {
    if (signal?.aborted) return fail('ABORTED', null)
    if (!nodes.includes(nodeId) || !/^\/(?!\/)/.test(path)) return invalidRequest()
    const url = new URL(path, 'https://mock.invalid')
    if (url.origin !== 'https://mock.invalid' || url.hash) return invalidRequest()
    const { pathname, searchParams } = url
    if (pathname !== '/blocks' && searchParams.size) return invalidRequest()
    if (body !== undefined && pathname !== '/transactions') return invalidRequest()
    if (round === 'OFFLINE') return fail('OFFLINE', null)
    if (pathname === '/health') {
      return ok({ status: 'ok', node_id: nodeId, consensus_ready: round !== 'NOT_READY' && !syncing })
    }
    if (round === 'NOT_READY') return fail('CONSENSUS_NOT_READY', 503)
    if (pathname === '/status') {
      return ok({
        protocol_version: genesis.protocol_version,
        chain_id: genesis.chain_id,
        node_id: nodeId,
        leader_id: genesis.leader_id,
        committed_height: committedHeight,
        tip_hash: tipHash,
        target_height: targetHeight,
        consensus_state: scenario.state,
        phase: scenario.phase,
        sync_state: syncing ? 'SYNCING' : 'SYNCED',
        observed_at_ms: observedAt,
      })
    }
    if (pathname === '/transactions' && body !== undefined) return submitTransaction(nodeId, body)
    if (pathname === '/blocks') return listBlocks(searchParams)

    const [, resource, key] = /^\/(transactions|accounts|blocks|consensus)\/([^/]+)$/.exec(pathname) ?? []
    if (resource === 'transactions' || resource === 'accounts') {
      if (!hashPattern.test(key)) return invalidRequest()
      if (resource === 'transactions') return ok(lookupTransaction(nodeId, key))
      const account = accounts.find(({ address }) => address === key) ?? { address: key, balance: 0, nonce: 0 }
      return ok({ account, committed_height: committedHeight, tip_hash: tipHash })
    }
    if (resource === 'blocks' || resource === 'consensus') {
      const height = parseUInt(key)
      if (height === null || (resource === 'consensus' && height === 0)) return invalidRequest()
      if (resource === 'consensus') return inspectRound(nodeId, height)
      if (height === 0) return ok(genesisRecord)
      if (finalized && height === block.header.height) return ok(finalizedBlock)
      return fail('BLOCK_NOT_FOUND', 404)
    }
    return fail('HTTP_404', 404)
  }

  return { request }
}
