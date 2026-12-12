import urllib.error

import pandas as pd
import pytest

import edgar


def _page(rows):
    keys = ["accessionNumber", "form", "items", "acceptanceDateTime", "reportDate"]
    return {key: [row[i] for row in rows] for i, key in enumerate(keys)}


RECENT = [
    ("a-3", "8-K", "2.02,9.01", "2023-02-01T21:30:00.000Z", "2023-02-01"),
    ("a-2", "10-Q", "", "2011-05-10T20:00:00.000Z", "2011-03-31"),
    ("a-5", "8-K", "5.02", "2011-05-02T12:00:00.000Z", "2011-05-01"),
    ("a-6", "8-K/A", "2.02", "2011-05-03T12:00:00.000Z", "2011-04-28"),
    ("a-7", "4", "", "2011-05-03T12:00:00.000Z", ""),
]
OLDER = [("a-1", "8-K", "2.02", "2011-04-28T20:05:00.000Z", "2011-04-28")]


def _fact(val, accn, start="2011-01-01", end="2011-03-31", filed="2011-05-10"):
    return {"start": start, "end": end, "val": val, "accn": accn, "filed": filed, "form": "10-Q"}


FACTS = {"facts": {
    "us-gaap": {
        "EarningsPerShareDiluted": {"units": {"USD/shares": [
            _fact(0.5, "a-2"),
            _fact(0.4, "a-9", filed="2012-05-09"),  # restated a year later; accession not in the filing list
        ]}},
        "Goodwill": {"units": {"USD": [_fact(1, "a-2")]}},
    },
    "dei": {"EntityCommonStockSharesOutstanding": {"units": {"shares": [
        {"end": "2011-05-01", "val": 1000, "accn": "a-2", "filed": "2011-05-10", "form": "10-Q"}]}}},
}}


def _fake_get(url):
    if url.endswith("company_tickers.json"):
        return {"0": {"cik_str": 7, "ticker": "ABC", "title": "Abc Inc"}}
    if url.endswith("submissions/CIK0000000007.json"):
        return {"filings": {"recent": _page(RECENT), "files": [{"name": "CIK0000000007-submissions-001.json"}]}}
    if url.endswith("CIK0000000007-submissions-001.json"):
        return _page(OLDER)
    if url.endswith("companyfacts/CIK0000000007.json"):
        return FACTS
    raise urllib.error.HTTPError(url, 404, "not found", None, None)


@pytest.fixture
def cache(tmp_path, monkeypatch):
    monkeypatch.setattr(edgar, "EDGAR_DIR", tmp_path)
    monkeypatch.setattr(edgar, "_get_json", _fake_get)
    return tmp_path


def test_announcements_are_item_202_8k_filings_from_all_pages_in_time_order(cache):
    edgar.download([7])
    events = edgar.load_announcements([7])
    assert list(events["accession"]) == ["a-1"]  # no 8-K/A, no other items; 2023 is held out
    assert events["accepted"].iloc[0] == pd.Timestamp("2011-04-28T20:05:00Z")


def test_holdout_filings_are_returned_only_when_asked_for(cache):
    edgar.download([7])
    assert list(edgar.load_announcements([7], end="2023-12-31")["accession"]) == ["a-1", "a-3"]


def test_end_date_is_the_new_york_date_not_the_utc_date(cache):
    edgar.download([7])
    # a-3 was accepted 16:30 New York on 2023-02-01
    assert len(edgar.load_announcements([7], end="2023-02-01")) == 2
    assert len(edgar.load_announcements([7], end="2023-01-31")) == 1


def test_facts_keep_first_filed_and_restated_values_dated_by_their_own_filing(cache):
    edgar.download([7])
    eps = edgar.load_facts([7]).query("concept == 'eps_diluted'")
    assert list(eps["val"]) == [0.5, 0.4]
    assert eps["accepted"].iloc[0] == pd.Timestamp("2011-05-10T20:00:00Z")
    # no timestamp for the filing: assume the very end of its filing date, never earlier
    assert eps["accepted"].iloc[1] == pd.Timestamp("2012-05-09 23:59:59", tz="America/New_York")


def test_a_later_restatement_does_not_change_what_was_known_before_it(cache):
    edgar.download([7])
    known = edgar.load_facts([7], end="2011-12-31").query("concept == 'eps_diluted'")
    assert list(known["val"]) == [0.5]


def test_facts_keep_only_the_listed_concepts(cache):
    edgar.download([7])
    assert sorted(set(edgar.load_facts([7])["concept"])) == ["eps_diluted", "shares_outstanding"]


def test_company_without_xbrl_has_announcements_and_empty_facts(cache, monkeypatch):
    def no_facts(url):
        if "companyfacts" in url:
            raise urllib.error.HTTPError(url, 404, "not found", None, None)
        return _fake_get(url)
    monkeypatch.setattr(edgar, "_get_json", no_facts)
    assert edgar.download([7]) == []
    assert edgar.load_facts([7]).empty and len(edgar.load_announcements([7])) == 1


def test_unknown_company_is_reported_and_other_errors_are_raised(cache, monkeypatch):
    assert edgar.download([8]) == [8]

    def refused(url):
        raise urllib.error.HTTPError(url, 403, "forbidden", None, None)
    monkeypatch.setattr(edgar, "_get_json", refused)
    with pytest.raises(urllib.error.HTTPError):
        edgar.download([7])


def test_download_skips_cached_companies(cache, monkeypatch):
    edgar.download([7])
    monkeypatch.setattr(edgar, "_get_json", lambda url: pytest.fail("fetched again"))
    edgar.download([7])


def test_loading_a_company_that_was_never_downloaded_raises(cache):
    with pytest.raises(FileNotFoundError):
        edgar.load_announcements([7])


def test_ticker_map(cache):
    assert edgar.load_cik_map() == {"ABC": 7}


def test_requests_need_a_declared_user_agent(monkeypatch):
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    with pytest.raises(RuntimeError, match="SEC_USER_AGENT"):
        edgar._get_json("https://data.sec.gov/x")


@pytest.mark.parametrize("accepted_new_york, session", [
    ("2011-04-28 07:00", "2011-04-28"),  # before the open
    ("2011-04-28 15:59", "2011-04-28"),
    ("2011-04-28 16:00", "2011-04-29"),  # at the close counts as after it
    ("2011-04-29 17:00", "2011-05-02"),  # Friday evening
    ("2011-04-30 10:00", "2011-05-02"),  # Saturday
    ("2011-11-25 14:00", "2011-11-28"),  # day after Thanksgiving closes at 13:00
    ("2011-11-25 12:00", "2011-11-25"),
])
def test_first_session_whose_close_comes_after_the_filing(accepted_new_york, session):
    sessions = pd.DatetimeIndex(["2011-04-28", "2011-04-29", "2011-05-02", "2011-11-25", "2011-11-28"])
    accepted = pd.Series([pd.Timestamp(accepted_new_york, tz="America/New_York").tz_convert("UTC")])
    assert edgar.reaction_day(accepted, sessions).iloc[0] == pd.Timestamp(session)


def test_filing_after_the_last_known_session_has_no_reaction_day():
    sessions = pd.DatetimeIndex(["2011-04-28"])
    accepted = pd.Series([pd.Timestamp("2011-04-28 21:00", tz="UTC")])  # 17:00 New York
    assert pd.isna(edgar.reaction_day(accepted, sessions).iloc[0])


def test_filing_before_the_first_known_session_has_no_reaction_day():
    sessions = pd.DatetimeIndex(["2011-04-28"])
    accepted = pd.Series([pd.Timestamp("2004-09-22 17:00", tz="UTC"), pd.Timestamp("2011-04-28 12:00", tz="UTC")])
    days = edgar.reaction_day(accepted, sessions)
    assert pd.isna(days.iloc[0]) and days.iloc[1] == pd.Timestamp("2011-04-28")


def test_a_cut_off_reply_is_retried(monkeypatch):
    replies = [b'{"a": ', b'{"a": 1}']

    class Reply:
        headers: dict = {}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return replies.pop(0)

    monkeypatch.setenv("SEC_USER_AGENT", "test agent")
    monkeypatch.setattr(edgar.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(edgar.urllib.request, "urlopen", lambda request, timeout: Reply())
    assert edgar._get_json("https://data.sec.gov/x") == {"a": 1}


def test_an_empty_facts_reply_means_no_xbrl(cache, monkeypatch):
    monkeypatch.setattr(edgar, "_get_json", lambda url: {} if "companyfacts" in url else _fake_get(url))
    assert edgar.download([7]) == []
    assert edgar.load_facts([7]).empty and len(edgar.load_announcements([7])) == 1
