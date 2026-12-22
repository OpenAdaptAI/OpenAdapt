## OpenAdapt Commons Submission

### Track
Mark one:
- [ ] **Track 1A**: Open-source app task (`cu.env/1.0` fixture + `verify.py`)
- [ ] **Track 1B**: Bring-Your-Own-License (BYOL) task kit (synthetic `s_0` + scrubbed Layer T recording + output `verify.py`)

### Submission Details
- **Submission directory:** `commons/submissions/<your-submission-name>/`
- **Target app:**
- **Related issue (if any):** `#`

### Local CI Gate Output
Paste the output of `python3 scripts/commons_ci_gate.py --submission <path>`:

```text
```

### Mandatory Legal, Privacy, and Quality Checks
Every box below must be checked before merge:

- [ ] **Synthetic data only:** All starting files, outputs, screenshots, text, and recordings use synthetic data created specifically for this submission.
- [ ] **Zero PII or employer data:** No personally identifiable information (names, personal emails, phone numbers, addresses, credentials, tokens) and no employer, customer, or production data appear anywhere in this PR.
- [ ] **License grant (MIT / Apache 2.0):** I authored this contribution or have the right to submit it under the MIT License (or Apache 2.0 where stated for starter assets), and I certify the [Developer Certificate of Origin (DCO) 1.1](https://developercertificate.org/).
- [ ] **No proprietary binaries:** Zero proprietary executables, installers, dynamic libraries, or commercial software binaries are included.
- [ ] **Local CI gate passed:** 10 consecutive clean resets passed and 1 planted wrong state was rejected.
