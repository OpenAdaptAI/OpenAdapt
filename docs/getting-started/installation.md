# Install OpenAdapt

> **Current product path.** The canonical documentation is at
> [docs.openadapt.ai](https://docs.openadapt.ai). This repository page keeps the
> launcher install contract close to the package that implements it.

Run the browser tutorial with one command. [uv](https://docs.astral.sh/uv/getting-started/installation/)
fetches Python 3.12 for the run, whatever Python your system has:

```bash
uvx --python 3.12 openadapt flow tutorial
```

## Install the launcher

To keep `openadapt` on your PATH, install it with uv:

```bash
uv tool install --python 3.12 openadapt
```

Or, on Python 3.11 to 3.14, install it with pip in a virtual
environment. On an Intel Mac, use Python 3.11 to 3.13: onnxruntime, which
the engine needs, has no Intel Mac build for Python 3.14. On Apple Silicon,
Python 3.14 needs macOS 14 or newer; on macOS 13, use Python 3.11 to 3.13.

```bash
python -m pip install --upgrade openadapt
openadapt doctor --backend web
openadapt flow tutorial
```

The launcher installs the compatible `openadapt-flow` engine. Do not install
the launcher and engine separately. On the first browser action, OpenAdapt asks
Playwright to download its matching Chromium build. The download needs network
access.

On Linux, `doctor` checks Chromium's system libraries before that download. If
it lists missing libraries, install them and run the check again:

```bash
python -m playwright install-deps chromium
openadapt doctor --backend web
```

If `doctor` lists `atomic` or `GL`, run
`sudo apt-get install -y libatomic1 libgl1` first on Debian or Ubuntu.
Playwright's command installs neither, and it cannot start without `libatomic`.

Playwright asks for administrator access when the package manager needs it.
Use the interpreter-specific command from `doctor` if an isolated tool runner
installed OpenAdapt.

The tutorial uses the bundled synthetic MockMed application. It records,
compiles, certifies, and replays one workflow. A separate read-only interface
verifies the saved record. The healthy result is `VERIFIED` under the Standard
profile with no model or Cloud call.

## Capability-specific installs

The base install includes the launcher, the Flow engine, and the Playwright
driver for the browser tutorial. OpenAdapt requests the Chromium download only
when a browser action needs it. Add the applicable capability for a native or
remote workflow:

```bash
python -m pip install 'openadapt[capture]'          # local human demonstration
python -m pip install 'openadapt[capture,windows]'  # Windows UI Automation
python -m pip install 'openadapt[capture,macos]'    # macOS Accessibility
python -m pip install 'openadapt[capture,linux]'    # Linux AT-SPI
python -m pip install 'openadapt[capture,rdp]'      # RDP transport
python -m pip install 'openadapt[privacy]'          # PII/PHI scrubbing
```

These extras install platform bindings. They do not certify an arbitrary
application. Qualify each workflow against its exact application, environment,
identity rules, and independent effect verifier.

## Verify the install

```bash
openadapt version
openadapt doctor --backend web
openadapt flow --help
```

For the visual authoring and review interface, install
[OpenAdapt Desktop](https://openadapt.ai/download).

## Development install

```bash
git clone https://github.com/OpenAdaptAI/OpenAdapt
cd OpenAdapt
python -m pip install -e '.[dev]'
```

The engine source is in
[`OpenAdaptAI/openadapt-flow`](https://github.com/OpenAdaptAI/OpenAdapt/tree/main/packages/flow).
Read its `CONTRIBUTING.md` before a package or release change.

## Next steps

- [Run the local tutorial](quickstart.md)
- [Read the canonical first-workflow guide](https://docs.openadapt.ai/get-started/)
- [Review current substrate evidence](https://docs.openadapt.ai/get-started/what-works-today/)
- [Read the CLI reference](https://docs.openadapt.ai/reference/cli/)
