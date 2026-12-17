"""백테스트: 전략 신호 + 시뮬레이션 엔진. 순수 함수만 둔다 — 단위 테스트 대상.

체결 모델 (미래 데이터를 보지 않는다):
- 지표 전략(이동평균·RSI)은 봉 i-1 종가로 판단하고 봉 i 시가에 체결한다.
- 변동성 돌파는 봉 i 안에서 목표가에 닿으면 목표가에 사고, 다음 봉 시가에 판다.
- 손절: 매수 체결가 × (1 − 손절%)에 닿으면 그 가격에 판다. 시가부터 그 아래(갭 하락)면 시가에 판다.
  봉 중간에 산 봉(변동성 돌파)은 봉 안의 경로를 가정한다: 시가가 고가에 가까우면 시가→고가→저가→종가,
  아니면 시가→저가→고가→종가. 앞의 경우 저가로, 뒤의 경우 종가로 손절을 판단한다.
- 모든 체결에 슬리피지(불리한 방향)와 수수료(매수·매도 각 0.05%)를 적용한다.
- 기간 끝에 보유 중이면 마지막 종가에 판 것으로 계산한다.
- MDD는 봉 종가 기준 자산으로 잰다. 봉 안의 순간 낙폭은 더 클 수 있다.
"""

from dataclasses import asdict, dataclass
from math import sqrt
from statistics import pstdev

from coin_backend.pnl import FEE_RATE

MIN_ORDER_KRW = 5_000  # 업비트 원화 마켓 최소 주문 금액
TREND_MA = 200  # 장기 추세 필터 이동평균 기간
VOL_DAYS = 20  # 변동성 비중 조절: 최근 20개 일간 수익률
ATR_DAYS = 14
MAX_STOP_PCT = 20  # ATR 손절가는 진입가 대비 최대 -20% (실거래 고정 손절 상한과 같음)


@dataclass
class Candle:
    ts: str  # 캔들 시작 시각 UTC
    open: float
    high: float
    low: float
    close: float


@dataclass
class Trade:
    entry_ts: str
    exit_ts: str
    entry_price: float  # 체결가 (슬리피지 포함)
    exit_price: float
    quantity: float
    pnl: float  # 수수료 차감 후 원화 손익
    return_pct: float
    reason: str  # 청산 이유


def _param(key, label, default, lo, hi, step):
    return {"key": key, "label": label, "default": default, "min": lo, "max": hi, "step": step}


STRATEGIES = {
    "volatility_breakout": {
        "name": "변동성 돌파",
        "description": "당일 시가 + 전일 변동폭 × k 를 넘으면 매수, 다음 봉 시가에 매도",
        "params": [_param("k", "돌파 계수 k", 0.5, 0.1, 1.5, 0.05)],
    },
    "ma_cross": {
        "name": "이동평균 교차",
        "description": "단기 이평이 장기 이평을 상향 돌파하면 매수, 하향 돌파하면 매도 (다음 봉 시가 체결)",
        "params": [_param("short", "단기 기간", 5, 2, 100, 1), _param("long", "장기 기간", 20, 3, 300, 1)],
    },
    "rsi_reversal": {
        "name": "RSI 역추세",
        "description": "RSI가 과매도 기준을 아래에서 위로 회복하면 매수, 과매수 기준을 넘으면 매도 (다음 봉 시가 체결)",
        "params": [_param("period", "RSI 기간", 14, 2, 100, 1), _param("oversold", "과매도 기준", 30, 5, 50, 1),
                   _param("overbought", "과매수 기준", 70, 50, 95, 1)],
    },
}
COMMON_PARAMS = [
    _param("stop_loss_pct", "손절 % (0=끔)", 3.0, 0, 50, 0.5),
    _param("slippage_pct", "슬리피지 %", 0.05, 0, 2, 0.01),
    _param("position_pct", "투입 비율 %", 100, 1, 100, 1),
]


def resolve_params(strategy: str, given: dict[str, float]) -> dict[str, float]:
    """기본값을 채우고 범위를 검사한다. 잘못되면 ValueError."""
    if strategy not in STRATEGIES:
        raise ValueError(f"알 수 없는 전략: {strategy}")
    spec = STRATEGIES[strategy]["params"]
    unknown = set(given) - {p["key"] for p in spec}
    if unknown:
        raise ValueError(f"알 수 없는 파라미터: {', '.join(sorted(unknown))}")
    out = {}
    for p in spec:
        v = float(given.get(p["key"], p["default"]))
        if not p["min"] <= v <= p["max"]:
            raise ValueError(f"{p['label']}는 {p['min']}~{p['max']} 범위여야 합니다")
        if p["step"] == 1 and v != int(v):
            raise ValueError(f"{p['label']}는 정수여야 합니다")
        out[p["key"]] = v
    if strategy == "ma_cross" and out["short"] >= out["long"]:
        raise ValueError("단기 기간은 장기 기간보다 짧아야 합니다")
    if strategy == "rsi_reversal" and out["oversold"] >= out["overbought"]:
        raise ValueError("과매도 기준은 과매수 기준보다 낮아야 합니다")
    return out


def warmup_bars(strategy: str, params: dict[str, float]) -> int:
    """지표 계산에 필요한 시작 전 봉 수."""
    return {"volatility_breakout": 1, "ma_cross": int(params.get("long", 0)) + 2,
            "rsi_reversal": int(params.get("period", 0)) * 5}[strategy]  # RSI(와일더)는 수렴에 기간의 수 배가 필요


def sma(values: list[float], n: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    s = 0.0
    for i, v in enumerate(values):
        s += v - (values[i - n] if i >= n else 0)
        if i >= n - 1:
            out[i] = s / n
    return out


def rsi(closes: list[float], period: int) -> list[float | None]:
    """와일더 RSI."""
    out: list[float | None] = [None] * len(closes)
    if len(closes) <= period:
        return out
    diffs = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    gain = sum(max(d, 0) for d in diffs[:period]) / period
    loss = sum(max(-d, 0) for d in diffs[:period]) / period
    for i in range(period, len(closes)):
        if i > period:
            d = diffs[i - 1]
            gain = (gain * (period - 1) + max(d, 0)) / period
            loss = (loss * (period - 1) + max(-d, 0)) / period
        out[i] = (50.0 if gain == 0 else 100.0) if loss == 0 else 100 - 100 / (1 + gain / loss)
    return out


def daily_vol(closes: list[float], n: int = VOL_DAYS) -> list[float | None]:
    """봉 i까지 최근 n개 일간 수익률의 표준편차, 연율화(×√365) %. 코인은 365일 거래."""
    out: list[float | None] = [None] * len(closes)
    for i in range(n, len(closes)):
        out[i] = pstdev(closes[j] / closes[j - 1] - 1 for j in range(i - n + 1, i + 1)) * sqrt(365) * 100
    return out


def atr(c: list[Candle], n: int = ATR_DAYS) -> list[float | None]:
    """와일더 ATR. 봉 i 값은 봉 i까지의 진폭(True Range)으로 계산."""
    out: list[float | None] = [None] * len(c)
    if len(c) <= n:
        return out
    tr = [0.0] + [max(x.high - x.low, abs(x.high - p.close), abs(x.low - p.close)) for p, x in zip(c, c[1:])]
    a = sum(tr[1:n + 1]) / n
    out[n] = a
    for i in range(n + 1, len(c)):
        a = (a * (n - 1) + tr[i]) / n
        out[i] = a
    return out


def vol_weight(vol_pct: float | None, target_pct: float, min_pct: float) -> float:
    """투입 비중 = 목표 변동성 / 실현 변동성, [하한, 1]로 자른다. 변동성을 모르면 하한 (보수적으로)."""
    if not vol_pct:
        return min_pct / 100
    return max(min_pct / 100, min(1.0, target_pct / vol_pct))


def enhance(c: list[Candle], entry, *, trend_filter: bool = False, vol_target_pct: float | None = None,
            min_weight_pct: float = 25, atr_mult: float | None = None):
    """개선 옵션을 신호에 입힌다. 봉 i 매수 판단에는 봉 i-1까지만 쓴다 (실거래의 '완성된 봉'과 같음).
    (entry, size, stop_dist): size[i] = 투입 비중(0~1), stop_dist[i] = 진입가에서 손절가까지 거리 (None=고정 %)."""
    n, closes = len(c), [x.close for x in c]
    ma = sma(closes, TREND_MA) if trend_filter else None
    vol = daily_vol(closes) if vol_target_pct else None
    a = atr(c) if atr_mult else None
    entry, size, dist = list(entry), [1.0] * n, [None] * n
    for i in range(1, n):
        if entry[i] is None:
            continue
        if ma and (ma[i - 1] is None or closes[i - 1] < ma[i - 1]):  # 데이터 부족도 매수 안 함
            entry[i] = None
            continue
        if vol:
            size[i] = vol_weight(vol[i - 1], vol_target_pct, min_weight_pct)
        if a and a[i - 1] is not None:
            dist[i] = atr_mult * a[i - 1]
    return entry, size, dist


def signals(strategy: str, c: list[Candle], p: dict[str, float]):
    """(entry, exit, intrabar). entry[i]: 봉 i에 살 가격, exit[i]: 봉 i 시작에 보유 중이면 팔 가격. None=신호 없음."""
    n = len(c)
    entry: list[float | None] = [None] * n
    exit_: list[float | None] = [None] * n
    if strategy == "volatility_breakout":
        for i in range(1, n):
            target = c[i].open + p["k"] * (c[i - 1].high - c[i - 1].low)
            if c[i].high >= target:
                entry[i] = target
            exit_[i] = c[i].open  # 전 봉에 샀으면 이번 봉 시가에 판다
        return entry, exit_, True
    closes = [x.close for x in c]
    if strategy == "ma_cross":
        s, l = sma(closes, int(p["short"])), sma(closes, int(p["long"]))
        for i in range(2, n):
            if l[i - 2] is None:
                continue
            if s[i - 2] <= l[i - 2] and s[i - 1] > l[i - 1]:
                entry[i] = c[i].open
            elif s[i - 2] >= l[i - 2] and s[i - 1] < l[i - 1]:
                exit_[i] = c[i].open
        return entry, exit_, False
    if strategy == "rsi_reversal":
        r = rsi(closes, int(p["period"]))
        for i in range(2, n):
            if r[i - 2] is None:
                continue
            if r[i - 2] < p["oversold"] <= r[i - 1]:
                entry[i] = c[i].open
            elif r[i - 1] > p["overbought"]:
                exit_[i] = c[i].open
        return entry, exit_, False
    raise ValueError(f"알 수 없는 전략: {strategy}")


def run(c: list[Candle], entry, exit_, *, start: int = 0, intrabar: bool = False, initial: float = 1_000_000,
        stop_loss_pct: float = 3.0, slippage_pct: float = 0.05, position_pct: float = 100,
        fee_rate: float = FEE_RATE, size: list[float] | None = None,
        stop_dist: list[float | None] | None = None, daily_loss_limit_pct: float = 0,
        drawdown_limit_pct: float = 0) -> dict:
    """봉 start부터 끝까지 시뮬레이션. 결과 지표와 자산 곡선을 돌려준다.
    size·stop_dist는 enhance()의 결과 (없으면 비중 100%, 고정 % 손절).
    실거래 가드 (0=끔, live.py와 같은 규칙을 일봉으로 근사):
    - drawdown_limit_pct: 자산이 고점 대비 이만큼 떨어지면 이후 신규 매수 영구 중단 (실거래는 수동 재설정 전까지). 손절·청산은 계속.
      봉 안 최저 자산(저가 평가)을 직전 고점과 비교하고, 고점은 봉 안 최고 자산(고가 평가)으로 갱신한다.
    - daily_loss_limit_pct: 한 봉 동안 자산이 봉 시작(직전 종가) 대비 이만큼 줄면 다음 봉 시가의 전략 매매를 그 봉 종가로 미룬다.
      실거래는 KST 자정(봉 중간)에 기준을 다시 잡고 한도도 풀린다. 그래서 09~24시에 닿은 한도는 다음 봉 시가 매매를 막지 않고,
      00~09시에 닿았으면 자정까지만 막는다. 이 근사는 지연을 과하게 적용하며 결과를 어느 쪽으로든 바꿀 수 있다 (보수적이지 않음).
      shortcut: 일봉으로는 닿은 시각을 모름, 분봉 백테스트가 생기면 정확히 재현."""
    if start >= len(c):
        raise ValueError("시뮬레이션할 캔들이 없습니다")
    slip, sl = slippage_pct / 100, stop_loss_pct / 100
    cash, qty, cost, fill_in, entry_ts, fees, stop = initial, 0.0, 0.0, 0.0, "", 0.0, 0.0
    trades: list[Trade] = []
    curve = []
    peak, day_halt, dd_halted_at, daily_hits = initial, False, None, 0

    def sell(price, ts, reason):
        nonlocal cash, qty, fees
        fill = price * (1 - slip)
        gross = qty * fill
        fee = gross * fee_rate
        cash += gross - fee
        fees += fee
        pnl = gross - fee - cost
        trades.append(Trade(entry_ts, ts, fill_in, fill, qty, pnl, pnl / cost * 100, reason))
        qty = 0.0

    def buy(price, i):
        nonlocal cash, qty, cost, fill_in, entry_ts, fees, stop
        budget = cash * position_pct / 100 * (size[i] if size else 1)
        if budget < MIN_ORDER_KRW:
            return False
        fill_in = price * (1 + slip)
        qty = budget / (fill_in * (1 + fee_rate))
        fee = qty * fill_in * fee_rate
        cash, cost, entry_ts, fees = cash - budget, budget, c[i].ts, fees + fee
        d = stop_dist[i] if stop_dist else None
        if d is not None and d < fill_in:  # ATR 손절 (실거래와 같이 -20%보다 멀지 않게), 아니면 고정 %
            stop = max(fill_in - d, fill_in * (1 - MAX_STOP_PCT / 100))
        else:
            stop = fill_in * (1 - sl) if sl else 0.0  # 0 = 손절 없음
        return True

    for i in range(start, len(c)):
        bar, stopped = c[i], False
        base = curve[-1]["equity"] if curve else cash  # 일일 한도 기준: 봉 시작(직전 종가) 자산
        deferred, day_halt = day_halt, False
        if qty and exit_[i] is not None and not deferred:
            sell(exit_[i], bar.ts, "전략 청산")
        hi = cash + qty * bar.high  # 손절 전 보유분 고가 평가 (손절된 봉의 고가도 고점에 반영)
        low = bar.low
        if qty and stop and bar.low <= stop:
            sell(min(bar.open, stop), bar.ts, "손절")
            stopped = True
        can_buy = not qty and not stopped and entry[i] is not None and dd_halted_at is None
        if can_buy and not deferred and buy(entry[i], i):
            # 진입한 봉 안의 손절 (봉 중간 진입이면 위 docstring의 경로 가정)
            low = bar.low if not intrabar or bar.high - bar.open < bar.open - bar.low else bar.close
            if stop and low <= stop:
                sell(stop, bar.ts, "손절")
        lo, hi = cash + qty * low, max(hi, cash + qty * bar.high)  # low = 진입 뒤 저가 (진입 봉 경로 가정)
        if drawdown_limit_pct and dd_halted_at is None and lo <= peak * (1 - drawdown_limit_pct / 100):
            dd_halted_at = bar.ts
        peak = max(peak, hi)
        if daily_loss_limit_pct and lo <= base * (1 - daily_loss_limit_pct / 100):
            day_halt, daily_hits = True, daily_hits + 1
        if deferred:  # 일일 한도로 미룬 전략 매매를 봉 종가에
            if qty and exit_[i] is not None:
                sell(bar.close, bar.ts, "전략 청산 (일일 한도로 지연)")
            elif can_buy and dd_halted_at is None:
                buy(bar.close, i)
        curve.append({"t": bar.ts, "equity": cash + qty * bar.close, "hold": initial * bar.close / c[start].open})
    if qty:
        sell(c[-1].close, c[-1].ts, "기간 종료")
        curve[-1]["equity"] = cash

    peak, mdd = initial, 0.0
    for pt in curve:
        peak = max(peak, pt["equity"])
        mdd = min(mdd, pt["equity"] / peak - 1)
    wins = sum(t.pnl > 0 for t in trades)
    return {
        "start": c[start].ts,
        "end": c[-1].ts,
        "initial": initial,
        "final_equity": cash,
        "total_return_pct": (cash / initial - 1) * 100,
        "buy_hold_return_pct": (c[-1].close / c[start].open - 1) * 100,
        "mdd_pct": mdd * 100,
        "win_rate_pct": wins / len(trades) * 100 if trades else None,
        "trade_count": len(trades),
        "fees_paid": fees,
        "drawdown_halted_at": dd_halted_at,  # 드로다운 가드가 걸린 봉 (None=안 걸림)
        "daily_limit_hits": daily_hits,
        "equity_curve": curve,
        "trades": [asdict(t) for t in trades],
    }


def run_period(c: list[Candle], strategy: str, params: dict[str, float], a: str, b: str,
               enhance_opts: dict | None = None, **kw) -> dict:
    """ts가 [a, b) 인 봉만 시뮬레이션. 그 앞 봉들은 지표 계산(워밍업)에만 쓴다.
    enhance_opts를 주면 enhance()의 개선 옵션(추세 필터·변동성 비중·ATR 손절)을 적용한다."""
    end = sum(x.ts < b for x in c)
    start = sum(x.ts < a for x in c)
    entry, exit_, intrabar = signals(strategy, c[:end], params)
    if enhance_opts:
        entry, kw["size"], kw["stop_dist"] = enhance(c[:end], entry, **enhance_opts)
    return run(c[:end], entry, exit_, start=start, intrabar=intrabar, **kw)
