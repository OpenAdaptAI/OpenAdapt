"""Operator task data into the existing record, verify and compile pipeline.

The read declaration is generated setup data, not an effect contract or an
admission. Actual SoR differences propose the effects; the normal compiler's
confirmation, canaries and admission still decide whether a tool can be used.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from openadapt_flow.compile_agent.pipeline import _PLACEHOLDER_RE
from openadapt_flow.deployment import EffectsConfig
from openadapt_flow.integrations.agents.skills import DEFAULT_CACHE_DIR, SkillCache
from openadapt_flow.jit.signature import TaskSignature
from openadapt_flow.record_sor import (
    _write_private,
    observer_from_config,
)

_REQUIRED = frozenset(
    {
        "instruction",
        "parameters",
        "url",
        "verifier",
        "expect",
        "on_screen",
        "canary_params",
    }
)
_OPTIONAL = frozenset(
    {
        "schema",
        "cache_dir",
        "environment",
        "policy",
        "task_id",
        "constants",
        "allow_origins",
        "headless",
        "unique_canaries",
        "status",
        "pinned_by",
        "pinned_at",
    }
)
_MAX_TASK_BYTES = 65_536
_SCHEMA = "openadapt.wrap-task/v1"
_YAML_SUFFIXES = frozenset({".yaml", ".yml"})
#: ``status`` values. A file with no ``status`` is hand-authored.
DRAFT = "draft"
PINNED = "pinned"
#: The verifier of a screen task: the saved record is reopened in the app and
#: read back, as a careful operator would. It needs no REST, SQL or FHIR read,
#: is attended only, and is never compiled, admitted or replayed.
SCREEN_VERIFIER: Mapping[str, str] = {"kind": "ui_readback"}


class TaskSetupError(ValueError):
    """A fixed setup diagnostic, without values from operator configuration."""


@dataclass(frozen=True)
class TaskSetup:
    cache: SkillCache
    instruction: str
    parameters: tuple[str, ...]
    #: ``"pinned"`` when the file's bytes match its hash file, else None.
    #: A draft never becomes a TaskSetup.
    status: Optional[str] = None


@dataclass(frozen=True)
class TaskDocument:
    """One task file, parsed and checked, before anything is built from it."""

    source: Path
    task: dict[str, Any]
    #: ``"draft"``, ``"pinned"`` or None (hand-authored).
    status: Optional[str]
    #: SHA-256 of the file's bytes: what ``wrap pin`` writes beside it.
    sha256: str

    @property
    def screen(self) -> bool:
        """True for a screen task (see :data:`SCREEN_VERIFIER`)."""

        return self.task.get("verifier") == SCREEN_VERIFIER


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise TaskSetupError("DUPLICATE_TASK_KEY")
        result[key] = value
    return result


def _invalid_constant(value: str) -> Any:
    raise TaskSetupError("INVALID_TASK_JSON")


def _yaml_loader() -> Any:
    """``yaml.SafeLoader`` under the JSON loader's rules.

    A duplicate key at any depth, a key that is not a string, a merge key
    (``<<``) and a non-finite number are refused, as they are in JSON.
    """

    import yaml

    class Loader(yaml.SafeLoader):
        pass

    def mapping(loader: Any, node: Any) -> dict[str, Any]:
        pairs: list[tuple[str, Any]] = []
        for key_node, value_node in node.value:
            if key_node.tag != "tag:yaml.org,2002:str":
                # Covers a merge key, a number, a boolean and a null.
                raise TaskSetupError("INVALID_TASK_YAML")
            pairs.append(
                (
                    loader.construct_scalar(key_node),
                    loader.construct_object(value_node, deep=True),
                )
            )
        return _object(pairs)

    def number(loader: Any, node: Any) -> float:
        value = float(yaml.SafeLoader.construct_yaml_float(loader, node))
        if not math.isfinite(value):
            raise TaskSetupError("INVALID_TASK_YAML")
        return value

    Loader.add_constructor("tag:yaml.org,2002:map", mapping)
    Loader.add_constructor("tag:yaml.org,2002:float", number)
    return Loader


def sidecar_path(path: str | Path) -> Path:
    """The hash file ``wrap pin`` writes beside a pinned task file."""

    source = Path(path)
    return source.with_name(source.name + ".sha256")


def _pinned(source: Path, digest: str, status: Optional[str]) -> bool:
    """Compare the task's bytes with the hash file beside it.

    The hash file is checked whenever it exists, whatever ``status`` says:
    deleting ``status: pinned`` from an edited file must not skip the check.
    A file that says ``pinned`` with no hash file is refused the same way.
    """

    sidecar = sidecar_path(source)
    if not (sidecar.exists() or sidecar.is_symlink()):
        if status == PINNED:
            raise TaskSetupError("TASK_CHANGED")
        return False
    try:
        if sidecar.is_symlink() or not sidecar.is_file():
            raise OSError
        with sidecar.open("rb") as incoming:
            recorded = incoming.read(4096).decode("ascii").split()
    except (OSError, UnicodeError):
        raise TaskSetupError("TASK_CHANGED") from None
    if not recorded or not hmac.compare_digest(recorded[0], digest):
        raise TaskSetupError("TASK_CHANGED")
    if status != PINNED:
        # The hash names a pinned file; these bytes say otherwise.
        raise TaskSetupError("TASK_CHANGED")
    return True


def parse_task(data: bytes, suffix: str = ".json") -> dict[str, Any]:
    """Parse one task document from its bytes; ``suffix`` picks JSON or YAML."""

    if len(data) > _MAX_TASK_BYTES:
        raise TaskSetupError("TASK_TOO_LARGE")
    if suffix.lower() in _YAML_SUFFIXES:
        import yaml

        try:
            # ``yaml.load`` reads exactly one document and raises on a second.
            task = yaml.load(data, Loader=_yaml_loader())  # noqa: S506 - SafeLoader
        except TaskSetupError:
            raise
        except (yaml.YAMLError, ValueError, UnicodeError, RecursionError):
            raise TaskSetupError("INVALID_TASK_YAML") from None
    else:
        try:
            task = json.loads(
                data, object_pairs_hook=_object, parse_constant=_invalid_constant
            )
        except TaskSetupError:
            raise
        except (ValueError, UnicodeError, RecursionError):
            raise TaskSetupError("INVALID_TASK_JSON") from None
    if (
        type(task) is not dict
        or not _REQUIRED <= set(task)
        or not set(task) <= _REQUIRED | _OPTIONAL
    ):
        raise TaskSetupError("INVALID_TASK_KEYS")
    if task.get("schema", _SCHEMA) != _SCHEMA:
        raise TaskSetupError("INVALID_TASK_SCHEMA")
    if "status" in task and task["status"] not in (DRAFT, PINNED):
        raise TaskSetupError("INVALID_TASK_STATUS")
    for name in ("pinned_by", "pinned_at"):
        # Written by ``wrap pin`` only, so they belong to a pinned file.
        if name in task and (
            task.get("status") != PINNED
            or type(task[name]) is not str
            or not task[name].strip()
        ):
            raise TaskSetupError("INVALID_TASK_STATUS")
    return task


def read_task(path: str | Path, *, allow_draft: bool = False) -> TaskDocument:
    """Read and check one task file: size, format, keys, status and hash.

    ``.yaml`` and ``.yml`` files are YAML; any other name is JSON. The bytes
    that are parsed are the bytes that are hashed, from one read. A draft is
    refused with ``DRAFT_NOT_PINNED`` unless ``allow_draft`` is set, which
    only the attended first run and ``wrap pin`` do.
    """

    source = Path(path).expanduser().resolve()
    try:
        with source.open("rb") as incoming:
            data = incoming.read(_MAX_TASK_BYTES + 1)
    except (FileNotFoundError, NotADirectoryError):
        raise TaskSetupError("TASK_FILE_NOT_FOUND") from None
    except OSError:
        raise TaskSetupError("TASK_FILE_UNREADABLE") from None
    task = parse_task(data, source.suffix)
    status = task.get("status")
    digest = hashlib.sha256(data).hexdigest()
    _pinned(source, digest, status)
    if status == DRAFT and not allow_draft:
        raise TaskSetupError("DRAFT_NOT_PINNED")
    return TaskDocument(source=source, task=task, status=status, sha256=digest)


def _strings(value: Any, *, nonempty: bool = False) -> list[str]:
    if type(value) is not list or any(
        type(item) is not str or not item.strip() for item in value
    ):
        raise TaskSetupError("INVALID_TASK_STRINGS")
    if nonempty and not value:
        raise TaskSetupError("INVALID_TASK_STRINGS")
    return list(value)


def _verifier_keys(raw: Any) -> None:
    if (
        type(raw) is not dict
        or not raw
        or not set(raw) <= set(EffectsConfig.model_fields)
    ):
        raise TaskSetupError("INVALID_GENERATED_READ")
    if raw.get("candidates"):
        # Recording's normal observer does not support choosing read candidates.
        raise TaskSetupError("INVALID_GENERATED_READ")
    surfaces = raw.get("surfaces", {})
    if type(surfaces) is not dict:
        raise TaskSetupError("INVALID_GENERATED_READ")
    for section in surfaces.values():
        _verifier_keys(section)


def load_task(
    path: str | Path,
    *,
    offer: Optional[Callable[[dict[str, Any]], Optional[str]]] = None,
    admitter: Any = None,
    person: Optional[str] = None,
    review: Any = None,
    hold: Any = None,
    model_key: Any = None,
    reset: Optional[Callable[[], None]] = None,
    key_dir: str | Path | None = None,
    teach_authorization: Any = None,
    write_adapter: Any = None,
    before_capture: Optional[Callable[[Any], None]] = None,
) -> TaskSetup:
    """Build one ordinary SkillCache from a bounded operator-owned task file.

    The file is JSON, or YAML when its name ends in ``.yaml`` or ``.yml``,
    under the same size cap, key checks and duplicate-key refusal
    (:func:`read_task`). A draft is refused (``DRAFT_NOT_PINNED``), and so is
    a pinned file whose bytes no longer match its hash file
    (``TASK_CHANGED``), before anything is built.

    The agent receives only run parameters through the façade, never this
    setup document or its approval callbacks. With no ``offer``, proposed
    checks remain a draft. This function performs no agent call, comparison,
    effect confirmation or admission.
    ``verifier`` uses the existing EffectsConfig fields; missing source/read
    semantics must be resolved by the app-pack generator, not guessed here.
    ``before_capture`` is trusted Python configuration, never task JSON. It
    receives the recording's owned backend before the actor starts and is not
    part of task identity, persisted setup or admission.
    """
    document = read_task(path)
    if document.screen:
        # A screen task has no record read to compile or admit against; the
        # attended path (``openadapt_flow.wrap.run0``) runs it.
        raise TaskSetupError("SCREEN_TASK_ATTENDED_ONLY")
    source, task = document.source, document.task
    instruction = task["instruction"]
    parameters = _strings(task["parameters"], nonempty=True)
    if (
        type(instruction) is not str
        or not instruction.strip()
        or len(set(parameters)) != len(parameters)
    ):
        raise TaskSetupError("INVALID_TASK_PARAMETERS")
    if set(_PLACEHOLDER_RE.findall(instruction)) != set(parameters) or set(
        parameters
    ) & {"reset", "task_dir"}:
        raise TaskSetupError("INVALID_TASK_PARAMETERS")
    task_id = task.get("task_id", "skill")
    if type(task_id) is not str:
        raise TaskSetupError("INVALID_TASK_PARAMETERS")
    try:
        signature = TaskSignature(
            task_id, instruction, {name: str for name in parameters}
        )
    except (TypeError, ValueError):
        raise TaskSetupError("INVALID_TASK_PARAMETERS") from None
    canaries = task["canary_params"]
    if type(canaries) is not list or not canaries:
        raise TaskSetupError("INVALID_CANARY_PARAMETERS")
    try:
        for values in canaries:
            if type(values) is not dict:
                raise ValueError
            signature.validate(values)
    except (TypeError, ValueError):
        raise TaskSetupError("INVALID_CANARY_PARAMETERS") from None
    expect = task["expect"]
    if (
        type(expect) is not dict
        or not expect
        or any(
            type(k) is not str or not k or type(v) is not str for k, v in expect.items()
        )
    ):
        raise TaskSetupError("INVALID_TASK_EXPECT")
    on_screen = _strings(task["on_screen"], nonempty=True)
    strings = {}
    for name in ["url", "environment", "policy", "cache_dir"]:
        value = task.get(name)
        if value is not None and (type(value) is not str or not value.strip()):
            raise TaskSetupError("INVALID_TASK_OPTIONS")
        if value is not None:
            strings[name] = value
    if type(task.get("headless", True)) is not bool:
        raise TaskSetupError("INVALID_TASK_OPTIONS")
    if type(task.get("unique_canaries", True)) is not bool:
        raise TaskSetupError("INVALID_TASK_OPTIONS")
    constants = _strings(task.get("constants", []))
    origins = _strings(task.get("allow_origins", []))
    from openadapt_flow.compile_agent.pipeline import check_target

    try:
        check_target(task["url"])
        _verifier_keys(task["verifier"])
        # Reuse the normal loader's tier and field validation, before materializing.
        _, raw = observer_from_config(task["verifier"], for_run1=True)
        import yaml

        body = (
            "# Generated setup read; no observed effects or approval.\n"
            + yaml.safe_dump(
                {
                    "schema_version": "openadapt.verify/v1",
                    "verifier": raw,
                    "effects": [],
                },
                sort_keys=False,
                allow_unicode=True,
            )
        )
    except Exception:
        raise TaskSetupError("INVALID_GENERATED_READ") from None
    cache_dir = Path(strings.get("cache_dir", DEFAULT_CACHE_DIR)).expanduser()
    if not cache_dir.is_absolute():
        cache_dir = source.parent / cache_dir
    cache_dir = cache_dir.resolve()
    target = (
        cache_dir
        / "generated-reads"
        / (hashlib.sha256(body.encode()).hexdigest() + ".yaml")
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() or target.is_symlink():
        if target.is_symlink() or not target.is_file() or target.read_text() != body:
            raise TaskSetupError("GENERATED_READ_CHANGED")
    else:
        _write_private(target, body)
    options: dict[str, Any] = {
        "url": task["url"],
        "verify": target,
        "expect": expect,
        "on_screen": on_screen,
        "offer": offer if offer is not None else (lambda _proposal: None),
        "canary_params": canaries,
        # Each attempt suffixes one text input of its canary, so a second wrap
        # of this task, or a retry, doesn't find the earlier canary's record
        # too. ``"unique_canaries": false`` saves the values exactly as given.
        "unique_canaries": task.get("unique_canaries", True),
        "cache_dir": cache_dir,
        "key_dir": key_dir,
        "admitter": admitter,
        "person": person,
        "model_key": model_key,
        "reset": reset,
        "environment": strings.get("environment", ""),
        "headless": task.get("headless", True),
        "constants": constants,
        "allow_origins": origins,
    }
    for name in ["policy", "task_id"]:
        if name in task:
            options[name] = task[name]
    for name, value in [
        ("review", review),
        ("hold", hold),
        ("teach_authorization", teach_authorization),
        ("write_adapter", write_adapter),
        ("before_capture", before_capture),
    ]:
        if value is not None:
            options[name] = value
    return TaskSetup(
        cache=SkillCache(**options),
        instruction=instruction,
        parameters=tuple(parameters),
        status=document.status,
    )
