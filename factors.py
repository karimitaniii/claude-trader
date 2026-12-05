"""Ken French's daily US factors and the research standard's alpha regression (DECISIONS.md, item 2).

Factors: Fama-French five (Mkt-RF, SMB, HML, RMW, CMA, plus French's 1-month T-bill RF) and momentum (Mom), daily,
from the free Ken French data library, as decimals, cached in data_cache/ff5_mom_daily.csv. French publishes with a
lag of a month or two and the cache never refreshes by itself: call load_factors(refresh=True) for newer days.

Alpha: daily strategy returns after costs minus the 13w T-bill, regressed on QQQ's excess return plus the six
factors; t-stats from Newey-West standard errors. Research only: nothing in live trading imports this module.
"""
from __future__ import annotations

import io
import os
import tempfile
import urllib.request
import zipfile
from dataclasses import dataclass

import numpy as np
import pandas as pd

from data import CACHE_DIR

FRENCH_URL = "https://mba.tuck.dartmouth.edu/pages/faculty/ken.french/ftp/{name}_CSV.zip"
FF5_DAILY = "F-F_Research_Data_5_Factors_2x3_daily"
MOM_DAILY = "F-F_Momentum_Factor_daily"
FF5_COLUMNS = ["Mkt-RF", "SMB", "HML", "RMW", "CMA", "RF"]
MOM_COLUMNS = ["Mom"]
FACTORS_FILE = CACHE_DIR / "ff5_mom_daily.csv"
MISSING_CODES = [-99.99, -999.0]  # French's markers for missing data, in percent
DOWNLOAD_TIMEOUT_SECONDS = 60
TRADING_DAYS_PER_YEAR = 252

REGRESSORS = ["QQQ", "Mkt-RF", "SMB", "HML", "RMW", "CMA", "Mom"]


def parse_french_daily(text: str, columns: list[str]) -> pd.DataFrame:
    """The first table of a French daily CSV -> decimals indexed by date.

    Raises if there is no table, its columns differ from `columns` (a format change), its dates are not daily
    (YYYYMMDD), are repeated or out of order, or a value is missing or one of French's missing-data codes."""
    lines = text.splitlines()
    header = next((i for i, line in enumerate(lines) if line.startswith(",")), None)
    if header is None:
        raise ValueError("no table header (a line starting with ',') in French CSV")
    end = next((i for i in range(header + 1, len(lines)) if not lines[i].strip()), len(lines))
    frame = pd.read_csv(io.StringIO("\n".join(lines[header:end])), index_col=0, dtype={0: str}, skipinitialspace=True)
    frame.columns = frame.columns.str.strip()
    if list(frame.columns) != columns:
        raise ValueError(f"French CSV columns {list(frame.columns)}, expected {columns}")
    frame = frame.astype(float)  # raises on any non-numeric cell
    frame.index = pd.to_datetime(frame.index.str.strip(), format="%Y%m%d")  # raises on monthly or annual rows
    frame.index.name = "date"
    if frame.empty or frame.index.has_duplicates or not frame.index.is_monotonic_increasing:
        raise ValueError("French CSV dates are empty, repeated or out of order")
    if frame.isna().any().any() or frame.isin(MISSING_CODES).any().any():
        raise ValueError("French CSV has missing values")
    return frame / 100


def _download_csv(name: str) -> str:
    """Download one French zip and return the text of its single CSV."""
    with urllib.request.urlopen(FRENCH_URL.format(name=name), timeout=DOWNLOAD_TIMEOUT_SECONDS) as resp:
        data = resp.read()
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        csvs = [n for n in archive.namelist() if n.lower().endswith(".csv")]
        if len(csvs) != 1:
            raise ValueError(f"{name}: expected one CSV in the zip, found {csvs}")
        return archive.read(csvs[0]).decode("latin-1")


def load_factors(refresh: bool = False) -> pd.DataFrame:
    """Daily Mkt-RF, SMB, HML, RMW, CMA, RF and Mom as decimals, from the cache unless missing or refresh=True.

    Rows are the five-factor file's dates (July 1963 on); raises if the momentum file lacks any of them."""
    if FACTORS_FILE.exists() and not refresh:
        return pd.read_csv(FACTORS_FILE, index_col=0, parse_dates=True)
    ff5 = parse_french_daily(_download_csv(FF5_DAILY), FF5_COLUMNS)
    mom = parse_french_daily(_download_csv(MOM_DAILY), MOM_COLUMNS)
    missing = ff5.index.difference(mom.index)
    if not missing.empty:
        raise ValueError(f"momentum file lacks {len(missing)} five-factor dates, first {missing[0].date()}")
    factors = ff5.join(mom)
    CACHE_DIR.mkdir(exist_ok=True)
    # a unique temp file per writer, then an atomic rename: neither an interrupted write nor two runs refreshing at
    # once can publish a cut-short cache
    handle, tmp = tempfile.mkstemp(dir=CACHE_DIR, prefix=FACTORS_FILE.name, suffix=".tmp")
    os.close(handle)
    try:
        factors.to_csv(tmp)
        os.replace(tmp, FACTORS_FILE)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return factors


@dataclass(frozen=True)
class AlphaFit:
    alpha_daily: float
    alpha_annual: float       # alpha_daily * 252
    alpha_t: float            # Newey-West t-stat of the intercept
    betas: pd.Series          # loading on each of REGRESSORS
    t_stats: pd.Series        # Newey-West t-stats of the betas
    r_squared: float
    n_obs: int
    unused_days: int          # strategy-return dates left out because another input lacks them
    start: pd.Timestamp
    end: pd.Timestamp
    lags: int


def newey_west_lags(n_obs: int) -> int:
    """Newey and West's (1994) rule of thumb: floor(4 * (n / 100) ** (2 / 9))."""
    return int(4 * (n_obs / 100) ** (2 / 9))


def newey_west_cov(x: np.ndarray, residuals: np.ndarray, lags: int) -> np.ndarray:
    """Newey-West (Bartlett kernel) covariance of OLS coefficients, with the n / (n - k) small-sample factor."""
    n_obs, n_coef = x.shape
    scores = x * residuals[:, None]
    meat = scores.T @ scores
    for lag in range(1, lags + 1):
        weight = 1 - lag / (lags + 1)
        cross = scores[lag:].T @ scores[:-lag]
        meat += weight * (cross + cross.T)
    bread = np.linalg.inv(x.T @ x)
    return bread @ meat @ bread * n_obs / (n_obs - n_coef)


def alpha_regression(strategy_returns: pd.Series, qqq_returns: pd.Series, rf: pd.Series, factors: pd.DataFrame,
                     lags: int | None = None) -> AlphaFit:
    """OLS of (strategy - rf) on (QQQ - rf) and the six French factors; Newey-West t-stats.

    All inputs are daily simple returns as decimals (rf: the 13w T-bill as a daily rate, `data.load_risk_free`;
    ^IRX misses some trading days, so reindex and forward-fill it onto the return dates first).
    Only dates present in every input are used. Raises on repeated dates, missing values in the shared dates or too
    few of them. `lags` defaults to newey_west_lags(n_obs)."""
    for name, obj in {"strategy_returns": strategy_returns, "qqq_returns": qqq_returns, "rf": rf,
                      "factors": factors}.items():
        if obj.index.has_duplicates:
            raise ValueError(f"{name} has repeated dates")
    frame = pd.concat({"strategy": strategy_returns, "QQQ": qqq_returns, "rf": rf}, axis=1, join="inner")
    frame = frame.join(factors[REGRESSORS[1:]], how="inner").sort_index()  # Newey-West needs date order
    if frame.isna().any().any():
        bad = frame.columns[frame.isna().any()].tolist()
        raise ValueError(f"missing values in {bad} on dates shared by all inputs; drop or fill them first")
    if lags is None:
        lags = newey_west_lags(len(frame))
    if len(frame) <= len(REGRESSORS) + 1 + lags:
        raise ValueError(f"only {len(frame)} shared dates: too few for the regression")

    y = (frame["strategy"] - frame["rf"]).to_numpy()
    regressors = frame[REGRESSORS].assign(QQQ=frame["QQQ"] - frame["rf"])
    x = np.column_stack([np.ones(len(frame)), regressors.to_numpy()])
    coef, *_ = np.linalg.lstsq(x, y, rcond=None)
    residuals = y - x @ coef
    t_stats = coef / np.sqrt(np.diag(newey_west_cov(x, residuals, lags)))
    return AlphaFit(
        alpha_daily=float(coef[0]),
        alpha_annual=float(coef[0] * TRADING_DAYS_PER_YEAR),
        alpha_t=float(t_stats[0]),
        betas=pd.Series(coef[1:], index=REGRESSORS),
        t_stats=pd.Series(t_stats[1:], index=REGRESSORS),
        r_squared=float(1 - residuals @ residuals / ((y - y.mean()) @ (y - y.mean()))),
        n_obs=len(frame),
        unused_days=int(strategy_returns.index.difference(frame.index).size),
        start=frame.index[0],
        end=frame.index[-1],
        lags=lags,
    )
