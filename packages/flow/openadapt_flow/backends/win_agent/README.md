# In-guest Windows agent (`win_agent`)

A tiny, self-contained HTTP server that runs **inside the Windows VM's
interactive desktop session (session 1)** and exposes exactly the endpoints
`WindowsBackend` calls. It is the piece that solves the **session-0 problem**:
`prlctl exec` (and any Windows service) runs as `NT AUTHORITY\SYSTEM` in
session 0, which is isolated from the logged-on desktop — a screenshot taken
there is blank and injected input goes nowhere. The agent must live in
session 1 so `mss`/`pyautogui`/`uiautomation` address the *real* desktop.

To let an AI agent record a task in a Windows app, possibly from another
computer, see
[Recording on Windows, RDP and Citrix](../../../docs/RECORDING_ON_WINDOWS_RDP_CITRIX.md).

## Contract

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/screenshot` | raw PNG bytes of the live desktop (`Content-Type: image/png`) |
| `POST` | `/input`, `/input/guarded`, `/uia/*`, `/context/identity` | bounded, schema-checked typed operations (the production path) |
| `POST` | `/execute_windows` | **Off by default** (`--allow-legacy-commands`). Accepts only the WAA command shape `import pyautogui; pyautogui.<input>(<literals>)` for an allow-listed set of input functions. The command is parsed with `ast` and dispatched from a fixed table; it is **never `exec()`'d**. Anything else is refused with HTTP 400 `unsupported_legacy_command`. |
| `GET` | `/health` | liveness + `active_console_session` (unauthenticated) |

Only the Python **standard library** is imported at load; `mss`/Pillow (for the
screenshot) and `pyautogui`/`uiautomation` (used by the input handlers) import
lazily. No Flask required in the guest.

Typing binds to the foreground window handle and process. The agent checks
that identity before and after each ASCII character or Unicode clipboard
paste. If it changes, delivery stops with `input_focus_changed`; the client
reports uncertain delivery because input may already be partial. When the
foreground cannot be read, the agent refuses before typing. Update the guest
agent to get these checks.

Key presses bind to the app last clicked, dragged from or acted on through UI
Automation. For a click or drag, that is the app under the pointer before the
button goes down; a drag binds to the app it starts in. If another process is
in front, the agent sends no key and answers `input_focus_not_target`. A dialog
of the same process is allowed. If either app cannot be identified, the agent
sends no key and answers `input_focus_unavailable`. Alt+Tab, Alt+Esc and
Windows-key chords are always sent, and clear the binding for keys and typing
until the next click, drag or action. A click that starts or switches to
another app, such as one on the taskbar, binds to the app that was clicked:
click in the new app before sending keys to it.

## Security (TLS in transit + loopback default + bearer token)

`/screenshot` returns a PNG of the live patient chart and the input routes drive
the desktop that shows it — both carry **PHI**. The agent never executes code
sent over the network. So:

- **TLS in transit (encrypt PHI on the wire).** The 2026 HIPAA Security Rule
  makes encryption in transit mandatory. Pass a per-run cert/key
  (`--certfile` / `--keyfile`, or `OAFLOW_AGENT_CERTFILE` /
  `OAFLOW_AGENT_KEYFILE`) and the listener serves **HTTPS**. The control plane
  mints the cert with `win_agent.tls.generate_self_signed_cert(...)`, provisions
  it into the guest, and hands the client the cert's SHA-256 **fingerprint**;
  the client **pins** it (`WindowsBackend(pin_fingerprint=...)`). A wrong or
  MITM cert is rejected at the handshake. Full trust model: `tls.py`, and
  [`docs/phi_in_transit.md`](../../../docs/phi_in_transit.md). Cert minting needs
  `cryptography` (control plane); the guest only needs stdlib `ssl`.
- **Default bind is `127.0.0.1`** — reachable only from inside the guest. Expose
  it to the Parallels host (`WindowsBackend` over the shared network) only with
  an explicit `--host 0.0.0.0`.
- **Bearer token (independent second factor).** Set `--token <secret>` or the
  `OAFLOW_AGENT_TOKEN` env var; then `/screenshot` and `/execute_windows` require
  `Authorization: Bearer <secret>` (constant-time compare) or return `401`.
  `WindowsBackend(server_url=..., auth_token=<secret>)` sends the header. TLS and
  the token are independent: TLS encrypts + proves server identity, the token
  authorizes the caller.

**Whenever you set `--host 0.0.0.0`: serve TLS (`--certfile`/`--keyfile`) AND set
a token.** The server refuses to start on any non-loopback address without a
token, and the client refuses plaintext to a non-loopback host by default
(`require_tls`), so there is no silent downgrade. `launch_agent()` mints a
per-run token when you don't pass one.

## Launching it in session 1

### A. From SYSTEM (`prlctl exec`) — programmatic, used by the harness
`openadapt_flow.backends.parallels_vm.ParallelsVM.launch_agent()` deploys
`server.py` into the guest and starts it via `scripts/desktop/session1_launch.py`
(`WTSQueryUserToken` → `CreateProcessAsUserW` with `lpDesktop=winsta0\default`),
then polls `/health`. This is what the opt-in e2e harness uses.

### B. At user logon — unattended VM
1. Copy this entire folder into the guest, e.g. `C:\oa\win_agent\`,
   including `server.py` and its `native_value.py` sibling. The programmatic
   single-file deployments name that same helper `win_agent_native_value.py`.
   The standalone server loads only these exact local sibling files and refuses
   missing or conflicting copies; it never falls back to an installed package.
   Client and agent must agree on the server-owned read contract (openadapt.native-value-read/v2) and helper proof v3 before value/preview reads.
2. Register a logon scheduled task **running as the interactive user** (not
   SYSTEM), highest privileges:

   ```bat
   schtasks /Create /TN OAFlowWinAgent /SC ONLOGON /RL HIGHEST ^
     /TR "C:\oa\win_agent\run_agent.bat" /F
   ```

   To expose it to the host with auth, set the vars first (persist them for the
   task's user with `setx OAFLOW_AGENT_HOST 0.0.0.0` /
   `setx OAFLOW_AGENT_TOKEN <secret>`), then create the task.
3. Log on (or `schtasks /Run /TN OAFlowWinAgent`). Confirm with
   `curl http://127.0.0.1:5000/health` inside the guest — `active_console_session`
   must be a real session id (not `-1`/`0`).

`run_agent.bat` honors `OAFLOW_AGENT_PY`, `OAFLOW_AGENT_HOST`,
`OAFLOW_AGENT_PORT`, `OAFLOW_AGENT_TOKEN`.

## Relationship to `scripts/desktop/waa_shim.py`
The original `waa_shim.py` (Flask) is kept only for the desktop benchmark's
`/uia` tree metric and two fixed benchmark tasks. It binds loopback by default,
accepts an optional bearer token, and no longer has an exec route. This package is the **hardened,
dependency-free, auth-capable** successor used by `launch_agent()` and the
snapshot-safe e2e; both speak the identical `WindowsBackend` contract.

### Unavailable form observations

The `window/form-fields` response has a closed `refusal` field. On success it
is null. On refusal, `window` is null, `fields` is empty, and the receipt gives
fixed stage/channel/reason codes with only the already-verified window handle,
process ID and traversal ordinal when known. It contains no names, values,
provider exception text or control representation. No diagnostic source read
runs after refusal, and reasons never select a fallback or retry. This receipt
is request-local observation metadata, not write permission or qualification.

The host client and guest server declare their understood read contract
independently. The historical server export `VALUE_READ_CONTRACT` is removed:
an older backend module mixed with a newer local server module fails import
before reading a control. Update the package coherently; server metadata never
upgrades the response parser of an older client.
