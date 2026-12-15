"""Trace synthetic quarter markers through the app in an isolated directory."""
from io import BytesIO
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import ml
import portfolio_intraday as intraday
from forecast_time import delivery_intervals, delivery_times, utc_strings
from incuba_intraday import predict_incuba_intraday
from portfolio_export import (ASSET_FILES, CORRECTIONS, aggregate_hourly_portfolio,
                              build_quarter_hourly_portfolio, write_portfolio_excel)


class MarkerModel:
    n_features_in_ = 6

    def predict(self, features):
        x = np.asarray(features)
        # Identify each weather row by its unique GHI, independent of row order.
        markers = np.where(x == 500)
        assert len(markers[0]) == 1
        assert x[markers[0][0], 0] == 50, "Unexpected input interval at 12:15"
        return x[:, markers[1][0]].astype(float) / 5000


def round_trip(frame):
    buffer = BytesIO()
    write_portfolio_excel(frame, buffer)
    buffer.seek(0)
    return pd.read_excel(buffer)


def as_delivery_starts(frame):
    # Counterfactual only. Never write these labels to a live forecast.
    starts = delivery_times(frame).tz_convert("UTC") - pd.Timedelta(minutes=15)
    local = starts.tz_convert("Europe/Bucharest")
    return frame.assign(Data=local.tz_localize(None), Data_UTC=utc_strings(starts),
                        Interval=delivery_intervals(local),
                        Lookup=local.strftime("%d.%m.%Y") + delivery_intervals(local).astype(str))


def check_day_boundaries():
    for day, expected in [("2026-03-29", 92), ("2026-10-25", 100), ("2026-12-31", 96)]:
        midnight = pd.Timestamp(day, tz="Europe/Bucharest")
        ends = pd.date_range(midnight, midnight + pd.DateOffset(days=1),
                             freq="15min", inclusive="right")
        frame = pd.DataFrame(dict(Data=ends.tz_localize(None), Data_UTC=utc_strings(ends),
                                  Prediction_Test=np.arange(1, expected+1)))
        starts = as_delivery_starts(frame)
        assert starts.Data.dt.date.eq(midnight.date()).all()
        assert starts.Interval.tolist() == list(range(1, expected + 1))
        assert starts.Lookup.is_unique and starts.Data_UTC.is_unique
        hourly = aggregate_hourly_portfolio(starts)
        assert len(hourly) == expected // 4
        assert hourly.Prediction_Test.sum() == frame.Prediction_Test.sum()
    print("Checked midnight, year rollover and both DST transitions")


def trace():
    day = pd.Timestamp("2026-12-15", tz="Europe/Bucharest")
    ends = pd.date_range(day, periods=97, freq="15min")
    ghi = np.full(len(ends), 150.)
    ghi[48], ghi[49], ghi[52] = 250., 500., 1000.
    weather = pd.DataFrame(dict(period_end=utc_strings(ends), period="PT15M", ghi=ghi,
                                air_temp=20., cloud_opacity=10., dewpoint_temp=5.,
                                relative_humidity=50., azimuth=0., zenith=30.))
    for suffix, directory, filename, location in ASSET_FILES:
        path = Path(directory)
        (path / "Solcast").mkdir(parents=True, exist_ok=True)
        weather.to_csv(path / "Solcast" / f"{location}_15min.csv", index=False)
        with patch("ml.joblib.load", return_value=MarkerModel()):
            getattr(ml, f"predicting_exporting_{filename}_15min")(1, 24, 0)
        output = pd.read_excel(path / f"Results_Production_{filename}_xgb_15min.xlsx")
        assert delivery_times(output).equals(ends), suffix

    q = build_quarter_hourly_portfolio({})
    fixed = as_delivery_starts(q)
    check_day_boundaries()
    cols = list(q.filter(like="Prediction_"))
    assert len(cols) == len(ASSET_FILES) + 2
    for frame, expected in [(q, 50), (fixed, 49)]:
        quarters = round_trip(frame)
        noon = quarters[quarters.Lookup.astype(str) == f"15.12.2026{expected}"]
        assert len(noon) == 1
        assert np.isclose(noon.Prediction_Necaluxan.item(), .100)
        assert (noon[cols].iloc[0] > quarters[cols].iloc[48]).all()
        hourly = round_trip(aggregate_hourly_portfolio(frame))
        value = hourly.loc[hourly.Interval == 13, "Prediction_Necaluxan"].item()
        assert np.isclose(value, .210 if expected == 50 else .360)
        print(f"12:15 end -> Q{expected}, noon hour {value:.3f} MWh for Necaluxan")
    np.testing.assert_array_equal(q[cols], fixed[cols])

    origin = day + pd.Timedelta(hours=12)
    baseline = pd.DataFrame(dict(Data=q.Data, Data_UTC=q.Data_UTC, Interval=q.Interval,
                                 Prediction=q.Prediction_Necaluxan))
    configs = {c.asset_key: c for c in vars(intraday).values()
               if isinstance(c, intraday.PortfolioIntradayConfig)}
    for site in CORRECTIONS:
        if site == "incuba":
            result = predict_incuba_intraday(baseline, weather, origin, .05)
        else:
            config = configs["ferma_frumusica" if site == "ferma" else site]
            result = intraday.predict_portfolio_intraday(config, baseline, weather, origin, .05)
        first = result.iloc[0]
        assert first.Data == pd.Timestamp("2026-12-15 12:15"), site
        assert first.Reference_DAM_Prediction == first.Prediction_DAM, site
        if site == "necaluxan":
            print(f"12:00 meter .050, reference {first.Reference_DAM_Prediction:.3f}, "
                  f"residual {first.Actual_minus_DAM:.3f} MWh")
    print(f"Verified {len(ASSET_FILES)} generators, {len(cols)} export columns, "
          f"{len(CORRECTIONS)} correction paths")


if __name__ == "__main__":
    previous = Path.cwd()
    with tempfile.TemporaryDirectory() as work:
        try:
            os.chdir(work)
            trace()
        finally:
            os.chdir(previous)
