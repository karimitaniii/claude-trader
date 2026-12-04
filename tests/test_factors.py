import io
import zipfile

import numpy as np
import pandas as pd
import pytest

import factors as fx

FF5_TEXT = (
    "This file was created by using the 202609 CRSP database.\r\n"
    "The Tbill return is the simple daily rate.\r\n"
    "\r\n"
    ",Mkt-RF,SMB,HML,RMW,CMA,RF\r\n"
    "19871016,   -4.88,    0.73,    0.77,   -0.02,    0.24,    0.03\r\n"
    "19871019,  -17.44,    6.08,    1.17,    0.71,   -0.31,    0.03\r\n"
    "19871020,    0.75,  -11.15,    2.55,    2.30,    2.25,    0.03\r\n"
    "\r\n"
    "Copyright 2026 Eugene F. Fama and Kenneth R. French\r\n"
)
MOM_TEXT = (
    "Missing data are indicated by -99.99 or -999.\r\n"
    "\r\n"
    ",Mom   \r\n"
    "19871015,   0.10\r\n"
    "19871016,  -1.81\r\n"
    "19871019,  -4.68\r\n"
    "19871020,   0.20\r\n"
    "\r\n"
    "Copyright 2026 Eugene F. Fama and Kenneth R. French\r\n"
)


def zipped(text: str, name: str = "file.csv") -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(name, text)
    return buffer.getvalue()


def fake_urlopen(texts: dict[str, str], calls: list[str]):
    def urlopen(url, timeout):
        calls.append(url)
        name = next(n for n in texts if n in url)
        return io.BytesIO(zipped(texts[name]))
    return urlopen


def test_parse_reads_percent_as_decimals_by_date():
    out = fx.parse_french_daily(FF5_TEXT, fx.FF5_COLUMNS)
    assert list(out.columns) == fx.FF5_COLUMNS
    assert list(out.index) == list(pd.to_datetime(["1987-10-16", "1987-10-19", "1987-10-20"]))
    assert out.loc["1987-10-19", "Mkt-RF"] == pytest.approx(-0.1744)
    assert out.loc["1987-10-20", "SMB"] == pytest.approx(-0.1115)


def test_parse_strips_padded_column_names():
    assert list(fx.parse_french_daily(MOM_TEXT, fx.MOM_COLUMNS).columns) == ["Mom"]


def test_parse_stops_at_the_first_table():
    annual = ",Mkt-RF,SMB,HML,RMW,CMA,RF\r\n  2025,  13.30, -9.31, 8.71, -10.85, -5.33, 4.25\r\n"
    two_tables = FF5_TEXT.replace("Copyright", annual + "Copyright")
    assert len(fx.parse_french_daily(two_tables, fx.FF5_COLUMNS)) == 3


@pytest.mark.parametrize("bad, match", [
    ("19871019,  -99.99,", "missing"),
    ("19871019,  -999,", "missing"),
    ("19871019,        ,", "missing"),
])
def test_parse_rejects_missing_values(bad, match):
    text = FF5_TEXT.replace("19871019,  -17.44,", bad)
    with pytest.raises(ValueError, match=match):
        fx.parse_french_daily(text, fx.FF5_COLUMNS)


def test_parse_rejects_monthly_tables():
    monthly = ",Mkt-RF,SMB,HML,RMW,CMA,RF\r\n196307,   -0.39,   -0.48,   -0.84,    0.64,   -1.15,    0.27\r\n"
    with pytest.raises(ValueError):
        fx.parse_french_daily(monthly, fx.FF5_COLUMNS)


def test_parse_rejects_changed_columns():
    with pytest.raises(ValueError, match="columns"):
        fx.parse_french_daily(FF5_TEXT.replace("CMA", "INV"), fx.FF5_COLUMNS)


def test_parse_rejects_text_without_a_table():
    with pytest.raises(ValueError, match="header"):
        fx.parse_french_daily("<html>Not found</html>", fx.FF5_COLUMNS)


def test_parse_rejects_repeated_dates():
    text = FF5_TEXT.replace("19871020,", "19871019,")
    with pytest.raises(ValueError, match="repeated"):
        fx.parse_french_daily(text, fx.FF5_COLUMNS)


def use_fake_files(tmp_path, monkeypatch, mom_text: str = MOM_TEXT) -> list[str]:
    calls: list[str] = []
    monkeypatch.setattr(fx, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(fx, "FACTORS_FILE", tmp_path / "f.csv")
    texts = {fx.FF5_DAILY: FF5_TEXT, fx.MOM_DAILY: mom_text}
    monkeypatch.setattr(fx.urllib.request, "urlopen", fake_urlopen(texts, calls))
    return calls


def test_load_joins_both_files_on_five_factor_dates_and_caches(tmp_path, monkeypatch):
    calls = use_fake_files(tmp_path, monkeypatch)

    first = fx.load_factors()
    assert list(first.columns) == fx.FF5_COLUMNS + fx.MOM_COLUMNS
    assert len(first) == 3  # the momentum-only 1987-10-15 is dropped
    assert first.loc["1987-10-19", "Mom"] == pytest.approx(-0.0468)
    assert len(calls) == 2

    cached = fx.load_factors()
    assert len(calls) == 2
    pd.testing.assert_frame_equal(cached, first, check_freq=False)

    fx.load_factors(refresh=True)
    assert len(calls) == 4


def test_load_rejects_momentum_missing_a_five_factor_date(tmp_path, monkeypatch):
    use_fake_files(tmp_path, monkeypatch, mom_text=MOM_TEXT.replace("19871020,   0.20\r\n", ""))
    with pytest.raises(ValueError, match="1987-10-20"):
        fx.load_factors()
    assert not (tmp_path / "f.csv").exists()


def test_load_keeps_the_old_cache_when_the_write_fails(tmp_path, monkeypatch):
    use_fake_files(tmp_path, monkeypatch)
    old = fx.load_factors()

    def failing_write(self, path, *args, **kwargs):
        open(path, "w").write("cut short")
        raise KeyboardInterrupt
    monkeypatch.setattr(pd.DataFrame, "to_csv", failing_write)
    with pytest.raises(KeyboardInterrupt):
        fx.load_factors(refresh=True)
    monkeypatch.undo()
    monkeypatch.setattr(fx, "FACTORS_FILE", tmp_path / "f.csv")
    pd.testing.assert_frame_equal(fx.load_factors(), old, check_freq=False)
    assert [p.name for p in tmp_path.iterdir()] == ["f.csv"]  # the cut-short temp file is removed


def test_load_rejects_a_zip_without_exactly_one_csv(tmp_path, monkeypatch):
    monkeypatch.setattr(fx, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(fx, "FACTORS_FILE", tmp_path / "f.csv")
    monkeypatch.setattr(fx.urllib.request, "urlopen", lambda url, timeout: io.BytesIO(zipped("x", "readme.txt")))
    with pytest.raises(ValueError, match="one CSV"):
        fx.load_factors()


# --- alpha regression ---

def synthetic(n_obs: int, alpha_daily: float, seed: int = 0, ar: float = 0.0):
    """Returns with known loadings: strategy excess = alpha + 1.2 QQQ excess + 0.3 SMB - 0.2 Mom + noise."""
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2009-01-02", periods=n_obs)
    factors = pd.DataFrame(rng.normal(0, 0.01, (n_obs, 6)), index=dates, columns=fx.REGRESSORS[1:])
    rf = pd.Series(0.0001, index=dates)
    qqq = pd.Series(rng.normal(0, 0.012, n_obs), index=dates) + 0.8 * factors["Mkt-RF"] + rf
    noise = rng.normal(0, 0.005, n_obs)
    for i in range(1, n_obs):  # AR(1) residuals when ar > 0
        noise[i] += ar * noise[i - 1]
    strategy = rf + alpha_daily + 1.2 * (qqq - rf) + 0.3 * factors["SMB"] - 0.2 * factors["Mom"] + noise
    return strategy, qqq, rf, factors


def test_alpha_regression_recovers_known_alpha_and_loadings():
    fit = fx.alpha_regression(*synthetic(5000, alpha_daily=0.0004))
    assert fit.alpha_daily == pytest.approx(0.0004, abs=0.0002)
    assert fit.alpha_annual == pytest.approx(fit.alpha_daily * 252)
    assert fit.alpha_t > 3
    assert fit.betas["QQQ"] == pytest.approx(1.2, abs=0.02)
    assert fit.betas["SMB"] == pytest.approx(0.3, abs=0.03)
    assert fit.betas["Mom"] == pytest.approx(-0.2, abs=0.03)
    assert fit.betas["HML"] == pytest.approx(0.0, abs=0.03)
    assert fit.n_obs == 5000 and fit.lags == fx.newey_west_lags(5000)
    assert 0.9 < fit.r_squared < 1


def test_alpha_regression_finds_no_alpha_when_there_is_none():
    fit = fx.alpha_regression(*synthetic(5000, alpha_daily=0.0))
    assert abs(fit.alpha_t) < 3


def test_newey_west_widens_errors_for_autocorrelated_residuals():
    data = synthetic(3000, alpha_daily=0.0002, ar=0.5)
    with_lags = fx.alpha_regression(*data, lags=10)
    without = fx.alpha_regression(*data, lags=0)
    assert with_lags.alpha_daily == without.alpha_daily
    assert abs(with_lags.alpha_t) < abs(without.alpha_t)


def test_newey_west_cov_matches_a_loop_reference():
    rng = np.random.default_rng(1)
    x = np.column_stack([np.ones(30), rng.normal(size=(30, 2))])
    u = rng.normal(size=30)
    lags, n, k = 2, 30, 3
    meat = np.zeros((k, k))
    for t in range(n):
        for s in range(n):
            gap = abs(t - s)
            if gap <= lags:
                meat += (1 - gap / (lags + 1)) * u[t] * u[s] * np.outer(x[t], x[s])
    bread = np.linalg.inv(x.T @ x)
    expected = bread @ meat @ bread * n / (n - k)
    np.testing.assert_allclose(fx.newey_west_cov(x, u, lags), expected)


def test_alpha_regression_uses_only_shared_dates_and_reports_unused():
    strategy, qqq, rf, factors = synthetic(500, alpha_daily=0.0)
    fit = fx.alpha_regression(strategy, qqq, rf, factors.iloc[:-20])
    assert fit.n_obs == 480
    assert fit.unused_days == 20
    assert fit.end == factors.index[-21]


def test_alpha_regression_puts_dates_in_order_before_newey_west():
    data = synthetic(3000, alpha_daily=0.0002, ar=0.5)
    ordered = fx.alpha_regression(*data, lags=10)
    shuffled_strategy = data[0].iloc[np.random.default_rng(7).permutation(3000)]
    fit = fx.alpha_regression(shuffled_strategy, *data[1:], lags=10)
    assert fit.alpha_t == pytest.approx(ordered.alpha_t)
    assert (fit.start, fit.end) == (ordered.start, ordered.end)


def test_alpha_regression_rejects_missing_values():
    strategy, qqq, rf, factors = synthetic(500, alpha_daily=0.0)
    strategy.iloc[10] = np.nan
    with pytest.raises(ValueError, match="strategy"):
        fx.alpha_regression(strategy, qqq, rf, factors)


def test_alpha_regression_rejects_repeated_dates():
    strategy, qqq, rf, factors = synthetic(500, alpha_daily=0.0)
    with pytest.raises(ValueError, match="strategy_returns has repeated dates"):
        fx.alpha_regression(pd.concat([strategy, strategy.iloc[:1]]), qqq, rf, factors)


def test_alpha_regression_rejects_too_few_dates():
    strategy, qqq, rf, factors = synthetic(500, alpha_daily=0.0)
    with pytest.raises(ValueError, match="too few"):
        fx.alpha_regression(strategy.iloc[:10], qqq, rf, factors)
