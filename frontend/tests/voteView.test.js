import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createMockApi } from '../src/mockApi.js'
import { isCommitCertificate, isConsensusView } from '../src/voteView.js'

async function roundView(round) {
  const result = await createMockApi({ round }).request('node1', '/consensus/1')
  assert.equal(result.status, 200)
  return result.data
}

test('accepts a current stalled round and an older committed round with its certificate', async () => {
  for (const scenario of ['STALLED_PREPARE', 'STALLED', 'DECIDED']) {
    assert.equal(isConsensusView(await roundView(scenario), 'node1', 1), true)
  }
})

test('rejects a different node, a different height and duplicated voter IDs', async () => {
  const view = await roundView('STALLED')
  assert.equal(isConsensusView(view, 'node2', 1), false)
  assert.equal(isConsensusView(view, 'node1', 2), false)
  view.commit_voter_ids[1] = view.commit_voter_ids[0]
  assert.equal(isConsensusView(view, 'node1', 1), false)
})

test('keeps peer and claimed sender separate and rejects malformed or reordered events', async () => {
  const view = await roundView('STALLED')
  const invalid = view.events.find((event) => event.outcome === 'invalid')
  assert.notEqual(invalid.peer_id, invalid.sender_id)
  assert.equal(isConsensusView(view, 'node1', 1), true)
  invalid.sender_id = 'node9'
  assert.equal(isConsensusView(view, 'node1', 1), false)
  invalid.sender_id = null
  invalid.block_hash = { toString: 'a'.repeat(64) }
  assert.equal(isConsensusView(view, 'node1', 1), false)
  invalid.block_hash = null
  view.events.reverse()
  assert.equal(isConsensusView(view, 'node1', 1), false)
})

test('requires a matching certificate and signer list for an already committed height', async () => {
  const view = await roundView('DECIDED')
  const certificate = view.certificate
  const context = { height: 1, blockHash: view.round.proposal_hash, chainId: view.proposal.chain_id }
  assert.equal(isCommitCertificate(certificate, context), true)
  assert.equal(isCommitCertificate(certificate, { ...context, chainId: 'wrong-chain' }), false)
  certificate.signatures.node4 = { toString: 'a'.repeat(128) }
  assert.equal(isCommitCertificate(certificate, context), false)
  delete certificate.signatures.node4
  view.certificate = null
  assert.equal(isConsensusView(view, 'node1', 1), false)
  view.certificate = certificate
  view.commit_voter_ids[2] = 'node4'
  assert.equal(isConsensusView(view, 'node1', 1), false)
})
