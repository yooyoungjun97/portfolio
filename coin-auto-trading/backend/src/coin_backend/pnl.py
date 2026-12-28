"""손익 계산 (제안서 4장 정의). 순수 함수만 둔다 — 단위 테스트 대상."""

from dataclasses import dataclass

FEE_RATE = 0.0005  # 업비트 원화 마켓 일반 주문 수수료 0.05%


@dataclass
class Holding:
    currency: str  # 예: "BTC"
    quantity: float
    avg_buy_price: float
    current_price: float


def eval_amount(h: Holding) -> float:
    return h.quantity * h.current_price


def unrealized_pnl(h: Holding, fee_rate: float = FEE_RATE) -> float:
    """보유 수량 × (현재가 − 평균 매수가) − 예상 매도 수수료."""
    return h.quantity * (h.current_price - h.avg_buy_price) - eval_amount(h) * fee_rate


def total_asset(krw: float, holdings: list[Holding]) -> float:
    """원화 잔고(주문 대기 포함) + Σ(보유 수량 × 현재가)."""
    return krw + sum(eval_amount(h) for h in holdings)


def total_unrealized(holdings: list[Holding], fee_rate: float = FEE_RATE) -> float:
    return sum(unrealized_pnl(h, fee_rate) for h in holdings)


def realized_pnl(quantity: float, sell_price: float, avg_buy_price: float, fee_rate: float = FEE_RATE) -> float:
    """매도 금액 − 매수 원가 − 매수·매도 수수료 합계."""
    sell_amount = quantity * sell_price
    buy_cost = quantity * avg_buy_price
    return sell_amount - buy_cost - (sell_amount + buy_cost) * fee_rate


def today_pnl(today_realized: float, current_unrealized: float, midnight_unrealized: float) -> float:
    """오늘 실현 손익 + (현재 미실현 손익 − 오늘 00시 미실현 손익)."""
    return today_realized + (current_unrealized - midnight_unrealized)


def total_pnl(cumulative_realized: float, current_unrealized: float) -> float:
    """누적 실현 손익 + 현재 미실현 손익."""
    return cumulative_realized + current_unrealized


def rate(pnl: float, base: float) -> float | None:
    """수익률(%) = 손익 ÷ 기준 금액. 기준이 없으면 None.
    shortcut: 입금·출금 구간 분할은 아직 없음, 입출금 기록 도입 시 구간별 계산으로 교체."""
    return pnl / base * 100 if base > 0 else None
