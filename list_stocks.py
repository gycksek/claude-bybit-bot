"""바이비트 주식·ETF·상품 선물 목록 - 서버에서 실행 (출력은 영문, 브라우저 SSH 호환):
  sudo /opt/bybit-bot/.venv/bin/python /opt/bybit-bot-src/list_stocks.py          # 종류·지역별 개수 + 전체 목록
  sudo /opt/bybit-bot/.venv/bin/python /opt/bybit-bot-src/list_stocks.py --csv    # 쉼표 구분 (복사용)
  sudo /opt/bybit-bot/.venv/bin/python /opt/bybit-bot-src/list_stocks.py --up 2   # 24h +2% 이상인 주식만 (개수 + 목록, 나스닥 추정 표시)
  sudo /opt/bybit-bot/.venv/bin/python /opt/bybit-bot-src/list_stocks.py --down 2 # 24h -2% 이하인 주식만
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
NASDAQ = set("""AAPL MSFT NVDA AMZN GOOGL GOOG META AVGO TSLA COST NFLX ASML AMD PEP ADBE CSCO TMUS LIN QCOM INTU AMAT TXN
ISRG BKNG AMGN HON CMCSA PANW ARM MU ADP VRTX ADI GILD SBUX LRCX MELI INTC KLAC PLTR REGN MDLZ PYPL CTAS SNPS CDNS CRWD
MAR MRVL ORLY CSX FTNT ADSK ABNB ROP PCAR WDAY NXPI CPRT MNST ROST DASH AEP PAYX CHTR FANG KDP ODFL TTD FAST EXC
DDOG CCEP BKR GEHC VRSK EA XEL IDXX CTSH KHC TEAM ZS LULU CSGP ANSS ON DXCM TTWO CDW BIIB MDB ILMN GFS MRNA WBD
MSTR COIN HOOD RIVN LCID SOFI SMCI APP AXON CEG ARM SNDK WDC STX QQQ TQQQ SQQQ SOXL SOXS SMH TLT IBIT ETHA BITO
RGTI IONQ QUBT QBTS BBAI UPST AFRM DKNG ROKU ZM DOCU OKTA NET TTWO ETSY PDD JD BIDU NTES BILI TCOM LI NIO XPEV
CRCL BMNR SBET ETHZ DJT GME AMC NVAX PTON HIMS CELH ENPH FSLR RUN PLUG ALAB CRDO ASTS RKLB NBIS TEM OKLO SMR
ARQQ LUNR CLSK MARA RIOT CORZ WULF IREN HUT BTDR CIFR APLD""".split())

def pct_filter():
    for flag in ("--up", "--down"):
        if flag in sys.argv:
            thr = float(sys.argv[sys.argv.index(flag) + 1]) / 100
            return flag, thr
    return None, None

flag, thr = pct_filter()
if flag:
    tick = {}
    cursor = ""
    for _ in range(20):
        r = s.get_tickers(category="linear")["result"]
        for t in r["list"]:
            tick[t["symbol"]] = float(t.get("price24hPcnt") or 0)
        break
    stocks = [i for i in tradfi if (i.get("symbolType") or "").lower() == "stock"]
    hit = [i for i in stocks if (tick.get(i["symbol"], 0) >= thr if flag == "--up" else tick.get(i["symbol"], 0) <= -thr)]
    hit.sort(key=lambda i: -abs(tick.get(i["symbol"], 0)))
    nas = [i for i in hit if (i.get("underlyingTicker") or i["symbol"][:-4]).upper().replace(".", "") in NASDAQ]
    print(f"stocks on bybit: {len(stocks)}   24h {'>= +' if flag == '--up' else '<= -'}{thr * 100:g}%: {len(hit)}   of which nasdaq-listed (estimated): {len(nas)}")
    for i in hit:
        u = (i.get("underlyingTicker") or i["symbol"][:-4]).upper()
        print(f"{i['symbol']:<16} {tick.get(i['symbol'], 0) * 100:+6.2f}%  {'NASDAQ' if u.replace('.', '') in NASDAQ else '      '}  {i.get('fullName') or ''}")
    sys.exit(0)

if "--csv" in sys.argv:
    print("symbol,type,region,underlying,name")
    for i in tradfi:
        print(",".join([i["symbol"], (i.get("symbolType") or "").lower(), i.get("marketRegion") or "", i.get("underlyingTicker") or "",
                        (i.get("fullName") or "").replace(",", " ")]))
else:
    for i in tradfi:
        print(f"{i['symbol']:<16} {(i.get('symbolType') or '').lower():<10} {i.get('marketRegion') or '':<6} {i.get('underlyingTicker') or '':<8} {i.get('fullName') or ''}")
