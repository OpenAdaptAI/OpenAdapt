"""The receipt checks no key is needed for, on any supported openadapt-types.

:func:`openadapt_types.receipt.receipt_structure` makes them; openadapt-types
0.24.2 and 0.24.3, which Flow still accepts, don't carry it. There the same
checks run here, from names those releases do carry, so a receipt is refused
the same way before any key is opened whichever release is installed.
"""

from __future__ import annotations

import base64
from typing import Any, Mapping

#: An Ed25519 signature's length; a ``sig`` of any other length never verifies.
_SIG_BYTES = 64


def receipt_statement(envelope: Any) -> Any:
    """The envelope's ``record/run/v1`` statement, checked without a key.

    Raises ``ValueError`` for a receipt any of those checks refuse; its
    message is fixed text, never content from the receipt. Deep nesting is a
    refusal too, never a ``RecursionError``.
    """
    from openadapt_types import receipt as receipt_mod

    check = getattr(receipt_mod, "receipt_structure", None)
    try:
        result = check(envelope) if check else _structure(receipt_mod, envelope)
    except RecursionError:
        raise ValueError("receipt.json is nested too deeply") from None
    if isinstance(result, receipt_mod.ReceiptVerification):
        raise ValueError(f"receipt.json is not a run receipt ({result.reason})")
    return result


def _structure(receipt_mod: Any, envelope: Any) -> Any:
    """``receipt_structure`` for a release without it: the statement, or a refusal."""

    def refuse(reason: str) -> Any:
        return receipt_mod.ReceiptVerification(False, reason=reason)

    if not isinstance(envelope, Mapping) or set(envelope) != {
        "payloadType",
        "payload",
        "signatures",
    }:
        return refuse("malformed")
    if envelope.get("payloadType") != receipt_mod.PAYLOAD_TYPE:
        return refuse("unknown_schema")
    try:
        payload = base64.b64decode(str(envelope.get("payload")), validate=True)
    except ValueError:
        return refuse("malformed")
    if len(payload) > receipt_mod.MAX_PAYLOAD_BYTES:
        return refuse("malformed")
    signatures = envelope.get("signatures")
    if not isinstance(signatures, list) or not signatures:
        return refuse("unsigned")
    seen: set[str] = set()
    for sig in signatures:
        if not isinstance(sig, Mapping) or set(sig) != {"keyid", "sig"}:
            return refuse("malformed")
        kid, text = sig.get("keyid"), sig.get("sig")
        if not isinstance(kid, str) or kid in seen or not isinstance(text, str):
            return refuse("malformed")
        try:
            if len(base64.b64decode(text, validate=True)) != _SIG_BYTES:
                return refuse("malformed")
        except ValueError:
            return refuse("malformed")
        seen.add(kid)
    try:
        raw = receipt_mod.loads_strict(payload.decode("utf-8"))
    except ValueError:  # UnicodeDecodeError is one
        return refuse("malformed")
    if not isinstance(raw, Mapping):
        return refuse("malformed")
    if (
        raw.get("_type") != receipt_mod.STATEMENT_TYPE
        or raw.get("predicateType") != receipt_mod.PREDICATE_TYPE
    ):
        return refuse("unknown_schema")
    rest = {k: v for k, v in raw.items() if k not in ("_type", "predicateType")}
    if receipt_mod.find_embedded_content(rest):
        return refuse("embedded_content")
    try:
        statement = receipt_mod.RunStatementV1.model_validate(raw)
    except ValueError:  # pydantic's ValidationError is one
        return refuse("malformed")
    if receipt_mod.canonical_json(statement.wire()).encode("utf-8") != payload:
        return refuse("malformed")
    consistent = getattr(receipt_mod, "_check_consistent", None)
    if consistent is not None and consistent(statement):
        return refuse("inconsistent")
    return statement
