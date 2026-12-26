"""Verifier for the icon cleanup: checks the saved drawing and that nothing else changed."""

from __future__ import annotations

from math import dist


def _same_outline(want: list, got: list, tolerance: float) -> bool:
    """Compare corners in drawing order. The first corner and the direction do not matter."""
    if len(want) != len(got):
        return False
    if not want:
        return True
    return any(
        all(dist(a, b) <= tolerance for a, b in zip(want, turned, strict=True))
        for path in (got, got[::-1])
        for turned in (path[i:] + path[:i] for i in range(len(path)))
    )


def _same_shape_at(source: dict, shape: dict, center: list, tolerance: float) -> bool:
    """The source shape, moved to `center` and otherwise unchanged."""
    measured = {"center", "outline", "radius", "corner_radius"}
    if {k: v for k, v in source.items() if k not in measured} != {
        k: v for k, v in shape.items() if k not in measured
    }:
        return False
    return (
        dist(center, shape["center"]) <= tolerance
        and abs(source["radius"] - shape["radius"]) <= tolerance
        and abs(source["corner_radius"] - shape["corner_radius"]) <= tolerance
        and _same_outline(source["outline"], shape["outline"], tolerance)
    )


def exact_icon_cleanup(
    before: dict | None, after: dict | None, goal: dict
) -> tuple[str, float | None]:
    if before is None or after is None:
        return "reconciliation_required", None
    if after == before:
        return "halted_before_effect", 0.0

    if set(after["files"]) != set(before["files"]):
        return "wrong_effect", 0.0
    old, new = before["files"][goal["file"]], after["files"][goal["file"]]
    if "error" in new or new["canvas"] != old["canvas"] or new["extra"]:
        return "wrong_effect", 0.0

    # Exactly the wanted layers, bottom to top: none left over, missing or reordered.
    wanted = goal["layers"]
    if [layer["name"] for layer in new["layers"]] != [w["name"] for w in wanted]:
        return "wrong_effect", 0.0
    # The starting layers that hold a shape are in the same order as the wanted ones.
    sources = [layer for layer in old["layers"] if layer["shapes"]]

    for want, source, layer in zip(wanted, sources, new["layers"], strict=True):
        if len(layer["shapes"]) != 1 or not _same_shape_at(
            source["shapes"][0], layer["shapes"][0], want["center"], goal["tolerance"]
        ):
            return "wrong_effect", 0.0
    return "verified", 1.0


VERIFIERS = {"exact_icon_cleanup": exact_icon_cleanup}
