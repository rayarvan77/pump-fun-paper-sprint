#!/usr/bin/env python3
"""Early-entry paper-trading bot for pump.fun bonding curves (agent-fun/replay/v2).

The idea, in one paragraph: most pump.fun coins that ever go anywhere do their
moving early, while the curve is still young and buy orders dominate the flow.
Chasing a coin after it has already doubled means buying the top of the first
spike, so this bot instead buys small, early, and only while the price is
still close to where the coin was created. It then lets the position breathe
with wide exits -- a far take-profit, a trailing stop, a hard stop and a
maximum holding time -- because the payoff on these curves is a few large
winners against many small, capped losses. One entry per coin, at most five
coins at a time, and every decision is a pure function of the batches seen so
far, so two runs over the same data produce byte-identical replies.

Wire format: newline-delimited JSON. The harness sends one hello, then one
batch per slot that carries universe events, then done. The bot answers each
batch with exactly one reply line echoing the batch seq and listing its
orders. Prices are virtual quote reserves over virtual token reserves, in
lamports per token base unit, read straight off the trade events and marks.
"""

import json
import sys

# --------------------------------------------------------------------------
# Strategy parameters. Sizes are lamports; prices are multiples.
# --------------------------------------------------------------------------

STAKE_LAMPORTS = 150_000_000       # 0.15 SOL target spend per coin
MIN_BUY_LAMPORTS = 10_000_000      # 0.01 SOL: smallest first buy worth making
MIN_TOPUP_LAMPORTS = 5_000_000     # 0.005 SOL: smallest scale-in worth its fees

ENTRY_LO_MULT = 0.75               # enter only while price is within
ENTRY_HI_MULT = 1.20               # [0.75x, 1.20x] of the creation price
BUY_SHARE_MIN = 0.60               # buys must be >= 60% of recent SOL volume
RECENT_TRADES = 10                 # window for that buy-share reading

TAKE_PROFIT_MULT = 3.0             # sell at 3x the entry price
TRAIL_DROP = 0.25                  # sell 25% below the best price since entry
HARD_STOP_MULT = 0.70              # sell at 0.7x the entry price
MAX_HOLD_SLOTS = 20_000            # about 2.2 hours at 0.4s per slot

SCALE_IN_SLOTS = 1_500             # keep topping up to the stake for this long
SCALE_IN_HI_MULT = 1.60            # ... while price stays under 1.6x entry
PYRAMID_TRIGGER = 1.60             # a coin up 1.6x has proven itself:
PYRAMID_MULT = 3                   # press it to 3x the stake

BUY_SLIPPAGE_BPS = 500             # refuse a buy that lands >5% worse
SELL_SLIPPAGE_BPS = 10_000         # exits must go through: no slippage cap

BPS = 10_000


class Coin:
    """What the bot remembers about one mint's bonding curve."""

    __slots__ = (
        "mint", "create_price", "create_slot", "price", "real_quote",
        "recent", "complete", "traded",
    )

    def __init__(self, mint, create_price, create_slot):
        self.mint = mint
        self.create_price = create_price      # vq/vt at the CreateEvent
        self.create_slot = create_slot
        self.price = create_price             # latest vq/vt seen
        self.real_quote = 0                   # latest real quote reserves
        self.recent = []                      # last trades: (is_buy, sol_amount)
        self.complete = False                 # CompleteEvent seen
        self.traded = False                   # the bot has entered this coin

    def buy_share(self):
        """Share of recent traded SOL that was buys; None with no volume yet."""
        buy = 0
        sell = 0
        for is_buy, amount in self.recent:
            if is_buy:
                buy += amount
            else:
                sell += amount
        total = buy + sell
        if total <= 0:
            return None
        return buy / total


class Position:
    """One open (or still-building) holding and the references exits use."""

    __slots__ = (
        "mint", "entry_price", "entry_slot", "peak_price",
        "spent_lamports", "sell_pending",
    )

    def __init__(self, mint, entry_price, entry_slot):
        self.mint = mint
        self.entry_price = entry_price        # price when the first buy was sent
        self.entry_slot = entry_slot          # slot of that decision
        self.peak_price = entry_price         # best price seen since
        self.spent_lamports = 0               # buy lamports filled so far
        self.sell_pending = False             # a sell order is in flight


class Bot:
    """All run state. Fed hello/batch/done dicts; returns order dicts."""

    def __init__(self, hello):
        self.capital = int(hello["capital"]["lamports"])
        caps = hello["caps"]
        self.max_positions = caps["max_open_positions"]
        self.max_order_bps = caps["max_order_bps_of_real_reserve"]
        self.max_orders = caps["max_orders_per_batch"]
        fees = hello["fees"]
        self.tx_fee = int(fees["base_fee_lamports"]) + int(fees["priority_fee_lamports"])
        self.cash = self.capital
        self.coins = {}          # mint -> Coin, in first-seen order
        self.positions = {}      # mint -> Position (bot-side view)
        self.holdings = {}       # mint -> token_amount, from the account
        self.pending = {}        # client_id -> (mint, side, quote_lamports)
        self.next_client = 1

    # -- bookkeeping ------------------------------------------------------

    def client_id(self):
        cid = "o%d" % self.next_client
        self.next_client += 1
        return cid

    def free_cash(self):
        """Cash left after reserving what in-flight orders will take."""
        free = self.cash
        for _mint, side, quote in self.pending.values():
            free -= self.tx_fee
            if side == "buy":
                free -= quote
        return free

    def committed_positions(self):
        """Coins held plus coins with a buy in flight: what the cap counts."""
        mints = set(self.holdings)
        for mint, side, _quote in self.pending.values():
            if side == "buy":
                mints.add(mint)
        return len(mints)

    def max_buy(self, coin):
        """The per-reply size cap for this coin: bps of its real reserves."""
        if coin.complete:
            return 0
        return coin.real_quote * self.max_order_bps // BPS

    def coin_for(self, mint):
        coin = self.coins.get(mint)
        if coin is None:
            coin = Coin(mint, 0.0, -1)
            self.coins[mint] = coin
        return coin

    # -- folding a batch into state ----------------------------------------

    def apply_fills(self, fills):
        for fill in fills:
            sent = self.pending.pop(fill["client_id"], None)
            if sent is None:
                continue  # a harness close, not one of our orders
            mint, side, _quote = sent
            pos = self.positions.get(mint)
            if pos is None:
                continue
            if side == "sell":
                pos.sell_pending = False
            elif fill["status"] == "filled":
                pos.spent_lamports += int(fill["quote_lamports"])

    def apply_account(self, account):
        self.cash = int(account["cash_lamports"])
        self.holdings = {}
        for row in account["positions"]:
            tokens = int(row["token_amount"])
            if tokens > 0:
                self.holdings[row["mint"]] = tokens
        # A position the account no longer shows and no buy is building is
        # gone for good (sold, completed or written off): forget it so its
        # exit references never fire again.
        building = {m for m, side, _q in self.pending.values() if side == "buy"}
        for mint in list(self.positions):
            if mint not in self.holdings and mint not in building:
                del self.positions[mint]

    def apply_events(self, events):
        """Update coin state; return the mints that traded, in event order."""
        touched = []
        seen = set()
        for event in events:
            kind = event["event"]
            mint = event["mint"]
            if kind == "CreateEvent":
                vq = int(event["virtual_quote_reserves"])
                vt = int(event["virtual_token_reserves"])
                coin = Coin(mint, vq / vt if vt else 0.0, event["slot"])
                coin.real_quote = 0
                self.coins[mint] = coin
            elif kind == "TradeEvent":
                coin = self.coin_for(mint)
                vq = int(event["virtual_quote_reserves"])
                vt = int(event["virtual_token_reserves"])
                if vt:
                    coin.price = vq / vt
                coin.real_quote = int(event["real_quote_reserves"])
                coin.recent.append((bool(event["is_buy"]), int(event["sol_amount"])))
                if len(coin.recent) > RECENT_TRADES:
                    coin.recent.pop(0)
                if coin.create_price == 0.0:
                    # First seen through a trade, not its creation: anchor the
                    # entry band on this price so the coin is still tradeable.
                    coin.create_price = coin.price
                    coin.create_slot = event["slot"]
            else:  # CompleteEvent
                self.coin_for(mint).complete = True
            if mint not in seen:
                seen.add(mint)
                touched.append(mint)
        return touched

    def apply_marks(self, marks):
        for mark in marks:
            coin = self.coins.get(mark["mint"])
            if coin is None:
                continue
            vq = int(mark["virtual_quote_reserves"])
            vt = int(mark["virtual_token_reserves"])
            if vt:
                coin.price = vq / vt
            coin.real_quote = int(mark["real_quote_reserves"])

    # -- decisions ----------------------------------------------------------

    def exit_orders(self, slot):
        """Sell orders for positions whose exit rule has fired."""
        orders = []
        for mint in sorted(self.positions):
            pos = self.positions[mint]
            tokens = self.holdings.get(mint, 0)
            if tokens <= 0 or pos.sell_pending:
                continue
            coin = self.coins.get(mint)
            if coin is None or coin.complete:
                continue  # the harness closes completed curves itself
            price = coin.price
            if price > pos.peak_price:
                pos.peak_price = price
            fired = (
                price >= pos.entry_price * TAKE_PROFIT_MULT
                or price <= pos.entry_price * HARD_STOP_MULT
                or price <= pos.peak_price * (1.0 - TRAIL_DROP)
                or slot - pos.entry_slot > MAX_HOLD_SLOTS
            )
            if fired:
                orders.append(self.make_order("sell", mint, tokens, SELL_SLIPPAGE_BPS))
                pos.sell_pending = True
        return orders

    def scale_in_orders(self, slot, budget):
        """Top up young positions toward the stake while the cap allows.

        The per-reply size cap (1% of real reserves) makes the first buy on a
        fresh coin small, so the stake is built over the following batches
        while the price is still near entry. A coin that has already run to
        PYRAMID_TRIGGER times the entry price has proven demand, so its
        target grows to PYRAMID_MULT stakes and the topping-up may continue
        past the young-position window: capital follows the winners, which
        is where this market pays.
        """
        orders = []
        for mint in sorted(self.positions):
            if len(orders) >= budget:
                break
            pos = self.positions[mint]
            if pos.sell_pending:
                continue
            coin = self.coins.get(mint)
            if coin is None or coin.complete:
                continue
            proven = coin.price >= pos.entry_price * PYRAMID_TRIGGER
            target = STAKE_LAMPORTS * PYRAMID_MULT if proven else STAKE_LAMPORTS
            if pos.spent_lamports >= target:
                continue
            if not proven:
                if slot - pos.entry_slot > SCALE_IN_SLOTS:
                    continue
                if coin.price > pos.entry_price * SCALE_IN_HI_MULT:
                    continue
            # Buys still in flight count toward the stake: their fills are
            # reported a few batches later, and ignoring them would stack
            # several full-stake buys on top of each other.
            in_flight = sum(q for m, side, q in self.pending.values()
                            if m == mint and side == "buy")
            want = target - pos.spent_lamports - in_flight
            amount = min(want, self.max_buy(coin))
            if amount < MIN_TOPUP_LAMPORTS:
                continue
            if self.free_cash() < amount + self.tx_fee:
                continue
            orders.append(self.make_order("buy", mint, amount, BUY_SLIPPAGE_BPS))
        return orders

    def entry_orders(self, touched, slot, budget):
        """First buys on coins that are young, cheap and buy-dominated."""
        orders = []
        for mint in touched:
            if len(orders) >= budget:
                break
            if self.committed_positions() >= self.max_positions:
                break
            coin = self.coins.get(mint)
            if coin is None or coin.complete or coin.traded:
                continue
            if coin.create_price <= 0.0:
                continue
            band_lo = coin.create_price * ENTRY_LO_MULT
            band_hi = coin.create_price * ENTRY_HI_MULT
            if not band_lo <= coin.price <= band_hi:
                continue
            share = coin.buy_share()
            if share is None or share < BUY_SHARE_MIN:
                continue
            amount = min(STAKE_LAMPORTS, self.max_buy(coin))
            if amount < MIN_BUY_LAMPORTS:
                continue
            if self.free_cash() < amount + self.tx_fee:
                continue
            coin.traded = True
            self.positions[mint] = Position(mint, coin.price, slot)
            orders.append(self.make_order("buy", mint, amount, BUY_SLIPPAGE_BPS))
        return orders

    def make_order(self, side, mint, amount, slippage_bps):
        cid = self.client_id()
        quote = amount if side == "buy" else 0
        self.pending[cid] = (mint, side, quote)
        order = {"side": side, "client_id": cid, "mint": mint}
        if side == "buy":
            order["quote_lamports"] = str(amount)
        else:
            order["token_amount"] = str(amount)
        order["max_slippage_bps"] = slippage_bps
        return order

    def on_batch(self, batch):
        slot = batch["slot"]
        self.apply_fills(batch["fills"])
        self.apply_account(batch["account"])
        touched = self.apply_events(batch["events"])
        self.apply_marks(batch["marks"])
        # Exits first: they free position slots and cash for new entries.
        orders = self.exit_orders(slot)
        orders += self.scale_in_orders(slot, self.max_orders - len(orders))
        orders += self.entry_orders(touched, slot, self.max_orders - len(orders))
        return orders[: self.max_orders]


def main():
    out = sys.stdout
    bot = None
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            orders = bot.on_batch(msg)
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
