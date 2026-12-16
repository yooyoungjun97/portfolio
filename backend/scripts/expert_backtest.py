"""현재 방식(MA 5/20, 전액, 손절 -3%) vs 개선 옵션 비교 백테스트. KRW-BTC 일봉, 수수료 0.05%×2·슬리피지 0.05%.

실행: cd backend && uv run python scripts/expert_backtest.py  (업비트 공개 캔들만 사용, 주문 없음)
"""

import sys
from contextlib import closing
from datetime import UTC, datetime

from coin_backend import candles, db
from coin_backend.backtest import run_period

MARKET, PARAMS, BASE = "KRW-BTC", {"short": 5, "long": 20}, {"stop_loss_pct": 3.0, "slippage_pct": 0.05}
PERIODS = [  # [시작, 끝)
    ("1년", "2025-12-16", "2026-12-16"),
    ("1년 앞 절반", "2025-12-16", "2026-06-16"),
    ("1년 뒤 절반 = 최근 6개월", "2026-06-16", "2026-12-16"),
    ("6개월 앞 절반", "2026-06-16", "2026-09-16"),
    ("6개월 뒤 절반", "2026-09-16", "2026-12-16"),
    ("(참고) 3년", "2023-12-16", "2026-12-16"),
]
VOL = {"vol_target_pct": 40, "min_weight_pct": 25}
ATR = {"atr_mult": 2.0}
TREND = {"trend_filter": True}
VARIANTS = [
    ("현재 방식", None),
    ("+1 변동성 비중", VOL),
    ("+2 ATR 손절", ATR),
    ("+3 MA200 필터", TREND),
    ("1+2+3 조합", VOL | ATR | TREND),
]
# 조합 민감도: 파라미터를 바꿔도 결론이 유지되는지 (과최적화 점검)
SENS = [(f"조합 목표변동성 {v}% · ATR {m}×", {"vol_target_pct": v, "min_weight_pct": 25, "atr_mult": m, "trend_filter": True})
        for v in (30, 40, 60) for m in (1.5, 2.0, 3.0)]


def row(name, r):
    wr = "–" if r["win_rate_pct"] is None else f"{r['win_rate_pct']:.0f}%"
    return (f"| {name} | {r['total_return_pct']:+.2f}% | {r['mdd_pct']:.2f}% | {r['trade_count']} | {wr} | "
            f"{r['fees_paid']:,.0f} | {r['buy_hold_return_pct']:+.2f}% |")


def main() -> None:
    with closing(db.connect()) as conn:
        c = candles.load(conn, MARKET, "day", datetime(2022, 12, 1, tzinfo=UTC), datetime(2026, 12, 16, tzinfo=UTC))
    print(f"캔들 {len(c)}개: {c[0].ts} ~ {c[-1].ts}\n", file=sys.stderr)
    head = "| 방식 | 수익률 | MDD | 거래 | 승률 | 수수료(원) | 단순보유 |\n|---|---|---|---|---|---|---|"
    for label, a, b in PERIODS:
        print(f"### {label} ({a} ~ {b}, 초기 1,000,000원)\n\n{head}")
        for name, opts in VARIANTS:
            print(row(name, run_period(c, "ma_cross", PARAMS, a, b, enhance_opts=opts, **BASE)))
        print()
    print("### 조합 민감도 (수익률 / MDD)\n")
    print("| 설정 | " + " | ".join(p[0] for p in PERIODS) + " |\n|---|" + "---|" * len(PERIODS))
    for name, opts in SENS:
        cells = [run_period(c, "ma_cross", PARAMS, a, b, enhance_opts=opts, **BASE) for _, a, b in PERIODS]
        print(f"| {name} | " + " | ".join(f"{r['total_return_pct']:+.1f}% / {r['mdd_pct']:.1f}%" for r in cells) + " |")


if __name__ == "__main__":
    main()
