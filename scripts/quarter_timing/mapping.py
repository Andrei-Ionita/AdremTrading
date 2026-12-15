"""Audit only. Map delivery starts to the local end keys used by AdremTrading."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
import json

import numpy as np
import pandas as pd

from replay import DATA, load

CET = ZoneInfo("Europe/Berlin")
EET = ZoneInfo("Europe/Bucharest")
UTC = timezone.utc
Q = timedelta(minutes=15)
COLUMNS = dict(zip(
    ("ANASUN ENERGY", "ANTO", "ASTRO", "ELNET", "FERMA", "HNG", "IMPERIAL", "INCUBA",
     "MM&MV", "NECALUXAN", "RENEWABLE ENERGY HOLDING", "START FOTOVOLTAICE", "ULMENI"),
    ("AnaSun", "Anto", "Astro", "Elnet", "Ferma", "HNG", "Imperial", "Incuba",
     "MM_MV", "Necaluxan", "Renewable_Energy_Holding", "Start_Fotovoltaice", "SolEn_Ulmeni")
))


def source_key(day, slot):
    """Elapsed quarter numbering on both sides, with the local date of the end."""
    start = datetime.fromisoformat(day).replace(tzinfo=CET)
    midnight = start.astimezone(UTC)
    end = midnight + slot * Q
    if slot < 1 or end > (start + timedelta(days=1)).astimezone(UTC):
        raise ValueError("Quarter outside delivery day")
    local = end.astimezone(EET)
    anchor = local.replace(hour=0, minute=0, second=0, fold=0).astimezone(UTC)
    return local.date().isoformat(), (end - anchor) // Q + 1


def reader_check(df):
    """Compare workbook allocations with the same and adjacent reader quarters."""
    df = df.sort_values(["site", "delivery_date", "interval"])
    expected = df.intraday.fillna(df.dam) * df.availability.fillna(1)
    error = (expected - df.forecast).abs()
    result = dict(rows=len(df), same=int((error <= .00005).sum()), max_error_mw=error.max())
    for offset in (-1, 1):
        other = expected.groupby([df.site, df.delivery_date]).shift(-offset)
        distinct = (expected > 0) & (other > 0) & ((other - expected).abs() > .001)
        result[str(offset)] = dict(distinct=int(distinct.sum()),
            matches=int((distinct & ((other - df.forecast).abs() <= .00005)).sum()))
    return result


def fingerprint():
    book = pd.read_excel(Path(__file__).resolve().parents[2] / "Forecast_15min.xlsx")
    book["delivery_date"] = book.Data.dt.strftime("%Y-%m-%d")
    parts = []
    for site, suffix in COLUMNS.items():
        p = book[["delivery_date", "Interval"]].copy()
        p["site"] = site
        p["mw"] = book["Prediction_" + suffix] * 4
        parts.append(p)
    raw = pd.concat(parts)
    data = load()
    day = data[(data.delivery_date=="2026-12-01") & data.interval.between(29,64)].copy()
    for delta in [3,4,5]:
        day = day.merge(raw.assign(interval=raw.Interval-delta).rename(columns={"mw": str(delta)})
                        .drop(columns="Interval"), on=["delivery_date","site","interval"],
                        validate="one_to_one")
    summary = {"allocation_to_reader": reader_check(data)}
    for field in ("dam","forecast"):
        pos = day[day[field] > 0]
        summary[field] = dict(n=len(pos), matches={d: int(np.isclose(pos[d],pos[field],
                              atol=.00006,rtol=0).sum()) for d in ("3","4","5")})
    return summary


if __name__ == "__main__":
    report = json.dumps(fingerprint(), indent=2)
    (DATA / "fingerprint.json").write_text(report)
    print(report)
