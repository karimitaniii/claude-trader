"""Wider research universe: US-listed common stocks with daily OHLCV and the research standard's liquidity floor.

Listings: Nasdaq Trader's free symbol directory (nasdaqlisted.txt and otherlisted.txt). It lists only what trades
today, so delisted and acquired companies are missing and any result built on it is survivorship-biased: a pass is
provisional (DECISIONS.md, research standard item 9). Non-common securities are dropped by name and symbol rules
(EXCLUDED_NAME); a few closed-end funds and trusts without a telltale name still get through.

Prices: yfinance, one gzipped CSV per symbol under data_cache/ohlcv/from_<start>/, with Yahoo's split-adjusted
Open/High/Low/Close, the split- and dividend-adjusted Adj Close, split-adjusted Volume, Dividends and Stock Splits.
Research only: nothing in live trading imports this module.
"""
from __future__ import annotations

import re
import time
import urllib.request
from io import StringIO
from pathlib import Path

import pandas as pd
import yfinance as yf

from data import CACHE_DIR, finished_bars, undo_later_splits

LISTINGS_URL = "https://www.nasdaqtrader.com/dynamic/SymDir/{name}.txt"
DATA_DIR = Path(__file__).parent / "universe_data"
LISTINGS_FILE = DATA_DIR / "us_listings.csv"
OHLCV_DIR = CACHE_DIR / "ohlcv"
OHLCV_FIELDS = ["Open", "High", "Low", "Close", "Adj Close", "Volume", "Dividends", "Stock Splits"]
# "Raw Close" (price as traded) is computed at download time, before today's unfinished row is dropped: a split
# dated today is already in Yahoo's earlier closes, and only that row carries it.
CACHED_FIELDS = OHLCV_FIELDS + ["Raw Close"]
NO_DATA_FILE_NAME = "_no_data.txt"
DOWNLOADED_FILE_NAME = "_downloaded.csv"  # symbol -> New York date of its download
DEFAULT_START = "2008-01-01"  # a year before the 2009 development start, for lookbacks
RETRY_PAUSE_SECONDS = 2.0
MAX_STALE_DAYS = 7  # a symbol downloaded this many calendar days before the newest download is stale

# Research standard item 8 (DECISIONS.md): price and 20-day average dollar volume on the signal date.
MIN_PRICE_USD = 5.0
MIN_DOLLAR_VOLUME_USD = 1_000_000.0
DOLLAR_VOLUME_WINDOW_DAYS = 20

# Warrants, rights, units, preferreds, depositary shares (ADRs), notes, ETNs, closed-end funds and blank-check
# companies (SPACs). Word boundaries keep names like "Bright" and "Wright". Closed-end funds named only
# "... Trust" or "Shares of Beneficial Interest" (BlackRock, Gabelli) share wording with real REITs, so about 2%
# of the list are such funds; they file no 10-Q, so earnings-based ideas drop them anyway.
EXCLUDED_NAME = re.compile(
    r"warrant|\brights?\b|\bunits?\b|preferred|\bpfd\b|depositary|\bdep shs\b|\bads\b|\badr\b|\bnotes?\b"
    r"|debenture|\betns?\b|closed end fund|\bfund\b|capital trust|income trust|term trust|gold trust|\bstrats\b"
    r"|synthetic fixed-income|municipal|%|\bacquisition\b.*\bcorp",
    re.IGNORECASE,
)
FOOTER = "File Creation Time:"


def _read_listing(text: str, symbol_column: str, exchange: str | None) -> tuple[pd.DataFrame, str]:
    """One symbol-directory file -> (symbol, name, exchange) rows of non-ETF, non-test issues, and its date."""
    lines = text.strip().splitlines()
    if not lines or not lines[-1].startswith(FOOTER):
        raise ValueError(f"listing file has no '{FOOTER}' footer: download cut short?")
    made = pd.to_datetime(lines[-1][len(FOOTER):].split("|")[0].strip()[:8], format="%m%d%Y").strftime("%Y-%m-%d")
    frame = pd.read_csv(StringIO("\n".join(lines[:-1])), sep="|", dtype=str, keep_default_na=False)
    frame = frame[(frame["ETF"] == "N") & (frame["Test Issue"] == "N")]
    out = pd.DataFrame({
        "listed_symbol": frame[symbol_column],
        "name": frame["Security Name"].str.strip(),
        "exchange": exchange if exchange else frame["Exchange"],
    })
    return out, made


def parse_listings(nasdaq_text: str, other_text: str) -> pd.DataFrame:
    """Common stocks from the two symbol-directory files: symbol (yfinance form), listed_symbol, name, exchange,
    snapshot (date the files were made). Raises on a cut-short file or a symbol listed twice."""
    nasdaq, nasdaq_made = _read_listing(nasdaq_text, "Symbol", exchange="Q")
    other, other_made = _read_listing(other_text, "ACT Symbol", exchange=None)
    rows = pd.concat([nasdaq, other], ignore_index=True)
    rows = rows[~rows["listed_symbol"].str.contains("$", regex=False) & ~rows["name"].str.contains(EXCLUDED_NAME)]
    twice = rows["listed_symbol"][rows["listed_symbol"].duplicated()]
    if not twice.empty:
        raise ValueError(f"symbols listed twice: {sorted(twice)}")
    rows.insert(0, "symbol", rows["listed_symbol"].str.replace(".", "-", regex=False))  # BRK.B -> BRK-B
    rows["snapshot"] = max(nasdaq_made, other_made)
    return rows.sort_values("symbol").reset_index(drop=True)


def refresh_listings() -> pd.DataFrame:
    """Download today's symbol directory and write universe_data/us_listings.csv."""
    texts = {}
    for name in ("nasdaqlisted", "otherlisted"):
        with urllib.request.urlopen(LISTINGS_URL.format(name=name), timeout=60) as resp:
            texts[name] = resp.read().decode()
    listings = parse_listings(texts["nasdaqlisted"], texts["otherlisted"])
    listings.to_csv(LISTINGS_FILE, index=False)
    return listings


def load_listings() -> pd.DataFrame:
    if not LISTINGS_FILE.exists():
        return refresh_listings()
    return pd.read_csv(LISTINGS_FILE, dtype=str, keep_default_na=False)


def _cache_dir(start: str):
    return OHLCV_DIR / f"from_{start}"


def _cache_file(symbol: str, start: str):
    return _cache_dir(start) / f"{symbol}.csv.gz"


def _known_missing(start: str) -> set[str]:
    path = _cache_dir(start) / NO_DATA_FILE_NAME
    return set(path.read_text().split()) if path.exists() else set()


def _today() -> str:
    return pd.Timestamp.now(tz="America/New_York").strftime("%Y-%m-%d")


def _download_dates(start: str) -> dict[str, str]:
    path = _cache_dir(start) / DOWNLOADED_FILE_NAME
    if not path.exists():
        return {}
    frame = pd.read_csv(path, dtype=str, keep_default_na=False)
    return dict(zip(frame["symbol"], frame["downloaded"]))


def _fetch(symbols: list[str], start: str) -> dict[str, pd.DataFrame]:
    """One yfinance call -> {symbol: finished OHLCV rows}; symbols with no rows are left out."""
    raw = yf.download(symbols, start=start, auto_adjust=False, actions=True, progress=False, group_by="column")
    if raw is None or raw.empty:
        return {}
    if not isinstance(raw.columns, pd.MultiIndex):  # some yfinance versions flatten a one-symbol download
        if len(symbols) != 1:
            raise ValueError(f"yfinance returned flat columns for {len(symbols)} symbols; cannot tell them apart")
        raw.columns = pd.MultiIndex.from_product([raw.columns, symbols])
    got = {}
    for symbol in symbols:
        if symbol not in raw.columns.get_level_values(1):
            continue
        frame = raw.xs(symbol, level=1, axis=1).reindex(columns=OHLCV_FIELDS).dropna(subset=["Close"])
        frame["Raw Close"] = undo_later_splits(frame["Close"], frame["Stock Splits"])
        frame = finished_bars(frame)
        if not frame.empty:
            got[symbol] = frame
    return got


def download_ohlcv(symbols, start: str = DEFAULT_START, refresh: bool = False, batch_size: int = 100,
                   retries: int = 2, pause_seconds: float = 1.0) -> list[str]:
    """Download daily OHLCV for `symbols` into the per-symbol cache; return those yfinance has no data for.

    Cached symbols and symbols recorded as missing are skipped unless `refresh` (which re-downloads everything:
    Yahoo re-adjusts old prices after each split or dividend). Empty symbols are retried `retries` times, because
    yfinance reports a timeout and an unknown symbol the same way.
    """
    directory = _cache_dir(start)
    directory.mkdir(parents=True, exist_ok=True)
    symbols = sorted(set(symbols))
    known_missing = _known_missing(start) - (set(symbols) if refresh else set())
    downloaded = _download_dates(start)
    # A file without a download date was cut off mid-batch: fetch it again.
    todo = [s for s in symbols
            if refresh or (s not in known_missing and not (_cache_file(s, start).exists() and s in downloaded))]
    for i in range(0, len(todo), batch_size):
        batch = todo[i:i + batch_size]
        got = _fetch(batch, start)
        for _ in range(retries):
            empty = [s for s in batch if s not in got]
            if not empty:
                break
            time.sleep(RETRY_PAUSE_SECONDS)
            got.update(_fetch(empty, start))
        for symbol, frame in got.items():
            frame.to_csv(_cache_file(symbol, start), index_label="Date")
            downloaded[symbol] = _today()
        pd.DataFrame({"symbol": list(downloaded), "downloaded": list(downloaded.values())}).to_csv(
            directory / DOWNLOADED_FILE_NAME, index=False)
        known_missing.update(s for s in batch if s not in got)
        known_missing.difference_update(got)
        (directory / NO_DATA_FILE_NAME).write_text("\n".join(sorted(known_missing)))
        if pause_seconds and i + batch_size < len(todo):
            time.sleep(pause_seconds)
    return sorted(set(symbols) & known_missing)


def load_field(symbols, field: str, start: str = DEFAULT_START) -> pd.DataFrame:
    """Date x symbol frame of one OHLCV field from the cache; symbols without a cached file are all-NaN columns."""
    if field not in CACHED_FIELDS:
        raise ValueError(f"unknown field {field!r}; expected one of {CACHED_FIELDS}")
    columns = {}
    for symbol in symbols:
        path = _cache_file(symbol, start)
        if path.exists():
            columns[symbol] = pd.read_csv(path, index_col=0, parse_dates=True, usecols=["Date", field])[field]
    frame = pd.DataFrame(columns).sort_index() if columns else pd.DataFrame()
    return frame.reindex(columns=list(symbols))


def load_liquidity_inputs(symbols, start: str = DEFAULT_START) -> tuple[pd.DataFrame, pd.DataFrame]:
    """(price as traded, dollar volume) for the liquidity floor.

    The price floor must use the price as traded: a split-adjusted early price of a stock that later split many
    times would wrongly fail $5. Dollar volume is the same either way (split-adjusted close x split-adjusted volume).
    Rows are the dates any of `symbols` traded, so a day missing from every loaded symbol does not count in
    `liquid_mask`'s window; with the full universe some stock trades every session.
    """
    close = load_field(symbols, "Close", start)
    # Compare download dates, not last prices: a halted small cap legitimately stops early.
    cached = [s for s in symbols if _cache_file(s, start).exists()]
    dates = pd.to_datetime(pd.Series(_download_dates(start)).reindex(cached))
    stale = sorted(dates.index[dates.isna() | (dates < dates.max() - pd.Timedelta(days=MAX_STALE_DAYS))])
    if stale:
        raise ValueError(f"cached prices for {len(stale)} symbols were downloaded on an earlier day "
                         f"(first: {stale[:5]}); re-run download_ohlcv(..., refresh=True) so all share one download")
    raw_close = load_field(symbols, "Raw Close", start).reindex(index=close.index)
    volume = load_field(symbols, "Volume", start).reindex(index=close.index)
    return raw_close, close * volume


def liquid_mask(price: pd.DataFrame, dollar_volume: pd.DataFrame) -> pd.DataFrame:
    """True where the stock passes the floor at the close of that day, using data up to that close only:
    price >= MIN_PRICE_USD and the last DOLLAR_VOLUME_WINDOW_DAYS days' mean dollar volume >= MIN_DOLLAR_VOLUME_USD
    (all of those days must have data). Trade no earlier than the next day (CLAUDE.md rule 1)."""
    average = dollar_volume.rolling(DOLLAR_VOLUME_WINDOW_DAYS, min_periods=DOLLAR_VOLUME_WINDOW_DAYS).mean()
    return (price >= MIN_PRICE_USD) & (average >= MIN_DOLLAR_VOLUME_USD)
