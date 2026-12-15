import { useEffect, useState } from 'react'
import { pct, price, signedWon, tone, won } from './format'

type Param = { key: string; label: string; default: number; min: number; max: number; step: number }
type Strategy = { id: string; name: string; description: string; params: Param[] }
export type Point = { t: string; equity: number; hold?: number }
type Trade = {
  entry_ts: string
  exit_ts: string
  entry_price: number
  exit_price: number
  pnl: number
  return_pct: number
  reason: string
}
type Result = {
  start: string
  end: string
  initial: number
  final_equity: number
  total_return_pct: number
  buy_hold_return_pct: number
  mdd_pct: number
  win_rate_pct: number | null
  trade_count: number
  fees_paid: number
  equity_curve: Point[]
  trades: Trade[]
}
type Response = { full: Result; train: Result | null; test: Result | null }

const MARKETS = ['KRW-BTC', 'KRW-ETH', 'KRW-SOL', 'KRW-XRP']
const isoDate = (d: Date) => d.toISOString().slice(0, 10)
const addDays = (s: string, n: number) => isoDate(new Date(Date.parse(s) + n * 86_400_000))
const midDate = (a: string, b: string) => isoDate(new Date((Date.parse(a) + Date.parse(b)) / 2))
// 캔들 시각은 UTC. 일봉은 KST 09:00 시작이라 날짜만 보여준다
const day = (ts: string) => ts.slice(0, 10)
const defaults = (ps: Param[]) => Object.fromEntries(ps.map((p) => [p.key, p.default]))

export default function Backtest() {
  const [strategies, setStrategies] = useState<Strategy[]>([])
  const [common, setCommon] = useState<Param[]>([])
  const [strategyId, setStrategyId] = useState('')
  const [params, setParams] = useState<Record<string, number>>({})
  const [commonValues, setCommonValues] = useState<Record<string, number>>({})
  const [market, setMarket] = useState('KRW-BTC')
  const [unit, setUnit] = useState<'day' | 'hour'>('day')
  const [end, setEnd] = useState(() => addDays(isoDate(new Date()), -1))
  const [start, setStart] = useState(() => addDays(isoDate(new Date()), -365))
  const [useSplit, setUseSplit] = useState(true)
  const [split, setSplit] = useState(() => midDate(addDays(isoDate(new Date()), -365), addDays(isoDate(new Date()), -1)))
  const [result, setResult] = useState<Response | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [running, setRunning] = useState(false)

  useEffect(() => {
    fetch('/api/strategies')
      .then((r) => r.json())
      .then((d: { strategies: Strategy[]; common_params: Param[] }) => {
        setStrategies(d.strategies)
        setCommon(d.common_params)
        setStrategyId(d.strategies[0].id)
        setParams(defaults(d.strategies[0].params))
        setCommonValues(defaults(d.common_params))
      })
      .catch(() => setError('전략 목록을 불러오지 못했습니다'))
  }, [])

  const strategy = strategies.find((s) => s.id === strategyId)

  const run = async () => {
    setRunning(true)
    setError(null)
    try {
      const r = await fetch('/api/backtest', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          strategy: strategyId, market, unit, start, end, params,
          split_date: useSplit ? split : null,
          ...commonValues,
        }),
      })
      const d = await r.json().catch(() => null)
      if (!r.ok) {
        const detail = d?.detail
        throw new Error(typeof detail === 'string' ? detail : Array.isArray(detail) ? detail.map((x) => x.msg).join(', ') : `HTTP ${r.status}`)
      }
      setResult(d)
    } catch (e) {
      setError((e as Error).message)
    } finally {
      setRunning(false)
    }
  }

  const periods: [string, Result][] = []
  if (result) {
    periods.push(['전체', result.full])
    if (result.train && result.test) periods.push(['학습 구간', result.train], ['검증 구간', result.test])
  }

  return (
    <>
      <section className="form">
        <h2>백테스트</h2>
        <form
          onSubmit={(e) => {
            e.preventDefault()
            run()
          }}
        >
          <fieldset>
            <legend>대상</legend>
            <label>
              전략
              <select
                value={strategyId}
                onChange={(e) => {
                  setStrategyId(e.target.value)
                  setParams(defaults(strategies.find((s) => s.id === e.target.value)!.params))
                }}
              >
                {strategies.map((s) => (
                  <option key={s.id} value={s.id}>{s.name}</option>
                ))}
              </select>
            </label>
            <label>
              종목
              <input list="markets" value={market} onChange={(e) => setMarket(e.target.value.toUpperCase())} pattern="KRW-[A-Z0-9]+" required />
              <datalist id="markets">
                {MARKETS.map((m) => <option key={m} value={m} />)}
              </datalist>
            </label>
            <label>
              캔들
              <select value={unit} onChange={(e) => setUnit(e.target.value as 'day' | 'hour')}>
                <option value="day">일봉</option>
                <option value="hour">시간봉 (최대 2년)</option>
              </select>
            </label>
          </fieldset>
          <fieldset>
            <legend>기간 (UTC 날짜)</legend>
            <label>시작<input type="date" value={start} onChange={(e) => setStart(e.target.value)} required /></label>
            <label>종료<input type="date" value={end} onChange={(e) => setEnd(e.target.value)} required /></label>
            <label className="check">
              <input type="checkbox" checked={useSplit} onChange={(e) => setUseSplit(e.target.checked)} />
              학습/검증 분할
            </label>
            {useSplit && (
              <label>검증 시작일<input type="date" value={split} onChange={(e) => setSplit(e.target.value)} required /></label>
            )}
          </fieldset>
          <fieldset>
            <legend>파라미터</legend>
            {[...(strategy?.params ?? []).map((p) => [p, params, setParams] as const),
              ...common.map((p) => [p, commonValues, setCommonValues] as const)].map(([p, values, set]) => (
              <label key={p.key}>
                {p.label}
                <input
                  type="number" min={p.min} max={p.max} step={p.step} required
                  value={values[p.key] ?? ''}
                  onChange={(e) => set({ ...values, [p.key]: e.target.valueAsNumber })}
                />
              </label>
            ))}
          </fieldset>
          {strategy && <p className="note">{strategy.description}. 수수료 매수·매도 각 0.05% 반영.</p>}
          <button type="submit" disabled={running || !strategy}>{running ? '실행 중…' : '실행'}</button>
        </form>
      </section>

      {error && <p className="error" role="alert">실패: {error}</p>}

      {result && (
        <>
          <section>
            <h2>결과</h2>
            <table>
              <thead>
                <tr>
                  <th scope="col">구간</th>
                  <th scope="col">기간</th>
                  <th scope="col">총 수익률</th>
                  <th scope="col">단순 보유</th>
                  <th scope="col">최대 낙폭</th>
                  <th scope="col">승률</th>
                  <th scope="col">거래 수</th>
                  <th scope="col">수수료</th>
                </tr>
              </thead>
              <tbody>
                {periods.map(([label, r]) => (
                  <tr key={label}>
                    <th scope="row">{label}</th>
                    <td>{day(r.start)} ~ {day(r.end)}</td>
                    <td className={tone(r.total_return_pct)}>{pct(r.total_return_pct)}</td>
                    <td className={tone(r.buy_hold_return_pct)}>{pct(r.buy_hold_return_pct)}</td>
                    <td>{pct(r.mdd_pct)}</td>
                    <td>{r.win_rate_pct === null ? '–' : `${r.win_rate_pct.toFixed(1)}%`}</td>
                    <td>{r.trade_count}</td>
                    <td>{won(r.fees_paid)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
            <p className="note">
              단순 보유 = 시작 시가에 사서 끝까지 들고 있었을 때 (수수료 제외). 학습·검증 구간은 각각 초기 자금 {won(result.full.initial)}으로 따로 계산.
              검증 구간 성과가 학습 구간보다 크게 나쁘면 과최적화를 의심하세요.
            </p>
          </section>

          <section>
            <h2>자산 곡선 (전체 구간)</h2>
            <EquityChart curve={result.full.equity_curve} initial={result.full.initial} split={result.test?.start} />
          </section>

          <section>
            <details>
              <summary>거래 내역 ({result.full.trades.length}건, 전체 구간)</summary>
              <table>
                <thead>
                  <tr>
                    <th scope="col">매수</th>
                    <th scope="col">매도</th>
                    <th scope="col">매수가</th>
                    <th scope="col">매도가</th>
                    <th scope="col">손익</th>
                    <th scope="col">사유</th>
                  </tr>
                </thead>
                <tbody>
                  {result.full.trades.map((t, i) => (
                    <tr key={i}>
                      <th scope="row">{t.entry_ts.replace('T', ' ').slice(0, 16)}</th>
                      <td>{t.exit_ts.replace('T', ' ').slice(0, 16)}</td>
                      <td>{price(t.entry_price)}</td>
                      <td>{price(t.exit_price)}</td>
                      <td className={tone(t.pnl)}>{signedWon(t.pnl)} <small>({pct(t.return_pct)})</small></td>
                      <td>{t.reason}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </details>
          </section>
        </>
      )}
    </>
  )
}

const W = 800
const H = 280
const PAD = { l: 90, r: 16, t: 16, b: 28 }

// hold가 없는 곡선(페이퍼 계좌 자산 추이)도 그린다
export function EquityChart({ curve, initial, split, label = '전략 자산' }: { curve: Point[]; initial: number; split?: string; label?: string }) {
  const [hover, setHover] = useState<number | null>(null)
  if (curve.length < 2) return <p>표시할 데이터가 부족합니다.</p>
  const hasHold = curve[0].hold !== undefined
  const values = curve.flatMap((p) => (hasHold ? [p.equity, p.hold ?? p.equity] : [p.equity])).concat(initial)
  const lo = Math.min(...values)
  const hi = Math.max(...values)
  const x = (i: number) => PAD.l + (i / (curve.length - 1)) * (W - PAD.l - PAD.r)
  const y = (v: number) => PAD.t + (1 - (v - lo) / (hi - lo || 1)) * (H - PAD.t - PAD.b)
  const line = (key: 'equity' | 'hold') => curve.map((p, i) => `${x(i).toFixed(1)},${y(p[key] ?? p.equity).toFixed(1)}`).join(' ')
  const splitIdx = split ? curve.findIndex((p) => p.t >= split) : -1
  const last = curve[curve.length - 1]
  const h = hover === null ? null : curve[hover]

  return (
    <figure className="chart">
      <div className="legend" aria-hidden="true">
        <span><i className="swatch strategy" />{label}</span>
        {hasHold && <span><i className="swatch hold" />단순 보유</span>}
      </div>
      <svg
        viewBox={`0 0 ${W} ${H}`}
        role="img"
        aria-label={`자산 곡선: ${won(initial)}에서 ${won(last.equity)}로${hasHold ? ` (단순 보유 ${won(last.hold ?? 0)})` : ''}`}
        onPointerMove={(e) => {
          const box = e.currentTarget.getBoundingClientRect()
          const px = ((e.clientX - box.left) / box.width) * W
          setHover(Math.max(0, Math.min(curve.length - 1, Math.round(((px - PAD.l) / (W - PAD.l - PAD.r)) * (curve.length - 1)))))
        }}
        onPointerLeave={() => setHover(null)}
      >
        {[hi, (hi + lo) / 2, lo].map((v) => (
          <g key={v} className="axis">
            <line x1={PAD.l} x2={W - PAD.r} y1={y(v)} y2={y(v)} />
            <text x={PAD.l - 8} y={y(v) + 4} textAnchor="end">{hi - lo < 300_000 ? won(v) : `${Math.round(v / 10_000).toLocaleString('ko-KR')}만`}</text>
          </g>
        ))}
        <line className="baseline" x1={PAD.l} x2={W - PAD.r} y1={y(initial)} y2={y(initial)} />
        <text className="axis-text" x={PAD.l} y={H - 8}>{day(curve[0].t)}</text>
        <text className="axis-text" x={W - PAD.r} y={H - 8} textAnchor="end">{day(last.t)}</text>
        {splitIdx > 0 && (
          <g className="split">
            <line x1={x(splitIdx)} x2={x(splitIdx)} y1={PAD.t} y2={H - PAD.b} />
            <text x={x(splitIdx) + 4} y={PAD.t + 10}>검증 시작</text>
          </g>
        )}
        {hasHold && <polyline className="hold" points={line('hold')} />}
        <polyline className="strategy" points={line('equity')} />
        {h && hover !== null && (
          <g className="crosshair">
            <line x1={x(hover)} x2={x(hover)} y1={PAD.t} y2={H - PAD.b} />
            <circle cx={x(hover)} cy={y(h.equity)} r={4} />
          </g>
        )}
      </svg>
      <figcaption className="tooltip" aria-live="polite">
        {h
          ? `${h.t.replace('T', ' ').slice(0, 16)} · ${label} ${won(h.equity)}${hasHold ? ` · 단순 보유 ${won(h.hold ?? 0)}` : ''}`
          : '그래프에 마우스를 올리면 시점별 자산이 보입니다. 점선 = 초기 자금'}
      </figcaption>
    </figure>
  )
}
