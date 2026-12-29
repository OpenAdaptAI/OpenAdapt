"""Independent output and explicit-action regression checks."""

import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory

from fixture import WRONG_ACTIONS, FigureTarget, decode_png, encode_png, policy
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
    def setUp(self):
        self.target = FigureTarget()
        self.addCleanup(self.target.close)

    def reset(self, seed):
        obs, info = self.target.reset(seed)
        return self.target.read(), policy(obs, info)

    def test_persisted_and_alternative_exports(self):
        for seed in range(10):
            with self.subTest(seed=seed):
                before, action = self.reset(seed)
                after, complete, info = self.target.act(action)
                self.assertTrue(complete)
                self.assertNotIn("action_error", info)
                self.assertEqual(
                    figure_integrity(before, after, GOAL), ("verified", 1.0)
                )
                self.assertEqual(figure_integrity(before, before, GOAL)[1], 0.0)

                # Independent persistence check with an alternate opaque RGBA encoding.
                output_path = self.target.root / GOAL["export"]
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
                    figure_integrity(before, self.target.read(), GOAL),
                    ("verified", 1.0),
                )
                again, _ = self.reset(seed)
                self.assertEqual(again, before)

    def test_explicit_opaque_rgba_export(self):
        before, action = self.reset(5)
        action["exports"][0].update(channels=4, alpha=255)
        after, complete, info = self.target.act(action)
        self.assertTrue(complete)
        self.assertNotIn("action_error", info)
        self.assertEqual(figure_integrity(before, after, GOAL), ("verified", 1.0))

    def test_empty_action_is_not_a_solution(self):
        for seed in range(10):
            with self.subTest(seed=seed):
                before, _ = self.reset(seed)
                after, _, info = self.target.act({})
                self.assertIn("action_error", info)
                self.assertEqual(after, before)
                self.assertFalse((self.target.root / GOAL["export"]).exists())
                self.assertEqual(
                    figure_integrity(before, after, GOAL), ("halted_before_effect", 0.0)
                )

    def test_missing_or_malformed_action_leaves_no_effect(self):
        for key in ("canvas", "commands", "exports", "input_edits"):
            with self.subTest(key=key):
                before, action = self.reset(0)
                del action[key]
                after, _, info = self.target.act(action)
                self.assertIn("action_error", info)
                self.assertEqual(after, before)
        for commands in ([], None, [{"op": "unknown"}]):
            before, action = self.reset(1)
            action["commands"] = commands
            after, _, info = self.target.act(action)
            self.assertIn("action_error", info)
            self.assertEqual(after, before)

    def test_omitted_panel_and_wrong_explicit_scale_are_not_repaired(self):
        before, action = self.reset(0)
        del action["commands"][0]
        after, complete, info = self.target.act(action)
        self.assertTrue(complete)
        self.assertNotIn("action_error", info)
        self.assertTrue((self.target.root / GOAL["export"]).exists())
        self.assertEqual(figure_integrity(before, after, GOAL), ("wrong_effect", 0.0))
        for seed in range(10):
            with self.subTest(seed=seed):
                before, action = self.reset(seed)
                action["commands"][3]["width"] += 1
                after, complete, info = self.target.act(action)
                self.assertTrue(complete)
                self.assertNotIn("action_error", info)
                self.assertNotEqual(after, before)
                self.assertEqual(
                    figure_integrity(before, after, GOAL), ("wrong_effect", 0.0)
                )

    def test_all_fifteen_wrong_actions_persist_a_wrong_state(self):
        self.assertEqual(len(WRONG_ACTIONS), 15)
        for index, action in enumerate(WRONG_ACTIONS, 1):
            with self.subTest(control=index):
                before, _ = self.reset(0)
                after, complete, info = self.target.act(deepcopy(action))
                self.assertTrue(complete)
                self.assertNotIn("action_error", info)
                self.assertIsNotNone(after)
                self.assertNotEqual(after, before)
                self.assertTrue((self.target.root / GOAL["export"]).exists())
                self.assertEqual(
                    figure_integrity(before, after, GOAL), ("wrong_effect", 0.0)
                )

    def test_workspace_paths_and_geometry_are_bounded_before_writes(self):
        with TemporaryDirectory() as outside:
            marker = Path(outside) / "outside.png"
            marker.write_bytes(b"untouched")
            for kind in ("paste", "export", "input_edit", "out_of_bounds"):
                with self.subTest(kind=kind):
                    before, action = self.reset(0)
                    if kind == "paste":
                        action["commands"][0]["source"] = str(marker)
                    elif kind == "export":
                        action["exports"].append(
                            {**action["exports"][0], "path": "exports/../outside.png"}
                        )
                    elif kind == "input_edit":
                        action["input_edits"].append(
                            {"path": str(marker), "mode": "replace", "data_hex": "00"}
                        )
                    else:
                        action["commands"][-1]["x"] = action["canvas"]["width"]
                    after, _, info = self.target.act(action)
                    self.assertIn("action_error", info)
                    self.assertEqual(after, before)
                    self.assertEqual(marker.read_bytes(), b"untouched")
                    self.assertFalse((self.target.root / GOAL["export"]).exists())

    def test_symlink_is_never_read_or_rendered(self):
        with TemporaryDirectory() as outside:
            marker = Path(outside) / "external.png"
            marker.write_bytes(b"untouched")
            _, action = self.reset(0)
            (self.target.root / "link.png").symlink_to(marker)
            action["commands"][0]["source"] = "link.png"
            after, _, info = self.target.act(action)
            self.assertIn("action_error", info)
            self.assertIsNone(after)
            self.assertFalse((self.target.root / GOAL["export"]).exists())
            self.assertEqual(marker.read_bytes(), b"untouched")


if __name__ == "__main__":
    unittest.main()
