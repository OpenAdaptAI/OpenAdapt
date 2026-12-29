"""Local proposals from a closed catalog of qualified Flow workflows.

A pack is trusted configuration. Only the final utterance comes from speech.
Templates contain literal words and named slots. No transcript, recorded
example, patient identifier or approval is taken from a speech client.
"""

from __future__ import annotations

import re
import time
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from openadapt_flow.ir import ParamKind, Step, VoiceConstraints, Workflow
from openadapt_flow.policy import Policy, load_policy
from openadapt_flow.qualification import (
    current_certification_matches,
    qualification_action_requirements,
    workflow_contract_sha256,
)
from openadapt_flow.risk import requires_per_save_approval, step_text
from openadapt_flow.run_gate import is_consequential
from openadapt_flow.runtime.authorization import RuntimeParamScalar
from openadapt_flow.traversal import iter_workflow_steps

if TYPE_CHECKING:
    from openadapt_flow.approval_mode.gate import ApprovalGate

Approval = Literal["glanceable", "explicit_click"]
_NEGATION = re.compile(
    r"\b(?:don['’]?t|do\s+not|cancel|hold[ -]+off|never|without|not|no|stop|abort|instead|scratch that)\b"
)
_SIGN = re.compile(r"\b(?:co[- ]?|e[- ]?)?sign(?:ature|ing)?\b")
_DIGEST = re.compile("[0-9a-f]{64}")
_SLOT = re.compile(r"\{([a-zA-Z_][a-zA-Z_0-9]*)\}")
_NUMBERS = "zero one two three four five six seven eight nine ten eleven twelve".split()
_DATE = r"[0-9]{4}-[0-9]{2}-[0-9]{2}"


def _normalize(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split()).rstrip(
        ".!?"
    )


def _spoken_forms(choice: str) -> set[str]:
    """Allow the spoken equivalent of a number in a hyphenated enum."""
    normalized = _normalize(choice)
    forms = {normalized}
    number, sep, unit = normalized.partition("-")
    if sep and number.isdecimal() and len(number) <= 2 and str(int(number)) == number:
        forms.add(f"{number} {unit}")
        if int(number) < len(_NUMBERS):
            forms.add(f"{_NUMBERS[int(number)]} {unit}")
    return forms


@dataclass(frozen=True)
class VoiceSlot:
    name: str
    kind: str
    choices: tuple[str, ...]
    required: bool
    constraints: VoiceConstraints | None

    def parse(self, value: str) -> str | int | bool:
        if self.kind == "number":
            if value in _NUMBERS:
                number = _NUMBERS.index(value)
            elif re.fullmatch("[0-9]{1,9}", value):
                number = int(value)
            else:
                raise ValueError("Which whole number should I use?")
            limits = self.constraints
            if limits is None or limits.minimum is None or limits.maximum is None:
                raise ValueError("Which approved whole-number range should I use?")
            if not limits.minimum <= number <= limits.maximum:
                prompt = (
                    limits.range_prompt
                    or f"Which {self.name.replace('_', ' ')} should I use"
                )
                raise ValueError(
                    f"{prompt}, from {limits.minimum} to {limits.maximum}?"
                )
            return number
        if self.kind == "boolean" and value in {"true", "false"}:
            return value == "true"
        if self.kind == "date_range":
            if re.fullmatch(f"{_DATE} to {_DATE}", value):
                try:
                    start, end = map(date.fromisoformat, value.split(" to "))
                    if start <= end:
                        return value
                except ValueError:
                    pass
            raise ValueError(
                "Which start and end dates should I use, in YYYY-MM-DD format?"
            )
        if self.kind == "date" and re.fullmatch(_DATE, value):
            try:
                return date.fromisoformat(value).isoformat()
            except ValueError:
                pass
        if self.kind in {"enum", "string"}:
            matched = [
                choice for choice in self.choices if value in _spoken_forms(choice)
            ]
            if len(matched) == 1:
                return matched[0]
        raise ValueError(f"Which approved {self.name.replace('_', ' ')} should I use?")


@dataclass(frozen=True)
class ConfirmationCard:
    title: str
    fields: tuple[str, ...]
    approval_mode: Approval
    stop_at: str | None = None


@dataclass(frozen=True)
class VoicePack:
    workflow: Workflow
    policy: Policy
    workflow_id: str
    contract_sha256: str
    revision_sha256: str
    aliases: tuple[str, ...]
    parameters: tuple[VoiceSlot, ...]
    card: ConfirmationCard
    write_steps: frozenset[str]

    def current(self, workflow: Workflow) -> bool:
        project = workflow.qualification
        return (
            project is not None
            and project.revision_digest() == self.revision_sha256
            and workflow_contract_sha256(workflow) == self.contract_sha256
            and current_certification_matches(workflow, policy=self.policy)
        )


def build_voice_pack(
    workflow: Workflow,
    *,
    policy: Policy | None = None,
    aliases: Sequence[str] = (),
    stop_at: str | None = None,
) -> VoicePack:
    """Generate a card and grammar from the current qualification and typed inputs.

    Additional phrases come from the local reviewer. Open-ended strings need
    reviewed choices before they can match. No fallback to recorded examples.
    """
    policy = policy or load_policy("clinical-write")
    project = workflow.qualification
    if not project or not current_certification_matches(workflow, policy=policy):
        raise ValueError(
            "Voice requires a current qualification under the trusted policy"
        )
    steps = list(iter_workflow_steps(workflow))
    writes, _ = qualification_action_requirements(workflow)
    writes.update(s.id for s in steps if is_consequential(s, workflow))
    if (
        not steps
        or any(s.secret or s.one_time for s in steps)
        or workflow.secret_params
    ):
        raise ValueError("Voice requires an executable workflow without private inputs")
    if any(_SIGN.search(_normalize(step_text(s))) for s in steps if s.id in writes):
        raise ValueError("Voice cannot sign")
    commits = [s for s in steps if s.id in writes]
    stops = {
        _normalize(spec.voice.stop_at)
        for spec in workflow.param_specs.values()
        if spec.voice and spec.voice.stop_at is not None
    }
    if len(stops) > 1 or "" in stops:
        raise ValueError("Conflicting or empty voice stop targets")
    target = next(iter(stops), None)
    if stop_at is not None and _normalize(stop_at) != target:
        raise ValueError("Stop target differs from the qualified schema")
    if target is None and any(requires_per_save_approval(s) for s in commits):
        raise ValueError("A commit control needs a qualified voice stop target")
    if target is not None:
        if len(commits) != 1 or workflow.program:
            raise ValueError("Expected a single draft save")
        save = commits[0]
        anchor = save.anchor
        labels = (
            [anchor.ocr_text, anchor.structural.name if anchor.structural else None]
            if anchor
            else []
        )
        names = {_normalize(name) for name in labels if name}
        if names != {target} or save.api_binding or save.action.value != "click":
            raise ValueError("The only write must click the declared stop target")
    slots = []
    for name in sorted(set(workflow.params) | set(workflow.param_specs)):
        spec = workflow.param_specs.get(name)
        if spec and (
            spec.name != name or spec.intake_field or spec.type == ParamKind.ENTITY_REF
        ):
            raise ValueError("Speech cannot supply identity or trusted intake fields")
        kind = spec.type.value if spec else "string"
        constraints = spec.voice if spec else None
        if (kind == "number") != (
            constraints is not None and constraints.minimum is not None
        ):
            raise ValueError("Only numeric voice parameters need an explicit range")
        if name == "date_range" and kind == "string":
            kind = "date_range"
        slots.append(
            VoiceSlot(
                name,
                kind,
                tuple(spec.choices) if spec else (),
                not spec
                or spec.required
                or spec.example is not None
                or name in workflow.params,
                constraints,
            )
        )
    title = workflow.name.replace("_", " ").strip()
    names_by_slot = tuple(s.name for s in slots)
    auto = " ".join(
        [title, *(s.name.replace("_", " ") + " {" + s.name + "}" for s in slots)]
    )
    phrases = tuple(dict.fromkeys((auto, "run " + auto, *aliases)))
    for phrase in phrases:
        keys = _SLOT.findall(phrase)
        literal = _SLOT.sub("", phrase)
        if (
            len(phrase) > 512
            or not literal.strip()
            or "{" in literal
            or "}" in literal
            or any("{" in part and not _SLOT.fullmatch(part) for part in phrase.split())
            or len(keys) != len(set(keys))
            or set(keys) - set(names_by_slot)
            or any(s.required and s.name not in keys for s in slots)
        ):
            raise ValueError("A phrase must bind every required slot exactly once")
    card = ConfirmationCard(
        title, names_by_slot, "explicit_click" if writes else "glanceable", target
    )
    return VoicePack(
        workflow,
        policy,
        workflow.name,
        workflow_contract_sha256(workflow),
        project.revision_digest(),
        phrases,
        tuple(slots),
        card,
        frozenset(writes),
    )


class _Frozen(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        serialize_by_alias=True,
        populate_by_name=True,
    )


class Argument(_Frozen):
    name: str
    value: str | int | bool


class VoiceIntent(_Frozen):
    schema_id: Literal["openadapt.intent/v1"] = Field(
        default="openadapt.intent/v1", alias="schema"
    )
    status: Literal["matched", "rejected_negation", "needs_clarification"]
    question: str | None = None
    workflow_id: str | None = None
    workflow_contract_sha256: str | None = Field(default=None, pattern="^[a-f0-9]{64}$")
    args: tuple[Argument, ...] = ()
    approval_mode: Approval | None = None
    expected_patient_banner_hash: str | None = Field(
        default=None, pattern="^[a-f0-9]{64}$"
    )
    stop_at: str | None = Field(default=None, pattern=r"\S", max_length=128)

    @model_validator(mode="after")
    def _consistent(self) -> VoiceIntent:
        if len({a.name for a in self.args}) != len(self.args):
            raise ValueError("Duplicate argument")
        fields = (
            self.workflow_id,
            self.workflow_contract_sha256,
            self.approval_mode,
            self.expected_patient_banner_hash,
        )
        if self.status == "matched":
            if (
                not all(fields)
                or self.question
                or (self.stop_at and self.approval_mode != "explicit_click")
            ):
                raise ValueError("Incomplete voice binding")
        elif any(fields) or self.args or self.stop_at:
            raise ValueError("A refusal cannot select a workflow")
        return self

    @property
    def params(self) -> dict[str, RuntimeParamScalar]:
        return {a.name: a.value for a in self.args}


def _match(
    phrase: str, text: str, slots: tuple[VoiceSlot, ...]
) -> tuple[Argument, ...] | None:
    """Consume the entire phrase. Only typed slots can consume nonliteral words."""
    words = text.split()
    values: dict[str, str] = {}
    pos = 0
    for part in phrase.split():
        slot = _SLOT.fullmatch(part)
        if not slot:
            if pos == len(words) or _normalize(part) != words[pos]:
                return None
            pos += 1
            continue
        name = slot[1]
        spec = next(s for s in slots if s.name == name)
        if spec.kind in {"enum", "string"}:
            lengths = {
                len(form.split())
                for choice in spec.choices
                for form in _spoken_forms(choice)
                if words[pos : pos + len(form.split())] == form.split()
            }
            if len(lengths) != 1:
                raise ValueError(
                    f"Which approved {name.replace('_', ' ')} should I use?"
                )
            length = lengths.pop()
        else:
            length = 3 if spec.kind == "date_range" else 1
        if pos + length > len(words):
            raise ValueError(f"Which {name.replace('_', ' ')} should I use?")
        values[name] = " ".join(words[pos : pos + length])
        pos += length
    if pos != len(words):
        return None
    return tuple(
        Argument(name=s.name, value=s.parse(values[s.name]))
        for s in slots
        if s.name in values
    )


def parse_voice_intent(
    utterance: str,
    catalog: Sequence[VoicePack],
    *,
    expected_patient_banner_hash: str,
) -> VoiceIntent:
    """Return a proposal only. A rejection never carries a workflow or arguments."""
    text = _normalize(utterance)
    if _NEGATION.search(text):
        return VoiceIntent(status="rejected_negation")
    question = "Which approved workflow and input values should I use?"
    if not expected_patient_banner_hash or not _DIGEST.fullmatch(
        expected_patient_banner_hash
    ):
        return VoiceIntent(
            status="needs_clarification",
            question="Can you open and confirm the intended record?",
        )
    if not text or len(text) > 512 or "?" in utterance or _SIGN.search(text):
        return VoiceIntent(status="needs_clarification", question=question)
    matches: list[VoiceIntent] = []
    for pack in catalog:
        if not pack.current(pack.workflow):
            continue
        pack_matches: list[VoiceIntent] = []
        for phrase in pack.aliases:
            try:
                args = _match(phrase, text, pack.parameters)
            except ValueError as exc:
                question = str(exc)
                continue
            if args is not None:
                intent = VoiceIntent(
                    status="matched",
                    workflow_id=pack.workflow_id,
                    workflow_contract_sha256=pack.contract_sha256,
                    args=args,
                    approval_mode=pack.card.approval_mode,
                    stop_at=pack.card.stop_at,
                    expected_patient_banner_hash=expected_patient_banner_hash,
                )
                if intent not in pack_matches:
                    pack_matches.append(intent)
        matches.extend(pack_matches)
    if len(matches) == 1:
        return matches[0]
    if matches:
        question = "Which of the matching workflows should I use?"
    return VoiceIntent(status="needs_clarification", question=question)


class VoiceBinding:
    """Single-use, local binding for Replayer. A failed observation retires the card."""

    def __init__(
        self,
        utterance: str,
        catalog: Sequence[VoicePack],
        *,
        expected_patient_banner_hash: str,
        read_banner: Callable[[], str | None],
    ):
        self._intent = parse_voice_intent(
            utterance,
            catalog,
            expected_patient_banner_hash=expected_patient_banner_hash,
        )
        if self._intent.status != "matched":
            raise ValueError(self._intent.question or self._intent.status)
        (self._pack,) = (
            p
            for p in catalog
            if p.workflow_id == self._intent.workflow_id
            and p.contract_sha256 == self._intent.workflow_contract_sha256
        )
        self._read_banner = read_banner
        self._expires = time.monotonic() + 60
        self._stage = "new"

    def _check(self, stage: str, workflow: Workflow) -> None:
        prior, self._stage = self._stage, "halted"
        if (
            prior != stage
            or time.monotonic() >= self._expires
            or not self._pack.current(workflow)
        ):
            raise ValueError("Expired or out-of-order voice request")
        try:
            observed = self._read_banner()
        except Exception:
            raise ValueError("Patient banner unavailable") from None
        if not observed or observed != self._intent.expected_patient_banner_hash:
            raise ValueError("Patient banner mismatch")

    def pre_card(self) -> VoiceIntent:
        self._check("new", self._pack.workflow)
        self._stage = "card"
        return self._intent

    def _check_inputs(self, params: Mapping[str, RuntimeParamScalar]) -> None:
        expected = self._intent.params
        if expected != params or any(
            type(v) is not type(expected[k]) for k, v in params.items()
        ):
            raise ValueError("Voice inputs changed")

    def pre_action(
        self,
        workflow: Workflow,
        params: Mapping[str, RuntimeParamScalar],
        gate: ApprovalGate | None,
    ) -> None:
        from openadapt_flow.approval_mode.model import ApprovalMode

        self._check("card", workflow)
        self._check_inputs(params)
        if self._pack.write_steps and (
            gate is None
            or gate.mode is not ApprovalMode.EACH_ITEM
            or gate.approver is not None
        ):
            raise ValueError(
                "Voice writes require explicit click approval for every save"
            )
        self._stage = "acting"

    def is_write(self, step: Step) -> bool:
        return step.id in self._pack.write_steps or is_consequential(step)

    def pre_write(
        self, workflow: Workflow, step: Step, params: Mapping[str, RuntimeParamScalar]
    ) -> None:
        self._check("acting", workflow)
        self._check_inputs(params)
        if step.id not in self._pack.write_steps or _SIGN.search(
            _normalize(step_text(step))
        ):
            raise ValueError("Unapproved voice write")
        self._stage = "acting"
