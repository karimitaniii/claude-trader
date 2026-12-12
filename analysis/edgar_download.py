"""Download EDGAR data for every ticker in the universe that SEC maps to a company. Resumable."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import edgar  # noqa: E402
import us_universe as uu  # noqa: E402

cik_map = edgar.load_cik_map()
symbols = uu.load_listings()["symbol"]
ciks = sorted({cik_map[s] for s in symbols if s in cik_map})
print(f"{len(symbols)} symbols, {sum(s in cik_map for s in symbols)} matched, {len(ciks)} companies", flush=True)
for i in range(0, len(ciks), 200):
    unknown = edgar.download(ciks[i:i + 200])
    print(f"{min(i + 200, len(ciks))}/{len(ciks)}  no filing history: {unknown}", flush=True)
