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
  Configure these signals in **Settings -> Call and meeting pause** (or via CLI `--call-presence-graph-env` / `--call-presence-zoom-env` in `openadapt-flow`).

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

## 4. Opt-in Background Observation (Shadow Mode)
Inside **Settings -> Shadow mode** (off by default, requires acknowledging the local consent notice):
- Optional **Background observation** observes structural interactions (app focus, clicks, non-text key categories; never raw typed passwords or window titles) while you work and surfaces repeated patterns as drafts.
- Can be scoped to a single host window (such as `WindowsApp` or `msrdc`), excludes password managers by default, auto-pauses during active calls, and erases its encrypted local ring buffer and key when paused/turned off or on exit.
