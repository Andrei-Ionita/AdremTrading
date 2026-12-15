"""Offline portfolio audit. Positive shifts move a forecast earlier in delivery time."""
from hashlib import sha256
import json
from pathlib import Path
import sys

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
DIGEST = "fe152ddd82f5c7dab5f2ad5fa511f982165f9d65ab974a927aca923d37aeef2b"
BANDS = [(2, 5), (6, 9), (10, 13), (14, 21)]
KEY = ["delivery_date", "interval"]


def load():
    path = DATA / "desk.csv"
    if sha256(path.read_bytes()).hexdigest() != DIGEST:
        raise ValueError("Check snapshot change before replay")
    df = pd.read_csv(path)
    return df[df.groupby("site").actual.transform("count") > 0].copy()


def desk_function():
    # The same pure function used by asset watch at bmflow commit 331ba68.
    desk = Path.home() / "bmflow-wt-audit"
    expected = "c057d6a88a86becc9687b54284ba7397d8f8b47a2f7f6fbc6104bb2068f1465f"
    if sha256((desk / "services/asset_watch.py").read_bytes()).hexdigest() != expected:
        raise ValueError("Recheck bmflow correction version and line endings")
    sys.path.insert(0, str(desk))
    from services.asset_watch import correct_forecast
    return correct_forecast


def shift(x, steps):
    """No midnight wraparound."""
    return x.groupby(["site", "delivery_date"]).forecast.shift(-steps)


def center(x):
    t = x.interval * 15 - 7.5
    def minute(col):
        return float(t @ col / col.sum()) if col.sum() > 0 else None
    am, fm = minute(x.actual), minute(x.forecast)
    return dict(actual=am, forecast=fm, lag=fm-am if am and fm else None)


def effects(x, ref, method):
    """Pooled MAE change. Resample paired days together to keep overlapping errors together."""
    losses = x[[ref, method]].sub(x.actual, axis=0).abs()
    totals = losses.groupby(x.delivery_date).sum().to_numpy()
    a, b = totals.T
    idx = np.random.default_rng(20261215).integers(0, len(a), (10000, len(a)))
    boot = b[idx].sum(1) / np.maximum(a[idx].sum(1), 1e-12) - 1
    return dict(n=len(x), days=len(a), baseline=a.sum()/len(x), tested=b.sum()/len(x),
                change=b.sum()/a.sum()-1, wins=int((b < a).sum()),
                ci=np.quantile(boot, [.025, .975]).tolist())


def timing(df, columns=("forecast", "dam"), save=True):
    df = df.sort_values(["site", *KEY]).copy()
    out = {}
    for col in columns:
        x = df.copy()
        x["forecast"] = x[col]
        x["early"] = shift(x, 1)
        x["late"] = shift(x, -1)
        x["early2"] = shift(x, 2)
        x = x.dropna(subset=["actual", "forecast", "early", "early2", "late"])
        fixed = x[x.site.isin(["ANASUN ENERGY","ANTO","ELNET","FERMA","HNG","MM&MV",
                               "NECALUXAN","START FOTOVOLTAICE","ULMENI"])]
        fixed = fixed[fixed.groupby(KEY).site.transform("size") == 9]
        sets = {"all": x, "recent": x[x.delivery_date >= "2026-12-04"],
                "no_necaluxan": x[x.site != "NECALUXAN"], "fixed9": fixed,
                "complete13": x[x.groupby(KEY).site.transform("size")==13]}
        for label, sub in sets.items():
            if sub.empty:
                continue
            p = sub.groupby(KEY, as_index=False)[["forecast","actual","late","early","early2"]].sum()
            p = p[p.interval.between(25, 68)]  # 06:00–17:00 CET, includes dawn and dusk
            if p.empty:
                continue
            out[col+"_"+label] = dict(center=center(p), **{
                m: effects(p, "forecast", m) for m in ("late", "early", "early2")})
            if save and col=="forecast" and label=="all":
                p.to_csv(DATA / "by_quarter.csv", index=False)
                out["bias"] = {name: float((sub.forecast - sub.actual).mean()) for name,sub in
                               [("morning",p[p.interval.between(29,44)]),
                                ("afternoon",p[p.interval.between(49,64)])]}
        out[col+"_sites"] = {}
        for site, s in x[x.interval.between(25,68)].groupby("site"):
            lags = [center(g)["lag"] for _,g in s[s.interval.between(29,64)].groupby("delivery_date")
                    if len(g) >= 28 and g.actual.sum() > 0 and g.forecast.sum() > 0]
            out[col+"_sites"][site] = dict(**center(s), **effects(s, "forecast", "early"),
                daily_lag=np.median(lags) if lags else None, daily_count=len(lags),
                days_late=sum(lag > 0 for lag in lags))
    return out


def replay(df, correct):
    """At each origin use the last three finished quarters. Hold target membership fixed."""
    rows = []
    for (day, site), g in df.groupby(["delivery_date", "site"]):
        g = g.set_index("interval").sort_index()
        assert list(g.index) == list(range(1, 97))
        actual = g.actual.dropna().to_dict()
        cap = g.cap.iloc[0]
        base = g.forecast.to_dict()
        early = g.forecast.shift(-1).dropna().to_dict()
        for over in range(3, 68):
            corrected, meta = correct(base, actual, over, cap)
            moved, _ = correct(early, actual, over, cap)
            for i in range(max(25, over+2), min(68, over+21)+1):
                if i not in actual:
                    continue
                rows.append((day, site, over, i, i-over, actual[i], base[i], corrected[i],
                             early[i], moved[i], meta["n_usable"] >= 2, meta["collapsed"],
                             actual.get(over), base[over]))
    return pd.DataFrame(rows, columns=["delivery_date","site","over","interval","h","actual",
                                      "base","corrected","early","moved","active","collapse",
                                      "recent","now"])


def aggregate(rows):
    grouped = rows.groupby(["delivery_date", "over", "interval", "h"])
    nums = ["actual", "base", "corrected", "early", "moved", "now", "active", "collapse"]
    out = grouped[nums].sum()
    out["n"] = grouped.size()
    out["read"] = grouped.recent.count()
    return out.reset_index()


def score(p):
    out = {}
    for lo, hi in BANDS:
        x = p[p.h.between(lo,hi)]
        if len(x):
            out[str(lo)] = {name: effects(x, ref, test) for name,ref,test in [
                ("correction","base","corrected"), ("shift","base","early"),
                ("both","base","moved"), ("after_shift","early","moved")]}
    return out


if __name__ == "__main__":
    df = load()
    result = timing(df)
    rows = replay(df, desk_function())
    p = aggregate(rows)
    p.to_csv(DATA / "pairs.csv", index=False)
    for label, mask in {"full": p.n>=1, "active": p.active>0,
                        "early_active": (p.active>0)&(p.delivery_date<"2026-12-04"),
                        "daylight": (p.now>=1)&(p.base>=1),
                        "supported": (p.n>=8)&(p.active>=5)&(p.base>=1),
                        "recent_active": (p.active>0)&(p.delivery_date>="2026-12-04"),
                        "no_collapse": (p.active>0)&(p.collapse==0)}.items():
        result[label] = score(p[mask])
    for name, subset in [("no_nec", rows[rows.site!="NECALUXAN"]),
                         ("usable", rows[rows.active]), ("read",rows[rows.recent.notna()])]:
        z = aggregate(subset)
        result[name] = score(z[z.active>0])
    (DATA / "results.json").write_text(json.dumps(result, indent=2, allow_nan=False))
