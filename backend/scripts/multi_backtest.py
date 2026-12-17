"""4종목(BTC·ETH·SOL·XRP, 한 번에 한 종목, 우선순위 BTC>ETH>SOL>XRP) vs KRW-BTC 단일 비교. 일봉.

실거래 설정과 같게: MA 5/20, 손절 3%, 변동성 비중 40%/하한 25%, 일일 손실 한도 5%, 드로다운 가드 25%,
수수료 0.05%×2, 슬리피지 0.05%. 규칙은 backtest.run()을 종목 여럿으로 그대로 옮긴 것이다 (BTC 하나만 넣으면 run_period와 같은 결과 — 아래 self-check).
- 보유 중이면 다른 종목 신호 무시. 전략 매도한 봉에 다른 종목 신호가 있으면 그 봉 시가에 바로 산다.
- 같은 봉에 신호가 여럿이면 MARKETS 순서.
shortcut: 손절한 봉에는 다른 종목을 사지 않는다 (실거래는 그날 남은 신호로 살 수 있음 — 봉 안 시각을 모름), 분봉 백테스트가 생기면 재현.
shortcut: 네 종목 모두 캔들이 있는 날만 쓴다 (주요 코인이라 빠지는 날 없음).

실행: cd backend && uv run python scripts/multi_backtest.py > 결과.md  (업비트 공개 캔들만, 주문 없음)
"""

import sys
from contextlib import closing
from datetime import UTC, datetime

from coin_backend import candles, db
from coin_backend.backtest import MIN_ORDER_KRW, enhance, run_period, signals
from coin_backend.pnl import FEE_RATE

MARKETS = ("KRW-BTC", "KRW-ETH", "KRW-SOL", "KRW-XRP")
MA = {"short": 5, "long": 20}
ENH = {"vol_target_pct": 40, "min_weight_pct": 25}
SL, SLIP, DAILY, DD = 3.0, 0.05, 5.0, 25.0
PERIODS = [("최근 1년", "2025-12-17", "2026-12-17"), ("최근 3년", "2023-12-17", "2026-12-17"),
           ("1년차", "2023-12-17", "2024-12-17"), ("2년차", "2024-12-17", "2025-12-17"), ("3년차", "2025-12-17", "2026-12-17")]


def sim(cs: dict, a: str, b: str, initial: float = 1_000_000, dd: float = DD) -> dict:
    """cs = {종목: 캔들} (dict 순서 = 우선순위). backtest.run()과 같은 순서로 한 봉씩 처리."""
    bars = {}
    for m, c in cs.items():
        c = [x for x in c if x.ts < b]
        entry, exit_, _ = signals("ma_cross", c, MA)
        entry, size, _ = enhance(c, entry, **ENH)
        bars[m] = {x.ts: (x, entry[i], exit_[i], size[i]) for i, x in enumerate(c)}
    days = sorted(t for t in set.intersection(*(set(v) for v in bars.values())) if t >= a)
    slip, sl = SLIP / 100, SL / 100
    st = {"cash": initial, "qty": 0.0, "m": None, "cost": 0.0, "stop": 0.0}
    trades, curve = [], []
    peak, day_halt, dd_halted = initial, False, None

    def sell(price, reason):
        gross = st["qty"] * price * (1 - slip)
        fee = gross * FEE_RATE
        st["cash"] += gross - fee
        trades.append((st["m"], gross - fee - st["cost"], reason))
        st["qty"], st["m"] = 0.0, None

    def buy(m, price, w):
        budget = st["cash"] * w
        if budget < MIN_ORDER_KRW:
            return False
        fill = price * (1 + slip)
        st.update(qty=budget / (fill * (1 + FEE_RATE)), cash=st["cash"] - budget, cost=budget, m=m, stop=fill * (1 - sl))
        return True

    for ts in days:
        day = {m: bars[m][ts] for m in cs}
        base = curve[-1] if curve else st["cash"]
        deferred, day_halt, stopped = day_halt, False, False
        if st["m"] and day[st["m"]][2] is not None and not deferred:
            sell(day[st["m"]][2], "전략 청산")
        hi = st["cash"] + (st["qty"] * day[st["m"]][0].high if st["m"] else 0)
        if st["m"] and day[st["m"]][0].low <= st["stop"]:
            sell(min(day[st["m"]][0].open, st["stop"]), "손절")
            stopped = True
        pick = None if st["m"] or stopped or dd_halted else next((m for m in cs if day[m][1] is not None), None)
        if pick and not deferred and buy(pick, day[pick][1], day[pick][3]) and day[pick][0].low <= st["stop"]:
            sell(st["stop"], "손절")
        held = day[st["m"]][0] if st["m"] else None
        lo = st["cash"] + (st["qty"] * held.low if held else 0)
        hi = max(hi, st["cash"] + (st["qty"] * held.high if held else 0))
        if dd and dd_halted is None and lo <= peak * (1 - dd / 100):
            dd_halted = ts
        peak = max(peak, hi)
        if lo <= base * (1 - DAILY / 100):
            day_halt = True
        if deferred:
            if st["m"] and day[st["m"]][2] is not None:
                sell(day[st["m"]][0].close, "전략 청산 (일일 한도로 지연)")
            elif pick and dd_halted is None:
                buy(pick, day[pick][0].close, day[pick][3])
        curve.append(st["cash"] + (st["qty"] * day[st["m"]][0].close if st["m"] else 0))
    if st["m"]:
        sell(bars[st["m"]][days[-1]][0].close, "기간 종료")
        curve[-1] = st["cash"]
    pk, mdd = initial, 0.0
    for e in curve:
        pk = max(pk, e)
        mdd = min(mdd, e / pk - 1)
    return {"total_return_pct": (st["cash"] / initial - 1) * 100, "mdd_pct": mdd * 100, "trade_count": len(trades),
            "by_market": {m: sum(t[0] == m for t in trades) for m in cs}, "drawdown_halted_at": dd_halted}


def main() -> None:
    with closing(db.connect()) as conn:
        cs = {m: candles.load(conn, m, "day", datetime(2022, 12, 1, tzinfo=UTC), datetime(2026, 12, 17, tzinfo=UTC))
              for m in MARKETS}
    print("캔들: " + ", ".join(f"{m} {len(c)}개 {c[0].ts[:10]}~{c[-1].ts[:10]}" for m, c in cs.items()), file=sys.stderr)
    btc = {"KRW-BTC": cs["KRW-BTC"]}
    for _, a, b in PERIODS:  # self-check: BTC 하나면 기존 단일 백테스트와 같아야 한다
        ref = run_period(cs["KRW-BTC"], "ma_cross", MA, a, b, enhance_opts=ENH, stop_loss_pct=SL, slippage_pct=SLIP,
                         daily_loss_limit_pct=DAILY, drawdown_limit_pct=DD)
        got = sim(btc, a, b)
        ref0 = run_period(cs["KRW-BTC"], "ma_cross", MA, a, b, enhance_opts=ENH, stop_loss_pct=SL, slippage_pct=SLIP,
                          daily_loss_limit_pct=DAILY)
        assert abs(sim(btc, a, b, dd=0)["total_return_pct"] - ref0["total_return_pct"]) < 1e-6
        assert abs(got["total_return_pct"] - ref["total_return_pct"]) < 1e-6 and got["trade_count"] == ref["trade_count"], (a, got, ref)
    for dd in (DD, 0):
        print(f"\n### 드로다운 가드 {f'-{dd:.0f}% (걸리면 이후 신규 매수 중단, 실거래는 수동 재설정 전까지)' if dd else '끔 (전략 자체 비교)'}\n")
        table(cs, btc, dd)


def table(cs, btc, dd):
    print("| 구간 | 방식 | 수익률 | MDD | 거래 수 | 종목별 거래 | 드로다운 가드 발동 |\n|---|---|---|---|---|---|---|")
    for name, a, b in PERIODS:
        for label, sel in (("BTC 단일", btc), ("4종목", cs)):
            r = sim(sel, a, b, dd=dd)
            by = " ".join(f"{m[4:]} {n}" for m, n in r["by_market"].items())
            print(f"| {name} ({a}~{b}) | {label} | {r['total_return_pct']:+.1f}% | {r['mdd_pct']:.1f}% | "
                  f"{r['trade_count']} | {by} | {r['drawdown_halted_at'] or '–'} |")


if __name__ == "__main__":
    main()
