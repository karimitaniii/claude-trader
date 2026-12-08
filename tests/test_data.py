import numpy as np
import pandas as pd

import data


def test_todays_unfinished_bar_is_never_cached(tmp_path, monkeypatch):
    today = pd.Timestamp.now(tz="America/New_York").normalize().tz_localize(None)
    idx = pd.DatetimeIndex([today - pd.Timedelta(days=1), today])

    def fake_download(tickers, **kw):
        return pd.concat({"Close": pd.DataFrame(1.0, index=idx, columns=tickers)}, axis=1)

    monkeypatch.setattr(data, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(data.yf, "download", fake_download)
    assert list(data.load_prices(["AAPL"], refresh=True).index) == [idx[0]]
    assert list(data.load_prices(["AAPL"]).index) == [idx[0]]   # the cached file too


def test_undo_later_splits_gives_the_price_as_traded():
    idx = pd.bdate_range("2024-01-01", periods=4)
    close = pd.Series([10.0, 11.0, 12.0, 13.0], index=idx)
    splits = pd.Series([0.0, 4.0, np.nan, 2.0], index=idx)  # 4:1 on day 2, 2:1 on day 4
    assert list(data.undo_later_splits(close, splits)) == [80.0, 22.0, 24.0, 13.0]


def test_empty_columns_are_retried_and_not_lost(tmp_path, monkeypatch):
    idx = pd.bdate_range("2020-01-01", periods=3)
    calls = []

    def fake_download(tickers, **kw):
        calls.append(list(tickers))
        frame = pd.DataFrame(1.0, index=idx, columns=tickers)
        if len(calls) == 1:
            frame["B"] = np.nan  # a transient failure
        return pd.concat({"Close": frame}, axis=1)

    monkeypatch.setattr(data, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(data.yf, "download", fake_download)
    monkeypatch.setattr(data.time, "sleep", lambda _: None)
    assert (data.load_prices(["A", "B"], refresh=True)["B"] == 1.0).all()
    assert calls == [["A", "B"], ["B"]]
