"""바이비트 주식·ETF·상품 선물 목록 - 서버에서 실행 (출력은 영문, 브라우저 SSH 호환):
  sudo /opt/bybit-bot/.venv/bin/python /opt/bybit-bot-src/list_stocks.py          # 종류·지역별 개수 + 전체 목록
  sudo /opt/bybit-bot/.venv/bin/python /opt/bybit-bot-src/list_stocks.py --csv    # 쉼표 구분 (복사용)
  sudo /opt/bybit-bot/.venv/bin/python /opt/bybit-bot-src/list_stocks.py --up 2   # 24h +2% 이상인 주식만 (개수 + 목록, 나스닥 추정 표시)
  sudo /opt/bybit-bot/.venv/bin/python /opt/bybit-bot-src/list_stocks.py --down 2 # 24h -2% 이하인 주식만
  sudo /opt/bybit-bot/.venv/bin/python /opt/bybit-bot-src/list_stocks.py --down 1 1.5 --nasdaq --limit 10   # -1%~-1.5% 나스닥(추정)만 시총 순 10개
API 키 없이 공개 데이터만 조회."""
import sys
from collections import Counter

from pybit.unified_trading import HTTP

s = HTTP(testnet=False)
rows, cursor = [], ""
for _ in range(20):
    r = s.get_instruments_info(category="linear", limit=1000, cursor=cursor)["result"]
    rows += r["list"]
    cursor = r.get("nextPageCursor") or ""
    if not cursor:
        break
tradfi = [i for i in rows if (i.get("symbolType") or "").strip() and (i.get("symbolType") or "").lower() != "innovation"
          and i["symbol"].endswith("USDT")]
by_type = Counter((i.get("symbolType") or "").lower() for i in tradfi)
by_region = Counter(((i.get("symbolType") or "").lower(), (i.get("marketRegion") or "?")) for i in tradfi)
print(f"total linear USDT instruments: {sum(1 for i in rows if i['symbol'].endswith('USDT'))}, tradfi: {len(tradfi)}")
print("by type:", dict(by_type))
print("by type/region:", {f"{t}/{r}": n for (t, r), n in sorted(by_region.items())})
tradfi.sort(key=lambda i: ((i.get("symbolType") or ""), i["symbol"]))

# 나스닥 상장으로 알려진 티커 (고정 목록: 나스닥100 + 주요 종목. 바이비트는 거래소 정보를 주지 않아 추정치)
# 시총 순서(대략, 2026년 기준 고정)로 적은 나스닥 종목. --nasdaq 정렬에 사용. 뒤쪽 목록은 순서 무관
NASDAQ_ORDER = """NVDA MSFT AAPL AMZN GOOGL GOOG META AVGO TSLA NFLX COST ASML PLTR AMD CSCO TMUS PEP LIN INTU ISRG QCOM
AMGN BKNG TXN AMAT ADBE ARM MU GILD HON LRCX PANW CRWD APP ADP VRTX ADI KLAC MELI INTC SBUX CMCSA MSTR CEG PDD
SNPS CDNS REGN MDLZ CTAS ORLY PYPL MRVL FTNT DASH MAR ABNB CSX ADSK WDAY COIN ROP NXPI PCAR AXON TTD CPRT MNST
ROST PAYX FANG AEP CHTR DDOG ZS ODFL FAST KDP EXC CCEP BKR VRSK GEHC EA XEL IDXX TEAM CTSH LULU KHC CSGP ANSS
ON DXCM TTWO CDW BIIB HOOD MDB SMCI WDC STX SNDK CRWV NBIS ALAB CRDO TEM RKLB ASTS OKTA NET IONQ RGTI SOFI AFRM
RIVN LCID DKNG ROKU ZM DOCU ETSY JD BIDU NTES BILI TCOM LI NIO XPEV CRCL HIMS CELH ENPH FSLR RUN PLUG OKLO SMR
UPST GME AMC NVAX PTON QUBT QBTS BBAI ARQQ LUNR CLSK MARA RIOT CORZ WULF IREN HUT BTDR CIFR APLD TWST BMNR SBET
ETHZ DJT GFS MRNA ILMN WBD ARM QQQ TQQQ SQQQ SOXL SOXS SMH TLT IBIT ETHA BITO""".split()
NASDAQ_RANK = {t: i for i, t in enumerate(NASDAQ_ORDER)}
NASDAQ = set("""AAPL MSFT NVDA AMZN GOOGL GOOG META AVGO TSLA COST NFLX ASML AMD PEP ADBE CSCO TMUS LIN QCOM INTU AMAT TXN
ISRG BKNG AMGN HON CMCSA PANW ARM MU ADP VRTX ADI GILD SBUX LRCX MELI INTC KLAC PLTR REGN MDLZ PYPL CTAS SNPS CDNS CRWD
MAR MRVL ORLY CSX FTNT ADSK ABNB ROP PCAR WDAY NXPI CPRT MNST ROST DASH AEP PAYX CHTR FANG KDP ODFL TTD FAST EXC
DDOG CCEP BKR GEHC VRSK EA XEL IDXX CTSH KHC TEAM ZS LULU CSGP ANSS ON DXCM TTWO CDW BIIB MDB ILMN GFS MRNA WBD
MSTR COIN HOOD RIVN LCID SOFI SMCI APP AXON CEG ARM SNDK WDC STX QQQ TQQQ SQQQ SOXL SOXS SMH TLT IBIT ETHA BITO
RGTI IONQ QUBT QBTS BBAI UPST AFRM DKNG ROKU ZM DOCU OKTA NET TTWO ETSY PDD JD BIDU NTES BILI TCOM LI NIO XPEV
CRCL BMNR SBET ETHZ DJT GME AMC NVAX PTON HIMS CELH ENPH FSLR RUN PLUG ALAB CRDO ASTS RKLB NBIS TEM OKLO SMR
ARQQ LUNR CLSK MARA RIOT CORZ WULF IREN HUT BTDR CIFR APLD""".split()) | set(NASDAQ_ORDER)

def pct_filter():
    for flag in ("--up", "--down"):
        if flag in sys.argv:
            i = sys.argv.index(flag)
            thr = float(sys.argv[i + 1]) / 100
            hi = float(sys.argv[i + 2]) / 100 if len(sys.argv) > i + 2 and sys.argv[i + 2].replace(".", "").isdigit() else None   # 구간 상한
            return flag, thr, hi
    return None, None, None

def argn(flag, default):
    return int(sys.argv[sys.argv.index(flag) + 1]) if flag in sys.argv else default

flag, thr, hi = pct_filter()
if flag:
    tick = {}
    cursor = ""
    for _ in range(20):
        r = s.get_tickers(category="linear")["result"]
        for t in r["list"]:
            tick[t["symbol"]] = float(t.get("price24hPcnt") or 0)
        break
    stocks = [i for i in tradfi if (i.get("symbolType") or "").lower() == "stock"]
    def ok(c):
        c = c if flag == "--up" else -c
        return c >= thr and (hi is None or c <= hi)
    und = lambda i: (i.get("underlyingTicker") or i["symbol"][:-4]).upper().replace(".", "")
    hit = [i for i in stocks if ok(tick.get(i["symbol"], 0))]
    nas = [i for i in hit if und(i) in NASDAQ]
    if "--nasdaq" in sys.argv:   # 나스닥(추정)만, 시총 순서(고정 목록)로
        hit = sorted(nas, key=lambda i: NASDAQ_RANK.get(und(i), 9999))
    else:
        hit.sort(key=lambda i: -abs(tick.get(i["symbol"], 0)))
    hit = hit[:argn("--limit", len(hit))]
    rng = f"{thr * 100:g}%" + (f"~{hi * 100:g}%" if hi is not None else " or more")
    print(f"stocks on bybit: {len(stocks)}   24h {'up' if flag == '--up' else 'down'} {rng}: {len(nas) if '--nasdaq' in sys.argv else len([i for i in stocks if ok(tick.get(i['symbol'], 0))])}"
          f"   nasdaq-listed (estimated): {len(nas)}   showing: {len(hit)}")
    for n, i in enumerate(hit, 1):
        u = und(i)
        rank = NASDAQ_RANK.get(u)
        print(f"{n:>2}. {i['symbol']:<16} {tick.get(i['symbol'], 0) * 100:+6.2f}%  {'NASDAQ' if u in NASDAQ else '      '}  {'cap#' + str(rank + 1) if rank is not None else '     '}  {i.get('fullName') or ''}")
    sys.exit(0)

if "--csv" in sys.argv:
    print("symbol,type,region,underlying,name")
    for i in tradfi:
        print(",".join([i["symbol"], (i.get("symbolType") or "").lower(), i.get("marketRegion") or "", i.get("underlyingTicker") or "",
                        (i.get("fullName") or "").replace(",", " ")]))
else:
    for i in tradfi:
        print(f"{i['symbol']:<16} {(i.get('symbolType') or '').lower():<10} {i.get('marketRegion') or '':<6} {i.get('underlyingTicker') or '':<8} {i.get('fullName') or ''}")
