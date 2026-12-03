import numpy as np
import pandas as pd
import pytest

import data
import us_universe as uu

NASDAQ_TXT = """Symbol|Security Name|Market Category|Test Issue|Financial Status|Round Lot Size|ETF|NextShares
AAPL|Apple Inc. - Common Stock|Q|N|N|100|N|N
QQQ|Invesco QQQ Trust, Series 1|G|N|N|100|Y|N
ZXZZT|NASDAQ TEST STOCK|G|Y|N|100|N|N
BRGHT|Bright Horizons Example Inc. - Ordinary Shares|Q|N|N|100|N|N
SPAKU|Example Acquisition Corp - Units|G|N|N|100|N|N
SPAK|Example Acquisition Corp - Class A Ordinary Shares|G|N|N|100|N|N
SPAKW|Example Acquisition Corp - Warrant|G|N|N|100|N|N
SPAKR|Example Acquisition Corp - Rights|G|N|N|100|N|N
ABCDN|ABCD Holdings - 7.5% Notes due 2031|G|N|N|100|N|N
File Creation Time: 1203202607:00|||||||
"""

OTHER_TXT = """ACT Symbol|Security Name|Exchange|CQS Symbol|ETF|Round Lot Size|Test Issue|NASDAQ Symbol
T|AT&T Inc.|N|T|N|100|N|T
BRK.B|Berkshire Hathaway Inc. New Common Stock|N|BRK.B|N|100|N|BRK=B
ABR$D|Arbor Realty Trust 6.375% Series D Cumulative Redeemable Preferred Stock|N|ABRpD|N|100|N|ABR-D
PBR|Petroleo Brasileiro S.A. Petrobras ADS|N|PBR|N|100|N|PBR
OXSQ|Oxford Square Capital Corp. - Closed End Fund|N|OXSQ|N|100|N|OXSQ
DZZ|DB Gold Double Short ETN due February 15, 2038|P|DZZ|N|100|N|DZZ
FNGO|MicroSectors FANG Index 2X Leveraged ETNs due January 8, 2038|P|FNGO|N|100|N|FNGO
BST|BlackRock Science and Technology Term Trust Common Shares of Beneficial Interest|N|BST|N|100|N|BST
AMH|American Homes 4 Rent Common Shares of Beneficial Interest|N|AMH|N|100|N|AMH
WRGHT|Wright Example Corporation Common Stock|N|WRGHT|N|100|N|WRGHT
File Creation Time: 1203202606:00||||||
"""


def test_listings_keep_common_stocks_and_map_symbols_to_yfinance_form():
    listings = uu.parse_listings(NASDAQ_TXT, OTHER_TXT)
    assert sorted(listings["symbol"]) == ["AAPL", "AMH", "BRGHT", "BRK-B", "T", "WRGHT"]
    brk = listings.set_index("symbol").loc["BRK-B"]
    assert brk["listed_symbol"] == "BRK.B" and brk["exchange"] == "N"
    assert listings.set_index("symbol").loc["AAPL", "exchange"] == "Q"   # Nasdaq-listed


def test_listings_drop_etfs_test_issues_spacs_and_non_common_securities():
    dropped = set(uu.parse_listings(NASDAQ_TXT, OTHER_TXT)["listed_symbol"])
    for symbol in ["QQQ", "ZXZZT", "SPAK", "SPAKU", "SPAKW", "SPAKR", "ABCDN", "ABR$D", "PBR", "OXSQ", "DZZ", "FNGO", "BST"]:
        assert symbol not in dropped


def test_listings_record_when_the_files_were_made():
    listings = uu.parse_listings(NASDAQ_TXT, OTHER_TXT)
    assert set(listings["snapshot"]) == {"2026-12-03"}


def test_listings_refuse_a_symbol_listed_twice():
    twice = OTHER_TXT.replace("WRGHT|Wright", "AAPL|Wright")
    with pytest.raises(ValueError, match="AAPL"):
        uu.parse_listings(NASDAQ_TXT, twice)


def test_listings_refuse_a_file_without_its_footer():
    truncated = NASDAQ_TXT.split("File Creation Time")[0]
    with pytest.raises(ValueError, match="footer"):
        uu.parse_listings(truncated, OTHER_TXT)


def test_undo_later_splits_restores_the_price_as_traded():
    idx = pd.bdate_range("2024-01-01", periods=4)
    close = pd.DataFrame({"A": [10.0, 11.0, 12.0, 13.0]}, index=idx)     # Yahoo: already split-adjusted
    splits = pd.DataFrame({"A": [0.0, 4.0, 0.0, 2.0]}, index=idx)        # 4:1 on day 2, 2:1 on day 4
    assert list(data.undo_later_splits(close, splits)["A"]) == [80.0, 22.0, 24.0, 13.0]


def liquidity_inputs(n=30):
    idx = pd.bdate_range("2024-01-01", periods=n)
    price = pd.DataFrame({"A": 10.0, "B": 10.0}, index=idx)
    dollar_volume = pd.DataFrame({"A": 2e6, "B": 2e6}, index=idx)
    return price, dollar_volume


def test_liquid_needs_a_full_window_of_dollar_volume():
    price, dollar_volume = liquidity_inputs()
    mask = uu.liquid_mask(price, dollar_volume)
    assert not mask.iloc[: uu.DOLLAR_VOLUME_WINDOW_DAYS - 1].any().any()
    assert mask.iloc[uu.DOLLAR_VOLUME_WINDOW_DAYS - 1:].all().all()


def test_liquid_price_floor_is_inclusive():
    price, dollar_volume = liquidity_inputs()
    price["A"], price["B"] = uu.MIN_PRICE_USD, uu.MIN_PRICE_USD - 0.01
    last = uu.liquid_mask(price, dollar_volume).iloc[-1]
    assert bool(last["A"]) and not bool(last["B"])


def test_liquid_dollar_volume_floor_uses_the_window_average():
    price, dollar_volume = liquidity_inputs()
    dollar_volume["A"] = uu.MIN_DOLLAR_VOLUME_USD                       # exactly at the floor: in
    dollar_volume["B"] = uu.MIN_DOLLAR_VOLUME_USD
    dollar_volume.iloc[-1, 1] = 0.0                                     # one dead day pulls B's average below
    last = uu.liquid_mask(price, dollar_volume).iloc[-1]
    assert bool(last["A"]) and not bool(last["B"])


def test_liquid_is_false_where_data_is_missing():
    price, dollar_volume = liquidity_inputs()
    price.iloc[-1, 0] = np.nan
    dollar_volume.iloc[-5, 1] = np.nan                                  # a gap: fewer than 20 real days
    last = uu.liquid_mask(price, dollar_volume).iloc[-1]
    assert not last["A"] and not last["B"]


def fake_yf(frames_by_symbol, calls):
    """yf.download stand-in: per-symbol OHLCV frames, (field, symbol) columns, symbols it lacks come back empty."""

    def download(tickers, **kw):
        calls.append((list(tickers), kw))
        parts = {}
        for t in tickers:
            frame = frames_by_symbol.get(t)
            idx = next(iter(frames_by_symbol.values())).index
            parts[t] = frame if frame is not None else pd.DataFrame(np.nan, index=idx, columns=uu.OHLCV_FIELDS)
        out = pd.concat(parts, axis=1).swaplevel(axis=1)
        return out.sort_index(axis=1)

    return download


def ohlcv_frame(idx, close=10.0, volume=1000.0):
    return pd.DataFrame(
        {"Open": close, "High": close * 1.01, "Low": close * 0.99, "Close": close, "Adj Close": close * 0.9,
         "Volume": volume, "Dividends": 0.0, "Stock Splits": 0.0},
        index=idx,
    )


def test_download_writes_one_file_per_symbol_in_batches(tmp_path, monkeypatch):
    idx = pd.bdate_range("2024-01-01", periods=5)
    calls = []
    frames = {s: ohlcv_frame(idx, close=i + 1.0) for i, s in enumerate(["A", "B", "C"])}
    monkeypatch.setattr(uu, "OHLCV_DIR", tmp_path)
    monkeypatch.setattr(uu.yf, "download", fake_yf(frames, calls))
    missing = uu.download_ohlcv(["C", "A", "B"], start="2024-01-01", batch_size=2, pause_seconds=0)
    assert missing == []
    assert [c[0] for c in calls] == [["A", "B"], ["C"]]
    kw = calls[0][1]
    assert kw["auto_adjust"] is False and kw["actions"] is True and kw["start"] == "2024-01-01"
    assert uu.load_field(["A", "B", "C"], "Close", start="2024-01-01").iloc[0].tolist() == [1.0, 2.0, 3.0]


def test_download_skips_cached_symbols_unless_refreshed(tmp_path, monkeypatch):
    idx = pd.bdate_range("2024-01-01", periods=5)
    calls = []
    monkeypatch.setattr(uu, "OHLCV_DIR", tmp_path)
    monkeypatch.setattr(uu.yf, "download", fake_yf({"A": ohlcv_frame(idx)}, calls))
    uu.download_ohlcv(["A"], start="2024-01-01", pause_seconds=0)
    uu.download_ohlcv(["A"], start="2024-01-01", pause_seconds=0)
    assert len(calls) == 1
    uu.download_ohlcv(["A"], start="2024-01-01", refresh=True, pause_seconds=0)
    assert len(calls) == 2


def test_download_retries_empty_symbols_then_records_them_as_missing(tmp_path, monkeypatch):
    idx = pd.bdate_range("2024-01-01", periods=5)
    calls = []
    monkeypatch.setattr(uu, "OHLCV_DIR", tmp_path)
    monkeypatch.setattr(uu.yf, "download", fake_yf({"A": ohlcv_frame(idx)}, calls))
    monkeypatch.setattr(uu.time, "sleep", lambda s: None)
    missing = uu.download_ohlcv(["A", "GONE"], start="2024-01-01", retries=2, pause_seconds=0)
    assert missing == ["GONE"]
    assert [c[0] for c in calls] == [["A", "GONE"], ["GONE"], ["GONE"]]
    assert uu.load_field(["A", "GONE"], "Close", start="2024-01-01")["GONE"].isna().all()
    calls.clear()
    assert uu.download_ohlcv(["A", "GONE"], start="2024-01-01", pause_seconds=0) == ["GONE"]
    assert calls == []                                    # known-missing is remembered until a refresh


def test_download_never_caches_todays_unfinished_bar(tmp_path, monkeypatch):
    today = pd.Timestamp.now(tz="America/New_York").normalize().tz_localize(None)
    idx = pd.DatetimeIndex([today - pd.Timedelta(days=1), today])
    monkeypatch.setattr(uu, "OHLCV_DIR", tmp_path)
    monkeypatch.setattr(uu.yf, "download", fake_yf({"A": ohlcv_frame(idx)}, []))
    uu.download_ohlcv(["A"], start="2024-01-01", pause_seconds=0)
    assert list(uu.load_field(["A"], "Close", start="2024-01-01").index) == [idx[0]]


def test_liquidity_inputs_use_prices_as_traded(tmp_path, monkeypatch):
    idx = pd.bdate_range("2024-01-01", periods=3)
    frame = ohlcv_frame(idx, close=3.0, volume=1000.0)
    frame["Stock Splits"] = [0.0, 0.0, 2.0]               # 2:1 on day 3: Yahoo shows day 1-2 at half the price
    monkeypatch.setattr(uu, "OHLCV_DIR", tmp_path)
    monkeypatch.setattr(uu.yf, "download", fake_yf({"A": frame}, []))
    uu.download_ohlcv(["A"], start="2024-01-01", pause_seconds=0)
    price, dollar_volume = uu.load_liquidity_inputs(["A"], start="2024-01-01")
    assert price["A"].tolist() == [6.0, 6.0, 3.0]          # as traded: above the $5 floor before the split
    assert dollar_volume["A"].tolist() == [3000.0] * 3     # split-adjusted close x split-adjusted volume


def test_liquidity_inputs_refuse_symbols_downloaded_on_an_earlier_day(tmp_path, monkeypatch):
    idx = pd.bdate_range("2024-01-01", periods=30)
    monkeypatch.setattr(uu, "OHLCV_DIR", tmp_path)
    monkeypatch.setattr(uu.yf, "download", fake_yf({"A": ohlcv_frame(idx), "B": ohlcv_frame(idx)}, []))
    monkeypatch.setattr(uu, "_today", lambda: "2024-02-01")
    uu.download_ohlcv(["B"], start="2024-01-01", pause_seconds=0)
    monkeypatch.setattr(uu, "_today", lambda: "2024-02-12")            # A added 11 days later
    uu.download_ohlcv(["A"], start="2024-01-01", pause_seconds=0)
    with pytest.raises(ValueError, match="earlier day"):
        uu.load_liquidity_inputs(["A", "B"], start="2024-01-01")
    uu.download_ohlcv(["A", "B"], start="2024-01-01", refresh=True, pause_seconds=0)
    uu.load_liquidity_inputs(["A", "B"], start="2024-01-01")         # one download again: accepted


def test_liquidity_inputs_accept_a_halted_stock_whose_prices_stop_early(tmp_path, monkeypatch):
    idx = pd.bdate_range("2024-01-01", periods=30)
    frames = {"A": ohlcv_frame(idx), "HALT": ohlcv_frame(idx[:10])}   # halted after day 10, same download
    monkeypatch.setattr(uu, "OHLCV_DIR", tmp_path)
    monkeypatch.setattr(uu.yf, "download", fake_yf(frames, []))
    uu.download_ohlcv(["A", "HALT"], start="2024-01-01", pause_seconds=0)
    price, _ = uu.load_liquidity_inputs(["A", "HALT"], start="2024-01-01")
    assert price["HALT"].iloc[10:].isna().all()


def test_refreshing_some_symbols_keeps_other_known_missing_ones(tmp_path, monkeypatch):
    idx = pd.bdate_range("2024-01-01", periods=5)
    calls = []
    monkeypatch.setattr(uu, "OHLCV_DIR", tmp_path)
    monkeypatch.setattr(uu.yf, "download", fake_yf({"A": ohlcv_frame(idx)}, calls))
    uu.download_ohlcv(["A", "GONE"], start="2024-01-01", retries=0, pause_seconds=0)
    uu.download_ohlcv(["A"], start="2024-01-01", refresh=True, pause_seconds=0)
    calls.clear()
    assert uu.download_ohlcv(["A", "GONE"], start="2024-01-01", pause_seconds=0) == ["GONE"]
    assert calls == []


def test_flat_columns_for_several_symbols_are_refused(tmp_path, monkeypatch):
    idx = pd.bdate_range("2024-01-01", periods=3)
    monkeypatch.setattr(uu, "OHLCV_DIR", tmp_path)
    monkeypatch.setattr(uu.yf, "download", lambda *a, **k: ohlcv_frame(idx))
    with pytest.raises(ValueError, match="flat columns"):
        uu.download_ohlcv(["A", "B"], start="2024-01-01", pause_seconds=0)


def test_a_split_dated_today_still_restores_earlier_prices_as_traded(tmp_path, monkeypatch):
    today = pd.Timestamp.now(tz="America/New_York").normalize().tz_localize(None)
    idx = pd.DatetimeIndex([today - pd.Timedelta(days=2), today - pd.Timedelta(days=1), today])
    frame = ohlcv_frame(idx, close=3.0)
    frame["Stock Splits"] = [0.0, 0.0, 2.0]          # 2:1 today: Yahoo already halved the earlier closes
    monkeypatch.setattr(uu, "OHLCV_DIR", tmp_path)
    monkeypatch.setattr(uu.yf, "download", fake_yf({"A": frame}, []))
    uu.download_ohlcv(["A"], start="2024-01-01", pause_seconds=0)
    price, _ = uu.load_liquidity_inputs(["A"], start="2024-01-01")
    assert price["A"].tolist() == [6.0, 6.0]          # today's row is dropped, its split is not


def test_a_resumed_download_refetches_a_file_without_a_download_date(tmp_path, monkeypatch):
    idx = pd.bdate_range("2024-01-01", periods=5)
    calls = []
    monkeypatch.setattr(uu, "OHLCV_DIR", tmp_path)
    monkeypatch.setattr(uu.yf, "download", fake_yf({"A": ohlcv_frame(idx)}, calls))
    uu.download_ohlcv(["A"], start="2024-01-01", pause_seconds=0)
    (tmp_path / "from_2024-01-01" / uu.DOWNLOADED_FILE_NAME).unlink()   # run cut off before the date was saved
    uu.download_ohlcv(["A"], start="2024-01-01", pause_seconds=0)
    assert len(calls) == 2
    uu.load_liquidity_inputs(["A"], start="2024-01-01")
