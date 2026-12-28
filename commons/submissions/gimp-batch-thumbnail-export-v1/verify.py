"""Verifier for the thumbnail export: checks the exports and that nothing else changed."""

from __future__ import annotations


def _same_picture(source: dict, export: dict, tolerance: int) -> bool:
    """Compare average colours cell by cell, so any normal resize filter is accepted."""
    want, got = source.get("colors"), export.get("colors")
    if not want or not got or len(want) != len(got):
        return False
    return all(
        len(a) == len(b)
        and all(abs(x - y) <= tolerance for x, y in zip(a, b, strict=True))
        for a, b in zip(want, got, strict=True)
    )


def exact_thumbnail_export(
    before: dict | None, after: dict | None, goal: dict
) -> tuple[str, float | None]:
    if before is None or after is None:
        return "reconciliation_required", None
    if after == before:
        return "halted_before_effect", 0.0

    old, new = before["files"], after["files"]
    exports = {f"{goal['export_dir']}/{name}": name for name in old}

    # Exactly the originals plus one export each: nothing missing, renamed or extra.
    if set(new) != set(old) | set(exports):
        return "wrong_effect", 0.0
    # The originals must be the same files, byte for byte.
    if any(new[name] != facts for name, facts in old.items()):
        return "wrong_effect", 0.0

    for path, name in exports.items():
        source, export = old[name], new[path]
        if (export.get("width"), export.get("height")) != (
            goal["width"],
            goal["height"],
        ):
            return "wrong_effect", 0.0
        if export.get("channels") != source["channels"]:
            return "wrong_effect", 0.0
        if not _same_picture(source, export, goal["color_tolerance"]):
            return "wrong_effect", 0.0
    return "verified", 1.0


VERIFIERS = {"exact_thumbnail_export": exact_thumbnail_export}
