"""Positive and negative controls over all deterministic certificate cases."""

import copy
import unittest

from fixture import CalibrationTarget, policy
from verify import calibration_receipt

GOAL = {
    "asset_ids": ["CAL-04", "CAL-07"],
    "review_date": "2026-12-15",
    "interval_days": 180,
}


class CalibrationTests(unittest.TestCase):
    def test_seeds_and_mutations(self):
        expected_voltage = ["RELEASED", "RELEASED", "HOLD", "HOLD", "HOLD"]
        expected_displacement = ["RELEASED", "RELEASED", "HOLD", "HOLD", "RELEASED"]
        for seed in range(10):
            with self.subTest(seed=seed):
                target = CalibrationTarget()
                try:
                    obs, info = target.reset(seed)
                    before = target.read()
                    after, _, _ = target.act(policy(obs, info))
                    self.assertEqual(
                        calibration_receipt(before, after, GOAL), ("verified", 1.0)
                    )
                    self.assertEqual(
                        after["rows"][1]["status"], expected_voltage[seed % 5]
                    )
                    self.assertEqual(
                        after["rows"][2]["status"], expected_displacement[seed % 5]
                    )
                    self.assertEqual(calibration_receipt(before, before, GOAL)[1], 0.0)
                    for index in (1, 2):
                        for field, value in (
                            ("certificate_id", "WRONG"),
                            ("status", "PENDING"),
                            ("due_date", "2099-01-01"),
                            ("tolerance", "999"),
                        ):
                            wrong = copy.deepcopy(after)
                            wrong["rows"][index][field] = value
                            self.assertEqual(
                                calibration_receipt(before, wrong, GOAL)[1], 0.0
                            )
                    target.reset(seed)
                    self.assertEqual(target.read(), before)
                finally:
                    target.close()


if __name__ == "__main__":
    unittest.main()
