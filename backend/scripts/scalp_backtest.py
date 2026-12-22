"""단타 후보 백테스트 비교 (백테스트 전용, 실거래 코드 경로와 무관).

실행: cd backend && uv run python scripts/scalp_backtest.py
캔들은 별도 캐시 DB(/tmp/scalp-candles.db)에 받는다 — 운영 DB(data/coin.db)는 건드리지 않는다.

엔진(backtest.py)의 신호·체결 규칙을 그대로 따르고, 엔진에 없는 익절과 일일 손실 한도만 여기서 더한다.
- 봉 i-1 종가로 판단, 봉 i 시가 체결. 변동성 돌파는 봉 안 목표가 체결 후 다음 봉 시가 청산.
- 익절·손절이 한 봉에서 둘 다 닿으면 손절이 먼저라고 가정한다 (보수적). 갭이면 시가 체결.
- 돌파 진입 봉 안의 익절은 종가가 익절가 이상일 때만 인정한다 (경로를 모르므로 보수적).
- 일일 손실 한도: KST 날짜 기준, 그날 첫 봉 시가 자산 대비 봉 종가 자산이 -한도 이하면 종가에 청산하고 그날 신규 진입 중단.
"""

import sys
from datetime import UTC, datetime, timedelta

from coin_backend import candles, db
from coin_backend.backtest import Candle, rsi, run_period, signals
from coin_backend.pnl import FEE_RATE

MARKET = "KRW-BTC"
INITIAL = 1_000_000
SLIP = 0.05  # 슬리피지 % (엔진 기본값)
OUT = "/tmp/scalp-backtest-result.md"


def simulate(c: list[Candle], entry, exit_, start: int, *, intrabar=False, tp=0.0, sl=0.0, daily_limit=0.0,
             initial=INITIAL, slippage_pct=SLIP, fee_rate=FEE_RATE) -> dict:
    slip, tp, sl, dl = slippage_pct / 100, tp / 100, sl / 100, daily_limit / 100
    cash, qty, cost, fill_in, fees = initial, 0.0, 0.0, 0.0, 0.0
    pnls: list[float] = []
    curve: list[float] = []
    day, day_start_eq, halted = None, initial, False

    def buy(price):
        nonlocal cash, qty, cost, fill_in, fees
        fill_in = price * (1 + slip)
        qty = cash / (fill_in * (1 + fee_rate))
        fees += qty * fill_in * fee_rate
        cost, cash = cash, 0.0

    def sell(price):
        nonlocal cash, qty, fees
        gross = qty * price * (1 - slip)
        fee = gross * fee_rate
        cash, fees, qty = cash + gross - fee, fees + fee, 0.0
        pnls.append(gross - fee - cost)

    def tp_sl(bar, after_entry_intrabar=False):
        """보유 중 익절/손절 확인. 청산했으면 True."""
        stop, take = fill_in * (1 - sl), fill_in * (1 + tp)
        if after_entry_intrabar:  # 목표가에서 산 봉: 엔진과 같은 경로 가정
            low = bar.low if bar.high - bar.open < bar.open - bar.low else bar.close
            if sl and low <= stop:
                sell(stop); return True
            if tp and bar.close >= take:
                sell(take); return True
            return False
        if sl and bar.open <= stop:
            sell(bar.open); return True
        if tp and bar.open >= take:
            sell(bar.open); return True
        if sl and bar.low <= stop:
            sell(stop); return True
        if tp and bar.high >= take:
            sell(take); return True
        return False

    for i in range(start, len(c)):
        bar = c[i]
        kst_day = (datetime.fromisoformat(bar.ts) + timedelta(hours=9)).date()
        if kst_day != day:
            day, day_start_eq, halted = kst_day, cash + qty * bar.open, False
        closed = False
        if qty and exit_[i] is not None:
            sell(exit_[i]); closed = True
        if qty:
            closed = tp_sl(bar) or closed
        if not qty and not closed and not halted and entry[i] is not None:
            buy(entry[i])
            tp_sl(bar, after_entry_intrabar=intrabar)
        eq = cash + qty * bar.close
        if dl and not halted and eq / day_start_eq - 1 <= -dl:
            if qty:
                sell(bar.close)
            halted, eq = True, cash
        curve.append(eq)
    if qty:
        sell(c[-1].close)
        curve[-1] = cash
    peak, mdd = initial, 0.0
    for e in curve:
        peak = max(peak, e)
        mdd = min(mdd, e / peak - 1)
    return {"ret": (cash / initial - 1) * 100, "mdd": mdd * 100, "trades": len(pnls),
            "win": sum(p > 0 for p in pnls) / len(pnls) * 100 if pnls else None, "fees": fees,
            "bh": (c[-1].close / c[start].open - 1) * 100}


def rsi_signals(c: list[Candle], period=14, buy_at=30, sell_at=55):
    """지시 그대로: RSI ≤ 30 이면 매수, ≥ 55 면 매도 (직전 봉 종가 기준, 이번 봉 시가 체결)."""
    r = rsi([x.close for x in c], period)
    entry, exit_ = [None] * len(c), [None] * len(c)
    for i in range(1, len(c)):
        if r[i - 1] is None:
            continue
        if r[i - 1] <= buy_at:
            entry[i] = c[i].open
        elif r[i - 1] >= sell_at:
            exit_[i] = c[i].open
    return entry, exit_, False


CANDIDATES = {
    "A 시간봉 MA 5/20 +1.5%/-1%": (lambda c: signals("ma_cross", c, {"short": 5, "long": 20}), dict(tp=1.5, sl=1)),
    "B 시간봉 MA 12/48 +2%/-1.5%": (lambda c: signals("ma_cross", c, {"short": 12, "long": 48}), dict(tp=2, sl=1.5)),
    "C 시간봉 RSI14 ≤30매수 ≥55매도 -2%": (rsi_signals, dict(sl=2)),
    "D 시간봉 변동성돌파 k=0.5 +1.5%/-1%": (lambda c: signals("volatility_breakout", c, {"k": 0.5}), dict(tp=1.5, sl=1)),
    "E = A + 일일손실한도 -3%": (lambda c: signals("ma_cross", c, {"short": 5, "long": 20}), dict(tp=1.5, sl=1, daily_limit=3)),
}


def run_candidate(c, sig_fn, kw, a, b):
    end, start = sum(x.ts < b for x in c), sum(x.ts < a for x in c)
    cc = c[:end]
    entry, exit_, intrabar = sig_fn(cc)
    return simulate(cc, entry, exit_, start, intrabar=intrabar, **kw)


def run_baseline(cd, a, b):
    r = run_period(cd, "ma_cross", {"short": 5, "long": 20}, a, b, initial=INITIAL, stop_loss_pct=3.0, slippage_pct=SLIP)
    return {"ret": r["total_return_pct"], "mdd": r["mdd_pct"], "trades": r["trade_count"], "win": r["win_rate_pct"],
            "fees": r["fees_paid"], "bh": r["buy_hold_return_pct"]}


def self_check():
    """합성 캔들로 익절·손절·수수료·일일 한도 확인."""
    bars = [Candle(f"2026-01-01T0{i}:00:00", *ohlc) for i, ohlc in enumerate(
        [(100, 100, 100, 100), (100, 102, 99.5, 101), (100, 100.5, 98, 99), (100, 100, 96, 96)])]
    # 봉1 시가 100에 매수, 고가 102 ≥ 101.5 익절 (손절 99 미도달)
    r = simulate(bars[:2], [None, 100], [None, None], 1, tp=1.5, sl=1, slippage_pct=0)
    exp = 1.015 * (1 - FEE_RATE) / (1 + FEE_RATE) - 1
    assert abs(r["ret"] / 100 - exp) < 1e-9 and r["trades"] == 1, r
    # 봉2: 손절 99와 익절 101.5 중 손절만 닿음
    r = simulate(bars, [None, None, 100, None], [None] * 4, 2, tp=1.5, sl=1, slippage_pct=0)
    assert r["trades"] == 1 and r["win"] == 0 and abs(r["ret"] / 100 - ((99 * (1 - FEE_RATE)) / (100 * (1 + FEE_RATE)) - 1)) < 1e-9
    # 일일 한도 3%: 손절 없이 봉3 종가 96 (-4%)에 강제 청산
    r = simulate(bars, [None, None, None, 100], [None] * 4, 3, daily_limit=3, slippage_pct=0)
    assert r["trades"] == 1 and r["ret"] < -3.9


def fmt(r):
    win = "-" if r["win"] is None else f"{r['win']:.0f}%"
    return f"{r['ret']:+.2f}% | {r['mdd']:.2f}% | {win} | {r['trades']} | {r['fees']:,.0f}원"


def main():
    self_check()
    conn = db.connect("/tmp/scalp-candles.db")
    now = datetime(2026, 12, 15, tzinfo=UTC)
    ch = candles.load(conn, MARKET, "hour", datetime(2026, 5, 1, tzinfo=UTC), now)
    cd = candles.load(conn, MARKET, "day", datetime(2026, 3, 1, tzinfo=UTC), now)
    periods = [
        ("6개월 전체", "2026-06-15", "2026-12-15"),
        ("6개월 앞절반", "2026-06-15", "2026-09-15"),
        ("6개월 뒤절반", "2026-09-15", "2026-12-15"),
        ("3개월 전체", "2026-09-15", "2026-12-15"),
        ("3개월 앞절반", "2026-09-15", "2026-10-31"),
        ("3개월 뒤절반", "2026-10-31", "2026-12-15"),
    ]
    lines = ["# 단타 후보 백테스트 비교 (KRW-BTC)", "",
             f"- 데이터: 업비트 시간봉 {len(ch)}개 ({ch[0].ts} ~ {ch[-1].ts} UTC), 일봉 {len(cd)}개",
             f"- 초기 {INITIAL:,}원, 수수료 매수·매도 각 {FEE_RATE*100:.2f}%, 슬리피지 체결마다 {SLIP}% 불리하게, 전액 투입",
             "- 기간 경계는 UTC 00:00, [시작, 끝). 앞 구간 캔들은 지표 워밍업에만 사용",
             "- 기준선: 현재 실거래 방식 = 일봉 MA 5/20 교차 + 손절 3% (기존 엔진 run_period 그대로, 일일 한도 5%는 미반영)",
             "- 익절·손절 동시 도달 봉은 손절로 처리(보수적). MDD는 봉 종가 기준", ""]
    results = {}
    for label, a, b in periods:
        a_, b_ = a + "T00:00:00", b + "T00:00:00"
        rows = {name: run_candidate(ch, f, kw, a_, b_) for name, (f, kw) in CANDIDATES.items()}
        rows["기준선 일봉 MA 5/20 -3%"] = run_baseline(cd, a_, b_)
        results[label] = rows
        bh = rows["A 시간봉 MA 5/20 +1.5%/-1%"]["bh"]
        lines += [f"## {label} ({a} ~ {b}) — 단순 보유 {bh:+.2f}%", "",
                  "| 후보 | 총수익률 | MDD | 승률 | 거래 | 수수료 합계 |", "|---|---|---|---|---|---|"]
        lines += [f"| {n} | {fmt(r)} |" for n, r in rows.items()]
        lines.append("")
    # 요약: 6개 구간 모두에서 수익(+)인지
    lines += ["## 구간별 수익률 요약 (전체 / 앞절반 / 뒤절반)", "",
              "| 후보 | 6개월 | 6M 앞 | 6M 뒤 | 3개월 | 3M 앞 | 3M 뒤 | 손실 구간 수 |", "|---|---|---|---|---|---|---|---|"]
    for n in results["6개월 전체"]:
        rets = [results[p][n]["ret"] for p, *_ in periods]
        lines.append(f"| {n} | " + " | ".join(f"{x:+.2f}%" for x in rets) + f" | {sum(x <= 0 for x in rets)}/6 |")
    lines.append("")
    text = "\n".join(lines)
    print(text)
    with open(OUT, "w") as f:
        f.write(text)
    return results


if __name__ == "__main__":
    sys.exit(main() and 0)
