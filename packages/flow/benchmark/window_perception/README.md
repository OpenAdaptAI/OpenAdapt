# Local window perception benchmark

Run `python benchmark/window_perception/paired.py 50` from packages/flow with
the editable Flow vision environment and psutil. Keep Python assertions
enabled. The fixture creates a temporary synthetic SQLite database. It has
no desktop access or model calls.

The fixture moves an unfamiliar control to a different location each trial.
Both paths use the same known triangular template to discover its position.
An action starts a 160–210 ms load with a small irrelevant patch updating
every 20 ms. The next screen has only pixels. Both paths locate the control
again, replay a second action, verify its destination and query the committed
value over a separate SQLite connection. Each destination has an explicit
pixel marker. A quiet loading screen cannot pass. This is a controlled
latency experiment with known anchors and a simulated save. It does not
measure open-ended reasoning, real codec behavior or workflow admission.

The baseline calls Flow's `wait_settled_result` with its default screenshot
interval and perceptual hash, retrying if still loading. The event source
blocks on a condition until a new synthetic frame is due. It supplies RGB
directly and uses a reviewed volatile rectangle and 100 ms quiet interval.
Both use the same machine and alternating order with one discarded warmup
pair. Each trial has two action latencies. The second includes readback.
The five safety probes run separately from timing. They inject a modal,
takeover, movement, stale timestamp and out-of-order sequence. The baseline
fixture explicitly checks target and ordering for these injections since
the screenshot settle API alone has no such metadata.

## Results

Tested 2687507b2b6610a16d3c6e6ee87e4bc2c42f2dea on Linux x86-64,
AMD EPYC 9V74, four CPU quota, Python 3.12.14, Pillow 13.0.0, NumPy 2.6.0,
OpenCV headless 5.1.0.95. Cells show median / nearest-rank p95.

| Measure per successful trial | Screenshot | Events |
| --- | ---: | ---: |
| Action to verified observation, ms | 319.45 / 386.37 | 227.12 / 338.22 |
| Discovery, ms | 117.61 / 147.75 | 109.74 / 127.73 |
| Slow navigation, ms | 332.45 / 480.81 | 300.69 / 443.16 |
| Replay with independent readback, ms | 218.67 / 344.14 | 137.31 / 144.88 |
| End to end, ms | 671.85 / 891.93 | 551.33 / 745.99 |
| Local frames | 9 / 10 | 14 / 16 |
| Duplicate state samples | 5 / 6 | 10 / 12 |
| Redundant observations | 0 / 1 | 0 / 0 |
| Model decisions | 0 / 0 | 0 / 0 |
| Process CPU, ms | 65.66 / 314.43 | 47.62 / 303.68 |
| RSS, MiB | 109.08 / 109.73 | 109.72 / 110.57 |
| Retained frames before stop | 0 / 0 | 1 / 1 |

A duplicate is another capture of a screen state already sampled during
that trial. A redundant observation is a settled loading result sent back
to the caller for another wait. No LLM participated. CPU is process CPU
time including synthesis. RSS is sampled after each trial in a shared
process, so small differences cannot be attributed to the provider.
Retention counts the Flow provider slot before stop, excluding caller
images, transient copies and native queues. After stop the slot is empty.

Both paths passed 50/50 measured trials. Both detected 50/50 of each
fault, with zero missed destinations, incorrect readbacks or false stops
in those measured trials. Events reduced median action latency by 29%
and end-to-end time by 18%, while processing more local samples.

**Cold start and variability.** The event warmup failed closed on an expired
observation after local matching. Warm the matcher on synthetic input
before starting the session. A prior 50-pair run on 22cba1f passed 50/50
baseline and 49/50 live. One measured live trial stopped with Lost.
That revision did not print the failing call site, so the cause remains
unknown. The diagnostic rerun added tracebacks and independent fault probes.
No freshness or verification gate changed. Treat these as exploratory
results. Hardware qualification and repeated cold-start testing remain open.
