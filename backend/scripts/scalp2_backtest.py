"""단타 후보 백테스트 2차 — 거래 빈도를 줄인 규칙 (백테스트 전용, 실거래 코드 경로와 무관).

실행: cd backend && uv run python scripts/scalp2_backtest.py
1차 스크립트(scalp_backtest.py)의 simulate(익절·손절·수수료·슬리피지)와 캐시 DB(/tmp/scalp-candles.db)를 그대로 쓴다.
- 4시간봉: 시간봉을 UTC 0/4/8/12/16/20시 기준으로 묶어 합성.
- 일봉 추세 필터: 봉 i 시가 체결 시점에 '이미 끝난' 일봉만 사용(일봉 ts + 1일 <= 봉 시작). 마지막 완성 일봉 종가 > 그 시점 MA20 일 때만 매수 허용.
  매도 신호와 익절·손절은 필터와 무관하게 동작.
"""

import sys
from bisect import bisect_right
from datetime import UTC, datetime, timedelta

from scalp_backtest import INITIAL, MARKET, SLIP, fmt, rsi_signals, run_baseline, simulate

from coin_backend import candles, db
from coin_backend.backtest import Candle, signals, sma
from coin_backend.pnl import FEE_RATE

OUT = "/tmp/scalp2-result.md"


def to_4h(c: list[Candle]) -> list[Candle]:
    groups: dict[str, list[Candle]] = {}
    for x in c:
        t = datetime.fromisoformat(x.ts)
        groups.setdefault(t.replace(hour=t.hour // 4 * 4).isoformat(), []).append(x)
    # shortcut: 업비트가 거래 없는 시간봉을 빼먹으면 그 4시간봉은 남은 봉으로만 합성된다 (BTC에선 사실상 없음)
    return [Candle(ts, g[0].open, max(b.high for b in g), min(b.low for b in g), g[-1].close) for ts, g in groups.items()]


def trend_ok(c: list[Candle], daily: list[Candle], n=20) -> list[bool]:
    """c[i] 시작 시점에 완성된 일봉 기준 '종가 > MA n' 여부."""
    ma = sma([d.close for d in daily], n)
    ends = [(datetime.fromisoformat(d.ts) + timedelta(days=1)).isoformat() for d in daily]
    out = []
    for x in c:
        k = bisect_right(ends, x.ts) - 1  # 끝난 마지막 일봉
        out.append(k >= 0 and ma[k] is not None and daily[k].close > ma[k])
    return out


def with_filter(sig_fn, daily):
    def f(c):
        entry, exit_, intrabar = sig_fn(c)
        ok = trend_ok(c, daily)
        return [e if g else None for e, g in zip(entry, ok)], exit_, intrabar
    return f


def ma(s, l):
    return lambda c: signals("ma_cross", c, {"short": s, "long": l})


def run_on(c, sig_fn, kw, a, b):
    end, start = sum(x.ts < b for x in c), sum(x.ts < a for x in c)
    entry, exit_, intrabar = sig_fn(c[:end])
    return simulate(c[:end], entry, exit_, start, intrabar=intrabar, **kw)


def self_check(cd):
    # 4시간봉 합성
    hs = [Candle(f"2026-01-01T{h:02d}:00:00", 10 + h, 20 + h, h, 11 + h) for h in range(8)]
    b4 = to_4h(hs)
    assert [(b.ts, b.open, b.high, b.low, b.close) for b in b4] == [
        ("2026-01-01T00:00:00", 10, 23, 0, 14), ("2026-01-01T04:00:00", 14, 27, 4, 18)], b4
    # 일봉 필터: 미완성 일봉은 쓰지 않는다 (같은 날 23시 봉은 전날까지만 봄)
    days = [Candle(f"2026-01-{d:02d}T00:00:00", 1, 1, 1, 1 if d < 21 else 2) for d in range(1, 23)]
    hh = [Candle("2026-01-21T23:00:00", 1, 1, 1, 1), Candle("2026-01-22T00:00:00", 1, 1, 1, 1)]
    assert trend_ok(hh, days) == [False, True]
    # simulate(익절 없음, 손절 3%)가 엔진 run_period 기준선과 같은 결과인지 → J 비교의 공정성
    a, b = "2026-06-15T00:00:00", "2026-12-15T00:00:00"
    r1, r2 = run_on(cd, ma(5, 20), dict(sl=3), a, b), run_baseline(cd, a, b)
    assert abs(r1["ret"] - r2["ret"]) < 1e-9 and r1["trades"] == r2["trades"], (r1, r2)


def main():
    conn = db.connect("/tmp/scalp-candles.db")
    now = datetime(2026, 12, 15, tzinfo=UTC)
    ch = candles.load(conn, MARKET, "hour", datetime(2026, 5, 1, tzinfo=UTC), now)
    cd = candles.load(conn, MARKET, "day", datetime(2026, 3, 1, tzinfo=UTC), now)
    c4 = to_4h(ch)
    self_check(cd)
    rsi25 = lambda c: rsi_signals(c, 14, 25, 60)  # noqa: E731
    cands = {
        "F 1h MA12/48 +일봉필터 +2%/-1.5%": (ch, with_filter(ma(12, 48), cd), dict(tp=2, sl=1.5)),
        "G 4h MA6/24 +3%/-2%": (c4, ma(6, 24), dict(tp=3, sl=2)),
        "H 4h MA6/24 +일봉필터 +3%/-2%": (c4, with_filter(ma(6, 24), cd), dict(tp=3, sl=2)),
        "I 1h RSI14 ≤25매수 ≥60매도 +일봉필터 -2%": (ch, with_filter(rsi25, cd), dict(sl=2)),
        "J 일봉 MA5/20 -3% +익절5%": (cd, ma(5, 20), dict(tp=5, sl=3)),
        "기준선 일봉 MA5/20 -3%": (cd, ma(5, 20), dict(sl=3)),
    }
    periods = [
        ("6개월 전체", "2026-06-15", "2026-12-15"),
        ("6개월 앞절반", "2026-06-15", "2026-09-15"),
        ("6개월 뒤절반", "2026-09-15", "2026-12-15"),
        ("3개월 전체", "2026-09-15", "2026-12-15"),
        ("3개월 앞절반", "2026-09-15", "2026-10-31"),
        ("3개월 뒤절반", "2026-10-31", "2026-12-15"),
    ]
    lines = ["# 단타 후보 백테스트 2차 — 거래 빈도 축소 (KRW-BTC)", "",
             f"- 데이터: 업비트 시간봉 {len(ch)}개 ({ch[0].ts} ~ {ch[-1].ts} UTC), 4시간봉 {len(c4)}개(시간봉 합성), 일봉 {len(cd)}개",
             f"- 초기 {INITIAL:,}원, 수수료 매수·매도 각 {FEE_RATE*100:.2f}%, 슬리피지 체결마다 {SLIP}% 불리하게, 전액 투입",
             "- 기간 경계는 UTC 00:00, [시작, 끝). 앞 구간 캔들은 지표 워밍업에만 사용",
             "- 일봉 추세 필터: 체결 시점에 이미 완성된 일봉의 종가 > 일봉 MA20 일 때만 매수 (미래 데이터 미사용)",
             "- 기준선과 J는 같은 시뮬레이터로 계산. 기준선은 엔진 run_period와 수익률·거래 수가 일치함을 self-check로 확인",
             "- 익절·손절 동시 도달 봉은 손절로 처리(보수적). MDD는 봉 종가 기준. 일일 손실 한도는 미반영", ""]
    results = {}
    for label, a, b in periods:
        a_, b_ = a + "T00:00:00", b + "T00:00:00"
        rows = {n: run_on(c, f, kw, a_, b_) for n, (c, f, kw) in cands.items()}
        results[label] = rows
        bh = rows["F 1h MA12/48 +일봉필터 +2%/-1.5%"]["bh"]
        lines += [f"## {label} ({a} ~ {b}) — 단순 보유 {bh:+.2f}%", "",
                  "| 후보 | 총수익률 | MDD | 승률 | 거래 | 수수료 합계 |", "|---|---|---|---|---|---|"]
        lines += [f"| {n} | {fmt(r)} |" for n, r in rows.items()]
        lines.append("")
    lines += ["## 구간별 수익률 요약", "",
              "| 후보 | 6개월 | 6M 앞 | 6M 뒤 | 3개월 | 3M 앞 | 3M 뒤 | 0% 이하 구간 | 기준선보다 나은 구간 |",
              "|---|---|---|---|---|---|---|---|---|"]
    for n in cands:
        rets = [results[p][n]["ret"] for p, *_ in periods]
        beat = sum(results[p][n]["ret"] > results[p]["기준선 일봉 MA5/20 -3%"]["ret"] for p, *_ in periods)
        lines.append(f"| {n} | " + " | ".join(f"{x:+.2f}%" for x in rets) + f" | {sum(x <= 0 for x in rets)}/6 | {beat}/6 |")
    lines.append("")
    text = "\n".join(lines)
    print(text)
    with open(OUT, "w") as f:
        f.write(text)
    return results


if __name__ == "__main__":
    sys.exit(main() and 0)
