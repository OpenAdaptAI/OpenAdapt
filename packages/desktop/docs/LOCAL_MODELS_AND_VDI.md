# Outside-VDI Automation, Local Models, and Background Discovery

OpenAdapt Desktop (`0.38.0+`) supports running desktop workflows strictly outside remote desktops (Microsoft Windows App for Windows 365 / Azure Virtual Desktop, `mstsc.exe`, Citrix Workspace, and Parallels Desktop) with nothing installed inside the remote VDI.

## 1. Outside-VDI target and human-takeover controls
In OpenAdapt Desktop's target form (`RDP -> Local client window` or `Citrix`):
- **Remote desktop preset:** Choose `Microsoft Windows App`, `Windows Remote Desktop (mstsc)`, `Citrix Workspace`, or `Parallels Desktop`.
- **Detect open VDI windows:** Lists currently running local remote-desktop client windows and fills the exact owner and window title.
- **Isolated VDI session ID:** Partitions workflow state, checkpoints, and hash-chained local audit logs per client VDI.
- **Instant human takeover (`human_yield`):** Suspends execution immediately when physical mouse or keyboard input is detected (ignoring synthetic injected events) or when `Ctrl+Alt+Pause` is pressed.
- **Auto-pause on active calls (`pause_on_call`):** Automatically pauses execution and background observation using configurable host and cloud signals:
  - **Host microphone and webcam:** Detects active local audio/video capture sessions (works with Teams, Zoom, Meet, and redirected VDI calls).
  - **Microsoft Graph presence (optional):** Checks signed-in Microsoft 365 / Teams presence (`InACall`, `InAMeeting`, `Presenting`) via an environment-variable token reference. Works even when Teams runs inside a remote desktop without host audio redirection.
  - **Zoom presence (optional):** Checks Zoom presence (`In_Meeting`, `On_A_Phone_Call`, `Presenting`) via an environment-variable token reference.
  - **Local visual call controls:** In-memory check for active call/hang-up UI cues inside the remote desktop window without storing screenshots or reading audio.
  - **Clear-hold window:** Keeps automation paused for a configurable hold period (default 15s) after a call ends before allowing resumption.
  Configure these signals in **Settings -> Call and meeting pause** (storing tokens directly in the local `0600` Desktop vault or referencing environment variables, or via CLI `--call-presence-graph-env` / `--call-presence-zoom-env` in `openadapt-flow`).

## 5. MSP Ticket Workbench (isolated per-client KB, cited drafting, edit learning)
On the **Run it** screen, open **Ticket workbench**:
- **Per-client workspace isolation:** Each client (`<data_dir>/clients/<client_id>/`) has its own isolated local KB folder, draft history, and edit-learning memory. Retrieval never crosses client boundaries.
- **Bundled Synthetic MSP Sandbox:** Click **Load synthetic MSP sandbox** to seed zero-PII IT runbooks (VPN timeout, M365 MFA reset, print spooler recovery) and sample tickets for immediate local testing.
- **Cited drafting and edit learning:** Searches the client's local runbooks with line-range citations, drafts a client reply and internal technical notes, flags prompt-injection patterns, and holds everything for human review. Clicking **Approve and learn** saves client-scoped preferences and tracks accepted/edited drafts and estimated minutes saved.

## 6. Zero-PHI Monthly Proof Reports and Shareable Workflow Packages
- **White-labeled MSP Monthly Proof Report:** Exports a self-contained HTML + JSON summary of aggregate verified runs, approval stops, call pauses, and hours saved with a subtle OpenAdapt verification footer. Blocks any PII or secret patterns before export.
- **Allowlist-only Shareable Workflow Packages (`.openadapt-pkg.json`):** Exports strictly structural fields (step kinds, generic UI labels, declared inputs, approval gates, verification checks) without screenshots, recordings, user paths, or scripts. Imported packages always require a supervised dry run and preserve all approval gates.

## 2. Hardware-aware local model setup (Ollama / llama.cpp / BYO API)
In **Settings -> Local model and BYO API (triage)** (or via CLI `openadapt-desktop local-models --json`):
- **Hardware detection:** Probes local RAM, free disk space on the Ollama model volume, Apple Silicon unified memory (without double-counting RAM + VRAM), and NVIDIA/AMD GPU VRAM.
- **Versioned model catalog:** Bundled in `local_model_catalog.json` with rollback-protected offline import (`import_model_catalog`) for air-gapped environments.
- **Current hardware tiers:**
  - **24 GB VRAM or 32 GB+ unified memory:** `muse-glimmer-1.5:30b` (~19 GB, Apache-2.0)
  - **48 GB+ RAM / unified memory:** `qwen4:35b-a3b` (~36.5 GB, Apache-2.0)
  - **12-16 GB VRAM or 16 GB+ RAM:** `gemma4:12b` (~8 GB) or `qwen3.5:9b` (~6.6 GB)
- **Explicit download consent:** OpenAdapt never downloads model weights silently. Clicking **Download and configure** shows the exact Ollama tag, download size, and license, checks disk space with 20% headroom, streams `/api/pull` with cancel/resume, verifies `/v1/models`, and only then updates configuration.
- **Privacy boundary:** `strict_local=True` refuses any non-loopback inference endpoint. When `strict_local=False` (remote BYO API) and `scrub_remote=True`, emails, phone numbers, and IPv4 addresses are scrubbed before egress and restored locally.
- **Compiled GUI replay:** Always runs deterministically on CPU with 0 model calls.

## 3. Auto-selecting workflows from incoming tickets
On the **Run it** screen, paste an incoming support ticket or request and click **Auto-select workflow**:
- Picks the matching saved workflow (via local Ollama/BYO model with deterministic keyword fallback).
- Pre-fills declared input parameters and switches to the matched workflow if needed (never merges fields into a mismatched workflow).
- Scans untrusted ticket text for prompt-injection patterns and displays a warning before anything runs.

## 4. Opt-in Continuous Discovery (Allowlist-First + RAM-Only Templates + Outside-VDI)
Inside **Settings -> Continuous discovery** (off by default at `L0_off`):
- **Allowlist-first scoping:** Watches only approved work apps, domains, and remote desktop windows; everything outside the allowlist is recorded only as `out_of_scope` with no app name, pixels, or text.
- **Sticky OS and visual secret vetoes:** Drops OS-marked password fields (`IsPassword` / `AXSecureTextField`), secure desktops, incognito windows, and VDI login/MFA/masked-dot screens (`•••••`) before extraction. Once a field is marked secret, it stays vetoed even if "Show password" is clicked.
- **RAM-only template compiler and closed writer:** Window titles, completed fields, and PowerShell/CLI commands are processed in memory into structural templates (`Ticket <TICKET_ID> - <SUBJECT> - ConnectWise`, `Unlock-ADAccount -Identity <ARG>`) and ephemeral per-session dataflow edges (`EntraID:AuthMethods.search_user <- ConnectWise:TicketDetail.open_ticket`). Raw screenshots, keystroke logs, and field values are never written to disk, and a closed-vocabulary writer blocks any PII or secret patterns before disk write.
- **Outside-VDI capture probe and motif mining:** Detects AVD/Windows 365 screen capture protection or Citrix App Protection (blank frames) honestly without bypassing it. When host capture is allowed, segments virtual screens and mines repeated workflows (`>= 3` occurrences) to propose a single confirming run. Users can inspect or purge the local JSONL log at any time.
