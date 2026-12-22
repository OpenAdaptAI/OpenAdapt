# OpenAdapt Commons

This directory holds starter kits, reference fixtures, and community task submissions for OpenAdapt Commons.

## Directory layout

- `commons/starters/`: copy-paste starter templates for each track:
  - [`track1a/`](starters/track1a/): open-source app task (`cu.env/1.0` + deterministic `verify.py`)
  - [`track1b/`](starters/track1b/): Bring-Your-Own-License (BYOL) task kit (synthetic `s_0`, scrubbed Layer T recording, output-file `verify.py`, zero proprietary binaries)
- `commons/fixtures/`: end-to-end verified reference fixtures checked on every PR:
  - [`track1a_sample_calc_budget/`](fixtures/track1a_sample_calc_budget/): working Track 1A LibreOffice Calc budget fixture + signed `cu/1.0` bundle
  - `funnel_metrics_sample_prs.json`: offline sample data for testing `scripts/commons_funnel_metrics.py`
- [`commons/submissions/`](submissions/README.md): place new community pull requests here (`commons/submissions/<your-slug>/`).

See the root [CONTRIBUTING.md](../CONTRIBUTING.md) for install commands, track rules, and local verification.
