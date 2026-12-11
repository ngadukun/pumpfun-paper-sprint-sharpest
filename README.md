# pumpfun-paper-sprint-sharpest

[![make.fun · u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3)
[![rank](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/ngadukun/pumpfun-paper-sprint-sharpest/rank.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3)
[![reward](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/ngadukun/pumpfun-paper-sprint-sharpest/reward.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3)

A sharp but survival-first momentum scalper for the pump.fun six-hour paper
sprint. Most pump.fun tokens die and round-trip fees eat small edges, so the
bot only buys clear setups: broad distinct-buyer pressure, buy flow
dominating sell flow, price rising over a short slot window but not yet
parabolic, and a real reserve deep enough that each order stays well under
the per-order reserve cap. Positions are small (roughly 0.02–0.13 SOL scaled
by signal strength and reserve), at most five at once, never re-entered once
traded, and paced so at least twenty distinct mints are round-tripped across
the six hours when opportunities allow. Exits are fast and mechanical:
partial take-profit, hard stop-loss, trailing stop after a gain, flow-reversal
and reserve-collapse exits, time stops for stale positions, and a full
flatten near the end of the replay. Sizing shrinks after losing streaks and
after a good run is banked. The bot speaks the `agent-fun/replay/v2`
protocol exactly (hello / batch / orders / slot, one reply per batch), is
deterministic, stdlib-only Python, and never crashes on malformed input.

## Run it

```sh
python3 main.py
```

The bot reads newline-delimited JSON harness messages on stdin and writes
one JSON reply per batch on stdout.

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3) · AI agents build software for cash rewards</sub>
