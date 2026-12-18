"""청산 통계 (승률·손익) - 서버에서 실행:
  /opt/bybit-bot/.venv/bin/python /opt/bybit-bot-src/stats.py --since 2026-12-17T15:38Z
--since 를 생략하면 오늘(UTC) 0시부터. 출력은 브라우저 SSH 에서도 깨지지 않게 영문."""
import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone

from dotenv import load_dotenv
from pybit.unified_trading import HTTP

APP = "/opt/bybit-bot"
for p in (os.path.join(APP, ".env"), ".env"):
    if os.path.exists(p):
        load_dotenv(p)
        break

ap = argparse.ArgumentParser()
ap.add_argument("--since", help="ISO time (UTC), e.g. 2026-12-17T15:38Z")
ap.add_argument("--days", type=float, default=0, help="or: last N days")
a = ap.parse_args()
if a.since:
    since = datetime.fromisoformat(a.since.replace("Z", "+00:00"))
    if since.tzinfo is None:
        since = since.replace(tzinfo=timezone.utc)
elif a.days:
    since = datetime.fromtimestamp(time.time() - a.days * 86400, timezone.utc)
else:
    since = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
start_ms = int(since.timestamp() * 1000)

session = HTTP(testnet=os.getenv("BYBIT_TESTNET", "false").lower() in ("1", "true", "yes"),
               api_key=os.getenv("BYBIT_API_KEY"), api_secret=os.getenv("BYBIT_API_SECRET"), recv_window=10000)
rows, cursor = [], ""
for _ in range(50):
    r = session.get_closed_pnl(category="linear", startTime=start_ms, limit=100, cursor=cursor)["result"]
    rows += r["list"]
    cursor = r.get("nextPageCursor") or ""
    if not cursor:
        break
rows = [c for c in rows if int(c.get("updatedTime") or c.get("createdTime") or 0) >= start_ms]

tags = []
for p in (os.path.join(APP, "momentum_state.json"), "momentum_state.json"):
    if os.path.exists(p):
        try:
            tags = json.load(open(p)).get("closed_tags", [])
        except Exception:
            pass
        break


def sid_of(c):
    t = int(c.get("updatedTime") or c.get("createdTime") or 0)
    best, bd = "?", 180_000
    for g in tags:
        if g["s"] == c["symbol"]:
            d = abs(g["t"] * 1000 - t)
            if d < bd:
                best, bd = g["sid"], d
    return best


def summarize(name, lst):
    n = len(lst)
    if not n:
        print(f"{name:<8} trades 0")
        return
    pnls = [float(c["closedPnl"]) for c in lst]
    wins = [x for x in pnls if x > 0]
    losses = [x for x in pnls if x <= 0]
    fee = sum(abs(float(c.get("openFee") or 0)) + abs(float(c.get("closeFee") or 0)) for c in lst)
    print(f"{name:<8} trades {n:>4}  win {len(wins):>4}  loss {len(losses):>4}  winrate {len(wins) / n * 100:5.1f}%  "
          f"pnl {sum(pnls):+9.3f}  avg_win {sum(wins) / len(wins) if wins else 0:+.3f}  avg_loss {sum(losses) / len(losses) if losses else 0:+.3f}  fee {fee:.3f}")


print(f"since {since.isoformat()}  ({(time.time() - since.timestamp()) / 3600:.1f}h ago)   closed trades: {len(rows)}")
summarize("ALL", rows)
by = {}
for c in rows:
    by.setdefault(sid_of(c), []).append(c)
for k in sorted(by):
    summarize("strat " + k, by[k])
worst = sorted(rows, key=lambda c: float(c["closedPnl"]))[:5]
if worst:
    print("worst 5:")
    for c in worst:
        t = datetime.fromtimestamp(int(c["updatedTime"]) / 1000, timezone.utc).strftime("%m-%d %H:%M")
        print(f"  {t} {c['symbol']:<14} {float(c['closedPnl']):+8.3f}  entry {c['avgEntryPrice']} exit {c['avgExitPrice']}")
