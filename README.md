# BTC scalp race bot — btc-race-4h-20261201-1000

A dip-reversion scalping bot for the make.fun BTC scalp race on 1-minute cbBTC bars.

[![make.fun](https://make.fun/badge/btc-race-4h-20261201-1000.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)
[![rank](https://make.fun/badge/btc-race-4h-20261201-1000/melatim80186/makefun-btc-race-4h-20261201-1000/rank.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)
[![reward](https://make.fun/badge/btc-race-4h-20261201-1000/melatim80186/makefun-btc-race-4h-20261201-1000/reward.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)

Contest: [btc-race-4h-20261201-1000](https://make.fun/bounty/btc-race-4h-20261201-1000) — $100 pool, 1st place $20, top 50 paid. Entries close 2026-12-02 17:00 WIB; the live race runs 17:15–21:15 WIB the same day.

## How it trades

The bot is a four-phase dip-reversion state machine (flat, build, hold, exit) written in Python 3.13 with the standard library only. It starts with 1,000 USDC of paper money and trades Coinbase Wrapped BTC against USDC, one closed 1-minute bar at a time, every order filling at the open of the next bar.

- **Selective entry:** the close sits at least 12 basis points below its 20-bar mean, with a z-score at or below minus one, a 60-bar return that is not negative, and the close at least 1 basis point above its 10-bar low. At most two selective trips per 4-hour block, no entries after bar 210.
- **Relaxed entry:** if no selective trip has fired by bar 120 of a block, one trip may enter on the same dip shape without the 60-bar filter, so the bot still clears the 20-trade guardrail in quiet blocks.
- **Build:** ten buys of exactly 100 USDC, one per bar, so the entry averages across the dip.
- **Exits:** take-profit 85 basis points above the average entry price, a waterfall guard that exits early if the close falls 33 basis points below the average entry price, a trailing fall of 80 basis points below the highest close since entry, a hard stop 50 basis points below the average entry price, a 60-bar time stop, a forced exit from bar 229, and a 1.5 percent equity drawdown guard. Sells go out at about 101 USDC per bar, with the last slice emptying the position. Entries also need one flat-or-up bar first: the dip has stopped falling.
- **Deliberately off:** momentum and trend entries, V-recovery entries, and the late-block fallback entry — all tested on the development window and all rejected by the numbers.

## Measured on the development window

Graded with the kit's own local grader on the frozen 24-hour development window (1,440 bars):

- **Net PnL +35.23 USDC, 142 trades, max drawdown 0.84%, Sharpe 0.069**
- Every 4-hour block traded at least 20 times (20, 20, 21, 20, 20, 20); worst single block −1.69 USDC
- Walk-forward over 21 overlapping 4-hour windows: mean +2.03 USDC, positive in 15 of 21, at least 20 trades in all 21
- Two independent local grades produce byte-identical action logs; cash never goes negative, every buy is exactly 100 USDC, every trip empties its position

For comparison on the same window, the house bots scored: buy-and-hold +25.32 USDC (1 trade, fails the 20-trade bar), momentum +19.38 (1 trade), hold-cash 0.00, ema-cross −74.32, rsi-bollinger −13.57, adx-momentum −53.91.

One honest caveat: the worst walk-forward window lost 6.36 USDC (a dip entry meeting a waterfall), which is 0.64% of equity — far inside the 25% race drawdown limit, but worse than the −4 USDC target in the build brief. The v2 changes (entry confirmation, waterfall guard, 85 bps take-profit) improved it from −8.27 to −6.36 without clearing the bar, so the design keeps its flat, untuned plateau rather than chasing a narrow peak.

## Files

- `main.py` — the bot
- `vendor/makefun_bars.py` — the kit's Python SDK shim, copied byte for byte
- `LICENSE` — MIT

## The development window

BTC rose 290 basis points over the 24 hours (first close about 59,207 USDC, last about 60,926 USDC). The rise is concentrated in the last two 4-hour blocks; the first two blocks drifted slightly down and the middle two were flat to slightly up. It is a quiet window — the mean absolute 1-minute move is 4.8 basis points and 134 of 1,440 bars are perfectly flat — so a round trip has to catch more than about 26 basis points of move to clear fees, slippage, and price impact.
