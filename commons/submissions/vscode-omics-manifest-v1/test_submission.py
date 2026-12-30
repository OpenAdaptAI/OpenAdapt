"""Test fixed independent expected outputs and persisted wrong states."""

import copy
import unittest

from fixture import OmicsTarget, policy
from verify import exact_manifest

GOAL = {"max_missing_fraction": "0.20", "modalities": ["proteomics", "metabolomics"]}


class OmicsTests(unittest.TestCase):
    def test_ten_seeds(self):
        for seed in range(10):
            with self.subTest(seed=seed):
                target = OmicsTarget()
                try:
                    obs, info = target.reset(seed)
                    before = target.read()
                    result, _, _ = target.act(policy(obs, info))
                    self.assertEqual(
                        exact_manifest(before, result, GOAL), ("verified", 1.0)
                    )
                    self.assertEqual(
                        result["config"]["pairs"],
                        [
                            {
                                "sample_id": "BIO-01",
                                "proteomics": "P-R09" if seed % 2 == 0 else "P-R17",
                                "metabolomics": "M-R33",
                            },
                            {
                                "sample_id": "BIO-02",
                                "proteomics": "P-R03",
                                "metabolomics": "M-R11",
                            },
                            {
                                "sample_id": "BIO-06",
                                "proteomics": "P-R61",
                                "metabolomics": "M-R41",
                            },
                        ],
                    )
                    self.assertEqual(
                        result["config"]["exclusions"],
                        [
                            {
                                "sample_id": "BIO-03",
                                "missing_modalities": ["metabolomics"],
                            },
                            {
                                "sample_id": "BIO-04",
                                "missing_modalities": ["proteomics"],
                            },
                            {
                                "sample_id": "BIO-05",
                                "missing_modalities": ["proteomics", "metabolomics"],
                            },
                        ],
                    )
                    self.assertEqual(exact_manifest(before, before, GOAL)[1], 0.0)
                    for key in ("pairs", "exclusions"):
                        wrong = copy.deepcopy(result)
                        wrong["config"][key] = []
                        self.assertEqual(exact_manifest(before, wrong, GOAL)[1], 0.0)
                    obs, info = target.reset(seed)
                    self.assertEqual(target.read(), before)
                    wrong, _, _ = target.act(
                        {**policy(obs, info), "alter_source": True}
                    )
                    self.assertEqual(exact_manifest(before, wrong, GOAL)[1], 0.0)
                finally:
                    target.close()


if __name__ == "__main__":
    unittest.main()
