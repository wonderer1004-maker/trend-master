import unittest

import pandas as pd

from portfolio_macro import available, core_scale, tactical_scale, weekly


class MacroFlowTests(unittest.TestCase):
    def test_observation_delay_uses_only_available_past(self):
        dates = pd.to_datetime(["2024-01-01", "2024-01-03", "2024-01-04"])
        values = pd.Series([1, 2, 3], index=dates)
        window = pd.to_datetime(["2024-01-04", "2024-01-05", "2024-01-06"])
        self.assertEqual(available(values, window, 2).tolist(), [1, 2, 3])
        with self.assertRaises(ValueError):
            available(values, pd.to_datetime(["2024-01-25"]), 2)

    def test_coincident_stress_and_weak_volume_reduce_core(self):
        stress = pd.Series([False, True, True, True])
        flow = pd.Series([0, 1, 2, 3])
        self.assertEqual(core_scale(stress, flow, "joint").tolist(), [1.0, 0.7, 0.85, 1.0])
        self.assertEqual(core_scale(stress, flow, "joint_tactical").tolist(), [1.0, 1.0, 1.0, 1.0])
        self.assertEqual(tactical_scale(stress, flow, "joint").tolist(), [0.5, 0.5, 0.5, 0.5])
        self.assertEqual(tactical_scale(stress, flow, "flow").tolist(), [0.5, 0.65, 0.85, 1.0])

    def test_holiday_week_uses_first_available_session(self):
        dates = pd.to_datetime(["2024-01-05", "2024-01-09", "2024-01-10", "2024-01-16"])
        self.assertEqual(weekly(pd.Series([1, 2, 3, 4], index=dates)).tolist(), [1, 2, 2, 4])


if __name__ == "__main__":
    unittest.main()
