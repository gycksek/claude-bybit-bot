"""미실현 손실이 기준 이상인 포지션을 시장가로 전부 정리 - 서버에서 실행:
  sudo /opt/bybit-bot/.venv/bin/python /opt/bybit-bot-src/close_losers.py --pct 1        # -1% 이하 전부 청산
  sudo /opt/bybit-bot/.venv/bin/python /opt/bybit-bot-src/close_losers.py --pct 1 --dry  # 목록만 보고 안 팜
  sudo /opt/bybit-bot/.venv/bin/python /opt/bybit-bot-src/close_losers.py --all          # 보유 포지션 전부 청산
※ 봇의 신규 진입(NEW_ENTRIES)이 켜져 있으면 바로 다시 사므로, 먼저 params.env 에서 NEW_ENTRIES=false 로 끄고 실행
출력은 영문 (브라우저 SSH 호환)."""
import argparse
import os
import time

from dotenv import load_dotenv
from pybit.unified_trading import HTTP

for p in ("/opt/bybit-bot/.env", ".env"):
    if os.path.exists(p):
        load_dotenv(p)
        break
ap = argparse.ArgumentParser()
ap.add_argument("--pct", type=float, default=1.0, help="close positions at or below -PCT %% unrealised (default 1)")
ap.add_argument("--dry", action="store_true", help="list only, do not close")
ap.add_argument("--all", action="store_true", help="close every open position regardless of pnl")
a = ap.parse_args()

s = HTTP(testnet=os.getenv("BYBIT_TESTNET", "false").lower() in ("1", "true", "yes"),
         api_key=os.getenv("BYBIT_API_KEY"), api_secret=os.getenv("BYBIT_API_SECRET"), recv_window=10000)
rows, cursor = [], ""
for _ in range(20):
    r = s.get_positions(category="linear", settleCoin="USDT", limit=200, cursor=cursor)["result"]
    rows += [p for p in r["list"] if float(p.get("size") or 0) > 0]
    cursor = r.get("nextPageCursor") or ""
    if not cursor:
        break

targets = []
for p in rows:
    entry, size, upl = float(p["avgPrice"]), float(p["size"]), float(p.get("unrealisedPnl") or 0)
    pct = upl / (entry * size) * 100 if entry * size else 0
    if a.all or pct <= -a.pct:
        targets.append((pct, p))
targets.sort(key=lambda x: x[0])   # 수익률 같은 종목이 있으면 dict 비교로 에러나므로 키 지정
print(f"open positions: {len(rows)}   {'ALL' if a.all else f'at or below -{a.pct:g}%'}: {len(targets)}   total upl of those: {sum(float(p['unrealisedPnl']) for _, p in targets):+.3f} USDT")
for pct, p in targets:
    print(f"  {p['symbol']:<14} {p['side']:<4} size {p['size']:<12} entry {p['avgPrice']:<12} mark {p['markPrice']:<12} upl {float(p['unrealisedPnl']):+8.3f} ({pct:+.2f}%)")
if a.dry or not targets:
    print("dry run - nothing closed" if a.dry else "nothing to close")
    raise SystemExit

ok = fail = 0
for pct, p in targets:
    sym, side = p["symbol"], "Sell" if p["side"] == "Buy" else "Buy"
    try:
        s.cancel_all_orders(category="linear", symbol=sym)   # 걸려 있는 익절 지정가 취소 (reduceOnly 충돌 방지)
        s.place_order(category="linear", symbol=sym, side=side, orderType="Market", qty=p["size"], reduceOnly=True, positionIdx=0)
        ok += 1
        print(f"CLOSED {sym} {p['side']} {p['size']} ({pct:+.2f}%)")
    except Exception as e:
        fail += 1
        print(f"FAILED {sym}: {str(e)[:150]}")
    time.sleep(0.15)
print(f"done: closed {ok}, failed {fail}")
