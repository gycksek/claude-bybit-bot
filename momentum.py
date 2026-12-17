"""Bybit USDT 무기한선물 급등/급락 추격 초단타 봇 (1배).

- 감시: 모든 USDT 무기한 (TOP_N/MIN_TURNOVER_USDT 로 좁힐 수 있음, 1시간마다 갱신)
- 진입: 5분 전 대비 +2% 이상 → 롱, -2% 이상 → 숏 (종목당 ORDER_USDT, 동시 최대 TOTAL_USDT/ORDER_USDT 개)
- 청산: 거래소 TP/SL 만 (익절 = 순익 TP_NET_PCT + 왕복 수수료, 손절 = SL_PCT). MAX_HOLD_MIN>0 이면 시간 초과 시 시장가 정리
- 안전: 일일 실현손실 한도, 서버 재시작 시 거래소 포지션 기준으로 복구 (COOLDOWN_MIN>0 이면 재진입 대기)
"""
import json
import logging
import os
import time
from collections import deque
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN
from logging.handlers import RotatingFileHandler

from dotenv import load_dotenv
from pybit.unified_trading import HTTP

load_dotenv()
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
    max_hold_sec=int(envf("MAX_HOLD_MIN", 0) * 60),      # 0 = 제한 없음
    cooldown_sec=int(envf("COOLDOWN_MIN", 0) * 60),      # 0 = 바로 재진입
    max_daily_loss=envf("MAX_DAILY_LOSS_USDT", 50),
    top_n=int(envf("TOP_N", 0)),                          # 0 = 전 종목
    min_turnover=envf("MIN_TURNOVER_USDT", 0),
    poll_sec=int(envf("POLL_SEC", 10)),
    allow_long=env_bool("ALLOW_LONG", True),
    allow_short=env_bool("ALLOW_SHORT", True),
)
CFG["tp_gross"] = CFG["tp_net"] + 2 * CFG["taker_fee"]
CFG["max_pos"] = max(1, int(CFG["total_usdt"] // CFG["order_usdt"]))
STATE_FILE = "momentum_state.json"
CAT = "linear"

session = HTTP(testnet=CFG["testnet"], api_key=os.getenv("BYBIT_API_KEY"),
               api_secret=os.getenv("BYBIT_API_SECRET"), recv_window=10000)


def q(x, step):
    """step 단위로 내림 (Decimal 문자열 반환)."""
    step = Decimal(str(step))
    return str((Decimal(str(x)) / step).to_integral_value(ROUND_DOWN) * step)


class Bot:
    def __init__(self):
        self.universe = []          # 감시 심볼
        self.inst = {}              # symbol -> {qty_step, min_qty, tick, min_notional}
        self.hist = {}              # symbol -> deque[(ts, price)]
        self.cooldown = {}          # symbol -> 재진입 가능 시각
        self.skip = set()           # 최소수량 미달 등으로 제외한 심볼
        self.sim = {}               # DRY_RUN 가상 포지션 symbol -> dict
        self.sim_pnl = {}           # DRY_RUN 일별 손익 {date: pnl}
        self.universe_at = 0
        self.load_state()

    # ---------- 상태 ----------
    def load_state(self):
        if os.path.exists(STATE_FILE):
            with open(STATE_FILE, encoding="utf-8") as f:
                st = json.load(f)
            self.cooldown = st.get("cooldown", {})
            self.sim = st.get("sim", {})
            self.sim_pnl = st.get("sim_pnl", {})
            log.info("상태 복원: 쿨다운 %d개, 가상포지션 %d개", len(self.cooldown), len(self.sim))

    def save_state(self):
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(dict(cooldown=self.cooldown, sim=self.sim, sim_pnl=self.sim_pnl), f)
        os.replace(tmp, STATE_FILE)

    # ---------- 시장 데이터 ----------
    def refresh_universe(self):
        tick = session.get_tickers(category=CAT)["result"]["list"]
        rows = [t for t in tick if t["symbol"].endswith("USDT") and "-" not in t["symbol"]
                and float(t.get("turnover24h") or 0) >= CFG["min_turnover"]]
        rows.sort(key=lambda t: -float(t["turnover24h"]))
        if CFG["top_n"] > 0:
            rows = rows[: CFG["top_n"]]
        self.universe = [t["symbol"] for t in rows]
        info, cursor = [], ""
        while True:
            r = session.get_instruments_info(category=CAT, limit=1000, cursor=cursor)["result"]
            info += r["list"]
            cursor = r.get("nextPageCursor") or ""
            if not cursor:
                break
        self.skip = set()
        for i in info:
            if i["symbol"] in self.universe:
                lf, pf = i["lotSizeFilter"], i["priceFilter"]
                self.inst[i["symbol"]] = dict(qty_step=lf["qtyStep"], min_qty=lf["minOrderQty"],
                                              tick=pf["tickSize"],
                                              min_notional=float(lf.get("minNotionalValue") or 5))
        self.universe = [s for s in self.universe if s in self.inst]
        self.universe_at = time.time()
        log.info("감시 종목 %d개 갱신: %s ...", len(self.universe), ", ".join(self.universe[:8]))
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
                d = self.hist.setdefault(s, deque())
                d.append((now, p))
                while d and d[0][0] < now - CFG["window_sec"] - 60:
                    d.popleft()
        return prices

    def change_5m(self, s):
        """window_sec 이전 가격 대비 변동률. 데이터 부족하면 None."""
        d = self.hist.get(s)
        if not d:
            return None
        now, last = d[-1]
        ref = None
        for ts, p in d:
            if ts <= now - CFG["window_sec"]:
                ref = p
            else:
                break
        if ref is None:
            return None
        return last / ref - 1

    # ---------- 포지션 ----------
    def open_positions(self):
        if CFG["dry_run"]:
            return dict(self.sim)
        out = {}
        res = session.get_positions(category=CAT, settleCoin="USDT")["result"]["list"]
        for p in res:
            if float(p["size"]) > 0:
                out[p["symbol"]] = dict(side=p["side"], size=p["size"], entry=float(p["avgPrice"]),
                                        tp=p.get("takeProfit") or "", sl=p.get("stopLoss") or "",
                                        opened=int(p.get("createdTime") or p.get("updatedTime") or 0) / 1000)
        return out

    def daily_pnl(self):
        today = datetime.now(timezone.utc).date().isoformat()
        if CFG["dry_run"]:
            return self.sim_pnl.get(today, 0.0)
        start = int(datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)
        res = session.get_closed_pnl(category=CAT, startTime=start, limit=100)["result"]["list"]
        return sum(float(r["closedPnl"]) for r in res)

    def last_price(self, s):
        try:
            row = session.get_tickers(category=CAT, symbol=s)["result"]["list"][0]
            return float(row["lastPrice"]) if row["symbol"] == s else None
        except Exception:
            return None

    @staticmethod
    def crossed(side, px, tp, sl):
        """현재가가 익절/손절 가격을 이미 넘었으면 '익절'/'손절', 아니면 None."""
        tp, sl = float(tp), float(sl)
        if side == "Buy":
            return "익절" if px >= tp else "손절" if px <= sl else None
        return "익절" if px <= tp else "손절" if px >= sl else None

    def tp_sl_prices(self, side, entry, tick):
        if side == "Buy":
            tp, sl = entry * (1 + CFG["tp_gross"]), entry * (1 - CFG["sl"])
        else:
            tp, sl = entry * (1 - CFG["tp_gross"]), entry * (1 + CFG["sl"])
        return q(tp, tick), q(sl, tick)

    def enter(self, s, side, px, reason):
        inst = self.inst[s]
        qty = q(CFG["order_usdt"] / px, inst["qty_step"])
        if float(qty) < float(inst["min_qty"]) or float(qty) * px < inst["min_notional"]:
            log.warning("%s 최소 수량 미달 (qty=%s) - 다음 갱신까지 제외", s, qty)
            self.skip.add(s)
            return
        tag = "(DRY_RUN)" if CFG["dry_run"] else ""
        log.info("진입 %s %s qty=%s @ %s [%s] %s", "롱" if side == "Buy" else "숏", s, qty, px, reason, tag)
        self.cooldown[s] = time.time() + CFG["cooldown_sec"]
        if CFG["dry_run"]:
            tp, sl = self.tp_sl_prices(side, px, inst["tick"])
            self.sim[s] = dict(side=side, size=qty, entry=px, tp=tp, sl=sl, opened=time.time())
            self.save_state()
            return
        try:
            session.set_leverage(category=CAT, symbol=s, buyLeverage="1", sellLeverage="1")
        except Exception as e:  # 이미 1배면 110043 "leverage not modified"
            if "110043" not in str(e):
                log.warning("%s 레버리지 설정 실패: %s", s, e)
        r = session.place_order(category=CAT, symbol=s, side=side, orderType="Market", qty=qty, positionIdx=0)
        log.info("주문 응답: %s", r.get("retMsg"))
        self.save_state()
        time.sleep(1.5)
        self.protect(s)

    def protect(self, s, pos=None, px=None):
        """거래소에 TP/SL 등록 (진입가 확정 후). 가격이 이미 익절/손절을 넘었으면 즉시 시장가 청산."""
        pos = pos or self.open_positions().get(s)
        if not pos:
            log.warning("%s 포지션 조회 실패 - 다음 루프에서 재시도", s)
            return
        tp, sl = self.tp_sl_prices(pos["side"], pos["entry"], self.inst[s]["tick"])
        px = px or self.last_price(s)
        hit = self.crossed(pos["side"], px, tp, sl) if px else None
        if hit:
            return self.close(s, pos, px, f"{hit} - 가격이 이미 목표 통과, 즉시 청산")
        try:
            r = session.set_trading_stop(category=CAT, symbol=s, positionIdx=0, tpslMode="Full",
                                         takeProfit=tp, stopLoss=sl, tpTriggerBy="LastPrice", slTriggerBy="LastPrice")
            log.info("TP/SL 등록 %s 진입 %s → 익절 %s 손절 %s (%s)", s, pos["entry"], tp, sl, r.get("retMsg"))
        except Exception as e:
            log.warning("%s TP/SL 등록 실패 (%s) - 손절만 등록 시도, 익절은 봇이 직접 감시", s, str(e)[:120])
            try:
                session.set_trading_stop(category=CAT, symbol=s, positionIdx=0, tpslMode="Full",
                                         stopLoss=sl, slTriggerBy="LastPrice")
            except Exception as e2:
                log.warning("%s 손절 등록도 실패 (%s) - 봇이 직접 감시", s, str(e2)[:120])

    def close(self, s, pos, px, reason):
        side = "Sell" if pos["side"] == "Buy" else "Buy"
        pnl = (px - pos["entry"]) * float(pos["size"]) * (1 if pos["side"] == "Buy" else -1)
        pnl -= 2 * CFG["taker_fee"] * px * float(pos["size"])
        log.info("청산(%s) %s %s @ %s 손익≈%.3f USDT %s", reason, s, pos["side"], px, pnl,
                 "(DRY_RUN)" if CFG["dry_run"] else "")
        if CFG["dry_run"]:
            today = datetime.now(timezone.utc).date().isoformat()
            self.sim_pnl[today] = self.sim_pnl.get(today, 0.0) + pnl
            self.sim.pop(s, None)
        else:
            r = session.place_order(category=CAT, symbol=s, side=side, orderType="Market", qty=pos["size"],
                                    reduceOnly=True, positionIdx=0)
            log.info("청산 응답: %s", r.get("retMsg"))
        self.cooldown[s] = time.time() + CFG["cooldown_sec"]
        self.save_state()

    # ---------- 루프 ----------
    def step(self):
        tick = None
        if time.time() - self.universe_at > 3600:
            tick = self.refresh_universe()
        prices = self.update_prices(tick)
        now = time.time()
        positions = self.open_positions()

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
                tp, sl = self.tp_sl_prices(pos["side"], pos["entry"], self.inst[s]["tick"]) if s in self.inst else (pos["tp"], pos["sl"])
                hit = self.crossed(pos["side"], px, tp, sl) if tp and sl else None
                if hit:
                    self.close(s, pos, px, f"{hit}(봇 직접)")
                    continue
                if not pos["tp"] or not pos["sl"]:
                    self.protect(s, pos, px)
            if CFG["max_hold_sec"] > 0 and pos["opened"] and now - pos["opened"] > CFG["max_hold_sec"]:
                self.close(s, pos, px, "보유시간 초과")

        # 신규 진입
        pnl = self.daily_pnl()
        if pnl <= -CFG["max_daily_loss"]:
            if int(now) % 600 < CFG["poll_sec"]:
                log.warning("일일 손실 한도 도달 (%.2f USDT) - 신규 진입 중단", pnl)
            return
        slots = CFG["max_pos"] - len(positions)
        if slots <= 0:
            return
        cands = []
        for s in self.universe:
            if s in positions or s in self.skip or self.cooldown.get(s, 0) > now:
                continue
            chg = self.change_5m(s)
            if chg is None:
                continue
            if chg >= CFG["move_pct"] and CFG["allow_long"]:
                cands.append((abs(chg), s, "Buy", chg))
            elif chg <= -CFG["move_pct"] and CFG["allow_short"]:
                cands.append((abs(chg), s, "Sell", chg))
        cands.sort(reverse=True)
        for _, s, side, chg in cands[:slots]:
            self.enter(s, side, prices[s], f"5분 {chg:+.2%}")

    def run(self):
        log.info("시작: %s 선물(1배), DRY_RUN=%s, 종목당 %.0f / 총 %.0f USDT (최대 %d개), "
                 "기준 ±%.1f%%/%d분, 익절 순 %.2f%% (총 %.3f%%), 손절 %.2f%%",
                 "테스트넷" if CFG["testnet"] else "★실전★", CFG["dry_run"], CFG["order_usdt"],
                 CFG["total_usdt"], CFG["max_pos"], CFG["move_pct"] * 100, CFG["window_sec"] // 60,
                 CFG["tp_net"] * 100, CFG["tp_gross"] * 100, CFG["sl"] * 100)
        log.info("감시: %s, 재진입 대기 %d분, 보유시간 제한 %s", "전 종목" if CFG["top_n"] == 0 else f"상위 {CFG['top_n']}개",
                 CFG["cooldown_sec"] // 60, "없음" if CFG["max_hold_sec"] == 0 else f"{CFG['max_hold_sec'] // 60}분")
        while True:
            t0 = time.time()
            try:
                self.step()
            except Exception:
                log.exception("오류 - 계속 진행")
            time.sleep(max(1, CFG["poll_sec"] - (time.time() - t0)))


if __name__ == "__main__":
    Bot().run()
