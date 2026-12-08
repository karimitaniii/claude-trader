# [claude-trader](https://github.com/karimitaniii/claude-trader)

Looking for a tested edge in US stocks that beats just holding QQQ. Trades are rule-based, held for days to weeks and
set off by events. **Paper trading only** (Alpaca paper account).

## Ideas, tested one at a time

1. Price drift after earnings, in small and mid-size companies
2. Insider buying (SEC Form 4), especially several insiders at one small company
3. Stocks joining or leaving an index
4. Short-term bounce in less liquid names

Later: macroeconomic data, machine learning, AI reading financial statements and earnings calls, politicians' trades.

An idea gets money only if it passes the research standard in `DECISIONS.md`. If none does, the answer is QQQ.

## Where it stands

The price data and measuring tools are in place. No idea has been tested yet and nothing trades.

```
claude-trader/
├── data.py          # daily closes (yfinance cache) and the 13-week T-bill rate
├── us_universe.py   # today's US common stocks, daily price/volume cache, liquidity floor
├── factors.py       # Ken French factors and the alpha regression
├── risk.py          # position cap, sell-off rule, drawdown kill switch
├── broker.py        # Alpaca PAPER-only wrapper
├── universe_data/   # the stock listing
└── tests/           # pytest
```

## Setup

Python 3.11:

```bash
python3.11 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m pytest
```

See `CLAUDE.md` for the rules, limitations and roadmap.
