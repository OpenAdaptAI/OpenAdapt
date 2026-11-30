"""The A2A protocol adapter: ``openadapt agent serve --a2a``.

Serves the same workflows as the MCP server to any agent that speaks the
Agent2Agent (A2A) protocol, using the official ``a2a-sdk`` (Apache-2.0,
``pip install 'openadapt-flow[a2a]'``). This module is a thin transport:

* Every call goes through :func:`openadapt_flow.agent.contract_call.call_remote_tool`,
  the gate MCP uses: schema validation, the task ledger, the bridge's run mode,
  the request-id ledger and Flow's fail-closed admission. Only
  ``list_workflows``, ``run_workflow``, ``get_run``, ``get_handoff`` and
  ``verify_handoff`` exist here. Attended decisions, admission decisions and
  approval answers need a person in a confirmation form, so they are not
  served, and no A2A message ever counts as a person's approval.
* A run is an A2A task. Only outcome ``done`` is ``TASK_STATE_COMPLETED``.
  ``needs_review`` waits for a person at this computer
  (``TASK_STATE_INPUT_REQUIRED``); a message on that task only re-checks the
  run. Everything else is ``TASK_STATE_FAILED``. The run's own result, with
  ``outcome`` and ``safe_to_retry`` unchanged, is always an artifact.
* A finished run's receipt travels as an ``openadapt.handoff-document/v1`` artifact
  part (exact bytes, so its digests hold), marked with the handoff-receipt
  extension URI.
* The Agent Card (and the extended card) is signed with this computer's Seal
  key, the key that signs its receipts (A2A 1.0 section 8.4).
* It listens on 127.0.0.1 by default. Any other address needs a bearer token.
  Every request with a browser ``Origin`` header, or a ``Host`` it doesn't
  serve, is refused, so a web page can't reach the port (DNS rebinding).
"""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from openadapt_flow.agent.bridge import AgentBridge, BridgeError
from openadapt_flow.agent.contract_call import call_remote_tool
from openadapt_flow.handoff import EXTENSION_URI, MEDIA_TYPE, SCHEMA, VERDICT_SCHEMA

_LOG = logging.getLogger(__name__)

#: The A2A listener binds loopback unless the operator names another address.
DEFAULT_HOST = "127.0.0.1"
PROTOCOL_VERSION = "1.0"
JSONRPC_PATH = "/a2a/jsonrpc"
REST_PATH = "/a2a/rest"
VERIFY_SKILL = "verify_handoff"
#: Longest one task waits for a running run before it reports where it got.
MAX_TASK_SECONDS = 1800.0
_POLL_SECONDS = 10

A2A_INSTALL_HINT = (
    "the A2A adapter needs the a2a extra: pip install 'openadapt-flow[a2a]' "
    "(or 'openadapt[a2a]')"
)


def a2a_available() -> bool:
    try:
        import a2a.server.routes  # noqa: F401
        import uvicorn  # noqa: F401
    except ImportError:
        return False
    return True


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@dataclass
class A2AConfig:
    host: str = DEFAULT_HOST
    port: int = 8770
    #: The URL other agents reach this server at (the Agent Card's interfaces).
    public_url: Optional[str] = None
    #: Bearer token; required unless ``host`` is loopback.
    token: Optional[str] = None
    extra_hosts: tuple[str, ...] = field(default_factory=tuple)
    #: Answer the A2A TCK's scripted ``tck-*`` scenarios (its SUT_REQUIREMENTS).
    #: Sandbox and loopback only; never on a server that runs real workflows.
    tck_scenarios: bool = False

    def __post_init__(self) -> None:
        if not is_loopback(self.host) and not self.token:
            raise ValueError(
                "--a2a-host other than 127.0.0.1 needs --a2a-token-file: "
                "anything off this computer must authenticate"
            )
        if self.tck_scenarios and not is_loopback(self.host):
            raise ValueError("--a2a-tck-scenarios is for loopback test runs only")
        if self.tck_scenarios and self.public_url:
            from urllib.parse import urlparse

            advertised = urlparse(self.public_url).hostname or ""
            if advertised != "localhost" and not is_loopback(advertised):
                raise ValueError(
                    "--a2a-tck-scenarios is for loopback test runs only: "
                    "the advertised URL is not loopback"
                )

    @property
    def base_url(self) -> str:
        if self.public_url:
            return self.public_url.rstrip("/")
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{host}:{self.port}"

    def allowed_hosts(self) -> set[str]:
        from urllib.parse import urlparse

        hosts = {f"{self.host}:{self.port}", f"127.0.0.1:{self.port}"}
        hosts.add(f"localhost:{self.port}")
        parsed = urlparse(self.base_url)
        if parsed.netloc:
            hosts.add(parsed.netloc)
        hosts.update(self.extra_hosts)
        return hosts


# -- the Agent Card ---------------------------------------------------------------


def _skills(bridge: AgentBridge, *, include_workflows: bool) -> list[Any]:
    from a2a.types import AgentSkill

    skills = []
    if include_workflows and bridge.allow_run:
        listing = bridge.dispatch("list_workflows", {})
        for item in listing.get("workflows") or []:
            if not item.get("available", True):
                continue
            name = str(item.get("name"))
            purpose = str(item.get("purpose") or item.get("description") or "")
            done = item.get("done_means") or item.get("what_done_means")
            description = purpose + (f" Done means: {done}" if done else "")
            skills.append(
                AgentSkill(
                    id=name,
                    name=name,
                    description=(
                        description.strip()
                        or "A compiled OpenAdapt workflow on this computer."
                    )
                    + ' Send a data part {"skill": "'
                    + name
                    + '", "inputs": {...}, "request_id": "..."}. A '
                    "finished run's result includes its signed receipt when Flow "
                    "wrote one.",
                    tags=["openadapt", "workflow", "receipt"],
                    input_modes=["application/json"],
                    output_modes=["application/json", MEDIA_TYPE],
                )
            )
    skills.append(
        AgentSkill(
            id=VERIFY_SKILL,
            name="Verify a handoff",
            description=(
                "Send another agent's result with its receipt (an "
                f"{SCHEMA} document, as a data part or a {MEDIA_TYPE} file "
                "part). Returns who signed it, whether it is intact, which "
                "checks passed and which were not checked, and any confirmation "
                "read from the other party's system. A valid signature proves "
                "who signed, not that the claim is true."
            ),
            tags=["verification", "receipt", "handoff", "in-toto", "dsse"],
            input_modes=["application/json", MEDIA_TYPE],
            output_modes=["application/json"],
        )
    )
    return skills


def build_agent_card(
    bridge: AgentBridge, config: A2AConfig, *, extended: bool = False
) -> Any:
    """The Agent Card. Built only from the public workflow projection.

    On loopback the card lists every workflow. Off loopback the public card
    lists only the verifier skill; the workflows are in the authenticated
    extended card.
    """
    from a2a.types import (
        AgentCapabilities,
        AgentCard,
        AgentExtension,
        AgentInterface,
        AgentProvider,
        HTTPAuthSecurityScheme,
        SecurityRequirement,
        SecurityScheme,
        StringList,
    )
    from google.protobuf import struct_pb2
    from google.protobuf.json_format import ParseDict

    from openadapt_flow.agent import __version__

    remote = not is_loopback(config.host)
    params = ParseDict(
        {
            "handoff_schema": SCHEMA,
            "verdict_schema": VERDICT_SCHEMA,
            "media_type": MEDIA_TYPE,
            "receipt_predicate": "https://openadapt.ai/record/run/v1",
            "envelope": "dsse",
        },
        struct_pb2.Struct(),
    )
    card = AgentCard(
        name="OpenAdapt",
        description=(
            "Runs compiled OpenAdapt workflows on this computer and checks that "
            "they saved. A finished run's result carries its signed receipt when "
            "Flow wrote one, and any agent can send a handoff to be verified."
        ),
        provider=AgentProvider(organization="OpenAdapt", url="https://openadapt.ai"),
        version=__version__,
        documentation_url=(
            "https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/docs/A2A.md"
        ),
        capabilities=AgentCapabilities(
            streaming=True,
            push_notifications=False,
            extended_agent_card=remote,
            extensions=[
                AgentExtension(
                    uri=EXTENSION_URI,
                    description=(
                        "Task results carry the run's record/run/v1 receipt "
                        "(in-toto Statement in a DSSE envelope) as an "
                        f"{SCHEMA} artifact part; {VERIFY_SKILL} returns an "
                        f"{VERDICT_SCHEMA} verdict."
                    ),
                    required=False,
                    params=params,
                )
            ],
        ),
        default_input_modes=["application/json"],
        default_output_modes=["application/json", MEDIA_TYPE],
        skills=_skills(bridge, include_workflows=extended or not remote),
        supported_interfaces=[
            AgentInterface(
                protocol_binding="JSONRPC",
                protocol_version=PROTOCOL_VERSION,
                url=config.base_url + JSONRPC_PATH,
            ),
            AgentInterface(
                protocol_binding="HTTP+JSON",
                protocol_version=PROTOCOL_VERSION,
                url=config.base_url + REST_PATH,
            ),
        ],
    )
    if config.token:
        card.security_schemes["bearer"].CopyFrom(
            SecurityScheme(
                http_auth_security_scheme=HTTPAuthSecurityScheme(scheme="Bearer")
            )
        )
        requirement = SecurityRequirement()
        requirement.schemes["bearer"].CopyFrom(StringList())
        card.security_requirements.append(requirement)
    return card


# -- signing the Agent Card -----------------------------------------------------------
#
# A2A 1.0 section 8.4: a card carries JWS signatures (RFC 7515) over its RFC 8785
# canonical form, with ``signatures`` left out and empty values removed. The
# card is signed with this computer's Seal key, the same Ed25519 key that signs
# its run receipts, so the ``kid`` is the receipt key id a receiver already
# pins. The signer may live in a keychain or a PKCS#11 token, so the JWS is
# built here from ``signer.sign`` rather than by a JOSE library that wants the
# private key.

CARD_SIGNATURE_ALG = "EdDSA"


def _b64url(data: bytes) -> str:
    import base64

    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    import base64

    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _required(fd: Any) -> bool:
    from google.api import field_behavior_pb2

    return (
        field_behavior_pb2.REQUIRED
        in fd.GetOptions().Extensions[field_behavior_pb2.field_behavior]
    )


def _present_value(fd: Any, value: Any) -> Any:
    """One fd value in proto JSON form, with presence rules applied inside."""
    import base64

    from google.protobuf.descriptor import FieldDescriptor

    if fd.message_type is not None:
        if fd.message_type.full_name.startswith("google.protobuf."):
            from google.protobuf.json_format import MessageToDict

            return MessageToDict(value)
        return _present_fields(value)
    if fd.type == FieldDescriptor.TYPE_ENUM:
        return fd.enum_type.values_by_number[value].name
    if fd.type == FieldDescriptor.TYPE_BYTES:
        return base64.b64encode(value).decode("ascii")
    if fd.type in (
        FieldDescriptor.TYPE_INT64,
        FieldDescriptor.TYPE_UINT64,
        FieldDescriptor.TYPE_SINT64,
        FieldDescriptor.TYPE_FIXED64,
        FieldDescriptor.TYPE_SFIXED64,
    ):
        return str(value)
    return value


def _present_fields(message: Any) -> dict[str, Any]:
    """A2A 1.0 section 8.4.1 rule 1 over a protobuf message.

    A REQUIRED fd is always present, even at its default. An optional
    fd with explicit presence is present when it was set, even to its
    default. Any other fd is present only when it differs from its default,
    and an empty repeated or map fd is omitted unless REQUIRED.
    """
    out: dict[str, Any] = {}
    for fd in message.DESCRIPTOR.fields:
        required = _required(fd)
        value = getattr(message, fd.name)
        if fd.message_type is not None and fd.message_type.GetOptions().map_entry:
            if not value and not required:
                continue
            inner = fd.message_type.fields_by_name["value"]
            out[fd.json_name] = {
                str(k): _present_value(inner, v) for k, v in value.items()
            }
        elif fd.is_repeated:
            if not value and not required:
                continue
            out[fd.json_name] = [_present_value(fd, v) for v in value]
        elif fd.has_presence:
            if not message.HasField(fd.name) and not required:
                continue
            out[fd.json_name] = _present_value(fd, value)
        else:
            if value == fd.default_value and not required:
                continue
            out[fd.json_name] = _present_value(fd, value)
    return out


def canonical_card_bytes(card: Any) -> bytes:
    """The bytes an Agent Card signature covers (A2A 1.0 section 8.4.1).

    ``card`` is an ``AgentCard`` message or its served JSON object. A JSON
    object is parsed into an ``AgentCard`` first, so a field the schema doesn't
    define raises ``ValueError`` instead of going unsigned. Field presence
    follows the proto's REQUIRED markers and explicit presence, then RFC 8785.
    The ``signatures`` field is excluded.
    """
    from a2a.types import AgentCard
    from openadapt_types.receipt import jcs

    if isinstance(card, dict):
        from google.protobuf.json_format import ParseDict, ParseError

        data = {k: v for k, v in card.items() if k != "signatures"}
        try:
            message = ParseDict(data, AgentCard())
        except ParseError as exc:
            raise ValueError(
                f"the Agent Card does not match the schema: {exc}"
            ) from None
    else:
        message = AgentCard()
        message.CopyFrom(card)
        message.ClearField("signatures")
    return jcs(_present_fields(message)).encode("utf-8")


def sign_agent_card(card: Any, signer: Any) -> Any:
    """Add a detached-payload JWS signature by ``signer`` (a Seal signer).

    The protected header names ``alg`` EdDSA and ``kid`` the Seal key id. The
    unprotected header carries the public key as a JWK for convenience only;
    a receiver trusts the key it pinned, never the one the card names.
    """
    from a2a.types import AgentCardSignature
    from google.protobuf import struct_pb2
    from google.protobuf.json_format import ParseDict

    header = {"alg": CARD_SIGNATURE_ALG, "kid": signer.key_id, "typ": "JOSE"}
    protected = _b64url(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{protected}.{_b64url(canonical_card_bytes(card))}".encode("ascii")
    signature = _b64url(signer.sign(signing_input))
    jwk = {"kty": "OKP", "crv": "Ed25519", "x": _b64url(signer.public_raw())}
    card.signatures.append(
        AgentCardSignature(
            protected=protected,
            signature=signature,
            header=ParseDict({"jwk": jwk}, struct_pb2.Struct()),
        )
    )
    return card


class CardSignatureError(ValueError):
    """An Agent Card has no signature by a key the receiver trusts."""


#: The only JOSE header parameters a card signature may carry. ``crit`` and
#: ``jku`` are refused: this verifier understands no extensions and trusts only
#: pinned keys. The unprotected header may carry the signer's ``jwk`` as a
#: convenience; it is never used to choose the key.
_PROTECTED_HEADER = frozenset({"alg", "kid", "typ"})
_UNPROTECTED_HEADER = frozenset({"jwk"})


def _card_header(item: Any) -> tuple[str, dict[str, Any]]:
    """Validate one signature's whole JOSE header (RFC 7515 section 5.2).

    Returns the protected header's encoded form and parsed object. Raises
    ``ValueError`` for an unknown or critical parameter, a name in both the
    protected and unprotected headers, or a wrong ``alg``, ``kid`` or ``typ``.
    """
    if not isinstance(item, dict) or set(item) - {"protected", "signature", "header"}:
        raise ValueError("signature entry has unknown fields")
    protected = item["protected"]
    if not isinstance(protected, str):
        raise ValueError("protected header is not a string")
    header = json.loads(_b64url_decode(protected))
    if not isinstance(header, dict) or set(header) - _PROTECTED_HEADER:
        raise ValueError("protected header has an unsupported parameter")
    if header.get("alg") != CARD_SIGNATURE_ALG:
        raise ValueError("unsupported alg")
    if not isinstance(header.get("kid"), str) or not header["kid"]:
        raise ValueError("kid is missing")
    if "typ" in header and header["typ"] != "JOSE":
        raise ValueError("unsupported typ")
    unprotected = item.get("header") or {}
    if not isinstance(unprotected, dict) or set(unprotected) - _UNPROTECTED_HEADER:
        raise ValueError("unprotected header has an unsupported parameter")
    if set(unprotected) & set(header):
        raise ValueError("a header parameter appears twice")
    return protected, header


def verify_agent_card(card: dict[str, Any], trusted: dict[str, bytes]) -> str:
    """Check ``card`` (the served JSON) against pinned Ed25519 public keys.

    ``trusted`` maps a key id to its raw 32-byte public key, for example from
    the receiver's handoff key registry. Returns the key id of the first valid
    signature. Raises :class:`CardSignatureError` when none is valid. Only
    ``EdDSA`` is accepted, and the key comes from ``trusted`` by ``kid``,
    never from the card's own ``jwk`` header. A signature whose JOSE header
    carries anything else (``crit``, ``jku``, a duplicated name) is skipped.
    """
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    signatures = card.get("signatures") or []
    if not isinstance(signatures, list) or not signatures:
        raise CardSignatureError("the Agent Card is not signed")
    try:
        payload = _b64url(canonical_card_bytes(card))
    except ValueError as exc:
        raise CardSignatureError(str(exc)) from None
    for item in signatures:
        try:
            protected, header = _card_header(item)
            raw = trusted.get(header["kid"])
            if raw is None:
                continue
            Ed25519PublicKey.from_public_bytes(raw).verify(
                _b64url_decode(str(item["signature"])),
                f"{protected}.{payload}".encode("ascii"),
            )
            return str(header["kid"])
        except (InvalidSignature, KeyError, TypeError, ValueError):
            continue
    raise CardSignatureError("no signature on the Agent Card is by a trusted key")


def card_signer(bridge: AgentBridge) -> Any:
    """The key that signs the card: the bridge's receipt key, else the Seal key.

    Raises when the configured key can't be opened; it never falls back to
    serving an unsigned card.
    """
    handoffs = getattr(bridge, "handoffs", None)
    if handoffs is not None:
        return handoffs.signer()
    from openadapt_flow.offline_seal import seal_home, signer_for

    return signer_for(seal_home())


# -- requests ---------------------------------------------------------------------


def _integral(value: Any) -> Any:
    """A data part stores numbers as doubles; restore whole numbers."""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, dict):
        return {k: _integral(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_integral(v) for v in value]
    return value


def parse_request(message: Any) -> tuple[str, dict[str, Any]]:
    """Map one A2A message to (tool, arguments). Raises BridgeError."""
    from google.protobuf.json_format import MessageToDict

    for part in message.parts:
        if part.HasField("raw") and part.media_type == MEDIA_TYPE:
            try:
                document = json.loads(part.raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                raise BridgeError("the handoff file part is not JSON") from None
            return VERIFY_SKILL, {"handoff": document}
    data = [
        _integral(MessageToDict(part.data))
        for part in message.parts
        if part.HasField("data")
    ]
    if len(data) != 1 or not isinstance(data[0], dict):
        raise BridgeError(
            'send one data part: {"skill": NAME, "inputs": {...}, "request_id": ID}, '
            '{"skill": "verify_handoff", "handoff": {...}}, or '
            '{"skill": "get_run", "run_id": ID}'
        )
    body = dict(data[0])
    skill = body.pop("skill", None)
    if not isinstance(skill, str) or not skill:
        if body.get("schema") == SCHEMA:
            return VERIFY_SKILL, {"handoff": body}
        raise BridgeError('the data part needs "skill"')
    if skill == VERIFY_SKILL:
        return VERIFY_SKILL, {"handoff": body.get("handoff")}
    if skill in ("get_run", "get_handoff", "list_workflows"):
        return skill, body
    if skill == "run_workflow":
        return "run_workflow", body
    # A workflow skill from the Agent Card is a run_workflow call.
    return "run_workflow", {"workflow": skill, **body}


def task_state_for(outcome: Optional[str]) -> str:
    """Only done is COMPLETED. needs_review waits for a person here."""
    if outcome == "done":
        return "TASK_STATE_COMPLETED"
    if outcome == "needs_review":
        return "TASK_STATE_INPUT_REQUIRED"
    if outcome == "running":
        return "TASK_STATE_WORKING"
    return "TASK_STATE_FAILED"


def _status_text(result: dict[str, Any]) -> str:
    outcome = result.get("outcome")
    text = str(result.get("what_happened") or outcome or "")
    if outcome == "needs_review":
        text += (
            " A person at the OpenAdapt computer decides. A message on this "
            "task only re-checks the run; it never approves it."
        )
    return text.strip()


class OpenAdaptExecutor:
    """An ``a2a`` AgentExecutor over one bridge (built lazily, see ``executor_class``)."""

    def __init__(self, bridge: AgentBridge, *, tck_scenarios: bool = False) -> None:
        self.bridge = bridge
        self.tck_scenarios = tck_scenarios
        #: A2A task id -> OpenAdapt run id, for re-checks on the same task.
        self.runs: dict[str, str] = {}

    async def _call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return await asyncio.to_thread(call_remote_tool, self.bridge, name, arguments)

    async def execute(self, context: Any, event_queue: Any) -> None:
        from a2a.helpers.proto_helpers import new_data_part, new_raw_part, new_text_part
        from a2a.server.tasks.task_updater import TaskUpdater
        from a2a.types import Task, TaskState, TaskStatus

        message = context.message
        task_id, context_id = context.task_id, context.context_id
        if message is None or not task_id or not context_id:
            return
        updater = TaskUpdater(event_queue, task_id, context_id)

        def say(text: str) -> Any:
            return updater.new_agent_message(parts=[new_text_part(text)])

        scenario = tck_scenario(message.message_id) if self.tck_scenarios else None
        if scenario is not None:
            await answer_tck_scenario(scenario, updater, event_queue)
            return

        if context.current_task is None:
            await event_queue.enqueue_event(
                Task(
                    id=task_id,
                    context_id=context_id,
                    status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
                    history=[message],
                )
            )
        try:
            if task_id in self.runs:
                # A follow-up on a run's task re-checks it. The message's
                # content is never read: it can't approve or change a run.
                tool, arguments = "get_run", {"run_id": self.runs[task_id]}
            else:
                tool, arguments = parse_request(message)
            if tool == VERIFY_SKILL:
                verdict = await self._call(tool, arguments)
                await updater.add_artifact(
                    [new_data_part(verdict, media_type="application/json")],
                    name="verdict",
                    extensions=[EXTENSION_URI],
                    last_chunk=True,
                )
                await updater.complete(
                    say(" ".join(verdict.get("signer_lines") or []) or "Verified.")
                )
                return
            await updater.start_work(say("Working."))
            if tool in ("list_workflows", "get_handoff"):
                result = await self._call(tool, arguments)
                await updater.add_artifact(
                    [new_data_part(result, media_type="application/json")],
                    name=tool,
                    last_chunk=True,
                )
                await updater.complete()
                return
            result = await self._call(tool, arguments)
            run_id = result.get("run_id")
            if isinstance(run_id, str):
                self.runs[task_id] = run_id
            waited = 0.0
            while result.get("outcome") == "running" and waited < MAX_TASK_SECONDS:
                await updater.update_status(
                    TaskState.TASK_STATE_WORKING, message=say(_status_text(result))
                )
                result = await self._call(
                    "get_run", {"run_id": run_id, "wait_seconds": _POLL_SECONDS}
                )
                waited += _POLL_SECONDS
            parts = [new_data_part(result, media_type="application/json")]
            if result.get("outcome") not in (None, "running") and isinstance(
                run_id, str
            ):
                try:
                    handoff = await self._call("get_handoff", {"run_id": run_id})
                except BridgeError as exc:
                    parts.append(new_text_part(f"No receipt attached: {exc}"))
                else:
                    parts.append(
                        new_raw_part(
                            json.dumps(handoff, sort_keys=True).encode("utf-8"),
                            media_type=MEDIA_TYPE,
                            filename=f"{run_id}.handoff.json",
                        )
                    )
            await updater.add_artifact(
                parts, name="run_result", extensions=[EXTENSION_URI], last_chunk=True
            )
            state = task_state_for(result.get("outcome"))
            text = say(_status_text(result))
            if state == "TASK_STATE_COMPLETED":
                await updater.complete(text)
            elif state == "TASK_STATE_INPUT_REQUIRED":
                await updater.requires_input(text)
            elif state == "TASK_STATE_WORKING":
                await updater.update_status(TaskState.TASK_STATE_WORKING, message=text)
            else:
                await updater.failed(text)
        except BridgeError as exc:
            await updater.failed(say(str(exc)))
        except Exception:
            _LOG.exception("A2A task failed inside the protected boundary")
            await updater.failed(
                say(
                    "Local tool execution failed safely. Inspect the protected "
                    "local logs before retrying."
                )
            )

    async def cancel(self, context: Any, event_queue: Any) -> None:
        from a2a.utils.errors import TaskNotCancelableError

        # A run in progress is never cancelled from here: stopping a write
        # half way is itself uncertain. The run stays as it is.
        raise TaskNotCancelableError(
            "OpenAdapt doesn't cancel a run over A2A; check it with get_run"
        )


# -- the A2A TCK's scripted scenarios (sandbox test runs only) ----------------------
#
# The official TCK (a2aproject/a2a-tck, docs/SUT_REQUIREMENTS.md) asks a server
# under test to answer messages whose messageId starts with a ``tck-`` prefix
# with scripted results (scenarios/core_operations.feature). These are the ones
# OpenAdapt's own skills can't answer. They run no workflow and touch no data,
# and they're served only with ``--a2a-tck-scenarios`` in sandbox mode.

#: Longest prefix first, so ``tck-artifact-file-url`` isn't read as ``-file``.
TCK_SCENARIOS = (
    "tck-artifact-file-url",
    "tck-artifact-file",
    "tck-artifact-text",
    "tck-artifact-data",
    "tck-message-response",
)


def tck_scenario(message_id: str) -> Optional[str]:
    return next((p for p in TCK_SCENARIOS if message_id.startswith(p)), None)


async def answer_tck_scenario(scenario: str, updater: Any, event_queue: Any) -> None:
    from a2a.types import Part
    from google.protobuf import json_format, struct_pb2

    if scenario == "tck-message-response":
        # A Message, not a Task: no task is created for this request.
        await event_queue.enqueue_event(
            updater.new_agent_message([Part(text="Direct message response")])
        )
        return
    if scenario == "tck-artifact-text":
        part = Part(text="Generated text content")
    elif scenario == "tck-artifact-file":
        part = Part(raw=b"tck", media_type="text/plain", filename="output.txt")
    elif scenario == "tck-artifact-file-url":
        part = Part(
            url="https://example.com/output.txt",
            media_type="text/plain",
            filename="output.txt",
        )
    else:
        part = Part(
            data=json_format.Parse('{"key": "value", "count": 42}', struct_pb2.Value())
        )
    await updater.add_artifact([part])
    await updater.complete()


def executor_class() -> type:
    from a2a.server.agent_execution.agent_executor import AgentExecutor

    return type("OpenAdaptAgentExecutor", (OpenAdaptExecutor, AgentExecutor), {})


# -- the HTTP app -------------------------------------------------------------------


#: HTTP+JSON media type (A2A 1.0.1 section 11.1). The SDK labels successful
#: REST responses with it but its error responses with application/json.
A2A_JSON_MEDIA_TYPE = b"application/a2a+json"


def _a2a_media_type(name: bytes, value: bytes) -> tuple[bytes, bytes]:
    """Relabel a REST response's ``application/json`` as the A2A media type."""
    if name.lower() == b"content-type":
        base, sep, params = value.partition(b";")
        if base.strip().lower() == b"application/json":
            return name, A2A_JSON_MEDIA_TYPE + sep + params
    return name, value


class GuardMiddleware:
    """Host check, no browser Origin, bearer token, the extensions header, and
    the A2A media type on HTTP+JSON responses."""

    def __init__(self, app: Any, config: A2AConfig) -> None:
        self.app = app
        self.config = config
        self.hosts = config.allowed_hosts()

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in scope["headers"]
        }
        problem = None
        if headers.get("host") not in self.hosts:
            problem = (421, "this server does not answer for that host")
        elif "origin" in headers:
            problem = (403, "browser requests are refused")
        elif self.config.token and scope["path"] != "/.well-known/agent-card.json":
            supplied = headers.get("authorization", "")
            expected = f"Bearer {self.config.token}"
            if not hmac.compare_digest(supplied.encode(), expected.encode()):
                problem = (401, "a bearer token is required")
        rest = scope["path"].startswith(REST_PATH)
        if problem is not None:
            body = json.dumps({"error": problem[1]}).encode()
            await send(
                {
                    "type": "http.response.start",
                    "status": problem[0],
                    "headers": [
                        (
                            b"content-type",
                            A2A_JSON_MEDIA_TYPE if rest else b"application/json",
                        ),
                        (b"content-length", str(len(body)).encode()),
                    ]
                    + ([(b"www-authenticate", b"Bearer")] if problem[0] == 401 else []),
                }
            )
            await send({"type": "http.response.body", "body": body})
            return
        requested = {
            item.strip()
            for item in headers.get("a2a-extensions", "").split(",")
            if item.strip()
        }

        async def send_with_extensions(message: Any) -> None:
            if message["type"] == "http.response.start":
                message = dict(message)
                headers = list(message.get("headers") or [])
                if rest:
                    headers = [_a2a_media_type(k, v) for k, v in headers]
                if EXTENSION_URI in requested:
                    headers.append((b"a2a-extensions", EXTENSION_URI.encode()))
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_with_extensions)


def build_app(bridge: AgentBridge, config: A2AConfig) -> Any:
    """The ASGI app: Agent Card, JSON-RPC and HTTP+JSON bindings.

    Both cards are signed with :func:`card_signer`'s key.
    """
    from a2a.server.request_handlers import DefaultRequestHandler
    from a2a.server.routes import (
        create_agent_card_routes,
        create_jsonrpc_routes,
        create_rest_routes,
    )
    from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore
    from starlette.applications import Starlette

    if config.tck_scenarios and not (
        getattr(bridge, "mode", None) == "sandbox"
        and getattr(bridge, "sandbox", None) is not None
        and getattr(bridge, "bundles_dir", None) is None
        and not getattr(bridge, "workflows", None)
    ):
        # The mode label alone is not enough: the bridge must be backed by
        # the sandbox and hold no operator workflows.
        raise ValueError(
            "--a2a-tck-scenarios needs --mode sandbox: scripted TCK answers are "
            "never served beside real workflows"
        )
    signer = card_signer(bridge)
    card = sign_agent_card(build_agent_card(bridge, config), signer)
    extended = (
        sign_agent_card(build_agent_card(bridge, config, extended=True), signer)
        if card.capabilities.extended_agent_card
        else None
    )
    handler = DefaultRequestHandler(
        agent_executor=executor_class()(bridge, tck_scenarios=config.tck_scenarios),
        task_store=InMemoryTaskStore(),
        agent_card=card,
        extended_agent_card=extended,
        # Refuse a part whose stated media type no skill takes
        # (ContentTypeNotSupportedError), as the spec requires.
        validate_input_modes=True,
    )
    routes = [
        # The card changes only when the server restarts with other bundles.
        *create_agent_card_routes(
            agent_card=card, cache_control="private, max-age=300"
        ),
        *create_jsonrpc_routes(request_handler=handler, rpc_url=JSONRPC_PATH),
        # Clients that join "/" to the interface URL post here.
        *create_jsonrpc_routes(request_handler=handler, rpc_url=JSONRPC_PATH + "/"),
        *create_rest_routes(request_handler=handler, path_prefix=REST_PATH),
    ]
    app = Starlette(routes=routes)
    return GuardMiddleware(app, config)


def read_token(path: Optional[str]) -> Optional[str]:
    if not path:
        return None
    token = Path(path).expanduser().read_text(encoding="utf-8").strip()
    if len(token) < 32:
        raise ValueError("the --a2a-token-file token must be at least 32 characters")
    return token


def serve(bridge: AgentBridge, config: A2AConfig) -> None:
    """Serve until interrupted."""
    import sys

    import uvicorn

    from openadapt_flow.offline_seal import LocalSealError

    try:
        app = build_app(bridge, config)
    except LocalSealError as exc:
        # Never serve an unsigned card in place of a signed one.
        raise SystemExit(
            f"openadapt-agent: the Agent Card can't be signed, so A2A was not "
            f"started: {exc}"
        ) from exc
    except ValueError as exc:
        raise SystemExit(f"openadapt-agent: {exc}") from exc
    print(
        f"openadapt-agent: serving over A2A at {config.base_url} (Agent Card "
        f"{config.base_url}/.well-known/agent-card.json, signed by "
        f"{card_signer(bridge).key_id}); "
        + ("bearer token required" if config.token else "loopback only"),
        file=sys.stderr,
    )
    uvicorn.run(
        app,
        host=config.host,
        port=config.port,
        log_level="warning",
        proxy_headers=False,
        server_header=False,
    )
