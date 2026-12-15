import { useCallback, useEffect, useState } from 'react'
import { price, qty, signedWon, tone, won } from './format'

type Config = {
  budget_mode: 'all' | 'fixed'
  trade_budget_krw: number
  stop_loss_pct: number
  daily_loss_limit_pct: number
  allocation: Record<string, number> // 종목별 운용 자금 배분 %
}
type Position = { quantity: number; avg_buy_price: number; entered_at: string; current_price: number | null; stop_price: number; unrealized_pnl: number | null }
type Market = {
  market: string
  allocation_pct: number
  last_price: number | null
  last_tick_at: string | null
  signal: { bar: string; entry: boolean; exit: boolean } | null
  note: string | null
  error: string | null
  pending_order: { side: string; reason: string } | null
  position: Position | null
}
type Order = { id: number; executed_at: string; market: string; side: 'buy' | 'sell'; price: number; quantity: number; fee: number; realized_pnl: number | null; reason: string }
type Status = {
  has_keys: boolean
  enabled: boolean
  killed: boolean
  halted_today: boolean
  running: boolean
  connected: boolean
  reconnects: number
  error: string | null
  markets: Market[]
  config: Config
  orders: Order[]
  logs: { created_at: string; level: string; message: string }[]
  confirm_phrase: string
}

const REFRESH_MS = 3_000
const when = (iso: string) => new Date(iso).toLocaleString('ko-KR')

async function call(path: string, method = 'GET', body?: unknown): Promise<Status> {
  const r = await fetch(path, {
    method,
    // x-coinbot: 백엔드 CSRF 차단용 필수 헤더 (다른 사이트는 이 헤더를 붙여 보낼 수 없다)
    headers: method === 'GET' ? undefined : { 'x-coinbot': '1', ...(body ? { 'Content-Type': 'application/json' } : {}) },
    body: body ? JSON.stringify(body) : undefined,
  })
  const d = await r.json().catch(() => null)
  if (!r.ok) {
    const detail = d?.detail
    throw new Error(typeof detail === 'string' ? detail : Array.isArray(detail) ? detail.map((x: { msg: string }) => x.msg).join(', ') : `HTTP ${r.status}`)
  }
  return d
}

const budgetText = (c: Config) => (c.budget_mode === 'all' ? '원화 잔고 전액' : `고정 ${won(c.trade_budget_krw)}`)
const allocText = (c: Config) =>
  Object.entries(c.allocation)
    .map(([m, p]) => `${m.replace('KRW-', '')} ${p}%`)
    .join(' / ')
const signalText = (m: Market) => (!m.signal ? '–' : m.signal.entry ? '매수' : m.signal.exit ? '매도' : '없음')

export default function LivePanel() {
  const [s, setS] = useState<Status | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  const load = useCallback(() => {
    call('/api/live/status')
      .then((d) => {
        setS(d)
        setError(null)
      })
      .catch((e: Error) => setError(e.message))
  }, [])

  useEffect(() => {
    load()
    const id = setInterval(load, REFRESH_MS)
    return () => clearInterval(id)
  }, [load])

  const run = async (fn: () => Promise<Status>) => {
    setBusy(true)
    try {
      setS(await fn())
      setError(null)
    } catch (e) {
      setError((e as Error).message)
    } finally {
      setBusy(false)
    }
  }

  const enable = () => {
    if (!s) return
    const typed = window.prompt(
      `실제 돈으로 주문이 나갑니다.\n\n종목 ${s.markets.map((m) => m.market).join(', ')} · 종목별 일봉 5/20 이동평균 교차\n운용 자금: ${budgetText(s.config)} · 배분 ${allocText(s.config)}\n손절 -${s.config.stop_loss_pct}% · 일일 손실 한도 -${s.config.daily_loss_limit_pct}%\n\n계속하려면 '${s.confirm_phrase}'를 입력하세요.`,
    )
    if (typed === null) return
    run(() => call('/api/live/enable', 'POST', { confirm: typed }))
  }
  const release = () => {
    const typed = window.prompt("긴급 정지를 해제합니다. 해제해도 실거래는 꺼진 상태이며 다시 활성화해야 주문이 나갑니다.\n\n'정지 해제'를 입력하세요.")
    if (typed !== null) run(() => call('/api/live/kill/release', 'POST', { confirm: typed }))
  }

  return (
    <section className="engine">
      <h2>실거래 엔진</h2>
      {error && <p className="error" role="alert">{error}</p>}
      {!s && !error && <p>불러오는 중…</p>}
      {s && (
        <>
          <div className="modebar">
            <State s={s} />
          </div>
          <div className="controls">
            {s.killed ? (
              <button onClick={release} disabled={busy}>긴급 정지 해제</button>
            ) : s.enabled ? (
              <button onClick={() => run(() => call('/api/live/disable', 'POST'))} disabled={busy}>실거래 끄기</button>
            ) : (
              <button onClick={enable} disabled={busy || !s.has_keys}>실거래 켜기</button>
            )}
            {/* 긴급 정지는 확인 없이 즉시 */}
            <button className="danger" onClick={() => run(() => call('/api/live/kill', 'POST'))} disabled={busy || s.killed}>긴급 정지</button>
            <span className="note">종목별 일봉 5/20 이동평균 교차 · 운용 자금 {budgetText(s.config)} ({allocText(s.config)}) · 손절 -{s.config.stop_loss_pct}% · 일일 한도 -{s.config.daily_loss_limit_pct}%</span>
          </div>
          {!s.has_keys && <p className="note">.env에 업비트 키(자산조회·주문하기 권한)가 있어야 켤 수 있습니다.</p>}
          {!s.running && !s.killed && <ConfigForm key={JSON.stringify(s.config)} cfg={s.config} disabled={busy} onSave={(c) => run(() => call('/api/live/config', 'PUT', c))} />}

          <h3>종목별 상태 · 보유 포지션 (엔진이 산 몫)</h3>
          <table>
            <thead>
              <tr>
                <th scope="col">종목</th>
                <th scope="col">배분</th>
                <th scope="col">현재가</th>
                <th scope="col">오늘 신호</th>
                <th scope="col">수량</th>
                <th scope="col">매수 평균가</th>
                <th scope="col">손절가</th>
                <th scope="col">평가손익</th>
                <th scope="col">상태</th>
              </tr>
            </thead>
            <tbody>
              {s.markets.map((m) => (
                <tr key={m.market}>
                  <th scope="row">{m.market}</th>
                  <td>{m.allocation_pct}%</td>
                  <td>{m.last_price === null ? '–' : price(m.last_price)}</td>
                  <td>{signalText(m)}</td>
                  <td>{m.position ? qty(m.position.quantity) : '보유 없음'}</td>
                  <td>{m.position ? price(m.position.avg_buy_price) : '–'}</td>
                  <td>{m.position ? price(m.position.stop_price) : '–'}</td>
                  <td className={tone(m.position?.unrealized_pnl ?? 0)}>{m.position?.unrealized_pnl == null ? '–' : signedWon(m.position.unrealized_pnl)}</td>
                  <td className={m.error || m.pending_order ? 'reason error' : 'reason'}>
                    {m.pending_order ? `결과 확인 대기: ${m.pending_order.reason}` : m.error ?? m.note ?? ''}
                    {m.position && ` (진입 ${when(m.position.entered_at)})`}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>

          <h3>최근 주문 (체결 기록)</h3>
          {s.orders.length === 0 ? (
            <p>아직 주문이 없습니다.</p>
          ) : (
            <table>
              <thead>
                <tr>
                  <th scope="col">체결 시각</th>
                  <th scope="col">종목</th>
                  <th scope="col">구분</th>
                  <th scope="col">체결 평균가</th>
                  <th scope="col">수량</th>
                  <th scope="col">수수료</th>
                  <th scope="col">실현 손익</th>
                  <th scope="col">이유</th>
                </tr>
              </thead>
              <tbody>
                {s.orders.map((o) => (
                  <tr key={o.id}>
                    <th scope="row">{when(o.executed_at)}</th>
                    <td>{o.market}</td>
                    <td className={o.side === 'buy' ? 'up' : 'down'}>{o.side === 'buy' ? '매수' : '매도'}</td>
                    <td>{price(o.price)}</td>
                    <td>{qty(o.quantity)}</td>
                    <td>{won(o.fee)}</td>
                    <td className={o.realized_pnl === null ? '' : tone(o.realized_pnl)}>{o.realized_pnl === null ? '–' : signedWon(o.realized_pnl)}</td>
                    <td className="reason">{o.reason}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}

          {s.logs.length > 0 && (
            <details>
              <summary>엔진 기록 ({s.logs.length})</summary>
              <ul className="logs">
                {s.logs.map((l, i) => (
                  <li key={i} className={l.level === 'error' ? 'error' : ''}>
                    {when(l.created_at)} · {l.message.replace('[실거래] ', '')}
                  </li>
                ))}
              </ul>
            </details>
          )}
        </>
      )}
    </section>
  )
}

function State({ s }: { s: Status }) {
  if (s.killed) return <span className="badge stop" role="status">긴급 정지됨 — 주문 금지</span>
  if (!s.enabled) return <span className="badge idle" role="status">실거래 꺼짐 — 주문 안 나감</span>
  return (
    <>
      <span className="badge live-on" role="status">실거래 켜짐 — 실제 주문</span>
      {s.halted_today && <span className="badge stop">일일 손실 한도 도달 — 오늘 매매 중단 (손절만)</span>}
      <span className="note">
        {s.running ? '엔진 실행 중' : '엔진 멈춤'} · 시세 {s.connected ? '연결됨' : '연결 안 됨'}
        {s.reconnects > 0 && ` · 재연결 ${s.reconnects}회`}
      </span>
      {s.error && <span className="note error">{s.error}</span>}
    </>
  )
}

function ConfigForm({ cfg, disabled, onSave }: { cfg: Config; disabled: boolean; onSave: (c: Config) => void }) {
  const [c, setC] = useState(cfg)
  const changed = JSON.stringify(c) !== JSON.stringify(cfg)
  return (
    <form
      className="form live-config"
      onSubmit={(e) => {
        e.preventDefault()
        onSave(c)
      }}
    >
      <fieldset>
        <legend>설정 (실거래가 꺼져 있을 때만 변경)</legend>
        <label>
          운용 자금
          <select value={c.budget_mode} onChange={(e) => setC({ ...c, budget_mode: e.target.value as Config['budget_mode'] })}>
            <option value="all">원화 잔고 전액 (99.9%)</option>
            <option value="fixed">고정 금액 상한</option>
          </select>
        </label>
        {c.budget_mode === 'fixed' && (
          <label>
            상한 (원)
            <input type="number" min={5000} step={1000} value={c.trade_budget_krw} onChange={(e) => setC({ ...c, trade_budget_krw: Number(e.target.value) })} />
          </label>
        )}
        {Object.keys(c.allocation).map((m) => (
          <label key={m}>
            {m} 배분 %
            <input type="number" min={0} max={100} step={5} value={c.allocation[m]} onChange={(e) => setC({ ...c, allocation: { ...c.allocation, [m]: Number(e.target.value) } })} />
          </label>
        ))}
        <label>
          손절 %
          <input type="number" min={0.5} max={20} step={0.5} value={c.stop_loss_pct} onChange={(e) => setC({ ...c, stop_loss_pct: Number(e.target.value) })} />
        </label>
        <label>
          일일 손실 한도 %
          <input type="number" min={0.5} max={50} step={0.5} value={c.daily_loss_limit_pct} onChange={(e) => setC({ ...c, daily_loss_limit_pct: Number(e.target.value) })} />
        </label>
        <button type="submit" disabled={disabled || !changed}>저장</button>
      </fieldset>
    </form>
  )
}
