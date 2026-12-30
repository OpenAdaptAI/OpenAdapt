# VHS terminal recording for `openadapt drift` (60-90s)
Output examples/drift_demo/openadapt-drift-demo.gif

Set FontSize 16
Set Width 1200
Set Height 760
Set Theme "Catppuccin Mocha"
Set Padding 20
Set TypingSpeed 35ms

Type "# 1. OpenAdapt DriftBench: real dependency breakages + negative controls"
Enter
Sleep 1s
Type "python3 -m openadapt.cli drift list"
Enter
Sleep 3s

Type "# 2. Diagnose Pydantic 2.11.2 vs 2.12.5 digest regression (commit 5d795e7a) via Exa"
Enter
Sleep 1s
Type "python3 -m openadapt.cli drift diagnose --case pydantic-2.12-contract-digest --web --snapshot-as-of 2026-12-28"
Enter
Sleep 6s

Type "# 3. Verify locally on both Pydantic 2.11.2 and 2.12.5 (repro divergence + post-fix match)"
Enter
Sleep 1s
Type "python3 -m openadapt.cli drift verify --case pydantic-2.12-contract-digest"
Enter
Sleep 5s

Type "# 4. Negative control: internal Calc verifier audit must NOT blame LibreOffice upstream"
Enter
Sleep 1s
Type "python3 -m openadapt.cli drift diagnose --case calc-verifier-audit-control --web"
Enter
Sleep 4s

Type "# 5. Check exact Exa spend logged in local JSONL ledger"
Enter
Sleep 1s
Type "python3 -m openadapt.cli drift spend"
Enter
Sleep 3s
