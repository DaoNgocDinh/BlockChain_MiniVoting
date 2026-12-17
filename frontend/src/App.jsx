import { useEffect, useMemo, useState } from 'react'
import { nodes, parseSignedTransaction, request as liveRequest } from './api'
import { createMockApi, mockExamples, mockScenarios } from './mockApi'
import { lookupCopy, nodeSignal } from './observation'
import { isCommitCertificate, isConsensusView, isProposal } from './voteView'
import { screens } from './wireframe'

const hashPattern = /^[0-9a-f]{64}$/
const pageSize = 20
const liveRefreshMs = 1500

function isUInt(value) {
  return Number.isSafeInteger(value) && value >= 0
}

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
  BLOCK_NOT_FOUND: 'Node chưa có block ở height này.',
  ROUND_NOT_FOUND: 'Node chưa có dữ liệu cho round này.',
  NONCE_CONFLICT: 'Nonce xung đột với trạng thái của node.',
  INSUFFICIENT_FUNDS: 'Số dư đã chốt không đủ.',
  PENDING_CONFLICT: 'Tài khoản đã có giao dịch khác đang chờ.',
  INVALID_REQUEST: 'Node từ chối định dạng yêu cầu.',
  INVALID_SIGNATURE: 'Node từ chối chữ ký giao dịch.',
  MEMPOOL_FULL: 'Hàng đợi giao dịch của node đã đầy.',
  STORAGE_BUSY: 'Kho dữ liệu của node đang bận.',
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
    {result.retryAfterSeconds !== undefined && <p>Node đề nghị thử lại sau {result.retryAfterSeconds} giây.</p>}
  </div>
}

function useQuery(request, nodeId, path, interval = 0) {
  const [result, setResult] = useState(null)
  const [revision, setRevision] = useState(0)
  useEffect(() => {
    const controller = new AbortController()
    let nextRead
    async function load() {
      const response = await request(nodeId, path, { signal: controller.signal })
      if (controller.signal.aborted) return
      setResult({ request, nodeId, path, revision, response })
      if (interval > 0) nextRead = setTimeout(load, interval)
    }
    if (path) void load()
    return () => {
      controller.abort()
      clearTimeout(nextRead)
    }
  }, [request, nodeId, path, revision, interval])
  const current = result?.request === request && result.nodeId === nodeId
    && result.path === path && result.revision === revision
  return {
    result: current ? result.response : null,
    refresh: () => setRevision((current) => current + 1),
  }
}

function Result({ result, children }) {
  if (!result) return <p role="status">Đang tải…</p>
  if (result.error) return <ErrorMessage result={result} />
  return children(result.data)
}

function NodeCard({ request, nodeId, interval, onOpenTimeline }) {
  const health = useQuery(request, nodeId, '/health', interval).result
  const status = useQuery(request, nodeId, '/status', interval).result
  const [label, tone] = nodeSignal(health, status)
  const data = health?.data && tone !== 'offline' ? status?.data : null
  return <article className="node" data-signal={tone}>
    <h2>{nodeId}<span className="port">/api/{nodeId}</span></h2>
    <p role="status" className={`badge ${tone}`}>{label}</p>
    <Fields rows={[
      ['Leader', data?.leader_id],
      ['Consensus ready', health?.data && tone !== 'offline' ? String(health.data.consensus_ready) : null],
      ['Trạng thái', health?.error ? null : data?.consensus_state ?? status?.error ?? 'Đang tải…'],
      ['Pha', data?.phase],
      ['Đồng bộ', data?.sync_state],
      ['Height đã chốt', data?.committed_height],
      ['Height đang xử lý', data?.target_height],
      ['Quan sát lúc', formatTime(data?.observed_at_ms)],
    ]} />
    {health?.error && <small>{health.error}</small>}
    {tone === 'sync' && <p>Số liệu có thể chậm hơn các node khác.</p>}
    <Hash label="Tip hash" value={data?.tip_hash} />
    <button type="button" onClick={() => onOpenTimeline(nodeId)} aria-label={`Xem phiếu của ${nodeId}`}>
      Xem phiếu
    </button>
  </article>
}

function Network({ request, mock, onOpenTimeline }) {
  const [version, refresh] = useState(0)
  return <>
    <div className="section-heading">
      <p className="muted">{mock ? 'Trạng thái từ từng node mô phỏng.' : 'Tự cập nhật khoảng 1,5 giây sau mỗi phản hồi.'}</p>
      <button type="button" onClick={() => refresh((current) => current + 1)}>Kiểm tra lại</button>
    </div>
    <div className="nodes" key={version}>
      {nodes.map((id) => <NodeCard key={id} request={request} nodeId={id}
        interval={mock ? 0 : liveRefreshMs} onOpenTimeline={onOpenTimeline} />)}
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

function PendingRound({ request, nodeId, mock }) {
  const { result } = useQuery(request, nodeId, '/status', mock ? 0 : liveRefreshMs)
  if (!result) return null
  if (result.error) return <ErrorMessage result={result} />
  const [label, tone] = nodeSignal(null, result)
  if (tone === 'neutral') return null
  return <p className={`badge ${tone}`}>{nodeId} · {label} · {result.data.consensus_state}</p>
}

function Transaction({ request, nodeId, mock }) {
  const [txId, setTxId] = useState(mock ? mockExamples.transaction.tx_id : '')
  const [idPreset, setIdPreset] = useState(txId)
  const { result, refresh } = useQuery(
    request, nodeId, txId ? `/transactions/${txId}` : null, mock ? 0 : liveRefreshMs,
  )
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
        const copy = lookupCopy(result, nodeId, txId)
        if (!copy) {
          return <ErrorMessage result={{ error: 'INVALID_RESPONSE' }} />
        }
        return <>
          <div className="notice" role="status" data-tx-state={data.status}>
            <strong>{copy[0]}</strong><p>{copy[1]}</p>
            {['pending', 'proposed'].includes(data.status) &&
              <PendingRound request={request} nodeId={nodeId} mock={mock} />}
          </div>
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
        if (response.data) onLookup(response.data.tx_id)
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
      <strong>{result.data.admission === 'accepted' ? 'Node đã tiếp nhận' : 'Node đã biết mã giao dịch'}
        {' · HTTP '}{result.status}</strong>
      <p>Biên nhận lúc gửi. Xem kết quả tra cứu phía trên để biết giao dịch đã chốt hay chưa.</p>
      <p>Node tiếp nhận <strong>{result.data.observed_node_id}</strong></p>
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
    {address && <Result result={result}>{(data) => data.account?.address === address
      && [data.account.balance, data.account.nonce, data.committed_height].every(isUInt)
      && typeof data.tip_hash === 'string' && hashPattern.test(data.tip_hash) ? <>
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
  const [value, setValue] = useState(height == null ? '' : String(height))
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
      const proposal = data.proposal
      const block = proposal?.block
      if (!isProposal(proposal, height, block?.block_hash) || !Array.isArray(block.transactions)
          || !isCommitCertificate(data.certificate, {
            height,
            blockHash: block.block_hash,
            protocolVersion: block.header.protocol_version,
            chainId: block.header.chain_id,
            view: proposal.view,
          })) {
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
          <details className="hash">
            <summary>Mã giao dịch trong block</summary>
            <ul className="transaction-list">{block.transactions.map((tx, index) =>
              <li key={index}><code>{tx?.tx_id ?? '—'}</code></li>)}</ul>
          </details>
        </>}
        <Certificate certificate={data.certificate} nodeId={nodeId} />
      </>
    }}</Result>
  </section>
}

function Certificate({ certificate, nodeId }) {
  const signatures = Object.entries(certificate.signatures).sort(([left], [right]) => left.localeCompare(right))
  return <>
    <h2>Certificate COMMIT</h2>
    <Fields rows={[
      ['Node nguồn (adapter)', nodeId], ['Chain ID', certificate.chain_id], ['Height', certificate.height],
      ['View', certificate.view], ['Phiên bản', certificate.protocol_version], ['Số validator ký', signatures.length],
    ]} />
    <Hash value={certificate.block_hash} />
    <ul className="signatures">{signatures.map(([signer, signature]) =>
      <li key={signer}><Hash label={signer} value={signature} /></li>)}</ul>
    <p className="muted">Certificate do adapter trả về. Node chịu trách nhiệm xác minh chữ ký.</p>
  </>
}

function CertificateExplorer({ request, nodeId, mock }) {
  const [selectedHeight, setHeight] = useState(null)
  const { result } = useQuery(request, nodeId, mock ? null : '/status', mock ? 0 : liveRefreshMs)
  const latest = result?.data?.committed_height
  const height = selectedHeight ?? (mock ? mockExamples.blockHeight : isUInt(latest) ? latest : null)
  if (height === null) {
    return <section className="panel" aria-label="Chọn certificate">
      <HeightForm height={null} onPick={setHeight} />
      {result?.error ? <ErrorMessage result={result} /> : <p role="status">Đang tải height đã chốt…</p>}
    </section>
  }
  return <>
    {selectedHeight !== null && isUInt(latest) && latest !== height &&
      <button type="button" onClick={() => setHeight(null)}>Về block mới nhất · {latest}</button>}
    <BlockDetail key={height} request={request} nodeId={nodeId} height={height} onPick={setHeight} certificateOnly />
  </>
}

function VoteEvents({ events, height }) {
  if (events.length === 0) return <p>Node chưa trả sự kiện phiếu cho height này. Lịch sử có thể trống sau khi khởi động lại.</p>
  return <div className="table-scroll" tabIndex={0} aria-label="Các sự kiện phiếu">
    <table>
      <caption>Phiếu quan sát tại height {height}</caption>
      <thead><tr>
        <th scope="col">Lượt</th><th scope="col">Thời gian</th><th scope="col">Peer</th>
        <th scope="col">Sender</th><th scope="col">Pha</th><th scope="col">Block hash</th>
        <th scope="col">Kết quả</th><th scope="col">Lý do</th>
      </tr></thead>
      <tbody>{events.map((event) => <tr key={event.seq}>
        <td>{event.seq}</td>
        <td>{formatTime(event.observed_at_ms)}<br /><small>{event.observed_at_ms} ms</small></td>
        <td>{event.peer_id ?? '—'}</td>
        <td>{event.sender_id ?? '—'}{event.outcome === 'invalid' && event.sender_id ? ' (khai báo)' : ''}</td>
        <td>{event.phase}</td><td>{event.block_hash ? <Hash value={event.block_hash} label="Hash" /> : '—'}</td>
        <td>{event.outcome}</td><td>{event.reason ?? '—'}</td>
      </tr>)}</tbody>
    </table>
  </div>
}

function RoundView({ request, nodeId, height, interval }) {
  const { result, refresh } = useQuery(request, nodeId, `/consensus/${height}`, interval)
  return <>
    <div className="section-heading">
      <h2>Height {height}</h2>
      <button type="button" onClick={refresh}>Tải lại phiếu</button>
    </div>
    <Result result={result}>{(data) => {
      if (!isConsensusView(data, nodeId, height)) return <ErrorMessage result={{ error: 'INVALID_RESPONSE' }} />
      const { round, events } = data
      return <>
        <Fields rows={[
          ['Node nguồn', round.node_id], ['Trạng thái', round.consensus_state], ['Pha', round.phase],
          ['Height đã chốt', round.committed_height], ['Quan sát lúc', formatTime(round.observed_at_ms)],
          ['PREPARE hợp lệ', round.height <= round.committed_height && round.prepare_count === 0
            ? 'Không có dữ liệu phiếu PREPARE lịch sử'
            : `${round.prepare_count}/3 · ${data.prepare_voter_ids.join(', ') || '—'}`],
          ['COMMIT hợp lệ', `${round.commit_count}/3 · ${data.commit_voter_ids.join(', ') || '—'}`],
        ]} />
        <Hash value={round.proposal_hash} />
        <VoteEvents events={events} height={height} />
        {data.certificate && <Certificate certificate={data.certificate} nodeId={nodeId} />}
      </>
    }}</Result>
  </>
}

function Timeline({ request, nodeId, mock }) {
  const [selectedHeight, setHeight] = useState(null)
  const interval = mock ? 0 : liveRefreshMs
  const { result } = useQuery(request, nodeId, mock ? null : '/status', interval)
  const current = mock ? mockExamples.blockHeight : result?.data?.target_height
  const committed = result?.data?.committed_height
  const height = selectedHeight ?? (isUInt(current) && current > 0 ? current : null)
  return <section className="panel" aria-label="Vote timeline">
    <HeightForm key={`height-${height}`} height={height} min={1} onPick={setHeight} />
    <div className="actions">
      {selectedHeight !== null && <button type="button" onClick={() => setHeight(null)}>
        Theo dõi round hiện tại
      </button>}
      {isUInt(committed) && committed > 0 && committed !== height &&
        <button type="button" onClick={() => setHeight(committed)}>Xem height đã chốt · {committed}</button>}
    </div>
    {height !== null ? <RoundView key={height} request={request} nodeId={nodeId} height={height} interval={interval} />
      : result?.error ? <ErrorMessage result={result} /> : <p role="status">Đang tải round hiện tại…</p>}
  </section>
}

function DashboardScreen({ screen, request, nodeId, mock, onOpenTimeline }) {
  const [height, setHeight] = useState(mock ? mockExamples.blockHeight : 0)
  if (screen === 'network') return <Network request={request} mock={mock} onOpenTimeline={onOpenTimeline} />
  if (screen === 'transaction') return <Transaction request={request} nodeId={nodeId} mock={mock} />
  if (screen === 'account') return <Account request={request} nodeId={nodeId} mock={mock} />
  if (screen === 'block') return <Blocks request={request} nodeId={nodeId} height={height} openBlock={setHeight} />
  if (screen === 'certificate') return <CertificateExplorer request={request} nodeId={nodeId} mock={mock} />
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
        request={request} nodeId={nodeId} mock={mock} onOpenTimeline={(id) => {
          setNodeId(id)
          setScreen('timeline')
        }} />
    </main>
  </div>
}
