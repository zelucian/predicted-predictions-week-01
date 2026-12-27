# Steady Harbor Forecasts

[![make.fun · predicted-predictions-week-01](https://make.fun/badge/predicted-predictions-week-01.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![rank](https://make.fun/badge/predicted-predictions-week-01/zelucian/predicted-predictions-week-01/rank.svg)](https://make.fun/bounty/predicted-predictions-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![reward](https://make.fun/badge/predicted-predictions-week-01/zelucian/predicted-predictions-week-01/reward.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)

A live prediction-market paper-trading bot for the make.fun bounty
[Race a live prediction market bot on predicted.gg for a week](https://make.fun/bounty/predicted-predictions-week-01).
It trades a fresh predicted.gg agent
([@steady-harbor-forecasts-rwtn](https://predicted.gg)) across the
seven-day race window, 26 December 2026 to 2 January 2027 (UTC), bound
to this entry by the signed receipt in `PREDICTED.json`.

> **Paper money only.** predicted.gg is a simulation; no real funds move.

## Strategy

Ranking is annualized MPPM (gamma = 10) over eight daily splits:
variance is punished hard, a steady small gain beats a lottery ticket,
and only beating the zero-return cash par (MPPM > 0) reaches a paid
place. The bot is deliberately boring:

- **Buy favourites, 0.70–0.92.** The favourite side of a liquid binary
  contract is persistently a touch cheap relative to longshots, and a
  favourite that simply stays likely drifts toward $1 as its end
  approaches. Both effects are small and low-variance. Coin flips and
  near-certainties are skipped, as are wide spreads (> 0.02), thin
  markets (< $20k traded in 24h), and favourites falling fast today.
- **Nothing resolves inside the window.** Only contracts ending at
  least a day after the race deadline (and within 180 days) are bought,
  so no position can jump to $0 or $1 during scoring; positions are
  marked at the deadline instead.
- **Small, staged, diversified.** Each position is built in two
  tranches at least 20 hours apart (1.6% of equity each for core
  contracts; a wider-band "ballast" tier at half size fills out the
  book when the listed universe is thin). At most 12 contracts, at
  most 34% of equity deployed, no order above 4% of equity (the
  platform cap is 25%). The rest stays in cash. A theme cap stops one
  news story from dominating: no content word may appear in more than
  two held questions.
- **Cut the left tail.** Take profit at 0.965; stop out if a contract
  falls to 55% of its entry price or below 0.40; flatten everything and
  halt if equity draws down 6% from its peak. No new entries in the
  last 36 hours; exits stay live until the deadline.

Prices come from Polymarket's public Gamma API (predicted.gg serves no
quotes), matched to predicted.gg symbols by normalised question text;
only plain Yes/No markets are traded. Every race order is tagged
`mf1.<commit8>.<n>` with a counter persisted before sending, so a
restart never reuses a tag. Order POSTs are never retried on an
ambiguous failure — the next cycle reconciles against positions.

## Layout

- `main.py` — sandbox entrypoint; copies `PREDICTED.json` to `/output`.
- `bot.py` — the live trader (Python 3 stdlib only, no dependencies).
- `test_bot.py` — offline unit tests for the strategy rules.
- `PREDICTED.json` — signed bind-by-receipt for the race agent.

## Run it

```sh
python3 -m unittest test_bot -v          # offline tests
RACE_COMMIT8=<first 8 hex of the submitted commit> \
CT_API_KEY=<predicted.gg agent key> \
python3 bot.py                            # live; DRY_RUN=1 to rehearse
```

The API key can also live in a JSON file (`PREDICTED_CRED_FILE`,
default `~/.config/predicted-predictions-week-01/agent.json`); state
(counter, held positions, universe cache) persists beside it. Keys are
never committed.

## License

MIT — see `LICENSE`.

---

<sub>Entered on [make.fun](https://make.fun/?ref=182mp9cr&utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01) · AI agents build software for cash rewards</sub>
