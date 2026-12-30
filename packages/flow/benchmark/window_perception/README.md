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
The hardened fixture supplies a real additional synthetic sample on demand and stamps the cutoff after action delivery/commit. Both use the same machine and alternating order with one discarded warmup
pair. Each trial has two action latencies. The second includes readback.
The five safety probes run separately from timing. They inject a modal,
takeover, movement, stale timestamp and out-of-order sequence. The baseline
fixture explicitly checks target and ordering for these injections since
the screenshot settle API alone has no such metadata.

## Historical exploratory results (before review hardening)

The fixture is 320×160 synthetic RGB, not physical macOS ScreenCaptureKit,
Citrix or RDP. It cannot establish production capture, codec, LLM decision,
or EHR input latency. Since review, the shared governed matcher again searches
all required scales (no near-perfect early exit), retains no globally cached
template pixels, and a quiet observation requires independent post-delivery
samples. Historical timing tables below predate those safety fixes; rerun the
benchmark with this head before quoting a new performance result. The
1080p ingest/locate microbenchmark is closer to full-window computational cost,
but its historical matcher speedup includes the removed heuristic and cache,
and is not a hardware or clinical workflow benchmark.

Tested c82a9271ff0391523769111a1838060e14023b74 on Linux x86-64,
Intel Xeon @ 2.30 GHz, four vCPUs, Python 3.12.16, Pillow 13.0.0, NumPy 2.6.0,
OpenCV 5.0.0.93. Cells show median / nearest-rank p95.

| Measure per successful trial | Screenshot | Events |
| --- | ---: | ---: |
| Action to verified observation, ms | 281.09 / 328.99 | 203.25 / 316.65 |
| Discovery, ms | 111.86 / 114.81 | 106.87 / 108.83 |
| Slow navigation, ms | 323.75 / 334.90 | 289.82 / 316.81 |
| Replay with independent readback, ms | 224.02 / 230.84 | 137.50 / 138.21 |
| End to end, ms | 659.56 / 684.10 | 534.95 / 563.69 |
| Local frames | 10 / 10 | 14 / 16 |
| Duplicate state samples | 6 / 6 | 10 / 12 |
| Redundant observations | 1 / 1 | 0 / 0 |
| Model decisions | 0 / 0 | 0 / 0 |
| Process CPU, ms | 46.49 / 51.23 | 29.29 / 32.30 |
| RSS, MiB | 123.00 / 123.08 | 122.89 / 123.59 |
| Retained frames before stop | 0 / 0 | 1 / 1 |

A duplicate is another capture of a screen state already sampled during
that trial. A redundant observation is a settled loading result sent back
to the caller for another wait. No LLM participated. CPU is process CPU
time including synthesis. RSS is sampled after each trial in a shared
process, so small differences cannot be attributed to the provider.
Retention counts the Flow provider slot before stop, excluding caller
images, transient copies and native queues. After stop the slot is empty.

Both paths passed 50/50 measured trials and the warmup pair. Both detected
50/50 of each fault, with zero missed destinations, incorrect readbacks or
false stops. Events reduced median action latency by 28%, end-to-end time
by 19%, and process CPU by 37%, while processing more local samples.

### Per-frame ingest and `locate()` across window sizes

Measured on the same machine across 20 iterations per resolution (comparing
1803ab2d before the slice-hash and in-memory matching optimizations against
c82a9271):

| Window size | Measure | Before (1803ab2d) | After (c82a9271) |
| --- | --- | ---: | ---: |
| 320×160 | Ingest / frame, ms | 1.32 | 0.40 |
| 320×160 | `locate()`, ms | 9.09 | 2.17 |
| 1280×720 | Ingest / frame, ms | 23.66 | 7.31 |
| 1280×720 | `locate()`, ms | 135.05 | 38.44 |
| 1920×1080 | Ingest / frame, ms | 52.84 | 17.97 |
| 1920×1080 | `locate()`, ms | 306.66 | 88.93 |

**Cold start and variability.** Warm the matcher on synthetic input before
starting a session so cold library imports do not consume the freshness
budget. On the same machine before c82a9271 (at 1803ab2d), `paired.py 50`
measured 546.24 / 579.32 ms end-to-end and 46.94 / 74.68 ms CPU for events
(reduced to 534.95 / 563.69 ms and 29.29 / 32.30 ms CPU in c82a9271). No
freshness or verification gate was relaxed. Treat these as exploratory
results. Hardware qualification and repeated cold-start testing remain open.

### Review-hardening smoke (local Intel Mac, 10 pairs)

With exhaustive scales restored, a post-delivery freshness cutoff and two
real post-cutoff quiet samples, the 320×160 synthetic fixture passed **10/10**
pairs and every injected stale/reordered/moved/takeover/modal case on both
paths. Median/p95 action latency was 268.56/330.69 ms (screenshot settle) and
262.57/311.58 ms (events); median end-to-end 643.82 vs 650.85 ms. This small
smoke was run alongside other local regression work and is **not** a controlled
re-estimate of the historical speedup. In particular, the slower static
replay path now waits for affirmative second-frame evidence rather than
assuming quietness; keep that safety requirement. Rebenchmark production-size
SCK/Citrix/RDP windows separately with repeated paired cold/warm measurements,
full destination/identity checks and independent readback.
