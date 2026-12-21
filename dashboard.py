"""거래 현황 대시보드 (표준 라이브러리 + pybit만 사용).

    python dashboard.py            # .env 의 키로 바이비트 실데이터
    python dashboard.py --demo     # 가짜 데이터로 화면만 확인

브라우저: http://서버IP:8080  (아이디/비밀번호는 .env 의 DASH_USER / DASH_PASS)
"""
import base64
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from dotenv import load_dotenv

load_dotenv()
# 전략 설정은 저장소의 params.env 가 .env 보다 우선 (실행 폴더 → 저장소 클론 순서로 찾음)
for _p in (os.path.join(os.path.dirname(os.path.abspath(__file__)), "params.env"), "/opt/bybit-bot-src/params.env"):
    if os.getenv("PARAMS_FILE", "") == "none":   # 테스트용: params.env 무시
        break
    if os.path.exists(_p):
        load_dotenv(_p, override=True)
        break
DEMO = "--demo" in sys.argv
PORT = int(os.getenv("DASH_PORT", "8080"))
if "--port" in sys.argv:
    PORT = int(sys.argv[sys.argv.index("--port") + 1])
USER = os.getenv("DASH_USER", "admin")
PASS = os.getenv("DASH_PASS", "")
BOT_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_FILE = os.path.join(BOT_DIR, "bot.log")
CAT = "linear"

SETTINGS_KEYS = ["NEW_ENTRIES", "ORDER_USDT", "TOTAL_USDT", "MOVE_PCT", "WINDOW_MIN", "TP_NET_PCT", "SL_PCT",
                 "MAX_DAILY_LOSS_USDT", "TOP_N", "COOLDOWN_MIN", "MAX_HOLD_MIN", "DRY_RUN", "BYBIT_TESTNET",
                 "MIN_TURNOVER_USDT", "MAX_SIDE_EXPOSURE_PCT", "PORTFOLIO_STOP_PCT", "LOSS_COOLDOWN_MIN", "STATS_SINCE"]

session = None
if not DEMO:
    from pybit.unified_trading import HTTP
    session = HTTP(testnet=os.getenv("BYBIT_TESTNET", "true").lower() == "true",
                   api_key=os.getenv("BYBIT_API_KEY"), api_secret=os.getenv("BYBIT_API_SECRET"), recv_window=10000)


# ---------------- 데이터 수집 ----------------
def bot_status():
    try:
        out = subprocess.run(["systemctl", "is-active", "bybit-bot"], capture_output=True, text=True, timeout=5)
        return out.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def code_version():
    """서버에 배포된 코드 버전(깃 커밋 앞 7자리). 자동 업데이트가 동작하는지 한눈에 확인용."""
    try:
        out = subprocess.run(["git", "-C", "/opt/bybit-bot-src", "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True, timeout=5)
        return out.stdout.strip() or "-"
    except Exception:
        return "-"


def log_tail(n=25):
    try:
        with open(LOG_FILE, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 60_000))
            lines = f.read().decode("utf-8", "replace").splitlines()
        return lines[-n:]
    except Exception:
        return []


def settings():
    return {k: os.getenv(k, "") for k in SETTINGS_KEYS}


def bot_state():
    """봇이 남기는 momentum_state.json: 전략 목록, 포지션별 전략, 청산별 전략."""
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "momentum_state.json"), encoding="utf-8") as f:
            st = json.load(f)
        return dict(strats=st.get("strats", []), owner=st.get("owner", {}), opened_at=st.get("opened_at", {}), tags=st.get("closed_tags", []), halted_until=st.get("halted_until", 0))
    except Exception:
        return dict(strats=[], owner={}, tags=[], halted_until=0)


def tag_closed(closed, tags):
    """청산 기록에 전략 id 붙이기: 같은 종목, 시각 차이 3분 이내 중 가장 가까운 태그."""
    for c in closed:
        best, bd = "?", 600_000   # 10분 이내 가장 가까운 태그
        for t in tags:
            if t["s"] == c["symbol"]:
                d = abs(t["t"] * 1000 - c["t"])
                if d < bd:
                    best, bd = t["sid"], d
        c["sid"] = best
    return closed


def direction(entry, exit_, pnl):
    """청산 기록에서 포지션 방향 추정: 가격이 올랐는데 이익이면 롱."""
    if entry and exit_ and pnl:
        return "롱" if (exit_ > entry) == (pnl > 0) else "숏"
    return "-"


def fetch_live():
    errors = []
    bal = {}
    try:
        r = session.get_wallet_balance(accountType="UNIFIED")["result"]["list"][0]
        bal = dict(equity=float(r.get("totalEquity") or 0), wallet=float(r.get("totalWalletBalance") or 0),
                   upl=float(r.get("totalPerpUPL") or 0), avail=float(r.get("totalAvailableBalance") or 0))
    except Exception as e:
        errors.append(f"잔고 조회 실패: {e}")

    positions = []
    try:
        rows, cursor = [], ""
        for _ in range(20):
            r = session.get_positions(category=CAT, settleCoin="USDT", limit=200, cursor=cursor)["result"]
            rows += r["list"]
            cursor = r.get("nextPageCursor") or ""
            if not cursor:
                break
        for p in rows:
            if float(p["size"]) <= 0:
                continue
            entry, mark = float(p["avgPrice"]), float(p.get("markPrice") or 0)
            upl = float(p.get("unrealisedPnl") or 0)
            notional = entry * float(p["size"])
            positions.append(dict(
                symbol=p["symbol"], side="롱" if p["side"] == "Buy" else "숏", size=p["size"], entry=entry, mark=mark,
                upl=upl, upl_pct=(upl / notional * 100) if notional else 0, tp=p.get("takeProfit") or "",
                sl=p.get("stopLoss") or "", opened=int(p.get("updatedTime") or p.get("createdTime") or 0)))   # createdTime 은 종목 최초 거래 시각이라 재진입 때 틀림
    except Exception as e:
        errors.append(f"포지션 조회 실패: {e}")
    try:  # 익절은 지정가 reduce-only 주문으로 걸려 있으므로 미체결 주문에서 익절가를 가져온다
        tp_by, cursor = {}, ""
        for _ in range(20):
            r = session.get_open_orders(category=CAT, settleCoin="USDT", limit=50, cursor=cursor)["result"]
            for o in r["list"]:
                if o.get("reduceOnly") and o.get("orderType") == "Limit":
                    tp_by[o["symbol"]] = o["price"]
            cursor = r.get("nextPageCursor") or ""
            if not cursor:
                break
        for p in positions:
            if not p["tp"]:
                p["tp"] = tp_by.get(p["symbol"], "")
    except Exception as e:
        errors.append(f"익절 주문 조회 실패: {e}")

    closed = []
    try:
        start = int((time.time() - 7 * 86400) * 1000)
        cursor = ""
        for _ in range(5):
            r = session.get_closed_pnl(category=CAT, startTime=start, limit=100, cursor=cursor)["result"]
            for c in r["list"]:
                entry, exit_, pnl = float(c["avgEntryPrice"]), float(c["avgExitPrice"]), float(c["closedPnl"])
                notional = entry * float(c["qty"] or 0)
                fee = abs(float(c.get("openFee") or 0)) + abs(float(c.get("closeFee") or 0))
                closed.append(dict(symbol=c["symbol"], side=direction(entry, exit_, pnl), qty=c["qty"], entry=entry,
                                   exit=exit_, pnl=pnl, fee=fee, pct=(pnl / notional * 100) if notional else 0,
                                   t=int(c.get("updatedTime") or c.get("createdTime"))))
            cursor = r.get("nextPageCursor") or ""
            if not cursor:
                break
    except Exception as e:
        errors.append(f"거래기록 조회 실패: {e}")
    closed.sort(key=lambda c: c["t"])
    since = stats_since_ms()
    if since:
        closed = [c for c in closed if c["t"] >= since]   # STATS_SINCE 이후만 집계 (승률 초기화)
    return bal, positions, closed, errors


def _iso_ms(v):
    v = (v or "").strip()
    if not v:
        return 0
    try:
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except ValueError:
        return 0


def stats_since_ms():
    """params.env 의 STATS_SINCE (예: 2026-12-18T11:05Z) 이후 청산만 집계. 없으면 0."""
    return _iso_ms(os.getenv("STATS_SINCE", ""))


def strat_since_ms():
    """전략별 집계 시작: STRAT_<ID>_STATS_SINCE. {sid: ms}"""
    out = {}
    for k, v in os.environ.items():
        if k.startswith("STRAT_") and k.endswith("_STATS_SINCE") and _iso_ms(v):
            out[k[len("STRAT_"):-len("_STATS_SINCE")]] = _iso_ms(v)
    return out


def fetch_demo():
    import random
    random.seed(7)
    now = int(time.time() * 1000)
    closed, t, syms = [], now - 6 * 86400_000, ["DOGEUSDT", "PEPEUSDT", "SOLUSDT", "WIFUSDT", "ARBUSDT", "SUIUSDT"]
    while t < now - 600_000:
        win = random.random() < 0.7
        pnl = round(random.uniform(0.05, 0.09), 3) if win else round(-random.uniform(0.18, 0.25), 3)
        entry = random.uniform(0.5, 150)
        closed.append(dict(symbol=random.choice(syms), side=random.choice(["롱", "숏"]), qty="12.3", entry=entry, sid=random.choice("ABCD"),
                           exit=entry * (1.0041 if win else 0.99), pnl=pnl, fee=0.015 if win else 0.022, pct=pnl / 20 * 100, t=t))
        t += random.randint(20, 200) * 60_000
    positions = [dict(symbol="SOLUSDT", sid="A", side="롱", size="0.14", entry=142.10, mark=142.45, upl=0.049, upl_pct=0.25,
                      tp="142.683", sl="140.679", opened=now - 14 * 60_000),
                 dict(symbol="PEPEUSDT", sid="D", side="숏", size="1800000", entry=0.00001112, mark=0.00001119, upl=-0.126,
                      upl_pct=-0.63, tp="0.00001107", sl="0.00001123", opened=now - 3 * 60_000),
                 dict(symbol="NVDAUSDT", sid="X", side="롱", size="0.11", entry=182.40, mark=182.95, upl=0.061, upl_pct=0.30,
                      tp="183.45", sl="180.58", opened=now - 41 * 60_000)]
    bal = dict(equity=101.84, wallet=101.92, upl=-0.077, avail=61.5)
    return bal, positions, closed, []


_cache = {"t": 0, "data": None}
_lock = threading.Lock()
_themes = {"t": 0, "data": [], "err": ""}
# 주식 테마 = 미국 섹터·테마 ETF (야후 파이낸스, 15분 캐시). 등락은 최근 거래일 종가 대비.
THEME_ETFS = [("SMH", "반도체"), ("BOTZ", "AI·로봇"), ("SKYY", "클라우드"), ("HACK", "사이버보안"), ("XLK", "기술"),
              ("XLC", "통신·미디어"), ("ARKK", "혁신성장"), ("XBI", "바이오"), ("XLV", "헬스케어"), ("XLF", "금융"),
              ("IBIT", "비트코인 ETF"), ("ITA", "방산"), ("XLE", "에너지"), ("URA", "우라늄"), ("TAN", "태양광"),
              ("LIT", "배터리·리튬"), ("GLD", "금"), ("SLV", "은"), ("XLY", "소비재"), ("XLP", "필수소비재"),
              ("XLI", "산업재"), ("XLU", "유틸리티"), ("XLRE", "부동산"), ("XLB", "소재"), ("JETS", "항공"),
              ("KWEB", "중국 테크"), ("EWY", "한국"), ("IWM", "소형주"), ("QQQ", "나스닥100"), ("SPY", "S&P500")]


def _yahoo_change(ticker):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?range=5d&interval=1d"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        m = json.loads(r.read().decode())["chart"]["result"][0]["meta"]
    px, prev = float(m.get("regularMarketPrice") or 0), float(m.get("chartPreviousClose") or m.get("previousClose") or 0)
    return px, (px / prev - 1) * 100 if px and prev else None


def themes():
    if time.time() - _themes["t"] < 900:
        return _themes["data"], _themes["err"]
    from concurrent.futures import ThreadPoolExecutor
    out, fails = [], 0
    with ThreadPoolExecutor(max_workers=8) as ex:
        for (tk, name), res in zip(THEME_ETFS, ex.map(lambda t: _safe(_yahoo_change, t[0]), THEME_ETFS)):
            if res and res[1] is not None:
                out.append(dict(ticker=tk, name=name, px=res[0], chg=res[1]))
            else:
                fails += 1
    out.sort(key=lambda x: -x["chg"])
    if out:
        _themes.update(t=time.time(), data=out, err="" if fails < len(THEME_ETFS) // 2 else f"주식 테마 일부 조회 실패 ({fails}개)")
    else:
        _themes.update(t=time.time() - 840, err="주식 테마 조회 실패 (야후 파이낸스)")
    return _themes["data"], _themes["err"]


def _safe(fn, *a):
    try:
        return fn(*a)
    except Exception:
        return None


ALWAYS = {x.strip().upper() + "USDT" for x in os.getenv("ALWAYS_SYMBOLS", "").split(",") if x.strip()}
STOCK_NAMES = {"TSLA": "테슬라", "NVDA": "엔비디아", "AAPL": "애플", "MSFT": "마이크로소프트", "AMZN": "아마존", "GOOGL": "구글(알파벳)",
               "META": "메타", "MSTR": "마이크로스트래티지", "COIN": "코인베이스", "HOOD": "로빈후드", "CRCL": "서클", "PLTR": "팔란티어",
               "NFLX": "넷플릭스", "INTC": "인텔", "ORCL": "오라클", "AVGO": "브로드컴", "MU": "마이크론", "SNDK": "샌디스크",
               "SKHYNIX": "SK하이닉스", "AMD": "AMD", "GME": "게임스탑", "SPY": "S&P500 ETF", "QQQ": "나스닥100 ETF",
               "SOXL": "반도체 3배 ETF", "SOXS": "반도체 인버스 3배 ETF", "TQQQ": "나스닥 3배 ETF", "KORU": "한국 3배 ETF",
               "XAU": "금", "XAG": "은", "CL": "원유(WTI)"}
STOCK_MIN_CHG = 3.0   # 이 이상 오른 종목만 표시
_names = {"t": 0, "data": {}}
COIN_ALIASES = dict(x.strip().upper().split(":", 1) for x in os.getenv("SYMBOL_ALIASES", "").split(",") if ":" in x)


def coin_names():
    """코인 티커 → 이름 (CoinGecko 시총 상위 750개, 1시간 캐시)."""
    if time.time() - _names["t"] < 3600:
        return _names["data"]
    out = {}
    try:
        for page in (1, 2, 3):
            url = ("https://api.coingecko.com/api/v3/coins/markets?vs_currency=usd&order=market_cap_desc"
                   f"&per_page=250&page={page}&sparkline=false")
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=15) as r:
                rows = json.loads(r.read().decode())
            for c in rows:
                sym = str(c.get("symbol") or "").upper()
                if sym and sym not in out:          # 시총 큰 쪽 우선
                    out[sym] = str(c.get("name") or sym)
            if len(rows) < 250:
                break
            time.sleep(1.2)
        _names.update(t=time.time(), data=out)
    except Exception:
        _names["t"] = time.time() - 3000           # 10분 뒤 재시도
    return _names["data"] or out


_types = {"t": 0, "data": {}}
KIND_KO = {"": "코인", "stock": "주식", "etf": "ETF", "commodity": "상품", "forex": "환율",
           "innovation": "코인(혁신존)"}   # 혁신존 = 바이비트가 신규 상장·소형·고변동으로 분류한 코인


def symbol_kinds():
    """심볼 → 종류 (거래소 symbolType: 코인은 빈 값, stock/etf/commodity/forex). 1시간 캐시."""
    if time.time() - _types["t"] < 3600:
        return _types["data"]
    out, cursor = {}, ""
    try:
        for _ in range(20):
            r = session.get_instruments_info(category=CAT, limit=1000, cursor=cursor)["result"]
            for i in r["list"]:
                out[i["symbol"]] = (i.get("symbolType") or "").strip().lower()
            cursor = r.get("nextPageCursor") or ""
            if not cursor:
                break
        _types.update(t=time.time(), data=out)
    except Exception:
        _types["t"] = time.time() - 3000   # 10분 뒤 재시도
    return _types["data"] or out


def kind_text(symbol, kinds):
    if DEMO:
        return "주식" if symbol[:-4] in STOCK_NAMES else "코인"
    if symbol not in kinds:
        return "주식" if symbol[:-4] in STOCK_NAMES else "코인"
    k = kinds[symbol]
    return KIND_KO.get(k, "코인" if k not in ("stock", "etf", "commodity", "forex") else k)   # 모르는 분류값은 코인으로


def display_name(symbol, names):
    """심볼 → 표시 이름. 주식·상품은 한국어, 코인은 CoinGecko 이름, 모르면 티커."""
    import re
    base = symbol[:-4] if symbol.endswith("USDT") else symbol
    if base in STOCK_NAMES:
        return STOCK_NAMES[base]
    base = COIN_ALIASES.get(base, base)
    for cand in (base, re.sub(r"^\d+", "", base), re.sub(r"\d+$", "", base)):
        if cand in names:
            return names[cand]
    return base


def stock_perps():
    """바이비트 주식·ETF·상품 선물의 24시간 등락 (봇이 실제로 거래하는 종목)."""
    out = []
    try:
        for t in session.get_tickers(category=CAT)["result"]["list"]:
            if t["symbol"] in ALWAYS:
                chg = float(t.get("price24hPcnt") or 0) * 100
                if chg >= STOCK_MIN_CHG:
                    tk = t["symbol"][:-4]
                    out.append(dict(symbol=tk, name=STOCK_NAMES.get(tk, tk), px=float(t["lastPrice"]), chg=chg,
                                    vol=float(t.get("turnover24h") or 0)))
    except Exception:
        pass
    out.sort(key=lambda x: -x["chg"])
    return out
    try:
        req = urllib.request.Request("https://api.coingecko.com/api/v3/coins/categories?order=market_cap_desc",
                                     headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=15) as r:
            rows = json.loads(r.read().decode())
        out = []
        for c in rows:
            chg, cap = c.get("market_cap_change_24h"), float(c.get("market_cap") or 0)
            if chg is None or cap < 5e8:          # 시총 5억 달러 미만 카테고리는 잡음이라 제외
                continue
            ids = c.get("top_3_coins_id") or [u.rsplit("/", 1)[-1].split(".")[0] for u in (c.get("top_3_coins") or [])]
            out.append(dict(name=c.get("name", ""), chg=float(chg), cap=cap, vol=float(c.get("volume_24h") or 0),
                            coins=[i.replace("-", " ").title() for i in ids][:3]))
        out.sort(key=lambda x: -x["chg"])
        _themes.update(t=time.time(), data=out, err="")
    except Exception as e:
        _themes.update(t=time.time() - 540, err=f"테마 조회 실패: {str(e)[:80]}")   # 1분 뒤 재시도
    return _themes["data"], _themes["err"]


def state():
    with _lock:
        if time.time() - _cache["t"] < 5 and _cache["data"]:
            return _cache["data"]
        bal, positions, closed, errors = fetch_demo() if DEMO else fetch_live()
        now = datetime.now(timezone.utc)
        day0 = int(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)
        bs = bot_state()
        names = {} if DEMO else coin_names()
        kinds = {} if DEMO else symbol_kinds()
        for p in positions:
            p["name"] = display_name(p["symbol"], names)
            p["kind"] = kind_text(p["symbol"], kinds)
        for c in closed:
            c["name"] = display_name(c["symbol"], names)
            c["kind"] = kind_text(c["symbol"], kinds)
        if DEMO:
            th, th_err = [dict(ticker=t, name=n, px=100.0, chg=c) for t, n, c in [
                ("SMH", "반도체", 3.1), ("BOTZ", "AI·로봇", 2.4), ("URA", "우라늄", 1.9), ("XLK", "기술", 1.2), ("ITA", "방산", 0.8),
                ("QQQ", "나스닥100", 0.7), ("SPY", "S&P500", 0.3), ("GLD", "금", -0.2), ("XBI", "바이오", -0.9), ("XLE", "에너지", -1.4),
                ("TAN", "태양광", -2.2), ("KWEB", "중국 테크", -2.8)]], ""
            sp = [dict(symbol=k, name=STOCK_NAMES.get(k, k), px=p, chg=c, vol=1e8) for k, p, c in
                  [("SOXL", 48.7, 9.3), ("NVDA", 184.2, 4.1), ("MU", 251.0, 3.6)]]
        else:
            th, th_err = themes()
            if th_err:
                errors.append(th_err)
            sp = stock_perps()
        if DEMO:
            bs["strats"] = [dict(id="A", name="5분 추세", window=300, move=2.0, mode="trend", max_pos=3),
                            dict(id="B", name="1분 역추세", window=60, move=1.5, mode="revert", max_pos=3),
                            dict(id="C", name="24시간 역추세", window=86400, move=10.0, mode="revert", max_pos=3),
                            dict(id="D", name="30초 추세", window=30, move=0.5, mode="trend", max_pos=3)]
        else:
            tag_closed(closed, bs["tags"])
            ss = strat_since_ms()   # 바뀐 전략만 승률 초기화: 그 전략의 이전 청산은 집계에서 제외
            if ss:
                closed = [c for c in closed if c["t"] >= ss.get(c.get("sid", "?"), 0)]
            for p in positions:
                p["sid"] = bs["owner"].get(p["symbol"], "?")
                if bs.get("opened_at", {}).get(p["symbol"]):
                    p["opened"] = int(bs["opened_at"][p["symbol"]] * 1000)   # 봇이 기록한 실제 진입 시각
        today = [c for c in closed if c["t"] >= day0]
        wins = sum(1 for c in today if c["pnl"] > 0)
        by = {}
        for c in closed:
            k = c.get("sid", "?")
            d = by.setdefault(k, dict(n=0, wins=0, pnl=0.0, today=0.0, today_n=0))
            d["n"] += 1; d["wins"] += c["pnl"] > 0; d["pnl"] += c["pnl"]
            if c["t"] >= day0:
                d["today"] += c["pnl"]; d["today_n"] += 1
        data = dict(
            themes=th, stock_perps=sp, strats=bs["strats"], by_strat=by, halted_until=bs.get("halted_until", 0), held_by={k: sum(1 for p in positions if p.get("sid") == k) for k in set(by) | {t["id"] for t in bs["strats"]}},
            now=int(time.time() * 1000), page_rev=PAGE_REV, bot="running" if DEMO else bot_status(), settings=settings(), strat_since={k: v for k, v in strat_since_ms().items()}, errors=errors,
            balance=bal, positions=positions, closed=closed[-30:][::-1],
            today_pnl=sum(c["pnl"] for c in today), week_pnl=sum(c["pnl"] for c in closed),
            today_fee=sum(c.get("fee", 0) for c in today), week_fee=sum(c.get("fee", 0) for c in closed),
            today_n=len(today), today_wins=wins,
            curve=[dict(t=c["t"], v=round(s, 4)) for c, s in zip(closed, _cumsum(c["pnl"] for c in closed))],
            log=log_tail(), version=code_version(),
        )
        _cache.update(t=time.time(), data=data)
        return data


def _cumsum(it):
    s = 0.0
    for x in it:
        s += x
        yield s


PAGE_REV = str(int(time.time()))   # 대시보드 프로세스가 재시작될 때마다 바뀜 → 열려 있는 페이지가 스스로 새로고침

# ---------------- HTML ----------------
HTML = r"""<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>TRADEBOT 대시보드</title>
<style>
:root{color-scheme:dark;--page:#0b0b0b;--surface:#191919;--ink:#efefef;--ink2:#9c9c9c;--grid:#303030;--axis:#474747;
--border:rgba(255,255,255,.10);--blue:#338ced;--up:#53c556;--down:#eb6263;--good:#0aac23;--crit:#dc3c3d;--warn:#fbb315}
*{box-sizing:border-box}body{margin:0;background:var(--page);color:var(--ink);font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
.wrap{max-width:1180px;margin:0 auto;padding:20px 16px 40px}
header{display:flex;flex-wrap:wrap;align-items:center;gap:10px 16px;margin-bottom:16px}
h1{font-size:18px;margin:0;font-weight:600}
.chip{display:inline-flex;align-items:center;gap:6px;padding:4px 10px;border:1px solid var(--border);border-radius:999px;font-size:12px;color:var(--ink2)}
.chip b{color:var(--ink);font-weight:500}
.dot{width:8px;height:8px;border-radius:50%;display:inline-block}
.status-run .dot{background:var(--good)}.status-stop .dot{background:var(--crit)}.status-unk .dot{background:var(--warn)}
.muted{color:var(--ink2);font-size:12px;margin-left:auto}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:10px;margin-bottom:14px}
.tile{background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:12px 14px}
.tile .l{font-size:12px;color:var(--ink2)}.tile .v{font-size:22px;font-weight:600;margin-top:4px}
.tile .d{font-size:12px;color:var(--ink2);margin-top:2px}
.up{color:var(--up)}.down{color:var(--down)}
.card{background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:14px;margin-bottom:14px}
.card h2{font-size:13px;font-weight:600;color:var(--ink2);margin:0 0 10px;text-transform:none}
table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}
th{font-size:12px;color:var(--ink2);font-weight:500;text-align:left;padding:6px 8px;border-bottom:1px solid var(--grid);white-space:nowrap}
td{padding:7px 8px;border-bottom:1px solid var(--grid);white-space:nowrap}
tr:last-child td{border-bottom:0}td.r,th.r{text-align:right}
.themes3{display:grid;grid-template-columns:1fr 1fr 1fr;gap:18px}@media(max-width:860px){.themes3{grid-template-columns:1fr}}
.sub{font-size:12px;color:var(--ink2);margin:2px 0 4px}
.sid{display:inline-block;min-width:20px;text-align:center;padding:1px 6px;border-radius:6px;background:rgba(51,140,237,.18);color:#8fc1f5;font-weight:600;font-size:12px}
.side{display:inline-block;padding:1px 7px;border-radius:4px;font-size:12px;border:1px solid var(--border)}
.kind{display:inline-block;padding:1px 7px;border-radius:4px;font-size:12px;border:1px solid var(--border);color:var(--muted)}
.k-stock{color:#8fb8ff;border-color:#2f4a73}.k-coin{color:#e0b85a;border-color:#5a4a22}
.empty{color:var(--ink2);padding:14px 8px;font-size:13px}
.err{color:var(--down);font-size:12px;margin:6px 0}
#chart{width:100%;height:200px;display:block}
.tip{position:absolute;pointer-events:none;background:#242424;border:1px solid var(--border);border-radius:6px;padding:6px 8px;font-size:12px;display:none;white-space:nowrap}
pre{margin:0;font:12px/1.5 ui-monospace,Menlo,Consolas,monospace;color:var(--ink2);white-space:pre-wrap;word-break:break-all;max-height:320px;overflow:auto}
pre .e{color:var(--down)}pre .t{color:var(--ink)}
.two{display:grid;grid-template-columns:3fr 2fr;gap:14px}@media(max-width:860px){.two{grid-template-columns:1fr}}
.scroll{overflow-x:auto}
</style></head><body><div class="wrap">
<header><h1>TRADEBOT 대시보드</h1><span id="status" class="chip status-unk"><span class="dot"></span><b>확인 중</b></span>
<span id="cfg" class="chip"></span><span id="upd" class="muted"></span></header>
<div id="errors"></div>
<div class="tiles" id="tiles"></div>
<div class="card"><h2>최근 7일 누적 실현손익 (USDT)</h2><div style="position:relative"><svg id="chart"></svg><div id="tip" class="tip"></div></div></div>
<div class="card"><h2>오늘의 주식 테마 <span class="muted" style="font-weight:400;font-size:12px">· 미국 섹터·테마 ETF 최근 거래일 등락 (야후 파이낸스) · 오른쪽은 바이비트 주식·상품 선물 중 24시간 3% 이상 오른 것</span></h2><div class="scroll" id="themes"></div></div>
<div class="card"><h2>전략별 현황</h2><div class="scroll" id="strats"></div></div>
<div class="card"><h2>보유 포지션</h2><div class="scroll" id="pos"></div></div>
<div class="two">
<div class="card"><h2>최근 청산 내역</h2><div class="scroll" id="closed"></div></div>
<div class="card"><h2>봇 로그</h2><pre id="log"></pre></div>
</div>
</div>
<script>const PAGE_REV="__PAGE_REV__";</script>
<script>
const $=s=>document.querySelector(s);
const fmt=(v,d=2)=>(v>=0?'+':'')+v.toFixed(d);
const money=v=>v.toLocaleString('ko-KR',{minimumFractionDigits:2,maximumFractionDigits:2});
const px=v=>{v=+v;if(!v)return '-';return v>=100?v.toFixed(2):v>=1?v.toFixed(4):v.toPrecision(5)};
const tm=t=>new Date(t).toLocaleString('ko-KR',{month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit',hour12:false});
const dur=ms=>{const m=Math.floor(ms/60000);return m<60?m+'분':Math.floor(m/60)+'시간 '+(m%60)+'분'};
const cls=v=>v>0?'up':v<0?'down':'';
function tile(l,v,d,c){return `<div class="tile"><div class="l">${l}</div><div class="v ${c||''}">${v}</div>${d?`<div class="d">${d}</div>`:''}</div>`}
const nm=o=>{const t=o.symbol.replace(/USDT$/,'');return `<b>${o.name||t}</b>`+(o.name&&o.name!==t?` <span class=muted>${t}</span>`:'')};
const kd=o=>o.kind?`<span class="kind ${o.kind.startsWith('코인')?'k-coin':'k-stock'}">${o.kind}</span>`:'';
function render(s){
  const st=$('#status');st.className='chip '+(s.bot==='active'||s.bot==='running'?'status-run':s.bot==='unknown'?'status-unk':'status-stop');
  st.innerHTML=`<span class="dot"></span><b>${s.bot==='active'||s.bot==='running'?'봇 가동 중':s.bot==='unknown'?'상태 불명':'봇 중지됨'}</b>`;
  const c=s.settings;$('#cfg').innerHTML=`전략 <b>${(s.strats||[]).length||1}개</b> · 종목당 <b>${c.ORDER_USDT}</b> USDT · 전략별 한도 <b>${+c.TOTAL_USDT>0?c.TOTAL_USDT+' USDT':'없음'}</b> · 익절 <b>${c.TP_NET_PCT}%</b> · 손절 <b>${c.SL_PCT}%</b>${c.DRY_RUN==='true'?' · <b>모의</b>':''}${String(c.NEW_ENTRIES||'true').toLowerCase()==='false'?' · <b style="color:var(--red,#c0392b)">신규 진입 중단 (보유분만 관리)</b>':''}${+c.MAX_SIDE_EXPOSURE_PCT>0?` · 방향별 노출 <b>${c.MAX_SIDE_EXPOSURE_PCT}%</b>`:''}${+c.PORTFOLIO_STOP_PCT>0?` · 포트폴리오 손절 <b>-${c.PORTFOLIO_STOP_PCT}%</b>`:''}${+c.MIN_TURNOVER_USDT>0?` · 거래대금 <b>${Math.round(+c.MIN_TURNOVER_USDT/1e6)}M+</b>`:''}${s.halted_until*1000>s.now?' · <b style="color:var(--red,#c0392b)">포트폴리오 손절 발동 · UTC 자정까지 진입 중단</b>':''}${c.STATS_SINCE?` · 집계 시작 <b>${fmtT(new Date(c.STATS_SINCE.replace('Z','+00:00')))}</b>`:''}${Object.keys(s.strat_since||{}).length?' · 집계 초기화: '+Object.entries(s.strat_since).map(([k,v])=>`<b>${k}</b> ${fmtT(new Date(v))}`).join(', '):''}`;
  function fmtT(d){return d.toLocaleString('ko-KR',{month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit',hour12:false})}
  $('#upd').textContent='갱신 '+new Date(s.now).toLocaleTimeString('ko-KR',{hour12:false})+' · 버전 '+(s.version||'-');
  $('#errors').innerHTML=s.errors.map(e=>`<div class="err">⚠ ${e}</div>`).join('');
  const b=s.balance,maxPos=(s.strats&&s.strats.length)?(s.strats.every(t=>t.max_pos)?s.strats.reduce((a,t)=>a+t.max_pos,0):0):(+c.TOTAL_USDT>0?Math.floor(+c.TOTAL_USDT/ +c.ORDER_USDT):0);
  const wr=s.today_n?Math.round(s.today_wins/s.today_n*100)+'%':'-';
  s.positions.sort((a,b)=>(b.upl_pct||0)-(a.upl_pct||0));   // 수익률 높은 순
  const avgPct=s.positions.length?s.positions.reduce((a,p)=>a+(p.upl_pct||0),0)/s.positions.length:0;
  $('#tiles').innerHTML=
    tile('계좌 자산',b.equity!=null?money(b.equity)+' <span style="font-size:13px;color:var(--ink2)">USDT</span>':'-',b.avail!=null?'주문 가능 '+money(b.avail):'')+
    tile('오늘 실현손익',fmt(s.today_pnl),'UTC 기준 · '+s.today_n+'건',cls(s.today_pnl))+
    tile('7일 실현손익',fmt(s.week_pnl),'',cls(s.week_pnl))+
    tile('미실현 손익',b.upl!=null?fmt(b.upl):'-',s.positions.length?`보유 ${s.positions.length}개 · 평균 <b class="${cls(avgPct)}">${fmt(avgPct,2)}%</b>`:'보유 중 포지션 합계',cls(b.upl||0))+
    tile('보유 포지션',`${s.positions.length}${maxPos?` <span style="font-size:13px;color:var(--ink2)">/ ${maxPos}</span>`:''}`,maxPos?'':'개수 제한 없음')+
    tile('오늘 승률',wr,s.today_n?`${s.today_wins}승 ${s.today_n-s.today_wins}패`:'거래 없음')+
    tile('오늘 수수료',s.today_fee!=null?'-'+fmt(s.today_fee,3).replace(/^[+-]/,''):'-','7일 '+fmt(s.week_fee||0,2).replace(/^[+-]/,'')+' USDT','down');
  $('#pos').innerHTML=s.positions.length?`<table><tr><th>전략</th><th>종목</th><th>종류</th><th>방향</th><th class=r>수량</th><th class=r>진입가</th><th class=r>현재가</th><th class=r>미실현 ▼</th><th class=r>익절가</th><th class=r>손절가</th><th class=r>보유</th></tr>`+
    s.positions.map(p=>`<tr><td><span class="sid">${p.sid||'?'}</span></td><td>${nm(p)}</td><td>${kd(p)}</td><td><span class="side">${p.side}</span></td><td class=r>${p.size}</td><td class=r>${px(p.entry)}</td><td class=r>${px(p.mark)}</td><td class="r ${cls(p.upl)}">${fmt(p.upl,3)} (${fmt(p.upl_pct)}%)</td><td class=r>${px(p.tp)}</td><td class=r>${px(p.sl)}</td><td class=r>${p.opened?dur(s.now-p.opened):'-'}</td></tr>`).join('')+'</table>'
    :'<div class="empty">보유 포지션 없음 — 신호 대기 중</div>';
  $('#closed').innerHTML=s.closed.length?`<table><tr><th>시각</th><th>전략</th><th>종목</th><th>종류</th><th>방향</th><th class=r>진입</th><th class=r>청산</th><th class=r>손익</th><th class=r>손익률</th><th class=r>수수료</th></tr>`+
    s.closed.map(x=>`<tr><td>${tm(x.t)}</td><td><span class="sid">${x.sid||'?'}</span></td><td>${nm(x)}</td><td>${kd(x)}</td><td><span class="side">${x.side}</span></td><td class=r>${px(x.entry)}</td><td class=r>${px(x.exit)}</td><td class="r ${cls(x.pnl)}">${x.pnl>0?'▲':x.pnl<0?'▼':''} ${fmt(x.pnl,3)}</td><td class="r ${cls(x.pnl)}">${x.pct!=null?fmt(x.pct,2)+'%':'-'}</td><td class="r muted">${x.fee!=null?x.fee.toFixed(3):'-'}</td></tr>`).join('')+'</table>'
    :'<div class="empty">아직 청산된 거래 없음</div>';
  $('#log').innerHTML=s.log.map(l=>{const e=l.replace(/[<>&]/g,ch=>({'<':'&lt;','>':'&gt;','&':'&amp;'}[ch]));return /ERROR|Traceback/.test(l)?`<span class="e">${e}</span>`:/진입|청산|TP\/SL/.test(l)?`<span class="t">${e}</span>`:e}).join('\n')||'로그 없음';
  const names={A:'5분 추세',B:'1분 역추세',C:'24시간 이내 -10% 롱',D:'30초 추세',E:'주식 24h 급등 (1회)',F:'24시간 급등',G:'24시간 상승',H:'24시간 2~10% 상승',I:'24시간 7~15% 하락',J:'시총 1조↑ 3% 하락',K:'24시간 하락 숏',L:'30초 급락 롱',N:'30초 급등 숏',O:'1분 급등 숏',P:'1분 급락 롱',Q:'24시간 양전 롱',R:'24시간 음전 숏',S:'24h -0.5% 숏 (1회)',T:'24h +0.5% 롱 (1회)',U:'코인 24h -0.5% 숏 (1회)',V:'10분 이내 양전 롱',W:'10분 이내 음전 숏',X:'시총 상위 50 주식 롱',Y:'24시간 이내 -15% 롱',Z:'24시간 이내 +15% 숏',AA:'지정 주식 10배 롱 (1회)',AB:'나스닥 8종목 5배 숏 (1회)',M:'5분 급변 되돌림 (Claude)'};
  const win=t=>t.window>=86400?'24시간':t.window>=60?(t.window/60)+'분':t.window+'초';
  const rule=t=>(t.rules&&t.rules.length)?t.rules.map(r=>`${win(t)} ${r}`).join('<br>'):`${win(t)} ${t.sign||'±'}${(+t.move).toFixed(t.move<1?2:1)}% → ${t.dir||''}`;
  const active=(s.strats||[]).map(t=>t.id);   // 켜진 전략 (봇 시작 시 기록)
  const past=Object.keys(s.by_strat||{}).filter(id=>!active.includes(id)&&id!=='?');   // 꺼졌지만 7일 내 기록이 있는 전략
  const ids=active.concat(past);
  $('#strats').innerHTML=(active.length?'':'<div class="empty" style="padding:6px 0">활성 전략 없음 · 신규 진입 안 함</div>')+(ids.length?`<table><tr><th>전략</th><th>규칙</th><th class=r>보유</th><th class=r>오늘 손익</th><th class=r>7일 손익</th><th class=r>7일 승률</th></tr>`+
    ids.map(id=>{const on=active.includes(id),t=(s.strats||[]).find(x=>x.id===id)||{},d=(s.by_strat||{})[id]||{n:0,wins:0,pnl:0,today:0,today_n:0};
      return `<tr${on?'':' style="opacity:.55"'}><td><span class="sid">${id}</span> ${t.name||names[id]||''}${on?'':' <span class=muted>(꺼짐)</span>'}</td><td class=muted>${t.window?rule(t):(on?'-':'기록만 표시')}</td><td class=r>${(s.held_by||{})[id]||0}${t.max_pos?' / '+t.max_pos:''}</td><td class="r ${cls(d.today)}">${fmt(d.today,3)} <span class=muted>(${d.today_n}건)</span></td><td class="r ${cls(d.pnl)}">${fmt(d.pnl,3)}</td><td class=r>${d.n?Math.round(d.wins/d.n*100)+'%':'-'} <span class=muted>${d.n?d.wins+'승 '+(d.n-d.wins)+'패':''}</span></td></tr>`}).join('')+'</table>':'');
  const th=s.themes||[],sp=s.stock_perps||[];
  const trow=t=>`<tr><td><b>${t.name}</b> <span class=muted>${t.ticker}</span></td><td class="r ${cls(t.chg)}">${fmt(t.chg,2)}%</td></tr>`;
  const srow=t=>`<tr><td><b>${t.name||t.symbol}</b> <span class=muted>${t.symbol}</span></td><td class=r>${px(t.px)}</td><td class="r ${cls(t.chg)}">${fmt(t.chg,2)}%</td></tr>`;
  const half=Math.ceil(th.length/2);
  $('#themes').innerHTML=(th.length||sp.length)?`<div class="themes3">
    <div><div class="sub">테마 ETF 상승 순 1~${half}</div><table><tr><th>테마</th><th class=r>등락</th></tr>${th.slice(0,half).map(trow).join('')}</table></div>
    <div><div class="sub">테마 ETF 상승 순 ${half+1}~${th.length}</div><table><tr><th>테마</th><th class=r>등락</th></tr>${th.slice(half).map(trow).join('')}</table></div>
    <div><div class="sub">바이비트 주식·상품 선물 · 24h +3% 이상</div><table><tr><th>종목</th><th class=r>현재가</th><th class=r>24h</th></tr>${sp.map(srow).join('')||'<tr><td colspan=3 class=muted>3% 이상 오른 종목 없음</td></tr>'}</table></div></div>`
    :'<div class="empty">테마 데이터를 아직 받지 못함</div>';
  chart(s.curve);
}
let CUR=[];
function chart(pts){CUR=pts;const svg=$('#chart'),W=svg.clientWidth||900,H=200,L=52,R=56,T=12,B=26;svg.setAttribute('viewBox',`0 0 ${W} ${H}`);
  if(pts.length<2){svg.innerHTML=`<text x="${W/2}" y="${H/2}" fill="#9c9c9c" font-size="13" text-anchor="middle">청산 거래가 2건 이상 쌓이면 그래프가 그려집니다</text>`;return}
  const xs=pts.map(p=>p.t),ys=pts.map(p=>p.v);const x0=Math.min(...xs),x1=Math.max(...xs);let y0=Math.min(0,...ys),y1=Math.max(0,...ys);if(y1===y0)y1=y0+1;const pad=(y1-y0)*.08;y0-=pad;y1+=pad;
  const X=t=>L+(t-x0)/(x1-x0)*(W-L-R),Y=v=>T+(y1-v)/(y1-y0)*(H-T-B);
  let g='';const steps=4;for(let i=0;i<=steps;i++){const v=y0+(y1-y0)*i/steps,y=Y(v);g+=`<line x1="${L}" x2="${W-R}" y1="${y}" y2="${y}" stroke="#303030"/><text x="${L-8}" y="${y+4}" fill="#9c9c9c" font-size="11" text-anchor="end">${v.toFixed(2)}</text>`}
  g+=`<line x1="${L}" x2="${W-R}" y1="${Y(0)}" y2="${Y(0)}" stroke="#474747"/>`;
  const ticks=4;for(let i=0;i<=ticks;i++){const t=x0+(x1-x0)*i/ticks;g+=`<text x="${X(t)}" y="${H-8}" fill="#9c9c9c" font-size="11" text-anchor="${i===0?'start':i===ticks?'end':'middle'}">${new Date(t).toLocaleDateString('ko-KR',{month:'numeric',day:'numeric'})}</text>`}
  const d=pts.map((p,i)=>(i?'L':'M')+X(p.t).toFixed(1)+' '+Y(p.v).toFixed(1)).join(' ');
  const last=pts[pts.length-1];
  g+=`<path d="${d}" fill="none" stroke="#338ced" stroke-width="2" stroke-linejoin="round"/><circle cx="${X(last.t)}" cy="${Y(last.v)}" r="4" fill="#338ced" stroke="#191919" stroke-width="2"/>`;
  g+=`<text x="${X(last.t)+10}" y="${Y(last.v)+4}" fill="#efefef" font-size="12" font-weight="600">${fmt(last.v)}</text>`;
  g+=`<line id="xh" x1="0" x2="0" y1="${T}" y2="${H-B}" stroke="#9c9c9c" stroke-dasharray="3 3" style="display:none"/><circle id="hp" r="5" fill="#338ced" stroke="#191919" stroke-width="2" style="display:none"/>`;
  svg.innerHTML=g;svg._X=X;svg._Y=Y;svg._x0=x0;svg._x1=x1;svg._L=L;svg._R=R;svg._W=W;
}
(function(){const svg=$('#chart'),tip=$('#tip');svg.addEventListener('mousemove',e=>{if(CUR.length<2)return;const r=svg.getBoundingClientRect(),mx=(e.clientX-r.left)*svg._W/r.width;
  const t=svg._x0+(mx-svg._L)/(svg._W-svg._L-svg._R)*(svg._x1-svg._x0);let best=CUR[0];for(const p of CUR)if(Math.abs(p.t-t)<Math.abs(best.t-t))best=p;
  const x=svg._X(best.t),y=svg._Y(best.v);$('#xh').setAttribute('x1',x);$('#xh').setAttribute('x2',x);$('#xh').style.display='';const hp=$('#hp');hp.setAttribute('cx',x);hp.setAttribute('cy',y);hp.style.display='';
  tip.style.display='block';tip.innerHTML=`${tm(best.t)}<br><b>${fmt(best.v)} USDT</b>`;const px_=x*r.width/svg._W;tip.style.left=(px_>r.width-140?px_-150:px_+12)+'px';tip.style.top=(y*r.height/200-58)+'px'});
  svg.addEventListener('mouseleave',()=>{tip.style.display='none';$('#xh')&&($('#xh').style.display='none');$('#hp')&&($('#hp').style.display='none')})})();
async function tick(){try{const r=await fetch('/api/state',{cache:'no-store'});if(r.status===401){location.reload();return}const s=await r.json();if(s.page_rev&&s.page_rev!==PAGE_REV){location.reload();return}render(s)}catch(e){$('#errors').innerHTML='<div class="err">⚠ 대시보드 서버에 연결할 수 없습니다</div>'}}
tick();setInterval(tick,10000);window.addEventListener('resize',()=>chart(CUR));
</script></body></html>"""


# ---------------- HTTP ----------------
class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _auth(self):
        if not PASS:
            return True
        h = self.headers.get("Authorization", "")
        try:
            u, p = base64.b64decode(h.split(" ", 1)[1]).decode().split(":", 1)
            return u == USER and p == PASS
        except Exception:
            return False

    def do_GET(self):
        if not self._auth():
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="tradebot"')
            self.end_headers()
            return
        if self.path.startswith("/api/state"):
            body = json.dumps(state(), ensure_ascii=False).encode()
            ctype = "application/json; charset=utf-8"
        elif self.path == "/" or self.path.startswith("/?"):
            body, ctype = HTML.replace("__PAGE_REV__", PAGE_REV).encode(), "text/html; charset=utf-8"
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    if not PASS and not DEMO:
        print("경고: DASH_PASS 가 비어 있어 비밀번호 없이 열립니다. .env 에 DASH_PASS 를 설정하세요.")
    print(f"dashboard on http://0.0.0.0:{PORT}  demo={DEMO}")
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
