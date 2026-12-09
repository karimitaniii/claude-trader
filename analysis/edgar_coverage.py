"""How much of the liquid universe has EDGAR data, by year, on development data only. No returns are computed.

A stock counts in a year if it passed the liquidity floor on at least one day of that year.
"""
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import edgar  # noqa: E402
import us_universe as uu  # noqa: E402

FIRST_YEAR = 2009
FULL_YEAR_ANNOUNCEMENTS = 3  # of 4; a listing or delisting year can have fewer

symbols = list(uu.load_listings()["symbol"])
cik_map = edgar.load_cik_map()
price, dollar_volume = uu.load_liquidity_inputs(symbols)
price, dollar_volume = price.loc[:edgar.DEVELOPMENT_END], dollar_volume.loc[:edgar.DEVELOPMENT_END]
liquid = uu.liquid_mask(price, dollar_volume)
sessions = price.index

ciks = sorted({cik_map[s] for s in symbols if s in cik_map})
cached = [c for c in ciks if edgar._path("filings", c).exists()]
filings = edgar.load_filings(cached)
events = edgar.load_announcements(cached)
facts = edgar.load_facts(cached)
eps = facts[facts["concept"].isin(["eps_diluted", "eps_basic"])]
events = events.assign(year=events["accepted"].dt.tz_convert("America/New_York").dt.year)
eps_years = set(zip(eps["cik"], eps["accepted"].dt.tz_convert("America/New_York").dt.year))
per_year = events.groupby(["cik", "year"]).size().to_dict()
foreign = set(filings.loc[filings["form"].isin(["20-F", "40-F", "6-K"]), "cik"])
cached_set = set(cached)

rows = []
for year in range(FIRST_YEAR, int(edgar.DEVELOPMENT_END[:4]) + 1):
    in_year = liquid.loc[str(year)]
    names = list(in_year.columns[in_year.any()])
    size = dollar_volume.loc[str(year), names].median()
    third = pd.qcut(size.rank(method="first"), 3, labels=["low", "mid", "high"])
    row = {"year": year, "liquid": len(names)}
    has_cik = [s for s in names if cik_map.get(s) in cached_set]
    announced = [s for s in has_cik if (cik_map[s], year) in per_year]
    row["company%"] = len(has_cik) / len(names)
    row["any_8k%"] = len(announced) / len(names)
    row["3plus_8k%"] = sum(per_year[(cik_map[s], year)] >= FULL_YEAR_ANNOUNCEMENTS for s in announced) / len(names)
    row["xbrl_eps%"] = sum((cik_map[s], year) in eps_years for s in has_cik) / len(names)
    for bucket in ["low", "mid", "high"]:
        in_bucket = list(third.index[third == bucket])
        row[f"3plus_{bucket}_volume%"] = sum(
            per_year.get((cik_map.get(s), year), 0) >= FULL_YEAR_ANNOUNCEMENTS for s in in_bucket) / len(in_bucket)
    rows.append(row)

table = pd.DataFrame(rows).set_index("year")
percent = [c for c in table.columns if c.endswith("%")]
table[percent] = (table[percent] * 100).round(1)
print(table.to_string())

ever = list(liquid.columns[liquid.loc[str(FIRST_YEAR):].any()])
unmatched = [s for s in ever if s not in cik_map]
never = [s for s in ever if s in cik_map and cik_map[s] not in set(events["cik"])]
print(f"\nliquid at some point 2009-2022: {len(ever)}; no SEC company match: {len(unmatched)}")
print(f"matched but no item 2.02 8-K ever: {len(never)}, of which foreign filers: "
      f"{sum(cik_map[s] in foreign for s in never)}")
print("not downloaded:", len(set(ciks) - cached_set))
print("first unmatched:", unmatched[:15])
shared = pd.Series([cik_map[s] for s in ever if s in cik_map]).value_counts()
print("companies with two or more share classes:", int((shared > 1).sum()))

local = events["accepted"].dt.tz_convert("America/New_York")
hour = local.dt.hour + local.dt.minute / 60
timing = pd.cut(hour, [0, 9.5, 16, 24], right=False, labels=["before open", "during session", "after close"])
print("\nannouncement times (New York):", timing.value_counts(normalize=True).round(3).to_dict())
reported = pd.to_datetime(events["report_date"])
lag = (local.dt.tz_localize(None).dt.normalize() - reported).dt.days
print(f"8-K accepted after the event date it reports: {(lag >= 1).mean():.1%}, 4+ days after: {(lag >= 4).mean():.1%}")
position = sessions.searchsorted(edgar.reaction_day(events["accepted"], sessions).dropna())
print("announcements with a reaction day in the price data:", len(position))
quarter_gap = events.sort_values(["cik", "accepted"]).groupby("cik")["accepted"].diff().dt.days
print(f"announcements within 45 days of the previous one: {(quarter_gap < 45).mean():.1%}")
