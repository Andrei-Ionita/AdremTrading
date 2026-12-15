"""Read the shadow ledger without changing collection, forecasts or readings."""
from pathlib import Path
import base64
import hashlib
import sys
import zlib

HERE = Path(__file__).resolve().parent
QUERY = """
import sqlite3, json, base64, zlib, hashlib
from datetime import datetime
db = sqlite3.connect('file:/app/experiments/intraday_shadow/data/live/history/events.sqlite3?mode=ro', uri=True)
db.execute('pragma query_only=ON')
def stamp(t):
    return datetime.fromisoformat(t.replace('Z','+00:00')).timestamp()

out = []
for k, site, ns, rec, raw in db.execute(
        "select kind, asset, available_ns, recorded_at, payload from events "
        "where kind in ('measurement','baseline') and recorded_at < '2026-12-15' order by sequence"):
    p = json.loads(raw)
    at = max(ns / 1e9, stamp(rec))
    if k == 'measurement':
        end = int(stamp(p['interval_end']))
        assert end - stamp(p['interval_start']) == 900 and at >= end
        ok = (p['quality']=='integrated_estimate' and not p['simulated'] and
              p['source']=='production_reader_sample_integral')
        out.append(['m',site,at,end,p['actual_mwh'] if ok else None])
    else:
        assert p['provenance']['interval_label']=='end' and p['provenance']['units']=='MWh'
        rows = [[int(stamp(r['interval_end'])), r['baseline_mwh'], r['ghi']] for r in p['rows']]
        out.append(['b',site,at,rows])
data = json.dumps(out,separators=(',',':'),allow_nan=False).encode()
print(hashlib.sha256(data).hexdigest())
print(base64.b64encode(zlib.compress(data)).decode())
"""

if __name__ == "__main__":
    sys.path.insert(0, str(HERE.parents[1] / "experiments" / "intraday_shadow"))
    from deploy_cloud import ssh

    digest, payload = ssh(QUERY, timeout=300).strip().split(maxsplit=1)
    data = base64.b64decode(payload)
    if hashlib.sha256(zlib.decompress(data)).hexdigest() != digest:
        raise ValueError("Incomplete export")
    print(digest, len(data))
    path = HERE / "data" / "archive.zlib"
    path.parent.mkdir(exist_ok=True)
    with path.open("xb") as f:
        f.write(data)
