# Track 1A Starter: Open-Source App Task (`cu.env/1.0`)

**Maturity tier:** `Fixture tested` — checks reset and verifier logic offline; does not launch the app yet. For an `App tested` example that writes a real `.ods` workbook and verifies it after a second-process reopen, see [`commons/fixtures/track1a_calc_app_tested/`](../../fixtures/track1a_calc_app_tested/).

Copy this folder to `commons/submissions/<your-task-slug>/` and replace the synthetic target and verifier with your open-source app task (LibreOffice Calc, LibreOffice Writer, GIMP, Inkscape, VS Code, Thunderbird, Odoo Community, or ERPNext).

## Required files

- `env.yaml` (`format: cu.env/1.0`, `maturity`, `seeds`, `max_steps`, `goal`)
- `fixture.py` (`TARGETS`, baseline `policy(obs, info)`, and `WRONG_ACTION` or `plant_wrong_state(target)`)
- `verify.py` (`VERIFIERS` returning `("verified", 1.0)` on exact goal and `("wrong_effect", 0.0)` otherwise)
- Optional `bundle/`: signed `cu/1.0` bundle whose `manifest.json` `task_id` matches `env.yaml` `id` or folder slug, verified automatically by `scripts/commons_ci_gate.py`

## Verify locally

```bash
uv run scripts/commons_ci_gate.py --submission commons/starters/track1a
```
