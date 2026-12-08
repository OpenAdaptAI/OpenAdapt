"""A same-screen read-back reads the saved value under its label, not a banner.

The compiler marks the one after-frame line where the value is bound to the
label it was typed under (``effect_mining.mark_labelled_field``), and the
on-screen verifier compares only the value bound to that label.
"""

from __future__ import annotations

from types import SimpleNamespace

from openadapt_flow.compiler.effect_mining import mark_labelled_field
from openadapt_flow.runtime.effects.effect import (
    Effect,
    EffectKind,
    ReadbackField,
    ReadbackSpec,
    ValueExpr,
    Verdict,
)
from openadapt_flow.runtime.effects.onscreen import OnScreenReadbackVerifier

NOTE = "Follow-up in two weeks"
BANNER = SimpleNamespace(text=f"Encounter saved — {NOTE}", region=(0, 228, 696, 56))
ROW = SimpleNamespace(text=f"Type: Triage I Note: {NOTE}", region=(24, 300, 500, 20))


def _step() -> SimpleNamespace:
    effect = Effect(
        kind=EffectKind.FIELD_EQUALS,
        value=ValueExpr(literal=NOTE),
        readback=ReadbackSpec(region=(0, 228, 696, 56), different_path=False),
    )
    return SimpleNamespace(id="save", effects=[effect])


def test_the_labelled_line_is_marked_not_the_banner() -> None:
    step = _step()
    assert mark_labelled_field(
        step,
        [BANNER, ROW],
        {NOTE.lower(): "Note"},
        param_bindings={NOTE: "note"},
        structural=True,
    )
    (field,) = step.effects[0].readback.fields
    assert field.region == ROW.region
    assert field.label == "Note"
    assert field.source == "structure"
    assert field.value == ValueExpr(param="note")
    # After the different-path pass, the effect reads the same run input, so
    # its contract (and hash) differs per run value.
    from openadapt_flow.compiler.effect_mining import bind_labelled_field_values

    assert step.effects[0].value == ValueExpr(literal=NOTE)
    assert bind_labelled_field_values([step]) == 1
    assert step.effects[0].value == ValueExpr(param="note")


def test_nothing_is_marked_without_one_labelled_line() -> None:
    labels = {NOTE.lower(): "Note"}
    assert not mark_labelled_field(_step(), [BANNER], labels)  # banner only
    assert not mark_labelled_field(_step(), [BANNER, ROW, ROW], labels)  # twice
    assert not mark_labelled_field(_step(), [BANNER, ROW], {})  # no label
    for text in (
        f"Notes: {NOTE}",
        f"Previous Note: {NOTE}",
        f"Note: {NOTE} and more",
        f"Note: {NOTE} | Note: other",
    ):
        line = SimpleNamespace(text=text, region=(0, 0, 1, 1))
        assert not mark_labelled_field(_step(), [line], labels), text
    long_label = "L" * 121
    line = SimpleNamespace(text=f"{long_label}: {NOTE}", region=(0, 0, 1, 1))
    assert not mark_labelled_field(_step(), [line], {NOTE.lower(): long_label})


class _Page:
    def __init__(self, text: str) -> None:
        self.text = text

    def displayed_text_at(self, x: int, y: int) -> str:
        return self.text


def _read(text: str, label: str | None, expected: str = NOTE) -> Verdict:
    verifier = OnScreenReadbackVerifier(backend=_Page(text))
    field = ReadbackField(
        name="note",
        region=(0, 0, 10, 10),
        value=ValueExpr(literal=expected),
        source="structure",
        label=label,
    )
    return verifier._read_fields([field], {}).verdict


def test_a_labelled_field_compares_only_its_bound_value() -> None:
    row = f"Type: Triage | Note: {NOTE}"
    assert _read(row, "Note") is Verdict.CONFIRMED
    assert _read("Type: Triage | Note: Something else", "Note") is Verdict.REFUTED
    assert _read(f"Encounter saved — {NOTE}", "Note") is Verdict.INDETERMINATE
    # Without a label the row is more than the field: not proof either way.
    assert _read(row, None) is Verdict.INDETERMINATE
    # A labelled field needs the label: a bare value (an input's text) or a
    # value inside a longer one is not proof.
    assert _read(NOTE, "Note") is Verdict.INDETERMINATE
    assert _read("Dose: 5 to 10 mg", "Dose", expected="5") is not Verdict.CONFIRMED


def test_a_labelled_field_keeps_its_value_kind() -> None:
    verifier = OnScreenReadbackVerifier(backend=_Page("Code: A1234"))

    def read(kind: str) -> Verdict:
        field = ReadbackField(
            name="code",
            region=(0, 0, 10, 10),
            value=ValueExpr(literal="A-1234"),
            source="structure",
            label="Code",
            value_kind=kind,
        )
        return verifier._read_fields([field], {}).verdict

    assert read("text") is not Verdict.CONFIRMED
    assert read("code") is Verdict.CONFIRMED


def test_an_unlabelled_field_keeps_its_old_bytes() -> None:
    field = ReadbackField(name="n", region=(0, 0, 1, 1), value=ValueExpr(literal="x"))
    assert "label" not in field.model_dump(mode="json")
