import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np
import pandas as pd

import ml
from portfolio_export import ASSET_FILES, aggregate_hourly_portfolio, build_quarter_hourly_portfolio


class RosioriForecastTests(unittest.TestCase):
    def test_reduction_is_once_and_preserves_outage_limits_and_exports(self):
        weather = pd.DataFrame({
            "period_end": pd.date_range("2026-12-09 10:00", periods=4, freq="15min", tz="UTC"),
            "air_temp": 10, "cloud_opacity": 20, "ghi": 200,
            "dewpoint_temp": 5, "relative_humidity": 70,
        })
        model = Mock()
        model.predict.return_value = np.array([0.8, 0.4, 0.0, -0.01])
        original_cwd = Path.cwd()
        with tempfile.TemporaryDirectory() as temp_dir:
            try:
                os.chdir(temp_dir)
                Path("Rosiori/Solcast").mkdir(parents=True)
                weather.to_csv("Rosiori/Solcast/Rosiori_15min.csv", index=False)
                output = Path("Rosiori/Results_Production_Rosiori_xgb_15min.xlsx")
                with patch("ml.joblib.load", return_value=model):
                    with patch.object(ml, "ROSIORI_AVAILABILITY_FACTOR", 1.0):
                        ml.predicting_exporting_Rosiori_15min(12, 13, 20)
                        baseline = pd.read_excel(output)
                    for _ in range(2):
                        ml.predicting_exporting_Rosiori_15min(12, 13, 20)
                        reduced = pd.read_excel(output)
                        np.testing.assert_allclose(reduced.Prediction, [0.32, 0.16, 0, 0])
                        np.testing.assert_allclose(reduced.Prediction, baseline.Prediction * 0.5)
                        pd.testing.assert_frame_equal(
                            reduced.drop(columns="Prediction"), baseline.drop(columns="Prediction")
                        )

                for suffix, directory, filename, _ in ASSET_FILES:
                    if suffix == "Rosiori":
                        continue
                    path = Path(directory) / f"Results_Production_{filename}_xgb_15min.xlsx"
                    path.parent.mkdir(parents=True, exist_ok=True)
                    baseline.to_excel(path, index=False)
                quarters = build_quarter_hourly_portfolio({})
                np.testing.assert_allclose(quarters.Prediction_Rosiori, reduced.Prediction)
                np.testing.assert_allclose(quarters.Prediction_Elnet, baseline.Prediction)
                hourly = aggregate_hourly_portfolio(quarters)
                self.assertAlmostEqual(hourly.Prediction_Rosiori.sum(), 0.48)
            finally:
                os.chdir(original_cwd)


if __name__ == "__main__":
    unittest.main()
