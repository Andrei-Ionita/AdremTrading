import unittest

import pandas as pd

from mapping import source_key
from replay import BANDS, aggregate, center, desk_function, effects, shift
from validate import delivery_key


class TimingTests(unittest.TestCase):
    def test_delivery_end_key(self):
        self.assertEqual(source_key("2026-12-01", 45), ("2026-12-01", 50))
        self.assertEqual(source_key("2026-12-01", 92), ("2026-12-02", 1))
        self.assertEqual(source_key("2026-12-31", 96), ("2027-01-01", 5))
        self.assertEqual(delivery_key(pd.Timestamp("2026-12-01T10:15Z").timestamp()),
                         ("2026-12-01", 45))

    def test_dst_contiguous(self):
        for date, n in [("2026-03-29", 92), ("2026-10-25", 100)]:
            keys = [source_key(date, i) for i in range(1, n+1)]
            self.assertEqual(len(set(keys)), n)
            self.assertEqual(keys[-1][1], 5)
            with self.assertRaises(ValueError):
                source_key(date, n+1)

    def test_no_shift_across_days_or_sites(self):
        df = pd.DataFrame(dict(site=["a","a","a","b"], delivery_date=[1,1,2,2],
                               forecast=[2,4,8,1]))
        early = shift(df, 1)
        self.assertEqual(early.iloc[0], 4)
        self.assertTrue(early.iloc[1:].isna().all())

    def test_centroid_and_direction(self):
        df = pd.DataFrame(dict(delivery_date=[1,1], interval=[45,46], actual=[1.,0.],
                               forecast=[0.,1.], early=[1.,0.]))
        self.assertEqual(center(df)["lag"], 15.)
        self.assertEqual(effects(df, "forecast", "early")["change"], -1.)

    def test_gate_and_past_only(self):
        correct = desk_function()
        f = {i: 1. for i in range(1,97)}
        v = {20: .5, 21: .5, 22: .5}
        x, _ = correct(f, v, 22, 3.)
        y, _ = correct(f, {**v,23:10.,24:10.}, 22, 3.)
        self.assertEqual(x, y)
        self.assertEqual(BANDS[1][0], 6)
        self.assertAlmostEqual(x[28], 1.-.5*.85**5)
        z, meta = correct(f, {21:.1,22:.1}, 22, 3.)
        self.assertTrue(meta["collapsed"])
        self.assertAlmostEqual(z[33], .1)

    def test_sum_before_absolute_error(self):
        rows = pd.DataFrame(dict(delivery_date=[1,1], over=[22,22], interval=[28,28],
            h=[6,6], actual=[1.,2.], base=[2.,1.], corrected=[1.,1.], early=[1.,1.],
            moved=[1.,1.], now=[1.,1.], active=[True,False], collapse=[False,False],
            recent=[None,1.]))
        p = aggregate(rows).iloc[0]
        self.assertEqual(p.actual, p.base)
        self.assertEqual(p["read"], 1)
