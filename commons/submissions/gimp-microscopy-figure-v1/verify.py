"""Check the decoded output by independent rectangular pixel comparisons."""

from __future__ import annotations

from decimal import Decimal


def figure_integrity(before, after, goal):
    if before is None or after is None:
        return "reconciliation_required", None
    if before == after:
        return "halted_before_effect", 0.0
    old, new = before["files"], after["files"]
    out_name = goal["export"]
    if set(new) != set(old) | {out_name}:
        return "wrong_effect", 0.0
    if any(new[name] != record for name, record in old.items()):
        return "wrong_effect", 0.0
    output = new[out_name]
    width, height = goal["width"], goal["height"]
    if (output.get("width"), output.get("height")) != (width, height):
        return "wrong_effect", 0.0
    rows = [bytes.fromhex(row) for row in output["rows"]]
    if len(rows) != height or any(len(row) != width * 3 for row in rows):
        return "wrong_effect", 0.0

    plan = old["figure_plan.json"]["data"]
    calibrations = old["acquisition_calibration.json"]["data"]
    occupied = [bytearray(width) for _ in range(height)]

    def check_region(x, y, box_width, expected_rows):
        if x < 0 or y < 0 or x + box_width > width or y + len(expected_rows) > height:
            return False
        for j, line in enumerate(expected_rows):
            if len(line) != box_width * 3:
                return False
            if rows[y + j][x * 3 : (x + box_width) * 3] != line:
                return False
            if any(occupied[y + j][x : x + box_width]):
                return False
            occupied[y + j][x : x + box_width] = b"\1" * box_width
        return True

    def check_source(name, x, y):
        asset = old[name]
        return check_region(
            x, y, asset["width"], [bytes.fromhex(row) for row in asset["rows"]]
        )

    for panel in plan["panels"]:
        x, y, source = panel["x"], panel["y"], panel["source"]
        if (old[source]["width"], old[source]["height"]) != (
            goal["panel_width"],
            goal["panel_height"],
        ):
            return "failed_platform", None
        if not check_source(source, x, y):
            return "wrong_effect", 0.0
        if not check_source(panel["label"], x, y - 16):
            return "wrong_effect", 0.0
        if not check_source(plan["caption"], x + 60, y + 90):
            return "wrong_effect", 0.0
        px = Decimal(goal["scale_um"]) / Decimal(
            calibrations[source]["micrometres_per_pixel"]
        )
        if px != px.to_integral_value() or px <= 0:
            return "failed_platform", None
        bar_width = int(px)
        if not check_region(x, y + 92, bar_width, [bytes(bar_width * 3)] * 4):
            return "wrong_effect", 0.0

    # All non-panel pixels, including gutters and unused annotation margins,
    # must remain plain white. No unrequested annotations are permitted.
    for y, line in enumerate(rows):
        for x in range(width):
            if not occupied[y][x] and line[x * 3 : x * 3 + 3] != b"\xff\xff\xff":
                return "wrong_effect", 0.0
    return "verified", 1.0


VERIFIERS = {"figure_integrity": figure_integrity}
