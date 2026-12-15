import os
import tempfile
import unittest
from dataclasses import replace
from functools import partial
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

import portfolio_intraday as portfolio
import elnet_intraday
import horeco_intraday
import hng_intraday
import incuba_intraday
from portfolio_export import capture_references
from power_reading.service import PowerReading


ORIGIN = pd.Timestamp('2026-09-28 12:30', tz='Europe/Bucharest')
TARGETS = pd.date_range(ORIGIN + pd.Timedelta(minutes=15), ORIGIN.normalize() + pd.DateOffset(days=1), freq='15min')
WEATHER = pd.DataFrame({'period_end': TARGETS.tz_convert('UTC'), 'ghi': 100})


def baseline(value):
    times = TARGETS.insert(0, ORIGIN)
    return pd.DataFrame({'Data': times.tz_localize(None),
                         'Interval': times.hour * 4 + times.minute // 15 + 1,
                         'Prediction': value})


class LiveAssetCorrectionTests(unittest.TestCase):
    def test_delayed_run_compares_meter_to_completed_quarter_only(self):
        frame = baseline(0.1)
        frame.loc[0, 'Prediction'] = 0.05
        frame.loc[1, 'Prediction'] = 0.19  # Already underway, ineligible for correction.
        now = ORIGIN + pd.Timedelta(minutes=3)
        cases = [(partial(portfolio.predict_portfolio_intraday, config), config.baseline_scale,
                  portfolio.PortfolioIntradayInputError)
                 for config in vars(portfolio).values() if isinstance(config, portfolio.PortfolioIntradayConfig)]
        cases.append((incuba_intraday.predict_incuba_intraday, incuba_intraday.ADREM_TO_INCUBA_SCALE,
                      incuba_intraday.IncubaIntradayInputError))
        for predict, scale, error in cases:
            with self.subTest(predict=predict):
                result = predict(frame, WEATHER, ORIGIN, 0.08, target_start=now)
                first = result.iloc[0]
                self.assertEqual(first.Data, pd.Timestamp('2026-09-28 13:00'))
                self.assertEqual(first.Reference_DAM_Prediction, round(0.05 * scale, 3))
                expected = 0.1 * scale + (0.08 - 0.05 * scale) * 2 ** (-15 / 120)
                self.assertAlmostEqual(first.Prediction_ID, round(expected, 3))
                with self.assertRaisesRegex(error, 'completed quarter'):
                    predict(frame.iloc[1:], WEATHER, ORIGIN, 0.08, target_start=now)

    def test_refresh_preserves_only_matching_pre_delivery_forecasts(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(portfolio, 'APP_ROOT', Path(temp)):
            config = replace(portfolio.ASTRO_INTRADAY_CONFIG,
                             dam_results_path=Path(temp) / 'Astro/Results_Production_Astro_xgb_15min.xlsx',
                             weather_path=Path(temp) / 'weather.csv',
                             intraday_results_path=Path(temp) / 'intraday.xlsx')
            path = config.dam_results_path
            path.parent.mkdir()
            baseline(0.05).to_excel(path, index=False)
            written = (ORIGIN - pd.Timedelta(hours=1)).timestamp()
            os.utime(path, (written, written))
            saved = capture_references(now=ORIGIN)
            baseline(0.1).iloc[1:].to_excel(path, index=False)
            WEATHER.to_csv(config.weather_path, index=False)
            readings = [PowerReading('astro', stamp.isoformat(), 0.32, None, None, 'test')
                        for stamp in pd.date_range(ORIGIN - pd.Timedelta(minutes=15), ORIGIN, freq='5min')]
            result = portfolio.run_portfolio_intraday_forecast(
                config, now=ORIGIN, readings_getter=lambda *args, **kwargs: readings, saved_references=saved,
            )
            self.assertEqual(result.Reference_DAM_Prediction.iloc[0], 0.05)
            self.assertEqual(result.Prediction_ID.iloc[0], 0.13)
            baseline(0.2).to_excel(path, index=False)
            os.utime(path, (ORIGIN.timestamp(), ORIGIN.timestamp()))
            self.assertNotIn((path, ORIGIN.value), capture_references(now=ORIGIN))
            path.write_bytes(b'broken workbook')
            self.assertEqual(capture_references(saved, now=ORIGIN), saved)
            self.assertEqual(capture_references(saved, now=ORIGIN + pd.Timedelta(hours=1)), {})

    def test_all_correction_runners_use_generated_forecasts_without_loading_models(self):
        special_runners = {
            'elnet': elnet_intraday.run_elnet_intraday_forecast,
            'horeco': horeco_intraday.run_horeco_intraday_forecast,
            'hng': hng_intraday.run_hng_intraday_forecast,
        }
        configs = [value for value in vars(portfolio).values()
                   if isinstance(value, portfolio.PortfolioIntradayConfig)]
        runners = [
            (config.asset_key,
             special_runners.get(config.asset_key, partial(portfolio.run_portfolio_intraday_forecast, config)),
             config.dam_results_path, config.baseline_scale)
            for config in configs
        ]
        runners.append(('incuba', incuba_intraday.run_incuba_intraday_forecast,
                        incuba_intraday.ADREM_DAM_RESULTS_PATH, incuba_intraday.ADREM_TO_INCUBA_SCALE))
        self.assertEqual(len(runners), 15)
        for asset, runner, forecast_path, scale in runners:
            readings = [PowerReading(asset, stamp.isoformat(), 0.32, None, None, 'test')
                        for stamp in pd.date_range(ORIGIN - pd.Timedelta(minutes=15), ORIGIN, freq='5min')]
            with (
                self.subTest(asset=asset),
                patch('joblib.load', side_effect=AssertionError('Corrections must not reload models')) as load_model,
                patch('pathlib.Path.is_file', return_value=True),
                patch('pathlib.Path.mkdir'),
                patch('pandas.read_excel', return_value=baseline(0.1)) as read_forecast,
                patch('pandas.read_csv', return_value=WEATHER),
                patch.object(pd.DataFrame, 'to_excel'),
            ):
                result = runner(now=ORIGIN, readings_getter=lambda *args, **kwargs: readings)
                read_forecast.assert_called_once_with(forecast_path)
                load_model.assert_not_called()
                np.testing.assert_allclose(result.Prediction_DAM, round(0.1 * scale, 3))
                self.assertEqual(result.Prediction_ID.iloc[0], 0.08)

    def test_every_portfolio_asset_corrects_severe_shortfalls_and_other_measurements(self):
        configs = [value for value in vars(portfolio).values() if isinstance(value, portfolio.PortfolioIntradayConfig)]
        self.assertEqual(len(configs), 14)  # Incuba has its dedicated derived-baseline runner.
        for config in configs:
            for actual in (0, 0.01, 0.024999, 0.025, 0.03, 0.08):
                with self.subTest(asset=config.asset_key, actual=actual):
                    result = portfolio.predict_portfolio_intraday(config, baseline(0.05 / config.baseline_scale), WEATHER, ORIGIN, actual)
                    self.assertEqual(result.Prediction_ID.iloc[0], np.round(actual, 3))
                    self.assertEqual(result.Correction_weight.iloc[0], 1)
                    self.assertEqual(result.Correction_weight.iloc[8], 0.5)
                    self.assertTrue(np.isfinite(result.Prediction_ID).all())
                    self.assertTrue(result.Prediction_ID.ge(0).all())

    def test_start_fotovoltaice_severe_shortfall_corrects_own_baseline(self):
        config = portfolio.START_FOTOVOLTAICE_INTRADAY_CONFIG
        result = portfolio.predict_portfolio_intraday(config, baseline(0.216), WEATHER, ORIGIN, 0.015782475754)
        self.assertEqual(result.Prediction_ID.iloc[0], 0.016)
        self.assertEqual(result.Prediction_ID.iloc[8], 0.116)
        self.assertTrue(result.Correction.lt(0).all())

    def test_injection_cap_and_zero_radiation_survive_correction(self):
        config = portfolio.ANASUN_INTRADAY_CONFIG
        weather = WEATHER.copy()
        weather.loc[2:, 'ghi'] = 0
        result = portfolio.predict_portfolio_intraday(config, baseline(1.0), weather, ORIGIN, 3.0)
        self.assertEqual(result.Prediction_ID.iloc[0], 7.5 / 4)
        self.assertTrue(result.Prediction_ID.iloc[2:].eq(0).all())
        np.testing.assert_allclose(result.Correction, result.Prediction_ID - result.Prediction_DAM, atol=0.001)

    def test_default_special_runners_use_saved_forecast_and_never_load_an_old_model(self):
        for module, loader in ((elnet_intraday, 'load_elnet_intraday_bundle'),
                               (horeco_intraday, 'load_horeco_baseline_model'),
                               (hng_intraday, 'load_hng_intraday_bundle')):
            asset = module.__name__.removesuffix('_intraday')
            with self.subTest(asset=asset), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                dam = root / 'dam.xlsx'
                weather = root / 'weather.csv'
                output = root / 'corrected.xlsx'
                baseline(0.1).to_excel(dam, index=False)
                WEATHER.to_csv(weather, index=False)
                readings = [PowerReading(asset, timestamp.isoformat(), 0.32, None, None, 'test')
                            for timestamp in pd.date_range(ORIGIN - pd.Timedelta(minutes=15), ORIGIN, freq='5min')]
                with patch.object(module, loader, side_effect=AssertionError('Model reload must not occur')):
                    result = getattr(module, f'run_{asset}_intraday_forecast')(
                        now=ORIGIN, readings_getter=lambda *a, **kw: readings,
                        weather_path=weather, result_path=output, dam_forecast_path=dam)
                self.assertEqual(result.Prediction_DAM.iloc[0], 0.1)
                self.assertEqual(result.Prediction_ID.iloc[0], 0.08)
                np.testing.assert_allclose(pd.read_excel(output).Prediction_ID, result.Prediction_ID)


if __name__ == '__main__':
    unittest.main()
