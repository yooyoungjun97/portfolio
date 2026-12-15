import sqlite3
from contextlib import closing

import httpx
import pytest
from fastapi.testclient import TestClient

from coin_backend import db, main, upbit


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.delenv("UPBIT_ACCESS_KEY", raising=False)
    monkeypatch.delenv("UPBIT_SECRET_KEY", raising=False)
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    return TestClient(main.app, base_url="http://localhost")


def test_health_demo(client):
    assert client.get("/api/health").json() == {"status": "ok", "mode": "demo", "order_enabled": False}


def test_dashboard_demo_offline_uses_sample_prices(client, monkeypatch):
    def offline(_):
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(upbit, "get_prices", offline)
    d = client.get("/api/dashboard").json()
    assert d["mode"] == "demo" and d["price_source"] == "sample"
    assert [h["currency"] for h in d["holdings"]] == ["BTC", "ETH", "XRP"]
    assert d["total_asset"] == pytest.approx(d["krw"] + sum(h["eval_amount"] for h in d["holdings"]))
    assert d["total_pnl"] == pytest.approx(d["realized_pnl"] + d["unrealized_pnl"])
    # 데모: 오늘 실현 15,200 + 미실현 변화 −23,800
    assert d["today_pnl"] == pytest.approx(-8_600)


def test_dashboard_live_uses_balances_and_snapshot(client, monkeypatch):
    monkeypatch.setenv("UPBIT_ACCESS_KEY", "a")
    monkeypatch.setenv("UPBIT_SECRET_KEY", "s")
    monkeypatch.setattr(upbit, "get_balances", lambda: [
        {"currency": "KRW", "balance": "100000", "locked": "50000", "avg_buy_price": "0"},
        {"currency": "BTC", "balance": "0.01", "locked": "0", "avg_buy_price": "100000000"},
        {"currency": "DUST", "balance": "5", "locked": "0", "avg_buy_price": "0"},  # 원화 마켓 없음
    ])
    monkeypatch.setattr(upbit, "get_prices", lambda ms: {"KRW-BTC": 110_000_000})
    d = client.get("/api/dashboard").json()
    assert d["mode"] == "live"
    assert d["krw"] == 150_000  # locked 포함
    assert d["total_asset"] == pytest.approx(150_000 + 1_100_000)
    assert [h["currency"] for h in d["holdings"]] == ["BTC"]
    assert d["today_pnl"] == pytest.approx(0)  # 오늘 첫 조회가 기준 스냅샷
    assert d["total_pnl_rate"] is None  # 원금 미설정

    # 가격이 오르면 오늘 손익 = 미실현 변화분
    monkeypatch.setattr(upbit, "get_prices", lambda ms: {"KRW-BTC": 120_000_000})
    d2 = client.get("/api/dashboard").json()
    assert d2["today_pnl"] == pytest.approx(d2["unrealized_pnl"] - d["unrealized_pnl"])


def test_foreign_host_rejected(client):
    assert client.get("/api/health", headers={"host": "evil.example"}).status_code == 400


def test_migrates_old_snapshot_table(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.execute("CREATE TABLE daily_snapshots (date TEXT PRIMARY KEY, total_asset REAL NOT NULL, krw REAL NOT NULL,"
                " unrealized_pnl REAL NOT NULL, created_at TEXT NOT NULL)")
    old.execute("INSERT INTO daily_snapshots VALUES ('2026-12-01', 10, 5, 1, 'x')")
    old.commit()
    old.close()
    with closing(db.connect(path)) as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM daily_snapshots")]
    assert rows == [{"date": "2026-12-01", "is_paper": 0, "total_asset": 10, "krw": 5, "unrealized_pnl": 1,
                     "created_at": "x"}]


def test_snapshot_recorder_once_per_kst_day(client, monkeypatch):
    calls = []
    monkeypatch.setattr(upbit, "get_balances", lambda: calls.append(1) or [
        {"currency": "KRW", "balance": "100000", "locked": "0", "avg_buy_price": "0"},
        {"currency": "BTC", "balance": "0.01", "locked": "0", "avg_buy_price": "100000000"},
    ])
    monkeypatch.setattr(upbit, "get_prices", lambda ms: {"KRW-BTC": 110_000_000})
    assert not main.record_snapshot_if_missing()  # 키 없음(데모): 기록 안 함
    monkeypatch.setenv("UPBIT_ACCESS_KEY", "a")
    monkeypatch.setenv("UPBIT_SECRET_KEY", "s")
    assert main.record_snapshot_if_missing()
    assert not main.record_snapshot_if_missing()  # 오늘 것이 있으면 업비트 호출도 안 함
    assert len(calls) == 1
    snaps = client.get("/api/snapshots").json()
    assert len(snaps) == 1 and snaps[0]["total_asset"] == pytest.approx(100_000 + 1_100_000)
    # 대시보드는 같은 스냅샷을 오늘 기준으로 쓴다
    assert client.get("/api/dashboard").json()["today_base_at"] == snaps[0]["created_at"]
