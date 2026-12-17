import { useCallback, useEffect, useState } from 'react'
import { price, qty, signedWon, tone, won } from './format'

type Config = {
  budget_mode: 'all' | 'fixed'
  trade_budget_krw: number
  stop_loss_pct: number
  daily_loss_limit_pct: number
  vol_sizing: boolean
  target_vol_pct: number
  min_weight_pct: number
  stop_mode: 'fixed' | 'atr'
  atr_mult: number
  trend_filter: boolean
  drawdown_guard: boolean
  drawdown_limit_pct: number
}
// 매매 근거 (백엔드 trades.detail)
type Detail = Partial<{ close: number | null; ma_short: number | null; ma_long: number | null; ma200: number | null; vol20: number | null; atr14: number | null; weight: number; amount: number; stop_mode: string; stop_price: number | null; slot: string; equity: number; pct_of_equity: number; take_profit_price: number }>
type Position = { quantity: number; avg_buy_price: number; entered_at: string; current_price: number | null; stop_price: number; unrealized_pnl: number | null }
type Market = {
  market: string
  last_price: number | null
  last_tick_at: string | null
  signal: { bar: string; entry: boolean; exit: boolean } | null
  note: string | null
  error: string | null
  pending_order: { side: string; reason: string } | null
  position: Position | null
}
type Spot = {
  market: string
  state: 'waiting' | 'ordering' | 'holding' | 'closed' | 'unfilled' | 'skipped' | 'expired'
  last_price: number | null
  note: string | null
  error: string | null
  pending_order: { side: string; reason: string } | null
  rules: { pct_of_equity: number; take_profit_pct: number; stop_loss_pct: number }
  position: (Position & { take_profit_price: number }) | null
}
const SPOT_STATE: Record<Spot['state'], string> = { waiting: '거래 시작 대기', ordering: '주문 결과 확인 중', holding: '보유 중', closed: '종료 (재매수 없음)', unfilled: '매수 미체결 — 종료 (재매수 없음)', skipped: '금액 미달로 건너뜀', expired: '매수 기한(거래 시작 후 1시간) 지나 종료' }
type Order = { id: number; executed_at: string; market: string; side: 'buy' | 'sell'; price: number; quantity: number; fee: number; realized_pnl: number | null; reason: string; detail: Detail | null }
type Status = {
  has_keys: boolean
  enabled: boolean
  killed: boolean
  halted_today: boolean
  drawdown: { peak: number; equity: number; at: string; halted: boolean } | null
  running: boolean
  connected: boolean
  reconnects: number
  error: string | null
  markets: Market[]
  spot: Spot
  config: Config
  orders: Order[]
  logs: { created_at: string; level: string; message: string }[]
  confirm_phrase: string
  rules: { markets: string[]; unit: string; ma: { short: number; long: number } }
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

const budgetText = (c: Config) => (c.budget_mode === 'all' ? '계좌 자산 ÷ 종목 수' : `고정 ${won(c.trade_budget_krw)} ÷ 종목 수`)
const ruleText = (s: Status) =>
  `일봉 ${s.rules.ma.short}/${s.rules.ma.long} 이동평균 교차 · ${s.rules.markets.length} 종목 분산 동시 보유 · 종목당 계좌 자산의 1/${s.rules.markets.length}${s.config.vol_sizing ? ' × 변동성 비중' : ''}`
const optionsText = (c: Config) =>
  [
    c.vol_sizing && `변동성 비중(목표 ${c.target_vol_pct}%, 하한 ${c.min_weight_pct}%)`,
    c.stop_mode === 'atr' && `ATR ${c.atr_mult}× 손절`,
    c.trend_filter && 'MA200 추세 필터',
    c.drawdown_guard && `드로다운 -${c.drawdown_limit_pct}% 매수 중단`,
  ]
    .filter(Boolean)
    .join(' · ')
const stopText = (c: Config) => (c.stop_mode === 'atr' ? `ATR ${c.atr_mult}× (없으면 -${c.stop_loss_pct}%)` : `-${c.stop_loss_pct}%`)
const detailText = (d: Detail | null) => {
  if (!d) return ''
  const n = (v: number | null | undefined, f: (x: number) => string) => (v == null ? null : f(v))
  return [
    d.slot ?? null,
    n(d.equity, (v) => `계좌 자산 ${won(v)}`),
    n(d.pct_of_equity, (v) => `${v}%`),
    n(d.ma_short, (v) => `단기선 ${price(v)}`),
    n(d.ma_long, (v) => `장기선 ${price(v)}`),
    n(d.ma200, (v) => `MA200 ${price(v)}`),
    n(d.vol20, (v) => `변동성 ${v.toFixed(0)}%`),
    n(d.weight, (v) => `비중 ${(v * 100).toFixed(0)}%`),
    n(d.amount, (v) => `주문 ${won(v)}`),
    n(d.take_profit_price, (v) => `익절가 ${price(v)}`),
    n(d.stop_price, (v) => `손절가 ${price(v)}${d.stop_mode === 'atr' ? ' (ATR)' : ''}`),
  ]
    .filter(Boolean)
    .join(' · ')
}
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
      `실제 돈으로 주문이 나갑니다.\n\n종목 ${s.markets.map((m) => m.market).join(', ')}\n${ruleText(s)}\n운용 자금: ${budgetText(s.config)}\n손절 ${stopText(s.config)} · 일일 손실 한도 -${s.config.daily_loss_limit_pct}%\n개선 옵션: ${optionsText(s.config) || '없음'}\n${s.spot.market} 단기 슬롯: ${SPOT_STATE[s.spot.state]} (거래 시작 시 계좌 자산의 ${s.spot.rules.pct_of_equity}% 1회 매수, 익절 +${s.spot.rules.take_profit_pct}% / 손절 -${s.spot.rules.stop_loss_pct}%)\n\n계속하려면 '${s.confirm_phrase}'를 입력하세요.`,
    )
    if (typed === null) return
    run(() => call('/api/live/enable', 'POST', { confirm: typed }))
  }
  const release = () => {
    const typed = window.prompt("긴급 정지를 해제합니다. 해제해도 실거래는 꺼진 상태이며 다시 활성화해야 주문이 나갑니다.\n\n'정지 해제'를 입력하세요.")
    if (typed !== null) run(() => call('/api/live/kill/release', 'POST', { confirm: typed }))
  }
  const resetPeak = () => {
    const typed = window.prompt("현재 자산을 새 고점으로 잡고 신규 매수 중단을 해제합니다.\n\n'고점 재설정'을 입력하세요.")
    if (typed !== null) run(() => call('/api/live/drawdown/reset', 'POST', { confirm: typed }))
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
            <span className="note">{ruleText(s)} · 운용 자금 {budgetText(s.config)} · 손절 {stopText(s.config)} · 일일 한도 -{s.config.daily_loss_limit_pct}%
              {optionsText(s.config) && ` · ${optionsText(s.config)}`}
            </span>
          </div>
          {s.drawdown && (
            <p className={s.drawdown.halted ? 'error' : 'note'} role={s.drawdown.halted ? 'alert' : undefined}>
              {s.drawdown.halted ? '드로다운 한도 도달 — 신규 매수 중단 (손절·매도는 계속)' : '드로다운 감시 중'} · 고점 {won(s.drawdown.peak)} · 최근 자산{' '}
              {won(s.drawdown.equity)} ({((s.drawdown.equity / s.drawdown.peak - 1) * 100).toFixed(1)}%) · 한도 -{s.config.drawdown_limit_pct}%
              {s.drawdown.halted && (
                <>
                  {' '}
                  <button onClick={resetPeak} disabled={busy}>고점 재설정</button>
                </>
              )}
            </p>
          )}
          {!s.has_keys && <p className="note">.env에 업비트 키(자산조회·주문하기 권한)가 있어야 켤 수 있습니다.</p>}
          {!s.running && !s.killed && <ConfigForm key={JSON.stringify(s.config)} cfg={s.config} disabled={busy} onSave={(c) => run(() => call('/api/live/config', 'PUT', c))} />}

          <h3>종목별 상태 · 보유 포지션 (엔진이 산 몫, {s.markets.filter((m) => m.position).length}/{s.markets.length} 보유)</h3>
          <table>
            <thead>
              <tr>
                <th scope="col">종목</th>
                <th scope="col">현재가</th>
                <th scope="col">오늘 신호</th>
                <th scope="col">수량</th>
                <th scope="col">매수 평균가</th>
                <th scope="col">손절가</th>
                <th scope="col">평가액</th>
                <th scope="col">평가손익</th>
                <th scope="col">상태</th>
              </tr>
            </thead>
            <tbody>
              {s.markets.map((m) => (
                <tr key={m.market}>
                  <th scope="row">{m.market}</th>
                  <td>{m.last_price === null ? '–' : price(m.last_price)}</td>
                  <td>{signalText(m)}</td>
                  <td>{m.position ? qty(m.position.quantity) : '보유 없음'}</td>
                  <td>{m.position ? price(m.position.avg_buy_price) : '–'}</td>
                  <td>{m.position ? price(m.position.stop_price) : '–'}</td>
                  <td>{m.position && m.last_price !== null ? won(m.position.quantity * m.last_price) : '–'}</td>
                  <td className={tone(m.position?.unrealized_pnl ?? 0)}>{m.position?.unrealized_pnl == null ? '–' : signedWon(m.position.unrealized_pnl)}</td>
                  <td className={m.error || m.pending_order ? 'reason error' : 'reason'}>
                    {m.pending_order ? `결과 확인 대기: ${m.pending_order.reason}` : m.error ?? m.note ?? ''}
                    {m.position && ` (진입 ${when(m.position.entered_at)})`}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>

          <h3>
            {s.spot.market} 단기 슬롯 (계좌 자산의 {s.spot.rules.pct_of_equity}% · 익절 +{s.spot.rules.take_profit_pct}% · 손절 -{s.spot.rules.stop_loss_pct}% · 1회)
          </h3>
          <p className={s.spot.error || s.spot.pending_order ? 'reason error' : 'reason'}>
            {SPOT_STATE[s.spot.state]}
            {s.spot.last_price !== null && ` · 현재가 ${price(s.spot.last_price)}`}
            {s.spot.position &&
              ` · 수량 ${qty(s.spot.position.quantity)} · 매수가 ${price(s.spot.position.avg_buy_price)} · 익절가 ${price(s.spot.position.take_profit_price)} · 손절가 ${price(s.spot.position.stop_price)}` +
                (s.spot.position.unrealized_pnl == null ? '' : ` · 평가손익 ${signedWon(s.spot.position.unrealized_pnl)}`)}
            {(s.spot.pending_order ? ` · 결과 확인 대기: ${s.spot.pending_order.reason}` : '') + ((s.spot.error ?? s.spot.note) ? ` · ${s.spot.error ?? s.spot.note}` : '')}
          </p>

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
                  <th scope="col">근거</th>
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
                    <td className="reason">{detailText(o.detail)}</td>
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
            <option value="all">계좌 자산 전체 (종목당 1/4)</option>
            <option value="fixed">고정 금액 상한 (종목당 1/4)</option>
          </select>
        </label>
        {c.budget_mode === 'fixed' && (
          <label>
            상한 (원)
            <input type="number" min={40000} step={1000} value={c.trade_budget_krw} onChange={(e) => setC({ ...c, trade_budget_krw: Number(e.target.value) })} />
          </label>
        )}
        <label>
          손절 %
          <input type="number" min={0.5} max={20} step={0.5} value={c.stop_loss_pct} onChange={(e) => setC({ ...c, stop_loss_pct: Number(e.target.value) })} />
        </label>
        <label>
          일일 손실 한도 %
          <input type="number" min={0.5} max={50} step={0.5} value={c.daily_loss_limit_pct} onChange={(e) => setC({ ...c, daily_loss_limit_pct: Number(e.target.value) })} />
        </label>
        <label>
          손절 방식
          <select value={c.stop_mode} onChange={(e) => setC({ ...c, stop_mode: e.target.value as Config['stop_mode'] })}>
            <option value="fixed">고정 %</option>
            <option value="atr">ATR(14) 배수</option>
          </select>
        </label>
        {c.stop_mode === 'atr' && (
          <label>
            ATR 배수
            <input type="number" min={0.5} max={5} step={0.5} value={c.atr_mult} onChange={(e) => setC({ ...c, atr_mult: Number(e.target.value) })} />
          </label>
        )}
        <label>
          <input type="checkbox" checked={c.vol_sizing} onChange={(e) => setC({ ...c, vol_sizing: e.target.checked })} /> 변동성 비중 조절
        </label>
        {c.vol_sizing && (
          <>
            <label>
              목표 변동성 % (연)
              <input type="number" min={5} max={200} step={5} value={c.target_vol_pct} onChange={(e) => setC({ ...c, target_vol_pct: Number(e.target.value) })} />
            </label>
            <label>
              비중 하한 %
              <input type="number" min={5} max={100} step={5} value={c.min_weight_pct} onChange={(e) => setC({ ...c, min_weight_pct: Number(e.target.value) })} />
            </label>
          </>
        )}
        <label>
          <input type="checkbox" checked={c.trend_filter} onChange={(e) => setC({ ...c, trend_filter: e.target.checked })} /> MA200 추세 필터
        </label>
        <label>
          <input type="checkbox" checked={c.drawdown_guard} onChange={(e) => setC({ ...c, drawdown_guard: e.target.checked })} /> 드로다운 매수 중단
        </label>
        {c.drawdown_guard && (
          <label>
            고점 대비 한도 %
            <input type="number" min={2} max={50} step={1} value={c.drawdown_limit_pct} onChange={(e) => setC({ ...c, drawdown_limit_pct: Number(e.target.value) })} />
          </label>
        )}
        <button type="submit" disabled={disabled || !changed}>저장</button>
      </fieldset>
    </form>
  )
}
