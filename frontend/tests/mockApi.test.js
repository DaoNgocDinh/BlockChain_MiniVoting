import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createMockApi, mockExamples } from '../src/mockApi.js'

test('mock acceptance stays local and does not update committed account state', async () => {
  const { request } = createMockApi({ round: 'WAIT_PROPOSAL' })
  const tx = mockExamples.transaction
  const accountPath = `/accounts/${tx.sender}`
  const before = await request('node1', accountPath)
  const result = await request('node1', '/transactions', { body: JSON.stringify(tx) })

  assert.equal(result.status, 202)
  assert.equal((await request('node1', `/transactions/${tx.tx_id}`)).data.status, 'pending')
  assert.equal((await request('node2', `/transactions/${tx.tx_id}`)).data.status, 'local-unknown')
  assert.deepEqual(await request('node1', accountPath), before)
})

test('a stalled node keeps the phase supplied by its scenario', async () => {
  for (const [round, phase] of [['STALLED_PREPARE', 'PREPARE'], ['STALLED', 'COMMIT']]) {
    const { request } = createMockApi({ round })
    const { data } = await request('node1', '/status')
    assert.equal(data.consensus_state, 'STALLED')
    assert.equal(data.phase, phase)
  }
})
