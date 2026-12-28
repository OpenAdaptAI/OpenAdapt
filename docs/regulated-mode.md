# Regulated local execution and case review

Use the launcher, Flow and Desktop builds that include regulated mode together.
A locked client refuses governed execution with an older engine. For a pilot,
install the privacy provider and its language model locally before use. Provision
the deployment, encryption and approvals required by the
[regulated execution profile](../packages/flow/docs/ENTERPRISE_ARCHITECTURE.md).

```sh
openadapt --regulated trust init
openadapt --regulated run BUNDLE --config DEPLOYMENT
```

The switch applies to one invocation. Set `OPENADAPT_REGULATED_MODE=1` to
include SDK calls and child processes. For managed devices, have IT deploy
an administrator-owned file containing `{"regulated": true}` and restrict write
access to the file and its directory.

| Platform | Lock file |
| --- | --- |
| Linux and macOS | `/etc/openadapt/regulated.json` |
| Windows | `%ProgramData%\OpenAdapt\regulated.json` |

A false environment setting cannot disable the lock. An unreadable, malformed
or ambiguous lock stops the command. `OPENADAPT_REGULATED_LOCK_PATH` can supply
a test file. The installed lock still applies.

## What changes

- Flow requires strict encryption at rest and text and image scrubbing.
  A governed run requires approval for each save. Resume requires an approved
  pause and retains the original regulated authorization. Use `run` for
  governed execution. The demo replay path is unavailable.
- Configure [a Seal key](../packages/flow/docs/OFFLINE_SEALS.md) with
  `OPENADAPT_SEAL_KEY` or initialize a local Ed25519 key with `openadapt trust init`.
  A bad override stops signing. Regulated SDK wrappers refuse digest-only
  receipts, including an explicit signing opt-out.
- Model endpoints must use loopback or HTTPS to a host named in
  `OPENADAPT_ALLOWED_MODEL_HOSTS`. Set a comma-separated list of exact hostnames
  for approved appliances. Existing model and data permissions still apply.
- Desktop uses local storage, BYOC and a disabled hosted runner. Remove S3
  settings before starting it. Telemetry, update checks and signup are off.
  Cloud sign-in, push and receipt publishing are blocked.

These controls cover OpenAdapt's local runtime. Use managed environment
settings and network controls for the appliance list, external programs,
browser traffic and other processes.

## Export one case

```sh
openadapt verify RUN_DIR
openadapt seal export RUN_DIR --out REVIEW_DIR --category case-review --pdf
python -m openadapt.reviewer_export verify REVIEW_DIR/reviewer-summary.html --key PUBLIC_KEY
```

Export checks the run's Seal or signed receipt against the current
`report.json`. If both are present, both must verify. Use `--keys FILE` to
pin a source key registry. If verification fails, export writes no files.

The export signs a separate summary. Use a generic category of up to 48
lowercase letters, digits, hyphens or underscores. Start with a letter.
Never use a name or record identifier.
The export refuses detected identifiers. Review the label before sharing.

Omit `--out` to write beside the run. Share only the reviewer files. Keep the
rest of the run private. Verify either the HTML or the JSON against a public
key obtained independently. Sample-app summaries use the separate demo key.

The optional PDF is a print copy. To prepare Chromium on a connected build
machine, run `python -m pip install playwright` and
`python -m playwright install chromium`. If printing fails, the command
returns a failure and keeps the signed JSON and HTML. Open the HTML and
print to Letter with browser headers and footers off.
