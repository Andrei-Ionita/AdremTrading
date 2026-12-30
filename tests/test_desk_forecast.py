"""The forecast published for the trading desk: base forecasts saved by the web app, and the
meter-corrected forecast the power-reader worker publishes from them."""
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd

import desk_forecast as desk
from incuba_intraday import predict_incuba_intraday
from portfolio_intraday import (
    NECALUXAN_INTRADAY_CONFIG,
    RENEWABLE_ENERGY_HOLDING_SCALE,
    ULMENI_INTRADAY_CONFIG,
    PortfolioIntradayConfig,
    predict_portfolio_intraday,
)
from power_reading.service import PowerReading

LOCAL = "Europe/Bucharest"
NOW = pd.Timestamp("2026-06-01 10:05", tz=LOCAL)          # quarter ending 10:00 is the last complete one
ORIGIN = pd.Timestamp("2026-06-01 10:00", tz=LOCAL)
GENERATED = pd.Timestamp("2026-06-01 06:12", tz="UTC")
CONFIG = PortfolioIntradayConfig(
    asset_key="test_asset", display_name="Test Asset", dam_results_path=Path("dam.xlsx"),
    weather_path=Path("weather.csv"), intraday_results_path=Path("intraday.xlsx"),
)
PLANT = desk.DeskPlant("TEST PLANT", CONFIG)
W = lambda minutes: float(np.exp(-np.log(2) * (minutes - 15) / 120))


def base_frame(start="2026-06-01 09:00", end="2026-06-03 00:00", prediction=1.0, ghi=100.0):
    """What the worker loads from desk_forecast_base for one plant."""
    ends = pd.date_range(pd.Timestamp(start, tz=LOCAL), pd.Timestamp(end, tz=LOCAL), freq="15min")
    return pd.DataFrame({"delivery_end": ends.tz_convert("UTC"), "prediction_mwh": prediction, "ghi": ghi,
                         "generated_at": GENERATED})


def readings(asset="test_asset", values=(2.0, 4.0, 6.0, 8.0), stamps=("09:45", "09:50", "09:55", "10:00")):
    return [PowerReading(asset, pd.Timestamp(f"2026-06-01 {stamp}", tz=LOCAL).tz_convert("UTC").isoformat(),
                         value, None, None, "test") for stamp, value in zip(stamps, values)]


def getter(samples):
    return lambda asset, *, start, end: samples


def by_end(rows):
    return {pd.Timestamp(row[1]).tz_convert(LOCAL).strftime("%d %H:%M"): row for row in rows}


class PlantListTests(unittest.TestCase):
    def test_corrected_plants_carry_the_trade_workbooks_names(self):
        self.assertEqual(
            {plant.name: plant.config.asset_key for plant in desk.PLANTS},
            {"ASTRO": "astro", "IMPERIAL": "imperial", "MM&MV": "mm_mv", "ELNET": "elnet", "HORECO": "horeco",
             "HNG": "hng", "INCUBA": "incuba", "ANTO": "anto", "FERMA": "ferma_frumusica",
             "NECALUXAN": "necaluxan", "ULMENI": "ulmeni", "START FOTOVOLTAICE": "start_fotovoltaice",
             "ANASUN ENERGY": "anasun", "RENEWABLE ENERGY HOLDING": "renewable_energy_holding",
             "NATURAL ENERGY PROD": "natural_energy_prod"},
        )

    def test_incuba_through_the_portfolio_rule_gives_what_its_own_module_gives(self):
        incuba = next(plant for plant in desk.PLANTS if plant.name == "INCUBA").config
        frame, weather = desk.correction_inputs(base_frame(prediction=0.2))
        ours = predict_portfolio_intraday(incuba, frame, weather, ORIGIN, 0.21, target_start=NOW)
        theirs = predict_incuba_intraday(frame, weather, ORIGIN, 0.21, target_start=NOW)
        pd.testing.assert_series_equal(ours["Prediction_ID"], theirs["Prediction_ID"])
        pd.testing.assert_series_equal(ours["Prediction_DAM"], theirs["Prediction_DAM"])
        self.assertGreater(ours["Prediction_ID"].iloc[0], ours["Prediction_DAM"].iloc[0])


class PlantForecastTests(unittest.TestCase):
    def test_coming_quarters_carry_the_base_forecast_and_the_meter_corrected_one_in_mw(self):
        rows, state = desk.plant_forecast(PLANT, base_frame(), NOW, getter(readings()))
        found = by_end(rows)
        # 10:05: the quarter to 10:15 is running, so the first published end is 10:30.
        self.assertEqual(min(found), "01 10:30")
        self.assertEqual(state["status"], "corrected")
        energy = 1.25                                        # 2, 4, 6, 8 MW over the quarter to 10:00
        first = found["01 10:30"]
        self.assertEqual(first[0], "TEST PLANT")
        self.assertAlmostEqual(first[2], 4.0)                # 1 MWh a quarter is 4 MW
        self.assertAlmostEqual(first[3], (1.0 + (energy - 1.0) * W(30)) * 4, places=2)
        self.assertTrue(first[4])
        self.assertEqual(first[5], NOW.tz_convert("UTC").to_pydatetime())
        self.assertEqual(first[6], ORIGIN.tz_convert("UTC").to_pydatetime())
        self.assertAlmostEqual(first[7], (energy - 1.0) * 4)
        self.assertEqual(first[8], GENERATED.to_pydatetime())
        self.assertIsNone(first[9])
        self.assertAlmostEqual(found["01 12:15"][3], (1.0 + 0.25 * 0.5) * 4, places=2)     # two hours on

    def test_after_the_bucharest_day_only_the_base_forecast_is_published(self):
        rows, _ = desk.plant_forecast(PLANT, base_frame(), NOW, getter(readings()))
        found = by_end(rows)
        self.assertTrue(found["02 00:00"][4])                # the day's last quarter is still corrected
        tomorrow = found["02 00:15"]
        self.assertAlmostEqual(tomorrow[2], 4.0)
        self.assertIsNone(tomorrow[3])
        self.assertFalse(tomorrow[4])
        self.assertEqual(max(found), "03 00:00")             # to the end of tomorrow

    def test_without_usable_readings_the_base_forecast_is_published_with_the_reason(self):
        rows, state = desk.plant_forecast(PLANT, base_frame(), NOW, getter([]))
        self.assertEqual(state["status"], "baseline")
        self.assertIn("No Test Asset power samples", state["note"])
        first = by_end(rows)["01 10:30"]
        self.assertAlmostEqual(first[2], 4.0)
        self.assertIsNone(first[3])
        self.assertFalse(first[4])
        self.assertIsNone(first[6])
        self.assertIn("No Test Asset power samples", first[9])

    def test_a_base_forecast_without_the_completed_quarter_cannot_be_corrected_yet(self):
        rows, state = desk.plant_forecast(PLANT, base_frame(start="2026-06-01 10:15"), NOW, getter(readings()))
        self.assertEqual(state["status"], "baseline")
        self.assertIn("missing the completed quarter", state["note"])
        self.assertEqual(len(rows), len(base_frame(start="2026-06-01 10:30")))

    def test_1013_replay_accepts_0945_and_rejects_0952_for_the_1000_end(self):
        for lag, eligible in [(0, True), (7, False), (None, False)]:
            base = base_frame()
            issued = ORIGIN - desk.QUARTER + pd.Timedelta(minutes=lag) if lag is not None else pd.NaT
            base.loc[base.delivery_end == ORIGIN, "generated_at"] = issued.tz_convert("UTC")
            rows, state = desk.plant_forecast(PLANT, base, ORIGIN + pd.Timedelta(minutes=13), getter(readings()))
            self.assertEqual(rows[0][4], eligible)
            self.assertEqual(pd.Timestamp(rows[0][1]), ORIGIN + 2 * desk.QUARTER)
            if not eligible:
                self.assertIn("delivery start", state["note"])
                self.assertTrue(all(row[3] is None for row in rows))

    def test_without_a_saved_base_forecast_nothing_is_published(self):
        for missing in (None, base_frame().iloc[0:0], base_frame(end="2026-06-01 10:15")):
            rows, state = desk.plant_forecast(PLANT, missing, NOW, getter(readings()))
            self.assertEqual(rows, [])
            self.assertEqual(state["status"], "missing")

    def test_the_plants_scale_and_cap_apply_to_the_published_base_forecast(self):
        scaled = desk.DeskPlant("RENEWABLE ENERGY HOLDING", replace(CONFIG, baseline_scale=RENEWABLE_ENERGY_HOLDING_SCALE))
        rows, _ = desk.plant_forecast(scaled, base_frame(prediction=0.5), NOW, getter([]))
        self.assertAlmostEqual(rows[0][2], 0.5 * RENEWABLE_ENERGY_HOLDING_SCALE * 4)
        capped = desk.DeskPlant("ULMENI", replace(CONFIG, max_interval_energy_mwh=ULMENI_INTRADAY_CONFIG.max_interval_energy_mwh))
        rows, _ = desk.plant_forecast(capped, base_frame(prediction=2.0), NOW, getter([]))
        self.assertAlmostEqual(rows[0][2], 4.35)

    def test_a_dark_quarter_is_published_at_zero_after_the_correction(self):
        base = base_frame()
        dark = base["delivery_end"] >= pd.Timestamp("2026-06-01 21:00", tz=LOCAL)
        base.loc[dark, "ghi"] = 0.0
        found = by_end(desk.plant_forecast(PLANT, base, NOW, getter(readings()))[0])
        self.assertEqual(found["01 21:00"][3], 0.0)
        self.assertGreater(found["01 20:45"][3], 4.0)


class BaseRowsTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        root = Path(self.folder.name)
        self.config = replace(CONFIG, dam_results_path=root / "dam.xlsx", weather_path=root / "weather.csv")
        self.plant = desk.DeskPlant("TEST PLANT", self.config)

    def write(self, start="2026-06-01 10:15", periods=672, prediction=1.0, ghi=100.0):
        ends = pd.date_range(pd.Timestamp(start, tz=LOCAL), periods=periods, freq="15min")
        pd.DataFrame({"Data": ends.tz_localize(None), "Interval": ends.hour * 4 + ends.minute // 15 + 1,
                      "Prediction": prediction}).to_excel(self.config.dam_results_path, index=False)
        pd.DataFrame({"period_end": ends.tz_convert("UTC").strftime("%Y-%m-%dT%H:%M:%SZ"),
                      "ghi": ghi}).to_csv(self.config.weather_path, index=False)
        os.utime(self.config.dam_results_path, (GENERATED.timestamp(), GENERATED.timestamp()))
        return ends

    def test_the_base_file_becomes_rows_by_delivery_end_with_the_radiation_and_when_it_was_made(self):
        self.write()
        rows = desk.base_rows(self.plant, NOW)
        first = rows[0]
        self.assertEqual(first[0], "test_asset")
        self.assertEqual(first[1], pd.Timestamp("2026-06-01 10:15", tz=LOCAL).tz_convert("UTC").to_pydatetime())
        self.assertEqual(first[2:4], (1.0, 100.0))
        self.assertEqual(first[4], GENERATED.to_pydatetime())
        # to the end of the day after tomorrow, not the whole week
        self.assertEqual(pd.Timestamp(rows[-1][1]).tz_convert(LOCAL), pd.Timestamp("2026-06-04 00:00", tz=LOCAL))

    def test_quarters_already_delivered_are_not_rewritten(self):
        self.write(start="2026-06-01 06:00")
        rows = desk.base_rows(self.plant, NOW)
        self.assertEqual(pd.Timestamp(rows[0][1]).tz_convert(LOCAL), ORIGIN)       # the last complete quarter on

    def test_mid_quarter_refresh_cannot_overwrite_the_completed_reference(self):
        self.write(start="2026-06-01 09:45")
        late = (ORIGIN - pd.Timedelta(minutes=8)).timestamp()
        os.utime(self.config.dam_results_path, (late, late))
        rows = desk.base_rows(self.plant, NOW)
        self.assertEqual(pd.Timestamp(rows[0][1]), ORIGIN + desk.QUARTER)
        self.assertTrue(all(end - desk.QUARTER >= made for _, end, _, _, made in rows))

    def test_a_quarter_without_weather_keeps_its_forecast_with_no_radiation(self):
        self.write()
        weather = pd.read_csv(self.config.weather_path).iloc[1:]
        weather.to_csv(self.config.weather_path, index=False)
        rows = desk.base_rows(self.plant, NOW)
        self.assertIsNone(rows[0][3])
        self.assertEqual(rows[1][3], 100.0)

    def test_a_base_file_with_an_invalid_forecast_is_refused(self):
        self.write(prediction=-1.0)
        with self.assertRaises(desk.DeskForecastError):
            desk.base_rows(self.plant, NOW)

    def test_a_missing_base_file_is_refused(self):
        with self.assertRaises(desk.DeskForecastError):
            desk.base_rows(self.plant, NOW)


class FakeCursor:
    def __init__(self, connection):
        self.connection = connection

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.connection.executed.append((" ".join(sql.split()), params))

    def fetchall(self):
        return self.connection.base_rows


class FakeConnection:
    def __init__(self, base_rows=()):
        self.base_rows = list(base_rows)
        self.executed, self.commits = [], 0

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass


def stored_base(asset, frame):
    return [(asset, end.to_pydatetime(), prediction, ghi, GENERATED.to_pydatetime())
            for end, prediction, ghi in zip(frame["delivery_end"], frame["prediction_mwh"], frame["ghi"])]


class PublishTests(unittest.TestCase):
    def setUp(self):
        self.written = []
        patcher = mock.patch.object(desk, "_write_rows",
                                    lambda cursor, sql, rows: self.written.append((" ".join(sql.split()), list(rows))))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.plants = (PLANT, desk.DeskPlant("OTHER", replace(CONFIG, asset_key="other", display_name="Other")),
                       desk.DeskPlant("ABSENT", replace(CONFIG, asset_key="absent", display_name="Absent")))

    def test_the_worker_publishes_every_plant_it_has_a_base_forecast_for(self):
        connection = FakeConnection(stored_base("test_asset", base_frame()) + stored_base("other", base_frame()))

        def samples(asset, *, start, end):
            return readings(asset) if asset == "test_asset" else []

        summary = desk.publish_corrections(NOW, connection=connection, readings_getter=samples, plants=self.plants)
        self.assertEqual((summary["corrected"], summary["baseline"], summary["missing"]), (1, 1, 1))
        sql, rows = self.written[0]
        self.assertIn("INSERT INTO desk_forecast (", sql)
        self.assertIn("ON CONFLICT (plant, delivery_end) DO UPDATE", sql)
        self.assertEqual({row[0] for row in rows}, {"TEST PLANT", "OTHER"})
        self.assertEqual(summary["rows"], len(rows))
        self.assertEqual(connection.commits, 1)
        select = next(params for statement, params in connection.executed if "FROM desk_forecast_base" in statement)
        self.assertEqual(select[0], ORIGIN.tz_convert("UTC").to_pydatetime())      # the completed quarter on
        self.assertTrue(any("DELETE FROM desk_forecast WHERE" in statement for statement, _ in connection.executed))

    def test_one_plant_failing_unexpectedly_does_not_stop_the_others(self):
        connection = FakeConnection(stored_base("test_asset", base_frame()) + stored_base("other", base_frame()))

        def samples(asset, *, start, end):
            if asset == "other":
                raise RuntimeError("database away")
            return readings(asset)

        real = desk.plant_forecast

        def flaky(plant, base, run_time, readings_getter):
            if plant.name == "OTHER":
                raise ZeroDivisionError("unexpected")
            return real(plant, base, run_time, readings_getter)

        with mock.patch.object(desk, "plant_forecast", flaky):
            summary = desk.publish_corrections(NOW, connection=connection, readings_getter=samples, plants=self.plants)
        self.assertEqual(summary["corrected"], 1)
        self.assertEqual(summary["failed"], {"OTHER": "ZeroDivisionError"})
        self.assertEqual({row[0] for row in self.written[0][1]}, {"TEST PLANT"})

    def test_with_nothing_to_publish_nothing_is_written(self):
        connection = FakeConnection()
        summary = desk.publish_corrections(NOW, connection=connection, readings_getter=getter([]), plants=self.plants)
        self.assertEqual((summary["missing"], summary["rows"]), (3, 0))
        self.assertEqual(self.written, [])

    def test_the_web_app_saves_each_base_forecast_and_reports_the_ones_it_could_not_read(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        good = desk.DeskPlant("GOOD", replace(CONFIG, dam_results_path=root / "dam.xlsx", weather_path=root / "w.csv"))
        bad = desk.DeskPlant("BAD", replace(CONFIG, asset_key="bad", dam_results_path=root / "none.xlsx"))
        ends = pd.date_range(pd.Timestamp("2026-06-01 10:15", tz=LOCAL), periods=8, freq="15min")
        pd.DataFrame({"Data": ends.tz_localize(None), "Interval": ends.hour * 4 + ends.minute // 15 + 1,
                      "Prediction": 1.0}).to_excel(good.config.dam_results_path, index=False)
        pd.DataFrame({"period_end": ends.tz_convert("UTC").strftime("%Y-%m-%dT%H:%M:%SZ"),
                      "ghi": 50.0}).to_csv(good.config.weather_path, index=False)
        connection = FakeConnection()
        os.utime(good.config.dam_results_path, (GENERATED.timestamp(), GENERATED.timestamp()))
        saved, errors = desk.publish_base(NOW, connection=connection, plants=(good, bad))
        self.assertEqual(saved, {"GOOD": 8})
        self.assertEqual(list(errors), ["BAD"])
        sql, rows = self.written[0]
        self.assertIn("INSERT INTO desk_forecast_base (", sql)
        # an older forecast never replaces a newer one for the same quarter
        self.assertIn("WHERE EXCLUDED.generated_at >= desk_forecast_base.generated_at", sql)
        self.assertEqual(len(rows), 8)
        self.assertTrue(any("CREATE TABLE IF NOT EXISTS desk_forecast_base" in s for s, _ in connection.executed))
        self.assertEqual(connection.commits, 1)


    def test_web_and_worker_publish_identical_values_and_end_labels(self):
        connection = FakeConnection(stored_base("test_asset", base_frame()))
        opts = dict(connection=connection, readings_getter=getter(readings()), plants=(PLANT,))
        with mock.patch.object(desk, "base_rows", return_value=connection.base_rows):
            snapshot = desk.publish_portfolio_snapshot(NOW, **opts)
        self.assertEqual(connection.commits, 1)
        self.assertEqual(snapshot.warnings, [])
        self.assertEqual(snapshot.run_time, NOW)
        path = CONFIG.intraday_results_path
        self.assertEqual(snapshot.details[path]["Interval"].iloc[[0, -1]].tolist(), [42, 96])
        self.assertEqual(snapshot.details[path].query("Interval == 49").iloc[0].Data.hour, 12)
        desk.publish_corrections(NOW, **opts)
        self.assertEqual(self.written[1], self.written[2])
        for _, end, base, corrected, moved, *_ in self.written[2][1]:
            self.assertEqual(snapshot.energy[path].loc[end] * 4, corrected if moved else base)

    def test_a_database_failure_discards_uncommitted_corrections_and_hides_details(self):
        connection = FakeConnection(stored_base("test_asset", base_frame()))
        connection.commit = mock.Mock(side_effect=RuntimeError("secret database address"))
        with mock.patch.object(desk, "base_rows", return_value=connection.base_rows):
            snapshot = desk.publish_portfolio_snapshot(
                NOW, connection=connection, readings_getter=getter(readings()), plants=(PLANT,))
        self.assertEqual(snapshot.energy, {})
        self.assertEqual(snapshot.details, {})
        self.assertIn("RuntimeError", snapshot.warnings[0])
        self.assertNotIn("secret", snapshot.warnings[0])

    def test_web_warns_about_missing_plants_and_preserves_the_others(self):
        connection = FakeConnection(stored_base("test_asset", base_frame()))
        with mock.patch.object(desk, "base_rows", side_effect=[connection.base_rows, [], []]):
            snapshot = desk.publish_portfolio_snapshot(
                NOW, connection=connection, readings_getter=getter(readings()), plants=self.plants)
        self.assertEqual(len(snapshot.energy), 1)
        self.assertIn("ABSENT", snapshot.warnings[0])
        self.assertIn("OTHER", snapshot.warnings[0])


class PublisherLoopTests(unittest.TestCase):
    def test_the_loop_publishes_until_stopped_and_survives_a_failure(self):
        import threading

        stop = threading.Event()
        calls = []

        def publish():
            calls.append(len(calls))
            if len(calls) == 1:
                raise RuntimeError("database away")
            if len(calls) == 3:
                stop.set()
            return {"corrected": 1, "baseline": 0, "missing": 0, "rows": 5, "failed": {}}

        desk.run_publisher(stop, interval_seconds=0, publish=publish, prepare=lambda: None)
        self.assertEqual(len(calls), 3)


if __name__ == "__main__":
    unittest.main()
