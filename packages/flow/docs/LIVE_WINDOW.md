# Live window observation v1

Use the existing `observe` projection for DOM and accessibility trees. Keep page
quiescence, target resolution, guarded delivery and independent verification in
Flow. For a pixel-only step, a workstation host can additionally offer the
following local stdio tools. All take an empty object. The operator binds the
window before the server starts. No tool can select a surface, install a
classifier, change the policy, request pixels or restart a stopped session.

| Tool | Result |
| --- | --- |
| `observe_current` | Latest complete observation within its freshness bound (or latched modal) |
| `wait_for_change` | Next meaningful revision since the last live result |
| `wait_for_stable_state` | A ready observation after 100 ms without a meaningful change |
| `stop_observation` | Release capture, clear pixels and refuse further live input |

A response has `schema_version = openadapt.authoring.perception/v1`.
Status is `ready`, `loading`, `modal`, `timeout` or `stopped`. An unavailable
target is a tool error. Waits have a one-second budget. A modal interrupts
even a stable wait and latches capture closed. Stop and request human review.
A quiet interval alone cannot establish that a destination loaded.

Frame results include an opaque generation bound locally to the authorized
process, session and context, monotonic sequence and revision, capture and
expiry times in workstation monotonic seconds, completeness, viewport, scale,
per-session HMAC-SHA256 of the exact RGB bytes and an optional proposed control rectangle
in window pixels. A new complete sample may advance sequence without changing
revision. A remote client cannot compare workstation time to its own clock.
Keep these results inside the approved local trust boundary. No image,
title, process name, record key or model transport is in this protocol.

## Workstation integration

The opt-in is programmatic. An embedding application supplies these trusted,
bounded callbacks. They must work on the observer thread and the calling
thread. Marshal thread-affine operations to their owner.

* `host.authorized_window` is a Capture `TargetWindow` confirmed by the
  operator, including process creation time. `host.surface` is a frozen Flow
  `Surface(window_id, pid, process_start, session, context_epoch, bounds,
  scale, viewport)`. Use screen points for bounds and window pixels for
  viewport. Both rectangles use x, y, width, height. Use opaque epochs.
* `host.live_surface()` must independently check the current window, focus,
  geometry, scale, viewport, connection, record context, lock state, Stop and
  takeover. Return the actual current Surface or None on uncertainty. Latch
  invalidations even across a quick return to the original screen. Wire
  lock, reconnect, context and takeover notifications to the owning
  `LiveTools.stop()` (or `stream.stop()` for observation-only hosts). Never return a constant cached selection.
* `host.classify(image)` runs on each complete sample. Use cheap local
  structural signals or reviewed pixel anchors to distinguish a ready
  destination, loading and modal states. Raise on uncertainty. A window
  stream can miss transients and separate native dialogs. Keep independent
  dialog interception and workstation guards active.
* `host.check_input(obs, operation, args)` must re-resolve the intended node
  or point on that same pinned session and check independent identity,
  action preconditions, focus and applicable policy immediately before input.
  Return exactly True only if all pass. For discovery alone always return
  False. The existing backend must still guard the input edge. Never treat
  this advisory observation as an actuation lease.

Example for an existing local agent host with a pinned authoring session.

```python
from openadapt_capture.live_window import WindowFrames
from openadapt_flow.agent.authoring import AuthoringBridge
from openadapt_flow.agent.live import LiveTools
from openadapt_flow.agent.mcp import serve
from openadapt_flow.vision.live import LiveObservation


def serve_window(host, *, screenshot=False):
    source = WindowFrames(host.authorized_window, screenshot=screenshot)
    stream = LiveObservation(
        host.surface, source, guard=host.live_surface,
        classify=host.classify, contract=host.reviewed_mask,
    ).start()
    tools = LiveTools(stream, preflight=host.check_input,
                      template=host.local_anchor_png)
    try:
        serve(authoring=AuthoringBridge(host.pinned_session, live=tools))
    finally:
        # Stop serializes acknowledgement with any already-entered input.
        tools.stop()
```

Set the mask and template to None if unused. Warm up local grounding on
synthetic input before starting the stream. Cold library loading or slow
analysis can exceed the freshness budget. Discard expired proposals. Construct the macOS source on
the main thread. Use one bridge per local client. Screen sharing must stay
off. A human input pause, halt, stop-record or stdio disconnect ends capture.
Reauthorize with a new stream after pause or loss. Omit `live` entirely to
keep normal authoring behavior. No CLI flags, hosted tools, signed workflows,
receipt checks, approvals or reconciliation rules change.

A local client can call `observe` first, then use `observe_current` when no
structural control exists. After a separately permitted action call
`wait_for_change` and `wait_for_stable_state` as appropriate. Live tools
stamp the freshness cutoff after the backend delivery returns (even if an
exception makes delivery uncertain), and expose `changed_since_input`.
A queued input is bound to the revision observed at submission; a later
observation cannot change its target. A complete modal is latched even if its
classification outlasts the freshness budget or it was captured during
delivery. The original timestamp and expiry are retained. It is an
interruption, not fresh input evidence. A host preflight error (including
timeout) refuses the action without retry. The final locked evidence check
follows the host guard and is the input admission boundary on the backend
owner thread. Capture can still latch a modal during an entered action.
Queued inputs are refused after Stop; an entered input may finish before Stop
acknowledges. Do not treat Stop as undo. Check the expected
destination separately. A Save still needs independent readback. Never retry
a possibly delivered write on timeout.

In Python, `before = stream.wait()` gives a private cursor. Pass
`after=before, since=delivery_finished, quiet=0.1, timeout=2` to `stream.wait`
using a monotonic timestamp captured after delivery returns. A quiet result
requires independent matching post-cutoff samples separated by the quiet interval. Or iterate `stream.changes(before, timeout=2)`.
Consumers coalesce to the latest frame. Use `stream.locate(obs, template_png)`
for Flow template matching or `stream.inspect(obs, local_callback)` for trusted
local analysis on a copy. Crop in that callback, return proposals only, never
retain or transmit the image. Superseded results are rejected. Frame evidence is a per-session HMAC-SHA256 of the exact captured pixels, including masked regions; comparison masks do not change evidence. A deliberately opt-in remote-display comparison tolerance can ignore at most one LSB per unmasked channel against a fixed revision baseline, never the exact evidence or governed execution verification. Default is exact. The classifier
and local callback are trusted in-process code with no sandbox.

## Providers

| Platform | Selection | Limits |
| --- | --- | --- |
| macOS with ScreenCaptureKit and PyObjC | WindowFrames default | Persistent exact-window stream, cursor hidden, complete samples only. Idle cannot renew freshness. Static expiry is recoverable: on demand request a fresh complete sample from the same authorized window; no idle or reused timestamp renews freshness. Hardware validation pending. |
| macOS compatibility | Explicit screenshot=True | Existing exact-window provider chain, no desktop fallback |
| Windows | Explicit screenshot=True | Existing occlusion-checked window rectangle, requires a visible unobstructed target. No native streaming qualification. |
| Linux X11 | Explicit screenshot=True | XComposite and EWMH required. Tested on a private Xvfb server. Native Wayland refused. |
| Runner with an existing exact-window backend | Flow PinnedScreenshots(surface, host.grab_exact_png) | Host must revalidate the supplied surface at capture and return a fresh, complete local PNG. Never pass a desktop grabber. |
| RDP or Citrix | Select the authorized local client window as above | Host also binds remote connection and context. No remote protocol or codec assumption. |

The runner fallback needs Pillow and Flow, with Flow vision dependencies for
template grounding. It imports no Capture, recorder, keyhook, FFmpeg or UI.
Screenshot sources wait 100 ms between reads. All sources must bound native
calls and support close. A blocking external callback cannot be preempted by
Python. Flow retains one RGB frame by default for at most 500 ms of usable
freshness, with transient copies for processing. ScreenCaptureKit has its own
bounded native buffers. Stop drops references, without a secure-erasure
guarantee. Use a reviewed [remote frame contract](REMOTE_FRAME_CONTRACT.md)
for volatile animation areas. Protect identity, control and effect regions.
Only the comparison copy is masked. Cursor changes outside exclusions can
still wake subscribers.

See the [paired synthetic measurements](../benchmark/window_perception/README.md).
