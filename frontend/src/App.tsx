import { useEffect, useState } from 'react'
import Backtest, { EquityChart, type Point } from './Backtest'
import LivePanel from './Live'
import { pct, price, qty, signedWon, tone, won } from './format'

type Holding = {
  currency: string
  quantity: number
  avg_buy_price: number
  current_price: number
  eval_amount: number
  pnl: number
  pnl_rate: number | null
}

type Dashboard = {
  mode: 'live' | 'demo'
  price_source: 'live' | 'sample'
  updated_at: string
  total_asset: number
  krw: number
  today_pnl: number
  today_base_at: string | null
  today_pnl_rate: number | null
  total_pnl: number
  total_pnl_rate: number | null
  holdings: Holding[]
}

const REFRESH_MS = 10_000

type Snapshot = { date: string; total_asset: number }

export default function App() {
  const [tab, setTab] = useState<'dashboard' | 'backtest'>('dashboard')
  return (
    <main>
      <header>
        <h1>코인자동매매</h1>
        <nav className="tabs" aria-label="화면">
          <button aria-current={tab === 'dashboard' ? 'page' : undefined} onClick={() => setTab('dashboard')}>대시보드</button>
          <button aria-current={tab === 'backtest' ? 'page' : undefined} onClick={() => setTab('backtest')}>백테스트</button>
        </nav>
      </header>
      {tab === 'dashboard' ? (
        <>
          <LivePanel />
          <Dashboard />
        </>
      ) : (
        <Backtest />
      )}
    </main>
  )
}

function Dashboard() {
  const [data, setData] = useState<Dashboard | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [snaps, setSnaps] = useState<Snapshot[]>([])

  useEffect(() => {
    const loadSnaps = () =>
      fetch('/api/snapshots')
        .then((r) => (r.ok ? r.json() : []))
        .then(setSnaps)
        .catch(() => setSnaps([]))
    const load = () => {
      loadSnaps()
      return fetch('/api/dashboard')
        .then(async (r) => {
          if (!r.ok) throw new Error((await r.json().catch(() => null))?.detail ?? `HTTP ${r.status}`)
          return r.json()
        })
        .then((d: Dashboard) => {
          setData(d)
          setError(null)
        })
        .catch((e: Error) => setError(e.message))
    }
    load()
    const id = setInterval(load, REFRESH_MS)
    return () => clearInterval(id)
  }, [])

  return (
    <>
      <h2>업비트 계좌</h2>
      <div className="modebar">
        {data?.mode === 'demo' && (
          <span className="badge demo" role="status">
            데모 모드 — 샘플 데이터 ({data.price_source === 'live' ? '시세는 실시간' : '시세도 샘플'})
          </span>
        )}
        {data?.mode === 'live' && <span className="badge live">실계좌 조회</span>}
        {data?.mode === 'live' && <span className="note">실현 손익은 이 시스템이 기록한 거래만 반영</span>}
      </div>

      {error && <p className="error" role="alert">불러오기 실패: {error}</p>}
      {!data && !error && <p>불러오는 중…</p>}

      {data && (
        <>
          <section className="stats">
            <Stat label="총 자산" value={won(data.total_asset)} sub={`원화 ${won(data.krw)}`} />
            <Stat
              label="오늘 손익"
              value={signedWon(data.today_pnl)}
              sub={pct(data.today_pnl_rate) + (data.today_base_at ? ` · 기준 ${new Date(data.today_base_at).toLocaleTimeString('ko-KR')}` : '')}
              toneOf={data.today_pnl}
            />
            <Stat label="총 손익" value={signedWon(data.total_pnl)} sub={pct(data.total_pnl_rate)} toneOf={data.total_pnl} />
          </section>

          <section>
            <h2>보유 코인</h2>
            {data.holdings.length === 0 ? (
              <p>보유 코인이 없습니다.</p>
            ) : (
              <table>
                <thead>
                  <tr>
                    <th scope="col">종목</th>
                    <th scope="col">보유 수량</th>
                    <th scope="col">평균 매수가</th>
                    <th scope="col">현재가</th>
                    <th scope="col">평가금액</th>
                    <th scope="col">평가손익</th>
                  </tr>
                </thead>
                <tbody>
                  {data.holdings.map((h) => (
                    <tr key={h.currency}>
                      <th scope="row">{h.currency}</th>
                      <td>{qty(h.quantity)}</td>
                      <td>{price(h.avg_buy_price)}</td>
                      <td>{price(h.current_price)}</td>
                      <td>{won(h.eval_amount)}</td>
                      <td className={tone(h.pnl)}>
                        {signedWon(h.pnl)} <small>({pct(h.pnl_rate)})</small>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
            <p className="updated">마지막 갱신: {new Date(data.updated_at).toLocaleString('ko-KR')}</p>
          </section>

          <section>
            <h2>자산 추이 (KST 00시 총자산)</h2>
            {data.mode === 'demo' ? (
              <p>데모 모드에서는 기록하지 않습니다. 업비트 키를 설정하면 매일 00시 총자산이 쌓입니다.</p>
            ) : (
              <EquityChart curve={assetCurve(snaps, data.total_asset)} initial={snaps[0]?.total_asset ?? data.total_asset} label="총자산" />
            )}
          </section>
        </>
      )}
    </>
  )
}

function Stat({ label, value, sub, toneOf }: { label: string; value: string; sub: string; toneOf?: number }) {
  const cls = toneOf === undefined ? '' : tone(toneOf)
  return (
    <div className="stat">
      <div className="label">{label}</div>
      <div className={`value ${cls}`}>{value}</div>
      <div className={`sub ${cls}`}>{sub}</div>
    </div>
  )
}

// 00시 스냅샷 + 현재 총자산. 점선 기준선 = 첫 기록일 총자산
const assetCurve = (snaps: Snapshot[], current: number): Point[] => [
  ...snaps.map((x) => ({ t: x.date, equity: x.total_asset })),
  { t: '현재', equity: current },
]
