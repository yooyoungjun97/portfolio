import pytest

from coin_backend import upbit


@pytest.fixture(autouse=True)
def no_real_orders(monkeypatch):
    """어떤 테스트도 업비트에 POST(주문·주문 테스트)나 인증 요청(잔고·주문 조회)을 보내지 못하게 막는다."""
    def blocked(*a, **kw):
        raise AssertionError("테스트에서 업비트 POST 호출 금지")
    monkeypatch.setattr(upbit._client, "post", blocked)
    monkeypatch.setattr(upbit, "_auth", blocked)
