# The A2A protocol adapter

`openadapt agent serve --a2a` serves compiled OpenAdapt programs to any agent
that speaks the [A2A (Agent2Agent) protocol](https://a2a-protocol.org/latest/specification/).
It implements A2A specification 1.0 through the official Python
[`a2a-sdk`](https://github.com/a2aproject/a2a-python) (1.3.1 or later,
Apache-2.0).

It is one transport for [agent-to-agent handoffs](HANDOFFS.md). The MCP,
HTTP and file transports need no extra package.

```bash
pip install 'openadapt[a2a]'        # or: pip install 'openadapt-flow[a2a]'
openadapt agent serve --bundles ./bundles --mode production --a2a
# Agent Card: http://127.0.0.1:8770/.well-known/agent-card.json
```

## What it serves

| A2A | OpenAdapt |
|---|---|
| Agent Card at `/.well-known/agent-card.json` | Built from the same public workflow list `list_workflows` returns. It never includes step text, recorded values or paths. |
| `signatures` | One JWS signature (`EdDSA`) by this computer's Seal key, the key that signs its run receipts. The extended card is signed too. See [The signed Agent Card](#the-signed-agent-card). |
| `supportedInterfaces` | `JSONRPC` at `/a2a/jsonrpc` and `HTTP+JSON` at `/a2a/rest`, protocol version 1.0. |
| One skill per workflow | Send a data part `{"skill": NAME, "inputs": {...}, "request_id": ID}`. |
| Skill `verify_handoff` | Send another agent's handoff and get the verdict ([HANDOFFS.md](HANDOFFS.md)). |
| `capabilities.extensions` | `https://openadapt.ai/extensions/handoff-receipt/v1`, not required ([HANDOFF_RECEIPTS.md](HANDOFF_RECEIPTS.md)). |
| Task artifact `run_result` | The run result (`outcome`, `safe_to_retry` unchanged), plus the `openadapt.handoff-document/v1` document with the run's signed receipt (`record/run/v1`) when Flow wrote one. Otherwise a text part says why no receipt is attached. |

Only outcome `done` is `TASK_STATE_COMPLETED`. `needs_review` is
`TASK_STATE_INPUT_REQUIRED`: a person at this computer decides. A message on
that task only re-checks the run; it never approves it. Every other outcome
is `TASK_STATE_FAILED`. Cancelling a task never stops a run part way through
a write; the server answers `TaskNotCancelableError`.

## The signed Agent Card

Both cards carry a signature as A2A 1.0 section 8.4 describes: a JWS
(RFC 7515) over the card's RFC 8785 canonical form, with `signatures` left
out.

- **Which fields are signed.** Section 8.4.1's presence rules decide. A
  REQUIRED field is always signed, even when empty (`"description": ""`,
  `"skills": []`). An optional field that was set is signed even at its
  default. Any other field at its default, and any empty list that isn't
  REQUIRED, is left out. The REQUIRED markers come from the A2A proto. A card
  field the schema doesn't define is refused, never left unsigned.
- **The header is checked whole.** A signature is accepted only when its
  protected header holds `alg` (EdDSA), `kid` and optionally `typ` (`JOSE`),
  and its unprotected header holds at most `jwk`. A `crit`, a `jku`, or a name
  in both headers fails the signature.

- **The key.** The card is signed with this computer's Seal key, the same
  Ed25519 key that signs its run receipts. The protected header is
  `{"alg": "EdDSA", "kid": "seal-ed25519-…", "typ": "JOSE"}`, and the `kid` is
  the key id in your handoff key registry. If you already pin this computer's
  receipt key, the same entry checks its card.
- **The `jwk` header is a convenience.** The unprotected header carries the
  public key as a JWK. Don't trust it. Trust the key you pinned, looked up by
  `kid`.
- **No key, no server.** If the configured Seal key can't be opened,
  `serve --a2a` doesn't start. It never serves an unsigned card instead.

Check a card with the official SDK (`pip install 'a2a-sdk[signing]'`):

```python
from a2a.utils.signing import create_signature_verifier

verify = create_signature_verifier(lambda kid, jku: pinned[kid], ["EdDSA"])
verify(card)  # raises InvalidSignaturesError unless a pinned key signed it
```

Or without PyJWT, from the served JSON:

```python
from openadapt_flow.agent.a2a_server import verify_agent_card

kid = verify_agent_card(card_json, {key_id: raw_public_key})
```

A valid card signature proves who published the card and that it hasn't
changed: its skills, its interface URLs and its security requirements. It
says nothing about any run. That is what the run's receipt is for.

## When a run has no receipt

Flow writes `receipt.json` after every `openadapt-flow run` and `replay`.
Two kinds of run have none:

- **Sandbox runs.** `--mode sandbox` runs on MockMed, a synthetic app, not
  through the Flow CLI. `get_handoff` refuses any result whose `mode` is
  `sandbox`, before it reads the run folder. A `record/run/v1` receipt has no
  field that marks a run as synthetic, and the receiver's key registry, not
  the signed statement, decides what a key means. A sandbox receipt signed
  with this computer's key would therefore read like proof about a real
  system. The result's `mode: "sandbox"` is the marker instead.
- **Runs with receipts off.** Runs with `OPENADAPT_RECEIPT=off`.

For these, `get_handoff` refuses, and the A2A artifact carries the run result
with a text part that says why, and no handoff.

Encrypted runs do have one. With `OPENADAPT_FLOW_AT_REST=strict` the run
folder is encrypted at rest, and the receipt is still written: `receipt.json`
stays plaintext beside the run, and the public card (`receipt.card.json`) is
sealed with it ([phi_at_rest.md](phi_at_rest.md), "Receipts"). `get_handoff`
reads `receipt.json` as it is. With `public`, it opens the card through the
run's sealed set, in memory. Either way it attaches the receipt only when the
receipt's signed `report.json` digest matches this run's own report, read
through the sealed set; a receipt from another run, even one signed by the
same key, is refused. That check needs the at-rest key, so without it
`get_handoff` refuses. It writes nothing. The signed statement is the same
as for a plaintext run of the same report.

Whether a run may carry a receipt at all is decided from its stored run
record: the record must be finished and name `attended` or `production` as
the mode it ran under. A runs folder reopened under another mode keeps each
run's original mode, and a record with no known mode gets no receipt.

## Same rules as MCP

A request over A2A goes through the same gate as the same request over MCP
(`openadapt_flow/agent/contract_call.py`). That gate applies:

- the tool's input schema;
- the task ledger;
- the server's mode (runs need `--mode production`);
- the request-id ledger, so the same `request_id` never writes twice;
- intake grants;
- Flow's fail-closed admission.

Only these calls exist over A2A: `list_workflows`, `run_workflow`, `get_run`,
`get_handoff` and `verify_handoff`. Attended decisions, admission decisions
and approval answers need a person in a confirmation form, so A2A doesn't
serve them. `--authoring`, `--guard`, `--verify`, `--teach`,
`--teach-browser` and `--allow-protected-export` stay on MCP stdio.

## Network

- **Loopback by default.** It listens on 127.0.0.1:8770 by default
  (`--a2a-host`, `--a2a-port`).
- **A token off loopback.** Any other address needs `--a2a-token-file FILE`,
  a bearer token of 32 or more characters that every request must carry.
  Off loopback, the public card lists only `verify_handoff`, and the
  workflows are in the authenticated extended card. Set `--a2a-public-url`
  to the address other agents use.
- **The A2A media type.** HTTP+JSON responses, errors included, are
  `application/a2a+json`, as specification 1.0.1 recommends. JSON-RPC and
  the Agent Card are `application/json`.
- **No browser requests.** A request with a browser `Origin` header, or a
  `Host` the server doesn't answer for, is refused. A web page can't reach
  the port, even through DNS rebinding.

## Tests

`packages/agent/tests/test_handoff_e2e.py` runs the official `a2a-sdk` client
against this server over HTTP on 127.0.0.1. A program run goes through the
governed runner with Flow's run process stubbed, and Flow's receipt writer
signs the report. The tests cover:

- the signed Agent Card: verified by `verify_agent_card` and by the
  `a2a-sdk` verifier, refused when changed, signed by an unpinned key, unsigned
  or relabelled to another algorithm, and no server when the key can't be
  opened;
- the receipt in the task artifact;
- a good handoff, verified;
- tampered, unknown-signer and re-stapled handoffs;
- the MCP gate's refusals, repeated over A2A;
- refusals of a browser `Origin` and a foreign `Host`;
- the token off loopback;
- a follow-up message that can't approve a run.

The same file covers the MCP tools.

The official A2A TCK was run against the sandbox server on 2026-11-30: 121
automated checks passed, 0 failed and 142 were skipped (gRPC, push
notifications, cancel and authentication scenarios the server doesn't offer).
The TCK leaves card signing to manual checking. For the details and the
earlier run, see [benchmark/a2a_tck](../benchmark/a2a_tck/README.md).

A second implementation was also run against the server. The official A2A
JavaScript SDK ran a workflow and sent another party's handoff to
`verify_handoff` over both bindings. It also checked the card signature with
`jose` and `canonicalize`, which share no code with OpenAdapt or the Python
SDK. Every check passed. See
[benchmark/a2a_interop](../benchmark/a2a_interop/README.md).

### Running the TCK

The TCK asks the server under test to answer messages whose `messageId`
starts with `tck-` with scripted results. `--a2a-tck-scenarios` turns those
answers on. They run no workflow and touch no data. The flag needs
`--mode sandbox` and loopback, so a server that runs real workflows never
serves them:

```bash
openadapt-agent serve --a2a --a2a-port 9999 --sandbox-engine simulated --a2a-tck-scenarios
```
