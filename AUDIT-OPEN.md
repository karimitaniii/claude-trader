# Open audit findings

Only what still applies to the kept code. The full list for the old strategies is in the git tag
`old-strategies-final`. Item numbers are the old ones.

| # | Finding | Where | Severity |
|---|---|---|---|
| 27 | An account equity of 0 on the first check fires the kill switch | `risk.py` `KillSwitch` | Low |
| 28 | Any order side other than "buy" is sent as a sell; a mistyped risk group name caps nothing | `broker.py`, `risk.py` | Low |
| 30 | A failed download can overwrite a good price cache, and the retry is lost when the first reply is empty; the T-bill download is not checked | `data.py` | Medium |
| 32 | The T-bill cache is never refreshed on its own, and is not keyed by start date (default 2013; research data starts 2009) | `data.py` `load_risk_free` | Medium |
| 38 | Unpinned third-party plugin marketplace; no dependency vulnerability scan | `.claude/settings.json` | Low |
| 42 | A price cache with no end date never expires | `data.py` `load_prices` | Low |
| 43 | An outage can record good symbols as having no data until `refresh=True` | `us_universe.py` `download_ohlcv` | Low |

Never tried against Alpaca: a sell, a liquidation, and a repeated `client_order_id`.
