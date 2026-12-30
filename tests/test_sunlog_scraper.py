import json
import os
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pandas as pd

import desk_forecast
from portfolio_intraday import NATURAL_ENERGY_PROD_INTRADAY_CONFIG, calculate_interval_energy
from power_reading import service
from power_reading.scrapers.sunlog_scraper import (
    SunlogReadingError, SunlogScraper, first_metrics_event, select_plant, snapshot_from_metrics,
)


NOW = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)


def metrics(value=378, stamp=None, plant_id="45"):
    return {"plantEssentialMetrics": {"plantId": plant_id, "activePower": value,
            "timestamp": stamp or NOW.isoformat()},
            "deviceEssentialMetrics": [{"activePower": 9999}],
            "plantScheduledLimitData": {"requestedPowerLimitSet": 5000}}


class SunlogTests(unittest.TestCase):
    def test_reads_plant_total_not_inverter_power_or_setpoint(self):
        result = snapshot_from_metrics(metrics(), "45", now=NOW)
        self.assertEqual(result.pv_kw, 378)
        self.assertEqual(result.timestamp_utc, NOW.isoformat())
        self.assertIsNone(result.grid_kw)
        self.assertEqual(result.source, "sunlog-active-power")

    def test_zero_is_valid_only_with_fresh_measurement(self):
        self.assertEqual(snapshot_from_metrics(metrics(0), "45", now=NOW).pv_kw, 0)
        with self.assertRaisesRegex(SunlogReadingError, "stale"):
            snapshot_from_metrics(metrics(0, (NOW - timedelta(minutes=8)).isoformat()), "45", now=NOW)

    def test_rejects_missing_negative_nonfinite_or_nonnumeric_power(self):
        for value in (None, -1, float("nan"), float("inf"), "378", True):
            with self.subTest(value=value), self.assertRaisesRegex(SunlogReadingError, "invalid"):
                snapshot_from_metrics(metrics(value), "45", now=NOW)

    def test_wrong_plant_is_not_silently_accepted(self):
        with self.assertRaisesRegex(SunlogReadingError, "another plant"):
            snapshot_from_metrics(metrics(plant_id="46"), "45", now=NOW)
        with self.assertRaises(SunlogReadingError):
            snapshot_from_metrics({}, "45", now=NOW)

    def test_timestamp_must_be_aware_fresh_and_not_future_dated(self):
        for stamp in ("invalid", "2026-12-30T12:00:00", "2026-12-30T12:03:00Z"):
            with self.subTest(stamp=stamp), self.assertRaises(SunlogReadingError):
                snapshot_from_metrics(metrics(stamp=stamp), "45", now=NOW)
        result = snapshot_from_metrics(metrics(stamp="2026-12-30T14:00:00+02:00"), "45", now=NOW)
        self.assertEqual(result.timestamp_utc, NOW.isoformat())

    def test_sse_parser_reads_initial_event_and_ignores_heartbeats(self):
        lines = [b": heartbeat", b"", b"event: DATA_INIT", ("data: " + json.dumps(metrics())).encode(), b""]
        self.assertEqual(first_metrics_event(lines, deadline=time.monotonic()+1), metrics())

    def test_sse_rejects_incomplete_oversized_or_invalid_events(self):
        cases = [["data: {}"], ["data: nope", ""], ["data: " + "x"*65536], [": heartbeat", ""]]
        for lines in cases:
            with self.subTest(lines=len(lines)), self.assertRaises(SunlogReadingError):
                first_metrics_event(lines, deadline=time.monotonic()+1)
        with self.assertRaises(SunlogReadingError):
            first_metrics_event(["data: {}", ""], deadline=0)

    def test_selects_unique_name_and_id_without_first_plant_fallback(self):
        plant = {"id":"45", "name":"PV Uzuno"}
        self.assertEqual(select_plant([{"id":"1", "name":"Other"}, plant], "PV Uzuno", "45"), plant)
        for plants in ([], [plant, plant], [{"id":"45", "name":"Other"}]):
            with self.assertRaises(SunlogReadingError):
                select_plant(plants, "PV Uzuno", "45")

    def test_service_registration_and_kw_to_mw_conversion(self):
        with patch.dict(os.environ, {"NATURAL_ENERGY_PROD_USERNAME":"user",
                                     "NATURAL_ENERGY_PROD_PASSWORD":"secret"}, clear=True), \
             patch("power_reading.service._profile_dir"), \
             patch.object(SunlogScraper, "scrape_once", return_value=snapshot_from_metrics(metrics(), "45", now=NOW)):
            scraper = service._build_scraper(service._ASSETS["natural_energy_prod"], headless=True)
            self.assertIsInstance(scraper, SunlogScraper)
            self.assertEqual(scraper.plant_id, "45")
            self.assertEqual(scraper.plant_name, "PV Uzuno")
            result = service.read_asset("Natural Energy Prod")
        self.assertAlmostEqual(result.pv_mw, 0.378)
        self.assertEqual(result.asset, "natural_energy_prod")
        self.assertEqual(result.timestamp_utc, NOW.isoformat())

    def test_auth_failure_does_not_expose_underlying_exception(self):
        with patch("power_reading.scrapers.sunlog_scraper.sync_playwright", side_effect=RuntimeError("SECRET_TOKEN")):
            with self.assertRaises(SunlogReadingError) as caught:
                SunlogScraper(username="user", password="secret").scrape_once()
        self.assertNotIn("SECRET_TOKEN", str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)
        self.assertTrue(caught.exception.__suppress_context__)

    def test_missing_credentials_and_untrusted_url_fail_before_browser_launch(self):
        with patch("power_reading.scrapers.sunlog_scraper.sync_playwright") as launch:
            for scraper in (SunlogScraper(), SunlogScraper(username="u", password="p", target_url="https://other.invalid")):
                with self.assertRaises(SunlogReadingError):
                    scraper.scrape_once()
            launch.assert_not_called()

    def test_registered_asset_integrates_and_corrects_own_forecast_without_shortfall_guard(self):
        config = NATURAL_ENERGY_PROD_INTRADAY_CONFIG
        plant = next(p for p in desk_forecast.PLANTS if p.config.asset_key == config.asset_key)
        origin = pd.Timestamp(NOW)
        stamps = pd.date_range(origin-pd.Timedelta(minutes=15), origin, freq="5min")
        readings = [service.PowerReading(config.asset_key, stamp.isoformat(), 0.4, None, None,
                                        "sunlog-active-power") for stamp in stamps]
        self.assertAlmostEqual(calculate_interval_energy(config, readings, stamps[0], origin), 0.1)
        ends = pd.date_range(origin-pd.Timedelta(minutes=15), periods=145, freq="15min")
        base = pd.DataFrame({"delivery_end":ends, "prediction_mwh":0.4, "ghi":100,
                             "generated_at":origin-pd.Timedelta(hours=2)})
        requested = []
        def getter(asset, **kwargs):
            requested.append(asset)
            return readings
        rows, state = desk_forecast.plant_forecast(plant, base, origin, getter)
        self.assertEqual(requested, ["natural_energy_prod"])
        self.assertEqual(state["status"], "corrected", state["note"])
        self.assertEqual(rows[0][0], "NATURAL ENERGY PROD")
        self.assertAlmostEqual(rows[0][2], 1.6)  # 0.4 MWh model baseline in MW.
        self.assertAlmostEqual(rows[0][3], 0.4)  # 75% shortfall still corrects.
        self.assertTrue(rows[0][4])
        self.assertEqual(config.baseline_scale, 1.0)
        self.assertIn("Natural_Energy_Prod", str(config.dam_results_path))

    def test_missing_samples_preserve_baseline_instead_of_fabricating_zero(self):
        config = NATURAL_ENERGY_PROD_INTRADAY_CONFIG
        plant = next(p for p in desk_forecast.PLANTS if p.config.asset_key == config.asset_key)
        origin = pd.Timestamp(NOW)
        base = pd.DataFrame({"delivery_end":pd.date_range(origin, periods=8, freq="15min"),
                             "prediction_mwh":0.4, "ghi":100,
                             "generated_at":origin-pd.Timedelta(hours=2)})
        rows, state = desk_forecast.plant_forecast(plant, base, origin, lambda *a, **k: [])
        self.assertEqual(state["status"], "baseline")
        self.assertTrue(all(not row[4] and row[3] is None for row in rows))
        self.assertIn("Natural Energy Prod", state["note"])


if __name__ == "__main__":
    unittest.main()
