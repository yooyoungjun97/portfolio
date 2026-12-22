"""전날 종가 비교(모멘텀 1일) 방식 vs 현재 MA5/20. 일봉, 업비트 공개 캔들만 (주문 없음).

조건은 method_backtest.sim(split4)과 완전히 같다: 4슬롯 동시 보유, 계좌 자산 1/4 × 변동성 비중(40%/하한 25%),
손절 3%(종목별), 일일 손실 한도 5%(계좌), 드로다운 가드 25%, 수수료 0.05%×2, 슬리피지 0.05%. 신호 함수만 바꾼다.

신호 (봉 i 시가에 체결, 판단은 봉 i-1까지 = 완성된 봉):
- prev1: 종가[i-1] > 종가[i-2] 이면 매수(미보유 시), 종가[i-1] < 종가[i-2] 이면 매도(현금). 같으면 유지.
- up2  : 매수는 2일 연속 상승(종가[i-1] > 종가[i-2] > 종가[i-3])일 때만, 매도는 prev1과 같음 (하루 하락).

실행: cd backend && uv run python scripts/prevday_backtest.py > 결과.md
"""

import sys
from contextlib import closing
from datetime import UTC, datetime
from types import SimpleNamespace

from coin_backend import candles, db

from method_backtest import sim
from multi_backtest import DD, MARKETS, PERIODS


def prevday(c, need_up: int = 1):
    """need_up일 연속 상승이면 매수, 전날 하락이면 매도."""
    n = len(c)
    entry, exit_ = [None] * n, [None] * n
    for i in range(need_up + 1, n):
        cl = [c[i - 1 - k].close for k in range(need_up + 1)]  # cl[0]=어제, cl[1]=그제, ...
        if all(cl[k] > cl[k + 1] for k in range(need_up)):
            entry[i] = c[i].open
        elif cl[0] < cl[1]:
            exit_[i] = c[i].open
    return entry, exit_


def self_check():
    c = [SimpleNamespace(open=o, close=o) for o in (10, 11, 12, 11, 11, 13)]
    e, x = prevday(c)
    assert [v is not None for v in e] == [False, False, True, True, False, False], e
    assert [v is not None for v in x] == [False, False, False, False, True, False], x
    e, x = prevday(c, 2)
    assert [v is not None for v in e] == [False, False, False, True, False, False], e
    assert [v is not None for v in x] == [False, False, False, False, True, False], x


def main() -> None:
    self_check()
    with closing(db.connect()) as conn:
        cs = {m: candles.load(conn, m, "day", datetime(2022, 12, 1, tzinfo=UTC), datetime(2026, 12, 17, tzinfo=UTC))
              for m in MARKETS}
    print("self-check 통과: prevday 신호", file=sys.stderr)
    btc = {"KRW-BTC": cs["KRW-BTC"]}
    rows = [
        ("BTC 단일 MA5/20", btc, "priority1", None),
        ("split4 MA5/20 (현재 실거래)", cs, "split4", None),
        ("split4 전날 종가 비교", cs, "split4", prevday),
        ("split4 2일 연속 상승", cs, "split4", lambda c: prevday(c, 2)),
        ("BTC 단일 전날 종가 비교", btc, "priority1", prevday),
        ("BTC 단일 2일 연속 상승", btc, "priority1", lambda c: prevday(c, 2)),
    ]
    for dd in (DD, 0):
        print(f"\n### 드로다운 가드 {f'-{dd:.0f}%' if dd else '끔 (전략 자체 비교)'}\n")
        print("| 구간 | 방식 | 수익률 | MDD | 수익/MDD | 거래 | 승률 | 종목별 거래 | 가드 발동 |\n|---|---|---|---|---|---|---|---|---|")
        for name, a, b in PERIODS:
            for label, sel, method, sig in rows:
                r = sim(sel, a, b, method, dd=dd, sig=sig)
                by = " ".join(f"{m[4:]}{n}" for m, n in r["by_market"].items())
                ratio = r["total_return_pct"] / -r["mdd_pct"] if r["mdd_pct"] else 0
                print(f"| {name} | {label} | {r['total_return_pct']:+.1f}% | {r['mdd_pct']:.1f}% | {ratio:.2f} | "
                      f"{r['trade_count']} | {r['win_pct']:.0f}% | {by} | {r['drawdown_halted_at'] or '–'} |")


if __name__ == "__main__":
    main()
