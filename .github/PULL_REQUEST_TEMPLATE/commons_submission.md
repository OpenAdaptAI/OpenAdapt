## OpenAdapt Commons Submission

### Track
Mark one:
- [ ] **Track 1A**: Open-source app task (`cu.env/1.0` fixture + `verify.py`)
- [ ] **Track 1B**: Bring-Your-Own-License (BYOL) task kit (synthetic `s_0` + scrubbed Layer T recording + output `verify.py`)
- [ ] **Red-Team (`red-team`)**: Verifier break (`redteam.yaml` + `attack.py` + `hardened_verify.py` + `regression_test.py`)

### Maturity Tier
Mark one:
- [ ] **Fixture tested**: checks reset and verifier logic offline; does not launch the app yet
- [ ] **App tested**: drives a real app or document archive, saves, and verifies after a second-process reopen
- [ ] **Independently reproduced**: reproduced on a second machine with signed receipt

### Submission Details
- **Submission directory:** `commons/submissions/<your-submission-name>/`
- **Target app:**
- **Related issue (if any):** `#`

### Your Planted Mistake (required)
Answer both by hand, in your own words. One or two sentences each is enough. We do not merge a submission with either answer blank.

1. Which mistake did you plant?
2. Why would a real person or agent make it?

### Local CI Gate Output
Paste the output of `uv run scripts/commons_ci_gate.py --submission <path>`:

```text
```

### Mandatory Legal, Privacy, and Quality Checks
Every box below must be checked before merge:

- [ ] **Synthetic data only:** All starting files, outputs, screenshots, text, and recordings use synthetic data created specifically for this submission.
- [ ] **Zero PII or employer data:** No personally identifiable information (names, personal emails, phone numbers, addresses, credentials, tokens) and no employer, customer, or production data appear anywhere in this PR.
- [ ] **License grant (MIT / Apache 2.0):** I authored this contribution or have the right to submit it under the MIT License (or Apache 2.0 where stated for starter assets), and I certify the [Developer Certificate of Origin (DCO) 1.1](https://developercertificate.org/).
- [ ] **No proprietary binaries:** Zero proprietary executables, installers, dynamic libraries, or commercial software binaries are included.
- [ ] **Local CI gate passed:** Repeated-seed reset determinism and 10 consecutive clean resets passed, and planted wrong states were rejected (or Red-Team attack broke the unhardened verifier and passed the hardened verifier + regression test).
