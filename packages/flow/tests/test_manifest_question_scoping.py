"""Open manifest questions block only the write kinds they concern (#1947)."""

from __future__ import annotations

from pathlib import Path

import pytest

from openadapt_flow.generate import verify_contract as gen


def _manifest_with_open_questions(
    questions: list[dict],
    questions_open: list[str],
) -> dict:
    return {
        "schema_version": gen.MANIFEST_SCHEMA,
        "questions": questions,
        "questions_open": questions_open,
        "kinds": {
            "create_order": {"mode": "create", "variants": []},
            "update_order": {"mode": "update", "variants": []},
            "create_voucher": {"mode": "create", "variants": []},
        },
    }


def test_open_question_for_one_kind_does_not_block_unrelated_kinds() -> None:
    manifest = _manifest_with_open_questions(
        questions=[
            {
                "number": 1,
                "key": "locations.create_order",
                "text": "Kind `create_order`: ambiguous",
                "proposal": None,
                "answered": False,
                "kinds": ["create_order"],
            }
        ],
        questions_open=["locations.create_order"],
    )
    assert gen.open_questions_for_kind(manifest, "create_order") == [
        "locations.create_order"
    ]
    assert gen.open_questions_for_kind(manifest, "update_order") == []
    assert gen.open_questions_for_kind(manifest, "create_voucher") == []


def test_legacy_manifest_location_question_still_scopes_by_kind_prefix() -> None:
    # Even without an explicit `kinds` list on the question entry, a
    # `locations.<declared_kind>` key scopes only to that kind.
    manifest = _manifest_with_open_questions(
        questions=[
            {
                "number": 1,
                "key": "locations.create_order",
                "text": "Kind `create_order`: ambiguous",
                "proposal": None,
                "answered": False,
            }
        ],
        questions_open=["locations.create_order"],
    )
    assert gen.open_questions_for_kind(manifest, "create_order") == [
        "locations.create_order"
    ]
    assert gen.open_questions_for_kind(manifest, "update_order") == []


def test_shared_or_ambiguous_open_question_blocks_every_kind() -> None:
    manifest = _manifest_with_open_questions(
        questions=[
            {
                "number": 1,
                "key": "bookkeeping",
                "text": "Shared bookkeeping?",
                "proposal": "accept",
                "answered": False,
            },
            {
                "number": 2,
                "key": "locations.unknown_shared",
                "text": "Ambiguous location",
                "proposal": None,
                "answered": False,
            },
        ],
        questions_open=["bookkeeping", "locations.unknown_shared"],
    )
    for kind in ("create_order", "update_order", "create_voucher"):
        assert gen.open_questions_for_kind(manifest, kind) == [
            "bookkeeping",
            "locations.unknown_shared",
        ]


def test_choose_refuses_dependent_kind_but_allows_unrelated_kind(
    tmp_path: Path,
) -> None:
    import yaml

    manifest = _manifest_with_open_questions(
        questions=[
            {
                "number": 1,
                "key": "locations.create_order",
                "text": "Kind `create_order`: ambiguous",
                "proposal": None,
                "answered": False,
                "kinds": ["create_order"],
            }
        ],
        questions_open=["locations.create_order"],
    )
    manifest_path = tmp_path / "manifest.yaml"
    manifest_path.write_text(yaml.safe_dump(manifest), encoding="utf-8")

    # Dependent kind is blocked by its open question.
    with pytest.raises(gen.GenerateError, match="locations.create_order"):
        gen.choose(manifest_path, "create_order", {})

    # Unrelated kind passes the open-question check (and only stops because
    # this minimal fixture has no variants).
    with pytest.raises(gen.GenerateError, match="no contract for kind 'update_order'"):
        gen.choose(manifest_path, "update_order", {})


# -- scoping fails closed (#2823) -------------------------------------------------------


def _scoped(kinds: list, key: str = "q.scoped") -> dict:
    return _manifest_with_open_questions(
        questions=[
            {
                "number": 1,
                "key": key,
                "text": "scoped",
                "proposal": None,
                "answered": False,
                "kinds": kinds,
            }
        ],
        questions_open=[key],
    )


ALL_KINDS = ("create_order", "update_order", "create_voucher")


@pytest.mark.parametrize(
    "kinds",
    [
        ["create_ordr"],  # misspelled
        ["delete_order"],  # not declared
        ["create_order", "creat_voucher"],  # one good, one misspelled
        ["create_order", 3],  # not a kind name
    ],
)
def test_a_scope_naming_an_undeclared_kind_blocks_every_kind(kinds: list) -> None:
    manifest = _scoped(kinds)
    for kind in ALL_KINDS:
        assert gen.open_questions_for_kind(manifest, kind) == ["q.scoped"], kind


def test_a_valid_scope_still_narrows() -> None:
    manifest = _scoped(["create_order", "update_order"])
    assert gen.open_questions_for_kind(manifest, "create_order") == ["q.scoped"]
    assert gen.open_questions_for_kind(manifest, "update_order") == ["q.scoped"]
    assert gen.open_questions_for_kind(manifest, "create_voucher") == []


def test_a_question_key_given_twice_blocks_every_kind() -> None:
    entry = {"text": "dup", "proposal": None, "answered": False}
    manifest = _manifest_with_open_questions(
        questions=[
            dict(
                entry,
                number=1,
                key="q.dup",
                kinds=["create_order", "update_order", "create_voucher"],
            ),
            dict(entry, number=2, key="q.dup", kinds=["create_order"]),
        ],
        questions_open=["q.dup"],
    )
    for kind in ALL_KINDS:
        assert gen.open_questions_for_kind(manifest, kind) == ["q.dup"], kind


# -- a malformed explicit scope never falls back to the key prefix (#2823) -------------


@pytest.mark.parametrize(
    "kinds",
    ["update_order", "create_order", None, 3, [], {}, ("create_order",)],
)
def test_a_malformed_kinds_field_blocks_every_kind(kinds: object) -> None:
    # The key alone would scope to create_order; an explicit but malformed
    # `kinds` must not narrow the question through that prefix.
    manifest = _scoped(kinds, key="locations.create_order")  # type: ignore[arg-type]
    for kind in ALL_KINDS:
        assert gen.open_questions_for_kind(manifest, kind) == [
            "locations.create_order"
        ], kind
