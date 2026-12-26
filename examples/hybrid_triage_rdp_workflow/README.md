# Hybrid Local/BYO Triage + Outside-VDI Compiled Replay

This example shows how to combine open-ended reasoning (using a **local Ollama / `llama.cpp` model** or a **BYO API key**) with OpenAdapt's deterministic, `$0/run` compiled workflow engine running strictly outside remote desktops (Microsoft Windows App for Windows 365 / AVD, `mstsc.exe`, or Citrix Workspace).

## Configuration

### Local Ollama (default, zero external network egress)
```bash
export OPENADAPT_TRIAGE_BASE_URL="http://127.0.0.1:11434/v1"
export OPENADAPT_TRIAGE_MODEL="llama3.2"
export OPENADAPT_TRIAGE_STRICT_LOCAL="1"
```

### Local `llama.cpp` server
```bash
export OPENADAPT_TRIAGE_BASE_URL="http://127.0.0.1:8080/v1"
export OPENADAPT_TRIAGE_MODEL="local-model"
export OPENADAPT_TRIAGE_STRICT_LOCAL="1"
```

### BYO Remote API Key (opt-in, scrubbed before egress)
```bash
export OPENADAPT_TRIAGE_BASE_URL="https://api.openai.com/v1"
export OPENADAPT_TRIAGE_MODEL="gpt-4o-mini"
export OPENADAPT_TRIAGE_API_KEY="sk-..."
export OPENADAPT_TRIAGE_STRICT_LOCAL="0"
```

## Run the offline synthetic demo
```bash
python examples/hybrid_triage_rdp_workflow/run_example.py
```
