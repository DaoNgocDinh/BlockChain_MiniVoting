const nodeIds = new Set(['node1', 'node2', 'node3', 'node4'])
const votePhases = new Set(['PREPARE', 'COMMIT'])
const voteOutcomes = new Set(['valid', 'invalid', 'duplicate', 'buffered', 'equivocation'])
const states = new Set([
  'INITIALIZING', 'WAIT_PROPOSAL', 'VALIDATING_PROPOSAL', 'PREPARING', 'PREPARED',
  'COMMITTING', 'DECIDED', 'LEADER_UNAVAILABLE', 'STALLED', 'SYNCING',
])

const isRecord = (value) => value !== null && typeof value === 'object' && !Array.isArray(value)
const isUInt = (value) => Number.isSafeInteger(value) && value >= 0
const isHash = (value) => typeof value === 'string' && /^[a-f0-9]{64}$/.test(value)
const isSignature = (value) => typeof value === 'string' && /^[a-f0-9]{128}$/.test(value)
const isChainId = (value) => typeof value === 'string' && /^[a-z0-9][a-z0-9_-]{0,63}$/.test(value)

function isVoterList(ids, count) {
  return Array.isArray(ids) && ids.length === count
    && ids.every((id, index) => nodeIds.has(id) && (index === 0 || ids[index - 1] < id))
}

function hasRoundContext(value, height, blockHash) {
  return isRecord(value) && value.protocol_version === 1 && isChainId(value.chain_id)
    && value.height === height && value.view === 0 && isHash(value.block_hash)
    && value.block_hash === blockHash
}

export function isProposal(proposal, height, blockHash) {
  if (!hasRoundContext(proposal, height, blockHash) || proposal.phase !== 'PROPOSE'
      || proposal.sender_id !== 'node1' || !isSignature(proposal.signature)) return false
  const { block } = proposal
  return isRecord(block) && block.block_hash === blockHash && isRecord(block.header)
    && block.header.protocol_version === proposal.protocol_version
    && block.header.chain_id === proposal.chain_id && block.header.height === height
    && block.header.proposer_id === proposal.sender_id
}

/** Validate certificate fields and signer IDs against the surrounding block context. */
export function isCommitCertificate(value, { height, blockHash, chainId, view, protocolVersion } = {}) {
  if (!isUInt(height) || height === 0 || !hasRoundContext(value, height, blockHash)
      || (chainId !== undefined && chainId !== value.chain_id)
      || (view !== undefined && view !== value.view)
      || (protocolVersion !== undefined && protocolVersion !== value.protocol_version)
      || !isRecord(value.signatures)) return false
  const signatures = Object.entries(value.signatures)
  return signatures.length >= 3 && signatures.every(([id, signature]) => nodeIds.has(id) && isSignature(signature))
}

function isVoteEvent(event) {
  return isRecord(event) && isUInt(event.seq) && isUInt(event.observed_at_ms)
    && (event.peer_id === null || nodeIds.has(event.peer_id))
    && (event.sender_id === null || nodeIds.has(event.sender_id))
    && votePhases.has(event.phase) && voteOutcomes.has(event.outcome)
    && (event.block_hash === null || isHash(event.block_hash))
    && (event.reason === null || typeof event.reason === 'string')
}

/** Validate the shape and context of a ConsensusView. Validators verify signatures. */
export function isConsensusView(value, nodeId, height) {
  if (!isRecord(value) || !nodeIds.has(nodeId) || !isUInt(height) || height === 0) return false
  const { round, proposal, certificate, events, prepare_voter_ids, commit_voter_ids } = value
  if (!isRecord(round) || round.node_id !== nodeId || round.height !== height
      || !isUInt(round.committed_height) || !isUInt(round.target_height)
      || round.target_height !== round.committed_height + 1 || round.height > round.target_height
      || !states.has(round.consensus_state)
      || (round.phase !== null && round.phase !== 'PROPOSE' && !votePhases.has(round.phase))
      || (round.proposal_hash !== null && !isHash(round.proposal_hash))
      || typeof round.is_locked !== 'boolean' || !isUInt(round.observed_at_ms)
      || !isVoterList(prepare_voter_ids, round.prepare_count)
      || !isVoterList(commit_voter_ids, round.commit_count)) return false

  if (proposal !== null && !isProposal(proposal, height, round.proposal_hash)) return false
  if (!Array.isArray(events) || events.length > 100
      || !events.every((event, index) => isVoteEvent(event) && (index === 0 || events[index - 1].seq < event.seq))) {
    return false
  }

  const historical = height <= round.committed_height
  if (certificate === null) return !historical
  if (!isCommitCertificate(certificate, { height, blockHash: round.proposal_hash, chainId: proposal?.chain_id })) {
    return false
  }
  if (!historical) return true

  const signerIds = Object.keys(certificate.signatures).sort()
  return round.consensus_state === 'DECIDED' && round.phase === 'COMMIT' && !round.is_locked
    && commit_voter_ids.length === signerIds.length && signerIds.every((id, index) => id === commit_voter_ids[index])
}
