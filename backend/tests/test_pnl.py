import pytest

from coin_backend.pnl import (
    Holding, rate, realized_pnl, today_pnl, total_asset, total_pnl, total_unrealized, unrealized_pnl,
)

BTC = Holding("BTC", quantity=0.1, avg_buy_price=100_000_000, current_price=110_000_000)
ETH = Holding("ETH", quantity=2, avg_buy_price=5_000_000, current_price=4_500_000)


def test_total_asset_is_krw_plus_holdings_value():
    # 1,000,000 + 0.1×110,000,000 + 2×4,500,000
    assert total_asset(1_000_000, [BTC, ETH]) == pytest.approx(21_000_000)
    assert total_asset(500, []) == 500


def test_unrealized_subtracts_expected_sell_fee():
    # 0.1×(110M−100M)=1,000,000 − 11,000,000×0.0005=5,500
    assert unrealized_pnl(BTC) == pytest.approx(994_500)
    # 2×(4.5M−5M)=−1,000,000 − 9,000,000×0.0005=4,500
    assert unrealized_pnl(ETH) == pytest.approx(-1_004_500)
    assert total_unrealized([BTC, ETH]) == pytest.approx(-10_000)
    assert total_unrealized([]) == 0


def test_unrealized_fee_rate_zero():
    assert unrealized_pnl(BTC, fee_rate=0) == pytest.approx(1_000_000)


def test_realized_subtracts_buy_and_sell_fees():
    # 매도 1,100,000 − 원가 1,000,000 − 수수료 (1,100,000+1,000,000)×0.0005=1,050
    assert realized_pnl(quantity=10, sell_price=110_000, avg_buy_price=100_000) == pytest.approx(98_950)
    # 같은 가격에 팔면 수수료만큼 손실
    assert realized_pnl(1, 100_000, 100_000) == pytest.approx(-100)


def test_today_pnl():
    # 오늘 실현 5,000 + (현재 미실현 −10,000 − 00시 미실현 20,000)
    assert today_pnl(5_000, -10_000, 20_000) == -25_000
    assert today_pnl(0, 300, 300) == 0


def test_total_pnl():
    assert total_pnl(150_000, -10_000) == 140_000


def test_rate():
    assert rate(50_000, 1_000_000) == pytest.approx(5.0)
    assert rate(-20_000, 1_000_000) == pytest.approx(-2.0)
    assert rate(100, 0) is None  # 원금 미설정
