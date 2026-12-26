---
name: call-scorer
description: Score logged trading calls on real prices after costs.
version: 0.1.0
author: Hermes Agent
license: MIT
platforms: [linux, macos]
metadata:
  hermes:
    tags: [Trading, Bitcoin, Backtest, Signals, Statistics]
    category: finance
    related_skills: [hyperliquid]
---

# Call Scorer Skill

Reads the trading calls a Hermes agent has already logged, replays each one on 1-minute
Binance prices with delay, fees, slippage and funding, and gives one verdict per source:
keep (paper only), switch off, or not enough calls to tell. It never places an order and
has no code that could.

## When to Use

- The user asks whether a signal channel, a trading job or a monitor is any good.
- The user wants a new trading idea tested, or calls recorded forward on paper.

Not for live trading, and not for predicting a price.

## Prerequisites

Python packages: `numpy pandas pyarrow scipy numba cryptography`. Public prices come from
Binance's archive; no key is needed. Set `CALLSCORER_DATA` to choose the price cache folder.

## How to Run

Use the `terminal` tool in the skill's `scripts/` folder.

1. `python3 callscorer/export_calls.py --out calls.sqlite` copies the trading messages. It
   opens the live database read-only and prints what it copied and what it left out.
2. `python -m callscorer.extract calls.sqlite --out run/` finds candidates. Every candidate
   ends as a call or as a reject with a reason.
3. `python -m callscorer.second_read make run/`, then read every line of `run/to_read.jsonl`
   by the rules in `references/second-reading.md`, best in a separate `delegate_task` agent
   that sees nothing else. Then `merge`, a third reader for `disputed.jsonl`, and `final`.
4. `python -m callscorer.seal run/final.json --public-key S/public.key --out sealed/`
   BEFORE any result is computed. 30% of the calls become unreadable here.
5. Score the open calls with `stats.score_source`.
6. A separate agent runs `python -m callscorer.final_scorer`, once per source.

## Quick Reference

| File | Job |
|---|---|
| `engine.py` | replay rules, in its first lines |
| `stats.py` | interval, random entries, holding Bitcoin, verdict |
| `rules.py` | thousands of other rules, corrected for luck |
| `seal.py`, `final_scorer.py`, `ledger.py` | sealed calls and prices, one attempt each |
| `forward.py` | paper trading: a call is stamped before its outcome is known |

## Pitfalls

- Recaps of finished trades look like calls. Reading them as calls lets hindsight in, so
  never skip step 3.
- Prices from 1 December 2026 are sealed. Only the final scorer may fetch them.
- Overlapping trades are one bet, not many. Do not judge a source by its number of calls.
- Fees must match the user's venue. Funding is Binance's, a stand-in for other venues.
- The export holds private chats. Never commit it, and never upload it unasked.
- Never switch a job off, and never place an order, without the user's explicit yes.

## Verification

`scripts/run_tests.sh tests/skills/test_call_scorer_engine.py -q`, and the matching
`_extract`, `_seal` and `_rules` files. The made-up log from `callscorer.synth` is for
finding bugs only; never report a result from it.
