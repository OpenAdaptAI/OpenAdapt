# A second A2A implementation against `openadapt-agent serve --a2a`

The other tests of the A2A adapter use the Python `a2a-sdk`, which the server
is also built on. This check uses an implementation that shares no code with
OpenAdapt or the Python SDK:

- **Client.** The official A2A JavaScript SDK, `@a2a-js/sdk` (Apache-2.0).
- **Card signature.** Checked with `jose` (MIT) for the JWS and `canonicalize`
  (Apache-2.0) for RFC 8785. Neither the server nor the Python SDK uses them.

The exact versions are pinned in `package-lock.json`. Nothing is copied into
this repository; `npm ci` installs them.

## What it does

`run_interop.py` does the setup and starts the server, and then `interop.mjs`
runs the checks:

1. Party A, a second key, signs a run receipt and a handoff document.
2. The sandbox server starts with `--handoff-keys` pinning Party A's key as
   `customer_key`. The client pins the server's card key, which is the Seal
   key that signs this computer's receipts.
3. The client checks the card signature. It also checks that a card with a
   changed interface URL is refused, and so is a key it didn't pin.
4. Over JSON-RPC and again over HTTP+JSON, the client:
   - runs `add_triage_note` (sandbox, simulated engine);
   - sends Party A's handoff to `verify_handoff`;
   - sends the same handoff with one signature byte changed.

```bash
npm ci
python run_interop.py --out 2026-11-30
```

## Result (2026-11-30, `2026-11-30/evidence.json`)

| Check | JSON-RPC | HTTP+JSON |
|---|---|---|
| Card signed by the pinned key | yes | (same card) |
| Changed card refused, unpinned key refused | yes | (same card) |
| Section 8.4.1 worked example canonicalized as the spec gives it | yes | (no server) |
| Run completed with outcome `done` | yes | yes |
| Party A's handoff: integrity | `intact`, signer role `customer_key` | `intact`, signer role `customer_key` |
| Handoff with a changed signature | refused, `bad_signature` | refused, `bad_signature` |

The handoff's outcome is `UNKNOWN` because Party A's receipt comes from a
report with no read-back. The verdict copies the receipt's outcome and never
upgrades it.

## What it doesn't show

- **The run carries no receipt.** The sandbox run is simulated and goes
  through no Flow CLI process.
- **Both parties are on one computer.** Party A is a second key there, not
  another organisation's system. No handoff has yet gone to a real outside
  party.
