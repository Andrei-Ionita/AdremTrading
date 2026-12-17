import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np
import pandas as pd

import ml
import portfolio_intraday as intraday
from forecast_time import delivery_times, delivery_intervals, local_day_end, round_delivery, utc_strings
from incuba_intraday import predict_incuba_intraday
from portfolio_export import (
    ASSET_FILES, CORRECTIONS, aggregate_hourly_portfolio, build_quarter_hourly_portfolio,
    capture_references, trading_view, write_portfolio_excel,
)


def baseline(times, prediction=0.1):
    return pd.DataFrame({"Data": times.tz_localize(None), "Data_UTC": utc_strings(times),
                         "Interval": times.hour * 4 + times.minute // 15 + 1, "Prediction": prediction})


def weather(times):
    return pd.DataFrame({"period_end": utc_strings(times), "ghi": 100.0, "air_temp": 20.0,
                         "cloud_opacity": 10.0, "dewpoint_temp": 5.0, "relative_humidity": 50.0,
                         "azimuth": 0.0, "zenith": 0.0})


class ForecastDstTests(unittest.TestCase):
    def test_standalone_weather_uses_bucharest_in_both_seasons(self):
        times = pd.to_datetime(["2026-01-10 10:15Z", "2026-07-10 09:15Z"]).tz_convert("Europe/Bucharest")
        previous = Path.cwd()
        with tempfile.TemporaryDirectory() as temp:
            try:
                os.chdir(temp)
                for site, folder, location in (("3D_Steel", "3D_Steel", "Prahova"),
                                               ("Motif", "Motif", "Varfu_Campului"),
                                               ("RES", "RES Energy", "Mihai_Bravu")):
                    with self.subTest(asset=site):
                        path = Path(folder)
                        (path / "Solcast").mkdir(parents=True)
                        (path / "Production").mkdir()
                        weather(times).to_csv(path / "Solcast" / f"{location}_15min.csv", index=False)
                        with patch("ml.joblib.load") as load:
                            load.return_value.predict.return_value = np.array([0.1, 0.2])
                            result = getattr(ml, f"predicting_exporting_{site}_15min")(1, 24, 0)
                        self.assertEqual(result.Interval.tolist(), [49, 49])
                        view = trading_view(result)
                        self.assertEqual(view.Interval.tolist(), [49, 49])
                        self.assertEqual(view["Delivery end"].tolist(), ["12:15 EET", "12:15 EEST"])
            finally:
                os.chdir(previous)

    def test_intraday_weather_and_aurora_keep_both_repeated_ends(self):
        ends = pd.to_datetime(["2026-10-25 00:15Z", "2026-10-25 01:15Z"])
        past = weather(ends)
        future = weather(ends[1:]).assign(ghi=200.0)
        meters = pd.DataFrame({"Timestamp": ["2026-10-25T03:15:00+03:00", "2026-10-25T03:15:00+02:00"],
                               "Energy_MWh": [0.1, 0.2]})
        with patch("pandas.read_csv", side_effect=[future, past]), patch("ml.st"):
            merged = ml._intraday_inputs(meters, "forecast", "past")
        self.assertEqual(merged.Radiatie.tolist(), [100, 200])
        self.assertEqual(merged.Productie.tolist(), [0.1, 0.2])
        view = trading_view(merged.rename(columns={"Timestamp": "Data"}))
        self.assertEqual(view["Delivery end"].tolist(), ["03:15 EEST", "03:15 EET"])
        self.assertEqual(view.Interval.tolist(), [13, 17])

    def test_aurora_converts_utc_once_and_retains_local_uploads(self):
        local = ml._aurora_times(pd.Series(["2026-01-10 12:15", "2026-07-10 12:15"]))
        utc = ml._aurora_times(pd.Series(["2026-01-10 10:15Z", "2026-07-10 09:15Z"]))
        pd.testing.assert_series_equal(local, utc)
        pd.testing.assert_series_equal(ml._aurora_times(local), local)
        with self.assertRaisesRegex(ValueError, "mix local"):
            ml._aurora_times(pd.Series(["2026-01-10 12:15", "2026-07-10 09:15Z"]))

    def test_manual_aurora_forecasts_match_solcast_and_store_bucharest_ends(self):
        ends = pd.to_datetime(["2026-07-10 20:30Z", "2026-07-10 20:45Z"])
        readings = pd.DataFrame({"Timestamp": ends, "Energy_MWh": [0.1, 0.2]})
        previous = Path.cwd()
        with tempfile.TemporaryDirectory() as temp:
            try:
                os.chdir(temp)
                for site, location in (("Astro", "Luna"), ("Imperial", "Jucu")):
                    with self.subTest(asset=site):
                        folder = Path(site) / "Solcast"
                        folder.mkdir(parents=True)
                        weather(ends[:1]).to_csv(folder / f"{location}_15min_past.csv", index=False)
                        weather(ends[1:]).to_csv(folder / f"{location}_15min.csv", index=False)
                        with (patch("ml.st") as ui, patch("ml.joblib.load") as load, patch("builtins.print")):
                            load.return_value.predict.return_value = np.array([0.3])
                            getattr(ml, f"predicting_exporting_{site}_Intraday_15min")(readings)
                        displayed = ui.dataframe.call_args.args[0]
                        self.assertEqual(displayed["Delivery end"].tolist(), ["23:30 EEST", "23:45 EEST"])
                        self.assertEqual(displayed.Interval.tolist(), [94, 95])
                        saved = pd.read_excel(Path(site) / f"Results_Production_{site}_xgb_intraday_15min.xlsx")
                        self.assertEqual(saved.Data.tolist(), ends.tz_convert("Europe/Bucharest").tz_localize(None).tolist())
            finally:
                os.chdir(previous)

    def test_all_generators_keep_each_real_interval_and_use_local_clock(self):
        times = pd.date_range("2026-10-25", "2026-10-26", freq="15min",
                              tz="Europe/Bucharest", inclusive="left")
        model = Mock()
        model.n_features_in_ = 6
        model.predict.side_effect = lambda data: np.full(len(data), 0.1)
        previous = Path.cwd()
        with tempfile.TemporaryDirectory() as temp:
            try:
                os.chdir(temp)
                for suffix, directory, filename, location in ASSET_FILES:
                    with self.subTest(asset=suffix):
                        path = Path(directory)
                        (path / "Solcast").mkdir(parents=True, exist_ok=True)
                        weather(times).to_csv(path / "Solcast" / f"{location}_15min.csv", index=False)
                        function = getattr(ml, f"predicting_exporting_{filename}_15min")
                        with patch("ml.joblib.load", return_value=model):
                            function(1, 24, 0)
                        output = pd.read_excel(path / f"Results_Production_{filename}_xgb_15min.xlsx")
                        self.assertEqual(len(output), 100)
                        self.assertEqual(output.Data.duplicated().sum(), 4)
                        pd.testing.assert_index_equal(delivery_times(output), times, check_names=False)
                        self.assertEqual(output.Interval.tolist(), [96] + list(range(1, 100)))
                        self.assertEqual(output.Lookup.iloc[0], "24.10.202696")
                        self.assertFalse(output.Lookup.duplicated().any())
                        self.assertEqual(output.Interval.tolist(), delivery_intervals(times).tolist())
            finally:
                os.chdir(previous)

    def test_ordinary_day_numbers_delivery_ends_one_through_96(self):
        from forecast_time import label_site_forecast

        ends = pd.date_range("2026-12-18 00:15", periods=96, freq="15min", tz="Europe/Bucharest")
        frame = baseline(ends)
        label_site_forecast(frame, ends)
        self.assertEqual(frame.Interval.tolist(), list(range(1, 97)))
        self.assertEqual(frame.Lookup.iloc[[0, 48, -1]].tolist(),
                         ["18.12.20261", "18.12.202649", "18.12.202696"])
        pd.testing.assert_index_equal(delivery_times(frame), ends, check_names=False)

    def test_exports_preserve_23_24_25_hour_energy_and_unique_delivery_keys(self):
        for day, count in (("2026-03-29", 92), ("2026-10-18", 96), ("2026-10-25", 100)):
            with self.subTest(day=day):
                start = pd.Timestamp(day, tz="Europe/Bucharest")
                times = pd.date_range(start, start + pd.DateOffset(days=1), freq="15min", inclusive="right")
                frame = baseline(times)
                with patch("pandas.read_excel", return_value=frame):
                    result = build_quarter_hourly_portfolio({})
                self.assertEqual(len(result), count)
                pd.testing.assert_index_equal(delivery_times(result), times, check_names=False)
                self.assertFalse(result.Lookup.duplicated().any())
                self.assertFalse(result.Data_UTC.duplicated().any())
                hourly = aggregate_hourly_portfolio(result)
                self.assertEqual(len(hourly), count // 4)
                pd.testing.assert_index_equal(delivery_times(hourly), times[3::4], check_names=False)
                self.assertEqual(hourly.Interval.tolist(), list(range(1, count // 4 + 1)))
                self.assertFalse(hourly.Lookup.duplicated().any())
                for column in result.filter(like="Prediction_"):
                    self.assertAlmostEqual(result[column].sum(), hourly[column].sum())
                for output in (result, hourly):
                    buffer = io.BytesIO()
                    write_portfolio_excel(output, buffer)
                    buffer.seek(0)
                    reread = pd.read_excel(buffer)
                    self.assertNotIn('Data_UTC', reread.columns)
                    self.assertEqual(len(reread), len(output))
                    np.testing.assert_allclose(reread.filter(like='Prediction_'), output.filter(like='Prediction_'))
                    self.assertTrue(reread.Data.eq(start.tz_localize(None)).all())
                    self.assertEqual(reread.Interval.tolist(), output.Interval.tolist())
                    self.assertFalse(reread.Lookup.duplicated().any())

    def test_trading_view_counts_bucharest_quarters_through_midnight(self):
        for day, count in (("2026-03-29", 92), ("2026-10-25", 100), ("2026-12-31", 96)):
            with self.subTest(day=day):
                midnight = pd.Timestamp(day, tz="Europe/Bucharest")
                ends = pd.date_range(midnight, midnight + pd.DateOffset(days=1), freq="15min", inclusive="right")
                view = trading_view(baseline(ends))
                self.assertEqual(view["Interval"].tolist(), list(range(1, count + 1)))
                self.assertEqual(view["Delivery end"].tolist(), ends.strftime("%H:%M %Z").tolist())
                self.assertNotIn("Data_UTC", view)
                self.assertTrue(view["Delivery day"].eq(midnight.date()).all())
                self.assertTrue(view["Delivery end"].is_unique)

    def test_midnight_end_is_final_delivery_and_can_be_the_next_reference(self):
        origin = pd.Timestamp("2026-12-31 23:45", tz="Europe/Bucharest")
        times = pd.date_range(origin, origin.normalize() + pd.DateOffset(days=2), freq="15min")
        frame = baseline(times)
        frame.loc[1, "Prediction"] = 0.05
        config = intraday.NECALUXAN_INTRADAY_CONFIG
        final = intraday.predict_portfolio_intraday(config, frame, weather(times), origin, 0.10)
        self.assertEqual(final.Prediction_ID.tolist(), [0.05])
        self.assertEqual(delivery_times(final)[0], times[1])
        following = intraday.predict_portfolio_intraday(config, frame, weather(times), times[1], 0.05)
        self.assertEqual(following.Actual_minus_DAM.iloc[0], 0)
        self.assertEqual(delivery_times(following)[0], times[2])

    def test_every_correction_survives_future_dst_rows(self):
        origin = pd.Timestamp("2026-10-18 12:00", tz="Europe/Bucharest")
        times = pd.date_range(origin, pd.Timestamp("2026-10-25 12:00", tz="Europe/Bucharest"), freq="15min")
        frame = baseline(times).drop(columns="Data_UTC")
        for config in vars(intraday).values():
            if not isinstance(config, intraday.PortfolioIntradayConfig) or config.asset_key == "motif":
                continue
            with self.subTest(asset=config.asset_key):
                result = intraday.predict_portfolio_intraday(config, frame, weather(times), origin, 0.08)
                self.assertEqual(result.Data.iloc[-1], pd.Timestamp("2026-10-19 00:00"))
                self.assertGreater(result.Correction_weight.iloc[0], 0)
                self.assertAlmostEqual(result.Prediction_ID.iloc[0], 0.08, places=3)
        result = predict_incuba_intraday(frame, weather(times), origin, 0.08)
        self.assertAlmostEqual(result.Prediction_ID.iloc[0], 0.08, places=3)

    def test_corrections_work_inside_both_folds_and_end_at_local_midnight(self):
        for value in ("2026-10-25 00:15Z", "2026-10-25 01:15Z", "2026-03-29 00:15Z"):
            origin = pd.Timestamp(value).tz_convert("Europe/Bucharest")
            times = pd.date_range(origin.normalize(), local_day_end(origin), freq="15min")
            frame = baseline(times)
            self.assertEqual(round_delivery(origin + pd.Timedelta(minutes=2), "floor"), origin)
            config = intraday.NECALUXAN_INTRADAY_CONFIG
            for result in (intraday.predict_portfolio_intraday(config, frame, weather(times), origin, 0.08),
                           predict_incuba_intraday(frame, weather(times), origin, 0.08)):
                self.assertEqual(result.Data.iloc[-1].strftime("%H:%M"), "00:00")
                self.assertTrue(((delivery_times(result) - pd.Timedelta(minutes=15)).date == origin.date()).all())
                self.assertFalse(result.Data_UTC.duplicated().any())
                self.assertAlmostEqual(result.Prediction_ID.iloc[0], 0.08, places=3)

    def test_refresh_matches_repeated_hour_by_utc_and_rejects_invalid_interval(self):
        ends = pd.date_range("2026-10-25 00:15Z", periods=5, freq="15min").tz_convert("Europe/Bucharest")
        self.assertEqual(ends[0].tz_localize(None), ends[-1].tz_localize(None))
        frame = baseline(ends, np.arange(1, 6) / 10)
        with tempfile.TemporaryDirectory() as temp, patch.object(intraday, "APP_ROOT", Path(temp)):
            path = Path(temp) / "Astro/Results_Production_Astro_xgb_15min.xlsx"
            path.parent.mkdir()
            frame.to_excel(path, index=False)
            written = (ends[0] - pd.Timedelta(hours=1)).timestamp()
            os.utime(path, (written, written))
            first = capture_references(now=ends[0])
            second = capture_references(first, now=ends[-1])
            self.assertEqual(first[path, ends[0].value], 0.1)
            self.assertNotIn((path, ends[0].value), second)
            self.assertEqual(second[path, ends[-1].value], 0.5)
            frame.loc[4, "Interval"] += 1
            frame.to_excel(path, index=False)
            os.utime(path, (written, written))
            self.assertEqual(capture_references(now=ends[-1]), {})

    def test_explicit_identity_handles_shuffled_folds_and_rejects_mismatches(self):
        times = pd.date_range("2026-10-25 00:00Z", periods=8, freq="15min").tz_convert("Europe/Bucharest")
        frame = baseline(times).sample(frac=1, random_state=4)
        self.assertEqual(len(delivery_times(frame).unique()), 8)
        frame.loc[frame.index[0], "Data"] += pd.Timedelta(hours=1)
        with self.assertRaisesRegex(ValueError, "disagree"):
            delivery_times(frame)

    def test_single_ambiguous_or_nonexistent_local_time_is_not_guessed(self):
        for stamp in ("2026-10-25 03:15", "2026-03-29 03:15"):
            with self.assertRaisesRegex(ValueError, "ambiguous or nonexistent"):
                delivery_times(pd.DataFrame({"Data": [stamp]}))

    def test_correction_overlay_distinguishes_both_repeated_hours(self):
        times = pd.date_range("2026-10-25 00:15Z", periods=8, freq="15min").tz_convert("Europe/Bucharest")
        corrected = baseline(times).rename(columns={"Prediction": "Prediction_ID"})
        corrected["Prediction_ID"] = np.arange(8) / 10
        paths = {str(path): corrected for _, path in CORRECTIONS.values()}
        with (patch("pandas.read_excel", side_effect=lambda path: paths.get(str(path), baseline(times))),
              patch("pathlib.Path.is_file", return_value=True)):
            result = build_quarter_hourly_portfolio(dict.fromkeys(CORRECTIONS, True))
        for suffix, _ in CORRECTIONS.values():
            np.testing.assert_allclose(result[f"Prediction_{suffix}"], np.arange(8) / 10)
        hourly = aggregate_hourly_portfolio(result)
        np.testing.assert_allclose(hourly.Prediction_AnaSun, [0.6, 2.2])


if __name__ == "__main__":
    unittest.main()
