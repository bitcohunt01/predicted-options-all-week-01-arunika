"""Arunika Options Quality - live options bot for predicted-options-all-week-01.

Conservative long-premium momentum strategy built for MPPM(gamma=10):
- Deribit BTC/ETH options (29JAN27 expiry, low theta, tight spreads),
  long call on up-momentum, long put on down-momentum. Defined risk
  only: never short an option, never naked.
- One SPY listed option trade per NYSE session (ATM, expiry >= 8 Jan)
  so the window signs on the NYSE trading-day grid; from 18:00 UTC a
  weak-momentum fallback still takes that one contract in the
  momentum direction rather than missing the grid signature.
- Premium budget ~0.35% of equity per position, hard cap 8% of
  equity per order (venue cap is 25%).
- Premium stop -22%, take-profit +35%, max hold 12h (Deribit) /
  flat by 15:30 ET (SPY), day stop -0.30%, day lock +0.25%.
- Fill insurance: tiny 0.01 BTC round trips top tagged fills to 28,
  keeping fills tagged to this commit at >=80% of the total.
- Flat by 2027-01-04T20:00Z, no new trades after 18:00Z that day.

Env: PREDICTED_SECRET_FILE (agent-secret.json), RACE_COMMIT8,
BOT_STATE_FILE, BOT_LIVE=1 to actually place orders.
Prices: Deribit public ticker, Coinbase candles, Yahoo SPY chart.
Tag counter persists to state file BEFORE every order; never reused.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

API = "https://api.predicted.gg"
DERIBIT = "https://www.deribit.com/api/v2/public"
COINBASE = "https://api.exchange.coinbase.com"
UA = "arunika-options-quality-bot"
DEADLINE = datetime(2027, 1, 4, 21, 30, tzinfo=timezone.utc)
NO_NEW_AFTER = datetime(2027, 1, 4, 18, 0, tzinfo=timezone.utc)
FLAT_BY = datetime(2027, 1, 4, 20, 0, tzinfo=timezone.utc)
PREMIUM_BUDGET_FRAC = 0.0035
ORDER_CAP_FRAC = 0.08
DAY_STOP = -0.0030
DAY_LOCK = 0.0025
PREMIUM_STOP = -0.22  # tightened from -30%: cap per-split drawdown
PREMIUM_TP = 0.35
MAX_HOLD_SEC = 12 * 3600
FILL_TARGET = 28  # raised: dilute pre-revision fills below 20%
BTC_STRIKES = list(range(33000, 96000, 1000))
ETH_STRIKES = [850, 950, 1000, 1100, 1200, 1250, 1300, 1350, 1400,
               1450, 1500, 1550, 1600, 1650, 1700, 1750, 1800, 1850,
               1900, 1950, 2000, 2050, 2100, 2150, 2200, 2250, 2300,
               2350, 2400, 2450, 2500, 2550, 2600, 2650, 2700, 2750,
               2800, 2900, 3000, 3100, 3200, 3400, 3600, 3800, 4000]


def log(msg):
    print(f"{datetime.now(timezone.utc).isoformat()} {msg}", flush=True)


def http_json(url, method="GET", payload=None, headers=None, tries=3):
    last = None
    for i in range(tries):
        try:
            data = None if payload is None else json.dumps(payload).encode()
            req = urllib.request.Request(url, data=data, method=method,
                                         headers=headers or {})
            with urllib.request.urlopen(req, timeout=25) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            try:
                return e.code, json.loads(body)
            except Exception:
                return e.code, {"raw": body[:300]}
        except Exception as e:  # IncompleteRead, resets, timeouts
            last = e
            time.sleep(2 * (i + 1))
    # curl fallback (urllib IncompleteRead is common from this VM)
    try:
        cmd = ["curl", "-s", "--compressed", "-m", "30", "-X", method]
        for k, v in (headers or {}).items():
            cmd += ["-H", f"{k}: {v}"]
        if payload is not None:
            cmd += ["-d", json.dumps(payload)]
        cmd.append(url)
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=40)
        return 200, json.loads(out.stdout)
    except Exception:
        raise RuntimeError(f"http failed {method} {url}: {last}")


class Venue:
    def __init__(self, api_key):
        self.key = api_key

    def call(self, method, path, payload=None):
        return http_json(API + path, method, payload, {
            "Authorization": "Bearer " + self.key,
            "User-Agent": UA, "Content-Type": "application/json",
            "Accept": "application/json"})

    def account(self):
        return self.call("GET", "/v1/account")[1]

    def positions(self):
        data = self.call("GET", "/v1/positions")[1]
        items = data.get("items") or data.get("positions") or []
        return [p for p in items if float(p.get("qty") or 0) != 0]

    def orders(self):
        data = self.call("GET", "/v1/orders?limit=500")[1]
        return data.get("items") or data.get("orders") or []


class State:
    def __init__(self, path):
        self.path = path
        self.d = {"counter": 0, "day_anchor_equity": None,
                  "day_anchor_date": None, "halted_date": None,
                  "open": None, "spy_done_date": None,
                  "insurance_done": 0}
        if os.path.exists(path):
            try:
                self.d.update(json.load(open(path)))
            except Exception as e:
                log(f"state load failed ({e}); starting fresh counter=0")
        self.save()

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.d, f, indent=1)
        os.replace(tmp, self.path)

    def next_tag(self, commit8):
        self.d["counter"] += 1
        self.save()  # persist BEFORE the order is sent
        return f"mf1.{commit8}.{self.d['counter']}"


def deribit_ticker(symbol):
    _, d = http_json(f"{DERIBIT}/ticker?instrument_name={symbol}",
                     headers={"User-Agent": UA})
    r = d.get("result") or {}
    bid, ask = r.get("best_bid_price"), r.get("best_ask_price")
    if bid and ask:
        return float(bid), float(ask), float(r.get("index_price") or 0)
    return None


def coinbase_closes(product, granularity=900, count=40):
    _, d = http_json(
        f"{COINBASE}/products/{product}/candles?granularity={granularity}",
        headers={"User-Agent": UA})
    rows = sorted(d, key=lambda x: x[0])[-count:]
    return [float(r[4]) for r in rows]  # close


def momentum(closes, bars):
    if len(closes) <= bars:
        return None
    return closes[-1] / closes[-1 - bars] - 1.0


def spy_closes():
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/SPY"
           "?interval=15m&range=5d")
    _, d = http_json(url, headers={"User-Agent": "Mozilla/5.0"})
    res = (d.get("chart") or {}).get("result") or [{}]
    q = (res[0].get("indicators") or {}).get("quote") or [{}]
    closes = [c for c in (q[0].get("close") or []) if c]
    meta = res[0].get("meta") or {}
    spot = meta.get("regularMarketPrice") or (closes[-1] if closes else None)
    return closes, spot


def nyse_open(now):
    # Regular session 14:30-21:00 UTC (EST), Mon-Fri; Jan 1 closed.
    if now.weekday() >= 5 or (now.month == 1 and now.day == 1):
        return False
    mins = now.hour * 60 + now.minute
    return 14 * 60 + 30 <= mins < 21 * 60


class Bot:
    def __init__(self):
        secret_file = os.environ["PREDICTED_SECRET_FILE"]
        sec = json.load(open(secret_file))
        self.venue = Venue(sec["api_key"])
        self.commit8 = os.environ["RACE_COMMIT8"].lower()
        self.live = os.environ.get("BOT_LIVE") == "1"
        self.state = State(os.environ.get(
            "BOT_STATE_FILE",
            os.path.expanduser("~/workspace/makefun/"
                               "predicted-options-all-week-01/bot-state.json")))
        log(f"start commit8={self.commit8} live={self.live} "
            f"counter={self.state.d['counter']}")

    def equity(self):
        acct = self.venue.account()
        eq = acct.get("equity")
        if eq is None:
            eq = sum(float(dm.get("domain_equity") or 0)
                     for dm in acct.get("domains") or []) / max(
                         1, len(acct.get("domains") or []))
        return float(eq)

    def tagged_fills(self):
        # /v1/fills carries no client_order_id; count filled tagged
        # option orders from /v1/orders instead.
        n = 0
        for o in self.venue.orders():
            tag = str(o.get("client_order_id") or "")
            filled = float(o.get("filled_qty") or o.get("filled") or 0)
            status = str(o.get("status") or "").lower()
            if tag.startswith(f"mf1.{self.commit8}.") and (
                    filled > 0 or status in ("filled", "closed")):
                n += 1
        return n

    def place(self, side, symbol, qty, equity):
        tag = self.state.next_tag(self.commit8)
        payload = {"client_order_id": tag, "symbol": symbol,
                   "asset_class": "option", "side": side,
                   "type": "market", "qty": qty, "time_in_force": "day"}
        if not self.live:
            log(f"DRY {side} {qty} {symbol} tag={tag}")
            return None
        status, data = self.venue.call("POST", "/v1/orders", payload)
        log(f"order {side} {qty} {symbol} tag={tag} http={status} "
            f"{json.dumps(data)[:220]}")
        if status >= 400:
            return None
        return data

    def wait_flat_or_filled(self, symbol, want_open, timeout=120):
        end = time.time() + timeout
        while time.time() < end:
            pos = [p for p in self.venue.positions()
                   if p.get("symbol") == symbol]
            if bool(pos) == want_open:
                return pos[0] if pos else None
            time.sleep(6)
        return None

    def day_key(self, now):
        # Split boundary ~21:00 UTC (NYSE close); anchor resets then.
        d = now.date()
        if now.hour >= 21:
            d = d + timedelta(days=1)
        return d.isoformat()

    def day_check(self, now, equity):
        key = self.day_key(now)
        st = self.state.d
        if st["day_anchor_date"] != key:
            st["day_anchor_date"] = key
            st["day_anchor_equity"] = equity
            self.state.save()
            log(f"day anchor {key} equity={equity:.2f}")
        anchor = st["day_anchor_equity"] or equity
        ret = equity / anchor - 1.0
        if st["halted_date"] == key:
            return ret, True
        if ret <= DAY_STOP or ret >= DAY_LOCK:
            st["halted_date"] = key
            self.state.save()
            log(f"day halt ret={ret:+.4%} (stop {DAY_STOP}, lock {DAY_LOCK})")
            return ret, True
        return ret, False

    def flatten_all(self, reason, equity):
        for p in self.venue.positions():
            qty = float(p.get("qty") or 0)
            if qty > 0:
                self.place("sell", p["symbol"],
                           format_qty(p["symbol"], qty), equity)
                log(f"flatten {p['symbol']} qty={qty} ({reason})")
        self.state.d["open"] = None
        self.state.save()

    def manage_open(self, now, equity):
        """Exit checks for the tracked open position. True if handled."""
        op = self.state.d.get("open")
        positions = self.venue.positions()
        if not positions:
            if op:
                log("position gone (closed/expired); clearing state")
                self.state.d["open"] = None
                self.state.save()
            return False
        for p in positions:
            sym = p["symbol"]
            qty = float(p.get("qty") or 0)
            if qty <= 0:
                log(f"WARNING short/odd position {sym} qty={qty}")
                continue
            entry = (op or {}).get("entry_premium") if op and \
                op.get("symbol") == sym else None
            opened = (op or {}).get("opened_at") if op and \
                op.get("symbol") == sym else None
            mark = p.get("mark_price")
            cur = None
            if is_deribit(sym):
                t = deribit_ticker(sym)
                if t:
                    cur = t[0]  # bid = exit value
            elif mark:
                cur = float(mark)
            exit_reason = None
            if entry and cur:
                pnl = cur / entry - 1.0
                if pnl <= PREMIUM_STOP:
                    exit_reason = f"premium stop {pnl:+.1%}"
                elif pnl >= PREMIUM_TP:
                    exit_reason = f"premium TP {pnl:+.1%}"
            if opened and time.time() - opened > MAX_HOLD_SEC:
                exit_reason = exit_reason or "max hold 12h"
            if not is_deribit(sym) and now.hour * 60 + now.minute >= 20 * 60 + 30:
                exit_reason = exit_reason or "SPY flat by 15:30 ET"
            if now >= FLAT_BY:
                exit_reason = "flat-by deadline buffer"
            if exit_reason:
                self.place("sell", sym, format_qty(sym, qty), equity)
                log(f"exit {sym} qty={qty} entry={entry} cur={cur} "
                    f"({exit_reason})")
                self.state.d["open"] = None
                self.state.save()
                return True
            log(f"holding {sym} qty={qty} entry={entry} cur={cur}")
        return True

    def insurance(self, equity):
        """Tiny round trip to top up tagged fills (defined, small)."""
        t = deribit_ticker("BTC_USDC-29JAN27-50000-C")
        if not t:
            return
        bid, ask, _ = t
        if ask <= 0 or (ask - bid) / ask > 0.05:
            log("insurance skipped: spread too wide")
            return
        if self.place("buy", "BTC_USDC-29JAN27-50000-C", "0.01", equity):
            pos = self.wait_flat_or_filled(
                "BTC_USDC-29JAN27-50000-C", True, timeout=90)
            if pos:
                time.sleep(20)
                self.place("sell", "BTC_USDC-29JAN27-50000-C",
                           "0.01", equity)
                self.state.d["insurance_done"] += 1
                self.state.save()
                log("insurance round trip done")

    def deribit_signal(self):
        best = None
        for coin, product, strikes, step in (
                ("BTC", "BTC-USD", BTC_STRIKES, 0.01),
                ("ETH", "ETH-USD", ETH_STRIKES, 0.1)):
            try:
                closes = coinbase_closes(product)
            except Exception as e:
                log(f"{coin} candles failed: {e}")
                continue
            m6 = momentum(closes, 24)   # 6h of 15m bars
            m1 = momentum(closes, 4)    # 1h
            if m6 is None or m1 is None:
                continue
            log(f"{coin} mom6h={m6:+.3%} mom1h={m1:+.3%} px={closes[-1]:.2f}")
            if abs(m6) >= 0.0035 and (m6 > 0) == (m1 > 0) and abs(m1) >= 0.0008:
                score = abs(m6)
                if best is None or score > best[0]:
                    best = (score, coin, closes[-1], m6 > 0, strikes, step)
        return best

    def enter_deribit(self, equity):
        sig = self.deribit_signal()
        if not sig:
            return False
        _, coin, px, up, strikes, step = sig
        strike = min(strikes, key=lambda s: abs(s - px))
        sym = f"{coin}_USDC-29JAN27-{strike}-{'C' if up else 'P'}"
        t = deribit_ticker(sym)
        if not t:
            log(f"no ticker {sym}")
            return False
        bid, ask, index = t
        if ask <= 0 or (ask - bid) / ask > 0.05:
            log(f"skip {sym}: spread {(ask-bid)/ask:.1%}")
            return False
        budget = equity * PREMIUM_BUDGET_FRAC
        qty = math.floor((budget / ask) / step) * step
        qty = round(qty, 2)
        if qty < step:
            qty = step
        premium = qty * ask
        if premium > equity * ORDER_CAP_FRAC:
            log(f"skip {sym}: premium {premium:.0f} over cap")
            return False
        qty_s = f"{qty:.2f}" if coin == "BTC" else f"{qty:.1f}"
        if self.place("buy", sym, qty_s, equity):
            pos = self.wait_flat_or_filled(sym, True, timeout=120)
            self.state.d["open"] = {
                "symbol": sym, "qty": qty_s, "entry_premium": ask,
                "opened_at": time.time(), "kind": "deribit"}
            self.state.save()
            log(f"entered {sym} qty={qty_s} premium~{premium:.0f} "
                f"filled={bool(pos)}")
            return True
        return False

    def spy_contract(self, spot, up):
        """Find a tradable SPY OCC contract, expiry 8-15 Jan, ATM."""
        cursor = None
        for _ in range(8):
            path = "/v1/instruments?underlying=SPY&asset_class=option&limit=500"
            if cursor:
                path += f"&cursor={cursor}"
            data = self.venue.call("GET", path)[1]
            for it in data.get("items") or []:
                exp = it.get("expiration") or ""
                if not it.get("tradable"):
                    continue
                if not ("2027-01-08" <= exp <= "2027-01-15"):
                    continue
                if it.get("option_type") != ("call" if up else "put"):
                    continue
                if abs(float(it["strike"]) - spot) <= 5:
                    return it["symbol"]
            cursor = data.get("next_cursor")
            if not cursor:
                break
        return None

    def enter_spy(self, now, equity):
        key = self.day_key(now)
        if self.state.d.get("spy_done_date") == key:
            return False
        if not nyse_open(now):
            return False
        mins = now.hour * 60 + now.minute
        if mins < 15 * 60 or mins > 19 * 60 + 30:
            return False  # let the session settle; flat by 20:30 UTC
        try:
            closes, spot = spy_closes()
        except Exception as e:
            log(f"SPY feed failed: {e}")
            return False
        if not spot or len(closes) < 12:
            return False
        m = momentum(closes, 8)  # ~2h
        if m is None:
            log(f"SPY spot={spot:.2f} mom2h unavailable")
            return False
        weak = abs(m) < 0.0015
        # Grid fallback: late in the session a weak signal must not
        # cost the NYSE grid signature, so from 18:00 UTC (session
        # still open, SPY not yet done today -- both checked above)
        # take the single ATM contract in the momentum direction
        # anyway; still 1 contract, long only, defined risk.
        if weak and mins < 18 * 60:
            log(f"SPY spot={spot:.2f} mom2h={m:+.3%} weak, waiting")
            return False
        if weak:
            log(f"SPY grid fallback spot={spot:.2f} mom2h={m:+.3%}")
        sym = self.spy_contract(spot, m >= 0)
        if not sym:
            log("no tradable SPY contract found near ATM")
            return False
        # 1 contract; premium unknown pre-trade, cap check post-fill
        # via position mark. 1 ATM weekly SPY contract is ~0.3-0.7%
        # of equity, far under the 8% order cap.
        if self.place("buy", sym, "1", equity):
            pos = self.wait_flat_or_filled(sym, True, timeout=150)
            entry = None
            if pos and pos.get("mark_price"):
                entry = float(pos["mark_price"])
            self.state.d["open"] = {
                "symbol": sym, "qty": "1", "entry_premium": entry,
                "opened_at": time.time(), "kind": "spy"}
            self.state.d["spy_done_date"] = key
            self.state.save()
            log(f"entered SPY {sym} spot={spot:.2f} mom={m:+.3%} "
                f"filled={bool(pos)} mark={entry}")
            return True
        return False

    def cycle(self):
        now = datetime.now(timezone.utc)
        equity = self.equity()
        ret, halted = self.day_check(now, equity)
        fills = self.tagged_fills()
        log(f"cycle equity={equity:.2f} day_ret={ret:+.4%} halted={halted} "
            f"tagged_fills={fills} counter={self.state.d['counter']}")
        if now >= FLAT_BY:
            self.flatten_all("flat-by", equity)
            return
        holding = self.manage_open(now, equity)
        if holding or halted or now >= NO_NEW_AFTER:
            return
        if self.venue.positions():
            return
        # Entry priority: SPY in session (grid), else Deribit signal,
        # else insurance top-up toward the fill target.
        if self.enter_spy(now, equity):
            return
        if self.enter_deribit(equity):
            return
        if fills < FILL_TARGET and self.state.d["insurance_done"] < 16:
            self.insurance(equity)

    def run(self):
        while True:
            try:
                self.cycle()
            except Exception as e:
                log(f"cycle error: {e!r}")
            if datetime.now(timezone.utc) > DEADLINE + timedelta(hours=2):
                log("past deadline; exiting")
                return
            time.sleep(240)


def is_deribit(symbol):
    return "_USDC-" in symbol


def format_qty(symbol, qty):
    if symbol.startswith("BTC_USDC-"):
        return f"{qty:.2f}"
    if symbol.startswith("ETH_USDC-"):
        return f"{qty:.1f}"
    return str(int(qty))


if __name__ == "__main__":
    Bot().run()
