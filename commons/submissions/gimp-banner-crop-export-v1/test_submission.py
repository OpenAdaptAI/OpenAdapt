"""Regression tests for the banner crop reader, verifier and action limits."""

from __future__ import annotations

import zlib
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml
from fixture import (
    CROP,
    EXPORT,
    PNG_SIGNATURE,
    SOURCE,
    GimpBannerTarget,
    _chunk,
    _split_png,
    edit_without_gimp,
)
from verify import exact_banner_crop

SPEC = yaml.safe_load(Path(__file__).with_name("env.yaml").read_text(encoding="utf-8"))


def join(chunks: list[tuple[bytes, bytes]]) -> bytes:
    return PNG_SIGNATURE + b"".join(_chunk(kind, body) for kind, body in chunks)


def recompress(data: bytes) -> bytes:
    chunks = dict(_split_png(data))
    chunks[b"IDAT"] = zlib.compress(zlib.decompress(chunks[b"IDAT"]), 1)
    return join(list(chunks.items()))


def make_color_transparent(data: bytes) -> bytes:
    header, *rest = _split_png(data)
    return join([header, (b"tRNS", bytes(6)), *rest])


def add_chunks(
    *added: tuple[bytes, bytes], before: bytes = b"IDAT"
) -> Callable[[bytes], bytes]:
    def change(data: bytes) -> bytes:
        chunks = _split_png(data)
        at = [kind for kind, _ in chunks].index(before)
        return join([*chunks[:at], *added, *chunks[at:]])

    return change


def fill_end(data: bytes) -> bytes:
    return join([*_split_png(data)[:-1], (b"IEND", b"extra")])


def break_checksum(kind: bytes) -> Callable[[bytes], bytes]:
    def change(data: bytes) -> bytes:
        body = dict(_split_png(data))[kind]
        good = _chunk(kind, body)
        return data.replace(good, good[:-1] + bytes([good[-1] ^ 1]))

    return change


def remove_end(data: bytes) -> bytes:
    return data.removesuffix(_chunk(b"IEND", b""))


def score_export(change: Callable[[bytes], bytes]) -> tuple[str, float | None]:
    """Export the correct crop, change the file, and return the verifier's result."""
    target = GimpBannerTarget()
    try:
        target.reset(0)
        before = target.read()
        export = target.root / EXPORT
        edit_without_gimp(target.root / SOURCE, export, CROP)
        original = export.read_bytes()
        export.write_bytes(change(original))
        assert export.read_bytes() != original
        after = target.read()
        return exact_banner_crop(before, after, SPEC["goal"])
    finally:
        target.close()


@pytest.mark.parametrize(
    "change",
    [
        recompress,
        add_chunks((b"PLTE", bytes(3))),
        add_chunks((b"PLTE", bytes(768))),
        add_chunks((b"tEXt", b"Comment\0crop")),
    ],
    ids=["recompressed", "smallest-palette", "largest-palette", "comment"],
)
def test_valid_export_of_the_same_pixels_passes(
    change: Callable[[bytes], bytes],
) -> None:
    assert score_export(change) == ("verified", 1.0)


@pytest.mark.parametrize(
    "change",
    [
        make_color_transparent,
        break_checksum(b"IHDR"),
        break_checksum(b"IDAT"),
        remove_end,
        fill_end,
        add_chunks((b"PLTE", bytes(3)), (b"PLTE", bytes(3))),
        add_chunks((b"PLTE", bytes(3)), before=b"IEND"),
        add_chunks((b"PLTE", b"")),
        add_chunks((b"PLTE", bytes(4))),
        add_chunks((b"PLTE", bytes(771))),
        add_chunks((b"VpAG", bytes(9))),
        add_chunks((b"te1t", b"")),
    ],
    ids=[
        "transparent",
        "bad-ihdr-checksum",
        "bad-idat-checksum",
        "missing-iend",
        "nonempty-iend",
        "two-palettes",
        "palette-after-pixels",
        "empty-palette",
        "uneven-palette",
        "oversized-palette",
        "unknown-critical-chunk",
        "invalid-chunk-type",
    ],
)
def test_transparent_or_damaged_export_earns_nothing(
    change: Callable[[bytes], bytes],
) -> None:
    assert score_export(change) == ("reconciliation_required", None)


@pytest.mark.parametrize(
    "change",
    [
        {"output": "../escape.png"},
        {"output": "output/other.png"},
        {"mode": "rotate"},
        {"width": "320"},
        {"width": 0},
        {"x": -1},
        {"x": 321},
    ],
)
def test_action_outside_the_task_changes_nothing(change: dict) -> None:
    target = GimpBannerTarget()
    try:
        target.reset(0)
        before = target.read()
        after, _, info = target.act({**CROP, **change})
        assert info["backend"] == "rejected"
        assert after == before
    finally:
        target.close()


def test_linked_output_folder_is_rejected(tmp_path: Path) -> None:
    target = GimpBannerTarget()
    try:
        target.reset(0)
        folder = target.root / "output"
        folder.rmdir()
        try:
            folder.symlink_to(tmp_path, target_is_directory=True)
        except OSError:
            pytest.skip("this computer does not allow symbolic links")
        _, _, info = target.act(CROP)
        assert info["backend"] == "rejected"
        assert not list(tmp_path.iterdir())
    finally:
        target.close()
