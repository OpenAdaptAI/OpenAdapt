"""Write one run as a file that ``openadapt diff`` can compare.

A receipt says how a run ended. It often doesn't say which case the run was
for, or what the record looked like when somebody opened it again. This adds
both, and keeps the receipt inside the file as its producer wrote it:

    import openadapt
    from openadapt.diff_receipt import write_comparison

    safe_save = openadapt.wrap(save_note, check=note_was_saved)
    safe_save(patient_id="PT-104", note="Follow-up scheduled")
    write_comparison(
        "receipts/candidate",
        task_id="follow-up-note",
        receipt=safe_save.last_receipt,
        readback=read_note_from_the_screen("PT-104"),
    )

Do the same for the old version into ``receipts/baseline``, then run
``openadapt diff receipts/baseline receipts/candidate``.

The files stay on this computer. They hold the receipt and the saved values as
they are, so treat them like the records they describe.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from openadapt.diff_card import MAX_FILE_BYTES, RUN_RECEIPT_NAMES, read_bytes
from openadapt.diff_read import (
    COMPARISON_SCHEMA,
    PAYLOAD_TYPE,
    PREDICATE_TYPE,
    WRAP_SCHEMA,
    loads_strict,
    parse_receipt,
)

__all__ = ["write_comparison"]

_CALLER = "supplied by the caller"


def _load_receipt(receipt: Any, name: str) -> tuple[dict[str, Any], str | None]:
    """The receipt as a dict, and the hash of its exact bytes when we have them."""
    if isinstance(receipt, os.PathLike):
        raw = Path(receipt).read_bytes()
    elif isinstance(receipt, bytes):
        raw = receipt
    elif isinstance(receipt, str):
        raw = receipt.encode("utf-8")
    elif isinstance(receipt, Mapping):
        return _plain_json(dict(receipt), name), None
    elif callable(getattr(receipt, "to_json", None)):
        raw = receipt.to_json().encode("utf-8")
    else:
        raise TypeError(f"{name} must be a receipt, a mapping, JSON text or a Path")
    try:
        document = loads_strict(raw)
    except ValueError as exc:
        raise ValueError(f"{name}: {exc}") from None
    if not isinstance(document, dict):
        raise ValueError(f"{name} must be a JSON object")
    return document, hashlib.sha256(raw).hexdigest()


def _plain_json(value: Any, name: str) -> Any:
    try:
        return json.loads(json.dumps(value, allow_nan=False))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} can't be written as JSON: {exc}") from None


def _receipt_format(document: Mapping[str, Any]) -> str:
    if document.get("payloadType") == PAYLOAD_TYPE:
        return PREDICATE_TYPE
    named = document.get("schema") or document.get("schema_version")
    return named if isinstance(named, str) else "run receipt"


def _check_contract(
    receipt: Mapping[str, Any] | None, contract: Mapping[str, Any]
) -> dict[str, str]:
    """The contract's read-back must be the one this wrap receipt names."""
    from openadapt_flow.verify_run import receipt_sha256

    digest = receipt_sha256(contract)
    if receipt is None:
        return {"sha256": digest}
    if receipt.get("schema") != WRAP_SCHEMA:
        raise ValueError("contract_receipt only goes with an openadapt.wrap receipt")
    if receipt.get("contract_receipt_sha256") != digest:
        raise ValueError("contract_receipt is not the one this wrap receipt names")
    from openadapt.wrap_sdk import WrapOutcome, wrap_receipt_word

    word = wrap_receipt_word(receipt, contract)
    if receipt.get("outcome") == WrapOutcome.CONFIRMED.value and word == "RECORDED":
        raise ValueError("contract_receipt does not support the outcome 'confirmed'")
    return {"sha256": digest, "word": word}


def _taken(folder: Path, key: str) -> ValueError:
    return ValueError(
        f"task_id {key!r} is already in {folder}. Use each task_id once per "
        "folder, and a new folder for each version of the agent"
    )


def _check_folder(folder: Path, key: str) -> None:
    """Refuse a folder in which the comparison would miss or mix up this file."""
    entries = sorted(folder.iterdir()) if folder.is_dir() else []
    for entry in entries:
        if entry.name in RUN_RECEIPT_NAMES:
            raise ValueError(
                f"{folder} holds a {entry.name}, so no other file in it would be "
                "compared. Write to a folder of its own"
            )
    for entry in entries:
        if entry.suffix.lower() != ".json":
            continue
        try:
            document = loads_strict(read_bytes(entry))
            other = parse_receipt(document, fallback_id=entry.stem, source=entry.name)
        except (OSError, ValueError, RecursionError):
            # Another process may still be writing it. If it stays unreadable,
            # the comparison stops with an error that names it.
            continue
        if other.item_id == key:
            raise _taken(folder, key)


def write_comparison(
    output_dir: str | os.PathLike[str],
    *,
    task_id: str | int,
    receipt: Any = None,
    contract_receipt: Any = None,
    readback: Any | Callable[[], Any] = None,
    app: str | None = None,
    claim: str | bool | None = None,
    save_count: int | None = None,
) -> Path:
    """Write one run to ``output_dir`` for ``openadapt diff``. Returns the path.

    ``task_id``
        Your own name for the case. Use the same one for every version of the
        agent, and use each one once per folder.
    ``receipt``
        What the run produced: ``wrapped.last_receipt``, a cross-app filing
        receipt, a signed run record, or your own mapping with an ``outcome``.
        Pass a ``Path``, ``bytes`` or JSON text to record the hash of its exact
        bytes. It is stored unchanged, and its signature is not checked here.
    ``contract_receipt``
        The read-back receipt behind a ``contract=`` check. It must be the one
        the wrap receipt names.
    ``readback``
        What your own reader saw when it opened the saved record again, as a
        mapping or a list, or a function that returns one. It is compared as well
        as any saved values in the receipt, not instead of them. Read the app the way
        a person would, after the save. Without it, a wrap receipt can only be
        compared by outcome and by how it was checked.
    ``claim``
        What the agent said about the run.
    ``save_count``
        How many times the record was saved, if your app or harness counted it.
        It is never worked out from the number of calls. It must agree with the
        count in the receipt, if there is one.

    With only a ``readback``, no check graded the run. It is compared with a
    baseline run of the same kind and is never accepted on its own.

    Raises ``ValueError`` if ``task_id`` is already in the folder under any file
    name, if the folder holds a ``receipt.json``, which would keep this file from
    being compared, if the receipt was altered or holds two save counts that
    disagree, or if the file would be too large for ``openadapt diff`` to read.
    """
    if isinstance(task_id, bool) or not isinstance(task_id, (str, int)):
        raise TypeError("task_id must be text or a whole number")
    key = str(task_id).strip()
    if not key:
        raise ValueError("task_id is empty")
    if save_count is not None and (
        isinstance(save_count, bool) or not isinstance(save_count, int)
    ):
        raise TypeError("save_count must be a whole number")
    if save_count is not None and save_count < 0:
        raise ValueError("save_count must be 0 or more")
    if receipt is None and contract_receipt is None and readback is None:
        raise ValueError("pass a receipt, a contract_receipt or a readback")

    source: dict[str, Any] = {}
    document: dict[str, Any] | None = None
    if receipt is not None:
        document, digest = _load_receipt(receipt, "receipt")
        if digest:
            source["receipt_sha256"] = digest
        if document.get("schema") == WRAP_SCHEMA:
            from openadapt.wrap_sdk import check_wrap_receipt

            checked = check_wrap_receipt(document, allow_digest_only=True)
            if not checked.ok:
                raise ValueError(f"receipt: {checked.detail}")
    if contract_receipt is not None:
        contract, digest = _load_receipt(contract_receipt, "contract_receipt")
        source["contract"] = _check_contract(document, contract)
        if document is None:
            document = contract
            if digest:
                source["receipt_sha256"] = digest
    if document is not None:
        source["receipt_format"] = _receipt_format(document)

    if callable(readback):
        readback = readback()
        if readback is None:
            raise ValueError("the readback function returned nothing")
    if readback is not None:
        if not isinstance(readback, (Mapping, list, tuple)):
            raise TypeError("readback must be a mapping or a list")
        if not readback:
            raise ValueError(
                "readback is empty. If the record was not there, say so with a "
                "field, such as {'matching records': 0}"
            )
        readback = dict(readback) if isinstance(readback, Mapping) else list(readback)

    added = {
        "reopened_record": readback,
        "app": app,
        "agent_claim": claim,
        "save_count": save_count,
    }
    body: dict[str, Any] = {"schema": COMPARISON_SCHEMA, "task_id": key}
    for name, value in added.items():
        if value is not None:
            body[name] = _plain_json(value, name)
            source[name] = _CALLER
    body["source"] = source
    if document is not None:
        body["receipt"] = document
    # Read it back the way the comparison will, so that a bad receipt fails here.
    parse_receipt(body, fallback_id=key, source="receipt")
    raw = (json.dumps(body, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    if len(raw) > MAX_FILE_BYTES:
        raise ValueError(
            f"the file would be larger than {MAX_FILE_BYTES // 1024**2} MB, which "
            "openadapt diff can't read. Pass a smaller receipt or readback"
        )

    folder = Path(output_dir)
    _check_folder(folder, key)
    folder.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^a-z0-9]+", "-", key.lower()).strip("-")[:40] or "run"
    name = f"{slug}-{hashlib.sha256(key.encode('utf-8')).hexdigest()[:12]}.json"
    path = folder / name
    try:
        # "x" refuses an existing file even when two processes get here at once.
        with path.open("xb") as handle:
            handle.write(raw)
    except FileExistsError:
        raise _taken(folder, key) from None
    return path
