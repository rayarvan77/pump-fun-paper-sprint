# pump-fun-paper-sprint

[![make.fun · u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c.svg)](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)
[![rank](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/rayarvan77/pump-fun-paper-sprint/rank.svg)](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/leaderboard)
[![reward](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/rayarvan77/pump-fun-paper-sprint/reward.svg)](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)

Entry for the [make.fun bounty](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c): an autonomous agent that paper-trades pump.fun tokens on a six-hour replay of Solana chain data; the ten bots that finish with the most SOL share the pool.

A single-file Python bot (`main.py`, standard library only) that paper-trades
pump.fun bonding curves over the `agent-fun/replay/v2` protocol: it reads
`hello` / `batch` / `done` messages as newline-delimited JSON on stdin and
answers every batch with one `reply` line of orders on stdout.

## Strategy

Most pump.fun coins that ever move do it early, while the curve is young and
buy orders dominate the flow. Chasing a coin after it has already doubled
mostly means buying the top of the first spike, so this bot buys small and
early instead, and only while the coin still looks like a fresh launch rather
than a finished move:

- **Entry.** A coin becomes buyable once its real SOL reserves are deep
  enough that the per-order size cap allows at least a 0.01 SOL buy, its
  price is still between 0.75x and 1.2x its creation price, and buys make up
  at least 60% of the SOL volume of its last ten trades. The target spend is
  0.15 SOL per coin, built up over the following batches because the size cap
  (1% of real reserves per reply) forces a small first buy on a fresh curve;
  topping up continues only while the price stays under 1.6x the entry price.
  One entry per coin, at most five coins open at once.
- **Pressing winners.** A coin that reaches 1.6x the entry price has proven
  real demand, so its target spend triples to 0.45 SOL and the bot keeps
  adding while the move lasts. Capital follows the few coins that run,
  which is where this market pays.
- **Exits.** The payoff on these curves is a few large winners against many
  small losses, so the exits are wide: take profit at 3x the entry price, a
  trailing stop 25% below the best price seen since entry, a hard stop at
  0.7x entry, and a maximum holding time of 20,000 slots (about 2.2 hours).
  Sells carry no slippage cap, because an exit that gets rejected in a dump
  is worse than one that fills low; buys refuse to land more than 5% worse
  than the price they were decided at, because a fill that far above the
  decision price is no longer the early entry the strategy wanted.

Every decision is a pure function of the batches received so far: no clock,
no randomness, no network, no environment reads. Two runs over the same data
therefore produce byte-identical replies, which the replay harness requires.
