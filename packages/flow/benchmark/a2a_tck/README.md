# A2A TCK runs against `openadapt-agent serve --a2a`

These runs use the official A2A Technology Compatibility Kit
([a2aproject/a2a-tck](https://github.com/a2aproject/a2a-tck), Apache-2.0,
commit `5e6f37c2d38eb3d7684686243c34d365c83df49b`, 2026-11-18) against the
sandbox server.

- **Python.** The TCK declares Python 3.15. Its `grpcio` wheel crashed on
  3.15.0b3 (exit 139), so it ran on Python 3.14.9 with its own dependencies
  installed.
- **Transports.** The card declares only JSON-RPC and HTTP+JSON, so the gRPC
  tests were skipped.
- **Media type.** The TCK checks against specification 1.0.1
  (`--media-type-spec-version=1.0.1`).

## Latest run (2026-11-30)

```bash
openadapt-agent serve --a2a --a2a-port 9999 --sandbox-engine simulated --a2a-tck-scenarios
./run_tck.py --sut-host http://localhost:9999
```

These numbers come from `2026-11-30/compatibility.json` and
`2026-11-30/tck-run.log`:

| | |
|---|---|
| Automated checks | 121 passed, 0 failed, 142 skipped |
| Agent Card requirements | 6 passed, 0 failed, 3 skipped, 5 manual |
| MUST | 78.7% |
| SHOULD | 71.4% |
| MAY | 100% |
| Overall | 78.6% |

No automated check fails. The percentages are below 100% because the TCK
counts skipped, untested and manual requirements as not passed. Of the 115
MUST requirements, 59 pass, 33 are skipped, 16 are not tested and 7 need a
manual check. Most of the rest fall into these groups:

- **gRPC** (`GRPC-*`). The server doesn't serve gRPC.
- **Push notifications** (`PUSH-*`). The card says `pushNotifications: false`.
- **Cancel** (`CORE-CANCEL-*`). A run is never stopped part way through a
  write, so cancelling answers `TaskNotCancelableError`.
- **Authentication scenarios** (`AUTH-*`). The sandbox server listens on
  loopback with no token.
- **Manual checks.** Card signing (`CARD-SIGN-*`), TLS, and some client-side
  behaviour.

**What changed since 2026-11-21:**

- **Error media type (`HTTP_JSON-SVC-001`).** `a2a-sdk` 1.3.1 labels
  successful HTTP+JSON responses `application/a2a+json` but labels its error
  responses `application/json`. The server now relabels HTTP+JSON responses
  as `application/a2a+json`, as 1.0.1 recommends. JSON-RPC and the Agent Card
  keep `application/json`.
- **Scripted scenarios (`DM-ART-001`, `DM-MSG-001`, 10 tests).** The TCK asks
  the server under test to answer messages whose `messageId` starts with a
  `tck-` prefix with scripted results (its `docs/SUT_REQUIREMENTS.md` and
  `scenarios/core_operations.feature`). `--a2a-tck-scenarios` turns those
  answers on: a text, file, file-URL or data artifact, or a direct Message.
  The answers run no workflow and touch no data. The flag needs
  `--mode sandbox` and loopback, so a server that runs real workflows never
  serves them.
- **Agent Card signing.** The card is now signed with EdDSA by this
  computer's Seal key (see [A2A.md](../../docs/A2A.md#the-signed-agent-card)).
  The TCK leaves `CARD-SIGN-*` to manual checking. `test_handoff_e2e.py`
  verifies the signature with the `a2a-sdk` verifier.

## First run (2026-11-21)

```bash
openadapt-agent serve --a2a --a2a-port 9999 --sandbox-engine simulated
./run_tck.py --sut-host http://localhost:9999
```

These numbers come from `2026-11-21/compatibility.json`:

| | |
|---|---|
| Automated checks | 110 passed, 11 failed, 142 skipped |
| Agent Card | 9 of 11 passed, 0 failed (2 skipped) |
| MUST | 76.0% |
| SHOULD | 57.1% |
| MAY | 100% |
| Overall | 75.0% |

The 11 failures were the 10 scripted-scenario tests and the error media type,
both fixed in the latest run. Before two fixes in the pull request that added
the adapter, the TCK found two more failures:

- JSON-RPC posts to the interface URL plus `/`, which now has a route.
- `ContentTypeNotSupportedError` was not returned, which input-mode
  validation now handles.

The Agent Card also now sends `Cache-Control`.

**TLS.** The server listens on loopback over HTTP. Off loopback it needs a
bearer token, and TLS is the deployment's job.
