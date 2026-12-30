# Outside-VDI Automation, Local Models, and Background Discovery

OpenAdapt Desktop (`0.38.0+`) supports running desktop workflows strictly outside remote desktops (Microsoft Windows App for Windows 365 / Azure Virtual Desktop, `mstsc.exe`, Citrix Workspace, and Parallels Desktop) with nothing installed inside the remote VDI.

## 1. Outside-VDI target and human-takeover controls
**Not in the installers yet.** The presets, window detection, human takeover and call pause below need an OpenAdapt Flow newer than 4.3.0, the version the installers run. Until then the form shows each one as unavailable with the reason, and Desktop refuses to start a run while one is turned on. Human takeover and the microphone and camera check also work only on Windows. `openadapt_desktop/runtime_capabilities.py` decides this from the Flow that is installed.

When a person or a call stops a run before anything is saved, its card in **Needs you -> Review stops** offers to run the item again from the start. Continuing from the step where it stopped doesn't work in any Flow version yet.

To record a remote desktop, name its window by owner or title. Desktop refuses to record without one, because the recording would show the whole screen.

In OpenAdapt Desktop's target form (`RDP -> Local client window` or `Citrix`):
- **Remote desktop preset:** Choose `Microsoft Windows App`, `Windows Remote Desktop (mstsc)`, `Citrix Workspace`, or `Parallels Desktop`.
- **Detect open VDI windows:** Lists currently running local remote-desktop client windows and fills the exact owner and window title.
- **Session name:** A name for the remote session, kept with the workflow's settings. It doesn't change how a run works.
- **Instant human takeover (`human_yield`):** Suspends execution immediately when physical mouse or keyboard input is detected (ignoring synthetic injected events) or when `Ctrl+Alt+Pause` is pressed.
- **Auto-pause on active calls (`pause_on_call`):** Automatically pauses execution and background observation using configurable host and cloud signals:
  - **Host microphone and webcam:** Detects active local audio/video capture sessions (works with Teams, Zoom, Meet, and redirected VDI calls).
  - **Microsoft Graph presence (optional):** Checks signed-in Microsoft 365 / Teams presence (`InACall`, `InAMeeting`, `Presenting`) via an environment-variable token reference. Works even when Teams runs inside a remote desktop without host audio redirection.
  - **Zoom presence (optional):** Checks Zoom presence (`In_Meeting`, `On_A_Phone_Call`, `Presenting`) via an environment-variable token reference.
  - **Local visual call controls:** In-memory check for active call/hang-up UI cues inside the remote desktop window without storing screenshots or reading audio.
  - **Clear-hold window:** Keeps automation paused for a configurable hold period (default 15s) after a call ends before allowing resumption.
  Configure these signals in **Settings -> Call and meeting pause** (storing tokens directly in the local `0600` Desktop vault or referencing environment variables, or via CLI `--call-presence-graph-env` / `--call-presence-zoom-env` in `openadapt-flow`).

## 5. Start from a request (separate workspaces, cited drafts, matched workflow)
On the **Run it** screen, open **Start from a request**:
- **Kinds of work:** IT Support, Healthcare Intake, and Finance & Claims. Each is a data file of labels, fields, categories, scrubbing patterns and sample data. All three run through the same code.
- **Separate workspaces:** Each workspace (`<data_dir>/clients/<workspace_id>/`) has its own documents, drafts, saved rules and reports. A search never reads another workspace's documents. Switching workspaces clears the request, the draft and your edits. Add one with **+ New workspace**, and add a document with **+ Add runbook / SOP**.
- **One request input:** Paste text, or attach a PDF that has text in it, or a `.txt`, `.md` or `.eml` file up to 10 MB. OpenAdapt reads the file on this computer and doesn't keep a copy. It doesn't read scanned pages.
- **Analyze & match:** Drafts a reply and internal notes, cites the lines of your documents it used, and looks for a saved workflow. A badge says whether a model wrote the draft (**Model**) or a fixed template did (**Template fallback**).
- **Warnings:** Shows lines in the request that try to give instructions. When the workspace lists its domains, it also shows email addresses and sites outside them.
- **Approve draft text:** Saves the text, and a rule if you typed one, on this computer. It doesn't send anything or run anything. A saved rule is used in later drafts and internal notes and is kept out of replies. A draft can be approved once, in its own workspace, within 7 days.
- **Load into Run it:** Puts the matched workflow and your values in Run it as a proposal that expires and can be used once. If the request had warnings, you confirm that you read them before it can start. Each save still waits for your approval.

## 6. Receipt proof reports and shareable workflow packages
- **Receipt proof report:** Saves an HTML page and a JSON file in the workspace's `reports` folder and shows both paths. It counts runs started from that workspace's requests in one month, from the saved run records and Flow's reports. A run counts as verified only when those records say so and don't disagree. Approved drafts are counted separately and are never called runs. When a Flow report is missing, pauses are shown as not measured. The report holds no request text, record values or screenshots, and it isn't saved if a check finds personal data in it.
- **Allowlist-only Shareable Workflow Packages (`.openadapt-pkg.json`):** Exports strictly structural fields (step kinds, generic UI labels, declared inputs, approval gates, verification checks) without screenshots, recordings, user paths, or scripts. Imported packages always require a supervised dry run and preserve all approval gates.

## 2. Hardware-aware local model setup (Ollama / llama.cpp / BYO API)
In **Settings -> Request triage model** (or via CLI `openadapt-desktop local-models --json`):
- **Hardware detection:** Probes local RAM, free disk space on the Ollama model volume, Apple Silicon unified memory (without double-counting RAM + VRAM), and NVIDIA/AMD GPU VRAM.
- **Versioned model catalog:** Bundled in `local_model_catalog.json` with rollback-protected offline import (`import_model_catalog`) for air-gapped environments.
- **Current hardware tiers:**
  - **24 GB VRAM or 32 GB+ unified memory:** `muse-glimmer-1.5:30b` (~19 GB, Apache-2.0)
  - **48 GB+ RAM / unified memory:** `qwen4:35b-a3b` (~36.5 GB, Apache-2.0)
  - **12-16 GB VRAM or 16 GB+ RAM:** `gemma4:12b` (~8 GB) or `qwen3.5:9b` (~6.6 GB)
- **Explicit download consent:** OpenAdapt never downloads model weights silently. Clicking **Download and configure** shows the exact Ollama tag, download size, and license, checks disk space with 20% headroom, streams `/api/pull` with cancel/resume, verifies `/v1/models`, and only then updates configuration.
- **Privacy boundary:** `strict_local=True` refuses any non-loopback inference endpoint. When `strict_local=False` (remote BYO API), OpenAdapt always replaces emails, phone numbers, IPv4 addresses, Social Security numbers, card and account numbers, birth dates, record and member numbers, and names after a label such as `Patient:` before the call, and puts them back on this computer. This covers the request, document excerpts and saved rules. It doesn't find a name inside a sentence, so it is not de-identification.
- **Compiled GUI replay:** Always runs deterministically on CPU with 0 model calls.

## 3. How a request is matched to a workflow
- A local Ollama model or your own API key picks the saved workflow. Without a model, OpenAdapt matches by keywords. The screen says which one it used.
- It fills in the workflow's inputs from the request. You can change them before you load the workflow into Run it, which replaces the values that were there.
- Nothing runs until a person starts it in Run it.

## 4. Opt-in Continuous Discovery (Context Scope, Sensitivity Firewall & Vault Sign-In)
Inside **Settings -> Continuous discovery** (off by default at `L0_off`):
- **Context-scoped boundaries:** Matches exact approved work apps, enforces browser work profiles and approved site domains (so personal tabs and unlisted sites stay excluded), and enforces `allowlist_vdi_windows` with per-client isolation. Unapproved work sites are queued for 1-click approval; software never widens scope on its own.
- **Universal sensitivity firewall and vault-delegated sign-in:** Drops OS-marked password fields, secure desktops, incognito windows, browser `autocomplete` password/OTP/card fields, Luhn payment cards, API/SSH/JWT keys, private messaging, and banking/HR/medical portals before extraction. A workspace's kind of work can allow named portals for that work, such as a patient portal for Healthcare Intake. That applies only to a site a person already approved, and only to events recorded for that workspace. Background discovery doesn't record a workspace, so it still skips those portals. When a workflow hits a login screen, OpenAdapt pauses capture and hands sign-in off to 1Password, Bitwarden, Windows Credential Manager, macOS Keychain, Passkeys, SSO, or manual handoff without storing credentials.
- **Closed-schema structural log:** Processes UI structure in memory and writes only opaque keyed structural step IDs, client slugs, and same-client dataflow edges (`screen_a.ctrl_1 <- screen_b.ctrl_2`). Raw screenshots, keystroke logs, window titles, CLI commands, and field values are never written to disk; legacy pre-0.42.0 discovery logs are automatically purged on startup.
- **General-purpose mining and live VDI probe:** Mines variable-length (2 to 6 step) structural workflows across any desktop or web app without hardcoded label lists. The VDI capture check samples live pixels and honestly reports AVD/Windows 365 Screen Capture Protection or Citrix App Protection without bypassing it. Users can inspect or purge the local log at any time.

## 5. Vault-Delegated Sign-In and Workflow Continuity
Sign-in screens are preserved inline inside workflows as typed `auth_delegate` steps so the entire workflow (pre-login, sign-in, and post-login work) stays stored and repeatable without saving passwords:
- **Zero stored credentials:** Workflow files, recordings, and logs store only `(client_id, target_origin_or_host, provider, method, expected_account, expected_post_auth_screen_id)` and an optional non-secret vault reference (`op://`, `bw:`, `wincred:`, `keychain:`).
- **Already signed in fast-path:** If the right account and tenant are already signed in, OpenAdapt skips sign-in and continues immediately.
- **Native autofill and company SSO (browser/native apps):** Triggers 1Password (`Ctrl+\` / `Cmd+\`), Bitwarden (`Ctrl+Shift+L` with expected-account check; disable Bitwarden auto-OTP clipboard copy), Passkeys, or Company SSO so password bytes never enter OpenAdapt.
- **Brokered vault CLI / OS store:** When a desktop or remote-desktop workflow requires reading from 1Password CLI (`op`), Bitwarden CLI (`bw`), Windows Credential Manager, or macOS Keychain, OpenAdapt requires an explicit `client_id` (never `"default"`), reads the password briefly into a `bytearray`, injects without clipboard or logging, zeros the buffer immediately in `finally`, and stops after a single failed attempt to avoid account lockout.
- **Outside-VDI and MFA boundaries:** A host password manager cannot cryptographically verify a website rendered as pixels inside a remote desktop. Unless verified sign-in binding or AVD WebAuthn redirection is configured, guest-VDI logins and interactive MFA/passkey challenges pause for the technician and automatically resume the remaining steps once the signed-in screen loads.
- **Provider readiness:** Use **Test sign-in provider** in **Settings -> Continuous discovery** to check whether a provider is `configured`, `tested_successfully`, or `needs_human_sign_in`.

- **Latest release downloads:** Windows, macOS, and Linux installers and checksums are published at https://github.com/OpenAdaptAI/OpenAdapt/releases/latest.
