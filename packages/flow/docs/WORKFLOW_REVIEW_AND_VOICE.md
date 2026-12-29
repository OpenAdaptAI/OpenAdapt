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
the request. A pack with `stop_at="pend"` admits a single Pend click and
cannot sign.

For a microphone shared with a copilot, pass exact process names to
`EnterpriseCallPauseController.from_env(exempt_processes=...)`. Supply a
`dictation_busy` callback that returns false when the keyboard is free.
The exemption leaves camera activity and other call signals in force.
