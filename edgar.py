"""SEC EDGAR data for event research: earnings announcements and a few financial items, as known at the time.

Per company (CIK, SEC's company number) under data_cache/edgar/:
  filings/<CIK>.csv.gz  8-K, 10-Q, 10-K and foreign-filer forms, with the time SEC accepted each one
  facts/<CIK>.csv.gz    CONCEPTS from XBRL (the machine-readable numbers in filings), every filed value kept

No look-ahead: a row is public from `accepted` (UTC), never from its fiscal period. A restatement is a new row with
its own `accepted`, so it never replaces what was first filed. Loaders stop at DEVELOPMENT_END unless told otherwise,
so the holdout (DECISIONS.md, research standard item 3) is not read by accident.

Gaps: tickers map to companies as of today (delisted companies are missing); foreign filers file no 8-K; some
companies announce without item 2.02; the 8-K can come after the press release (late, never early).

Needs SEC_USER_AGENT ("name email"), which SEC asks of automated users. Research only: no trading code imports this.
"""
from __future__ import annotations

import gzip
import http.client
import json
import os
import time
import urllib.error
import urllib.request

import pandas as pd

from data import CACHE_DIR

EDGAR_DIR = CACHE_DIR / "edgar"
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/{name}"
FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
DEVELOPMENT_END = "2022-12-31"
REQUEST_PAUSE_SECONDS = 0.15  # SEC allows 10 requests a second
RETRIES = 3
RETRY_PAUSE_SECONDS = 5.0

KEPT_FORMS = {"8-K", "8-K/A", "10-Q", "10-Q/A", "10-K", "10-K/A", "20-F", "40-F", "6-K"}
FILING_COLUMNS = ["accession", "form", "items", "accepted", "report_date"]
FACT_COLUMNS = ["concept", "tag", "unit", "start", "end", "val", "accession", "form", "accepted"]
# concept -> XBRL tags companies use for it; the tag is kept so research can choose between them
CONCEPTS = {
    "eps_diluted": ["EarningsPerShareDiluted", "EarningsPerShareBasicAndDiluted"],
    "eps_basic": ["EarningsPerShareBasic"],
    "net_income": ["NetIncomeLoss", "ProfitLoss"],
    "revenue": ["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax",
                "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueNet", "SalesRevenueGoodsNet"],
    "equity": ["StockholdersEquity"],
    "shares_outstanding": ["EntityCommonStockSharesOutstanding"],
}


def _get_json(url: str):
    agent = os.environ.get("SEC_USER_AGENT")
    if not agent:
        raise RuntimeError('set SEC_USER_AGENT="name email": SEC asks automated users to identify themselves')
    request = urllib.request.Request(url, headers={"User-Agent": agent, "Accept-Encoding": "gzip"})
    for attempt in range(RETRIES + 1):
        time.sleep(REQUEST_PAUSE_SECONDS)
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                body = response.read()
                if response.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
            return json.loads(body)
        except urllib.error.HTTPError as error:
            if error.code not in (429, 500, 502, 503, 504) or attempt == RETRIES:
                raise
        # the last four: a reply cut off or damaged on the way
        except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.IncompleteRead, EOFError,
                gzip.BadGzipFile, json.JSONDecodeError):
            if attempt == RETRIES:
                raise
        time.sleep(RETRY_PAUSE_SECONDS)


def load_cik_map(refresh: bool = False) -> dict[str, int]:
    """Today's ticker -> CIK, tickers in the same form as the universe (BRK-B)."""
    path = EDGAR_DIR / "company_tickers.csv"
    if refresh or not path.exists():
        rows = _get_json(TICKERS_URL).values()
        EDGAR_DIR.mkdir(parents=True, exist_ok=True)
        pd.DataFrame({"ticker": [r["ticker"] for r in rows], "cik": [r["cik_str"] for r in rows]}).to_csv(
            path, index=False)
    frame = pd.read_csv(path, keep_default_na=False)
    return dict(zip(frame["ticker"], frame["cik"].astype(int)))


def _path(table: str, cik: int):
    return EDGAR_DIR / table / f"{cik}.csv.gz"


def _filings(cik: int) -> pd.DataFrame:
    top = _get_json(SUBMISSIONS_URL.format(name=f"CIK{cik:010d}.json"))["filings"]
    pages = [top["recent"]] + [_get_json(SUBMISSIONS_URL.format(name=f["name"])) for f in top["files"]]
    columns = ["accessionNumber", "form", "items", "acceptanceDateTime", "reportDate"]
    frame = pd.concat([pd.DataFrame({c: page[c] for c in columns}) for page in pages], ignore_index=True)
    frame.columns = FILING_COLUMNS
    return frame.drop_duplicates("accession")


def _facts(cik: int, filings: pd.DataFrame) -> pd.DataFrame:
    try:
        reply = _get_json(FACTS_URL.format(cik=cik))
        taxonomies = reply["facts"] if reply else {}  # SEC answers {} for some companies with no XBRL
    except urllib.error.HTTPError as error:
        if error.code != 404:  # 404: the company never filed XBRL
            raise
        return pd.DataFrame(columns=FACT_COLUMNS)
    accepted = dict(zip(filings["accession"], filings["accepted"]))
    tags = {tag: concept for concept, names in CONCEPTS.items() for tag in names}
    rows = []
    for taxonomy in ("us-gaap", "dei"):
        for tag, body in taxonomies.get(taxonomy, {}).items():
            if tag not in tags:
                continue
            for unit, values in body["units"].items():
                for v in values:
                    # A filing not in the list has only a date: take its last second, so never too early.
                    when = accepted.get(v["accn"]) or pd.Timestamp(
                        f"{v['filed']} 23:59:59", tz="America/New_York").tz_convert("UTC").isoformat()
                    rows.append((tags[tag], tag, unit, v.get("start", ""), v["end"], v["val"], v["accn"],
                                 v["form"], when))
    return pd.DataFrame(rows, columns=FACT_COLUMNS)


def _write(frame: pd.DataFrame, path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(f"partial_{path.name}")
    frame.to_csv(partial, index=False, compression="gzip")
    partial.replace(path)


def download(ciks, refresh: bool = False) -> list[int]:
    """Cache filings and facts for each CIK; return those SEC has no filing history for. Resumable: cached
    companies are skipped unless `refresh`. Any other SEC error stops the run."""
    unknown = []
    for cik in sorted(set(ciks)):
        if not refresh and _path("filings", cik).exists():
            continue
        try:
            filings = _filings(cik)
        except urllib.error.HTTPError as error:
            if error.code != 404:
                raise
            unknown.append(cik)
            continue
        _write(_facts(cik, filings), _path("facts", cik))
        # filings last: it marks the company as complete
        _write(filings[filings["form"].isin(KEPT_FORMS)], _path("filings", cik))
    return unknown


def _load(table: str, ciks, end: str) -> pd.DataFrame:
    """Cached rows for `ciks` accepted on or before `end` (New York date), oldest first, with a cik column."""
    frames = []
    for cik in ciks:
        frame = pd.read_csv(_path(table, cik), dtype={"items": str, "accession": str, "start": str, "end": str})
        frames.append(frame.assign(cik=cik))
    frame = pd.concat(frames, ignore_index=True)
    frame["accepted"] = pd.to_datetime(frame["accepted"], utc=True, format="ISO8601")
    cutoff = (pd.Timestamp(end) + pd.Timedelta(days=1)).tz_localize("America/New_York")
    return frame[frame["accepted"] < cutoff].sort_values(["accepted", "cik"], kind="stable").reset_index(drop=True)


def load_filings(ciks, end: str = DEVELOPMENT_END) -> pd.DataFrame:
    return _load("filings", ciks, end)


def load_announcements(ciks, end: str = DEVELOPMENT_END) -> pd.DataFrame:
    """Earnings announcements: 8-K filings with item 2.02 (results of operations). Pre-announcements carry the same
    item, so a quarter can have two; amendments (8-K/A) are left out."""
    filings = load_filings(ciks, end)
    is_earnings = (filings["form"] == "8-K") & filings["items"].fillna("").str.split(",").map(lambda i: "2.02" in i)
    return filings[is_earnings].reset_index(drop=True)


def load_facts(ciks, end: str = DEVELOPMENT_END) -> pd.DataFrame:
    return _load("facts", ciks, end)


def _half_days(dates: pd.DatetimeIndex):
    """Sessions that close at 13:00: July 3, Christmas Eve and the day after Thanksgiving."""
    after_thanksgiving = (dates.month == 11) & (dates.day_of_week == 4) & (dates.day >= 23) & (dates.day <= 29)
    eves = ((dates.month == 7) & (dates.day == 3)) | ((dates.month == 12) & (dates.day == 24))
    return after_thanksgiving | eves


def reaction_day(accepted: pd.Series, sessions: pd.DatetimeIndex) -> pd.Series:
    """First trading session whose close comes after `accepted` (UTC): the first close that can reflect the filing.
    A signal using that close trades no earlier than the next session. NaT if `sessions` does not reach back or
    forward far enough."""
    local = accepted.dt.tz_convert("America/New_York").dt.tz_localize(None)
    day = local.dt.normalize()
    close_hour = pd.Series(16, index=accepted.index).mask(_half_days(pd.DatetimeIndex(day)), 13)
    earliest = day.where(local < day + pd.to_timedelta(close_hour, unit="h"), day + pd.Timedelta(days=1))
    position = sessions.searchsorted(earliest)
    found = pd.Series(sessions.append(pd.DatetimeIndex([pd.NaT]))[position], index=accepted.index)
    return found.where(earliest >= sessions[0])
