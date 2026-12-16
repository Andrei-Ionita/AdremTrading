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
from incuba_intraday import ADREM_TO_INCUBA_SCALE, predict_incuba_intraday
from portfolio_export import (ASSET_FILES, CORRECTIONS, aggregate_hourly_portfolio,
                              build_quarter_hourly_portfolio, trading_view, write_portfolio_excel)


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


def check_day_boundaries():
    for day, expected in [("2026-03-29", 92), ("2026-10-25", 100), ("2026-12-31", 96)]:
        midnight = pd.Timestamp(day, tz="Europe/Bucharest")
        ends = pd.date_range(midnight, midnight + pd.DateOffset(days=1),
                             freq="15min", inclusive="right")
        frame = pd.DataFrame(dict(Data=ends.tz_localize(None), Data_UTC=utc_strings(ends),
                                  Prediction=np.arange(1, expected+1)))
        with patch("pandas.read_excel", return_value=frame):
            quarters = build_quarter_hourly_portfolio({})
        assert delivery_times(quarters).equals(ends)
        assert round_trip(quarters).Data.dt.date.eq(midnight.date()).all()
        assert quarters.Interval.tolist() == list(range(1, expected + 1))
        assert quarters.Lookup.is_unique and quarters.Data_UTC.is_unique
        hourly = aggregate_hourly_portfolio(quarters)
        assert len(hourly) == expected // 4
        assert hourly.Prediction_Astro.sum() == frame.Prediction.sum()
    print("Checked midnight, year rollover and both DST transitions")


def trace():
    day = pd.Timestamp("2026-12-15", tz="Europe/Bucharest")
    ends = pd.date_range(day, periods=97, freq="15min")
    ghi = np.full(len(ends), 150.)
    ghi[48], ghi[49], ghi[52] = 250., 500., 1000.
    ghi[53] = 750.  # 13:15 Bucharest = 12:15 CET, trading quarter 49.
    weather = pd.DataFrame(dict(period_end=utc_strings(ends), period="PT15M", ghi=ghi,
                                air_temp=20., cloud_opacity=10., dewpoint_temp=5.,
                                relative_humidity=50., azimuth=0., zenith=30.))
    for suffix, directory, filename, location in ASSET_FILES:
        path = Path(directory)
        (path / "Solcast").mkdir(parents=True, exist_ok=True)
        weather.to_csv(path / "Solcast" / f"{location}_15min.csv", index=False)
        with patch("ml.joblib.load", return_value=MarkerModel()):
            inputs = getattr(ml, f"predicting_exporting_{filename}_15min")(1, 24, 0)
        view = trading_view(inputs)
        assert view["Interval"].iloc[49] == 49, suffix
        assert view["Delivery end"].iloc[49] == "12:15 EET", suffix
        assert view["Interval"].iloc[53] == 53, suffix
        assert view["Delivery end"].iloc[53] == "13:15 EET", suffix
        output = pd.read_excel(path / f"Results_Production_{filename}_xgb_15min.xlsx")
        assert delivery_times(output).equals(ends), suffix

    q = build_quarter_hourly_portfolio({})
    check_day_boundaries()
    cols = list(q.filter(like="Prediction_"))
    assert len(cols) == len(ASSET_FILES) + 2
    quarters = round_trip(q)
    cet_ends = delivery_times(q).tz_convert("Europe/Berlin")
    assert cet_ends[53] == pd.Timestamp("2026-12-15 12:15", tz="Europe/Berlin")
    assert delivery_intervals(cet_ends)[53] == 49
    trade_key = f"15.12.2026{49 + 4}"
    assert np.isclose(quarters.loc[quarters.Lookup == trade_key, "Prediction_Necaluxan"].item(), .150)
    print("12:15 CET end -> trading Q49 -> 13:15 Bucharest end -> workbook Q53")
    noon = quarters[quarters.Lookup.astype(str) == "15.12.202649"]
    assert len(noon) == 1
    assert np.isclose(noon.Prediction_Necaluxan.item(), .100)
    assert (noon[cols].iloc[0] > quarters[cols].iloc[48]).all()
    hourly = round_trip(aggregate_hourly_portfolio(q))
    value = hourly.loc[hourly.Interval == 13, "Prediction_Necaluxan"].item()
    assert np.isclose(value, .360)
    print(f"12:15 Bucharest end -> feature 50 -> Q49, noon hour {value:.3f} MWh for Necaluxan")

    origin = day + pd.Timedelta(hours=12)
    baseline = pd.read_excel("Necaluxan/Results_Production_Necaluxan_xgb_15min.xlsx")
    configs = {c.asset_key: c for c in vars(intraday).values()
               if isinstance(c, intraday.PortfolioIntradayConfig)}
    for site in CORRECTIONS:
        if site == "incuba":
            scale = ADREM_TO_INCUBA_SCALE
            result = predict_incuba_intraday(baseline, weather, origin, .05 * scale)
        else:
            config = configs["ferma_frumusica" if site == "ferma" else site]
            scale = config.baseline_scale
            result = intraday.predict_portfolio_intraday(config, baseline, weather, origin, .05 * scale)
        first = result.iloc[0]
        assert first.Data == pd.Timestamp("2026-12-15 12:15"), site
        assert first.Reference_DAM_Prediction == round(.05 * scale, 3), site
        assert first.Prediction_DAM == np.round(.10 * scale, 3), site
        assert first.Actual_minus_DAM == 0 and first.Prediction_ID == first.Prediction_DAM, site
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
