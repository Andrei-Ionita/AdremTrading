"""Cross-check quarter identity against timestamped captures and independent telemetry."""
import json
import zlib
from hashlib import sha256

import numpy as np
import pandas as pd

from replay import DATA, load, effects, KEY, timing, replay, desk_function, aggregate, score

SITES = dict(anasun="ANASUN ENERGY", anto="ANTO", astro="ASTRO", elnet="ELNET",
             ferma_frumusica="FERMA", hng="HNG", imperial="IMPERIAL", incuba="INCUBA",
             mm_mv="MM&MV", necaluxan="NECALUXAN", renewable_energy_holding="RENEWABLE ENERGY HOLDING",
             start_fotovoltaice="START FOTOVOLTAICE", ulmeni="ULMENI")
QUARTER = 900


def delivery_key(end):
    start = pd.Timestamp(end - QUARTER, unit="s", tz="UTC").tz_convert("Europe/Berlin")
    return str(start.date()), start.hour * 4 + start.minute // 15 + 1


def archive():
    raw = zlib.decompress((DATA / "archive.zlib").read_bytes())
    if sha256(raw).hexdigest() != "0888e4d8898e7aa5d9ab5b35f8b95a74f5f7fb81c869497e0fa85558a633a55d":
        raise ValueError("Check shadow capture")
    forecasts, actuals = {}, {}
    for kind, asset, at, *values in json.loads(raw):
        if asset not in SITES:
            continue
        site = SITES[asset]
        if kind == "m":
            end, value = values
            if end <= at <= end + 3600:
                if at >= actuals.get((end, site), (0,))[0]:
                    actuals[end, site] = at, value
        else:
            for stamp, value, ghi in values[0]:
                forecasts.setdefault((site, at), {})[stamp] = value
    return forecasts, actuals


def match_meters(df, actuals):
    values = [(day, q, site, value * 4) for (end, site), (_, value) in actuals.items()
              if value is not None for day, q in [delivery_key(end)]]
    x = pd.DataFrame(values, columns=KEY + ["site", "shadow"])
    x = x[x.delivery_date >= "2026-11-25"]
    m = df.merge(x, on=KEY + ["site"], validate="one_to_one")
    for delta in [-1, 1]:
        y = x.assign(interval=x.interval - delta).rename(columns={"shadow": str(delta)})
        m = m.merge(y, on=KEY + ["site"], validate="one_to_one")
    m = m[m.interval.between(29,64)].dropna(subset=["actual"])
    checks = {period: dict(n=len(g), **{k: (g.actual-g[k]).abs().mean() for k in ("-1","shadow","1")})
              for period,g in m.groupby(np.where(m.delivery_date < "2026-12-04","before","recent"))}
    by_day = m.groupby("delivery_date").apply(
        lambda g: pd.Series({k: (g.actual-g[k]).abs().mean() for k in ("-1","shadow","1")}),
        include_groups=False)
    by_day.to_csv(DATA / "meter_alignment.csv")
    alternate = df.merge(x, on=KEY + ["site"], how="left", validate="one_to_one")
    alternate["actual"] = alternate.shadow
    return checks, alternate


def as_seen(forecasts, actuals):
    # Both assignments use a common forecast capture available before the decision.
    latest = {}
    for (site, at), series in forecasts.items():
        for end, early in series.items():
            current = series.get(end - QUARTER)
            if current is None or actuals.get((end,site), (0,None))[1] is None:
                continue
            for lead in (90, 150):
                cutoff = end - QUARTER - lead*60
                if at <= cutoff and at > latest.get((site,end,lead), (0,))[0]:
                    latest[site,end,lead] = at, current, early
    rows = []
    for (site,end,lead), (seen,base,early) in latest.items():
        day, q = delivery_key(end)
        if 25 <= q <= 68 and day <= "2026-11-16" and end-seen <= 86400:
            rows.append((day, q, site, lead, base*4, early*4, actuals[end,site][1]*4))
    return pd.DataFrame(rows, columns=KEY + ["site","lead","base","early","actual"])


def validate(df):
    forecasts, actuals = archive()
    checks, alt = match_meters(df, actuals)
    result = {"meters": checks}
    result["alt_timing"] = timing(alt, ("forecast",), save=False)["forecast_all"]
    p = aggregate(replay(alt, desk_function()))
    result["alt_correction"] = score(p[p.active>0])
    x = as_seen(forecasts, actuals)
    for lead, g in x.groupby("lead"):
        grouped = g.groupby(KEY)
        totals = grouped[["base","early","actual"]].sum()[grouped.size() >= 8].reset_index()
        result[str(lead)] = {label: effects(y,"base","early") for label,y in [
            ("all", totals), ("oct", totals[totals.delivery_date<"2026-11-01"]),
            ("nov", totals[totals.delivery_date>="2026-11-01"])]}
    return result


if __name__ == "__main__":
    report = json.dumps(validate(load()), indent=2, allow_nan=False)
    (DATA / "validation.json").write_text(report)
    print("Saved validation.json")
