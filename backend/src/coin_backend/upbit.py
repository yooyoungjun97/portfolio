"""업비트 REST 클라이언트. 조회 전용 — 주문·출금 API는 의도적으로 구현하지 않는다."""

import os
import uuid

import httpx
import jwt

BASE_URL = "https://api.upbit.com/v1"
_client = httpx.Client(base_url=BASE_URL, timeout=5.0)
_krw_markets: set[str] | None = None


def has_keys() -> bool:
    return bool(os.getenv("UPBIT_ACCESS_KEY") and os.getenv("UPBIT_SECRET_KEY"))


def _get(path: str, params: dict | None = None, headers: dict | None = None):
    r = _client.get(path, params=params, headers=headers)
    r.raise_for_status()
    return r.json()


def krw_markets() -> set[str]:
    """원화 마켓 목록 (예: {"KRW-BTC", ...}). 프로세스 동안 캐시."""
    global _krw_markets
    if _krw_markets is None:
        _krw_markets = {m["market"] for m in _get("/market/all") if m["market"].startswith("KRW-")}
    return _krw_markets


def get_prices(markets: list[str]) -> dict[str, float]:
    """현재가. 원화 마켓에 없는 종목은 결과에서 빠진다."""
    valid = [m for m in markets if m in krw_markets()]
    if not valid:
        return {}
    return {t["market"]: float(t["trade_price"]) for t in _get("/ticker", {"markets": ",".join(valid)})}


def get_candles(market: str, unit: str = "days", count: int = 30, to: str | None = None) -> list[dict]:
    """캔들 조회 (최신순, 최대 200개). unit: "days" | "weeks" | "months" | 분봉 숫자("1","3","5","15","30","60","240").
    to: 이 시각 이전 캔들만 (UTC ISO8601, 예 "2026-01-01T00:00:00Z")."""
    path = f"/candles/{unit}" if unit in ("days", "weeks", "months") else f"/candles/minutes/{unit}"
    params = {"market": market, "count": count} | ({"to": to} if to else {})
    return _get(path, params)


def get_balances() -> list[dict]:
    """잔고 조회. .env에 키가 있을 때만 호출 가능."""
    if not has_keys():
        raise RuntimeError("UPBIT_ACCESS_KEY / UPBIT_SECRET_KEY 가 설정되지 않았습니다")
    payload = {"access_key": os.environ["UPBIT_ACCESS_KEY"], "nonce": str(uuid.uuid4())}
    token = jwt.encode(payload, os.environ["UPBIT_SECRET_KEY"], algorithm="HS256")
    return _get("/accounts", headers={"Authorization": f"Bearer {token}"})
