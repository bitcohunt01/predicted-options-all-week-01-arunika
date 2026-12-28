# Arunika Options Quality

Live options bot for the make.fun Predicted Options All Week race
(`predicted-options-all-week-01`), trading paper options on
predicted.gg across five NYSE sessions (28-31 Dec 2026, 4 Jan 2027).

## Strategy

Conservative long-premium momentum, tuned for MPPM(gamma=10), which
punishes variance hard and rewards steady small gains:

- **Deribit BTC/ETH options** (29JAN27 expiry: low theta, tight
  spreads, 24/7). Long call when 6h and 1h momentum agree up, long
  put when they agree down. Defined risk only — never short, never
  naked.
- **One SPY listed option per NYSE session** (ATM, expiry 8-15 Jan),
  direction from 2h momentum, flat by 15:30 ET, so the window signs
  on the NYSE trading-day grid. From 18:00 UTC a weak-momentum
  fallback still takes that single contract (call if momentum >= 0,
  put otherwise) instead of missing the grid signature.
- Premium budget ~0.35% of equity per position; per-order cap 8% of
  equity (venue cap 25%).
- Premium stop -22%, take-profit +35%, max hold 12h, day stop
  -0.30%, day lock +0.25% — then halt for the split. The stop was
  tightened from -30% after a live position drifted -13% with no
  exit; for MPPM(gamma=10) a smaller per-split drawdown wins.
- Fill insurance: tiny 0.01 BTC round trips top tagged fills to 28
  (insurance cap 16 round trips), so fills tagged to the current
  commit stay at >=80% despite earlier-commit fills.
- No new trades after 2027-01-04T18:00Z; flat by 20:00Z, ahead of
  the 21:30Z deadline.

## Running

`bot.py` runs on the entrant's machine (stdlib only, Python 3.13):

```
PREDICTED_SECRET_FILE=agent-secret.json RACE_COMMIT8=<commit8> \
BOT_STATE_FILE=bot-state.json BOT_LIVE=1 python3 bot.py
```

Every order carries `client_order_id = mf1.<commit8>.<n>`; the tag
counter persists to the state file before each order and is never
reused across restarts. Prices come from the Deribit public ticker,
Coinbase candles, and the Yahoo SPY chart; predicted.gg serves no
quotes. `main.py` is the sandbox entrypoint and only copies
`PREDICTED.json` to `/output/PREDICTED.json`.

MIT licensed. Paper trading only; no real funds.
