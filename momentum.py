"""Bybit USDT 무기한선물 초단타 봇 (1배) - 전략 4개 동시 운용.

- 감시: 모든 USDT 무기한 (TOP_N/MIN_TURNOVER_USDT 로 좁힐 수 있음, 1시간마다 갱신)
- 전략 (각각 종목당 ORDER_USDT, 전략별 총 TOTAL_USDT 한도. 한 종목에는 전략 불문 포지션 1개만):
    A  5분   ±2.0%  추세   : 오르면 롱, 내리면 숏
    B  1분   ±1.5%  역추세 : 오르면 숏, 내리면 롱
    C  24시간 -10%  역추세 : 내리면 롱 (숏 없음. 같은 신호로 연속 재진입 안 함, 신호가 꺼졌다 다시 켜져야 재진입)
    D  30초  +0.5%  추세   : 오르면 롱 (숏 없음)
    E  주식·상품 24h +3% → 롱, 1회성 매수 (익절 2% 손절 3%)
    F  24시간 +5%   추세   : 오르면 롱 (숏 없음, 신호가 꺼졌다 다시 켜져야 재진입)
    G  24시간 +3%   추세   : 오르면 롱 (숏 없음, 신호가 꺼졌다 다시 켜져야 재진입)
- 청산: 익절 = 지정가 reduce-only 주문 (순익 TP_NET_PCT + 진입 테이커 + 청산 메이커 수수료), 손절 = 거래소 스탑(SL_PCT), 봇이 매 틱 직접 감시
- 안전: 일일 실현손실 한도(전체 합산), 서버 재시작 시 거래소 포지션 기준으로 복구
"""
import json
import logging
import os
import re
import signal
import time
import urllib.request
from collections import deque
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN
from logging.handlers import RotatingFileHandler

from dotenv import load_dotenv
from pybit.unified_trading import HTTP

load_dotenv()
# 전략 설정은 저장소의 params.env 가 .env 보다 우선 (실행 폴더 → 저장소 클론 순서로 찾음)
_pf = os.getenv("PARAMS_FILE", "")   # 테스트용: none = params.env 무시, 경로 = 그 파일 사용
for _p in ([_pf] if _pf and _pf != "none" else []) + [os.path.join(os.path.dirname(os.path.abspath(__file__)), "params.env"), "/opt/bybit-bot-src/params.env"]:
    if _pf == "none":
        break
    if os.path.exists(_p):
        load_dotenv(_p, override=True)
        break
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.StreamHandler(),
              RotatingFileHandler("bot.log", maxBytes=5_000_000, backupCount=3, encoding="utf-8")],
)
log = logging.getLogger("mom")


def env_bool(k, d):
    return os.getenv(k, str(d)).strip().lower() in ("1", "true", "yes")


def envf(k, d):
    return float(os.getenv(k, d))


CFG = dict(
    testnet=env_bool("BYBIT_TESTNET", True),
    dry_run=env_bool("DRY_RUN", True),
    order_usdt=envf("ORDER_USDT", 20),
    total_usdt=envf("TOTAL_USDT", 75),
    move_pct=envf("MOVE_PCT", 2.0) / 100,          # 5분 내 변동 기준
    window_sec=int(envf("WINDOW_MIN", 5) * 60),
    tp_net=envf("TP_NET_PCT", 0.3) / 100,          # 수수료 차감 후 순익절
    sl=envf("SL_PCT", 1.0) / 100,
    taker_fee=envf("TAKER_FEE_PCT", 0.055) / 100,
    maker_fee=envf("MAKER_FEE_PCT", 0.02) / 100,        # 지정가 익절 체결 수수료
    max_hold_sec=int(envf("MAX_HOLD_MIN", 0) * 60),      # 0 = 제한 없음
    cooldown_sec=int(envf("COOLDOWN_MIN", 0) * 60),      # 0 = 바로 재진입 (익절 후)
    loss_cooldown_sec=int(envf("LOSS_COOLDOWN_MIN", 5) * 60),   # 손절 후 같은 종목 재진입 금지 시간
    max_spread=envf("MAX_SPREAD_PCT", 0.1) / 100,
    min_mcap_usd=envf("MIN_MARKET_CAP_USD", 0) or envf("MIN_MARKET_CAP_KRW", 0) / envf("USDKRW", 1430),   # 시총 하한 USD. 0 = 제한 없음
    always={x.strip().upper() + "USDT" for x in os.getenv("ALWAYS_SYMBOLS", "").split(",") if x.strip()},   # 주식·상품 대상 (시작 후 거래소 분류가 합쳐짐)
    always_manual={x.strip().upper() + "USDT" for x in os.getenv("ALWAYS_SYMBOLS", "").split(",") if x.strip()},
    aliases=dict(x.strip().upper().split(":", 1) for x in os.getenv("SYMBOL_ALIASES", "").split(",") if ":" in x),         # 1호가 간격이 이보다 넓으면 진입 안 함 (얇은 호가 = 미끄러짐)
    max_daily_loss=envf("MAX_DAILY_LOSS_USDT", 50),
    top_n=int(envf("TOP_N", 0)),                          # 0 = 전 종목
    min_turnover=envf("MIN_TURNOVER_USDT", 0),            # 24h 거래대금 하한 (주식·상품 ALWAYS 는 면제)
    max_side_pct=envf("MAX_SIDE_EXPOSURE_PCT", 0),         # 롱·숏 각각 포지션 금액 합계 ≤ 계좌 자산의 N%. 0 = 제한 없음
    port_stop_pct=envf("PORTFOLIO_STOP_PCT", 0),           # 미실현 손실 합계가 자산의 N% 를 넘으면 전부 청산 후 그날 중단. 0 = 끔
    poll_sec=int(envf("POLL_SEC", 10)),
    entries=env_bool("NEW_ENTRIES", True),               # false = 신규 진입 중단, 보유 포지션(익절·손절)만 관리
    allow_long=env_bool("ALLOW_LONG", True),
    allow_short=env_bool("ALLOW_SHORT", True),
)
CFG["tp_gross"] = CFG["tp_net"] + CFG["taker_fee"] + CFG["maker_fee"]   # 진입 시장가 + 익절 지정가
CFG["tp_overshoot"] = 0.002   # 지정가 익절이 걸려 있는데 가격이 익절가를 이만큼 더 지나쳐도 안 팔렸으면 시장가 정리
CFG["max_pos"] = int(CFG["total_usdt"] // CFG["order_usdt"]) if CFG["total_usdt"] > 0 else 0   # 0 = 보유 개수 제한 없음
STATE_FILE = "momentum_state.json"
HIST_FILE = "momentum_hist.json"   # 단기 가격 기록. 재시작해도 30초~10분 전략이 바로 신호를 낼 수 있게 보존


# 거래소 symbolType 중 '주식·상품'으로 취급할 종류. forex(환율) 는 기본 제외
TRADFI_TYPES = {x.strip().lower() for x in os.getenv("TRADFI_TYPES", "stock,etf,commodity").split(",") if x.strip()}
# 거래 대상에서 아예 빼는 symbolType (innovation = 바이비트 혁신존: 신규 상장·소형·고변동 코인). 비우면 제외 없음
EXCLUDE_TYPES = {x.strip().lower() for x in os.getenv("EXCLUDE_SYMBOL_TYPES", "innovation").split(",") if x.strip()}


def _strat(sid, name, window, move, mode, rearm=False, long=True, short=True, tp_net=None, sl=None,
           order=None, total=None, only_always=False, once=False, move_max=None, min_mcap=None, min_turnover=None,
           coins_only=False, top_mcap=0, tickers=None, leverage=1, max_spread=None):
    """전략 설정. params.env 의 STRAT_<ID>_ENABLED / _LONG / _SHORT / _ORDER_USDT / _TOTAL_USDT / _MOVE_PCT / _MOVE_MAX_PCT
    / _WINDOW_SEC / _TP_NET_PCT / _SL_PCT / _MIN_MCAP_USD(또는 _MIN_MCAP_KRW) / _ONLY_ALWAYS / _COINS_ONLY 로 개별 조정 가능.
    only_always = 주식·상품(ALWAYS_SYMBOLS)만 대상. coins_only = 코인만(주식·상품 제외). top_mcap = 시총 상위 N개 코인만. tickers = 기초자산 티커 목록(주식, 거래소 underlyingTicker 기준).
    mode "any" = 가격 조건 없이 대상 전부 진입 (long/short 중 켜진 방향). move_max = 변동률 상한(구간 전략). min_mcap = 시총 하한 USD(주식·상품은 면제)."""
    g = lambda k, d: os.getenv(f"STRAT_{sid}_{k}", d)
    b = lambda k, d: str(g(k, d)).strip().lower() in ("1", "true", "yes")
    order = float(g("ORDER_USDT", order if order is not None else CFG["order_usdt"]))
    total = float(g("TOTAL_USDT", total if total is not None else CFG["total_usdt"]))
    tp_net = float(g("TP_NET_PCT", (tp_net if tp_net is not None else CFG["tp_net"]) * 100)) / 100
    sl = float(g("SL_PCT", (sl if sl is not None else CFG["sl"]) * 100)) / 100
    move_max = float(g("MOVE_MAX_PCT", (move_max or 0) * 100)) / 100 or None
    min_mcap = float(g("MIN_MCAP_USD", 0)) or float(g("MIN_MCAP_KRW", 0)) / envf("USDKRW", 1430) or (min_mcap or 0)
    min_turnover = float(g("MIN_TURNOVER_USDT", min_turnover or 0))   # 전략별 24h 거래대금 하한 (주식·상품 면제)
    return dict(id=sid, name=name, enabled=b("ENABLED", True), long=b("LONG", long) and CFG["allow_long"],
                short=b("SHORT", short) and CFG["allow_short"],
                window=int(float(g("WINDOW_SEC", window))), move=float(g("MOVE_PCT", move * 100)) / 100,
                mode=mode, rearm=rearm, order=order, total=total, max_pos=int(total // order) if total > 0 else 0,   # 0 = 제한 없음
                tp_net=tp_net, tp_gross=tp_net + CFG["taker_fee"] + CFG["maker_fee"], sl=sl, only_always=b("ONLY_ALWAYS", only_always),
                once=b("ONCE", once), move_max=move_max, min_mcap=min_mcap, min_turnover=min_turnover,
                coins_only=b("COINS_ONLY", coins_only), top_mcap=int(float(g("TOP_MCAP", top_mcap))),   # 시총 상위 N개 코인만 (0 = 조건 없음)
                tickers={x.strip().upper() for x in str(g("TICKERS", ",".join(tickers or []))).split(",") if x.strip()},   # 기초자산 티커 목록으로 대상 지정 (주식)
                leverage=int(float(g("LEVERAGE", leverage))),   # 레버리지 배수. order 는 포지션 금액(명목가)이고 증거금은 order/leverage
                max_spread=float(g("MAX_SPREAD_PCT", (max_spread if max_spread is not None else CFG["max_spread"]) * 100)) / 100,   # 전략별 허용 스프레드
                once_key=sid + (f":{g('RUN', '')}" if g("RUN", "") else ""))   # STRAT_<ID>_RUN=2 처럼 바꾸면 1회성 매수를 다시 한 번 실행   # once: 시작 후 한 번만 진입하고 끝 (1회성 매수)


# 미국 상장 시가총액 상위 50 종목 (2026년 기준 고정 목록. 순위는 천천히 바뀌므로 필요하면 params.env 의 STRAT_X_TICKERS 로 교체)
TOP50_STOCKS = ["NVDA", "MSFT", "AAPL", "AMZN", "GOOGL", "META", "AVGO", "TSLA", "BRKB", "TSM", "WMT", "JPM", "LLY", "V", "ORCL",
                "MA", "NFLX", "XOM", "COST", "JNJ", "PLTR", "HD", "ABBV", "PG", "BAC", "SAP", "ASML", "KO", "UNH", "GE",
                "CVX", "AMD", "CSCO", "TMUS", "PM", "WFC", "MS", "IBM", "CRM", "ABT", "LIN", "GS", "AXP", "MCD", "INTU",
                "NOW", "DIS", "RTX", "MRK", "CAT"]

# mode: trend = 오르면 롱/내리면 숏, revert = 오르면 숏/내리면 롱. window 86400 은 거래소 24시간 변동률 사용
ALL_STRATS = [
    _strat("A", "5분 추세", CFG["window_sec"], CFG["move_pct"], "trend"),
    _strat("B", "1분 역추세", 60, 0.015, "revert"),
    _strat("C", "24시간 이내 -10% 롱", 86400, 0.10, "revert", rearm=True, short=False),   # 24h -10% 이하 → 롱 (신호가 꺼졌다 켜져야 재진입)
    _strat("D", "30초 추세", 30, 0.005, "trend", short=False),                       # 0.5% 상승 → 롱만
    _strat("E", "주식 24h 급등 (1회)", 86400, 0.03, "trend", rearm=True, short=False,   # 주식·상품 선물 24h +3% → 롱, 1회성
           tp_net=0.02, sl=0.03, order=20, total=600, only_always=True, once=True),
    _strat("F", "24시간 급등", 86400, 0.05, "trend", rearm=True, short=False),          # 전 종목 24h +5% → 롱
    _strat("G", "24시간 상승", 86400, 0.03, "trend", rearm=True, short=False),          # 전 종목 24h +3% → 롱
    _strat("H", "24시간 2~10% 상승", 86400, 0.02, "trend", rearm=True, short=False, move_max=0.10),    # 24h +2%~+10% → 롱
    _strat("I", "24시간 7~15% 하락", 86400, 0.07, "revert", rearm=True, short=False, move_max=0.15),   # 24h -7%~-15% → 롱
    _strat("J", "시총 1조↑ 3% 하락", 86400, 0.03, "revert", rearm=True, short=False,                  # 시총 1조원 이상, 24h -3% → 롱
           min_mcap=1e12 / envf("USDKRW", 1430)),
    _strat("K", "24시간 하락 숏", 86400, 0.03, "trend", rearm=True, long=False),             # 전 종목 24h -3% → 숏
    _strat("O", "1분 급등 숏", 60, 0.01, "revert", long=False, tp_net=0.002, sl=0.005),        # 1분 +1% → 숏(되돌림), 익절 0.2% 손절 0.5%
    _strat("P", "1분 급락 롱", 60, 0.01, "revert", short=False, tp_net=0.002, sl=0.005),       # 1분 -1% → 롱(되돌림), 익절 0.2% 손절 0.5%
    _strat("N", "30초 급등 숏", 30, 0.005, "revert", long=False, tp_net=0.002, sl=0.005),     # 30초 +0.5% → 숏(되돌림). O 보다 뒤: 1분 +1% 급등은 O 가 먼저 잡음
    _strat("Q", "24시간 양전 롱", 86400, 0.0, "trend", short=False, tp_net=0.005, sl=0.02),   # 전 종목 24h 양전(0% 초과) → 롱, 익절 후 양전이면 바로 재진입
    _strat("R", "24시간 음전 숏", 86400, 0.0, "trend", long=False, tp_net=0.005, sl=0.02),    # 전 종목 24h 음전(0% 미만) → 숏, 익절 후 음전이면 바로 재진입
    _strat("S", "24h -0.5% 숏 (1회)", 86400, 0.005, "trend", long=False, tp_net=0.005, sl=0.01, once=True),   # 전 종목 24h -0.5% 이하 → 숏, 1회성
    _strat("T", "24h +0.5% 롱 (1회)", 86400, 0.005, "trend", short=False, tp_net=0.005, sl=0.01, once=True),  # 전 종목 24h +0.5% 이상 → 롱, 1회성
    _strat("U", "코인 24h -0.5% 숏 (1회)", 86400, 0.005, "trend", long=False, tp_net=0.005, sl=0.01, once=True,   # 코인만(주식·상품 제외) 24h -0.5% 이하 → 숏, 1회성
           coins_only=True),
    # X: 시총 상위 50 주식(고정 목록, params.env 의 STRAT_X_TICKERS 로 교체 가능) 중 바이비트에 선물이 있는 것 전부 롱.
    #    익절·손절로 빠지면 바로(손절 뒤엔 LOSS_COOLDOWN_MIN 뒤) 다시 삼. STRAT_X_ONCE=true 면 1회성
    _strat("X", "시총 상위 50 주식 롱", 86400, 0.0, "any", short=False, tp_net=0.005, sl=0.01,
           only_always=True, tickers=TOP50_STOCKS),
    _strat("Y", "24시간 이내 -15% 롱", 86400, 0.15, "revert", rearm=True, short=False, tp_net=0.03, sl=0.03),   # 24h -15% 이하 → 롱, 익절 3% 손절 3%
    _strat("Z", "24시간 이내 +15% 숏", 86400, 0.15, "revert", rearm=True, long=False, tp_net=0.03, sl=0.03),    # 24h +15% 이상 → 숏, 익절 3% 손절 3%
    # AA: 지정 주식 10종목을 종목당 4,000 USDT 어치(증거금 400 × 10배) 롱, 익절 3% 손절 3%, 1회성
    _strat("AA", "지정 주식 10배 롱 (1회)", 86400, 0.0, "any", short=False, tp_net=0.03, sl=0.03, once=True, only_always=True,
           order=4000, total=0, leverage=10, max_spread=0.01,   # 주말·장외 시간엔 주식 선물 호가가 넓어 스프레드 허용을 1% 로
           tickers=["PANW", "CRWD", "ZS", "RKLB", "OKTA", "CRWV", "NBIS", "TEM", "ASTS", "TWST"]),
    # AB: 나스닥 8종목(24h -1~-1.5% 구간에서 고른 것)을 종목당 2,000 USDT 어치(증거금 400 × 5배) 숏, 익절 2% 손절 2%, 1회성
    _strat("AB", "나스닥 8종목 5배 숏 (1회)", 86400, 0.0, "any", long=False, tp_net=0.02, sl=0.02, once=True, only_always=True,
           order=2000, total=0, leverage=5, max_spread=0.01,
           tickers=["COST", "BKNG", "TXN", "MU", "VRTX", "ADI", "MRVL", "STX"]),
    _strat("V", "10분 이내 양전 롱", 600, 0.0, "trend", short=False, tp_net=0.005, sl=0.01),   # 전 종목 10분 전보다 오르면(양전) 롱, 익절 0.5% 손절 1%
    _strat("W", "10분 이내 음전 숏", 600, 0.0, "trend", long=False, tp_net=0.005, sl=0.01),    # 전 종목 10분 전보다 내리면(음전) 숏
    _strat("L", "30초 급락 롱", 30, 0.005, "revert", short=False, tp_net=0.002, sl=0.005),    # 30초 -0.5% → 롱(되돌림). P 보다 뒤
    # M: Claude 전략. 거래대금 5천만 USDT 이상인 유동성 큰 코인이 5분 안에 ±1.5% 급변하면 반대로(급락→롱, 급등→숏).
    #    큰 코인의 5분 급변은 되돌림이 가장 흔한 패턴. 익절 0.5%, 손절 3%, 종목당 20 USDT, 최대 20개(총 400)
    _strat("M", "5분 급변 되돌림 (Claude)", 300, 0.015, "revert", tp_net=0.005, sl=0.03, total=400, min_turnover=5e7),
]
STRATS = [st for st in ALL_STRATS if st["enabled"]]
STRAT_BY_ID = {st["id"]: st for st in ALL_STRATS}   # 꺼진 전략의 기존 포지션도 그 전략의 익절·손절로 관리
NEED_MCAP = CFG["min_mcap_usd"] > 0 or any(st["min_mcap"] > 0 or st["top_mcap"] > 0 for st in STRATS)   # 시총 데이터가 필요한가
# 시총 순위에서 제외할 스테이블·래핑 코인 티커
STABLES = {x.strip().upper() for x in os.getenv("STABLE_TICKERS", "USDT,USDC,USDE,DAI,USDS,USD1,FDUSD,PYUSD,TUSD,USDD,BUSD,FRAX,USDP,RLUSD,USDG,USDY,BUIDL,USDTB,SUSDE,SUSDS,WBTC,WETH,STETH,WSTETH,WEETH,CBBTC,LBTC,WBETH,RETH").split(",") if x.strip()}
MAX_WINDOW = max([st["window"] for st in STRATS if st["window"] < 86400] + [CFG["window_sec"]])
CAT = "linear"

session = HTTP(testnet=CFG["testnet"], api_key=os.getenv("BYBIT_API_KEY"),
               api_secret=os.getenv("BYBIT_API_SECRET"), recv_window=10000)


def q(x, step):
    """step 단위로 내림 (Decimal 문자열 반환)."""
    step = Decimal(str(step))
    return str((Decimal(str(round(float(x), 10))) / step).to_integral_value(ROUND_DOWN) * step)   # 114.99999999 같은 부동소수 찌꺼기 제거


class Bot:
    def __init__(self):
        self.universe = []          # 감시 심볼
        self.inst = {}              # symbol -> {qty_step, min_qty, tick, min_notional}
        self.tradfi = set()         # 거래소 symbolType 으로 분류한 주식·ETF·상품 선물
        self.underlying = {}        # 주식 선물 심볼 -> 기초자산 티커 (거래소 underlyingTicker)
        self.excluded = set()       # 거래 대상에서 뺀 심볼 (혁신존 등). 기존 포지션은 계속 관리
        self.hist_saved = 0.0
        self.opened_at = {}         # symbol -> 봇이 진입한 시각. 거래소 createdTime 은 그 종목을 처음 거래한 시각이라 재진입 때 틀림
        self.hist = {}              # symbol -> deque[(ts, price)]
        self.pct24 = {}             # symbol -> 거래소 24시간 변동률
        self.spread = {}            # symbol -> (매도1호가-매수1호가)/매수1호가
        self.owner = {}             # symbol -> 전략 id (어느 전략이 연 포지션인지)
        self.disarmed = {}          # "sid:symbol" -> True : 신호가 한 번 꺼질 때까지 재진입 금지 (rearm 전략)
        self.closed_tags = []       # 청산 기록 [{s, sid, t}] - 대시보드에서 전략별 손익 집계용
        self.once_done = set()      # 1회성 전략 중 이미 실행한 것
        self.unknown_warned = set()
        self.cooldown = {}          # symbol -> 재진입 가능 시각
        self.skip = set()           # 최소수량 미달 등으로 제외한 심볼 (1시간마다 초기화)
        self.blocked = set()        # 거래소가 거부한 심볼 (지역 제한 등, 영구 제외)
        self.sim = {}               # DRY_RUN 가상 포지션 symbol -> dict
        self.sim_pnl = {}           # DRY_RUN 일별 손익 {date: pnl}
        self.universe_at = 0
        self.mcap = {}              # 코인 티커(예: BTC) -> 시가총액 USD (CoinGecko, 1시간마다)
        self.halted_until = 0       # 포트폴리오 손절 발동 후 신규 진입 중단 시각(UTC 자정)
        self.turnover = {}          # symbol -> 24h 거래대금 USDT (1시간마다 갱신)
        self._equity = (0.0, 0.0)   # (조회 시각, 계좌 자산 USDT)
        self.load_state()

    # ---------- 상태 ----------
    def load_state(self):
        if os.path.exists(STATE_FILE):
            with open(STATE_FILE, encoding="utf-8") as f:
                st = json.load(f)
            self.cooldown = st.get("cooldown", {})
            self.sim = st.get("sim", {})
            self.sim_pnl = st.get("sim_pnl", {})
            self.blocked = set(st.get("blocked", []))
            self.mcap = st.get("mcap", {})
            self.owner = st.get("owner", {})
            self.opened_at = st.get("opened_at", {})
            self.disarmed = st.get("disarmed", {})
            self.closed_tags = st.get("closed_tags", [])
            self.once_done = set(st.get("once_done", []))
            self.halted_until = st.get("halted_until", 0)
            log.info("상태 복원: 포지션 소유 %d개, 가상포지션 %d개", len(self.owner), len(self.sim))
        self.load_hist()

    def load_hist(self):
        """재시작 직전까지의 단기 가격 기록 복원 (MAX_WINDOW 보다 오래된 점은 버림)."""
        if not os.path.exists(HIST_FILE):
            return
        try:
            with open(HIST_FILE, encoding="utf-8") as f:
                raw = json.load(f)
            cut, n, oldest = time.time() - MAX_WINDOW - 60, 0, time.time()
            for s, pts in raw.items():
                d = deque((float(t), float(p)) for t, p in pts if float(t) >= cut)
                if d:
                    self.hist[s] = d
                    n += len(d)
                    oldest = min(oldest, d[0][0])
            if n:
                log.info("가격 기록 복원: %d종목 %d점, 가장 오래된 점 %.0f초 전 (단기 전략이 재시작 후 바로 신호 가능)",
                         len(self.hist), n, time.time() - oldest)
        except Exception as e:
            log.warning("가격 기록 복원 실패 (무시): %s", e)

    def save_hist(self):
        try:
            tmp = HIST_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({s: [[round(t, 1), p] for t, p in d] for s, d in self.hist.items() if d}, f)
            os.replace(tmp, HIST_FILE)
            self.hist_saved = time.time()
        except Exception as e:
            log.warning("가격 기록 저장 실패 (무시): %s", e)

    def save_state(self):
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(dict(cooldown=self.cooldown, sim=self.sim, sim_pnl=self.sim_pnl, owner=self.owner, opened_at=self.opened_at, blocked=sorted(self.blocked), mcap=self.mcap,
                           disarmed=self.disarmed, closed_tags=self.closed_tags[-5000:], once_done=sorted(self.once_done), halted_until=self.halted_until,
                           strats=[dict(id=t["id"], name=t["name"], window=t["window"], move=t["move"] * 100,
                                        mode=t["mode"], order=t["order"], total=t["total"], max_pos=t["max_pos"],
                                        dir=Bot.dir_text(t), sign=Bot.sign_text(t), rules=Bot.rule_lines(t))
                                   for t in STRATS],
                           saved=time.time()), f)
        os.replace(tmp, STATE_FILE)

    # ---------- 시장 데이터 ----------
    @staticmethod
    def fetch_market_caps():
        """CoinGecko 시가총액 상위 750개: {티커: 시총 USD}. 같은 티커가 여럿이면 큰 쪽."""
        out = {}
        for page in (1, 2, 3):
            url = ("https://api.coingecko.com/api/v3/coins/markets?vs_currency=usd&order=market_cap_desc"
                   f"&per_page=250&page={page}&sparkline=false")
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=20) as r:
                rows = json.loads(r.read().decode())
            for c in rows:
                sym, cap = str(c.get("symbol") or "").upper(), float(c.get("market_cap") or 0)
                if sym and cap > out.get(sym, 0):
                    out[sym] = cap
            if len(rows) < 250:
                break
            time.sleep(1.5)
        return out

    def mcap_key(self, symbol):
        """바이비트 심볼이 시총 표의 어느 티커에 해당하는지. 1000PEPEUSDT 처럼 앞뒤에 배수가 붙은 심볼은 벗겨서 찾는다. 없으면 None."""
        base = symbol[:-4]
        base = CFG["aliases"].get(base, base)
        for cand in (base, re.sub(r"^\d+", "", base), re.sub(r"\d+$", "", base)):   # 1000PEPE, SHIB1000
            if cand in self.mcap:
                return cand
        return None

    def market_cap_usd(self, symbol):
        """바이비트 심볼 → 시총 USD. 모르면 0."""
        k = self.mcap_key(symbol)
        return self.mcap[k] if k else 0.0

    def top_mcap_symbols(self, n):
        """감시 종목 중 시총 상위 n개 코인 (주식·상품, 스테이블·래핑 제외). 같은 코인의 배수 심볼(1000X)은 큰 쪽 하나만."""
        seen, out = set(), []
        for s in sorted((s for s in self.universe if s not in CFG["always"]), key=lambda s: -self.market_cap_usd(s)):
            cap = self.market_cap_usd(s)
            if cap <= 0:
                break
            key = self.mcap_key(s)
            if key in STABLES or key in seen:
                continue
            seen.add(key)
            out.append(s)
            if len(out) >= n:
                break
        return set(out)

    def refresh_market_caps(self):
        if not NEED_MCAP:
            return
        try:
            caps = self.fetch_market_caps()
            if len(caps) >= 100:
                self.mcap = caps
                log.info("시가총액 %d개 코인 갱신 (CoinGecko)", len(caps))
            else:
                log.warning("시가총액 데이터가 너무 적음 (%d개) - 이전 값 유지", len(caps))
        except Exception as e:
            log.warning("시가총액 조회 실패 (%s) - 이전 값 %d개 유지", str(e)[:100], len(self.mcap))

    def refresh_tradfi(self, info):
        """거래소가 알려주는 symbolType(stock/etf/commodity/forex, 코인은 빈 값)으로 주식·상품 선물을 자동 분류해
        ALWAYS_SYMBOLS(수동 목록)에 합친다. 이후 '주식·상품만'/'코인만' 전략과 시총·거래대금 면제에 그대로 쓰임."""
        found = {}
        excluded = set()
        for i in info:
            typ = (i.get("symbolType") or "").strip().lower()
            if typ in EXCLUDE_TYPES and i["symbol"].endswith("USDT"):
                excluded.add(i["symbol"])
            if typ and typ in TRADFI_TYPES and i["symbol"].endswith("USDT"):
                found.setdefault(typ, []).append(i["symbol"])
                und = (i.get("underlyingTicker") or i.get("baseCoin") or i["symbol"][:-4]).upper()
                self.underlying[i["symbol"]] = und.replace(".", "").replace("-", "")   # BRK.B → BRKB
        if excluded != self.excluded:
            self.excluded = excluded
            log.info("거래 제외 종목 %d개 (분류 %s: 혁신존 등). 보유 중이면 익절·손절만 관리", len(excluded), ",".join(sorted(EXCLUDE_TYPES)))
        auto = {sym for lst in found.values() for sym in lst}
        if auto != self.tradfi:
            self.tradfi = auto
            CFG["always"] = CFG["always_manual"] | auto
            log.info("거래소 분류 주식·상품 선물 %d개 (%s) + 수동 목록 %d개 → 주식·상품 대상 총 %d개", len(auto),
                     ", ".join(f"{k} {len(v)}" for k, v in sorted(found.items())), len(CFG["always_manual"]), len(CFG["always"]))

    def refresh_universe(self):
        self.refresh_market_caps()
        info, cursor = [], ""
        while True:
            r = session.get_instruments_info(category=CAT, limit=1000, cursor=cursor)["result"]
            info += r["list"]
            cursor = r.get("nextPageCursor") or ""
            if not cursor:
                break
        self.refresh_tradfi(info)
        tick = session.get_tickers(category=CAT)["result"]["list"]
        self.turnover = {t["symbol"]: float(t.get("turnover24h") or 0) for t in tick if t["symbol"].endswith("USDT")}
        rows = [t for t in tick if t["symbol"].endswith("USDT") and "-" not in t["symbol"] and t["symbol"] not in self.excluded
                and (float(t.get("turnover24h") or 0) >= CFG["min_turnover"] or t["symbol"] in CFG["always"])]
        if CFG["min_mcap_usd"] > 0:
            min_usd = CFG["min_mcap_usd"]
            if not self.mcap:
                log.warning("시가총액 데이터 없음 - 데이터를 받을 때까지 신규 진입 없음")
                rows = []
            else:
                rows = [t for t in rows if self.market_cap_usd(t["symbol"]) >= min_usd or t["symbol"] in CFG["always"]]
                always_hit = [t["symbol"] for t in rows if t["symbol"] in CFG["always"]]
                if CFG["always"]:
                    log.info("항상 포함 종목 %d개 중 바이비트에 있는 것 %d개: %s", len(CFG["always"]), len(always_hit), ", ".join(always_hit))
                big = {k for k, v in self.mcap.items() if v >= min_usd}
                matched = {re.sub(r"\d+$", "", re.sub(r"^\d+", "", t["symbol"][:-4])) for t in rows} | {t["symbol"][:-4] for t in rows}
                missing = sorted(big - matched, key=lambda k: -self.mcap[k])
                log.info("시총 기준 충족 %d개 코인 중 바이비트 USDT 무기한 매칭 %d개. 미매칭(스테이블·래핑·미상장 포함): %s%s",
                         len(big), len(rows) - len(always_hit), ", ".join(missing[:30]), " ..." if len(missing) > 30 else "")
                nocap = sorted([t for t in tick if t["symbol"].endswith("USDT") and "-" not in t["symbol"]
                                and self.market_cap_usd(t["symbol"]) == 0 and t["symbol"] not in CFG["always"]
                                and float(t.get("turnover24h") or 0) >= 2e7], key=lambda t: -float(t["turnover24h"]))
                log.info("시총 정보 없는데 하루 거래대금 2천만 USDT 이상인 심볼(주식·상품 선물 후보): %s",
                         ", ".join(t["symbol"] for t in nocap[:40]) or "없음")
        rows.sort(key=lambda t: -float(t["turnover24h"]))
        if CFG["top_n"] > 0:
            rows = rows[: CFG["top_n"]]
        self.universe = [t["symbol"] for t in rows]
        self.skip = set()
        want = set(self.universe) | set(self.owner)   # 감시 종목 + 보유 중인 종목(제외 분류로 빠졌어도 익절·손절은 계속 관리)
        for i in info:
            if i["symbol"] in want:
                lf, pf = i["lotSizeFilter"], i["priceFilter"]
                self.inst[i["symbol"]] = dict(qty_step=lf["qtyStep"], min_qty=lf["minOrderQty"],
                                              tick=pf["tickSize"],
                                              min_notional=float(lf.get("minNotionalValue") or 5))
        self.universe = [s for s in self.universe if s in self.inst]
        self.universe_at = time.time()
        log.info("감시 종목 %d개 갱신%s: %s ...", len(self.universe),
                 f" (시총 {CFG['min_mcap_usd'] / 1e6:,.0f}M USD 이상)" if CFG["min_mcap_usd"] > 0 else "",
                 ", ".join(self.universe[:8]))
        return tick

    def update_prices(self, tick=None):
        tick = tick or session.get_tickers(category=CAT)["result"]["list"]
        now = time.time()
        prices = {}
        for t in tick:
            s = t["symbol"]
            if s in self.inst:
                p = float(t["lastPrice"])
                prices[s] = p
                try:
                    self.pct24[s] = float(t.get("price24hPcnt") or 0)
                    bid, ask = float(t.get("bid1Price") or 0), float(t.get("ask1Price") or 0)
                    self.spread[s] = (ask - bid) / bid if bid > 0 and ask > 0 else 0.0
                except (TypeError, ValueError):
                    pass
                d = self.hist.setdefault(s, deque())
                d.append((now, p))
                while d and d[0][0] < now - MAX_WINDOW - 60:
                    d.popleft()
        return prices

    def change(self, s, window):
        """window 초 전 가격 대비 변동률. 24시간(86400)은 거래소 값 사용. 데이터 부족하면 None."""
        if window >= 86400:
            return self.pct24.get(s)
        d = self.hist.get(s)
        if not d:
            return None
        now, last = d[-1]
        ref = None
        for ts, p in d:
            if ts <= now - window:
                ref = p
            else:
                break
        if ref is None:
            return None
        return last / ref - 1

    def change_5m(self, s):
        return self.change(s, CFG["window_sec"])

    @staticmethod
    def sign_text(st):
        """감시 방향 부호: 상승만 보면 +, 하락만 보면 -, 둘 다 보면 ±."""
        if st["mode"] == "any":
            return ""
        up_on = st["long"] if st["mode"] == "trend" else st["short"]
        down_on = st["short"] if st["mode"] == "trend" else st["long"]
        return "±" if up_on and down_on else "+" if up_on else "-" if down_on else "×"

    @staticmethod
    def pct_text(st):
        """변동률 기준 문자열: '2' 또는 구간이면 '2~10'."""
        f = lambda v: f"{v * 100:.2f}".rstrip("0").rstrip(".")
        return f(st["move"]) + (f"~{f(st['move_max'])}" if st.get("move_max") else "")

    @staticmethod
    def mcap_text(usd):
        krw = usd * envf("USDKRW", 1430)
        return f"{krw / 1e12:g}조원" if krw >= 1e12 else f"{krw / 1e8:,.0f}억원"

    @staticmethod
    def rule_lines(st):
        """규칙을 방향별로 한 줄씩: ['+2.0% → 롱', '-2.0% → 숏']"""
        up, down = ("롱", "숏") if st["mode"] == "trend" else ("숏", "롱")
        up_on = st["long"] if st["mode"] == "trend" else st["short"]
        down_on = st["short"] if st["mode"] == "trend" else st["long"]
        pct = Bot.pct_text(st)
        extra = []
        if st.get("only_always"):
            extra.append("주식·상품만")
        if st.get("coins_only"):
            extra.append("코인만")
        if st.get("min_mcap"):
            extra.append(f"시총 {Bot.mcap_text(st['min_mcap'])} 이상")
        if st.get("min_turnover"):
            extra.append(f"거래대금 {st['min_turnover'] / 1e6:g}M+")
        if st.get("leverage", 1) > 1:
            extra.append(f"{st['leverage']}배")
        if st.get("once"):
            extra.append("1회성")
        if abs(st["tp_net"] - CFG["tp_net"]) > 1e-9 or abs(st["sl"] - CFG["sl"]) > 1e-9:
            extra.append(f"익절 {st['tp_net'] * 100:g}% · 손절 {st['sl'] * 100:g}%")
        tail = f" ({', '.join(extra)})" if extra else ""
        if st["mode"] == "any":   # 가격 조건 없음
            what = f"시총 상위 {st['top_mcap']}" if st.get("top_mcap") else f"지정 {len(st['tickers'])}종목" if st.get("tickers") else "대상 전부"
            return [f"{what} → {'롱' if st['long'] else '숏'}{tail}"]
        if st["move"] <= 0:   # 기준 0 = 방향만 봄 (양전/음전)
            return ([f"양전 → {up}{tail}"] if up_on else []) + ([f"음전 → {down}{tail}"] if down_on else [])
        return ([f"+{pct}% → {up}{tail}"] if up_on else []) + ([f"-{pct}% → {down}{tail}"] if down_on else [])

    @staticmethod
    def dir_text(st):
        if st["mode"] == "any":
            return "·".join((["롱"] if st["long"] else []) + (["숏"] if st["short"] else [])) or "비활성"
        up, down = ("롱", "숏") if st["mode"] == "trend" else ("숏", "롱")
        parts = ([f"오르면 {up}"] if (st["long"] if up == "롱" else st["short"]) else []) + \
                ([f"내리면 {down}"] if (st["long"] if down == "롱" else st["short"]) else [])
        return "·".join(parts) or "비활성"

    @staticmethod
    def in_band(st, chg):
        """변동률이 전략의 기준 구간 안인가 (하한 이상, 상한이 있으면 상한 이하)."""
        return chg is not None and abs(chg) >= st["move"] and (not st.get("move_max") or abs(chg) <= st["move_max"])

    @staticmethod
    def signal(st, chg):
        """전략 기준 충족 시 진입 방향(Buy/Sell), 아니면 None."""
        if st["mode"] == "any":   # 가격 조건 없음: 켜진 방향으로 진입
            return "Buy" if st["long"] else "Sell" if st["short"] else None
        if not Bot.in_band(st, chg) or chg == 0:   # 변동 0 은 양전도 음전도 아님 (장 마감 중 주식 선물 등)
            return None
        up = chg > 0
        long = up if st["mode"] == "trend" else not up
        if long and st["long"]:
            return "Buy"
        if not long and st["short"]:
            return "Sell"
        return None

    # ---------- 포지션 ----------
    def open_positions(self):
        if CFG["dry_run"]:
            return dict(self.sim)
        out, cursor = {}, ""
        for _ in range(20):   # 한 페이지 최대 200개. 끝까지 읽어야 뒷 페이지 포지션을 "사라짐"으로 오판하지 않음
            r = session.get_positions(category=CAT, settleCoin="USDT", limit=200, cursor=cursor)["result"]
            for p in r["list"]:
                if float(p["size"]) > 0:
                    out[p["symbol"]] = dict(side=p["side"], size=p["size"], entry=float(p["avgPrice"]),
                                            tp=p.get("takeProfit") or "", sl=p.get("stopLoss") or "", upl=float(p.get("unrealisedPnl") or 0),
                                            opened=self.opened_at.get(p["symbol"]) or int(p.get("updatedTime") or p.get("createdTime") or 0) / 1000)
            cursor = r.get("nextPageCursor") or ""
            if not cursor:
                break
        return out

    def tp_orders(self):
        """symbol -> {id, price, qty}: 걸려 있는 reduce-only 지정가(익절) 주문."""
        if CFG["dry_run"]:
            return {}
        out, cursor = {}, ""
        for _ in range(20):
            r = session.get_open_orders(category=CAT, settleCoin="USDT", limit=50, cursor=cursor)["result"]
            for o in r["list"]:
                if o.get("reduceOnly") and o.get("orderType") == "Limit":
                    out[o["symbol"]] = dict(id=o["orderId"], price=float(o["price"]), qty=o["qty"])
            cursor = r.get("nextPageCursor") or ""
            if not cursor:
                break
        return out

    # 전략 기록을 잃은 포지션 복구 규칙: (전략 id, 대상 심볼 집합 또는 None=전체, 진입 시각 범위 UTC epoch)
    RECOVER_RULES = [("E", "always", 1797508080, 1797508170)]   # 2026-12-17 11:48:00~11:49:30 E 1회 매수

    def recover_owner(self, s, pos):
        for sid, scope, t0, t1 in self.RECOVER_RULES:
            if scope == "always" and s not in CFG["always"]:
                continue
            if pos.get("opened") and t0 <= pos["opened"] <= t1:
                return sid
        return None

    def after_loss(self, s, why):
        """손절 뒤에는 같은 종목을 LOSS_COOLDOWN_MIN 동안 쉰다 (급등락 중 연속 손절 방지)."""
        if CFG["loss_cooldown_sec"] > 0:
            self.cooldown[s] = max(self.cooldown.get(s, 0), time.time() + CFG["loss_cooldown_sec"])
            log.info("%s 손절(%s) → %d분간 재진입 금지", s, why, CFG["loss_cooldown_sec"] // 60)

    def last_closed_pnl(self, s):
        """(실현손익, 청산 시각 epoch초) 또는 (None, None)."""
        try:
            rows = session.get_closed_pnl(category=CAT, symbol=s, limit=1)["result"]["list"]
            if not rows:
                return None, None
            return float(rows[0]["closedPnl"]), int(rows[0].get("updatedTime") or rows[0].get("createdTime") or 0) / 1000 or None
        except Exception:
            return None, None

    def cancel_orders(self, s):
        try:
            session.cancel_all_orders(category=CAT, symbol=s)
        except Exception as e:
            log.warning("%s 주문 취소 실패: %s", s, str(e)[:120])

    def daily_pnl(self):
        today = datetime.now(timezone.utc).date().isoformat()
        if CFG["dry_run"]:
            return self.sim_pnl.get(today, 0.0)
        start = int(datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)
        total, cursor = 0.0, ""
        for _ in range(30):   # 하루 100건 넘을 수 있으니 끝까지 읽음
            r = session.get_closed_pnl(category=CAT, startTime=start, limit=100, cursor=cursor)["result"]
            total += sum(float(x["closedPnl"]) for x in r["list"])
            cursor = r.get("nextPageCursor") or ""
            if not cursor:
                break
        return total

    def last_price(self, s):
        try:
            row = session.get_tickers(category=CAT, symbol=s)["result"]["list"][0]
            return float(row["lastPrice"]) if row["symbol"] == s else None
        except Exception:
            return None

    @staticmethod
    def sl_stale(pos, sl, tick):
        """거래소에 손절이 없거나, 설정이 바뀌어 현재 기준과 다르면 True."""
        if not pos["sl"]:
            return True
        try:
            return abs(float(pos["sl"]) - float(sl)) > float(tick) * 1.5
        except (TypeError, ValueError):
            return True

    @staticmethod
    def crossed(side, px, tp, sl):
        """현재가가 익절/손절 가격을 이미 넘었으면 '익절'/'손절', 아니면 None."""
        tp, sl = float(tp), float(sl)
        if side == "Buy":
            return "익절" if px >= tp else "손절" if px <= sl else None
        return "익절" if px <= tp else "손절" if px >= sl else None

    def tp_sl_prices(self, side, entry, tick, sid=None):
        """익절·손절 가격. 전략(sid)에 개별 설정이 있으면 그 값, 없으면 공통값."""
        st = STRAT_BY_ID.get(sid or "")
        tp_gross, sl_pct = (st["tp_gross"], st["sl"]) if st else (CFG["tp_gross"], CFG["sl"])
        if side == "Buy":
            tp, sl = entry * (1 + tp_gross), entry * (1 - sl_pct)
        else:
            tp, sl = entry * (1 - tp_gross), entry * (1 + sl_pct)
        return q(tp, tick), q(sl, tick)

    def enter(self, s, side, px, reason, st=None):
        st = st or STRATS[0]
        inst = self.inst[s]
        qty = q(st["order"] / px, inst["qty_step"])
        if float(qty) < float(inst["min_qty"]) or float(qty) * px < inst["min_notional"]:
            log.warning("%s 최소 수량 미달 (qty=%s) - 다음 갱신까지 제외", s, qty)
            self.skip.add(s)
            return
        tag = "(DRY_RUN)" if CFG["dry_run"] else ""
        log.info("진입 %s %s qty=%s @ %s [%s %s] %s", "롱" if side == "Buy" else "숏", s, qty, px, st["id"], reason, tag)
        self.cooldown[s] = time.time() + CFG["cooldown_sec"]
        self.owner[s] = st["id"]
        self.opened_at[s] = time.time()
        if st["rearm"]:
            self.disarmed[f"{st['id']}:{s}"] = True
        if CFG["dry_run"]:
            tp, sl = self.tp_sl_prices(side, px, inst["tick"], st["id"])
            self.sim[s] = dict(side=side, size=qty, entry=px, tp=tp, sl=sl, opened=time.time())
            self.save_state()
            return
        try:
            lev = str(st.get("leverage") or 1)
            session.set_leverage(category=CAT, symbol=s, buyLeverage=lev, sellLeverage=lev)
        except Exception as e:  # 이미 같은 배수면 110043 "leverage not modified"
            if "110043" not in str(e):
                log.warning("%s 레버리지 설정 실패: %s", s, e)
        r = session.place_order(category=CAT, symbol=s, side=side, orderType="Market", qty=qty, positionIdx=0)
        log.info("주문 응답: %s", r.get("retMsg"))
        self.save_state()
        time.sleep(0.5)   # 포지션 반영 대기 (TP/SL 이 안 잡히면 다음 틱에 다시 시도)
        self.protect(s, orders={})

    def protect(self, s, pos=None, px=None, orders=None):
        """진입가 확정 후: 손절은 거래소 스탑, 익절은 지정가 reduce-only 주문. 이미 넘었으면 즉시 시장가 청산."""
        pos = pos or self.open_positions().get(s)
        if not pos:
            log.warning("%s 포지션 조회 실패 - 다음 루프에서 재시도", s)
            return
        tp, sl = self.tp_sl_prices(pos["side"], pos["entry"], self.inst[s]["tick"], self.owner.get(s))
        px = px or self.last_price(s)
        hit = self.crossed(pos["side"], px, tp, sl) if px else None
        if hit:
            return self.close(s, pos, px, f"{hit} - 가격이 이미 목표 통과, 즉시 청산")
        if self.sl_stale(pos, sl, self.inst[s]["tick"]):
            try:
                session.set_trading_stop(category=CAT, symbol=s, positionIdx=0, tpslMode="Full",
                                         stopLoss=sl, slTriggerBy="LastPrice")
                log.info("손절 등록 %s 진입 %s → 손절 %s%s", s, pos["entry"], sl, f" (기존 {pos['sl']} 갱신)" if pos["sl"] else "")
            except Exception as e:
                log.warning("%s 손절 등록 실패 (%s) - 봇이 직접 감시", s, str(e)[:120])
        orders = self.tp_orders() if orders is None else orders
        if s in orders and abs(orders[s]["price"] / float(tp) - 1) > 0.0005:
            try:
                session.cancel_order(category=CAT, symbol=s, orderId=orders[s]["id"])
                log.info("%s 익절 지정가 %s → %s 로 교체", s, orders[s]["price"], tp)
                orders.pop(s, None)
            except Exception as e:
                log.warning("%s 익절 주문 취소 실패 (%s)", s, str(e)[:120])
        if s not in orders:
            try:
                r = session.place_order(category=CAT, symbol=s, side="Sell" if pos["side"] == "Buy" else "Buy",
                                        orderType="Limit", price=tp, qty=pos["size"], reduceOnly=True,
                                        timeInForce="GTC", positionIdx=0)
                log.info("익절 지정가 등록 %s 진입 %s → 익절 %s (%s)", s, pos["entry"], tp, r.get("retMsg"))
            except Exception as e:
                log.warning("%s 익절 지정가 등록 실패 (%s) - 봇이 직접 감시", s, str(e)[:120])

    def close(self, s, pos, px, reason):
        side = "Sell" if pos["side"] == "Buy" else "Buy"
        pnl = (px - pos["entry"]) * float(pos["size"]) * (1 if pos["side"] == "Buy" else -1)
        pnl -= 2 * CFG["taker_fee"] * px * float(pos["size"])
        sid = self.owner.pop(s, "?")
        self.opened_at.pop(s, None)
        log.info("청산(%s) [%s] %s %s @ %s 손익≈%.3f USDT %s", reason, sid, s, pos["side"], px, pnl,
                 "(DRY_RUN)" if CFG["dry_run"] else "")
        self.closed_tags.append(dict(s=s, sid=sid, t=time.time()))
        if CFG["dry_run"]:
            today = datetime.now(timezone.utc).date().isoformat()
            self.sim_pnl[today] = self.sim_pnl.get(today, 0.0) + pnl
            self.sim.pop(s, None)
        else:
            self.cancel_orders(s)
            r = session.place_order(category=CAT, symbol=s, side=side, orderType="Market", qty=pos["size"],
                                    reduceOnly=True, positionIdx=0)
            log.info("청산 응답: %s", r.get("retMsg"))
        self.cooldown[s] = time.time() + CFG["cooldown_sec"]
        if "손절" in reason or pnl < 0:
            self.after_loss(s, reason)
        self.save_state()

    def equity(self):
        """계좌 총자산 USDT (60초 캐시). 조회 실패 시 이전 값."""
        if CFG["dry_run"]:
            return envf("DRY_EQUITY_USDT", 1000)
        t, v = self._equity
        if time.time() - t < 60:
            return v
        try:
            r = session.get_wallet_balance(accountType="UNIFIED")["result"]["list"][0]
            v = float(r.get("totalEquity") or 0)
            self._equity = (time.time(), v)
        except Exception as e:
            log.warning("자산 조회 실패 (%s) - 이전 값 %.1f 사용", str(e)[:80], v)
        return v

    def close_all(self, positions, prices, reason):
        for s, pos in list(positions.items()):
            px = prices.get(s)
            if px is None or (not CFG["dry_run"] and s not in self.inst):
                continue
            try:
                self.close(s, pos, px, reason)
            except Exception as e:
                log.warning("%s 청산 실패: %s", s, str(e)[:120])

    @staticmethod
    def next_utc_midnight(now):
        d = datetime.fromtimestamp(now, timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        return d.timestamp() + 86400

    # ---------- 루프 ----------
    def step(self):
        tick = None
        if time.time() - self.universe_at > 3600:
            tick = self.refresh_universe()
        prices = self.update_prices(tick)
        now = time.time()
        positions = self.open_positions()
        orders = self.tp_orders()

        # 포지션이 없어진 종목에 남은 익절 지정가 주문은 취소
        for s in [s for s in orders if s not in positions]:
            log.info("%s 포지션 없음 - 남은 익절 주문 취소", s)
            self.cancel_orders(s)
            orders.pop(s, None)

        # 포지션 소유 전략 정리: 거래소 TP/SL 로 사라진 포지션은 청산 기록에 남기고, 출처 모를 포지션은 '?' 로 표시
        for s in [s for s in self.owner if s not in positions]:
            sid = self.owner.pop(s)
            self.opened_at.pop(s, None)
            pnl, t_closed = (None, None) if CFG["dry_run"] else self.last_closed_pnl(s)
            # 청산 시각은 거래소 기록을 쓴다: 한 틱이 길어져 늦게 알아채도 대시보드가 전략을 제대로 붙이게
            self.closed_tags.append(dict(s=s, sid=sid, t=t_closed or now))
            log.info("청산 확인(거래소) [%s] %s 손익 %s", sid, s, "?" if pnl is None else f"{pnl:+.3f}")
            if pnl is not None and pnl < 0:
                self.after_loss(s, "거래소 스탑")
            self.save_state()
        for s in positions:
            if self.owner.get(s, "?") == "?":
                recovered = self.recover_owner(s, positions[s])
                if recovered:
                    if self.owner.get(s) != recovered:
                        self.owner[s] = recovered
                        log.info("포지션 %s 의 전략 기록 복구 → %s", s, recovered)
                        self.save_state()
                    continue
                self.owner[s] = "?"
                if s not in self.unknown_warned:
                    self.unknown_warned.add(s)
                    log.info("기존 포지션 %s 발견 (전략 미상) - TP/SL 감시만 하고 슬롯에는 포함 안 함", s)

        # 보유 포지션 관리
        for s, pos in positions.items():
            px = prices.get(s)
            if px is None:
                continue
            if CFG["dry_run"]:
                hit = (pos["side"] == "Buy" and (px >= float(pos["tp"]) or px <= float(pos["sl"]))) or \
                      (pos["side"] == "Sell" and (px <= float(pos["tp"]) or px >= float(pos["sl"])))
                if hit:
                    self.close(s, pos, px, "익절" if (px >= float(pos["tp"])) == (pos["side"] == "Buy") else "손절")
                    continue
            else:
                if s not in self.inst:
                    continue
                tp, sl = self.tp_sl_prices(pos["side"], pos["entry"], self.inst[s]["tick"], self.owner.get(s))
                hit = self.crossed(pos["side"], px, tp, sl)
                if hit == "손절":
                    self.close(s, pos, px, "손절(봇 직접)")
                    continue
                if hit == "익절":
                    # 지정가 익절이 걸려 있으면 체결을 기다리되, 익절가를 한참 지나쳐도 안 팔렸으면 시장가로 정리
                    over = (px / float(tp) - 1) * (1 if pos["side"] == "Buy" else -1)
                    if s not in orders or over >= CFG["tp_overshoot"]:
                        self.close(s, pos, px, "익절(봇 직접)")
                        continue
                tp_stale = s in orders and abs(orders[s]["price"] / float(tp) - 1) > 0.0005
                if self.sl_stale(pos, sl, self.inst[s]["tick"]) or s not in orders or tp_stale:
                    self.protect(s, pos, px, orders)
            if CFG["max_hold_sec"] > 0 and pos["opened"] and now - pos["opened"] > CFG["max_hold_sec"]:
                self.close(s, pos, px, "보유시간 초과")

        # 포트폴리오 손절: 미실현 손실 합계가 자산의 N% 를 넘으면 전부 정리하고 UTC 자정까지 신규 진입 중단
        eq = self.equity() if (CFG["port_stop_pct"] > 0 or CFG["max_side_pct"] > 0) else 0.0
        if CFG["port_stop_pct"] > 0 and eq > 0 and positions:
            total_upl = sum(p.get("upl", 0.0) for p in positions.values())
            if total_upl <= -CFG["port_stop_pct"] / 100 * eq:
                self.halted_until = self.next_utc_midnight(now)
                log.warning("포트폴리오 손절 발동: 미실현 %.2f USDT (자산 %.1f 의 %.1f%%) - %d개 전부 청산, UTC 자정까지 신규 진입 중단",
                            total_upl, eq, total_upl / eq * 100, len(positions))
                self.close_all(positions, prices, "포트폴리오 손절")
                self.save_state()
                return
        if now < self.halted_until:
            if int(now) % 600 < CFG["poll_sec"]:
                log.warning("포트폴리오 손절 후 중단 중 - UTC 자정까지 신규 진입 없음")
            return
        # 롱·숏 각각 포지션 금액 한도 (계좌 자산 대비)
        room = {"Buy": float("inf"), "Sell": float("inf")}
        if CFG["max_side_pct"] > 0 and eq > 0:
            cap = CFG["max_side_pct"] / 100 * eq
            used = {"Buy": 0.0, "Sell": 0.0}
            for p in positions.values():
                used[p["side"]] = used.get(p["side"], 0.0) + p["entry"] * float(p["size"])
            room = {k: cap - used[k] for k in used}

        # 신규 진입
        if not CFG["entries"]:
            if int(now) % 1800 < CFG["poll_sec"]:
                log.info("NEW_ENTRIES=false - 신규 진입 중단 중, 보유 %d개만 관리", len(positions))
            return
        pnl = self.daily_pnl() if CFG["max_daily_loss"] > 0 else 0.0   # 한도 0 = 제한 없음
        if CFG["max_daily_loss"] > 0 and pnl <= -CFG["max_daily_loss"]:
            if int(now) % 600 < CFG["poll_sec"]:
                log.warning("일일 손실 한도 도달 (%.2f USDT) - 신규 진입 중단", pnl)
            return
        taken = set(positions)
        self.no_margin = False
        # 진입 순서를 매 틱 돌려가며 바꿈 (X→V→W, V→W→X, W→X→V …). 잔고가 모자랄 때 앞 전략만 계속 사고 뒤 전략이 굶는 것을 막음
        self.rotate = (getattr(self, "rotate", -1) + 1) % max(1, len(STRATS))
        order = STRATS[self.rotate:] + STRATS[:self.rotate]
        for st in order:
            if st["once"] and st["once_key"] in self.once_done:
                continue
            if self.no_margin:
                break
            held = sum(1 for s, sid in self.owner.items() if sid == st["id"] and s in positions)
            slots = st["max_pos"] - held if st["max_pos"] else 10 ** 6   # max_pos 0 = 제한 없음
            if st["once"] and st["mode"] == "any" and st["once_key"] not in self.once_done:
                # 1회성 '무조건 진입' 전략을 반대 방향으로 다시 실행할 때: 이 전략이 잡아 둔 반대 포지션을 먼저 정리하고 그 종목을 다시 진입
                want = "Buy" if st["long"] else "Sell"
                for s, pos in list(positions.items()):
                    if self.owner.get(s) == st["id"] and pos["side"] != want and s in prices and s in self.inst:
                        try:
                            self.close(s, pos, prices[s], f"방향 전환 ({st['id']} {'롱' if want == 'Buy' else '숏'}으로 재실행)")
                            self.cooldown.pop(s, None)
                            taken.discard(s)
                            positions.pop(s, None)
                        except Exception as e:
                            log.warning("%s 방향 전환 청산 실패: %s", s, str(e)[:120])
            top = None
            if st["top_mcap"]:
                if not self.mcap:
                    if int(now) % 300 < CFG["poll_sec"]:
                        log.warning("전략 %s: 시총 데이터가 아직 없음 - 받을 때까지 대기", st["id"])
                    continue   # 1회성이어도 소진하지 않음
                top = self.top_mcap_symbols(st["top_mcap"])
            cands = []
            for s in self.universe:
                if top is not None and s not in top:
                    continue
                chg = self.change(s, st["window"])
                if st["mode"] == "any" and chg is None:
                    chg = 0.0   # 가격 조건 없는 전략은 변동률 없이도 진입
                key = f"{st['id']}:{s}"
                if st["rearm"] and key in self.disarmed and not self.in_band(st, chg):
                    self.disarmed.pop(key, None)       # 신호가 꺼짐 → 다음 신호부터 재진입 허용
                if slots <= 0 or s in taken or s in self.skip or s in self.blocked or self.cooldown.get(s, 0) > now:
                    continue
                if st["rearm"] and key in self.disarmed:
                    continue
                if st["only_always"] and s not in CFG["always"]:
                    continue
                if st["coins_only"] and s in CFG["always"]:
                    continue   # 코인만: 주식·상품(ALWAYS_SYMBOLS) 제외
                if st["tickers"] and self.underlying.get(s, s[:-4]) not in st["tickers"] and s[:-4] not in st["tickers"]:
                    continue   # 지정 티커 목록 밖
                if st["min_mcap"] and s not in CFG["always"] and self.market_cap_usd(s) < st["min_mcap"]:
                    continue   # 시총 미달 (시총 데이터가 없으면 코인은 모두 제외, 주식·상품은 면제)
                if st["min_turnover"] and s not in CFG["always"] and self.turnover.get(s, 0.0) < st["min_turnover"]:
                    continue   # 전략별 거래대금 하한 미달
                side = self.signal(st, chg)
                if side and self.spread.get(s, 0.0) > st["max_spread"]:
                    if st["once"]:
                        log.info("%s 스프레드 %.2f%% > %.2f%% - 건너뜀 (1회성 전략 %s)", s, self.spread.get(s, 0.0) * 100, st["max_spread"] * 100, st["id"])
                    continue   # 호가가 얇은 종목은 미끄러짐이 커서 건너뜀
                if side and room[side] < st["order"]:
                    continue   # 그 방향 노출 한도 도달
                if side:
                    cands.append((abs(chg), s, side, chg))
            cands.sort(reverse=True)
            if st["once"] and self.universe:
                self.once_done.add(st["once_key"])
                self.save_state()
                log.info("전략 %s 1회 실행: 조건 충족 %d개 → 진입 시도 %d개. 이후 새 진입 없음, 보유분만 관리", st["id"], len(cands), min(len(cands), max(0, slots)))
                if st["tickers"]:
                    have = {self.underlying.get(s, s[:-4]) for _, s, _, _ in cands} | {s[:-4] for _, s, _, _ in cands}
                    log.info("전략 %s 지정 %d종목 중 바이비트 선물 없음/제외 %d개: %s", st["id"], len(st["tickers"]), len(st["tickers"] - have),
                             ", ".join(sorted(st["tickers"] - have)) or "없음")
            for _, s, side, chg in cands[:max(0, slots)]:
                if room[side] < st["order"]:
                    continue
                taken.add(s)
                try:
                    self.enter(s, side, prices[s], f"{st['name']} {chg:+.2%}", st)
                    room[side] -= st["order"]
                except Exception as e:
                    msg = str(e)
                    if "110132" in msg or "region" in msg.lower():
                        self.blocked.add(s)
                        self.owner.pop(s, None)
                        self.opened_at.pop(s, None)
                        self.save_state()
                        log.warning("%s 는 이 지역에서 거래 불가 (거래소 거부) - 영구 제외 (총 %d개)", s, len(self.blocked))
                    elif "110007" in msg or "not enough" in msg.lower() or "insufficient" in msg.lower():
                        self.owner.pop(s, None)
                        self.opened_at.pop(s, None)
                        self.no_margin = True
                        if int(now) % 300 < CFG["poll_sec"]:
                            log.warning("주문 가능 잔고 부족 (%s) - 이번 틱 신규 진입 중단", s)
                        break
                    else:
                        log.warning("%s 진입 실패: %s", s, msg[:200])

    def run(self):
        log.info("시작: %s 선물(1배), DRY_RUN=%s, 종목당 %.0f / 총 %.0f USDT (최대 %d개), "
                 "기준 ±%.1f%%/%d분, 익절 순 %.2f%% (지정가, 총 %.3f%%), 손절 %.2f%%",
                 "테스트넷" if CFG["testnet"] else "★실전★", CFG["dry_run"], CFG["order_usdt"],
                 CFG["total_usdt"], CFG["max_pos"] or 999, CFG["move_pct"] * 100, CFG["window_sec"] // 60,
                 CFG["tp_net"] * 100, CFG["tp_gross"] * 100, CFG["sl"] * 100)
        log.info("감시: %s, 재진입 대기 %d분 (손절 후 %d분), 최대 스프레드 %.2f%%, 보유시간 제한 %s",
                 "전 종목" if CFG["top_n"] == 0 else f"상위 {CFG['top_n']}개", CFG["cooldown_sec"] // 60,
                 CFG["loss_cooldown_sec"] // 60, CFG["max_spread"] * 100,
                 "없음" if CFG["max_hold_sec"] == 0 else f"{CFG['max_hold_sec'] // 60}분")
        for st in STRATS:
            log.info("전략 %s %s: %s %s%s%% → %s, 종목당 %.0f USDT (%s), 익절 %g%% 손절 %g%%%s%s%s", st["id"], st["name"],
                     "24시간" if st["window"] >= 86400 else f"{st['window']}초", self.sign_text(st), self.pct_text(st),
                     self.dir_text(st), st["order"], f"총 {st['total']:.0f} USDT, 최대 {st['max_pos']}개" if st["max_pos"] else "보유 개수 제한 없음",
                     st["tp_net"] * 100, st["sl"] * 100,
                     " [주식·상품만]" if st["only_always"] else (" [코인만]" if st["coins_only"] else ""),
                     f" [시총 {self.mcap_text(st['min_mcap'])} 이상, 주식·상품 면제]" if st["min_mcap"] else "",
                     " (신호 재점등 시 재진입)" if st["rearm"] else "")
        log.info("위험 관리: 거래대금 하한 %.0fM USDT, 방향별 노출 한도 %s, 포트폴리오 손절 %s, 일일 손실 한도 %s",
                 CFG["min_turnover"] / 1e6, f"자산의 {CFG['max_side_pct']:g}%" if CFG["max_side_pct"] > 0 else "없음",
                 f"미실현 -{CFG['port_stop_pct']:g}%" if CFG["port_stop_pct"] > 0 else "없음",
                 f"{CFG['max_daily_loss']:.0f} USDT" if CFG["max_daily_loss"] > 0 else "없음")
        if not CFG["entries"]:
            log.warning("NEW_ENTRIES=false: 신규 진입 중단. 보유 포지션의 익절·손절만 관리합니다")
        self.save_state()   # 전략 정보를 대시보드가 바로 읽을 수 있게 시작 즉시 기록

        def on_term(signum, frame):   # 재시작(systemd SIGTERM) 때 가격 기록을 남기고 종료
            log.info("종료 신호 %d - 가격 기록 저장 후 종료", signum)
            self.save_hist()
            raise SystemExit(0)
        signal.signal(signal.SIGTERM, on_term)
        signal.signal(signal.SIGINT, on_term)
        while True:
            t0 = time.time()
            try:
                self.step()
            except Exception:
                log.exception("오류 - 계속 진행")
            if time.time() - self.hist_saved >= 60:   # 강제 종료에 대비해 1분마다도 저장
                self.save_hist()
            time.sleep(max(1, CFG["poll_sec"] - (time.time() - t0)))


if __name__ == "__main__":
    Bot().run()
