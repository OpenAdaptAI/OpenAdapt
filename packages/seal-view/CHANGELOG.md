# Changelog

## v0.1.0 (unreleased)

- `verifyReceipt` accepts a receipt's optional `job_binding` (the job digest,
  work item, attempt and worker kind) and refuses any other shape. The page's
  Summary tab shows "Job and worker" only after the receipt's check passes,
  read from the statement that verified: never while the check runs, when it
  fails or when it can't run, and the page's props don't carry it. New
  exports: `jobSummary`, `WORKER_KINDS`.
- `SealPage` given another receipt without remounting starts over: it loads and
  checks that receipt's own files, and never shows the previous run's verdict
  or job.
- What openadapt.ai's receipt page needs to render from the package
  unchanged (openadapt-web#591):
  - `host.onEvent(name, props)` tells the host of `verify_click` (`mode`
    `verify`, `restore` or `tamper`, with `tamper_id`) and `share_copied`.
    No analytics vendor or site event names are in the package.
  - `host.signerLabel` is the exact signer line once the signature verifies.
    The line names the reason a check failed (revoked key, changed receipt,
    changed report); a changed report never reads "Signed by", because the
    older seal's check stops at the report's digest before the key.
  - `data-testid="receipt-signer"` and `data-testid="receipt-demo"` sit
    beside `data-signer` and `data-changed`.
  - `SealMap` loads a receipt's archived program with `map.loadContext`,
    shown only when its folds name the program's digest; the inspector is a
    region inside `<main>`; the tour focusing the current step doesn't
    restart it; a display-only loop says so under the map.
  - `SealArt` redraws on a `theme` prop or a `class` change too, carries
    `data-seal-art`, and with an empty label is `aria-hidden`. Its CSS reads
    `--seal-label`, `--seal-hole` and `--seal-disc` when a host sets them.
  - `InspectorSealCard` renders from the inspector's observer with
    `flushSync`, says "Receipt step", "Also on this step" and "This is the
    step the receipt certifies", and has a light theme.
  - `SealEmblem` has a light theme on the shared `--oa-*` roles, as the
    site's host stylesheet drew it, so the site can drop that stylesheet.
  - `checkReceipt` takes a record/run/v1 receipt in `sealText` (the site's
    `checkRecord`), and fails closed on a required anchor or authorization
    it can't check. The receipt verifier exports `EVIDENCE_SCOPE_BASES`,
    `SCREEN_BASES`, `CHECK_LEVELS`, `OUTCOME_WORDS`, `levelForBasis` and
    `evidenceScopeOutcomeWord` (a port of `outcome_word` in
    `check_level.py`), and `recordChecksLine` words read-backs as "N of M
    record checks confirmed".
  - The viewer is 267,000 bytes; its budget is 270,336.

- The card words a `VERIFIED` receipt by its evidence scope's basis. A
  `post_save_screen` or `reopened_record` receipt reads "Saved and checked
  on screen", not "reading the record back found it there"; an older
  `SHOWN` receipt is labelled "older format". The viewer is 262,071 of its
  262,144 bytes (#2856).
- The receipt verifier accepts the bases `post_save_screen` (level 1),
  `reopened_record` (level 2) and `fresh_reload` (level 3), and `VERIFIED` at
  levels 1 to 4 with a basis, as the Python verifier does. An older `SHOWN`
  block still verifies; one that names a basis is refused.

- The receipt verifier refuses an `evidence_scope` the Python verifier
  refuses: a `null` block, `basis`, `read_back_at` or `recheck_window_s` set
  to `null`, and a `wire` without `protocols_parsed`. Before, it read those
  as absent and could say VERIFIED where Python said malformed. Six shared
  vectors in `packages/types` pin the answer.
- Every string a reader sees says "receipt", not "Seal". The verdict card
  always shows a signer line ("Signed by this computer", "Demo key: checks
  only in this demo" with `host.signer: 'demo'`, or "Not verified: unknown
  signer"), and marks a `local-seal/v1` file "older format". The package name
  is unchanged.
- "Tamper with it" is "Try changing it": one click flips the outcome in a
  copy of the report and checks the copy. The verdict card shows the from→to
  line, "The published files are unchanged; this was a copy in your browser",
  "Restore" and the other two changes inline. The separate tamper panel is
  gone; Verify always checks the originals.
- The map inspector's "Back to the Seal ↑" button and its scroll-and-pulse
  are gone: the split view keeps the receipt on screen. The landing card keeps
  one link, "Open the receipt →". Card and page buttons wrap inside their card
  from 320 to 1920 px.
- A step's screenshots, when a host shows them, carry `host.mediaNote`
  (default "From this computer's run folder: not part of the receipt, never
  uploaded"). A receipt never holds screenshots.

- The Seal page is one screen, like an app: the program map on the left
  (resizable, or the whole width), the Seal and verdict top right, and
  Summary, Steps, Evidence and Raw tabs bottom right; one column with the map
  as a tab below 900 px. The verdict stays in the top bar. The URL's fragment
  keeps the tab and the step. Light and dark themes from the shared `--oa-*`
  roles; the offline viewer inlines them. A failed read-back now says "not
  exactly 1" or "not equal" instead of the passing wording, and the report's
  digest says "not computed" when nothing was computed.

- `SealPage`: one run's Seal, drawn from its signed report (step ring, screen
  checks, read-backs, right-record checks and an iris drawn from the
  digests), checked in the browser (Ed25519 over the exact `report.json`),
  replayed over the step table and the program map, with a tamper demo. The
  host's own parts (links, footer, live checks, how files load) come in
  `host`.
- `SealArt`, `MiniIris`, `SealEmblem`, `SealMap` (the full program
  workbench, with a Seal card in its inspector: `InspectorSealCard`,
  `useInspectorHost`), `HashLine`, `OpenAdaptMark`; `sealOutcomeLine`.
- The checks: offline Seals (`openadapt.local-seal/v1`), run authorizations,
  Sigstore Rekor anchors and RFC 3161 timestamps, the same rules and refusal
  codes as `openadapt-flow local-seal verify`. A pure-JavaScript Ed25519
  check runs when WebCrypto has no Ed25519.
- `sealPageProps`: the page's props from a run's files as data, in the
  browser or in Node.
- `dist/seal-viewer.html`: the offline viewer, one HTML file with no network
  requests. The launcher ships it as `openadapt/seal_view/viewer.html`.
- Extracted from openadapt.ai's Seal page (OpenAdaptAI/openadapt-web#587,
  through 4da61c59).
