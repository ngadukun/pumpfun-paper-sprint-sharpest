#!/usr/bin/env python3
"""Sharp but survival-first momentum scalper for the pump.fun replay arena.

Protocol: agent-fun/replay/v2, newline-delimited JSON. The harness sends a
hello, then batch messages (each carrying a seq, a slot, chain events,
reserve marks, our fills and our account), and finally done. We answer every
batch with exactly one reply echoing its seq, holding at most a handful of
buy/sell orders. Everything is defensive: malformed lines are ignored,
unknown message types are ignored, and no path may crash the process,
because a dead bot scores worse than a quiet one.

Strategy in one paragraph: most pump.fun tokens die and the round-trip fee
load is roughly two and a half percent, so we only buy clear, broad-based
momentum -- many distinct buyers, buy flow dominating sell flow, price
rising over a short slot window but not yet parabolic, and a real reserve
deep enough that our order is a small fraction of it. Positions are small,
at most five at once, never re-entered once traded, and exited mechanically
by partial take-profit, hard stop, trailing stop, flow reversal, reserve
collapse or time stop. Entries are paced so at least twenty distinct mints
get round-tripped across the six hours when opportunities allow, relaxing
thresholds modestly (never forcing late bad trades) if the pace slips.
Sizing shrinks after losing streaks and after a good run is banked.
Deterministic: no randomness, no wall clock, slots are the only clock.
"""

import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000
TOTAL_SLOTS = 54_000          # six hours at roughly 0.4s per slot
FLOW_WINDOW = 320             # slots of trade flow used for entry signals
RECENT_WINDOW = 80            # slots for "still bid right now"
PRICE_WINDOW = 420            # slots back for the momentum comparison
MIN_BUY_LAMPORTS = 10_000_000  # guardrail round-trip minimum (0.01 SOL)
MAX_POSITIONS = 5
MAX_ORDERS = 10


def as_int(value, default=0):
    try:
        if isinstance(value, bool):
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def as_float(value, default=0.0):
    try:
        if isinstance(value, bool):
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


class MintState:
    """Rolling per-mint view built only from events and marks we are shown."""

    __slots__ = (
        "mint", "first_slot", "last_slot", "price", "real_reserve",
        "virtual_sol", "virtual_token", "complete", "trades", "samples",
        "peak_price",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.first_slot = slot
        self.last_slot = slot
        self.price = 0.0
        self.real_reserve = 0
        self.virtual_sol = 0
        self.virtual_token = 0
        self.complete = False
        self.trades = deque()    # (slot, is_buy, sol_lamports, user)
        self.samples = deque()   # (slot, price)
        self.peak_price = 0.0

    def note_reserves(self, slot, virtual_sol, virtual_token, real_reserve):
        if virtual_sol > 0 and virtual_token > 0:
            self.virtual_sol = virtual_sol
            self.virtual_token = virtual_token
            self.price = virtual_sol / virtual_token
            if self.price > self.peak_price:
                self.peak_price = self.price
            if (not self.samples or slot - self.samples[-1][0] >= 10
                    or abs(self.price / self.samples[-1][1] - 1.0) > 0.02):
                self.samples.append((slot, self.price))
                while len(self.samples) > 320:
                    self.samples.popleft()
        if real_reserve >= 0:
            self.real_reserve = real_reserve
        if slot > self.last_slot:
            self.last_slot = slot

    def note_trade(self, slot, is_buy, sol_lamports, user):
        self.trades.append((slot, bool(is_buy), sol_lamports, user or ""))
        cutoff = slot - 1400
        while self.trades and self.trades[0][0] < cutoff:
            self.trades.popleft()
        while len(self.trades) > 500:
            self.trades.popleft()
        if slot > self.last_slot:
            self.last_slot = slot

    def price_ago(self, slot, window):
        """Price at or before slot-window, else the earliest sample we hold."""
        target = slot - window
        chosen = None
        for sample_slot, sample_price in self.samples:
            if sample_slot <= target:
                chosen = sample_price
            else:
                break
        if chosen is None and self.samples:
            chosen = self.samples[0][1]
        return chosen

    def window_peak(self, slot, window):
        """Highest sampled price inside the trailing window (not all-time)."""
        cutoff = slot - window
        peak = self.price
        for sample_slot, sample_price in self.samples:
            if sample_slot >= cutoff and sample_price > peak:
                peak = sample_price
        return peak

    def flow(self, slot, window):
        """Buy/sell flow summary over the trailing window of slots."""
        cutoff = slot - window
        buy_sol = 0
        sell_sol = 0
        buyers = {}
        sellers = set()
        trades = 0
        biggest_sell = 0
        for trade_slot, is_buy, sol, user in self.trades:
            if trade_slot < cutoff:
                continue
            trades += 1
            if is_buy:
                buy_sol += sol
                if user:
                    buyers[user] = buyers.get(user, 0) + sol
            else:
                sell_sol += sol
                if sol > biggest_sell:
                    biggest_sell = sol
                if user:
                    sellers.add(user)
        largest_buyer = max(buyers.values()) if buyers else 0
        return {
            "buy_sol": buy_sol,
            "sell_sol": sell_sol,
            "buyers": len(buyers),
            "sellers": len(sellers),
            "trades": trades,
            "largest_buyer_share": (largest_buyer / buy_sol) if buy_sol else 1.0,
            "biggest_sell": biggest_sell,
        }


class Position:
    __slots__ = ("mint", "entry_slot", "entry_price", "entry_reserve",
                 "peak_price", "took_partial", "took_second")

    def __init__(self, mint, slot, price, reserve):
        self.mint = mint
        self.entry_slot = slot
        self.entry_price = price
        self.entry_reserve = reserve
        self.peak_price = price
        self.took_partial = False
        self.took_second = False


class Bot:
    def __init__(self):
        self.capital = 10 * LAMPORTS
        self.cash = self.capital
        self.max_positions = MAX_POSITIONS
        self.max_order_bps = 100
        self.max_orders = MAX_ORDERS
        self.mints = {}
        self.positions = {}       # mint -> Position (our view; account rules)
        self.account_tokens = {}  # mint -> (token_amount, cost_lamports)
        self.pending = {}         # client_id -> (mint, side, slot)
        self.traded = set()       # mints ever bought (filled or pending)
        self.bought_filled = set()
        self.sold_filled = set()
        self.first_slot = None
        self.slot = 0
        self.counter = 0
        self.realized = 0         # lamports, estimated from fills
        self.mint_cost = {}
        self.loss_streak = 0
        self.closed = 0
        self.last_entry_slot = -10 ** 9

    # -- protocol ---------------------------------------------------------
    def on_hello(self, msg):
        capital = msg.get("capital") or {}
        lamports = as_int(capital.get("lamports"), 0)
        if lamports > 0:
            self.capital = lamports
            self.cash = lamports
        caps = msg.get("caps") or {}
        self.max_positions = max(1, min(MAX_POSITIONS,
                                        as_int(caps.get("max_open_positions"), MAX_POSITIONS)))
        self.max_order_bps = as_int(caps.get("max_order_bps_of_real_reserve"), 100)
        self.max_orders = max(1, min(MAX_ORDERS,
                                     as_int(caps.get("max_orders_per_batch"), MAX_ORDERS)))

    def mint_state(self, mint, slot):
        state = self.mints.get(mint)
        if state is None:
            state = MintState(mint, slot)
            self.mints[mint] = state
        return state

    def on_event(self, event, batch_slot):
        if not isinstance(event, dict):
            return
        kind = event.get("event")
        mint = event.get("mint")
        if not isinstance(mint, str) or not mint:
            return
        slot = as_int(event.get("slot"), batch_slot)
        state = self.mint_state(mint, slot)
        if kind == "TradeEvent":
            state.note_reserves(
                slot,
                as_int(event.get("virtual_sol_reserves")),
                as_int(event.get("virtual_token_reserves")),
                as_int(event.get("real_sol_reserves"), -1),
            )
            state.note_trade(slot, event.get("is_buy"),
                             as_int(event.get("sol_amount")),
                             event.get("user"))
        elif kind == "CreateEvent":
            state.note_reserves(
                slot,
                as_int(event.get("virtual_sol_reserves")),
                as_int(event.get("virtual_token_reserves")),
                0,
            )
        elif kind == "CompleteEvent":
            state.complete = True
            state.last_slot = max(state.last_slot, slot)

    def on_mark(self, mark, batch_slot):
        if not isinstance(mark, dict):
            return
        mint = mark.get("mint")
        if not isinstance(mint, str) or not mint:
            return
        slot = as_int(mark.get("slot"), batch_slot)
        state = self.mint_state(mint, slot)
        state.note_reserves(
            slot,
            as_int(mark.get("virtual_quote_reserves")),
            as_int(mark.get("virtual_token_reserves")),
            as_int(mark.get("real_quote_reserves"), -1),
        )

    def on_fill(self, fill):
        if not isinstance(fill, dict):
            return
        client_id = fill.get("client_id")
        if isinstance(client_id, str):
            self.pending.pop(client_id, None)
        mint = fill.get("mint")
        if not isinstance(mint, str) or fill.get("status") != "filled":
            return
        side = fill.get("side")
        quote = as_int(fill.get("quote_lamports"))
        fees = as_int(fill.get("fee_lamports")) + as_int(fill.get("tx_fee_lamports"))
        if side == "buy":
            self.bought_filled.add(mint)
            self.traded.add(mint)
            self.mint_cost[mint] = self.mint_cost.get(mint, 0) + quote + fees
            state = self.mints.get(mint)
            if mint not in self.positions:
                price = state.price if state else 0.0
                reserve = state.real_reserve if state else 0
                self.positions[mint] = Position(mint, self.slot, price, reserve)
        elif side == "sell":
            self.sold_filled.add(mint)
            proceeds = quote - fees
            cost = self.mint_cost.get(mint, 0)
            token_left = self.account_tokens.get(mint, (0, 0))[0]
            if token_left <= 0 and cost > 0:
                pnl = proceeds - cost
                self.realized += pnl
                self.closed += 1
                self.loss_streak = self.loss_streak + 1 if pnl < 0 else 0
                self.mint_cost.pop(mint, None)
                self.positions.pop(mint, None)
            elif cost > 0:
                # Partial exit: bank the proceeds against remaining cost.
                self.mint_cost[mint] = max(0, cost - proceeds)

    def on_account(self, account):
        if not isinstance(account, dict):
            return
        cash = as_int(account.get("cash_lamports"), -1)
        if cash >= 0:
            self.cash = cash
        tokens = {}
        for pos in account.get("positions") or []:
            if not isinstance(pos, dict):
                continue
            mint = pos.get("mint")
            amount = as_int(pos.get("token_amount"))
            if isinstance(mint, str) and amount > 0:
                tokens[mint] = (amount, as_int(pos.get("cost_lamports")))
        self.account_tokens = tokens
        # Account is authoritative: forget positions it no longer shows,
        # adopt any it shows that we somehow missed.
        for mint in list(self.positions):
            if mint not in tokens:
                del self.positions[mint]
        for mint, (amount, cost) in tokens.items():
            if mint not in self.positions:
                state = self.mints.get(mint)
                price = (cost / amount) if amount and cost else (state.price if state else 0.0)
                reserve = state.real_reserve if state else 0
                self.positions[mint] = Position(mint, self.slot, price, reserve)
                self.traded.add(mint)

    # -- helpers ----------------------------------------------------------
    def elapsed_fraction(self):
        if self.first_slot is None:
            return 0.0
        return max(0.0, min(1.0, (self.slot - self.first_slot) / TOTAL_SLOTS))

    def distinct_round_trips(self):
        return len(self.bought_filled & self.sold_filled)

    def pace_pressure(self):
        """0 = comfortably on pace for 20 mints, 1 = badly behind."""
        frac = self.elapsed_fraction()
        done = len(self.bought_filled | set(self.account_tokens)
                   | self.pending_mints("buy"))
        expected = 22.0 * frac
        if done >= expected:
            return 0.0
        return max(0.0, min(1.0, (expected - done) / 8.0))

    def size_multiplier(self):
        mult = 1.0
        if self.loss_streak >= 3:
            mult *= 0.45
        elif self.loss_streak == 2:
            mult *= 0.65
        elif self.loss_streak == 1:
            mult *= 0.85
        if self.realized > LAMPORTS // 2:      # banked > 0.5 SOL: protect it
            mult *= 0.7
        if self.realized < -600_000_000:       # down 0.6 SOL: get careful
            mult *= 0.55
        if self.realized < -1_500_000_000:     # down 1.5 SOL: minimums only
            mult *= 0.4
        return mult

    def next_id(self, prefix):
        self.counter += 1
        return "%s%d" % (prefix, self.counter)

    def pending_mints(self, side):
        return {mint for mint, s, _slot in self.pending.values() if s == side}

    def prune(self):
        if len(self.mints) <= 3500:
            return
        cutoff = self.slot - 16000
        keep = set(self.account_tokens) | set(self.positions)
        stale = [m for m, st in self.mints.items()
                 if m not in keep and st.last_slot < cutoff]
        for mint in stale:
            del self.mints[mint]
        if len(self.mints) > 6000:
            ranked = sorted(self.mints.values(), key=lambda st: st.last_slot)
            for state in ranked[: len(self.mints) - 6000]:
                if state.mint not in keep:
                    del self.mints[state.mint]

    # -- exits ------------------------------------------------------------
    def exit_orders(self):
        orders = []
        pending_sell = self.pending_mints("sell")
        flatten = self.elapsed_fraction() >= 0.975
        for mint in sorted(self.account_tokens):
            if mint in pending_sell:
                continue
            amount, cost = self.account_tokens[mint]
            state = self.mints.get(mint)
            pos = self.positions.get(mint)
            price = state.price if state else 0.0
            # Cost per token (fees included) is the honest entry price, so
            # stop / take-profit thresholds are measured net of entry fees.
            entry_price = 0.0
            if amount > 0 and cost > 0:
                entry_price = cost / amount
            elif pos and pos.entry_price > 0:
                entry_price = pos.entry_price
            gain = (price / entry_price - 1.0) if price > 0 and entry_price > 0 else 0.0
            if pos and price > pos.peak_price:
                pos.peak_price = price
            peak_gain = 0.0
            if pos and entry_price > 0 and pos.peak_price > 0:
                peak_gain = pos.peak_price / entry_price - 1.0
            drawdown_from_peak = 0.0
            if pos and pos.peak_price > 0 and price > 0:
                drawdown_from_peak = 1.0 - price / pos.peak_price
            held_slots = self.slot - (pos.entry_slot if pos else self.slot)

            sell_fraction = 0.0
            if flatten or (state and state.complete):
                sell_fraction = 1.0
            elif gain <= -0.12:
                sell_fraction = 1.0                      # hard stop
            elif state and pos and pos.entry_reserve > 0 and \
                    state.real_reserve < 0.55 * pos.entry_reserve and gain < 0.05:
                sell_fraction = 1.0                      # reserve collapsing
            elif peak_gain >= 0.80 and drawdown_from_peak >= 0.25:
                sell_fraction = 1.0                      # wide trail, big win
            elif peak_gain >= 0.25 and drawdown_from_peak >= 0.17:
                sell_fraction = 1.0                      # trailing stop
            elif pos and not pos.took_second and gain >= 0.95:
                sell_fraction = 0.6
                pos.took_second = True
                pos.took_partial = True
            elif pos and not pos.took_partial and gain >= 0.38:
                sell_fraction = 0.5                      # partial take-profit
                pos.took_partial = True
            elif held_slots >= 9000 and gain < 0.45:
                sell_fraction = 1.0                      # hard time stop
            elif held_slots >= 4200 and gain < 0.04:
                sell_fraction = 1.0                      # stale position
            elif state is not None and held_slots >= 240:
                recent = state.flow(self.slot, 160)
                total = recent["buy_sol"] + recent["sell_sol"]
                if total > 0 and recent["sell_sol"] > 0.68 * total \
                        and drawdown_from_peak >= 0.08 and gain < 0.30:
                    sell_fraction = 1.0                  # flow reversal

            if sell_fraction <= 0.0:
                continue
            sell_amount = amount if sell_fraction >= 1.0 else int(amount * sell_fraction)
            if sell_amount <= 0:
                continue
            if sell_amount < amount and amount - sell_amount <= 0:
                sell_amount = amount
            client_id = self.next_id("s")
            orders.append({
                "side": "sell",
                "client_id": client_id,
                "mint": mint,
                "token_amount": str(sell_amount),
                "max_slippage_bps": 1600,
            })
            self.pending[client_id] = (mint, "sell", self.slot)
            if len(orders) >= self.max_orders:
                break
        return orders

    # -- entries ----------------------------------------------------------
    def score_candidate(self, state, pressure):
        """Return (score, desired_lamports) or None if the setup is not clear."""
        if state.complete or state.price <= 0:
            return None
        reserve = state.real_reserve
        if reserve < 3_500_000_000:          # under ~3.5 SOL real: too thin
            return None
        if reserve > 78 * LAMPORTS:          # nearly complete: upside capped
            return None
        if self.slot - state.last_slot > 220:  # must be trading right now
            return None
        flow = state.flow(self.slot, FLOW_WINDOW)
        recent = state.flow(self.slot, RECENT_WINDOW)
        total = flow["buy_sol"] + flow["sell_sol"]
        if total <= 0 or flow["buy_sol"] <= 0:
            return None
        buy_share = flow["buy_sol"] / total
        net_flow = flow["buy_sol"] - flow["sell_sol"]

        # Thresholds relax modestly when the 20-mint pace slips.
        min_buyers = 7 if pressure < 0.35 else (5 if pressure < 0.7 else 4)
        min_share = 0.75 - 0.15 * pressure
        min_trades = 14 if pressure < 0.5 else 9
        if flow["buyers"] < min_buyers or flow["trades"] < min_trades:
            return None
        if buy_share < min_share:
            return None
        if flow["largest_buyer_share"] > 0.42:
            return None                      # one whale is not broad demand
        if net_flow < 750_000_000:           # under 0.75 SOL net inflow
            return None
        recent_total = recent["buy_sol"] + recent["sell_sol"]
        if recent_total > 0 and recent["sell_sol"] > 0.55 * recent_total:
            return None                      # already turning down
        if flow["biggest_sell"] > 0.35 * reserve:
            return None                      # a dumper is active

        past = state.price_ago(self.slot, PRICE_WINDOW)
        if not past or past <= 0:
            return None
        momentum = state.price / past - 1.0
        if momentum < 0.07 - 0.04 * pressure:
            return None                      # not actually rising
        if momentum > 0.95:
            return None                      # parabolic: late, fees + dump risk
        # Still near its short-window high: not buying a falling knife.
        # (Window peak, not all-time: a mint that pumped an hour ago and is
        # basing into a fresh rise should not be rejected forever.)
        peak = state.window_peak(self.slot, PRICE_WINDOW)
        if peak > 0 and state.price < 0.90 * peak:
            return None

        # Score: broad flow and moderate momentum beat raw verticality.
        momentum_quality = 1.0 - min(1.0, abs(momentum - 0.28) / 0.75)
        score = (
            2.2 * buy_share
            + 0.16 * min(flow["buyers"], 18)
            + 1.1 * momentum_quality
            + 0.9 * min(1.0, net_flow / max(1, reserve))
            + 0.5 * min(1.0, reserve / (25 * LAMPORTS))
            - 0.8 * flow["largest_buyer_share"]
        )
        desired = int((0.024 + 0.016 * max(0.0, score - 2.4)) * LAMPORTS)
        desired = max(16_000_000, min(95_000_000, desired))
        return score, desired

    def insurance_candidate(self, state):
        """Deep, still-bid mint for a minimum-size pace-keeping trade."""
        if state.complete or state.price <= 0:
            return None
        if state.real_reserve < 14 * LAMPORTS:
            return None
        if self.slot - state.last_slot > 160:
            return None
        flow = state.flow(self.slot, FLOW_WINDOW)
        total = flow["buy_sol"] + flow["sell_sol"]
        if total <= 0 or flow["buyers"] < 5:
            return None
        if flow["buy_sol"] < 0.56 * total:
            return None
        past = state.price_ago(self.slot, PRICE_WINDOW)
        if past and state.price < 0.96 * past:
            return None
        return 0.5, 14_000_000

    def entry_orders(self, slots_left):
        orders = []
        if slots_left <= 0:
            return orders
        frac = self.elapsed_fraction()
        if frac >= 0.93:
            return orders                    # never force late bad trades
        pressure = self.pace_pressure()
        # Entry cooldown + pace cap: fees punish churn, and racing far ahead
        # of the 20-mint pace only buys weaker setups earlier than needed.
        cooldown = 60 if pressure > 0.6 else 150
        if self.slot - self.last_entry_slot < cooldown:
            return orders
        distinct = len(self.bought_filled | set(self.account_tokens))
        if frac < 0.8 and distinct > 22.0 * frac + 8:
            return orders
        pending_buy = self.pending_mints("buy")
        open_count = len(self.account_tokens) + len(pending_buy)
        room = self.max_positions - open_count
        if room <= 0:
            return orders
        # One fresh entry per batch at most keeps us from chasing one print.
        room = min(room, slots_left, 2 if pressure > 0.6 else 1)
        budget = int(self.cash * 0.85)
        if budget < MIN_BUY_LAMPORTS:
            return orders

        scored = []
        for mint, state in self.mints.items():
            if mint in self.traded or mint in self.account_tokens or mint in pending_buy:
                continue
            result = self.score_candidate(state, pressure)
            if result is not None:
                scored.append((result[0], mint, result[1]))
        scored.sort(key=lambda item: (-item[0], item[1]))

        if not scored and pressure > 0.55 and frac < 0.85:
            for mint, state in self.mints.items():
                if mint in self.traded or mint in self.account_tokens or mint in pending_buy:
                    continue
                result = self.insurance_candidate(state)
                if result is not None:
                    scored.append((result[0], mint, result[1]))
            scored.sort(key=lambda item: (-item[0], item[1]))

        mult = self.size_multiplier()
        for _score, mint, desired in scored[:room]:
            state = self.mints[mint]
            # Stay well under the per-order reserve cap (100 bps of real).
            cap_by_reserve = int(state.real_reserve * min(self.max_order_bps, 60) / 10000)
            size = int(desired * mult)
            size = min(size, cap_by_reserve, budget, int(self.cash * 0.30))
            if size < MIN_BUY_LAMPORTS:
                continue
            client_id = self.next_id("b")
            orders.append({
                "side": "buy",
                "client_id": client_id,
                "mint": mint,
                "quote_lamports": str(size),
                "max_slippage_bps": 1200,
            })
            self.pending[client_id] = (mint, "buy", self.slot)
            self.traded.add(mint)
            self.last_entry_slot = self.slot
            budget -= size
        return orders

    # -- batch ------------------------------------------------------------
    def on_batch(self, msg):
        seq = as_int(msg.get("seq"))
        slot = as_int(msg.get("slot"), self.slot)
        self.slot = slot
        if self.first_slot is None:
            self.first_slot = slot
        for event in msg.get("events") or []:
            try:
                self.on_event(event, slot)
            except Exception:
                continue
        for mark in msg.get("marks") or []:
            try:
                self.on_mark(mark, slot)
            except Exception:
                continue
        # Account first so fill bookkeeping sees post-fill token balances.
        try:
            self.on_account(msg.get("account"))
        except Exception:
            pass
        for fill in msg.get("fills") or []:
            try:
                self.on_fill(fill)
            except Exception:
                continue
        # Expire pending orders the harness never reported back on.
        for client_id, (_mint, _side, sent_slot) in list(self.pending.items()):
            if slot - sent_slot > 80:
                del self.pending[client_id]
        self.prune()

        orders = []
        try:
            orders.extend(self.exit_orders())
        except Exception:
            orders = []
        try:
            orders.extend(self.entry_orders(self.max_orders - len(orders)))
        except Exception:
            pass
        return {"type": "reply", "seq": seq, "orders": orders[: self.max_orders]}


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        if not isinstance(msg, dict):
            continue
        kind = msg.get("type")
        try:
            if kind == "hello":
                bot.on_hello(msg)
            elif kind == "batch":
                reply = bot.on_batch(msg)
                out.write(json.dumps(reply, separators=(",", ":")) + "\n")
                out.flush()
            elif kind == "done":
                break
            # Unknown types are ignored silently.
        except Exception:
            # A batch still deserves its one reply, even if we fumbled it.
            if kind == "batch":
                try:
                    seq = as_int(msg.get("seq"))
                    out.write(json.dumps(
                        {"type": "reply", "seq": seq, "orders": []},
                        separators=(",", ":")) + "\n")
                    out.flush()
                except Exception:
                    pass
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        sys.exit(0)
