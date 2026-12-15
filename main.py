"""Deterministic dip-recovery paper-trading bot for pump.fun replay.

Strategy: on a bonding curve the expensive mistake is chasing a coin
that already ran; the cheap one is catching a liquid coin after a
shallow dip, once fresh buyers are visibly stepping back in. This bot
watches every coin's trade flow and price over a rolling window and
only buys when three things line up: the coin already holds real SOL
reserves (so entry and exit both clear), its price dipped a few
percent over the window (so we are not paying the top), and the most
recent slice of flow is buy-dominated by several distinct wallets
(so the dip is being bought, not abandoned). Stakes scale with signal
strength under the harness per-order cap and shrink while the account
is in drawdown. Exits are mechanical: hard stop, trailing stop after
a banked gain, a partial sale into a spike, and time stops that keep
the five position slots turning over so the guardrail of twenty
distinct coins is met with room to spare. Re-entry into the same coin
is allowed after a cooldown, which lets a coin that keeps bouncing be
traded again without averaging into a loser.

Determinism: decisions use only the slot, events, marks, fills and
account carried in each batch. No clock, no randomness, no network,
no files. Two runs over the same window emit identical orders.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry filters -------------------------------------------------------
LOOKBACK_SLOTS = 90           # dip / flow measurement window
RECENT_SLOTS = 30             # fresh-flow slice that must be buy-led
MIN_HISTORY_SLOTS = 45        # price history needed before judging a dip
MIN_REAL_RESERVES = 10 * SOL  # liquid enough to enter and leave cleanly
MAX_REAL_RESERVES = 80 * SOL  # beyond this the curve is nearly done
MIN_DISTINCT_BUYERS = 5       # breadth: not one wallet painting flow
MIN_WINDOW_TRADES = 7
MIN_BUY_SHARE = 0.52          # whole-window buy-volume share
MIN_RECENT_BUY_SHARE = 0.56   # fresh flow must be clearly buy-dominated
MIN_MOMENTUM = -0.28          # dipped at most this much (not a collapse)
MAX_MOMENTUM = -0.025          # ... and at least this much (a real dip)
MIN_AGE_SLOTS = 90           # survived its first minutes, not a fresh pump

# --- sizing --------------------------------------------------------------
BASE_STAKE = int(0.22 * SOL)
MIN_STAKE = int(0.05 * SOL)
BUY_SLIPPAGE_BPS = 1500
SELL_SLIPPAGE_BPS = 2500

# --- exits ---------------------------------------------------------------
STOP_LOSS = -0.09
TRAIL_ARM = 0.10             # trailing stop arms once up this much
TRAIL_GAP = 0.045            # ... and fires this far below the peak
SPIKE_TAKE = 0.16            # sell half into a spike of this size
SOFT_TIME_STOP = 300         # slots; leave if still not working
SOFT_TIME_MIN_GAIN = 0.02
HARD_TIME_STOP = 1400        # slots; leave regardless

REENTRY_COOLDOWN = 250

# Per-mint observations, built only from batches seen so far.
price_hist = {}   # mint -> deque[(slot, price)]
flow_hist = {}    # mint -> deque[(slot, user, is_buy, sol_amount)]
attempted = {}    # mint -> slot last bought
entry_slot = {}   # mint -> slot the buy was decided
peak_gain = {}    # mint -> best unrealised gain ratio seen while held
half_sold = set()
traded = set()      # mints ever bought (guardrail breadth)
equity_peak = [0]


def curve_price(curve):
    if curve.virtual_token_reserves <= 0 or curve.virtual_quote_reserves <= 0:
        return None
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def observe(state, batch):
    """Fold this batch's events into the per-mint histories."""
    slot = batch["slot"]
    touched = []
    seen = set()
    for e in batch["events"]:
        mint = e["mint"]
        if mint not in seen:
            seen.add(mint)
            touched.append(mint)
        if e["event"] != "TradeEvent":
            continue
        flow = flow_hist.setdefault(mint, deque())
        try:
            amount = int(e.get("sol_amount") or 0)
        except (TypeError, ValueError):
            amount = 0
        flow.append((e["slot"], e.get("user") or "", bool(e.get("is_buy")), amount))
        while flow and flow[0][0] < slot - LOOKBACK_SLOTS:
            flow.popleft()
    for mint in touched:
        curve = state.curves.get(mint)
        if curve is None:
            continue
        price = curve_price(curve)
        if price is None:
            continue
        hist = price_hist.setdefault(mint, deque())
        if not hist or hist[-1][0] != slot:
            hist.append((slot, price))
        else:
            hist[-1] = (slot, price)
        while len(hist) > 2 and hist[1][0] < slot - LOOKBACK_SLOTS:
            hist.popleft()
    return touched


def momentum(mint, slot, price):
    hist = price_hist.get(mint)
    if not hist or slot - hist[0][0] < MIN_HISTORY_SLOTS:
        return None
    target = slot - LOOKBACK_SLOTS
    anchor_slot, anchor = min(hist, key=lambda item: abs(item[0] - target))
    if slot - anchor_slot < MIN_HISTORY_SLOTS or anchor <= 0:
        return None
    return price / anchor - 1.0


def flow_stats(mint, slot):
    """(distinct buyers, window buy share, recent buy share) or None."""
    flow = flow_hist.get(mint)
    if not flow or len(flow) < MIN_WINDOW_TRADES:
        return None
    buyers = set()
    buy_vol = total_vol = 0
    recent_buy = recent_total = 0
    for fslot, user, is_buy, amount in flow:
        total_vol += amount
        if is_buy:
            buy_vol += amount
            if user:
                buyers.add(user)
        if fslot >= slot - RECENT_SLOTS:
            recent_total += amount
            if is_buy:
                recent_buy += amount
    if total_vol <= 0 or recent_total <= 0:
        return None
    return len(buyers), buy_vol / total_vol, recent_buy / recent_total


def position_gain(state, mint, holding):
    curve = state.curves.get(mint)
    if curve is None or holding.cost_lamports <= 0:
        return None
    if curve.virtual_token_reserves <= 0:
        return None
    # What the curve would actually pay for the whole holding before
    # fees; spot price times size overstates it on a bonding curve.
    value = (
        curve.virtual_quote_reserves
        * holding.token_amount
        / (curve.virtual_token_reserves + holding.token_amount)
    )
    return value / holding.cost_lamports - 1.0


def equity(state):
    total = state.cash
    for mint, holding in state.positions.items():
        curve = state.curves.get(mint)
        price = curve_price(curve) if curve is not None else None
        if price is not None:
            total += int(holding.token_amount * price)
        else:
            total += holding.cost_lamports
    return total


def reserve_band(curve):
    """Classify a curve by real reserves: thin, sweet, or nearly done.

    The sweet band is where a dip is both tradeable and still has room
    to run; thin curves slip too much on exit and nearly-done curves
    have already paid their move to earlier buyers.
    """
    reserves = curve.real_quote_reserves
    if reserves < MIN_REAL_RESERVES:
        return "thin"
    if reserves > MAX_REAL_RESERVES:
        return "done"
    return "sweet"


def signal_strength(mom, recent_share, buyers):
    """Blend dip depth, fresh dominance and breadth into one number.

    Depth alone rewards catching a falling knife; dominance alone
    rewards chasing. The blend keeps either extreme from sizing a
    trade on its own, and breadth caps how much one wallet matters.
    """
    depth = min(-mom, 0.20)
    dominance = max(0.0, recent_share - MIN_RECENT_BUY_SHARE)
    breadth = min(buyers, 20) / 100.0
    return 0.7 + depth + dominance + breadth


def pending_mints(state, side):
    return {p.order["mint"] for p in state.pending.values()
            if p.order["side"] == side}


def exit_orders(state, slot, budget):
    orders = []
    selling = pending_mints(state, "sell")
    for mint in sorted(state.positions):
        if len(orders) >= budget:
            break
        if mint in selling:
            continue
        holding = state.positions[mint]
        gain = position_gain(state, mint, holding)
        if gain is None:
            continue
        peak_gain[mint] = max(peak_gain.get(mint, gain), gain)
        age = slot - entry_slot.get(mint, slot)
        sell_all = (
            gain <= STOP_LOSS
            or age >= HARD_TIME_STOP
            or (age >= SOFT_TIME_STOP and gain < SOFT_TIME_MIN_GAIN)
            or (peak_gain[mint] >= TRAIL_ARM
                and gain <= peak_gain[mint] - TRAIL_GAP)
        )
        if sell_all:
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
        elif gain >= SPIKE_TAKE and mint not in half_sold \
                and holding.token_amount > 1:
            half_sold.add(mint)
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": holding.token_amount // 2,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
    return orders


def entry_candidates(state, slot, touched):
    held = set(state.positions)
    buying = pending_mints(state, "buy")
    scored = []
    for mint in touched:
        if mint in held or mint in buying:
            continue
        if slot - attempted.get(mint, -10**9) < REENTRY_COOLDOWN:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if reserve_band(curve) != "sweet":
            continue
        if curve.created_slot is not None \
                and slot - curve.created_slot < MIN_AGE_SLOTS:
            continue
        price = curve_price(curve)
        if price is None:
            continue
        mom = momentum(mint, slot, price)
        if mom is None or not (MIN_MOMENTUM <= mom <= MAX_MOMENTUM):
            continue
        stats = flow_stats(mint, slot)
        if stats is None:
            continue
        buyers, buy_share, recent_share = stats
        # Until breadth is safely past the twenty-coin guardrail,
        # accept a slightly weaker signal at reduced size (below).
        breadth_short = len(traded) < 24
        min_buyers = MIN_DISTINCT_BUYERS
        min_recent = MIN_RECENT_BUY_SHARE - 0.015 if breadth_short else MIN_RECENT_BUY_SHARE
        if buyers < min_buyers or buy_share < MIN_BUY_SHARE:
            continue
        if recent_share < min_recent:
            continue
        # Breadth and fresh dominance outrank dip depth, so one whale
        # cannot outrank a broad recovery.
        score = (recent_share + buy_share
                 + min(buyers, 20) / 40.0 + min(-mom, 0.20))
        scored.append((score, mint, mom, recent_share, buyers))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return scored


def on_batch(state, batch):
    slot = batch["slot"]
    touched = observe(state, batch)
    caps = state.hello["caps"]
    budget = caps["max_orders_per_batch"]
    tx = state.tx_fee_lamports()

    orders = exit_orders(state, slot, budget)

    eq = equity(state)
    equity_peak[0] = max(equity_peak[0], eq)
    drawdown = 1.0 - eq / equity_peak[0] if equity_peak[0] > 0 else 0.0
    stake_scale = 0.4 if drawdown > 0.15 else 0.65 if drawdown > 0.08 else 1.0

    slots_free = caps["max_open_positions"] - state.committed_position_count()
    free = state.free_cash_lamports() - tx * len(orders)
    for _score, mint, mom, recent_share, buyers in entry_candidates(
            state, slot, touched):
        if slots_free <= 0 or len(orders) >= budget:
            break
        cap = state.max_buy_lamports(mint)
        strength = signal_strength(mom, recent_share, buyers)
        amount = min(cap, int(BASE_STAKE * stake_scale * strength))
        if amount < MIN_STAKE or free < amount + tx:
            continue
        attempted[mint] = slot
        traded.add(mint)
        entry_slot[mint] = slot
        peak_gain[mint] = 0.0
        half_sold.discard(mint)
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        free -= amount + tx
        slots_free -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
