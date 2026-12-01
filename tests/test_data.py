import numpy as np
import pandas as pd

import data


def test_known_no_data_tickers_are_not_downloaded(tmp_path, monkeypatch):
    calls = []
    idx = pd.bdate_range("2020-01-01", periods=3)

    def fake_download(tickers, **kw):
        calls.append(list(tickers))
        return pd.concat({"Close": pd.DataFrame(1.0, index=idx, columns=tickers)}, axis=1)

    monkeypatch.setattr(data, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(data.yf, "download", fake_download)
    close = data.load_prices(["AAPL", "XLNX"], refresh=True)
    assert calls == [["AAPL"]]                   # one call, no dead ticker, no retries
    assert close["XLNX"].isna().all()            # still present for coverage reporting
    assert (close["AAPL"] == 1.0).all()


def test_todays_unfinished_bar_is_never_cached(tmp_path, monkeypatch):
    today = pd.Timestamp.now(tz="America/New_York").normalize().tz_localize(None)
    idx = pd.DatetimeIndex([today - pd.Timedelta(days=1), today])

    def fake_download(tickers, **kw):
        return pd.concat({"Close": pd.DataFrame(1.0, index=idx, columns=tickers)}, axis=1)

    monkeypatch.setattr(data, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(data.yf, "download", fake_download)
    assert list(data.load_prices(["AAPL"], refresh=True).index) == [idx[0]]
    assert list(data.load_prices(["AAPL"]).index) == [idx[0]]   # the cached file too


def test_raw_closes_undo_splits_and_drop_todays_bar(monkeypatch):
    today = pd.Timestamp.now(tz="America/New_York").normalize().tz_localize(None)
    idx = pd.DatetimeIndex([today - pd.Timedelta(days=n) for n in (3, 2, 1, 0)])
    seen = {}

    def fake_download(tickers, **kw):
        seen.update(kw)
        close = pd.DataFrame({"A": [10.0, 11.0, 12.0, 13.0], "B": 5.0}, index=idx)
        splits = pd.DataFrame({"A": [0.0, 4.0, 0.0, 2.0], "B": 0.0}, index=idx)  # one split today
        return pd.concat({"Close": close, "Stock Splits": splits}, axis=1)

    monkeypatch.setattr(data.yf, "download", fake_download)
    out = data.load_raw_closes(["B", "A"], idx[0])
    assert seen["auto_adjust"] is False                  # no dividend adjustment
    assert seen["actions"] is True and seen["start"] == idx[0]
    assert list(out.index) == list(idx[:3])
    assert list(out["A"]) == [80.0, 22.0, 24.0]          # price as traded: later splits (2x today, 4x) undone
    assert list(out["B"]) == [5.0, 5.0, 5.0]


def test_raw_closes_are_empty_when_every_download_fails(monkeypatch):
    failed = pd.concat({"Close": pd.DataFrame(columns=["A"], dtype=float)}, axis=1)  # no "Stock Splits" column
    monkeypatch.setattr(data.yf, "download", lambda *a, **k: failed)
    assert data.load_raw_closes(["A"], "2026-12-01").empty
