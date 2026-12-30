import inspect
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import joblib
import numpy as np
import pandas as pd
import requests

from forecast_time import delivery_intervals, delivery_times
from ml import fetching_Natural_Energy_Prod_data_15min as fetch
from ml import predicting_exporting_Natural_Energy_Prod_15min as predict
from portfolio_export import ASSET_FILES, CORRECTIONS


def weather(times=None):
    return pd.DataFrame({
        'period_end': times or ['2026-01-15T10:00:00Z', '2026-01-15T10:15:00Z'],
        'air_temp': [20., 19.], 'cloud_opacity': [30., 40.], 'ghi': [100., 0.],
    })


class NaturalEnergyProdForecastTests(unittest.TestCase):
    def run_prediction(self, data, model, limitation=0):
        with tempfile.TemporaryDirectory() as tmp:
            source, target = Path(tmp)/'weather.csv', Path(tmp)/'output'/'forecast.xlsx'
            data.to_csv(source, index=False)
            with patch('ml.joblib.load', return_value=model) as load:
                result = predict(1, 24, limitation, weather_path=source, output_path=target)
            self.assertEqual(load.call_args.args[0], inspect.signature(predict).parameters['model_path'].default)
            saved = pd.read_excel(target)
            np.testing.assert_allclose(saved.Prediction, result.Prediction)
            self.assertEqual(saved.Data_UTC.tolist(), result.Data_UTC.tolist())
            return result

    def test_registered_as_own_model_without_live_correction(self):
        self.assertIn(('Natural_Energy_Prod', 'Natural_Energy_Prod', 'Natural_Energy_Prod', 'Mihai_Bravu'), ASSET_FILES)
        self.assertIn('natural_energy_prod', CORRECTIONS)
        self.assertTrue(inspect.signature(predict).parameters['model_path'].default.endswith(
            'rs_xgb_nat_energy_prod_prod_15min_1126.pkl'))

    def test_real_model_predicts_supplied_weather_without_overwriting_files(self):
        defaults = inspect.signature(predict).parameters
        model = joblib.load(defaults['model_path'].default)
        self.assertEqual(model.n_features_in_, 6)
        source = Path(defaults['weather_path'].default)
        original = Path(defaults['output_path'].default)
        before = (source.read_bytes(), original.read_bytes())
        with tempfile.TemporaryDirectory() as tmp:
            result = predict(1, 24, 0, output_path=Path(tmp)/'forecast.xlsx')
        self.assertEqual(len(result), len(pd.read_csv(source)))
        self.assertGreater(result.Prediction.max(), 0)
        self.assertTrue(np.isfinite(result.Prediction).all())
        self.assertTrue(result.Prediction.ge(0).all())
        dark = pd.read_csv(source).ghi.le(0)
        self.assertTrue(result.loc[dark, 'Prediction'].eq(0).all())
        self.assertFalse(result.Data_UTC.duplicated().any())
        self.assertEqual(before, (source.read_bytes(), original.read_bytes()))

    def test_expected_feature_order_and_winter_delivery_labels(self):
        model = Mock(n_features_in_=6, predict=Mock(return_value=np.array([.125, .2])))
        result = self.run_prediction(weather(), model)
        np.testing.assert_array_equal(model.predict.call_args.args[0], [
            [49., 20., 30., 100., 1., 0.], [50., 19., 40., 0., 1., 1.],
        ])
        self.assertEqual(result.Data.iloc[0], pd.Timestamp('2026-01-15 12:00'))
        self.assertEqual(result.Interval.tolist(), [48, 49])
        self.assertEqual(result.Prediction.tolist(), [.125, 0])

    def test_summer_and_repeated_dst_hour(self):
        for times, clock, intervals in (
            (['2026-07-15T10:00Z', '2026-07-15T10:15Z'], [53, 54], [52, 53]),
            (['2026-10-25T00:00Z', '2026-10-25T01:00Z'], [13, 13], [12, 16]),
        ):
            with self.subTest(times=times):
                model = Mock(n_features_in_=6, predict=Mock(return_value=np.array([.1, .1])))
                result = self.run_prediction(weather(times), model)
                self.assertEqual(model.predict.call_args.args[0][:, 0].tolist(), clock)
                self.assertEqual(result.Interval.tolist(), intervals)
                self.assertFalse(result.Lookup.duplicated().any())
                self.assertEqual(result.Interval.tolist(), delivery_intervals(delivery_times(result)).tolist())

    def test_darkness_nonnegative_and_requested_limitation(self):
        for values, ghi, limitation, expected in (
            ([-.1, .2], [100., 0.], 0, [0., 0.]),
            ([.2, .4], [100., 100.], 25, [.15, .3]),
        ):
            model = Mock(n_features_in_=6, predict=Mock(return_value=np.array(values)))
            result = self.run_prediction(weather().assign(ghi=ghi), model, limitation)
            self.assertEqual(result.Prediction.tolist(), expected)

    def test_invalid_inputs_and_model_outputs_fail(self):
        cases = (
            (weather(), Mock(n_features_in_=5), 0),
            (weather(), Mock(n_features_in_=6, predict=Mock(return_value=[np.nan, .1])), 0),
            (weather(), Mock(n_features_in_=6, predict=Mock(return_value=[.1])), 0),
            (weather().assign(ghi=np.inf), Mock(), 0),
            (weather().drop(columns='ghi'), Mock(), 0),
            (weather(['2026-01-15T10:00Z'] * 2), Mock(), 0),
            (weather(['2026-01-15T10:01Z', '2026-01-15T10:15Z']), Mock(), 0),
            (weather(), Mock(), 101),
        )
        for data, model, limitation in cases:
            with self.subTest(limitation=limitation, columns=list(data)), self.assertRaises(ValueError):
                self.run_prediction(data, model, limitation)

    def test_fetch_defaults_to_confirmed_coordinates(self):
        response = Mock(status_code=200, content=weather().to_csv(index=False).encode())
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True), patch(
            'ml.requests.get', return_value=response
        ) as get:
            output = Path(tmp)/'Solcast'/'Mihai_Bravu_15min.csv'
            fetch(output)
            params = get.call_args.kwargs['params']
            self.assertEqual((params['latitude'], params['longitude']), (44.138603, 26.056784))
            self.assertEqual(params['time_zone'], 0)
            self.assertEqual(params['period'], 'PT15M')
            self.assertEqual(get.call_args.kwargs['timeout'], 60)
            self.assertEqual(output.read_bytes(), response.content)

    def test_environment_coordinates_and_explicit_override(self):
        response = Mock(status_code=200, content=weather().to_csv(index=False).encode())
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            'NATURAL_ENERGY_PROD_LATITUDE': '45', 'NATURAL_ENERGY_PROD_LONGITUDE': '27',
        }), patch('ml.requests.get', return_value=response) as get:
            fetch(Path(tmp)/'weather.csv')
            self.assertEqual(get.call_args.kwargs['params']['latitude'], 45)
            fetch(Path(tmp)/'weather.csv', latitude=44., longitude=26.)
            self.assertEqual(get.call_args.kwargs['params']['latitude'], 44)

    def test_invalid_coordinates_do_not_request_weather(self):
        with patch('ml.requests.get') as get:
            for value in ('invalid', np.nan, 100):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    fetch(latitude=value, longitude=26.)
            get.assert_not_called()

    def test_failed_weather_does_not_replace_file_or_expose_api_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)/'weather.csv'
            output.write_bytes(b'original')
            for response in (
                Mock(status_code=401),
                Mock(status_code=200, content=b'period_end,ghi\n'),
                Mock(status_code=200, content=weather().assign(ghi=np.inf).to_csv(index=False).encode()),
            ):
                with patch('ml.requests.get', return_value=response), self.assertRaises((ValueError, RuntimeError)):
                    fetch(output)
                self.assertEqual(output.read_bytes(), b'original')
            with patch('ml.requests.get', side_effect=requests.Timeout('api_key=test-secret')):
                with self.assertRaises(RuntimeError) as error:
                    fetch(output)
                self.assertNotIn('test-secret', str(error.exception))
            self.assertEqual(output.read_bytes(), b'original')


if __name__ == '__main__':
    unittest.main()
