"""Independent output checks plus alternate opaque RGBA export."""

import unittest

from fixture import FigureTarget, decode_png, encode_png
from verify import figure_integrity

GOAL = {
    "width": 264,
    "height": 280,
    "panel_width": 112,
    "panel_height": 88,
    "scale_um": 20,
    "export": "exports/figure.png",
}


class FigureTests(unittest.TestCase):
    def test_persisted_and_alternative_exports(self):
        for seed in range(10):
            with self.subTest(seed=seed):
                target = FigureTarget()
                try:
                    target.reset(seed)
                    before = target.read()
                    after, _, _ = target.act({})
                    self.assertEqual(
                        figure_integrity(before, after, GOAL), ("verified", 1.0)
                    )
                    self.assertEqual(figure_integrity(before, before, GOAL)[1], 0.0)
                    output_path = target.root / GOAL["export"]
                    width, height, rows = decode_png(output_path.read_bytes())
                    rgba = []
                    for row in rows:
                        line = bytearray()
                        for i in range(0, len(row), 3):
                            line.extend(row[i : i + 3])
                            line.append(255)
                        rgba.append(bytes(line))
                    output_path.write_bytes(encode_png(width, height, rgba, channels=4))
                    self.assertEqual(
                        figure_integrity(before, target.read(), GOAL), ("verified", 1.0)
                    )
                    target.reset(seed)
                    self.assertEqual(target.read(), before)
                finally:
                    target.close()


if __name__ == "__main__":
    unittest.main()
