export const nodes = ['node1', 'node2', 'node3', 'node4']

const hash32 = /^[a-f0-9]{64}$/
const chainId = /^[a-z0-9][a-z0-9_-]{0,63}$/
const signature64 = /^[a-f0-9]{128}$/
const transactionFields = [
  'protocol_version', 'chain_id', 'sender_public_key', 'sender', 'recipient',
  'amount', 'nonce', 'tx_id', 'signature',
]

function matches(value, pattern) {
  return typeof value === 'string' && pattern.test(value)
}

function isRecord(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
}

function isPositiveUint(value) {
  return Number.isSafeInteger(value) && value > 0
}

/** Read the nine public fields from wallet JSON without modifying the signed payload. */
export function parseSignedTransaction(body) {
  if (typeof body !== 'string') throw new Error('MALFORMED_JSON')
  if (new TextEncoder().encode(body).length > 4096) throw new Error('PAYLOAD_TOO_LARGE')

  let transaction
  try {
    transaction = JSON.parse(body)
  } catch {
    throw new Error('MALFORMED_JSON')
  }

  if (!isRecord(transaction)) throw new Error('INVALID_TRANSACTION')
  const properties = Object.keys(transaction)
  const tokens = [...body.matchAll(/"(?:[^"\\]|\\.)*"(\s*:)?/gs)]
  const propertyCount = tokens.filter((token) => token[1]).length
  if (propertyCount !== properties.length) {
    // The wire transaction is flat. Counting keys also catches duplicates discarded by JSON.parse.
    throw new Error('MALFORMED_JSON')
  }
  if (properties.length !== transactionFields.length
      || !transactionFields.every((key) => Object.hasOwn(transaction, key))
      || transaction.protocol_version !== 1
      || !matches(transaction.chain_id, chainId)
      || !['sender_public_key', 'sender', 'recipient', 'tx_id'].every(
        (key) => matches(transaction[key], hash32),
      )
      || !matches(transaction.signature, signature64)
      || !isPositiveUint(transaction.amount)
      || !isPositiveUint(transaction.nonce)) {
    throw new Error('INVALID_TRANSACTION')
  }

  // Numbers on the wire are integer tokens, so 1e0 and 1.0 are not valid amounts or nonces.
  const numbers = body.replace(/"(?:[^"\\]|\\.)*"/gs, '').match(/-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?/g)
  if (numbers?.some((number) => !/^[1-9]\d*$/.test(number))) throw new Error('INVALID_TRANSACTION')
  return transaction
}

function isReadPath(path) {
  if (['/health', '/status', '/blocks'].includes(path)) return true
  if (/^\/(transactions|accounts)\/[a-f0-9]{64}$/.test(path)) return true
  const round = /^\/(blocks|consensus)\/(\d+)$/.exec(path)
  if (round) {
    const height = Number(round[2])
    return Number.isSafeInteger(height) && (round[1] === 'blocks' || height > 0)
  }
  if (!path.startsWith('/blocks?')) return false
  const query = [...new URLSearchParams(path.slice('/blocks?'.length))]
  return query.length > 0 && new Set(query.map(([key]) => key)).size === query.length
    && query.every(([key, value]) => /^\d+$/.test(value) && Number.isSafeInteger(Number(value))
      && (key === 'from_height' || (key === 'limit' && Number(value) >= 1 && Number(value) <= 50)))
}

function hasExpectedSource(payload, nodeId, path) {
  if (!isRecord(payload)) return false
  if (path === '/health') {
    return payload.node_id === nodeId && payload.status === 'ok'
      && typeof payload.consensus_ready === 'boolean'
  }
  if (path === '/status') return payload.node_id === nodeId
  if (path === '/transactions' || path.startsWith('/transactions/')) {
    return payload.observed_node_id === nodeId
  }
  if (path.startsWith('/consensus/')) return payload.round?.node_id === nodeId
  return true
}

function requestFailure(signal) {
  if (!signal.aborted) return 'OFFLINE'
  return signal.reason?.name === 'TimeoutError' ? 'TIMEOUT' : 'ABORTED'
}

/** Call a dashboard endpoint. An explicit body submits the original signed JSON once. */
export async function request(nodeId, path, { body, signal, fetcher = fetch } = {}) {
  if (!nodes.includes(nodeId) || typeof path !== 'string') {
    return { error: 'INVALID_REQUEST', status: null }
  }
  const submitting = body !== undefined
  if (submitting ? path !== '/transactions' : !isReadPath(path)) {
    return { error: 'INVALID_REQUEST', status: null }
  }
  let submitted
  if (submitting) {
    try {
      submitted = parseSignedTransaction(body)
    } catch (error) {
      return { error: error.message, status: null }
    }
  }
  const timeout = AbortSignal.timeout(3000)
  const requestSignal = signal ? AbortSignal.any([signal, timeout]) : timeout
  if (requestSignal.aborted) return { error: requestFailure(requestSignal), status: null }

  const options = { signal: requestSignal, cache: 'no-store', redirect: 'error' }
  if (submitting) {
    options.method = 'POST'
    options.headers = { 'Content-Type': 'application/json' }
    options.body = body
  }
  let response
  try {
    response = await fetcher(`/api/${nodeId}${path}`, options)
  } catch {
    return { error: requestFailure(requestSignal), status: null }
  }

  const { status } = response
  let payload
  try {
    payload = await response.json()
  } catch {
    if (requestSignal.aborted) return { error: requestFailure(requestSignal), status: null }
    return { error: response.ok ? 'INVALID_RESPONSE' : `HTTP_${status}`, status }
  }

  if (requestSignal.aborted) return { error: requestFailure(requestSignal), status: null }
  if (!response.ok) {
    const code = payload?.detail?.code ?? payload?.error?.code
    const error = { error: typeof code === 'string' ? code : `HTTP_${status}`, status }
    const retryAfter = response.headers.get('Retry-After')
    if ((status === 429 || (status === 503 && code === 'STORAGE_BUSY'))
        && retryAfter && /^\d+$/.test(retryAfter) && Number.isSafeInteger(Number(retryAfter))) {
      error.retryAfterSeconds = Number(retryAfter)
    }
    return error
  }
  if (!hasExpectedSource(payload, nodeId, path)) return { error: 'INVALID_RESPONSE', status }
  if (path.startsWith('/transactions/') && payload.tx_id !== path.slice('/transactions/'.length)) {
    return { error: 'INVALID_RESPONSE', status }
  }
  if (submitting && (payload.tx_id !== submitted.tx_id
      || !['accepted', 'already-known'].includes(payload.admission)
      || (status === 200 ? payload.status !== 'committed'
        : status !== 202 || !['pending', 'proposed'].includes(payload.status)))) {
    return { error: 'INVALID_RESPONSE', status }
  }
  return { data: payload, status }
}

// Retain the original readNode response shape for W1 call sites.
export async function readNode(nodeId, fetcher = fetch, signal) {
  if (!nodes.includes(nodeId)) throw new Error('Unknown node')
  async function read(path) {
    const { data, error } = await request(nodeId, path, { fetcher, signal })
    if (['OFFLINE', 'TIMEOUT', 'ABORTED'].includes(error)) {
      return { error: 'NETWORK_OR_INVALID_RESPONSE' }
    }
    return error ? { error } : { data }
  }
  const [health, status] = await Promise.all([read('/health'), read('/status')])
  return { nodeId, observedAt: new Date().toISOString(), health, status }
}
