#!/usr/bin/env python3
"""predicted.gg paper-trading bot for make.fun predicted-*-week-01 bounties.

Stdlib only. Paper only: predicted.gg has no deposits / no real routing.
Dry-run by default. Live paper orders require --live, CT_API_KEY_<MODE>,
and CONFIRM_PAPER=1 in the environment. Keys are never printed or committed.

Risk controls (MPPM gamma=10 rewards steady, low-variance returns):
- per-order notional cap, gross exposure cap, max open positions
- per-position stop-loss / take-profit when the venue reports PnL fields
- daily equity stop: halt new entries (and flatten) below -1% on the day
- every race order tagged mf1.<commit8>.<n> (commit8 from COMMIT8 env;
  set it to the submitted commit's first 8 chars before going live)
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE = os.environ.get("PREDICTED_BASE", "https://predicted.gg")

MODES = {
    "perps": {
        "asset_class": "crypto",
        "instrument_type": "perp",
        "basket": ["BTC-PERP.HYPERLIQUID", "ETH-PERP.HYPERLIQUID",
                   "SOL-PERP.HYPERLIQUID"],
        "notional": "400",
    },
    "stocks": {
        "asset_class": "stock",
        "instrument_type": None,
        "basket": ["SPY", "QQQ", "AAPL", "MSFT", "NVDA"],
        "notional": "500",
    },
    "predictions": {
        "asset_class": "prediction",
        "instrument_type": "binary",
        "basket": [],  # discovered from /v1/instruments at runtime
        "notional": "200",
    },
}

MAX_GROSS_FRAC = 0.10      # of equity, all open positions combined (est.)
MAX_POSITIONS = 5
STOP_LOSS_PCT = -3.0
TAKE_PROFIT_PCT = 5.0
DAILY_STOP_FRAC = 0.99     # halt below 99% of start-of-day equity
HOLD_SECONDS = 6 * 3600    # rotate out positions older than this


def api(method, path, key=None, body=None, timeout=30):
    req = urllib.request.Request(BASE + path, method=method)
    req.add_header("Accept", "application/json")
    if key:
        req.add_header("Authorization", "Bearer " + key)
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        req.add_header("Content-Type", "application/json")
    req.add_header("Connection", "close")
    for attempt in range(3):
        try:
            return _api_once(req, data, timeout)
        except Exception:
            if attempt == 2:
                return 0, {}
            time.sleep(1 + attempt)


def _api_once(req, data, timeout):
    try:
        import requests  # proxy truncates large urllib responses here
        r = requests.request(req.get_method(), req.full_url, data=data,
                             headers=dict(req.header_items()),
                             timeout=timeout)
        try:
            return r.status_code, r.json()
        except Exception:
            return r.status_code, {}
    except ImportError:
        pass
    try:
        with urllib.request.urlopen(req, data=data, timeout=timeout) as r:
            try:
                raw = r.read()
            except Exception as e:  # IncompleteRead on large pages
                raw = getattr(e, "partial", b"") or b"{}"
            try:
                return r.status, json.loads(raw or b"{}")
            except Exception:
                return r.status, {}
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except Exception:
            return e.code, {}


def fnum(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def position_pnl_pct(p):
    """Best-effort unrealized PnL % from venue fields; None if unknown."""
    for k in ("unrealized_pnl_pct", "pnl_pct", "return_pct"):
        if p.get(k) is not None:
            return fnum(p[k])
    avg = fnum(p.get("avg_price") or p.get("average_price"))
    mark = fnum(p.get("mark_price") or p.get("current_price")
                or p.get("last_price"))
    if avg > 0 and mark > 0:
        qty = fnum(p.get("qty") or p.get("quantity"))
        side = -1.0 if qty < 0 else 1.0
        return side * (mark / avg - 1.0) * 100.0
    return None


def decide_exit(p, now, opened_at):
    pct = position_pnl_pct(p)
    if pct is not None and pct <= STOP_LOSS_PCT:
        return "stop_loss"
    if pct is not None and pct >= TAKE_PROFIT_PCT:
        return "take_profit"
    if opened_at is not None and now - opened_at >= HOLD_SECONDS:
        return "rotate"
    return None


def gross_exposure(positions):
    total = 0.0
    for p in positions:
        mv = fnum(p.get("market_value") or p.get("notional")
                  or p.get("value"))
        if mv == 0:
            mv = abs(fnum(p.get("qty") or p.get("quantity"))
                     * fnum(p.get("mark_price") or p.get("avg_price")))
        total += abs(mv)
    return total


def pick_symbol(mode_cfg, positions, instruments, counter):
    held = {p.get("symbol") for p in positions}
    basket = list(mode_cfg["basket"])
    if not basket:  # predictions: take tradable symbols from instruments
        for ins in instruments:
            sym = ins.get("symbol") or ins.get("id")
            if (sym and ins.get("asset_class") in (None, "prediction")
                    and ins.get("tradable", True)
                    and not ins.get("close_only")
                    and ins.get("status", "active") == "active"
                    and ins.get("resolution_status", "open") == "open"):
                basket.append(sym)
            if len(basket) >= 20:
                break
    fresh = [s for s in basket if s not in held]
    pool = fresh or basket
    if not pool:
        return None
    return pool[counter % len(pool)]


def load_state(path):
    try:
        with open(path) as fh:
            return json.load(fh)
    except Exception:
        return {"counter": 0, "opened": {}, "day": None, "day_equity": None}


def save_state(path, state):
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(state, fh, indent=1)
    os.replace(tmp, path)


def run(mode, live, state_dir):
    cfg = MODES[mode]
    key = os.environ.get("CT_API_KEY_" + mode.upper(), "")
    if live and (not key or os.environ.get("CONFIRM_PAPER") != "1"):
        print("REFUSED: live needs CT_API_KEY_%s and CONFIRM_PAPER=1"
              % mode.upper())
        return 2
    commit8 = os.environ.get("COMMIT8", "local000")[:8]
    state_path = os.path.join(state_dir, mode + ".json")
    state = load_state(state_path)
    now = int(time.time())
    today = time.strftime("%Y-%m-%d", time.gmtime(now))

    equity = 100000.0
    positions = []
    if key:
        st, acct = api("GET", "/v1/account", key)
        if st == 200:
            equity = fnum(acct.get("equity") or acct.get("cash"), equity)
        st, pos = api("GET", "/v1/positions", key)
        if st == 200:
            positions = pos.get("positions", pos if isinstance(pos, list)
                                else [])
    if state.get("day") != today:
        state["day"], state["day_equity"] = today, equity
    halted = equity < DAILY_STOP_FRAC * fnum(state["day_equity"], equity)

    actions = []

    def order(symbol, side, notional=None, qty=None, why=""):
        state["counter"] += 1
        body = {
            "client_order_id": "mf1.%s.%d" % (commit8, state["counter"]),
            "symbol": symbol,
            "asset_class": cfg["asset_class"],
            "side": side,
            "type": "market",
            "time_in_force": "gtc",
        }
        if qty is not None:
            body["qty"] = str(qty)
        else:
            body["notional"] = str(notional)
        actions.append((why, body))
        if live:
            st, resp = api("POST", "/v1/orders", key, body)
            print("ORDER", why, st, json.dumps(resp)[:300])
            return st in (200, 201)
        print("DRY-RUN", why, json.dumps(body))
        return True

    # exits first
    for p in positions:
        sym = p.get("symbol")
        why = decide_exit(p, now, state["opened"].get(sym))
        if why or halted:
            qty = p.get("qty") or p.get("quantity")
            side = "sell" if fnum(qty) >= 0 else "buy"
            if order(sym, side, qty=abs(fnum(qty)), why=why or "daily_stop"):
                state["opened"].pop(sym, None)

    # one entry per run, inside risk caps
    if not halted and len(positions) < MAX_POSITIONS:
        if gross_exposure(positions) + fnum(cfg["notional"]) \
                <= MAX_GROSS_FRAC * equity:
            instruments = []
            if not cfg["basket"]:
                st, ins = api("GET", "/v1/instruments?asset_class=prediction"
                              "&instrument_type=binary&limit=20", key or None)
                if st == 200:
                    instruments = ins.get("items") or ins.get(
                        "instruments",
                        ins if isinstance(ins, list) else [])
            sym = pick_symbol(cfg, positions, instruments, state["counter"])
            if sym:
                if order(sym, "buy", notional=cfg["notional"], why="entry"):
                    state["opened"][sym] = now
            else:
                print("NO SYMBOL available for", mode)
        else:
            print("EXPOSURE CAP reached for", mode)
    elif halted:
        print("DAILY STOP active for", mode, "equity", equity)

    save_state(state_path, state)
    print("DONE mode=%s live=%s equity=%.2f positions=%d actions=%d"
          % (mode, live, equity, len(positions), len(actions)))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=sorted(MODES), required=True)
    ap.add_argument("--live", action="store_true",
                    help="place paper orders (default: dry-run)")
    ap.add_argument("--state-dir",
                    default=os.path.join(os.path.dirname(
                        os.path.abspath(__file__)), "state"))
    a = ap.parse_args(argv)
    os.makedirs(a.state_dir, exist_ok=True)
    return run(a.mode, a.live, a.state_dir)


if __name__ == "__main__":
    sys.exit(main())
