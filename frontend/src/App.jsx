import { useEffect, useMemo, useState } from 'react'
import { nodes, parseSignedTransaction, request as liveRequest } from './api'
import { createMockApi, mockExamples, mockScenarios } from './mockApi'
import { screens, txStates } from './wireframe'

const hashPattern = /^[0-9a-f]{64}$/
const pageSize = 20

const errorMessages = {
  ABORTED: 'Đã hủy chờ phản hồi.',
  OFFLINE: 'Không kết nối được node.',
  TIMEOUT: 'Node chưa phản hồi trong thời gian chờ.',
  CONSENSUS_NOT_READY: 'Node chưa sẵn sàng phục vụ sổ cái.',
  NODE_SYNCING: 'Node đang đồng bộ.',
  NODE_HALTED: 'Node đã dừng xử lý.',
  HTTP_502: 'Proxy chưa kết nối được node.',
  INVALID_RESPONSE: 'Phản hồi từ node không đúng định dạng.',
  PAYLOAD_TOO_LARGE: 'Tệp giao dịch vượt quá 4 KiB.',
  MALFORMED_JSON: 'Nội dung tệp không phải JSON hợp lệ.',
  INVALID_TRANSACTION: 'Cần JSON giao dịch đã ký do ví CLI xuất.',
}

function formatTime(ms) {
  if (!Number.isSafeInteger(ms) || ms < 0 || ms > 8.64e15) return '—'
  return new Date(ms).toLocaleString('vi-VN')
}

function Fields({ rows }) {
  return <dl className="fields">{rows.map(([label, value]) => <div key={label}>
    <dt>{label}</dt><dd>{value ?? '—'}</dd>
  </div>)}</dl>
}

function Hash({ value, label = 'Block hash' }) {
  if (typeof value !== 'string' || !value) return null
  return <details className="hash">
    <summary>{label} · {value.slice(0, 12)}…</summary>
    <code>{value}</code>
  </details>
}

function ErrorMessage({ result }) {
  return <div className="notice request-error" role="alert">
    <strong>{errorMessages[result.error] ?? 'Node không thể xử lý yêu cầu.'}</strong>
    <p><code>{result.error}</code>{result.status ? ` · HTTP ${result.status}` : ''}</p>
  </div>
}

function useQuery(request, nodeId, path) {
  const [result, setResult] = useState(null)
  const [revision, setRevision] = useState(0)
  useEffect(() => {
    const controller = new AbortController()
    if (path) {
      void request(nodeId, path, { signal: controller.signal }).then((response) => {
        if (!controller.signal.aborted) setResult({ path, revision, response })
      })
    }
    return () => controller.abort()
  }, [request, nodeId, path, revision])
  return {
    result: result?.path === path && result.revision === revision ? result.response : null,
    refresh: () => setRevision((current) => current + 1),
  }
}

function Result({ result, children }) {
  if (!result) return <p role="status">Đang tải…</p>
  if (result.error) return <ErrorMessage result={result} />
  return children(result.data)
}

function NodeCard({ request, nodeId, index }) {
  const health = useQuery(request, nodeId, '/health').result
  const status = useQuery(request, nodeId, '/status').result
  const data = status?.data
  const healthLabel = !health ? 'Đang kiểm tra' : health.data ? 'API phản hồi'
    : health.error === 'OFFLINE' ? 'Ngoại tuyến' : 'Không đọc được health'
  return <article className="node">
    <h2>{nodeId}<span className="port">:{8001 + index}</span></h2>
    <p role="status" className={`badge ${health?.data ? 'good' : 'neutral'}`}>{healthLabel}</p>
    <Fields rows={[
      ['Leader', data?.leader_id],
      ['Consensus ready', health?.data ? String(health.data.consensus_ready) : null],
      ['Trạng thái', data?.consensus_state ?? status?.error ?? 'Đang tải…'],
      ['Pha', data?.phase],
      ['Đồng bộ', data?.sync_state],
      ['Height đã chốt', data?.committed_height],
      ['Height đang xử lý', data?.target_height],
      ['Quan sát lúc', formatTime(data?.observed_at_ms)],
    ]} />
    {health?.error && <small>{health.error}</small>}
    {data?.consensus_state === 'STALLED' && <p>Node đang chờ đủ phiếu hợp lệ.</p>}
    <Hash label="Tip hash" value={data?.tip_hash} />
  </article>
}

function Network({ request }) {
  const [version, refresh] = useState(0)
  return <>
    <div className="section-heading">
      <p className="muted">Health cho biết tiến trình API đang phản hồi. Trạng thái đồng thuận nằm ở từng node.</p>
      <button type="button" onClick={() => refresh((current) => current + 1)}>Kiểm tra lại</button>
    </div>
    <div className="nodes" key={version}>
      {nodes.map((id, index) => <NodeCard key={id} request={request} nodeId={id} index={index} />)}
    </div>
  </>
}

function LookupForm({ label, initial = '', onLookup }) {
  const [value, setValue] = useState(initial)
  const [error, setError] = useState('')
  function submit(event) {
    event.preventDefault()
    const trimmed = value.trim()
    if (!hashPattern.test(trimmed)) {
      setError('Nhập đủ 64 ký tự hex thường.')
      return
    }
    setError('')
    onLookup(trimmed)
  }
  return <form className="lookup" onSubmit={submit}>
    <label>{label}<input value={value} onChange={(event) => { setValue(event.target.value); setError('') }}
      autoComplete="off" spellCheck={false} aria-invalid={Boolean(error)} /></label>
    <button type="submit">Tra cứu</button>
    {error && <p role="alert" className="input-error">{error}</p>}
  </form>
}

function Transaction({ request, nodeId, mock }) {
  const [txId, setTxId] = useState(mock ? mockExamples.transaction.tx_id : '')
  const [idPreset, setIdPreset] = useState(txId)
  const { result, refresh } = useQuery(request, nodeId, txId ? `/transactions/${txId}` : null)
  const examples = mock ? [
    ['Giao dịch của kịch bản', mockExamples.transaction.tx_id],
    ['Đang chờ', mockExamples.pendingTxId],
    ['Đã loại tại node', mockExamples.rejectedTxId],
    ['Node chưa biết', mockExamples.unknownTxId],
  ] : []
  function lookup(id) {
    if (id === txId) refresh()
    else setTxId(id)
  }
  return <>
    <section className="panel" aria-label="Tra cứu giao dịch">
      <LookupForm key={idPreset} initial={idPreset} label="Mã giao dịch" onLookup={lookup} />
      {examples.length > 0 && <div className="actions">
        {examples.map(([label, id]) => <button type="button" key={id} onClick={() => {
          setIdPreset(id)
          lookup(id)
        }}>{label}</button>)}
      </div>}
      {txId && <Result result={result}>{(data) => {
        const hasCommittedRecord = data.status !== 'committed' || (
          Number.isSafeInteger(data.height) && data.height > 0 && hashPattern.test(data.block_hash ?? '')
        )
        const copy = Object.hasOwn(txStates, data.status) ? txStates[data.status] : null
        if (data.tx_id !== txId || !copy || !hasCommittedRecord) {
          return <ErrorMessage result={{ error: 'INVALID_RESPONSE' }} />
        }
        return <>
          <div className="notice" role="status"><strong>{copy[0]}</strong><p>{copy[1]}</p></div>
          <Fields rows={[
            ['Node nguồn', data.observed_node_id], ['Mã giao dịch', data.tx_id],
            ['Height', data.height], ['Lý do', data.reason],
          ]} />
          <Hash value={data.block_hash} />
        </>
      }}</Result>}
    </section>
    <Wallet request={request} nodeId={nodeId} mock={mock} onLookup={(id) => {
      setIdPreset(id)
      lookup(id)
    }} />
  </>
}

function Wallet({ request, nodeId, mock, onLookup }) {
  const [payload, setPayload] = useState('')
  const [result, setResult] = useState(null)
  const [busy, setBusy] = useState(false)
  const [inputError, setInputError] = useState('')

  async function submit(event) {
    event.preventDefault()
    if (busy) return
    setInputError('')
    setResult(null)
    let transaction
    try {
      transaction = parseSignedTransaction(payload)
    } catch (error) {
      setInputError(error.message)
      return
    }
    setBusy(true)
    try {
      const response = await request(nodeId, '/transactions', { body: payload })
      if (response.data && (response.data.tx_id !== transaction.tx_id || ![200, 202].includes(response.status))) {
        setResult({ error: 'INVALID_RESPONSE' })
      } else {
        setResult(response)
      }
    } finally {
      setBusy(false)
    }
  }

  return <section className="panel wallet-panel" aria-labelledby="wallet-title">
    <h2 id="wallet-title">Gửi giao dịch đã ký</h2>
    <p className="muted">Dán JSON từ lệnh <code>wallet.py sign</code>. Chữ ký được tạo trong ví CLI.</p>
    <form onSubmit={submit}>
      <label className="stack-field">JSON giao dịch
        <textarea value={payload} rows={6} spellCheck={false} required disabled={busy}
          aria-invalid={Boolean(inputError)} onChange={(event) => {
            setPayload(event.target.value)
            setInputError('')
            setResult(null)
          }} />
      </label>
      <div className="actions">
        <button type="submit" className="primary" disabled={busy}>
          {busy ? 'Đang gửi…' : mock ? 'Gửi vào mô phỏng' : `Gửi tới ${nodeId}`}
        </button>
        {mock && <button type="button" disabled={busy} onClick={() => {
          setPayload(JSON.stringify(mockExamples.transaction, null, 2))
          setInputError('')
          setResult(null)
        }}>Điền giao dịch mẫu</button>}
      </div>
    </form>
    {inputError && <ErrorMessage result={{ error: inputError }} />}
    {result?.error && <ErrorMessage result={result} />}
    {result?.data && <div className="notice" aria-live="polite">
      <strong>{result.status === 202 ? 'Node đã tiếp nhận · HTTP 202' : 'Node đã biết mã giao dịch · HTTP 200'}</strong>
      <p>Tra cứu giao dịch để xác nhận trạng thái trên sổ cái.</p>
      <p className="long-value"><code>{result.data.tx_id}</code></p>
      <button type="button" onClick={() => onLookup(result.data.tx_id)}>Tra cứu giao dịch vừa gửi</button>
    </div>}
  </section>
}

function Account({ request, nodeId, mock }) {
  const [address, setAddress] = useState(mock ? mockExamples.accountAddress : '')
  const { result, refresh } = useQuery(request, nodeId, address ? `/accounts/${address}` : null)
  return <section className="panel" aria-label="Tra cứu tài khoản">
    <LookupForm initial={address} label="Địa chỉ tài khoản" onLookup={(id) => {
      if (id === address) refresh()
      else setAddress(id)
    }} />
    <p className="muted">Số dư và nonce được đọc từ snapshot đã chốt.</p>
    {address && <Result result={result}>{(data) => data.account?.address === address ? <>
      <Fields rows={[
          ['Node nguồn (adapter)', nodeId], ['Địa chỉ', data.account.address],
        ['Số dư đã chốt', data.account.balance], ['Nonce đã chốt', data.account.nonce],
        ['Height đã chốt', data.committed_height],
      ]} />
      <Hash label="Tip hash" value={data.tip_hash} />
    </> : <ErrorMessage result={{ error: 'INVALID_RESPONSE' }} />}</Result>}
  </section>
}

function HeightForm({ height, min = 0, onPick }) {
  const [value, setValue] = useState(String(height))
  const [error, setError] = useState(false)
  return <form className="lookup" onSubmit={(event) => {
    event.preventDefault()
    const next = Number(value)
    if (!/^\d+$/.test(value) || !Number.isSafeInteger(next) || next < min) {
      setError(true)
      return
    }
    setError(false)
    onPick(next)
  }}>
    <label>Height<input inputMode="numeric" value={value} aria-invalid={error} onChange={(event) => {
      setValue(event.target.value)
      setError(false)
    }} /></label>
    <button type="submit">Xem chi tiết</button>
    {error && <p className="input-error" role="alert">Nhập height nguyên từ {min}.</p>}
  </form>
}

function Blocks({ request, nodeId, height, openBlock }) {
  const [from, setFrom] = useState(0)
  const { result, refresh } = useQuery(request, nodeId, `/blocks?from_height=${from}&limit=${pageSize}`)
  return <>
    <section className="panel" aria-label="Danh sách block đã chốt">
      <div className="section-heading"><h2>Block đã chốt</h2><button type="button" onClick={refresh}>Tải lại</button></div>
      <Result result={result}>{(data) => Array.isArray(data.items) ? <>
        <p>Node nguồn (adapter) <strong>{nodeId}</strong> · Height đã chốt <strong>{data.committed_height}</strong></p>
        {data.items.length === 0 ? <p>Trang này chưa có block.</p> :
          <div className="table-scroll" tabIndex={0} aria-label="Danh sách block">
            <table><thead><tr><th>Height</th><th>Hash</th><th>Giao dịch</th></tr></thead>
              <tbody>{data.items.map((block) => <tr key={block.height}>
                <td><button type="button" onClick={() => openBlock(block.height)}>{block.height}</button></td>
                <td><Hash value={block.block_hash} /></td><td>{block.transaction_count}</td>
              </tr>)}</tbody>
            </table>
          </div>}
        <div className="actions">
          <button type="button" disabled={from === 0} onClick={() => setFrom(0)}>Về trang đầu</button>
          <button type="button" disabled={!Number.isSafeInteger(data.next_from_height)}
            onClick={() => setFrom(data.next_from_height)}>Trang tiếp</button>
        </div>
      </> : <ErrorMessage result={{ error: 'INVALID_RESPONSE' }} />}</Result>
    </section>
    <BlockDetail key={height} request={request} nodeId={nodeId} height={height} onPick={openBlock} />
  </>
}

function BlockDetail({ request, nodeId, height, onPick, certificateOnly = false }) {
  const { result, refresh } = useQuery(request, nodeId, `/blocks/${height}`)
  return <section className="panel block-detail" aria-label="Chi tiết block">
    <HeightForm height={height} onPick={(next) => next === height ? refresh() : onPick(next)} />
    <Result result={result}>{(data) => {
      if (data.genesis && height === 0) {
        return <><h2>Genesis</h2><p>Genesis không có certificate COMMIT.</p>
          <Fields rows={[
            ['Node nguồn (adapter)', nodeId], ['Chain ID', data.genesis.chain_id], ['Leader', data.genesis.leader_id],
          ]} /><Hash label="Genesis hash" value={data.genesis_hash} /></>
      }
      const block = data.proposal?.block
      if (block?.header?.height !== height || !data.certificate || !Array.isArray(block.transactions)) {
        return <ErrorMessage result={{ error: 'INVALID_RESPONSE' }} />
      }
      return <>
        {!certificateOnly && <><h2>Block {height}</h2>
          <Fields rows={[
            ['Node nguồn (adapter)', nodeId], ['Proposer', block.header.proposer_id],
            ['Thời gian', formatTime(block.header.timestamp_ms)], ['Giao dịch', block.transactions.length],
          ]} />
          <Hash value={block.block_hash} /><Hash label="Prev hash" value={block.header.prev_hash} />
          <Hash label="State hash" value={block.header.state_hash} />
        </>}
        <Certificate certificate={data.certificate} nodeId={nodeId} />
      </>
    }}</Result>
  </section>
}

function Certificate({ certificate, nodeId }) {
  const signatures = certificate.signatures
  if (!signatures || typeof signatures !== 'object' || Array.isArray(signatures)) {
    return <ErrorMessage result={{ error: 'INVALID_RESPONSE' }} />
  }
  return <>
    <h2>Certificate COMMIT</h2>
    <Fields rows={[
      ['Node nguồn (adapter)', nodeId], ['Chain ID', certificate.chain_id], ['Height', certificate.height],
      ['View', certificate.view], ['Phiên bản', certificate.protocol_version],
    ]} />
    <Hash value={certificate.block_hash} />
    <ul className="signatures">{Object.entries(signatures).map(([signer, signature]) =>
      <li key={signer}><Hash label={signer} value={signature} /></li>)}</ul>
    <p className="muted">Certificate do adapter trả về. Node chịu trách nhiệm xác minh chữ ký.</p>
  </>
}

function Timeline({ request, nodeId, mock }) {
  const [height, setHeight] = useState(1)
  const { result, refresh } = useQuery(request, nodeId, mock ? `/consensus/${height}` : null)
  return <section className="panel" aria-label="Vote timeline">
    {!mock ? <p>Dữ liệu timeline từ node thật sẽ được tích hợp ở W3.</p> : <>
      <HeightForm height={height} min={1} onPick={(next) => next === height ? refresh() : setHeight(next)} />
      <Result result={result}>{({ round, events }) => <>
        <Fields rows={[
          ['Node nguồn', nodeId], ['Height', round.height], ['Trạng thái', round.consensus_state],
          ['Pha', round.phase], ['PREPARE hợp lệ', round.prepare_count], ['COMMIT hợp lệ', round.commit_count],
        ]} />
        {events.length === 0 ? <p>Chưa có sự kiện phiếu cho round này.</p> :
          <div className="table-scroll" tabIndex={0} aria-label="Các sự kiện phiếu">
            <table><thead><tr><th>Lượt</th><th>Peer</th><th>Sender</th><th>Pha</th><th>Kết quả</th><th>Lý do</th></tr></thead>
              <tbody>{events.map((event) => <tr key={event.seq}>
                <td>{event.seq}</td><td>{event.peer_id ?? '—'}</td>
                <td>{event.sender_id ?? '—'}{event.outcome === 'invalid' && event.sender_id ? ' (khai báo)' : ''}</td>
                <td>{event.phase}</td><td>{event.outcome}</td><td>{event.reason ?? '—'}</td>
              </tr>)}</tbody>
            </table>
          </div>}
      </>}</Result>
    </>}
  </section>
}

function DashboardScreen({ screen, request, nodeId, mock }) {
  const [height, setHeight] = useState(mock ? mockExamples.blockHeight : 0)
  if (screen === 'network') return <Network request={request} />
  if (screen === 'transaction') return <Transaction request={request} nodeId={nodeId} mock={mock} />
  if (screen === 'account') return <Account request={request} nodeId={nodeId} mock={mock} />
  if (screen === 'block') return <Blocks request={request} nodeId={nodeId} height={height} openBlock={setHeight} />
  if (screen === 'certificate') return <BlockDetail key={height} request={request} nodeId={nodeId}
    height={height} onPick={setHeight} certificateOnly />
  return <Timeline request={request} nodeId={nodeId} mock={mock} />
}

export default function App() {
  const [mode, setMode] = useState('live')
  const [screen, setScreen] = useState('network')
  const [scenario, setScenario] = useState('DECIDED')
  const [nodeId, setNodeId] = useState(nodes[0])
  const mock = mode === 'mock'
  const mockApi = useMemo(() => mock ? createMockApi({ round: scenario }) : null, [mock, scenario])
  const request = mockApi?.request ?? liveRequest
  const title = screens.find(([id]) => id === screen)[1]

  return <div className="app-shell">
    <a className="skip-link" href="#content">Đến nội dung</a>
    <aside className="sidebar"><a className="brand" href="#content"><span className="brand-mark" aria-hidden="true">M</span>MiniVoting</a>
      <nav aria-label="Màn hình dashboard">{screens.map(([id, label]) =>
        <button type="button" key={id} aria-current={screen === id ? 'page' : undefined}
          onClick={() => setScreen(id)}>{label}</button>)}</nav>
      <div className="sidebar-note"><strong>Quorum 3/4 validator</strong>
        <p>PROPOSE → PREPARE → COMMIT</p><small>Leader cố định</small></div>
    </aside>
    <main id="content">
      <header className="page-header">
        <h1>{title}</h1>
        <div className="mode-switch" role="group" aria-label="Nguồn dữ liệu">
          <button type="button" aria-pressed={!mock} onClick={() => setMode('live')}>Kết nối thật</button>
          <button type="button" aria-pressed={mock} onClick={() => setMode('mock')}>Dữ liệu mẫu</button>
        </div>
      </header>
      {mock && <div className="source-banner" role="status">
        <strong>DỮ LIỆU MẪU</strong><span>Các yêu cầu trên màn này chạy qua adapter mô phỏng.</span>
      </div>}
      <div className="controls">
        {mock && <label className="control">Kịch bản
          <select value={scenario} onChange={(event) => setScenario(event.target.value)}>
            {Object.entries(mockScenarios).map(([value, label]) => <option value={value} key={value}>{label}</option>)}
          </select>
        </label>}
        {screen !== 'network' && <label className="control">Node nguồn
          <select value={nodeId} onChange={(event) => setNodeId(event.target.value)}>
            {nodes.map((id) => <option key={id}>{id}</option>)}
          </select>
        </label>}
      </div>
      <DashboardScreen key={`${mode}:${scenario}:${screen}:${nodeId}`} screen={screen}
        request={request} nodeId={nodeId} mock={mock} />
    </main>
  </div>
}
