import assert from 'node:assert/strict'
import { test } from 'node:test'
import { nodeSignal, lookupCopy } from '../src/observation.js'
import { createMockApi } from '../src/mockApi.js'
import { isProposal } from '../src/voteView.js'

test('a responsive API can be stalled, syncing, halted, or waiting for a proposal', async () => {
  for (const [round, tone] of Object.entries({
    DECIDED: 'good', STALLED: 'attention', STALLED_PREPARE: 'attention',
    LEADER_UNAVAILABLE: 'attention', SYNCING: 'sync', OFFLINE: 'offline', NOT_READY: 'attention',
  })) {
    const { request } = createMockApi({ round })
    assert.equal(nodeSignal(await request('node1', '/health'), await request('node1', '/status'))[1], tone)
  }
  const ready = { data: { consensus_ready: true } }
  assert.equal(nodeSignal(ready, { error: 'NODE_HALTED' })[0], 'Đã dừng an toàn')
  assert.equal(nodeSignal(ready, { data: { consensus_state: 'WAIT_PROPOSAL', sync_state: 'SYNCING' } })[1], 'sync')
  assert.equal(nodeSignal({ error: 'TIMEOUT' }, { data: { consensus_state: 'STALLED' } })[1], 'offline')
  assert.equal(nodeSignal(ready, { error: 'HTTP_502' })[1], 'offline')
})

test('only a matching lookup with block coordinates can display finality', () => {
  const data = { tx_id: 'a'.repeat(64), observed_node_id: 'node1', status: 'committed',
    block_hash: 'b'.repeat(64), height: 4 }
  const copy = (patch, status = 200) => lookupCopy({ status, data: { ...data, ...patch } }, 'node1', data.tx_id)
  assert.equal(copy({})[0], 'Đã chốt')
  assert.equal(copy({}, 202), null)
  assert.equal(copy({ status: ['committed'], height: null }), null)
  for (const patch of [{ tx_id: 'x' }, { observed_node_id: 'node3' }, { height: 0 }, { block_hash: null }]) {
    assert.equal(copy(patch), null)
  }
  for (const status of ['pending', 'proposed', 'local-unknown', 'rejected']) {
    assert.notEqual(copy({ status })[0], 'Đã chốt')
  }
})

test('explorer validates the proposer and phase before showing a certificate', async () => {
  const { data: { proposal } } = await createMockApi({ round: 'DECIDED' }).request('node1', '/blocks/1')
  assert.equal(isProposal(proposal, 1, proposal.block_hash), true)
  for (const patch of [{ phase: 'COMMIT' }, { sender_id: 'node2' }]) {
    assert.equal(isProposal({ ...proposal, ...patch }, 1, proposal.block_hash), false)
  }
})
