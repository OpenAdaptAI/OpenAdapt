# Review a recording and offer a voice command

## Review the original steps

Call `propose_cleanup(recording)` from `openadapt_flow.compiler.distill`.
Each suggestion names the original event numbers. Inspect those events and
the frames on either side. A return to the starting screen can mean that
someone checked a record. A spoken correction is a reason to look again.

`distill_recording` keeps a detour that showed another screen and lists it
as `undone_detour`, even when its clicks have no label. It still removes
steps that showed nothing new, a replaced list choice and a refused save
that was corrected.

Use the original compilation for edits. For example, suppose the operator
entered a date, selected the field contents and entered the correct date.
After confirming that the first entry did not save anything, remove only
the first entry. Keep the selection so replay replaces any prefilled date.

```python
from openadapt_flow.compiler.patch import PruneStep, WorkflowPatch, apply_patch

patch = WorkflowPatch.for_workflow(
    original,
    (PruneStep(step_id="step_004"),),
    recording=recording,
)
candidate = apply_patch(original, patch, recording=recording)
```

The patch binds the workflow contract, any qualification revision and the
supplied recording files. Save it with `patch.model_dump_json()`. Read it
with `WorkflowPatch.model_validate_json(data)`. Keep patches outside the
recording directory. A change to the recording invalidates the patch.

This editor accepts linear workflows on one surface. It preserves step IDs
and returns an in-memory draft. Keep the original assets available. Review
the new action classifications and qualify the draft on a test copy before
promotion. An on-screen text check still needs independent evidence when
the policy requires a saved record to be read back.

## Review a learned program

A JIT draft keeps possible detours. Its `candidate["cleanup"]` lists
removable spans for review, using step IDs from the compiled recording.
Each proposal includes a digest of that recording. Inspect the frames,
the event sequence and the record snapshots. Keep any check that might
matter, including a visit to an Allergies tab.

If a named reviewer identifies a mistake, pass the complete proposal as
`approve_detour` to `jit.confirm_params`, with `confirm=True`. Only a
proposed agent span with unchanged record snapshots is eligible. The
patch linter still protects identity, alerts, guards and read-back steps.
An unlabelled click needs the reviewer's explicit decision. The recording
and the IDs of all remaining steps stay intact. Review the resulting
steps and run a new canary before admission.

## Test commit clicks on an isolated copy

The trusted harness can supply a
`openadapt_flow.runtime.test_copy.TestCopyApprovalGate` through
`QualifyHooks(test_copy_approval=gate)` or
`compile_agent(..., test_copy_approval=gate)`. It takes two local checks.

* `is_live_environment()` must return exactly `False` before reset, on
  opening the session and before each commit.
* `verify_isolated_copy(backend)` must verify the actual session against
  the isolated system the harness reset. Check the instance and its
  data store. A local address alone cannot establish isolation.

A reset hook must raise on failure and return `None` or `True` on success.
Each reset permits one Standard qualification case or one attended draft
canary. A changed or unreadable environment stops the save. Alert,
identity and read-back checks still run. The step records
`test_copy_approved` separately from human decisions. The gate cannot
approve a voice command, an API call, a certified replay or a cache hit.
Keep it out of live deployments. Live commit clicks require a person to
approve each save.

## Offer a local voice command

Build a pack from a currently qualified workflow and its trusted policy.
The generated phrases use the workflow name and typed inputs. Additional
phrases belong to the local catalog. A free-text input needs reviewed
choices before speech can fill it. The
[synthetic catalog](../tests/fixtures/synthetic_voice_catalog.json) shows
two example grammars. It contains no executable workflows.

```python
from openadapt_flow.voice_intent import VoiceBinding, build_voice_pack

pack = build_voice_pack(
    qualified,
    policy=policy,
    aliases=("compare the last {count} reports",),
)
binding = VoiceBinding(
    final_utterance,
    [pack],
    expected_patient_banner_hash=initial_banner_hash,
    read_banner=read_live_banner_hash,
)
intent = binding.pre_card()
```

Capture the expected hash from the open record before listening. Read the
live banner independently each time. Show the record, the card from
`pack.card` and the exact `intent.params` to the operator. For a refusal or
clarifying question, call `parse_voice_intent` before creating the binding.

Pass the binding to `Replayer(voice_binding=binding, ...)` and the same
parameters to `run`. The binding expires after 60 seconds. A changed record,
input or qualification stops the run. For writes, connect an `each_item`
approval gate to a human click on each save request. Speech cannot approve
the request. Voice cannot sign.

Declare inclusive `voice.minimum` and `voice.maximum` bounds on each
numeric `ParamSpec`. A parameter can declare `voice.stop_at` to name
the only permitted save control. All declarations must agree. The
workflow must have one write, a click whose observed labels match that
target exactly. Per-save commit controls require this metadata. Changing
the constraints invalidates the pack and requires fresh qualification.

For a microphone shared with a copilot, pass exact process names to
`EnterpriseCallPauseController.from_env(exempt_processes=...)`. Supply a
`dictation_busy` callback that returns false when the keyboard is free.
The exemption leaves camera activity and other call signals in force. While
an exempt app is listening, one other active signal is enough to pause. A
run started from the command line reads the names from
`OPENADAPT_VOICE_COPILOTS`, a JSON list of at most 32 names. Each name has
at most 128 printable characters and is never a path. A bad value exempts
nothing.

A program that starts runs can also set `OPENADAPT_CALL_SIGNALS`, a JSON
object with `host_audio_camera`, `graph_presence`, `zoom_presence`,
`pause_on_stale_required` (all booleans) and `clear_hold_s` (0 to 300). The
run then checks exactly those signals. The tokens stay in
`OPENADAPT_GRAPH_ACCESS_TOKEN` and `OPENADAPT_ZOOM_ACCESS_TOKEN`. With
`pause_on_stale_required`, a service that is turned on but can't be read
pauses the run. An invalid value stops the run before it starts. The command
line doesn't install the calendar or on-screen meeting checks.
