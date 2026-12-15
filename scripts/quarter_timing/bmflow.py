"""Freeze only MW values and interval identity via bmflow's P&L reader role."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess

HERE = Path(__file__).resolve().parent
QUERY = """
SELECT p.delivery_date::text, p.interval, split_part(p.client,'/',2) AS site,
       p.forecast_mw AS forecast,
       CASE WHEN p.production_source='meter' THEN p.production_mw END AS actual,
       a.installed_mw AS cap, a.id_forecast_mw AS intraday,
       a.da_forecast_mw AS dam, a.availability
FROM pnl_intervals p JOIN pnl_allocations a
  ON a.delivery_date=p.delivery_date AND a.interval=p.interval
 AND p.client='ea/' || a.member AND a.entity='ea'
WHERE p.delivery_date BETWEEN '2026-11-25' AND '2026-12-14'
ORDER BY 1,2,3
"""


def capture():
    import psycopg2
    import pandas as pd

    url = os.getenv("PNL_RO_URL")
    if not url:
        command = [shutil.which("railway.cmd") or "railway", "variables",
                   "--project", "9da7adb9-37dc-44c2-80c8-9a3d15fc819a",
                   "--environment", "production", "--service", "bm_monitoring_2.0", "--json"]
        url = json.loads(subprocess.check_output(command))["PNL_RO_URL"]
    conn = psycopg2.connect(url, connect_timeout=10,
                            options="-c default_transaction_read_only=on -c statement_timeout=25000")
    try:
        with conn.cursor() as cur:
            cur.execute(QUERY)
            df = pd.DataFrame(cur.fetchall(), columns=[c.name for c in cur.description])
    finally:
        conn.close()
    assert not df.duplicated(["delivery_date", "interval", "site"]).any()
    path = HERE / "data" / "desk.csv"
    path.parent.mkdir(exist_ok=True)
    df.to_csv(path, index=False, mode="x")
    print(hashlib.sha256(path.read_bytes()).hexdigest(), len(df), df.delivery_date.nunique())


if __name__ == "__main__":
    capture()
