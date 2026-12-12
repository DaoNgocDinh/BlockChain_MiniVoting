import assert from 'node:assert/strict'
import { test } from 'node:test'
import fixture from '../../docs/fixtures/wire-v1.json' with { type: 'json' }
import { parseSignedTransaction, readNode, request } from '../src/api.js'

test('health stays reachable when ledger returns the v1 detail.code error', async () => {
  const calls = []
  const result = await readNode('node2', async (url) => {
    calls.push(url)
    return url.endsWith('/health')
      ? Response.json({ node_id: 'node2', status: 'ok', consensus_ready: false })
      : Response.json({ detail: { code: 'CONSENSUS_NOT_READY' } }, { status: 503 })
  })
  assert.equal(result.health.data.consensus_ready, false)
  assert.equal(result.status.error, 'CONSENSUS_NOT_READY')
  assert.deepEqual(calls.sort(), ['/api/node2/health', '/api/node2/status'])
})

test('wrong node, broken JSON and network errors do not create live data', async () => {
  for (const fetcher of [
    async () => Response.json({ node_id: 'node4', status: 'ok', consensus_ready: true }),
    async () => new Response('not json'),
    async () => { throw new Error('offline') },
  ]) {
    const result = await readNode('node1', fetcher)
    assert.ok(result.health.error)
    assert.ok(result.status.error)
    assert.equal(result.health.data, undefined)
    assert.equal(result.status.data, undefined)
  }
})

test('rejects arbitrary node paths before fetching', async () => {
  await assert.rejects(readNode('../peer/commit', () => assert.fail('must not fetch')))
})

test('still reads error.code as a compatibility fallback outside the v1 contract', async () => {
  const result = await readNode('node1', async () => Response.json({
    error: { code: 'CONSENSUS_NOT_READY', message: 'Compatibility response' },
  }, { status: 503 }))
  assert.equal(result.status.error, 'CONSENSUS_NOT_READY')
  assert.equal(result.status.data, undefined)
})

test('preserves the CLI wallet payload and does not treat HTTP 202 as committed', async () => {
  const json = `${JSON.stringify(fixture.transaction, null, 2)}\n`
  const receipt = {
    tx_id: fixture.transaction.tx_id,
    admission: 'accepted',
    status: 'pending',
    observed_node_id: 'node3',
  }
  const result = await request('node3', '/transactions', {
    body: json,
    fetcher: async (url, options) => {
      assert.equal(url, '/api/node3/transactions')
      assert.equal(options.method, 'POST')
      assert.equal(options.body, json)
      assert.equal(options.headers['Content-Type'], 'application/json')
      assert.equal(options.redirect, 'error')
      return Response.json(receipt, { status: 202 })
    },
  })
  assert.deepEqual(result, { status: 202, data: receipt })
  assert.deepEqual(await request('node3', '/transactions', {
    body: json,
    fetcher: async () => Response.json({ ...receipt, status: 'committed' }, { status: 202 }),
  }), { status: 202, error: 'INVALID_RESPONSE' })
})

test('wallet preflight rejects fields outside the public transaction and duplicate keys', async () => {
  const invalid = JSON.stringify({ ...fixture.transaction, note: 'not a transaction field' })
  assert.deepEqual(await request('node1', '/transactions', {
    body: invalid,
    fetcher: async () => assert.fail('invalid JSON must not be sent'),
  }), { error: 'INVALID_TRANSACTION', status: null })
  const duplicate = JSON.stringify(fixture.transaction).replace('{', '{"nonce":1,')
  assert.throws(() => parseSignedTransaction(duplicate), { message: 'MALFORMED_JSON' })
})

test('separates connection failures, cancellation, and server errors', async () => {
  assert.deepEqual(await request('node1', '/status', {
    fetcher: async () => { throw new TypeError('Failed to fetch') },
  }), { error: 'OFFLINE', status: null })

  const controller = new AbortController()
  controller.abort()
  assert.deepEqual(await request('node1', '/status', {
    signal: controller.signal,
    fetcher: async () => assert.fail('aborted request must not be sent'),
  }), { error: 'ABORTED', status: null })

  assert.deepEqual(await request('node1', '/status', {
    fetcher: async () => Response.json({
      detail: { code: 'CONSENSUS_NOT_READY' },
      error: { code: 'IGNORED_FALLBACK' },
    }, { status: 503 }),
  }), { error: 'CONSENSUS_NOT_READY', status: 503 })
})
