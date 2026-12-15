import { useCallback, useEffect, useState } from 'react'
import { EquityChart, type Point } from './Backtest'
import { pct, price, qty, signedWon, tone, won } from './format'

type Position = { market: string; quantity: number; avg_buy_price: number; entered_at: string; current_price: number | null }
type Config = {
  strategy: string
  params: Record<string, number>
  market: string
  unit: 'day' | 'hour'
  stop_loss_pct: number
  daily_loss_limit_pct: number
  position_pct: number
  initial_krw: number
}
type Status = {
  running: boolean
  killed: boolean
  halted_today: boolean
  connected: boolean
  reconnects: number
  error: string | null
  last_price: number | null
  last_tick_at: string | null
  recent_actions: string[]
  config: Config
  account: {
    initial: number
    cash: number
    total_asset: number
    total_pnl: number
    total_pnl_rate: number | null
    today_pnl: number | null
    today_pnl_rate: number | null
    position: Position | null
  }
}
type Snapshot = { date: string; total_asset: number }
type Trade = {
  id: number
  executed_at: string
  market: string
  side: 'buy' | 'sell'
  price: number
  quantity: number
  fee: number
  realized_pnl: number | null
  reason: string
}

const REFRESH_MS = 5_000
const STRATEGY_NAMES: Record<string, string> = { ma_cross: '이동평균 교차', volatility_breakout: '변동성 돌파', rsi_reversal: 'RSI 역추세' }

async function api<T>(path: string, method = 'GET'): Promise<T> {
  const r = await fetch(path, { method })
  const d = await r.json().catch(() => null)
  if (!r.ok) throw new Error(typeof d?.detail === 'string' ? d.detail : `HTTP ${r.status}`)
  return d
}

const when = (iso: string) => new Date(iso).toLocaleString('ko-KR')

export function EnginePanel() {
  const [s, setS] = useState<Status | null>(null)
  const [snaps, setSnaps] = useState<Snapshot[]>([])
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  const load = useCallback(() => {
    Promise.all([api<Status>('/api/engine/status'), api<Snapshot[]>('/api/engine/snapshots')])
      .then(([st, sn]) => {
        setS(st)
        setSnaps(sn)
        setError(null)
      })
      .catch((e: Error) => setError(e.message))
  }, [])

  useEffect(() => {
    load()
    const id = setInterval(load, REFRESH_MS)
    return () => clearInterval(id)
  }, [load])

  const act = async (path: string, confirmText?: string) => {
    if (confirmText && !window.confirm(confirmText)) return
    setBusy(true)
    try {
      setS(await api<Status>(path, 'POST'))
      setError(null)
    } catch (e) {
      setError((e as Error).message)
    } finally {
      setBusy(false)
      load()
    }
  }

  const a = s?.account
  // 00시 스냅샷 + 현재 총자산
  const curve: Point[] = snaps.map((x) => ({ t: x.date, equity: x.total_asset }))
  if (a) curve.push({ t: '현재', equity: a.total_asset })

  return (
    <section className="engine">
      <h2>페이퍼 트레이딩 엔진</h2>
      <div className="modebar">
        <span className="badge demo" role="status">페이퍼 모드 — 가상 매매, 실제 주문 없음</span>
        {s && <EngineState s={s} />}
      </div>
      {error && <p className="error" role="alert">{error}</p>}
      {!s && !error && <p>불러오는 중…</p>}
      {s && a && (
        <>
          <div className="controls">
            <button onClick={() => act('/api/engine/start')} disabled={busy || s.running || s.killed}>시작</button>
            <button onClick={() => act('/api/engine/stop')} disabled={busy || !s.running}>정지</button>
            {s.killed ? (
              <button onClick={() => act('/api/engine/kill/release', '긴급 정지를 해제할까요? 해제 후 시작을 눌러야 매매가 재개됩니다.')} disabled={busy}>
                긴급 정지 해제
              </button>
            ) : (
              <button className="danger" onClick={() => act('/api/engine/kill', '긴급 정지: 엔진을 멈추고 보유분을 현재가로 전량 매도합니다. 진행할까요?')} disabled={busy}>
                긴급 정지
              </button>
            )}
            <span className="note">
              {STRATEGY_NAMES[s.config.strategy] ?? s.config.strategy} ({Object.entries(s.config.params).map(([k, v]) => `${k} ${v}`).join(', ')}) ·{' '}
              {s.config.market} · {s.config.unit === 'day' ? '일봉' : '시간봉'} · 손절 -{s.config.stop_loss_pct}% · 일일 한도 -{s.config.daily_loss_limit_pct}% · 투입 {s.config.position_pct}%
            </span>
          </div>

          <div className="stats">
            <Stat label="가상 총자산" value={won(a.total_asset)} sub={`원화 ${won(a.cash)} · 원금 ${won(a.initial)}`} />
            <Stat label="오늘 손익" value={a.today_pnl === null ? '–' : signedWon(a.today_pnl)} sub={pct(a.today_pnl_rate)} toneOf={a.today_pnl ?? 0} />
            <Stat label="총 손익" value={signedWon(a.total_pnl)} sub={pct(a.total_pnl_rate)} toneOf={a.total_pnl} />
          </div>

          <h3>보유 포지션</h3>
          {a.position ? (
            <table>
              <thead>
                <tr>
                  <th scope="col">종목</th>
                  <th scope="col">수량</th>
                  <th scope="col">매수가</th>
                  <th scope="col">현재가</th>
                  <th scope="col">손절가</th>
                  <th scope="col">진입 시각</th>
                </tr>
              </thead>
              <tbody>
                <tr>
                  <th scope="row">{a.position.market}</th>
                  <td>{qty(a.position.quantity)}</td>
                  <td>{price(a.position.avg_buy_price)}</td>
                  <td>{a.position.current_price === null ? '–' : price(a.position.current_price)}</td>
                  <td>{s.config.stop_loss_pct ? price(a.position.avg_buy_price * (1 - s.config.stop_loss_pct / 100)) : '없음'}</td>
                  <td>{when(a.position.entered_at)}</td>
                </tr>
              </tbody>
            </table>
          ) : (
            <p>보유 포지션 없음 (전액 원화)</p>
          )}

          <h3>자산 추이 (KST 00시 기준)</h3>
          <EquityChart curve={curve} initial={a.initial} label="가상 총자산" />
        </>
      )}
    </section>
  )
}

function EngineState({ s }: { s: Status }) {
  if (s.killed) return <span className="badge stop">긴급 정지됨</span>
  if (s.halted_today) return <span className="badge stop">일일 손실 한도 도달 — 오늘 매매 중단</span>
  if (!s.running) return <span className="badge idle">정지</span>
  return (
    <>
      <span className="badge live">실행 중</span>
      <span className="note">
        시세 {s.connected ? '연결됨' : '재연결 중'}
        {s.last_price !== null && ` · 현재가 ${price(s.last_price)}`}
        {s.last_tick_at && ` · ${new Date(s.last_tick_at).toLocaleTimeString('ko-KR')}`}
        {s.reconnects > 0 && ` · 재연결 ${s.reconnects}회`}
      </span>
      {s.error && <span className="note error">{s.error}</span>}
    </>
  )
}

export function Stat({ label, value, sub, toneOf }: { label: string; value: string; sub: string; toneOf?: number }) {
  const cls = toneOf === undefined ? '' : tone(toneOf)
  return (
    <div className="stat">
      <div className="label">{label}</div>
      <div className={`value ${cls}`}>{value}</div>
      <div className={`sub ${cls}`}>{sub}</div>
    </div>
  )
}

export function Trades() {
  const [data, setData] = useState<{ total: number; trades: Trade[] } | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    api<{ total: number; trades: Trade[] }>('/api/trades?limit=500')
      .then(setData)
      .catch((e: Error) => setError(e.message))
  }, [])

  return (
    <section>
      <h2>거래 내역 (페이퍼)</h2>
      {error && <p className="error" role="alert">{error}</p>}
      {!data && !error && <p>불러오는 중…</p>}
      {data && data.trades.length === 0 && <p>아직 거래가 없습니다.</p>}
      {data && data.trades.length > 0 && (
        <>
          <table>
            <thead>
              <tr>
                <th scope="col">체결 시각</th>
                <th scope="col">종목</th>
                <th scope="col">구분</th>
                <th scope="col">체결가</th>
                <th scope="col">수량</th>
                <th scope="col">수수료</th>
                <th scope="col">실현 손익</th>
                <th scope="col">매매 이유</th>
              </tr>
            </thead>
            <tbody>
              {data.trades.map((t) => (
                <tr key={t.id}>
                  <th scope="row">{when(t.executed_at)}</th>
                  <td>{t.market}</td>
                  <td className={t.side === 'buy' ? 'up' : 'down'}>{t.side === 'buy' ? '매수' : '매도'}</td>
                  <td>{price(t.price)}</td>
                  <td>{qty(t.quantity)}</td>
                  <td>{won(t.fee)}</td>
                  <td className={t.realized_pnl === null ? '' : tone(t.realized_pnl)}>{t.realized_pnl === null ? '–' : signedWon(t.realized_pnl)}</td>
                  <td className="reason">{t.reason}</td>
                </tr>
              ))}
            </tbody>
          </table>
          <p className="updated">
            {data.total > data.trades.length ? `최근 ${data.trades.length}건 / 전체 ${data.total}건` : `전체 ${data.total}건`} · 체결가는 슬리피지 반영 가격
          </p>
        </>
      )}
    </section>
  )
}
