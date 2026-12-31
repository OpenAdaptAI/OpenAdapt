# Remote desktops, local models, requests and Discovery

This guide covers the parts of OpenAdapt Desktop that work around a remote
desktop session, incoming requests or a local model, and Discovery, which finds
work you repeat. It describes Desktop 0.45.0. It applies to any desktop or web
app. The examples come from IT support, healthcare and finance.

**Some features need a version of OpenAdapt Flow, the engine inside Desktop,
that is newer than 4.3.0:**

- finding open remote desktop windows, and the remote desktop presets
- checking whether a remote desktop window can be captured
- stopping a run when a person takes over
- pausing for calls

Desktop 0.45.0 runs Flow 4.3.0, so these don't work in its installers. Settings
and the target form show each one as unavailable, with the reason. Desktop
refuses to start a run while one of them is turned on.

## 1. Run a workflow in a remote desktop

Desktop can drive a remote session from your own computer, through the window
that shows it. You install nothing in the remote session.

In the target form, choose **RDP**, then a local client window, or **Citrix**.

- **Remote desktop preset:** Microsoft Windows App, Windows Remote Desktop
  (`mstsc`), Citrix Workspace or Parallels Desktop.
- **Detect open VDI windows:** lists the client windows open now, and fills in
  the app and window title.
- **Session name:** a name for the remote session, kept with the workflow's
  settings. It doesn't change how a run works.
- **Stop when a person takes over:** a run stops when you use the mouse or
  keyboard, or press `Ctrl+Alt+Pause`. It works on Windows only.

To record a remote desktop, name its window by owner or title. Desktop refuses
to record without one, because the recording would show the whole screen.

When a person or a call stops a run before anything is saved, its card in
**Needs you** offers to run the item again from the start. No Flow version can
continue from the step where it stopped.

### Pause during calls

**Settings > Call and meeting pause** sets which signals pause a run and
background observation:

- **Microphone and camera on this computer:** Windows only.
- **Microsoft Graph and Zoom presence:** optional. You supply the access token,
  or name the environment variable that holds it. These also work when the call
  runs inside the remote session.

Runs stay paused for 15 seconds after a call ends. You can change the time.

## 2. Use a local model for requests

**Settings > Request triage model** connects a model that reads requests.
Replaying a compiled workflow needs no model.

Desktop checks this computer's memory, graphics card and free disk space. It
suggests the highest-ranked model that fits, and you can choose another. Each
model needs at least one of these:

| Model | Graphics memory | Unified memory | Memory without a graphics card | Download |
| --- | --- | --- | --- | --- |
| `muse-glimmer-1.5:30b` | 22 GB | 32 GB | 48 GB | 19 GB |
| `qwen4:35b-a3b` | 40 GB | 48 GB | 48 GB | 36.5 GB |
| `gemma4:12b` | 12 GB | 16 GB | 16 GB | 8 GB |
| `qwen3.5:9b` | 8 GB | 16 GB | 12 GB | 6.6 GB |

A model that doesn't fit in graphics memory runs more slowly.

- **Downloads need your consent.** Desktop shows the model's name, size and
  license first, and checks for 20% spare disk space.
- **Local only by default.** Desktop refuses a model address that isn't on this
  computer until you turn that limit off.
- **Remote models:** before it sends text, Desktop always replaces email
  addresses, phone numbers, IPv4 addresses, Social Security numbers, card and
  account numbers, birth dates, record and member numbers, and names after a
  label such as `Patient:`. It puts them back on this computer. This covers the
  request, document excerpts and saved rules. It doesn't find a name inside a
  sentence, so it isn't de-identification.

## 3. Start from a request

On **Run it**, open **Start from a request**. Choose the kind of work: IT
support, healthcare intake, or finance and claims.

- **Workspaces:** each has its own documents, drafts, saved rules and reports. A
  search never reads another workspace's documents. Each kind of work has a
  sample workspace with made-up documents, so you can try it without real data.
- **Input:** paste text, or attach a `.txt`, `.md` or `.eml` file or a PDF that
  has text in it, up to 10 MB. Desktop reads the file on this computer and
  doesn't keep a copy. It doesn't read scanned pages.
- **Draft:** Desktop writes a reply and internal notes, cites the lines of your
  documents it used, and looks for a saved workflow. It says whether a model or a
  template wrote the draft. Without a model, it matches workflows by keywords.
- **Warnings:** Desktop shows lines that look like instructions aimed at the
  software. When the workspace lists its domains, it also shows email addresses
  and sites outside them.
- **Approve draft text:** saves the text, and a rule if you typed one, on this
  computer. It sends nothing and runs nothing. You can approve a draft once, in
  its own workspace, within 7 days.
- **Load into Run it:** puts the matched workflow and your values in Run it as a
  proposal that expires and works once. If the request had warnings, you confirm
  that you read them first. Nothing runs until a person starts it.

For example:

| Team | Request | Workflow |
| --- | --- | --- |
| IT support or managed service provider | "Reset MFA for a new phone" | Reset the sign-in method in the admin console, then update the ticket |
| Clinic | "Add this referral" | Enter the referral in the EHR, then check the saved record |
| Finance | "Approve this invoice" | Match the purchase order, then post the invoice in the ERP |

### Receipt proof report

**Receipt proof report** covers one workspace and one month. It saves a web page
and a JSON file in the workspace's `reports` folder and shows both paths.

- It counts the runs that started from that workspace's requests, from the saved
  run records and the reports Flow kept. Nobody can type a count in.
- A run counts as verified only when its saved record says OpenAdapt checked the
  result and no kept report disagrees. Runs whose records disagree are listed
  separately.
- Approved drafts are counted separately. They are never called runs.
- When a run's Flow report is missing, pauses are shown as not measured. The
  report doesn't estimate time saved.
- It holds counts and run references, with no request text, record values or
  screenshots. Desktop doesn't save it if a check finds personal data in it.
- An organization can leave out the OpenAdapt footer (section 5).

The report is a summary. For one run, use that run's receipt.

### Shared workflows

A **workflow package** (`.openadapt-pkg.json`) holds step types, generic labels,
input names, approvals and checks. It holds no screenshots, recordings or scripts.
Desktop refuses to export one when it finds personal data, a user folder or a key.
An imported package is marked as needing a supervised dry run, and keeps its
approvals.

## 4. Discovery: find work you repeat

Discovery is off until you turn it on in **Settings > Discovery**. Shadow mode
does the observing, so Shadow mode must be on too. Pausing Shadow mode pauses
Discovery. Resuming it, or restarting Desktop, starts Discovery again.

| Level | What is kept on this computer |
| --- | --- |
| 0: Off | Nothing |
| 1: Totals only | How many clicks, key presses and other actions happened in each approved app, per client, and how many were skipped and why. No steps and no order. |
| 2: Steps | Each step's app or site, client, kind of action, and coded names for the screen and control. Desktop looks for sequences that repeat. |

At Level 2, a repeated sequence appears in Settings with **Record this
workflow**. It's a pattern, not a workflow. Record it once so OpenAdapt can learn
and check the steps.

### What Discovery reads and keeps

- It reads the active window's title in memory while its level is 1 or 2. It uses
  the title to spot sign-in, private and other blocked screens. It never saves
  the title or gives it to Shadow mode.
- It never saves screenshots, typed characters or field values.
- The coded names use a key that exists only in memory. They change when Desktop
  restarts or you erase the data, so repeats are found only within one session.
- **Erase Discovery and Shadow data** deletes the steps, the totals, the pending
  list and Shadow mode's buffer, and makes new keys.

### What it may observe

Discovery and background observation see only the apps and remote desktop
windows you approve. Everything else is dropped before Shadow mode or Discovery
stores it. An app Discovery hasn't seen before goes on a pending list, where you
approve or exclude it.

Each approval from that list belongs to one client. Set **Client you're working
for** when you switch clients. Desktop can't tell by itself.

Always blocked, whatever is approved:

- password managers and the operating system's secure desktop
- password, one-time code and payment card fields
- API keys, access tokens and private keys
- private browser windows

Blocked until a person or the organization names the exact site: health
portals, banking, and HR and payroll sites. A clinic can approve
`mychart.clinic.example` for its own work. A wide entry such as
`*.clinic.example` doesn't open it. If the client you're working for has a
workspace under **Start from a request**, its kind of work must include the site
too: healthcare intake includes patient portals, and finance and claims includes
the main bank sites and Workday. IT support includes none of them.

A blocked or unapproved screen also ends the current sequence, so Discovery never
joins the steps before it to the steps after it.

### Limits

- **Browsers:** background observation can't see which site a browser shows. It
  skips browser steps, even on sites you approve. A page's title isn't accepted
  as proof of its site.
- **Windows:** Desktop reads the active app, its window title, clicks and kinds
  of key presses. Windows doesn't tell Desktop that a password field is active,
  so a sign-in screen is spotted by its title. Typed characters aren't kept
  either way.
- **macOS:** the same, with Accessibility and Input Monitoring permission.
  Window titles also need Screen Recording permission. Without it, titles are
  empty, and screens that only their title gives away aren't spotted. macOS does
  report an active password field, and Desktop drops those events.
- **Linux:** Desktop can't read the active app, so Discovery records nothing.
- **Remote desktops:** Desktop sees one window, not the apps inside it. Steps
  there have less detail.

**Check remote desktop capture** samples an approved, open remote desktop
window. If none is open, it says so and samples nothing else. A black window
usually means the administrator turned on screen capture protection, which
OpenAdapt doesn't bypass.

## 5. Your organization's policy

When this computer is signed in to OpenAdapt Cloud, your organization's policy
limits Discovery. It never adds anything:

- The lower of the two levels applies.
- An app, remote desktop window, site or sign-in method must be on both lists.
- The organization can turn on extra blocked categories.

Two more settings from the same policy:

- **OpenAdapt badge on proof reports:** when an admin turns it off, the report
  has no OpenAdapt footer.
- **Workspace isolation** and **Approved workflow packs:** Desktop reads these but
  doesn't act on them yet. It keeps workspaces apart in every mode, and all
  three kinds of work stay available.

An administrator can also place `org_scope_policy.json` in Desktop's data folder.
If both exist, both apply.

A policy that Desktop can't read turns Discovery off, and so does one it hasn't
received yet. The Discovery card then shows **Read-only: set by your
organization** and the reason.

**Discovery is off for an organization until an admin turns it on.** Signing in
to an organization that hasn't set a Discovery level turns Discovery off on this
computer.

## 6. Sign-in steps

OpenAdapt doesn't sign in for you. When Discovery at Level 2 meets a sign-in screen in an
approved app, it saves a marker with the client and the app or site. It doesn't
save the account, the password or the code.

When a sign-in step is run, Desktop:

1. Checks that the client and site match the step. If it can't tell where it is,
   it refuses.
2. Stops, and puts a card in **Needs you** that asks you to sign in yourself.
3. Reports that it's waiting for you, not that you're signed in.

Sign in with your password manager, passkey or company sign-in, check the
account, then answer the card. Your answer is recorded. It doesn't restart a
workflow: running these steps inside a workflow isn't supported, so continue the
work yourself or start the next workflow.

If the page already shows a signed-in account, Desktop compares it with the
account the step expects. A different account is refused.

**How you sign in** in Settings changes only the instructions on the card.
**Check sign-in method** looks for the 1Password or Bitwarden command line tool,
or the operating system's credential store. It never reads a password from them. For company
sign-in and passkeys there is nothing to test ahead of time.

## 7. Usage statistics

If you share usage statistics, Desktop also reports that Discovery started,
paused, resumed or was erased, its level, that an organization's policy applied
and how many settings it limited, and that a sign-in was handed to you with which
kind of method. The reports never include an app, a site, a client, an account or
a window title.

## Download

Installers and checksums for Windows, macOS and Linux are on the
[latest release page](https://github.com/OpenAdaptAI/OpenAdapt/releases/latest).
