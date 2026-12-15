# 코인자동매매

업비트 원화 마켓 자동매매 시스템 (개인용). 현재 **1단계(기반) + 2단계 일부(대시보드) + 3단계(백테스트)** — 조회·백테스트 전용이며 **주문 기능은 없다.**

4단계 페이퍼 트레이딩(가상 매매 엔진)은 구현했다가 운영자 결정으로 제거했다 (커밋 `b4d8163`, 되돌림 커밋 참고). 대시보드는 실제 업비트 계좌 조회와 자산 추이 그래프만 보여준다.

- `backend/` Python 3.14 + FastAPI (uv)
- `frontend/` React + TypeScript + Vite

## 실행

```bash
# 1) 백엔드 — http://127.0.0.1:8000
cd backend
cp .env.example .env        # 키를 넣지 않으면 데모 모드
uv run uvicorn coin_backend.main:app --reload

# 2) 프론트엔드 — http://localhost:5173 (/api 는 백엔드로 프록시)
cd frontend
npm install
npm run dev
```

## 모드

| 조건 | 동작 |
|---|---|
| `.env`에 `UPBIT_ACCESS_KEY`·`UPBIT_SECRET_KEY` 없음 | **데모 모드**: 샘플 보유분 + 업비트 공개 시세(실패 시 샘플 시세). 화면에 "데모 모드" 배지 |
| 키 있음 | 실계좌 잔고 조회 (`/v1/accounts`). DB `backend/data/coin.db` 생성 |

- 업비트 키는 **자산조회 권한만** 부여한다. 출금 권한 금지.
- API에 인증이 없으므로 백엔드를 `--host 0.0.0.0`으로 띄우지 않는다 (기본 127.0.0.1만 허용).
- 총 손익 수익률은 `settings` 테이블에 `principal_krw`(투입 원금)를 넣어야 표시된다:
  `sqlite3 backend/data/coin.db "INSERT INTO settings(key,value,changed_at) VALUES('principal_krw','1000000',datetime('now'))"`

## API

- `GET /api/health` — 상태, 모드, `order_enabled: false`
- `GET /api/dashboard` — 총자산, 오늘 손익, 총 손익(금액·%), 보유 목록
- `GET /api/snapshots` — 실계좌 날짜별 00시 총자산 (자산 추이 그래프)
- `GET /api/strategies` — 전략 목록과 파라미터 범위
- `POST /api/backtest` — 백테스트. 예:
  ```json
  {"strategy": "ma_cross", "market": "KRW-BTC", "unit": "day", "start": "2025-12-15", "end": "2026-12-14",
   "split_date": "2026-06-15", "params": {"short": 5, "long": 20}, "stop_loss_pct": 3, "slippage_pct": 0.05}
  ```
  `split_date`를 주면 학습 `[start, split)`·검증 `[split, end]` 구간을 따로 계산해 `train`·`test`로 돌려준다.

## 백테스트 (`backend/src/coin_backend/backtest.py`, `candles.py`)

- 캔들: 업비트 공개 API에서 받아 `candles` 테이블에 캐시. `unit`은 `day`(UTC 00시=KST 09시 시작) 또는 `hour`. 진행 중인 캔들은 쓰지 않는다.
- 전략: 변동성 돌파(`k`), 이동평균 교차(`short`, `long`), RSI 역추세(`period`, `oversold`, `overbought`). 공통: 손절 %, 슬리피지 %, 투입 비율 %.
- 체결: 지표 신호는 전 봉 종가로 판단해 다음 봉 시가 체결(미래 데이터 미사용). 변동성 돌파는 목표가 체결 후 다음 봉 시가 매도. 수수료 매수·매도 각 0.05%, 슬리피지는 불리한 방향.
- 손절: 매수 체결가 대비 손절%에 닿으면 그 가격(갭 하락이면 시가)에 매도. 봉 안 순서를 모르는 경우는 시가가 고가·저가 중 가까운 쪽을 먼저 지난다고 가정.
- 지표: 총 수익률, 단순 보유 수익률(비교용), MDD(봉 종가 기준), 승률, 거래 수, 수수료 합계, 자산 곡선.

## 테스트

```bash
cd backend && uv run pytest -q
cd frontend && npm run build && npm run lint
```

## 손익 정의 (제안서 4장, `backend/src/coin_backend/pnl.py`)

- 총 자산 = 원화(주문 대기 포함) + Σ(수량 × 현재가)
- 미실현 = Σ 수량 × (현재가 − 평단) − 예상 매도 수수료(0.05%)
- 실현 = 매도 금액 − 매수 원가 − 매수·매도 수수료
- 오늘 손익 = 오늘 실현 + (현재 미실현 − 00시 미실현)
- 총 손익 = 누적 실현 + 현재 미실현

## 알려진 한계

- 00시 스냅샷: 키가 있으면 서버가 1분마다 오늘(KST) 스냅샷이 있는지 보고 없으면 기록한다 → 자정 후 1분 안에 쌓인다. **서버가 꺼져 있던 날은 빠지고**, 자정에 꺼져 있었으면 그날 서버 시작(또는 첫 조회) 시점 값이 기준이 된다. 데모 모드는 기록하지 않는다.
- `daily_snapshots`에는 `is_paper` 열이 있다 (4단계에서 추가, 실계좌는 항상 0). 이전 형식 DB는 시작 시 자동 변환된다.
- 실현 손익은 이 시스템의 `trades` 기록(실거래분)만 집계한다. 업비트에서 직접 한 매매는 반영되지 않는다.
- 원화 마켓에 없는 코인(에어드랍 등)은 평가에서 제외된다.
- 입출금 구간 분할 수익률은 아직 없다.
- 백테스트에는 일일 손실 한도·익절이 없다. 거래 없는 캔들이 있는 구간은 조회할 때마다 다시 받는다.
