"""Paper-trading bot for the Pump.fun 6H sprint (agent-fun/replay/v2).

Strategy in one paragraph: momentum rotation with asymmetric exits. The bot
watches bonding curves that have attracted real quote reserves, and buys only
coins whose price has risen over a recent slot window with buy-dominated flow
behind the move. Positions are cut quickly when they fall, left to run while
they make new highs (a trailing giveback rule harvests them), and forced out
after a maximum hold so the five position slots keep rotating into fresh
coins -- the guardrail needs round trips on at least 20 distinct coins, and
this bot paces itself toward roughly 32. If the pace falls behind schedule,
entry thresholds relax in steps so the rotation target is still met; stakes
stay small (a few hundredths of a SOL) because protocol + creator fees take
about 1.25% on each side plus a fixed tx fee per order, so tiny or churny
trades bleed. Everything is deterministic: decisions depend only on the
hello message and the batch stream (slot numbers, reserves, fills), never on
the clock, the environment, or unseeded randomness.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- sizing -------------------------------------------------------------
# Stake ladder by real quote reserve: proven curves get a bigger clip.
# The harness caps each batch's buys on a mint at 1% of its real reserve,
# so a 0.05 SOL buy needs roughly 5 SOL of real reserve behind the curve.
STAKE_TIERS = (
    (12 * SOL, 80_000_000),   # >= 12 SOL real reserve -> 0.080 SOL
    (6 * SOL, 65_000_000),    # >=  6 SOL              -> 0.065 SOL
    (3 * SOL, 50_000_000),    # >=  3 SOL              -> 0.050 SOL
    (0, 35_000_000),          # smaller curve, cap will trim this anyway
)
MIN_BUY_LAMPORTS = 15_000_000        # never below 0.015 SOL (round-trip bar is 0.01)
BUY_SLIPPAGE_BPS = 2_500
SELL_SLIPPAGE_BPS = 4_000            # exits matter more than a few bps of price

# --- entry filter -------------------------------------------------------
TRACK_MIN_REAL = 1_200_000_000       # start building history at 1.2 SOL real reserve
MAX_REAL = 55 * SOL                  # near graduation the upside is capped; skip
LOOKBACK_SLOTS = 600                 # momentum window (~4 minutes of slots)
MIN_LOOKBACK_SPAN = 90               # need at least this much history to judge
MIN_TRADES_IN_WINDOW = 6
MAX_MOMENTUM = 1.50                  # up >150% in the window: chasing a blow-off top
MAX_PULLBACK_FROM_PEAK = 0.12        # don't catch a coin already dumping off its high

# (min momentum, min buy-flow share, min real reserve, min buy size) by urgency.
# Urgency rises when distinct coins started fall behind the pace needed for
# ~32 round trips inside a 6h window (~54,000 slots).
ENTRY_LEVELS = (
    (0.14, 0.62, 2_200_000_000, 22_000_000),
    (0.08, 0.55, 1_800_000_000, 18_000_000),
    (0.03, 0.50, 1_500_000_000, 15_000_000),
)
TARGET_DISTINCT = 32
WINDOW_SLOTS = 54_000

# --- exit rules ---------------------------------------------------------
STOP_LOSS = -0.18                    # cut losers at -18% from entry price
TRAILING_ARM = 0.35                  # once up 35%, trail the peak ...
TRAILING_GIVEBACK = 0.22             # ... and sell on a 22% giveback from it
HARD_TAKE_PROFIT = 3.0               # +300%: bank it, no heroics
STAGNATION_SLOTS = 1_500             # dead money check after ~10 minutes
STAGNATION_RETURN = 0.02             # still under +2% by then: rotate out
EXHAUSTED_SLOTS = 1_800              # modest winner gone flat: momentum is spent
EXHAUSTED_STALE_PEAK = 900           # no fresh high for this many slots ...
EXHAUSTED_RETURN = 0.20              # ... and under +20%: bank it, free the slot
MAX_HOLD_SLOTS = 4_500               # hard rotation deadline (~30 minutes)
WINNER_HOLD_SLOTS = 9_000            # strong, still-rising winners may run longer
WINNER_RETURN = 0.25
WINNER_FRESH_PEAK_SLOTS = 700        # peak must be this recent to earn the extension

REJECT_COOLDOWN_SLOTS = 400
MAX_BUY_ATTEMPTS = 2
PRUNE_EVERY_BATCHES = 1_000
STALE_TRACK_SLOTS = 6_000


class Track:
    """Rolling history for one mint: sparse reserve snapshots + cumulative flow."""

    __slots__ = ("snaps", "cum_buy", "cum_sell", "cum_trades", "last_slot", "peak_price")

    def __init__(self):
        # snaps: list of (slot, price, real_quote, cum_buy, cum_sell, cum_trades)
        self.snaps = []
        self.cum_buy = 0
        self.cum_sell = 0
        self.cum_trades = 0
        self.last_slot = -1
        self.peak_price = 0.0


class Position:
    """What we remember about a held coin: entry price/slot and the peak since."""

    __slots__ = ("entry_price", "entry_slot", "peak_price", "peak_slot")

    def __init__(self, entry_price, entry_slot):
        self.entry_price = entry_price
        self.entry_slot = entry_slot
        self.peak_price = entry_price
        self.peak_slot = entry_slot


# --- bot memory (module level; one process, one replay) -----------------
tracks = {}          # mint -> Track, only for curves worth watching
positions = {}       # mint -> Position, mirrors state.positions with entry data
bought_mints = set() # every mint we have ever sent a buy for (distinct pace)
exited_mints = set() # mints we sold: never rebuy, fresh coins are plentiful
buy_attempts = {}    # mint -> number of buy orders sent
cooldown_until = {}  # mint -> slot before which a rejected buy may not retry
start_slot = None    # slot of the first batch after hello
batch_count = 0


def curve_price(curve):
    """Spot price in lamports per token unit from virtual reserves (0 if unknown)."""
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def stake_for(real_quote):
    for threshold, stake in STAKE_TIERS:
        if real_quote >= threshold:
            return stake
    return STAKE_TIERS[-1][1]


def urgency_level(slot):
    """0 = picky, 1/2 = progressively relaxed, based on rotation pace."""
    if start_slot is None:
        return 0
    elapsed = max(0, slot - start_slot)
    expected = TARGET_DISTINCT * elapsed / WINDOW_SLOTS
    deficit = expected - len(bought_mints)
    if deficit > 6 or (elapsed > 45_000 and len(bought_mints) < 24):
        return 2
    if deficit > 3:
        return 1
    return 0


def observe_events(state, batch):
    """Fold this batch's trade events into the trackers; return mints that traded.

    Only curves with meaningful real reserves get a tracker -- most pump.fun
    launches never attract a SOL of real money and are not worth the memory.
    Held coins are always tracked so their peak stays current.
    """
    traded = []
    seen = set()
    for event in batch["events"]:
        if event["event"] != "TradeEvent":
            continue
        mint = event["mint"]
        real_quote = int(event["real_quote_reserves"])
        if real_quote < TRACK_MIN_REAL and mint not in positions:
            continue
        track = tracks.get(mint)
        if track is None:
            track = tracks[mint] = Track()
        amount = int(event.get("sol_amount") or event.get("quote_amount") or 0)
        if event.get("is_buy"):
            track.cum_buy += amount
        else:
            track.cum_sell += amount
        track.cum_trades += 1
        track.last_slot = event["slot"]
        curve = state.curves.get(mint)
        price = curve_price(curve)
        if price > track.peak_price:
            track.peak_price = price
        # Snapshot at most every 20 slots per mint; prune beyond the window.
        if price > 0 and (not track.snaps or event["slot"] - track.snaps[-1][0] >= 20):
            track.snaps.append(
                (event["slot"], price, real_quote, track.cum_buy, track.cum_sell, track.cum_trades)
            )
            cutoff = event["slot"] - LOOKBACK_SLOTS - 200
            while len(track.snaps) > 2 and track.snaps[0][0] < cutoff:
                track.snaps.pop(0)
        if mint not in seen:
            seen.add(mint)
            traded.append(mint)
    return traded


def sync_positions(state):
    """Reconcile remembered positions with the account the harness reports.

    A position first seen here gets its entry price from cost / tokens, which
    is the average fill price including the buy-side fee drag. Positions that
    vanished (sold, completed, flattened) move to the exited set.
    """
    for mint, holding in state.positions.items():
        if mint not in positions and holding.token_amount > 0:
            entry = holding.cost_lamports / holding.token_amount
            positions[mint] = Position(entry, state.slot)
    for mint in list(positions):
        if mint not in state.positions:
            exited_mints.add(mint)
            del positions[mint]


def note_fills(batch):
    """Rejected buys earn a cooldown; a second rejection retires the mint."""
    for fill in batch["fills"]:
        if fill["side"] == "buy" and fill["status"] == "rejected":
            cooldown_until[fill["mint"]] = batch["slot"] + REJECT_COOLDOWN_SLOTS


def pending_mints(state, side):
    return {p.order["mint"] for p in state.pending.values() if p.order["side"] == side}


def exit_orders(state):
    """Sell orders for held coins that trip an exit rule on this slot."""
    orders = []
    selling = pending_mints(state, "sell")
    for mint in sorted(positions):
        if mint in selling:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue  # the harness closes completed curves itself
        price = curve_price(curve)
        pos = positions[mint]
        if price <= 0 or pos.entry_price <= 0:
            continue
        if price > pos.peak_price:
            pos.peak_price = price
            pos.peak_slot = state.slot
        ret = price / pos.entry_price - 1.0
        held = state.slot - pos.entry_slot
        winner_running = (
            ret >= WINNER_RETURN and state.slot - pos.peak_slot <= WINNER_FRESH_PEAK_SLOTS
        )
        reason = (
            ret <= STOP_LOSS
            or ret >= HARD_TAKE_PROFIT
            or (
                pos.peak_price >= pos.entry_price * (1.0 + TRAILING_ARM)
                and price <= pos.peak_price * (1.0 - TRAILING_GIVEBACK)
            )
            or (held >= STAGNATION_SLOTS and ret < STAGNATION_RETURN)
            or (
                held >= EXHAUSTED_SLOTS
                and ret < EXHAUSTED_RETURN
                and state.slot - pos.peak_slot >= EXHAUSTED_STALE_PEAK
            )
            or (held >= MAX_HOLD_SLOTS and not winner_running)
            or held >= WINNER_HOLD_SLOTS
        )
        if reason:
            orders.append(
                {
                    "side": "sell",
                    "mint": mint,
                    "token_amount": state.positions[mint].token_amount,
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                }
            )
    return orders


def score_candidate(state, mint, level):
    """Entry score for a mint that traded this batch, or None if it fails a gate.

    Gates: enough real reserve to size a meaningful buy, price momentum over
    the lookback window inside a sane band, buy-dominated flow, no sharp
    pullback from the recent peak, reserve still growing. The score blends
    momentum, flow share and reserve depth so the best coin wins a free slot.
    """
    min_momentum, min_buy_share, min_real, _min_buy = ENTRY_LEVELS[level]
    curve = state.curves.get(mint)
    track = tracks.get(mint)
    if curve is None or track is None or curve.complete:
        return None
    real_quote = curve.real_quote_reserves
    if real_quote < min_real or real_quote > MAX_REAL:
        return None
    price = curve_price(curve)
    if price <= 0 or not track.snaps:
        return None
    # Oldest snapshot still inside the lookback window is the momentum base.
    base = None
    for snap in track.snaps:
        if snap[0] >= state.slot - LOOKBACK_SLOTS:
            base = snap
            break
    if base is None:
        base = track.snaps[0]
    span = state.slot - base[0]
    if span < MIN_LOOKBACK_SPAN:
        return None
    trades_in_window = track.cum_trades - base[5]
    if trades_in_window < MIN_TRADES_IN_WINDOW:
        return None
    momentum = price / base[1] - 1.0
    if momentum < min_momentum or momentum > MAX_MOMENTUM:
        return None
    buy_flow = track.cum_buy - base[3]
    sell_flow = track.cum_sell - base[4]
    total_flow = buy_flow + sell_flow
    if total_flow <= 0:
        return None
    buy_share = buy_flow / total_flow
    if buy_share < min_buy_share:
        return None
    if real_quote < base[2]:
        return None  # reserve shrinking: money is leaving, not arriving
    if track.peak_price > 0 and price < track.peak_price * (1.0 - MAX_PULLBACK_FROM_PEAK):
        return None
    depth_bonus = min(real_quote / (20 * SOL), 0.5)
    return momentum + 0.6 * (buy_share - 0.5) + depth_bonus


def entry_orders(state, traded, budget):
    """Buy orders filling free position slots with the best-scoring candidates."""
    if budget <= 0:
        return []
    level = urgency_level(state.slot)
    min_buy = ENTRY_LEVELS[level][3]
    buying = pending_mints(state, "buy")
    free_cash = state.free_cash_lamports()
    tx_fee = state.tx_fee_lamports()
    scored = []
    for mint in traded:
        if (
            mint in positions
            or mint in buying
            or mint in exited_mints
            or buy_attempts.get(mint, 0) >= MAX_BUY_ATTEMPTS
            or state.slot < cooldown_until.get(mint, -1)
        ):
            continue
        score = score_candidate(state, mint, level)
        if score is not None:
            scored.append((score, mint))
    # Deterministic: best score first, mint address breaks ties.
    scored.sort(key=lambda item: (-item[0], item[1]))
    orders = []
    for _score, mint in scored:
        if len(orders) >= budget:
            break
        curve = state.curves[mint]
        amount = min(stake_for(curve.real_quote_reserves), state.max_buy_lamports(mint))
        if amount < max(min_buy, MIN_BUY_LAMPORTS):
            continue
        if free_cash < amount + tx_fee:
            continue
        orders.append(
            {
                "side": "buy",
                "mint": mint,
                "quote_lamports": amount,
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            }
        )
        free_cash -= amount + tx_fee
        bought_mints.add(mint)
        buy_attempts[mint] = buy_attempts.get(mint, 0) + 1
    return orders


def prune_tracks(state):
    """Drop trackers for coins that stopped trading; keeps memory bounded."""
    for mint in list(tracks):
        if mint not in positions and state.slot - tracks[mint].last_slot > STALE_TRACK_SLOTS:
            del tracks[mint]


def on_batch(state, batch):
    """Decide this slot's orders: exits first, then entries into free slots."""
    global start_slot, batch_count
    if start_slot is None:
        start_slot = batch["slot"]
    batch_count += 1
    note_fills(batch)
    sync_positions(state)
    traded = observe_events(state, batch)
    if batch_count % PRUNE_EVERY_BATCHES == 0:
        prune_tracks(state)

    caps = state.hello["caps"]
    orders = exit_orders(state)
    # A sell sent this batch does not free its slot until it fills, so buys
    # are budgeted against slots free right now, not after pending exits.
    free_slots = caps["max_open_positions"] - state.committed_position_count()
    room = caps["max_orders_per_batch"] - len(orders)
    orders.extend(entry_orders(state, traded, min(free_slots, room)))
    return orders[: caps["max_orders_per_batch"]]


if __name__ == "__main__":
    makefun_bot.run(on_batch)
