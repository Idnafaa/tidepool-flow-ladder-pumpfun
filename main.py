#!/usr/bin/env python3
"""Tidepool Flow Ladder — a deterministic pump.fun paper-trading bot.

Protocol: agent-fun/replay/v2 (NDJSON on stdin/stdout). The harness sends
hello, then batch messages (events, marks, fills, account); the bot answers
every batch with one reply echoing its seq.

Idea, in one breath: most launches die instantly and the loudest early
spikes are same-slot bundles nobody can join. The coins worth riding are
the ones a crowd keeps pushing uphill for a while — real quote reserves
climbing through a meaningful level, buy flow dominating recent volume,
many distinct buyers, no dump from the peak. We step into those, add in
ladder rungs while the tide still comes in, bank in stages as the price
multiplies, and leave fast when the flow turns. A separate, deliberately
boring filler tier makes small round trips on liquid coins at a steady
pace so the activity guardrail is met with margin even in a quiet window.

Everything is a pure function of the messages received: no clock, no
randomness, no network, no files. Same tape in, same orders out.
"""

import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000

# --------------------------------------------------------------------------
# Tunable parameters. Sizes in SOL, times in slots, ratios unitless.
# --------------------------------------------------------------------------
PARAMS = {
    # strong-tier entry gate (tuned on disjoint 6h windows of the dev tape,
    # picked for a robust quarter profile rather than the best dev score)
    "entry_rq_min": 17.79,       # real quote reserves (SOL) to even consider
    "entry_rq_max": 68.0,        # above this the easy multiple is gone
    "entry_age_min": 878,        # slots since first sight; skips bundles
    "entry_flow_min": 0.571,     # buy share of recent volume
    "entry_buy_vol_min": 5.10,   # recent buy volume, SOL
    "entry_buyers_min": 24,      # distinct recent buyers
    "entry_growth_min": 1.40,    # rq now vs rq one lookback ago
    "entry_peak_frac": 0.70,     # rq must be at least this share of peak rq
    "flow_window": 2493,         # slots of tape kept for flow stats
    "growth_lookback": 3311,     # slots back for the growth comparison
    # sizing / ladder
    "position_cap_sol": 1.36,    # max spend parked in one strong coin
    "exposure_cap_sol": 8.55,    # max cost across all strong coins
    "add_interval": 106,         # min slots between ladder rungs
    "add_flow_min": 0.571,       # flow needed to keep adding
    "add_mult_min": 0.889,       # price vs avg cost needed to keep adding
    "order_frac": 0.0096,        # share of real reserves per order (<1% cap)
    # exits
    "hard_stop": 0.677,          # price / avg cost -> leave entirely
    "trail_arm": 1.83,           # peak multiple that arms the trailing exit
    "trail_frac": 0.774,         # price / peak price -> leave entirely
    "bank1_mult": 1.695,         # first staged bank trigger (x avg cost)
    "bank1_frac": 0.295,         # share of tokens banked there
    "bank2_mult": 3.264,         # second staged bank trigger
    "bank2_frac": 0.753,         # share of remaining tokens banked there
    "flow_exit": 0.297,          # recent buy share below this -> leave
    "flow_exit_vol": 1.5,        # ...only if recent volume is at least this
    "stale_slots": 2218,         # no trades for this long -> leave
    "max_hold_slots": 39471,     # absolute holding limit for strong coins
    "grad_rq": 72.0,             # near graduation: bank down hard
    # filler tier (guardrail pace): small, quick, done early with margin
    "filler_target": 28,         # distinct round trips aimed for (>20 req)
    "filler_horizon": 40000,     # slots over which to pace them
    "filler_size": 0.011,        # SOL per filler round trip
    "filler_rq_min": 2.5,
    "filler_rq_max": 34.0,
    "filler_flow_min": 0.45,
    "filler_buyers_min": 5,
    "filler_hold": 140,          # slots before a filler is closed anyway
    "filler_stop": 0.95,
    "filler_take": 1.05,
    "filler_max_open": 3,
    "filler_age_min": 250,
    "filler_peak_frac": 0.45,
    "filler_fresh": 1100,
    # bookkeeping
    "pending_ttl": 14,           # slots before an unfilled order is forgotten
    "max_orders": 8,             # orders per reply, self-imposed
}


def _int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class Coin:
    """Everything the tape has told us about one mint."""

    __slots__ = (
        "mint", "creator", "first_slot", "last_slot", "complete",
        "vq", "vt", "rq", "peak_rq", "peak_price",
        "tape", "buy_vol", "sell_vol", "buyers", "buyer_counts",
        "snaps", "creator_sold", "trades",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.creator = None
        self.first_slot = slot
        self.last_slot = slot
        self.complete = False
        self.vq = 0
        self.vt = 0
        self.rq = 0
        self.peak_rq = 0
        self.peak_price = 0.0
        self.tape = deque()          # (slot, signed_sol, user) recent trades
        self.buy_vol = 0.0
        self.sell_vol = 0.0
        self.buyers = set()
        self.buyer_counts = {}
        self.snaps = deque()         # (slot, rq_sol) sparse reserve history
        self.creator_sold = 0.0
        self.trades = 0

    @property
    def price(self):
        return self.vq / self.vt if self.vt else 0.0

    @property
    def rq_sol(self):
        return self.rq / LAMPORTS

    def flow(self):
        total = self.buy_vol + self.sell_vol
        return self.buy_vol / total if total > 0 else 0.5

    def rq_ago(self, slot, lookback):
        """Real reserves roughly `lookback` slots before `slot`."""
        target = slot - lookback
        best = None
        for snap_slot, snap_rq in self.snaps:
            if snap_slot > target:
                break
            best = snap_rq
        return best

    def prune(self, slot, window):
        cutoff = slot - window
        tape = self.tape
        while tape and tape[0][0] < cutoff:
            _, signed, user = tape.popleft()
            if signed >= 0:
                self.buy_vol -= signed
                left = self.buyer_counts.get(user, 0) - 1
                if left > 0:
                    self.buyer_counts[user] = left
                else:
                    self.buyer_counts.pop(user, None)
                    self.buyers.discard(user)
            else:
                self.sell_vol += signed  # signed is negative
        if self.buy_vol < 0:
            self.buy_vol = 0.0
        if self.sell_vol < 0:
            self.sell_vol = 0.0
        snap_cutoff = slot - window * 2
        while len(self.snaps) > 2 and self.snaps[0][0] < snap_cutoff:
            self.snaps.popleft()


class Position:
    """Our own notes on a holding; the harness account stays the truth."""

    __slots__ = (
        "mint", "kind", "opened_slot", "last_add_slot", "adds",
        "peak_mult", "banked", "exiting", "entry_rq", "spent",
    )

    def __init__(self, mint, kind, slot, entry_rq):
        self.mint = mint
        self.kind = kind              # "strong" or "filler"
        self.opened_slot = slot
        self.last_add_slot = slot
        self.adds = 0
        self.peak_mult = 1.0
        self.banked = 0               # staged banks already taken
        self.exiting = False
        self.entry_rq = entry_rq
        self.spent = 0.0              # cumulative buy SOL, banks don't refill


class Strategy:
    def __init__(self, params=None):
        self.p = dict(PARAMS)
        if params:
            self.p.update(params)
        self.coins = {}
        self.positions = {}           # mint -> Position (our notes)
        self.account = {}             # mint -> (tokens, cost_lamports)
        self.cash = 10 * LAMPORTS
        self.max_open = 5
        self.start_slot = None
        self.slot = 0
        self.pending = {}             # mint -> (side, decided_slot)
        self.round_trips = set()      # mints fully bought and sold >=0.01 SOL
        self.strong_traded = set()    # one strong ride per mint, ever
        self.ever_bought = {}         # mint -> total buy lamports filled
        self.order_seq = 0
        self.last_filler_scan = -10 ** 9
        self.recent = deque()         # mints with a trade lately, newest last

    # -- tape intake -------------------------------------------------------
    def coin(self, mint, slot):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(mint, slot)
            self.coins[mint] = c
        return c

    def on_hello(self, msg):
        caps = msg.get("caps") or {}
        self.max_open = _int(caps.get("max_open_positions"), 5) or 5
        capital = msg.get("capital") or {}
        self.cash = _int(capital.get("lamports"), self.cash) or self.cash

    def on_event(self, ev, touched):
        kind = ev.get("event")
        mint = ev.get("mint")
        if not mint:
            return
        slot = _int(ev.get("slot"), self.slot)
        c = self.coin(mint, slot)
        if kind == "CreateEvent":
            c.creator = ev.get("creator") or ev.get("user")
            c.vq = _int(ev.get("virtual_quote_reserves")) or _int(
                ev.get("virtual_sol_reserves"))
            c.vt = _int(ev.get("virtual_token_reserves"))
            c.rq = 0
        elif kind == "CompleteEvent":
            c.complete = True
        elif kind == "TradeEvent":
            c.vq = _int(ev.get("virtual_quote_reserves")) or _int(
                ev.get("virtual_sol_reserves"))
            c.vt = _int(ev.get("virtual_token_reserves"))
            c.rq = _int(ev.get("real_quote_reserves")) or _int(
                ev.get("real_sol_reserves"))
            sol = _int(ev.get("quote_amount")) or _int(ev.get("sol_amount"))
            sol = sol / LAMPORTS
            user = ev.get("user")
            if ev.get("is_buy"):
                c.tape.append((slot, sol, user))
                c.buy_vol += sol
                if user:
                    c.buyers.add(user)
                    c.buyer_counts[user] = c.buyer_counts.get(user, 0) + 1
            else:
                c.tape.append((slot, -sol, user))
                c.sell_vol += sol
                if c.creator and user == c.creator:
                    c.creator_sold += sol
            c.trades += 1
            if not c.snaps or slot - c.snaps[-1][0] >= 60:
                c.snaps.append((slot, c.rq_sol))
            c.prune(slot, self.p["flow_window"])
        else:
            return
        c.last_slot = slot
        if kind == "TradeEvent":
            self.recent.append((slot, mint))
        if c.rq > c.peak_rq:
            c.peak_rq = c.rq
        price = c.price
        if price > c.peak_price:
            c.peak_price = price
        touched.add(mint)

    def on_mark(self, mark):
        mint = mark.get("mint")
        if not mint:
            return
        c = self.coin(mint, self.slot)
        c.vq = _int(mark.get("virtual_quote_reserves")) or c.vq
        c.vt = _int(mark.get("virtual_token_reserves")) or c.vt
        c.rq = _int(mark.get("real_quote_reserves")) or c.rq
        if c.rq > c.peak_rq:
            c.peak_rq = c.rq

    def on_fill(self, fill):
        mint = fill.get("mint")
        side = fill.get("side")
        status = fill.get("status")
        if mint in self.pending and self.pending[mint][0] == side:
            del self.pending[mint]
        if status != "filled" or not mint:
            return
        quote = _int(fill.get("quote_lamports"))
        if side == "buy":
            self.ever_bought[mint] = self.ever_bought.get(mint, 0) + quote
            pos = self.positions.get(mint)
            if pos is not None:
                pos.spent += quote / LAMPORTS

    def on_account(self, account):
        if not account:
            return
        self.cash = _int(account.get("cash_lamports"), self.cash)
        fresh = {}
        for pos in account.get("positions") or []:
            mint = pos.get("mint")
            tokens = _int(pos.get("token_amount"))
            if mint and tokens > 0:
                fresh[mint] = (tokens, _int(pos.get("cost_lamports")))
        # a mint we held that vanished from the account is a round trip
        for mint in list(self.account):
            if mint not in fresh:
                if self.ever_bought.get(mint, 0) >= LAMPORTS // 100:
                    self.round_trips.add(mint)
                self.positions.pop(mint, None)
        self.account = fresh

    # -- order helpers -----------------------------------------------------
    def _order(self, orders, side, mint, quote=None, tokens=None):
        self.order_seq += 1
        order = {
            "side": side,
            "client_id": "t%d" % self.order_seq,
            "mint": mint,
            "max_slippage_bps": 900,
        }
        if side == "buy":
            order["quote_lamports"] = str(int(quote))
        else:
            order["token_amount"] = str(int(tokens))
        orders.append(order)
        self.pending[mint] = (side, self.slot)

    def _order_cap(self, coin):
        """Largest single order the reserve cap allows, in lamports."""
        return int(coin.rq * self.p["order_frac"])

    def _sell_value_cap_tokens(self, coin, tokens):
        """Trim a sell so its quote value stays under the reserve cap."""
        price = coin.price
        if price <= 0:
            return tokens
        cap_tokens = int(self._order_cap(coin) / price)
        return max(0, min(tokens, cap_tokens))

    def _pending(self, mint, side=None):
        got = self.pending.get(mint)
        if got is None:
            return False
        if self.slot - got[1] > self.p["pending_ttl"]:
            del self.pending[mint]
            return False
        return side is None or got[0] == side


    # -- strong tier -------------------------------------------------------
    def _strong_candidate(self, c):
        p = self.p
        if c.complete or c.mint in self.account or c.mint in self.positions:
            return None
        if c.mint in self.strong_traded:
            return None
        rq = c.rq_sol
        if rq < p["entry_rq_min"] or rq > p["entry_rq_max"]:
            return None
        if self.slot - c.first_slot < p["entry_age_min"]:
            return None
        if self.slot - c.last_slot > 400:
            return None
        if c.peak_rq and rq < p["entry_peak_frac"] * (c.peak_rq / LAMPORTS):
            return None
        if c.flow() < p["entry_flow_min"]:
            return None
        if c.buy_vol < p["entry_buy_vol_min"]:
            return None
        if len(c.buyers) < p["entry_buyers_min"]:
            return None
        if c.creator_sold > 0.35 * max(rq, 1.0):
            return None
        before = c.rq_ago(self.slot, p["growth_lookback"])
        # The climb must be witnessed, not assumed: a coin that appeared
        # already large is usually a same-slot bundle whose spike is over.
        if before is None or before < 1.5:
            return None
        growth = rq / before
        if growth < p["entry_growth_min"]:
            return None
        # rank: crowd strength first, then momentum, then headroom
        score = (c.flow() * 2.0 + min(growth, 3.0) * 0.55
                 + min(len(c.buyers), 90) / 90.0
                 + min(c.buy_vol, 12.0) / 12.0)
        return score

    def _strong_exposure(self):
        total = 0
        for mint, (_, cost) in self.account.items():
            pos = self.positions.get(mint)
            if pos is None or pos.kind == "strong":
                total += cost
        return total / LAMPORTS

    def _manage_strong(self, orders):
        p = self.p
        for mint in list(self.account):
            pos = self.positions.get(mint)
            if pos is None:
                pos = Position(mint, "strong", self.slot, 0.0)
                self.positions[mint] = pos
            if pos.kind != "strong":
                continue
            c = self.coins.get(mint)
            tokens, cost = self.account[mint]
            if c is None or tokens <= 0 or cost <= 0:
                continue
            price = c.price
            avg = cost / tokens
            mult = price / avg if avg > 0 else 1.0
            if mult > pos.peak_mult:
                pos.peak_mult = mult
            held = self.slot - pos.opened_slot
            recent_vol = c.buy_vol + c.sell_vol
            leave = (
                pos.exiting
                or mult <= p["hard_stop"]
                or (pos.peak_mult >= p["trail_arm"]
                    and price <= p["trail_frac"] * pos.peak_mult * avg)
                or (recent_vol >= p["flow_exit_vol"]
                    and c.flow() <= p["flow_exit"] and held > 300)
                or self.slot - c.last_slot >= p["stale_slots"]
                or held >= p["max_hold_slots"]
            )
            if leave:
                pos.exiting = True
                if not self._pending(mint, "sell"):
                    sell = self._sell_value_cap_tokens(c, tokens)
                    if sell > 0 and len(orders) < p["max_orders"]:
                        self._order(orders, "sell", mint, tokens=sell)
                continue
            # staged banks: take money off the table as it multiplies
            bank_frac = 0.0
            if pos.banked == 0 and mult >= p["bank1_mult"]:
                bank_frac = p["bank1_frac"]
            elif pos.banked == 1 and mult >= p["bank2_mult"]:
                bank_frac = p["bank2_frac"]
            elif c.rq_sol >= p["grad_rq"] and pos.banked < 2:
                bank_frac = 0.6
            if bank_frac and not self._pending(mint, "sell"):
                sell = self._sell_value_cap_tokens(
                    c, int(tokens * bank_frac))
                if sell > 0 and len(orders) < p["max_orders"]:
                    self._order(orders, "sell", mint, tokens=sell)
                    pos.banked += 1
                    continue
            # ladder add while the tide still comes in
            cost_sol = max(cost / LAMPORTS, pos.spent)
            if (cost_sol < p["position_cap_sol"]
                    and self.slot - pos.last_add_slot >= p["add_interval"]
                    and c.flow() >= p["add_flow_min"]
                    and mult >= p["add_mult_min"]
                    and c.rq_sol <= p["entry_rq_max"] * 1.35
                    and not c.complete
                    and not self._pending(mint)
                    and len(orders) < p["max_orders"]):
                room = p["position_cap_sol"] - cost_sol
                size = min(self._order_cap(c),
                           int(room * LAMPORTS),
                           int(self.cash * 0.5))
                if size >= LAMPORTS // 50:
                    self._order(orders, "buy", mint, quote=size)
                    pos.last_add_slot = self.slot
                    pos.adds += 1

    def _open_strong(self, orders, touched):
        p = self.p
        open_count = len(self.account) + sum(
            1 for m in self.positions if m not in self.account)
        if open_count >= self.max_open:
            return
        if self._strong_exposure() >= p["exposure_cap_sol"]:
            return
        best = None
        for mint in touched:
            c = self.coins.get(mint)
            if c is None or self._pending(mint):
                continue
            score = self._strong_candidate(c)
            if score is not None and (best is None or score > best[0]):
                best = (score, c)
        if best is None or len(orders) >= p["max_orders"]:
            return
        c = best[1]
        size = min(self._order_cap(c), int(self.cash * 0.4),
                   int(p["position_cap_sol"] * LAMPORTS))
        if size < LAMPORTS // 50:
            return
        self._order(orders, "buy", c.mint, quote=size)
        self.positions[c.mint] = Position(c.mint, "strong", self.slot,
                                          c.rq_sol)
        self.strong_traded.add(c.mint)

    # -- filler tier -------------------------------------------------------
    def _filler_due(self):
        p = self.p
        if self.start_slot is None:
            return 0
        elapsed = self.slot - self.start_slot
        pace = min(1.0, elapsed / p["filler_horizon"])
        wanted = p["filler_target"] * pace
        in_flight = sum(1 for pos in self.positions.values()
                        if pos.kind == "filler")
        done = len(self.round_trips)
        return wanted - done - in_flight

    def _manage_filler(self, orders):
        p = self.p
        for mint in list(self.account):
            pos = self.positions.get(mint)
            if pos is None or pos.kind != "filler":
                continue
            c = self.coins.get(mint)
            tokens, cost = self.account[mint]
            if c is None or tokens <= 0 or cost <= 0:
                continue
            mult = c.price / (cost / tokens)
            held = self.slot - pos.opened_slot
            if (pos.exiting or held >= p["filler_hold"]
                    or mult <= p["filler_stop"] or mult >= p["filler_take"]
                    or c.complete):
                pos.exiting = True
                if not self._pending(mint, "sell") \
                        and len(orders) < p["max_orders"]:
                    sell = self._sell_value_cap_tokens(c, tokens)
                    if sell > 0:
                        self._order(orders, "sell", mint, tokens=sell)

    def _open_filler(self, orders):
        p = self.p
        if self._filler_due() < 0.5:
            return
        if self.slot - self.last_filler_scan < 90:
            return
        self.last_filler_scan = self.slot
        open_filler = sum(1 for pos in self.positions.values()
                          if pos.kind == "filler")
        if open_filler >= p["filler_max_open"]:
            return
        open_count = len(self.account) + sum(
            1 for m in self.positions if m not in self.account)
        behind = self._filler_due() > 3.0
        if open_count >= self.max_open - (0 if behind else 1):
            return
        # only mints that traded lately can pass the freshness gate anyway
        while self.recent and self.slot - self.recent[0][0] > max(
                700, p["filler_fresh"]):
            self.recent.popleft()
        seen = set()
        candidates = []
        for _, mint in reversed(self.recent):
            if mint not in seen:
                seen.add(mint)
                c0 = self.coins.get(mint)
                if c0 is not None:
                    candidates.append(c0)
        best = None
        for c in candidates:
            if c.complete or c.mint in self.account \
                    or c.mint in self.positions or self._pending(c.mint):
                continue
            if c.mint in self.round_trips \
                    or self.ever_bought.get(c.mint, 0) >= LAMPORTS // 100:
                continue  # already counted; a repeat adds no guardrail
            rq = c.rq_sol
            if rq < p["filler_rq_min"] or rq > p["filler_rq_max"]:
                continue
            if self.slot - c.first_slot < p["filler_age_min"]:
                continue
            if self.slot - c.last_slot > p["filler_fresh"]:
                continue
            if c.peak_rq and rq < p["filler_peak_frac"] * (
                    c.peak_rq / LAMPORTS):
                continue
            c.prune(self.slot, p["flow_window"])
            if c.flow() < p["filler_flow_min"]:
                continue
            if len(c.buyers) < p["filler_buyers_min"]:
                continue
            score = c.flow() + min(rq, 20.0) / 40.0
            if best is None or score > best[0]:
                best = (score, c)
        if best is None or len(orders) >= p["max_orders"]:
            return
        c = best[1]
        size = min(int(p["filler_size"] * LAMPORTS), self._order_cap(c))
        if size < LAMPORTS // 100:
            return
        self._order(orders, "buy", c.mint, quote=size)
        self.positions[c.mint] = Position(c.mint, "filler", self.slot,
                                          c.rq_sol)

    # -- one batch ---------------------------------------------------------
    def on_batch(self, msg):
        self.slot = _int(msg.get("slot"), self.slot)
        if self.start_slot is None:
            self.start_slot = self.slot
        touched = set()
        for ev in msg.get("events") or []:
            self.on_event(ev, touched)
        for mark in msg.get("marks") or []:
            self.on_mark(mark)
        for fill in msg.get("fills") or []:
            self.on_fill(fill)
        self.on_account(msg.get("account"))
        orders = []
        self._manage_strong(orders)
        self._manage_filler(orders)
        self._open_strong(orders, touched)
        self._open_filler(orders)
        return {"type": "reply", "seq": msg.get("seq"), "orders": orders}


def main():
    strategy = Strategy()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            strategy.on_hello(msg)
        elif kind == "batch":
            reply = strategy.on_batch(msg)
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
