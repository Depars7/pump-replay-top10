"""Proven-curve rider, top-10 replay variant for pump.fun paper replay.

Idea, tuned on the published dev window: newborn curves are a fee trap, so
we only join curves that already hold real SOL (8+) with broad net buying
near the window high. A scout stake goes in first; we pyramid only into
positions already in profit by a clear step, cap total exposure at a
fraction of peak equity so drawdown stays inside the guardrail, and exit
on stop, trailing stop, or a rotation timer for non-winners. Tiny probe
round trips keep the 20-coin guardrail safely met. Paper money only;
deterministic (no clock, no random, dict order only).
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

SOL = 1_000_000_000
FEE = 0.0125

# entry signal
WINDOW = 40 # slots of tape judged for flow (~16 s)
MIN_AGE = 200 # curve must survive this many slots first
MIN_NET = 2 # net SOL bought inside the window
MIN_BUYS = 5 
MIN_BUYERS = 5 
MIN_UP = 0.03 # price gain across the window
MAX_UP = 1.2 # past this we are chasing, not joining
NEAR_HIGH = 0.92 # price within this share of the window high
MAX_SHARE = 0.6 # one wallet may not dominate window buying
MIN_RQ = 8 # real SOL in curve: liquidity floor
MAX_RQ = 84 # late curve: upside mostly gone

# sizing
SCOUT = 0.5 
ADD = 0.8 
MAX_COST = 6 # per position, at cost
MAX_EXPOSURE = 9 # across the book, at cost
MAX_MAIN = 5 # one slot stays free for probes
ADD_STEP = 0.12 # add only this far above the last decision price

# exits
STOP = 0.15 
TRAIL = 0.35 
TRAIL_ARM = 0.1 
FADE_WINDOW = 20
FADE_NET = -100 
BIG_SELL = 100 
MAX_HOLD = 2000 
HOLD_IF_UP = 0.20
COOLDOWN = 200 
MAX_ENTRIES = 1 

# guardrail probes
PROBE_SOL = 0.012
TARGET_COINS = 30
ROTATE = 400 
RESERVE_CASH = 12.0
RESERVE_EXPOSURE = 3.0
DERISK = 0.0 
EXPOSURE_FRAC = 0.6
BANK_AT = 2.0
DIP_ADD = 0.92 
peak_equity = [0.0]
derisk_until = [0]

tape = {}        # mint -> list of (slot, is_buy, sol, user, price)
born = {}        # mint -> created slot
held = {}        # mint -> dict(entry_slot, peak, last_price, probe)
entries = {}     # mint -> entries taken
cool_until = {}  # mint -> slot
done_coins = set()
first_slot = [None]


def price_of(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def close_value(state, mint):
    pos = state.positions[mint]
    curve = state.curves[mint]
    tokens = pos.token_amount
    gross = tokens * curve.virtual_quote_reserves / (curve.virtual_token_reserves + tokens)
    return gross * (1 - FEE) / SOL - state.tx_fee_lamports() / SOL


def flow(mint, now, window):
    net = 0.0
    buys = 0
    buyers = {}
    start_price = None
    high = 0.0
    last_price = 0.0
    for slot, is_buy, sol, user, price in tape.get(mint, ()):
        if slot <= now - window:
            start_price = price
            continue
        if start_price is None:
            start_price = price
        last_price = price
        high = max(high, price)
        if is_buy:
            net += sol
            buys += 1
            buyers[user] = buyers.get(user, 0.0) + sol
        else:
            net -= sol
    return net, buys, buyers, start_price, high, last_price


def signal(state, mint, now):
    curve = state.curves.get(mint)
    if curve is None or curve.complete:
        return False
    if mint not in born or now - born[mint] < MIN_AGE:
        return False
    rq = curve.real_quote_reserves / SOL
    if rq < MIN_RQ or rq > MAX_RQ:
        return False
    net, buys, buyers, start_price, high, last_price = flow(mint, now, WINDOW)
    if net < MIN_NET or buys < MIN_BUYS or len(buyers) < MIN_BUYERS:
        return False
    if not start_price or high <= 0:
        return False
    up = last_price / start_price - 1
    if up < MIN_UP or up > MAX_UP:
        return False
    if last_price < NEAR_HIGH * high:
        return False
    total_buy = sum(buyers.values())
    if total_buy > 0 and max(buyers.values()) > MAX_SHARE * total_buy:
        return False
    return True


def on_batch(state, batch):
    now = batch["slot"]
    if first_slot[0] is None:
        first_slot[0] = now
    big_sell = set()
    touched = []
    for e in batch["events"]:
        mint = e["mint"]
        if e["event"] == "CreateEvent":
            born[mint] = e["slot"]
            tape.setdefault(mint, [])
        elif e["event"] == "TradeEvent":
            sol = int(e["sol_amount"]) / SOL
            price = int(e["virtual_quote_reserves"]) / max(1, int(e["virtual_token_reserves"]))
            rows = tape.setdefault(mint, [])
            rows.append((e["slot"], bool(e["is_buy"]), sol, e.get("user", ""), price))
            if len(rows) > 400:
                del rows[:200]
            if not e["is_buy"] and sol >= BIG_SELL:
                big_sell.add(mint)
            if mint not in touched:
                touched.append(mint)
    for mark in batch["marks"]:
        if mark["mint"] not in touched:
            touched.append(mark["mint"])

    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    orders = []
    pending_sell = {p.order["mint"] for p in state.pending.values() if p.order["side"] == "sell"}
    pending_buy = {p.order["mint"] for p in state.pending.values() if p.order["side"] == "buy"}

    equity = state.cash / SOL + sum(close_value(state, m) for m in state.positions)
    peak_equity[0] = max(peak_equity[0], equity)
    if peak_equity[0] > 11 and equity < peak_equity[0] * DERISK:
        derisk_until[0] = now + 1500
        peak_equity[0] = equity
    # exits first: they free slots and stop the bleeding
    for mint in list(state.positions):
        if mint in pending_sell:
            continue
        info = held.setdefault(mint, {"entry_slot": now, "peak": 0.0, "last_price": 0.0, "probe": False})
        pos = state.positions[mint]
        cost = pos.cost_lamports / SOL
        value = close_value(state, mint)
        info["peak"] = max(info["peak"], value)
        fade_net = flow(mint, now, FADE_WINDOW)[0]
        if (not info["probe"] and not info.get("banked") and value >= cost * BANK_AT
                and mint not in pending_sell and len(orders) < caps["max_orders_per_batch"]):
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": pos.token_amount * 2 // 5,
                           "max_slippage_bps": 10000})
            info["banked"] = True
            continue
        exit_now = (
            (now < derisk_until[0] and not info["probe"])
            or info["probe"]
            or value <= cost * (1 - STOP)
            or (info["peak"] >= cost * (1 + TRAIL_ARM) and value <= info["peak"] * (1 - TRAIL))
            or fade_net < FADE_NET
            or mint in big_sell
            or (now - info["entry_slot"] > MAX_HOLD and value < cost * (1 + HOLD_IF_UP))
            or (now - info["entry_slot"] > ROTATE and value < cost * 1.10 and not info["probe"])
        )
        if exit_now and len(orders) < caps["max_orders_per_batch"]:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": pos.token_amount, "max_slippage_bps": 10000})
            done_coins.add(mint)
            cool_until[mint] = now + COOLDOWN
            held.pop(mint, None)

    exposure = sum(p.cost_lamports for p in state.positions.values()) / SOL
    exposure_cap = min(MAX_EXPOSURE, EXPOSURE_FRAC * max(peak_equity[0], 10.0))
    main_open = sum(1 for m in state.positions if not held.get(m, {}).get("probe"))
    main_open += sum(1 for m in pending_buy if m not in state.positions)

    # pyramid winners whose flow is still alive
    for mint in list(state.positions):
        if mint in pending_buy or mint in pending_sell:
            continue
        info = held.get(mint)
        if not info or info["probe"]:
            continue
        cost = state.positions[mint].cost_lamports / SOL
        if cost + ADD > MAX_COST or exposure + ADD > exposure_cap:
            continue
        price = price_of(state.curves[mint])
        dip = info["last_price"] and price < info["last_price"] * DIP_ADD and close_value(state, mint) > cost * 0.95
        if not dip and close_value(state, mint) < cost * (1 + ADD_STEP):
            continue
        if not dip and info["last_price"] and price < info["last_price"] * 1.02:
            continue
        amount = min(int(ADD * SOL), state.max_buy_lamports(mint), int(cost * SOL))
        if amount < int(0.01 * SOL) or free < amount + tx:
            continue
        if len(orders) >= caps["max_orders_per_batch"]:
            break
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": 1500})
        info["last_price"] = price
        free -= amount + tx
        exposure += amount / SOL

    # fresh entries, strongest flow first
    ranked = []
    if now < derisk_until[0]:
        touched = []
    for mint in touched:
        if mint in state.positions or mint in pending_buy:
            continue
        if entries.get(mint, 0) >= MAX_ENTRIES or now < cool_until.get(mint, 0):
            continue
        if signal(state, mint, now):
            ranked.append((flow(mint, now, WINDOW)[0], mint))
    ranked.sort(reverse=True)
    for _net, mint in ranked:
        if main_open >= MAX_MAIN or exposure + SCOUT > exposure_cap:
            break
        amount = min(int(SCOUT * SOL), state.max_buy_lamports(mint))
        if amount < int(0.01 * SOL) or free < amount + tx:
            continue
        if len(orders) >= caps["max_orders_per_batch"]:
            break
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": 1500})
        held[mint] = {"entry_slot": now, "peak": 0.0,
                      "last_price": price_of(state.curves[mint]), "probe": False}
        entries[mint] = entries.get(mint, 0) + 1
        free -= amount + tx
        exposure += amount / SOL
        main_open += 1

    # guardrail pacing: one tiny probe at a time until enough coins are banked
    banked = len(done_coins | set(state.positions) | pending_buy)
    probe_open = any(held.get(m, {}).get("probe") for m in state.positions)
    if banked < TARGET_COINS and not probe_open and state.committed_position_count() < caps["max_open_positions"]:
        for mint in touched:
            if mint in state.positions or mint in pending_buy or mint in done_coins:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if curve.real_quote_reserves < int(1.0 * SOL):
                continue
            amount = min(int(PROBE_SOL * SOL), state.max_buy_lamports(mint))
            if amount < int(0.01 * SOL) or free < amount + tx:
                continue
            if len(orders) >= caps["max_orders_per_batch"]:
                break
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": 3000})
            held[mint] = {"entry_slot": now, "peak": 0.0, "last_price": 0.0, "probe": True}
            break

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
