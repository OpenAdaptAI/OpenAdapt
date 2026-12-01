# Offline Seals and no-outbound mode

> **Older format.** Every run now writes a receipt, `receipt.json`; see
> [RECEIPTS.md](RECEIPTS.md). This page describes `seal.json`
> (`local-seal/v1`), which Flow still writes for one release and
> `openadapt verify` still checks, and the keys, public-log anchors and
> authorizations both formats share.

A Seal is a signed statement about one run. OpenAdapt Cloud can issue one
(see [`RECEIPTS.md`](RECEIPTS.md) and `attach-seal`), but that needs a
network connection. An offline Seal is signed by a key on the machine that ran
the work, so a site with no outbound traffic still gets a Seal for every run.

Offline Seals are on by default. Trusted timestamps are optional and batched.
Strict no-outbound mode is enforced in the process, not just documented.

## What happens on every run

`openadapt-flow run` and `openadapt-flow replay` with `--run-dir` write
`seal.json` next to `report.json` when the run ends. The on-prem queue
always passes `--run-dir`, so every queued run is sealed. Sealing never
changes the run's exit code and calls no model.

`seal.json` (`openadapt.local-seal/v1`) states:

| Field | Meaning |
|---|---|
| `subject_sha256` | SHA-256 of the exact bytes of `report.json` |
| `run_id`, `outcome` | Copied from the report. The outcome is never upgraded. |
| `issued_at` | UTC, to the second |
| `key_id`, `public_key` | The local key that signed it |
| `signature` | Ed25519 over the domain-separated canonical statement |

Unless you name a key (see [Customer-held keys](#customer-held-keys)), the
runner creates one on first use under `$OPENADAPT_SEAL_HOME/keys` (default
`~/.openadapt/seal`), mode 0600. Set `OPENADAPT_LOCAL_SEAL=off` to turn
sealing off.

An offline Seal is weaker evidence than one from an independent party: the
machine that ran the work also signed the statement. It shows the report has
not changed since it was sealed. It does not grade the run and grants no
authority.

A Seal is only written over a report with no session tokens or credentials
in it. Reports are redacted when they are written, and `local-seal run`
refuses a report that still holds one unless `--allow-unredacted` is passed.
For a run written before redaction existed, run
`openadapt-flow redact-report RUN_DIR`, then seal again. See
[`REPORT_REDACTION.md`](REPORT_REDACTION.md).

## Customer-held keys

In production, sign with a key you control instead of the key the runner
generates. Name it with `OPENADAPT_SEAL_KEY` (or `--key` on any
`local-seal` command):

| Source | Setting | Install |
|---|---|---|
| Key file you provide | `file:/etc/openadapt/seal-key.pem`, or `OPENADAPT_SEAL_KEY_FILE=/etc/openadapt/seal-key.pem` | Base package |
| OS keychain | `keychain:NAME` | `pip install 'openadapt-flow[keychain]'` |
| PKCS#11 token or HSM | `pkcs11:token=TOKEN;object=LABEL?module-path=/path/to/module.so` | `pip install 'openadapt-flow[pkcs11]'` |

- **Key file.** A PKCS#8 PEM Ed25519 private key. Only its owner may have
  access: mode 0600 or 0400. A file open to its group or to other users
  (0640, 0644) is refused. When you mount it as a Kubernetes secret, set
  `defaultMode: 0400`. An encrypted PEM opens
  with `OPENADAPT_SEAL_KEY_PASSPHRASE`.
- **OS keychain.** The key is stored through the `keyring` library: the
  macOS Keychain, the Windows Credential Manager (encrypted with DPAPI), or
  the Linux Secret Service. The key is read into memory to sign.
  `openadapt-flow local-seal key create --key keychain:NAME` creates a key
  there without writing it to disk.
- **PKCS#11.** The key stays on the token, which must support CKM_EDDSA
  (Ed25519). The module can also come from `OPENADAPT_SEAL_PKCS11_MODULE`.
  The PIN comes from `OPENADAPT_SEAL_PKCS11_PIN`, or from another variable
  named with `pin-source=env:VAR`. A PIN written in the URI is refused.
  Create the key with the token's own tools.

When a key is configured and can't be used (missing file, wrong passphrase,
locked keychain, wrong PIN, token unplugged), nothing is signed. The run
still finishes with its own exit code and prints `offline seal not written:
key_unavailable`. OpenAdapt never falls back to a generated key.

Every Seal records the signing key's `key_id`.

### Pinning and rotation

```bash
# Pin the configured key in the registry the verifier uses.
openadapt-flow local-seal key pin site-keys.json

# Rotate: create the new key, pin it, and sign with it from now on.
openadapt-flow local-seal key create --key file:/etc/openadapt/seal-key-2027.pem
openadapt-flow local-seal --key file:/etc/openadapt/seal-key-2027.pem key pin site-keys.json

# Revoke a key that may be compromised.
openadapt-flow local-seal key revoke site-keys.json seal-ed25519-0123456789abcdef
```

To rotate, leave the old key pinned and active, and stop signing with it.
Seals from both keys keep verifying.

Revoke a key only when it may be compromised. After `revoke`, every Seal
that key signed is refused with `revoked_key`, including Seals whose
`issued_at` is earlier than the revocation. `issued_at` is written by
whoever holds the key, so someone with a stolen key can backdate it. The
exception is a Seal with a transparency-log anchor that the log recorded
before `revoked_at` (see [Verify an anchor](#verify-an-anchor)). A
registry that lists one key ID twice is refused.

## Seal records and exports

```bash
openadapt-flow local-seal file export.csv --kind export   # writes export.csv.seal.json
openadapt-flow local-seal file record.json --kind record
```

## Verify

Verification trusts pinned keys only. The `public_key` inside a Seal is never
trusted on its own.
Without `--keys`, `verify` trusts only the configured Seal key and says so.

```bash
# On the site machine: print the public key for an auditor to pin.
openadapt-flow local-seal key > site-keys.json

# Anywhere: verify a run, or a file with its Seal.
openadapt-flow local-seal verify runs/job-0007 --keys site-keys.json
openadapt-flow local-seal verify export.csv --seal export.csv.seal.json --keys site-keys.json
```

A file that `verify`, `timestamp` or `anchor` can't use stops the command
with one line and exit code 2, never a traceback. That covers a missing or
empty file, text that isn't JSON, JSON with a repeated key, a key registry
in the wrong shape, and a web page saved in place of the file. For a web
page the line reads, for example, `site-keys.json is not JSON (it starts
with '<!DOCTYPE html>': it looks like a web page, check the URL)`. Exit
code 1 means the files were read and the Seal was refused.

`site-keys.json` has the same shape as the Cloud Seal key registry, so a key
can be marked `revoked` with a `revoked_at` time. Refusal reasons are closed:
`unsigned`, `malformed`, `subject_mismatch`, `unknown_key`, `revoked_key`,
`key_mismatch`, `bad_signature`, `ambiguous_key`.

If `attach-seal` later adds a Cloud receipt to `report.json`, the offline
Seal still verifies against `report.pre-seal.json`, which `attach-seal` keeps.
`verify` names the file the Seal matched, and adds a note when the match is
`report.pre-seal.json`: in that case `report.json` itself is not what was
sealed. `--strict` accepts only `report.json`.

A Seal file with a repeated JSON key (for example two `outcome` fields) is
`malformed`. Different JSON parsers would read it differently.

## Optional: anchor a Seal in a public transparency log

An offline Seal is signed on the machine that ran the work, so on its own it
is the site's statement about itself. Anchoring records the Seal in
[Sigstore Rekor](https://docs.sigstore.dev/logging/overview/), a public,
append-only transparency log that OpenAdapt does not run. Anyone can then
check that this exact Seal existed when the log recorded it and has not
changed since, without trusting the site's key or OpenAdapt.

Anchoring is off by default and runs only when a person asks for it:

```bash
openadapt-flow local-seal anchor runs/job-0007          # a run directory
openadapt-flow local-seal anchor export.csv.seal.json   # any Seal file
```

### What becomes public

Each anchor adds one `hashedrekord` entry to the public log. It holds:

- the SHA-512 digest of a short anchor statement: the Seal's SHA-256 and a
  random 32-byte nonce;
- the Seal key's public key;
- an Ed25519ph signature over that digest by the Seal's key;
- the time the log recorded it.

Nothing else is sent: no report, no field values, no screenshots, no run id,
no outcome. The nonce is generated for each Seal and kept only in the local
anchor file, so nobody can confirm a guessed report by hashing the guess and
looking it up. Anyone can see that one key anchored several Seals, and when,
because they share a public key. Log entries can't be deleted.

A deployment that handles health data turns anchoring on deliberately, after
deciding that a public record of "this key sealed something at this time" is
acceptable. Under strict no-outbound mode, `anchor` refuses with
`held_no_outbound` and sends nothing.

### The anchor file

`anchor` writes `seal.anchor.json` next to `seal.json` (or
`NAME.seal.anchor.json` next to `NAME.seal.json`). It holds the nonce and
the log's full answer: the entry UUID, the entry, the signed entry timestamp
and the inclusion proof with the log's signed checkpoint. `anchor` checks
that answer before writing the file. Running it again on an anchored Seal
changes nothing. If the connection drops before the answer arrives, run it
again: it re-sends the same digest and picks up the existing entry.

The Seal key signs the anchor. With a PKCS#11 key, the token signs with
CKM_EDDSA and the prehash flag. With a key file or keychain key, OpenAdapt
computes the Ed25519ph signature itself in pure Python, because the
`cryptography` library has no Ed25519ph. That code isn't constant time:
someone who can time many signatures closely on the same machine might learn
something about the key. Anchoring makes one signature per Seal, on demand.
Where that matters, use a PKCS#11 key.

### Verify an anchor

```bash
openadapt-flow local-seal verify runs/job-0007 --keys site-keys.json --require-anchor
```

`--require-anchor` checks, offline, from the stored file:

1. the Seal itself, against the pinned keys, and against `report.json` only
   (`--require-anchor` implies `--strict`);
2. that the anchored digest is the digest of this Seal with the stored nonce;
3. that the entry is signed by the same pinned key that verified the Seal;
4. the log's signed entry timestamp, against the log's public key;
5. the inclusion proof, from the entry up to the root in the log's signed
   checkpoint;
6. that the checkpoint's origin line and signature line name the pinned log,
   and that the entry ID starts with the checkpoint's tree ID.

A Seal from a revoked key passes only when the log recorded it before the
key's `revoked_at`. That uses the log's time, which the key's holder can't
change.

The log key for the public Sigstore instance is built in (log ID
`c0d23d6a…801d`, origin `rekor.sigstore.dev`). To pin another log, pass
`--log-key PEM`, `--log-url URL` and, when its checkpoints name another
origin than the URL's host, `--log-origin NAME`.

`--live` also fetches the entry from the log and compares it. It is optional
and needs network access. It fetches from `--log-url` (default the public
Rekor), never from a URL written in the anchor file. Offline verification
works in strict no-outbound mode.

Refusal reasons are closed: `anchor_missing`, `anchor_malformed`,
`anchor_mismatch`, `anchor_key_mismatch`, `anchor_bad_signature`,
`anchor_unknown_log`, `anchor_bad_timestamp`, `anchor_bad_inclusion`,
`anchor_bad_checkpoint`, `anchor_live_mismatch`, `anchor_live_unavailable`.
An anchor file in the wrong shape, at any field, is `anchor_malformed`.

Cloud Seals are unchanged and remain the hosted option.

## Run authorizations: who authorized the runs

A Seal names the machine key that sealed a run. A run authorization names
the person who authorized it. The scheme of the `authorizer` handle names
the identity provider. The provider built so far is `ssh-github`
(`github:<user>`): an Ed25519 SSH key the person publishes on GitHub.

The statement (`openadapt.run-authorization/v1`, `run-authorization.json`)
holds:

| Field | Meaning |
|---|---|
| `bundle_content_digest` | The compiled program the person authorizes |
| `scope.items` | The work items, a closed list of short labels: one or two lower-case letters and up to three digits (`r3`, `r4`). Never names or record numbers: `mrn12345` is refused. A Seal's `scope_item` must be one of them |
| `scope.profile` | The execution profile the runs must use, for example `standard` |
| `scope.seal_key_ids` | The Seal keys allowed to seal runs under it, and to anchor it |
| `scope.reusable` | `false` (the default): one run per item. `true`: many |
| `authorizer` | The person's public handle, `github:<user>` |
| `signer_fingerprint` | The `SHA256:` fingerprint of the SSH key that must sign it |
| `issued_at`, `nonce` | When, and 32 random bytes |

```bash
# 1. Write the statement; it names the key GitHub lists for the user.
openadapt-flow local-seal authorize create --out auth/ --bundle-digest <digest> \
    --item r3,r4,r5,r6 --profile standard --authorizer github:<user>

# 2. The person reviews what it allows, then signs with that key.
openadapt-flow local-seal authorize sign auth/run-authorization.json \
    --key ~/.ssh/id_ed25519 --bundle path/to/bundle

# 3. Seal each run under it, naming its item.
openadapt-flow local-seal run runs/r3 --authorization auth/ --item r3

# 4. Optional: anchor and timestamp the authorization.
openadapt-flow local-seal authorize anchor auth/
openadapt-flow local-seal timestamp auth/
```

`authorize create` reads `https://github.com/<user>.keys` once. It writes the
fingerprint of the user's Ed25519 key into the statement; when GitHub lists
several, pass `--signer-fingerprint`. It also keeps a copy of those keys as
`run-authorization.allowed_signers`, for `ssh-keygen -Y verify`.

`authorize sign` prints a plain-text summary of about 30 lines, then asks
`Sign this authorization? [y/N]`. The summary shows:

- the authorizer, the signing key, and whether the stored copy of the
  GitHub keys lists it (✓ or ✗);
- the program: its name, app, short bundle digest and step count;
- the qualification result from a `QUALIFICATION.md` next to the bundle,
  marked "not covered by its digest" unless the bundle digest covers that
  file;
- an outline: one line per section (compiled sections, or else one per
  field the steps fill), the consequential write and its record
  read-backs, and the stop rules;
- the scope, whether each item is one run only, and what the authorization
  does not allow;
- the statement's SHA-256 and path.

Control characters and terminal escape codes are removed from everything
it prints.

The bundle given with `--bundle` (default: `bundle/` next to the statement)
must have a recomputed content digest equal to `bundle_content_digest`, or
`sign` refuses before showing anything. It also refuses a key other than
the one the statement names. For a key missing from the stored copy, it
warns and asks you to type "yes".

On "y", it signs a private copy of exactly the bytes it showed: a 0600 file
in a new private folder, passed to `ssh-keygen` after `--`. It writes the
signature only if the statement on disk still has those bytes. It exits
non-zero if the new signature doesn't verify. `--dry-run` prints the
summary and signs nothing. Running `ssh-keygen -Y sign` yourself also
works.

`local-seal run --authorization` refuses to seal unless:

- the authorization's signature verifies;
- the run's report has the authorized bundle digest and profile;
- the item is in scope;
- the Seal key is in scope.

The Seal then records `authorization_sha256` (the SHA-256 of
`run-authorization.json`) and `scope_item`, signed by the Seal key. Seals
without an authorization don't have these fields and keep their exact
bytes. A Seal that was already written, for example by the run hook, is
re-signed only with `--replace-unanchored`, and only if it has never been
anchored.

Verify:

```bash
openadapt-flow local-seal authorize verify auth/ --live
openadapt-flow local-seal verify runs/r3 runs/r4 --keys site-keys.json --require-anchor --authorization auth/ --live
```

The verifier checks:

- the signature over the exact statement bytes, in the
  `openadapt-run-authorization` namespace, by the key `signer_fingerprint`
  names;
- that the Seal names this authorization and an item in its scope;
- that the run's profile, bundle digest and Seal key match the scope;
- for a single-use authorization, that no item is sealed twice among the
  runs given (`auth_item_reused`). Reuse is seen only among Seals verified
  together, in one `verify` or `profile` call. A Seal for the same item
  verified on its own, in a separate call, isn't detected;
- with `--require-anchor`, the authorization's anchor, made by a Seal key
  in its scope.

### Whose key it is

The signature proves that the key named in the statement signed it. It
proves nothing about who owns that key unless you check the key yourself:

- `--live` reads `https://github.com/<user>.keys` now. It fetches over
  HTTPS from github.com only, follows no redirects, ignores proxy settings,
  and refuses a key GitHub doesn't list (`auth_not_on_github`).
- `--allowed-signers FILE` checks against a file you pinned yourself.

Without either, the result reads "identity not verified (self-asserted
github:<user>)". The stored `run-authorization.allowed_signers` copy is
never used as proof: whoever wrote the statement can write that file too.
`local-seal profile` links an identity only when one of the two checks
passed.

### Before or after the run

The person can sign before the runs or after them. Either way the
authorization is valid, and the verifier states what can be shown. The
verifier reports `before_run` only when the authorization and the Seal are
both anchored and

> authorization's log time < the run's `started_at` ≤ the Seal's log time

- `before_run`: "Authorized by @user before this run".
- `after_run`: "Authorization signed by @user on <date>, after this run".
  This is reported for any other order with both anchors, including a
  `started_at` later than the Seal's own log time, which isn't believed.
- `not_anchored`: either anchor is missing, or the run states no start
  time.

Re-sealing a run under a later authorization never makes it `before_run`.
`started_at` is the runner's own record, inside the sealed report.

You can check the signature with OpenSSH alone (this proves the signature,
not the identity):

```bash
ssh-keygen -Y verify -f auth/run-authorization.allowed_signers -I github:<user> \
    -n openadapt-run-authorization -s auth/run-authorization.json.sig < auth/run-authorization.json
```

Refusal reasons:

- `auth_missing`, `auth_malformed` (including a repeated JSON key) and
  `auth_unsigned`;
- `auth_bad_signature`, `auth_signer_mismatch`, `auth_unknown_signer`,
  `auth_not_on_github` and `auth_live_unavailable`;
- `auth_not_referenced`, `auth_reference_mismatch`, `auth_scope_mismatch`,
  `auth_bundle_mismatch` and `auth_item_reused`.

## Operator profile

```bash
openadapt-flow local-seal profile runs/* --keys site-keys.json --authorization auth/
```

`profile` writes `operator-profile.json` (`openadapt.operator-profile/v1`),
keyed by Seal key ID. For each key it lists:

- the number of runs in each outcome. Verified, stopped before any effect,
  completed but unverified, and failed always appear, even at zero. Any
  other outcome appears under its own code.
- the apps and programs used: the report's app name, or else the first word
  of the program name;
- the first and last time the log recorded one of the key's Seals, and each
  Rekor log index;
- `run_list`: one line per counted Seal, so a reader can recount. Each line
  holds the Seal's SHA-256, its scope item, the outcome codes, app, program,
  issue time and Rekor entry.
- `linked_identity`, only when an authorization verifies with its key
  checked by `--live` or `--allowed-signers`, names this Seal key in its
  scope, and the Seals reference it. It names the handle, the identity
  provider (`ssh-github`), the SSH key fingerprint and what it was checked
  against.

Only Seals that verify against the pinned keys and have a valid anchor are
counted. The same Seal or Rekor entry given twice counts once. A second
Seal for an item under a single-use authorization isn't counted. The rest
appear under `excluded` as `unanchored`, `not_valid`, `duplicate` or
`item_reused`, without detail.

The profile holds no report content: no patient names, parameters, record
IDs, run IDs or folder names.

## Public Seals: a summary you can post

```bash
openadapt-flow local-seal public RUN_DIR             # writes RUN_DIR/public-seal.json
openadapt seal publish RUN_DIR                        # asks, then uploads it and prints a link
```

A run's `seal.json` signs its whole `report.json`, which stays on your
computer. `local-seal public` writes `public-seal.json`
(`openadapt.public-seal/v1`), which is safe to post. It has two parts:

- `card` (`openadapt.public-card/v1`): the outcome; each step's ok, how its
  target was found (`structural`, `template`, `template_global`, `geometry`,
  `ocr`, `grounder`, `api` or `none`) and its strongest passed check
  (`effect`, `postcondition`, `identity` or `none`); step, heal and model-call
  counts; the duration; whether the run saw outside network calls; required
  and confirmed identity, postcondition, effect and authorization checks;
  `synthetic-tutorial` or `production`; the Flow version; the program name
  or null; the hour the run started; and, with
  `--github LOGIN`, a claimed GitHub login. `report_sha256` is the private
  Seal's subject, so whoever holds the report can show that the card belongs
  to it.
- `seal`: an offline Seal with `subject_kind` `public-card` over the SHA-256
  of the card's canonical JSON, so every count is signed. Its `run_id` is
  `p-` and 16 hex characters of SHA-256(key ID + run ID). It carries the
  run's `authorization_sha256` and `scope_item` when the run has them.

The card is built from the report through an allow-list. It never holds
parameters, typed values, step intents, what the identity check read on
screen, URLs, screenshots, halt text, the run ID, the folder name or the
app's name (the report has no reliable app field). Stopped runs get a card
too.

A program name can be a person's name, so it is null on a real run unless you
pass `--names`. The synthetic tutorial's runs carry it by default
(`--no-names` leaves it out). A name that isn't 1-48 letters, digits, spaces,
dots, dashes or underscores is refused.

The file is at most 4,096 bytes of canonical JSON. The step strip lists
every step or none: when it would push the file over the limit (from about 45
steps, depending on the name), it is left empty and only the counts remain. The Seal must be signed
by the key that sealed the run. Rebuilding an unchanged card reuses the file
on disk, so its digest stays the same.

The file must be exactly the engine's canonical JSON (sorted keys, no
spaces, no byte-order mark), and every base64 value must be in its one
standard spelling. Other bytes for the same values are `malformed`, so Cloud's
TypeScript verifier and this one agree on every input; the golden vectors in
`tests/fixtures/public_seal/golden_vectors.json` pin that.

`openadapt seal publish` prints the exact card, then uploads nothing until you
say yes: at a y/N prompt
that defaults to No, or with `--yes` when there is no terminal. Under CI it
also needs `--allow-ci`. `--yes` skips the question, not the printed card. `--dry-run` writes the file and sends nothing. The
link is unguessable and unlisted, with one exception: a run on the sample app
(the tutorial) may also be listed in OpenAdapt Cloud's public receipt gallery.
Its question says so and takes a third answer, `p`, to publish without listing
it; `--no-gallery` does the same without a prompt, and the quickstart's
question offers `p` too. The delete token is saved to
`RUN_DIR/seal.publish.json` (mode 0600), and `openadapt seal unpublish
RUN_DIR` takes the Seal down. `openadapt seal verify <link>` fetches a hosted
Seal and checks its card digest, key ID and signature on your computer.

A public Seal shows that the key in it signed this card. It does not show who
holds the key, and nobody but the key holder watched the run.

## Optional: one RFC 3161 timestamp per record

A transparency-log anchor records when Rekor saw a record. An RFC 3161 token
from a timestamp authority is a second, independent time, signed by the
TSA's certificate. Sigstore's TSA (`timestamp.sigstore.dev`) is the default.

```bash
openadapt-flow local-seal timestamp runs/job-0007   # writes seal.tsr and seal.tsa.json
openadapt-flow local-seal timestamp auth/           # writes run-authorization.tsr and .tsa.json
openadapt-flow local-seal verify runs/job-0007 --keys site-keys.json --require-timestamp
```

Each request sends only a 32-byte SHA-256 imprint and a random nonce:

- for a Seal, `seal_sha256`;
- for a run authorization, SHA-256 of
  `canonical_json({"run_authorization_sha256", "signature_sha256"})`, which
  covers the statement and the signature together.

The token is stored in its standard binary form: DER, as returned by the
TSA, in `seal.tsr` next to `seal.json` (`run-authorization.tsr` for an
authorization). `openssl ts -reply -in seal.tsr -token_in -text` reads it.
A small JSON file beside it, `seal.tsa.json` (`openadapt.record-timestamp/v1`),
holds:

- the record's digest fields and `imprint_sha256`;
- `tsa`, the authority's URL;
- `tsr_file`, a bare file name beside the JSON;
- `tsr_sha256`, the SHA-256 of the `.tsr` bytes;
- `gen_time`. `timestamp` checks the token offline before writing it.
`--require-timestamp` checks it again, against the Sigstore TSA root shipped
with OpenAdapt, or the certificates you pass with `--tsa-cert`. Strict
no-outbound mode refuses to send. To cover many Seals with one token instead,
use batched timestamps.

## Optional: batched timestamps

Each new Seal is queued under `$OPENADAPT_SEAL_HOME/batch/pending`. Nothing
leaves the machine until a person submits a batch.

```bash
openadapt-flow local-seal batch     # fold the queue into one Merkle tree (local)
openadapt-flow local-seal submit    # one RFC 3161 request per batch root
openadapt-flow local-seal proof runs/job-0007/seal.json
```

The tree follows RFC 6962 (leaf `sha256(0x00 || seal)`, node
`sha256(0x01 || left || right)`). The batch file holds each Seal's inclusion
proof, and the root is itself sealed with the local key. `submit` sends only
the 32-byte root, so one request covers every run in the batch. Use
`local-seal proof` to show one Seal with its proof and root without revealing
the other Seals in the batch.

`submit` uses the RFC 3161 client from `openadapt_flow.countersign`
(Sigstore's TSA by default, or `--tsa-url`). A build without that module
reports `countersign_unavailable` and changes nothing.

## Strict no-outbound mode

```bash
export OPENADAPT_NO_OUTBOUND=1
export OPENADAPT_NO_OUTBOUND_LOG=/srv/openadapt/audit/outbound-blocked.jsonl
# Optional: the allow list (see below).
export OPENADAPT_NO_OUTBOUND_ALLOW_FILE=/srv/openadapt/no-outbound-allow.json
```

### The allow list

Nothing but this machine is reachable by default. Other machines on the LAN
are refused like any outside host. A deployment that drives an application
over a remote-desktop session allows that session's host, and nothing else,
by deriving it from the session profile:

```bash
export OPENADAPT_NO_OUTBOUND_ALLOW_FILE=/srv/openadapt/no-outbound-allow.json
openadapt-flow no-outbound allow derive /srv/openadapt/session.rdp
# added: 10.20.0.15/32 port 3389  (session host, from /srv/openadapt/session.rdp)
```

`derive` reads a Microsoft `.rdp` file (`full address`, `alternate full
address`, and `gatewayhostname` when a gateway is in use) or a FreeRDP
session file (JSON with a `target` object holding `host` and `port`, and an
optional `gateway` object). A host name is resolved once, when you run
`derive`, and the resulting addresses are stored. Public addresses are
refused. The command prints every address it added and where it came from.
The installer runs it for you when you pass the session profile (see
[`ON_PREM.md`](ON_PREM.md)).

To change the list by hand:

```bash
openadapt-flow no-outbound allow list          # every entry and its origin
openadapt-flow no-outbound allow add 10.20.0.40 --port 5432
openadapt-flow no-outbound allow remove 10.20.0.40
```

`OPENADAPT_NO_OUTBOUND_ALLOW` still works for a quick, unrecorded addition.
If `OPENADAPT_NO_OUTBOUND_ALLOW_FILE` names a file that is missing or holds a
public range, startup stops.

### What the hook does

`openadapt-flow` installs a Python audit hook before any command runs. Every
`connect`, `sendto` and name lookup in the process passes through it. Anything
not on this machine or in the allow list raises `OutboundBlocked` before a
packet is sent. Lookups for outside host names are refused too, because the
DNS query would carry the name off the machine. The hook cannot be removed
for the life of the process. The allow list refuses host names and public
ranges, and a bad allow list stops startup.

In this mode:

- `attach-seal` returns `no_outbound` without contacting Cloud.
- `local-seal anchor` refuses with `held_no_outbound` and sends nothing.
- `local-seal submit` holds each batch as `held_no_outbound` unless the
  timestamp authority declares itself local (`MAY_EGRESS = False`).
- Offline Seals and batches work as usual.
- Each refusal is one JSON line in `OPENADAPT_NO_OUTBOUND_LOG` (event, host,
  port, pid, time; never payload bytes).

### Child processes

In strict mode Flow starts a child process (`subprocess`, `os.exec*`,
`os.posix_spawn`, `os.spawn*`, `os.system`) when one of these holds:

- The child is a Python interpreter or the `openadapt-flow` command, and its
  environment keeps `OPENADAPT_NO_OUTBOUND`. Importing `openadapt_flow`
  installs the same hook in the child.
- The child is one of the local system tools the on-prem service runs (`ps`,
  `lsof`, `stat`, `sysctl`, `launchctl`, `pfctl`, `sw_vers`, `uname`).
- `OPENADAPT_NO_OUTBOUND_CHILDREN` names what contains every child at the
  kernel or site level: `pf`, `systemd-ipaddressdeny`, `windows-firewall`,
  `site-firewall` or `sandbox`. An unknown value stops startup.

Any other child raises `OutboundBlocked` before it starts, and the refusal is
logged like a refused connection. A run on the web backend (which starts a
browser) or the RDP backend (which starts FreeRDP) names its containment. The
on-prem service names `pf` itself when the macOS installer recorded its
firewall rules.

### The firewall and the audit

The site firewall is the network control; strict mode and the audit sit on
top of it. The on-prem service's outbound-traffic audit (`openadapt-flow
service egress-audit`, see [`ON_PREM.md`](ON_PREM.md)) samples the sockets of
the service's whole process tree from the operating system's socket table,
and the macOS `pf` rules apply to every process the service account runs.

`tests/test_no_outbound.py` runs each check in a fresh interpreter: public
connect, UDP send, DNS lookups and an HTTPS client call are refused and
logged; loopback and allow-listed LAN addresses still work, other LAN
addresses are refused; the hook stays on
after the environment changes; the CLI refuses `attach-seal`; `curl`, a
shell and `os.system` are refused while `ps` and a strict-mode Python child
start; and a named containment lets every child start.
