#!/usr/bin/env python3
# DEVIL QUANT — OKX BTC-USDT PAPER BOT
# Spot only | Long only | Public market data | No API keys | No real orders

import csv
import json
import math
import os
import signal
import sys
import time
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime, timezone

# -------------------- SETTINGS --------------------
INST_ID = "BTC-USDT"
START_BALANCE = 500.0       # Virtual USDT
ORDER_USDT = 25.0           # Virtual order size
FEE_RATE = 0.001            # Assumed 0.10% per side; change to your actual fee
SLIPPAGE = 0.0001           # Assumed 1 basis point per side
POLL_SECONDS = 2
RUN_HOURS = 24              # Set to 0 to run until stopped
MAX_SPREAD = 0.0005         # 5 bps
BUY_MOMENTUM = 0.00030      # +0.03% over ~30 seconds
SELL_MOMENTUM = -0.00020
BUY_IMBALANCE = 0.15
SELL_IMBALANCE = -0.15
BUY_FLOW = 0.10
STOP_LOSS = 0.0035          # 0.35%
TAKE_PROFIT = 0.0045        # 0.45%
MAX_HOLD_SECONDS = 900      # 15 minutes
COOLDOWN_SECONDS = 60
MAX_SESSION_DRAWDOWN = 0.02 # Stop opening positions after 2% drawdown

BASE_URL = "https://www.okx.com"
DATA_DIR = os.path.dirname(os.path.abspath(__file__))
TRADES_FILE = os.path.join(DATA_DIR, "trades.csv")
EVENTS_FILE = os.path.join(DATA_DIR, "events.csv")
STATUS_FILE = os.path.join(DATA_DIR, "status.json")

running = True


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def log_event(event, message="", price="", extra=""):
    new_file = not os.path.exists(EVENTS_FILE)
    with open(EVENTS_FILE, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new_file:
            w.writerow(["utc_time", "event", "message", "price", "extra"])
        w.writerow([utc_now(), event, message, price, extra])


def api_get(path, params=None):
    query = urllib.parse.urlencode(params or {})
    url = BASE_URL + path + (("?" + query) if query else "")
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "DevilQuantPaperBot/1.0", "Accept": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=10) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if payload.get("code") != "0":
        raise RuntimeError("OKX API error: " + str(payload))
    return payload.get("data", [])


def get_market_snapshot():
    book_data = api_get("/api/v5/market/books", {"instId": INST_ID, "sz": "5"})
    trade_data = api_get("/api/v5/market/trades", {"instId": INST_ID, "limit": "100"})
    if not book_data:
        raise RuntimeError("Empty order book response")

    book = book_data[0]
    bids = book.get("bids", [])
    asks = book.get("asks", [])
    if not bids or not asks:
        raise RuntimeError("Order book has no bid/ask")

    bid = float(bids[0][0])
    ask = float(asks[0][0])
    if bid <= 0 or ask <= 0 or ask < bid:
        raise RuntimeError("Invalid bid/ask")

    bid_depth = sum(float(x[1]) for x in bids[:5])
    ask_depth = sum(float(x[1]) for x in asks[:5])
    total_depth = bid_depth + ask_depth
    imbalance = ((bid_depth - ask_depth) / total_depth) if total_depth else 0.0
    mid = (bid + ask) / 2.0
    spread = (ask - bid) / mid

    return {
        "bid": bid,
        "ask": ask,
        "mid": mid,
        "spread": spread,
        "imbalance": imbalance,
        "trades": trade_data,
    }


def write_status(state):
    temp = STATUS_FILE + ".tmp"
    with open(temp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    os.replace(temp, STATUS_FILE)


def init_trades_file():
    if not os.path.exists(TRADES_FILE):
        with open(TRADES_FILE, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow([
                "entry_time_utc", "exit_time_utc", "side", "qty_btc",
                "entry_price", "exit_price", "gross_pnl_usdt",
                "fees_usdt", "net_pnl_usdt", "reason", "hold_seconds"
            ])


def main():
    global running
    init_trades_file()

    cash = START_BALANCE
    position = None
    price_history = deque()
    flow_history = deque()
    seen_trade_ids = set()
    recent_trade_ids = deque()
    completed = 0
    wins = 0
    net_realized = 0.0
    peak_equity = START_BALANCE
    session_start = time.time()
    end_time = session_start + RUN_HOURS * 3600 if RUN_HOURS > 0 else float("inf")
    last_trade_time = 0.0
    last_snapshot = None
    errors = 0

    log_event("START", "Paper bot started", extra=f"{INST_ID}; run_hours={RUN_HOURS}")
    print(f"Starting {INST_ID} paper bot. No real orders will be sent.", flush=True)

    while running and time.time() < end_time:
        cycle_start = time.time()
        try:
            snap = get_market_snapshot()
            errors = 0
            now = time.time()
            bid, ask, mid = snap["bid"], snap["ask"], snap["mid"]

            price_history.append((now, mid))
            while price_history and now - price_history[0][0] > 90:
                price_history.popleft()

            # Build a deduplicated taker buy/sell flow window from public recent trades.
            for tr in snap["trades"]:
                trade_id = str(tr.get("tradeId", ""))
                if not trade_id or trade_id in seen_trade_ids:
                    continue
                seen_trade_ids.add(trade_id)
                recent_trade_ids.append(trade_id)
                side = tr.get("side", "").lower()
                size = float(tr.get("sz", 0) or 0)
                if side in ("buy", "sell") and size > 0:
                    flow_history.append((now, side, size))
            while len(recent_trade_ids) > 3000:
                old_id = recent_trade_ids.popleft()
                seen_trade_ids.discard(old_id)
            while flow_history and now - flow_history[0][0] > 30:
                flow_history.popleft()

            buy_vol = sum(x[2] for x in flow_history if x[1] == "buy")
            sell_vol = sum(x[2] for x in flow_history if x[1] == "sell")
            total_flow = buy_vol + sell_vol
            flow = ((buy_vol - sell_vol) / total_flow) if total_flow else 0.0

            old_prices = [p for t, p in price_history if now - t >= 25]
            momentum = (mid / old_prices[-1] - 1.0) if old_prices else 0.0
            spread = snap["spread"]
            imbalance = snap["imbalance"]

            equity = cash + (position["qty"] * mid if position else 0.0)
            peak_equity = max(peak_equity, equity)
            drawdown = (peak_equity - equity) / peak_equity if peak_equity else 0.0
            risk_halt = drawdown >= MAX_SESSION_DRAWDOWN

            if position:
                mark_pnl_pct = bid / position["entry_price"] - 1.0
                held = now - position["entry_ts"]
                exit_reason = None
                if mark_pnl_pct <= -STOP_LOSS:
                    exit_reason = "STOP_LOSS"
                elif mark_pnl_pct >= TAKE_PROFIT:
                    exit_reason = "TAKE_PROFIT"
                elif held >= MAX_HOLD_SECONDS:
                    exit_reason = "MAX_HOLD"
                elif momentum <= SELL_MOMENTUM or imbalance <= SELL_IMBALANCE:
                    exit_reason = "SIGNAL_EXIT"

                if exit_reason:
                    exit_price = bid * (1.0 - SLIPPAGE)
                    qty = position["qty"]
                    proceeds = qty * exit_price
                    sell_fee = proceeds * FEE_RATE
                    cash += proceeds - sell_fee
                    entry_cost = position["entry_cost"]
                    gross = qty * (exit_price - position["entry_price"])
                    fees = position["buy_fee"] + sell_fee
                    net = proceeds - sell_fee - entry_cost
                    net_realized += net
                    completed += 1
                    if net > 0:
                        wins += 1

                    with open(TRADES_FILE, "a", newline="", encoding="utf-8") as f:
                        csv.writer(f).writerow([
                            position["entry_time"], utc_now(), "LONG", qty,
                            position["entry_price"], exit_price, gross,
                            fees, net, exit_reason, round(held, 1)
                        ])
                    log_event("CLOSE", exit_reason, exit_price, f"net={net:.6f}")
                    print(f"CLOSE {exit_reason} | net {net:.4f} USDT | cash {cash:.2f}", flush=True)
                    position = None
                    last_trade_time = now

            elif not risk_halt and now - last_trade_time >= COOLDOWN_SECONDS:
                entry_signal = (
                    len(old_prices) > 0
                    and spread <= MAX_SPREAD
                    and momentum >= BUY_MOMENTUM
                    and imbalance >= BUY_IMBALANCE
                    and flow >= BUY_FLOW
                    and cash >= ORDER_USDT * (1.0 + FEE_RATE)
                )
                if entry_signal:
                    entry_price = ask * (1.0 + SLIPPAGE)
                    qty = ORDER_USDT / entry_price
                    notional = qty * entry_price
                    buy_fee = notional * FEE_RATE
                    entry_cost = notional + buy_fee
                    if entry_cost <= cash:
                        cash -= entry_cost
                        position = {
                            "qty": qty,
                            "entry_price": entry_price,
                            "entry_cost": entry_cost,
                            "buy_fee": buy_fee,
                            "entry_ts": now,
                            "entry_time": utc_now(),
                        }
                        log_event("OPEN", "LONG", entry_price,
                                  f"momentum={momentum:.6f};imbalance={imbalance:.4f};flow={flow:.4f}")
                        print(f"OPEN LONG | price {entry_price:.2f} | qty {qty:.8f}", flush=True)

            equity = cash + (position["qty"] * mid if position else 0.0)
            state = {
                "updated_utc": utc_now(),
                "instrument": INST_ID,
                "mode": "PAPER_ONLY",
                "real_orders_enabled": False,
                "cash_usdt": round(cash, 6),
                "equity_usdt": round(equity, 6),
                "realized_pnl_usdt": round(net_realized, 6),
                "completed_trades": completed,
                "win_rate_pct": round((wins / completed * 100.0), 2) if completed else 0.0,
                "open_position": bool(position),
                "bid": bid, "ask": ask, "mid": mid,
                "spread_bps": round(spread * 10000, 3),
                "momentum_30s_pct": round(momentum * 100, 5),
                "orderbook_imbalance": round(imbalance, 5),
                "taker_flow_30s": round(flow, 5),
                "drawdown_pct": round(drawdown * 100, 3),
                "risk_halt": risk_halt,
                "api_errors": errors,
            }
            write_status(state)
            last_snapshot = state

        except Exception as exc:
            errors += 1
            log_event("ERROR", str(exc))
            print(f"Data/API error ({errors}): {exc}", file=sys.stderr, flush=True)
            if errors >= 10:
                print("10 consecutive errors; pausing 30 seconds.", flush=True)
                time.sleep(30)

        elapsed = time.time() - cycle_start
        time.sleep(max(0.0, POLL_SECONDS - elapsed))

    # Close any open virtual position at the last known bid, if available.
    if position and last_snapshot:
        try:
            exit_price = float(last_snapshot["bid"]) * (1.0 - SLIPPAGE)
            qty = position["qty"]
            proceeds = qty * exit_price
            sell_fee = proceeds * FEE_RATE
            cash += proceeds - sell_fee
            net = proceeds - sell_fee - position["entry_cost"]
            net_realized += net
            completed += 1
            if net > 0:
                wins += 1
            with open(TRADES_FILE, "a", newline="", encoding="utf-8") as f:
                csv.writer(f).writerow([
                    position["entry_time"], utc_now(), "LONG", qty,
                    position["entry_price"], exit_price,
                    qty * (exit_price - position["entry_price"]),
                    position["buy_fee"] + sell_fee, net, "SESSION_END",
                    round(time.time() - position["entry_ts"], 1)
                ])
            log_event("CLOSE", "SESSION_END", exit_price, f"net={net:.6f}")
        except Exception as exc:
            log_event("FINAL_CLOSE_ERROR", str(exc))

    duration = (time.time() - session_start) / 3600.0
    final_equity = cash
    report = {
        "finished_utc": utc_now(),
        "instrument": INST_ID,
        "mode": "PAPER_ONLY",
        "duration_hours": round(duration, 3),
        "starting_balance_usdt": START_BALANCE,
        "ending_cash_usdt": round(final_equity, 6),
        "realized_net_pnl_usdt": round(net_realized, 6),
        "completed_trades": completed,
        "winning_trades": wins,
        "win_rate_pct": round(wins / completed * 100.0, 2) if completed else 0.0,
        "trades_file": TRADES_FILE,
        "events_file": EVENTS_FILE,
        "status_file": STATUS_FILE,
        "warning": "Paper simulation only. Fees, slippage and fills are estimates; results do not predict live profitability."
    }
    write_status(report)
    log_event("STOP", "Session finished", extra=json.dumps(report))
    print("\n========== FINAL PAPER REPORT ==========", flush=True)
    print(json.dumps(report, indent=2), flush=True)


def stop_handler(signum, frame):
    global running
    running = False
    print("\nStop requested; finishing safely...", flush=True)


if __name__ == "__main__":
    signal.signal(signal.SIGINT, stop_handler)
    signal.signal(signal.SIGTERM, stop_handler)
    main()
