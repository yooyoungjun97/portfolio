"""검증 강화: 실거래 가드를 넣은 백테스트로 MA 기간·손절폭·드로다운 한도 민감도를 본다. KRW-BTC 일봉.

기준 = 실거래 설정: MA 5/20, 손절 3%, 변동성 비중 40%/하한 25%, 일일 손실 한도 5%, 수수료 0.05%×2, 슬리피지 0.05%.
MA·손절 표는 드로다운 가드를 끄고(전략 자체를 보려고) 일일 한도만 켠다. 드로다운 표는 가드를 켠다.
구간마다 초기 자금·고점을 새로 잡는다 (그날 시작했다면).

실행: cd backend && uv run python scripts/robustness_backtest.py > 결과.md  (업비트 공개 캔들만, 주문 없음)
"""

import sys
from contextlib import closing
from datetime import UTC, datetime
from statistics import median

from coin_backend import candles, db
from coin_backend.backtest import run_period

MARKET = "KRW-BTC"
MIN_TRADES = 10  # 이보다 거래가 적은 구간은 판단 보류
Y3 = ("3년", "2023-12-16", "2026-12-16")
YEARS = [("1년차", "2023-12-16", "2024-12-16"), ("2년차", "2024-12-16", "2025-12-16"), ("3년차", "2025-12-16", "2026-12-16")]
HALVES = [(f"6개월 {i + 1}", a, b) for i, (a, b) in enumerate(zip(
    ["2023-12-16", "2024-06-16", "2024-12-16", "2025-06-16", "2025-12-16", "2026-06-16"],
    ["2024-06-16", "2024-12-16", "2025-06-16", "2025-12-16", "2026-06-16", "2026-12-16"]))]
PERIODS = [Y3, *YEARS, *HALVES]
SHORTS, LONGS = range(3, 11), range(15, 41, 5)
ENH = {"vol_target_pct": 40, "min_weight_pct": 25}
BASE = {"stop_loss_pct": 3.0, "slippage_pct": 0.05, "daily_loss_limit_pct": 5.0}


def bt(c, short=5, long=20, period=Y3, **kw):
    return run_period(c, "ma_cross", {"short": short, "long": long}, period[1], period[2], enhance_opts=ENH, **BASE | kw)


def ratio(r):
    return r["total_return_pct"] / -r["mdd_pct"] if r["mdd_pct"] < 0 else None


def cell(r):
    q = ratio(r)
    flag = " (보류)" if r["trade_count"] < MIN_TRADES else ""
    return (f"{r['total_return_pct']:+.1f}% | {r['mdd_pct']:.1f}% | {'–' if q is None else f'{q:.2f}'} | "
            f"{r['trade_count']}{flag}")


def grid(title, val, fmt):
    print(f"#### {title}\n\n| 단기\\장기 | " + " | ".join(map(str, LONGS)) + " |\n|---|" + "---|" * len(LONGS))
    for s in SHORTS:
        print(f"| {s} | " + " | ".join(fmt(val(s, l)) for l in LONGS) + " |")
    print()


def main() -> None:
    with closing(db.connect()) as conn:
        c = candles.load(conn, MARKET, "day", datetime(2022, 12, 1, tzinfo=UTC), datetime(2026, 12, 16, tzinfo=UTC))
    print(f"캔들 {len(c)}개: {c[0].ts} ~ {c[-1].ts}", file=sys.stderr)
    res = {(s, l, p[0]): bt(c, s, l, p) for s in SHORTS for l in LONGS for p in PERIODS}
    hold = {p[0]: res[(5, 20, p[0])]["buy_hold_return_pct"] for p in PERIODS}

    print("## 1. MA 기간 민감도 (드로다운 가드 끔, 일일 한도 5% 켬)\n")
    print("단순보유: " + ", ".join(f"{k} {v:+.1f}%" for k, v in hold.items()) + "\n")
    for key, title, fmt in [
        ("total_return_pct", "3년 수익률 %", lambda v: f"{v:+.0f}"),
        ("mdd_pct", "3년 MDD %", lambda v: f"{v:.1f}"),
        (None, "3년 수익/MDD", lambda v: "–" if v is None else f"{v:.1f}"),
        ("trade_count", "3년 거래 수", str),
    ]:
        grid(title, lambda s, l: ratio(res[(s, l, "3년")]) if key is None else res[(s, l, "3년")][key], fmt)
    for p in YEARS:
        grid(f"{p[0]} ({p[1]}~{p[2]}) 수익률 % [MDD %] — 단순보유 {hold[p[0]]:+.1f}%",
             lambda s, l: res[(s, l, p[0])], lambda r: f"{r['total_return_pct']:+.0f} [{r['mdd_pct']:.0f}]")
    grid("6개월 6구간: 플러스 구간 수 / 최악 구간 수익률 %",
         lambda s, l: [res[(s, l, p[0])]["total_return_pct"] for p in HALVES],
         lambda v: f"{sum(x > 0 for x in v)}/6, {min(v):+.0f}")
    print("거래 수: 1년 구간 " + ", ".join(
        f"{min(res[(s, l, p[0])]['trade_count'] for s in SHORTS for l in LONGS)}~"
        f"{max(res[(s, l, p[0])]['trade_count'] for s in SHORTS for l in LONGS)}건" for p in YEARS)
          + f"; 6개월 구간 최대 {max(res[k]['trade_count'] for k in res if k[2].startswith('6개월'))}건 "
          f"→ 6개월 구간은 전부, 1년 구간은 10건 미만이면 판단 보류.\n")

    r3 = [res[(s, l, "3년")]["total_return_pct"] for s in SHORTS for l in LONGS]
    me = res[(5, 20, "3년")]["total_return_pct"]
    nb = [res[(s, l, "3년")]["total_return_pct"] for s in (4, 5, 6) for l in (15, 20, 25) if (s, l) != (5, 20)]
    print(f"요약: 격자 {len(r3)}개 3년 수익률 중앙값 {median(r3):+.0f}%, 최저 {min(r3):+.0f}%, 최고 {max(r3):+.0f}%, "
          f"플러스 {sum(x > 0 for x in r3)}/{len(r3)}. 5/20 = {me:+.0f}% (상위 {sum(x > me for x in r3) + 1}위), "
          f"이웃 8칸(4~6 × 15~25) 중앙값 {median(nb):+.0f}% (최저 {min(nb):+.0f}%).\n")

    head = "| {} | 수익률 | MDD | 수익/MDD | 거래 |\n|---|---|---|---|---|"
    print("## 2. 손절폭 민감도 (MA 5/20, 드로다운 가드 끔)\n")
    for p in [Y3, *YEARS]:
        print(f"### {p[0]} ({p[1]}~{p[2]})\n\n" + head.format("손절"))
        for sl in (2, 3, 5, 0):
            print(f"| {f'{sl}%' if sl else '없음'} | {cell(bt(c, period=p, stop_loss_pct=sl))} |")
        print()

    print("## 3. 드로다운 한도 (MA 5/20, 손절 3%, 가드 켬 — 걸리면 이후 신규 매수 영구 중단)\n")
    for p in PERIODS:
        print(f"### {p[0]} ({p[1]}~{p[2]})\n\n| 한도 | 수익률 | MDD | 수익/MDD | 거래 | 가드 발동 |\n|---|---|---|---|---|---|")
        for dd in (0, 10, 20, 25):
            r = bt(c, period=p, drawdown_limit_pct=dd)
            print(f"| {f'-{dd}%' if dd else '가드 없음'} | {cell(r)} | {r['drawdown_halted_at'] or '–'} |")
        print()


if __name__ == "__main__":
    main()
