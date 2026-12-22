"""4종목(BTC·ETH·SOL·XRP) 활용 방식 비교. 일봉, 업비트 공개 캔들만 (주문 없음).

공통 (multi_backtest와 같음): MA 5/20 교차 신호, 손절 3%(종목별), 일일 손실 한도 5%(계좌 전체), 드로다운 가드 25%,
수수료 0.05%×2, 슬리피지 0.05%. 체결·가드 순서는 multi_backtest.sim과 같고, 한 번에 여러 종목을 들 수 있게 일반화했다.
방식별 파라미터는 새로 고르지 않고 기존 값(MA 20일, 변동성 20일·목표 40%/하한 25%)만 재사용한다 (과최적화 방지).

방식:
- priority1 : 현재 실거래 (한 번에 한 종목, 신호 먼저·같은 날이면 BTC>ETH>SOL>XRP). self-check로 multi_backtest.sim과 일치 확인.
- strength1 : 한 번에 한 종목, 같은 날 신호가 여럿이면 MA5/MA20 이격도 큰 종목.
- split4    : 4슬롯 동시 보유. 신호 난 종목에 계좌 자산의 1/4 × 변동성 비중.
- split4_btc: split4 + 알트(ETH·SOL·XRP)는 전일 BTC 종가 > BTC MA20일 때만 매수.
- invvol4   : 4슬롯, 1/4 대신 종목별 1/변동성 비율로 자산 배분 (변동성 비중 미적용).
- mom1/mom2 : 7일마다 최근 20일 수익률 상위 1·2종목(20일 수익률 > 0만) 보유, 탈락하면 매도. MA 신호 안 씀.

실행: cd backend && uv run python scripts/method_backtest.py > 결과.md
shortcut: 손절한 봉에는 그 종목을 다시 사지 않고, 손절·같은 봉 재진입 순서는 multi_backtest와 같은 단순화를 쓴다.
"""

import sys
from contextlib import closing
from datetime import UTC, datetime

from coin_backend import candles, db
from coin_backend.backtest import MIN_ORDER_KRW, daily_vol, enhance, signals, sma, vol_weight

from multi_backtest import DAILY, DD, ENH, MA, MARKETS, PERIODS, SL, SLIP, sim as sim_priority
from coin_backend.pnl import FEE_RATE

LOOK = 20  # 모멘텀·추세 기준 = 기존 MA 장기 기간 (새 파라미터 아님)
REBAL = 7  # 모멘텀 재조정 주기 (일)
METHODS = {
    "priority1": "현재 방식 (한 종목, BTC>ETH>SOL>XRP)",
    "strength1": "한 종목, 신호 강도(이격도) 우선",
    "split4": "4종목 분산 동시 보유 (1/4씩)",
    "split4_btc": "분산 + BTC 추세 필터(알트)",
    "invvol4": "분산, 변동성 역비중",
    "mom1": "모멘텀 상위 1 (주간)",
    "mom2": "모멘텀 상위 2 (주간)",
}


def prep(cs, b, sig=None):
    """sig(c) -> (entry, exit_): 신호 함수 교체용 (없으면 MA 교차)."""
    out = {}
    for m, c in cs.items():
        c = [x for x in c if x.ts < b]
        closes = [x.close for x in c]
        entry, exit_ = sig(c) if sig else signals("ma_cross", c, MA)[:2]
        entry, size, _ = enhance(c, entry, **ENH)
        s5, s20, vol = sma(closes, MA["short"]), sma(closes, MA["long"]), daily_vol(closes)
        out[m] = {}
        for i, x in enumerate(c):
            j = i - 1  # 봉 i 판단은 봉 i-1까지 (완성된 봉)
            out[m][x.ts] = {
                "c": x, "entry": entry[i], "exit": exit_[i], "w": size[i],
                "spread": s5[j] / s20[j] - 1 if j >= 0 and s20[j] else None,
                "trend": j >= 0 and s20[j] is not None and closes[j] > s20[j],
                "vol": vol[j] if j >= 0 else None,
                "mom": closes[j] / closes[j - LOOK] - 1 if j >= LOOK else None,
            }
    return out


def sim(cs: dict, a: str, b: str, method: str, initial: float = 1_000_000, dd: float = DD, sig=None) -> dict:
    bars = prep(cs, b, sig)
    days = sorted(t for t in set.intersection(*(set(v) for v in bars.values())) if t >= a)
    slip, sl = SLIP / 100, SL / 100
    cash, pos = initial, {}  # pos[m] = {"qty", "cost", "stop"}
    trades, curve = [], []
    peak, day_halt, dd_halted = initial, False, None
    slots = 1 if method in ("priority1", "strength1", "mom1") else 2 if method == "mom2" else 4

    def sell(m, price, reason):
        nonlocal cash
        p = pos.pop(m)
        gross = p["qty"] * price * (1 - slip)
        fee = gross * FEE_RATE
        cash += gross - fee
        trades.append((m, gross - fee - p["cost"], reason))

    def buy(m, price, budget):
        nonlocal cash
        budget = min(budget, cash)
        if budget < MIN_ORDER_KRW:
            return False
        fill = price * (1 + slip)
        pos[m] = {"qty": budget / (fill * (1 + FEE_RATE)), "cost": budget, "stop": fill * (1 - sl)}
        cash -= budget
        return True

    def equity(day, field):
        return cash + sum(p["qty"] * getattr(day[m]["c"], field) for m, p in pos.items())

    def wanted(day, k):
        """오늘 사고 싶은 종목 (우선순위 순)과 종목별 예산."""
        if method.startswith("mom"):
            if k % REBAL:
                return [], {}
            ranked = sorted((m for m in cs if day[m]["mom"] is not None and day[m]["mom"] > 0),
                            key=lambda m: -day[m]["mom"])[:slots]
            return ranked, {m: vol_weight(day[m]["vol"], ENH["vol_target_pct"], ENH["min_weight_pct"]) / slots
                            for m in ranked}
        sig = [m for m in cs if day[m]["entry"] is not None]
        if method == "split4_btc" and "KRW-BTC" in cs and not day["KRW-BTC"]["trend"]:
            sig = [m for m in sig if m == "KRW-BTC"]
        if method == "strength1":
            sig.sort(key=lambda m: -(day[m]["spread"] or 0))
        if method == "invvol4":
            inv = {m: 1 / day[m]["vol"] for m in cs if day[m]["vol"]}
            tot = sum(inv.values())
            return sig, {m: inv.get(m, 0) / tot if tot else 0 for m in sig}
        return sig, {m: day[m]["w"] / slots for m in sig}

    def strategy_sells(day, k, field, reason):
        if method.startswith("mom"):
            if k % REBAL == 0:
                keep = set(wanted(day, k)[0])
                for m in [m for m in pos if m not in keep]:
                    sell(m, getattr(day[m]["c"], field), reason)
            return
        for m in [m for m in pos if day[m]["exit"] is not None]:
            sell(m, getattr(day[m]["c"], field), reason)

    def strategy_buys(day, k, field, skip):
        sig, weight = wanted(day, k)
        eq = equity(day, field)
        bought = []
        for m in sig:
            if m in pos or m in skip or len(pos) >= slots:
                continue
            # 한 종목 방식(slots=1)은 multi_backtest와 같게 현금 전체 × 비중
            budget = cash * weight[m] if slots == 1 else eq * weight[m]
            if buy(m, getattr(day[m]["c"], field), budget):
                bought.append(m)
        return bought

    for k, ts in enumerate(days):
        day = {m: bars[m][ts] for m in cs}
        base = curve[-1] if curve else cash
        deferred, day_halt = day_halt, False
        held_open = bool(pos)
        if not deferred:
            strategy_sells(day, k, "open", "전략 청산")
        hi = equity(day, "high")
        stopped = set()
        for m in list(pos):
            c = day[m]["c"]
            if c.low <= pos[m]["stop"]:
                sell(m, min(c.open, pos[m]["stop"]), "손절")
                stopped.add(m)
        if not deferred and not dd_halted and not (slots == 1 and stopped):
            for m in strategy_buys(day, k, "open", stopped):
                if day[m]["c"].low <= pos[m]["stop"]:
                    sell(m, pos[m]["stop"], "손절")
                    stopped.add(m)
        lo = equity(day, "low")
        hi = max(hi, equity(day, "high"))
        if dd and dd_halted is None and lo <= peak * (1 - dd / 100):
            dd_halted = ts
        peak = max(peak, hi)
        if lo <= base * (1 - DAILY / 100):
            day_halt = True
        if deferred:
            strategy_sells(day, k, "close", "전략 청산 (일일 한도로 지연)")
            if dd_halted is None and not (slots == 1 and (stopped or held_open)):  # 한 종목: 판 날 지연 매수 없음
                strategy_buys(day, k, "close", stopped)
        curve.append(equity(day, "close"))
    for m in list(pos):
        sell(m, bars[m][days[-1]]["c"].close, "기간 종료")
    curve[-1] = cash
    pk, mdd = initial, 0.0
    for e in curve:
        pk = max(pk, e)
        mdd = min(mdd, e / pk - 1)
    wins = sum(t[1] > 0 for t in trades)
    return {"total_return_pct": (cash / initial - 1) * 100, "mdd_pct": mdd * 100, "trade_count": len(trades),
            "win_pct": wins / len(trades) * 100 if trades else 0,
            "by_market": {m: sum(t[0] == m for t in trades) for m in cs}, "drawdown_halted_at": dd_halted}


def self_check(cs):
    """한 종목·우선순위 방식은 multi_backtest.sim과 결과가 같아야 한다 (일반화가 규칙을 안 바꿨다는 증거)."""
    for _, a, b in PERIODS:
        for sel in ({"KRW-BTC": cs["KRW-BTC"]}, cs):
            for dd in (DD, 0):
                ref, got = sim_priority(sel, a, b, dd=dd), sim(sel, a, b, "priority1", dd=dd)
                assert abs(ref["total_return_pct"] - got["total_return_pct"]) < 1e-6, (a, dd, ref, got)
                assert ref["trade_count"] == got["trade_count"], (a, dd, ref, got)


def main() -> None:
    with closing(db.connect()) as conn:
        cs = {m: candles.load(conn, m, "day", datetime(2022, 12, 1, tzinfo=UTC), datetime(2026, 12, 17, tzinfo=UTC))
              for m in MARKETS}
    self_check(cs)
    print("self-check 통과: priority1 == multi_backtest.sim (BTC 단일·4종목, 가드 켬/끔, 전 구간)", file=sys.stderr)
    rows = [("BTC 단일 (기준)", {"KRW-BTC": cs["KRW-BTC"]}, "priority1")] + [(v, cs, k) for k, v in METHODS.items()]
    for dd in (DD, 0):
        print(f"\n### 드로다운 가드 {f'-{dd:.0f}%' if dd else '끔 (전략 자체 비교)'}\n")
        print("| 구간 | 방식 | 수익률 | MDD | 수익/MDD | 거래 | 승률 | 종목별 거래 | 가드 발동 |\n|---|---|---|---|---|---|---|---|---|")
        for name, a, b in PERIODS:
            for label, sel, method in rows:
                r = sim(sel, a, b, method, dd=dd)
                by = " ".join(f"{m[4:]}{n}" for m, n in r["by_market"].items())
                ratio = r["total_return_pct"] / -r["mdd_pct"] if r["mdd_pct"] else 0
                hold = " ⚠판단 보류" if r["trade_count"] < 10 else ""
                print(f"| {name} | {label} | {r['total_return_pct']:+.1f}% | {r['mdd_pct']:.1f}% | {ratio:.2f} | "
                      f"{r['trade_count']}{hold} | {r['win_pct']:.0f}% | {by} | {r['drawdown_halted_at'] or '–'} |")


if __name__ == "__main__":
    main()
