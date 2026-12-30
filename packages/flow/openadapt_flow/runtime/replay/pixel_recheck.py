# mypy: disable-error-code="empty-body"
"""Pixel checks right before a pointer click.

``_check_regions``, ``_changed_regions`` and ``_pixel_recheck`` moved here from
``openadapt_flow.runtime.replayer.Replayer`` (docs/design/DECOMPOSITION.md).
The landing-zone methods look at the pixels under a point that a visual locator
proposed (:mod:`openadapt_flow.runtime.replay.landing_zone_witness`). Together
they cover every click the step's own action sends to such a point.
``_PointerChecksHost`` declares, for mypy only, what this code reads from the
Replayer it is mixed into.
"""

from __future__ import annotations

import io
from typing import TYPE_CHECKING, Any, Mapping, Optional, Union

import numpy as np

from openadapt_flow.ir import ActionKind, CheckToClickRecheck
from openadapt_flow.runtime.replay._shared import (
    _PIXEL_RECHECK_LEVEL,
    _PIXEL_RECHECK_MIN_PIXELS,
    _PIXEL_RECHECK_REOBSERVES,
)
from openadapt_flow.runtime.replay.landing_zone_witness import (
    REASON_TEXT,
    LandingZoneWitnessMode,
    clamp_region,
    verify_landing_zone,
)
from openadapt_flow.runtime.resolver import _is_text_label
from openadapt_flow.vision import imgops

if TYPE_CHECKING:
    from pathlib import Path

    from openadapt_flow.backend import Backend
    from openadapt_flow.ir import (
        Anchor,
        IdentityCheck,
        Region,
        Resolution,
        Step,
        StepResult,
        Workflow,
    )
    from openadapt_flow.runtime.authorization import RuntimeParamScalar

_CLICKS = (ActionKind.CLICK, ActionKind.DOUBLE_CLICK, ActionKind.RIGHT_CLICK)
#: Actions whose resolved point is clicked (TYPE and SELECT_OPTION focus it).
_POINTER_ACTIONS = (
    *_CLICKS,
    ActionKind.DRAG,
    ActionKind.TYPE,
    ActionKind.SELECT_OPTION,
)
#: The strip around the point that is read for a label: wider than the
#: witness's own crop, so a long label isn't cut.
_LABEL_REACH_X = 160
_LABEL_REACH_Y = 48


def _crop(png: bytes, region: Region) -> Optional[bytes]:
    """``region`` of a frame as PNG; None when unreadable or off screen."""
    frame = imgops.decode_bgr(png) if png else None
    if frame is None:
        return None
    where = clamp_region(region, int(frame.shape[1]), int(frame.shape[0]))
    if where is None:
        return None
    x, y, w, h = where
    return imgops.encode_png(frame[y : y + h, x : x + w])


def _click_centred(template_png: Optional[bytes], anchor: Anchor) -> Optional[bytes]:
    """The recorded crop trimmed so the recorded click is at its centre.

    The compiler's crop is off-centre when the click was near a screen edge or
    a neighbouring value was cut away.
    """
    if template_png is None:
        return None
    dx = int(anchor.click_point[0] - anchor.region[0])
    dy = int(anchor.click_point[1] - anchor.region[1])
    half_w = min(dx, int(anchor.region[2]) - dx)
    half_h = min(dy, int(anchor.region[3]) - dy)
    if half_w <= 0 or half_h <= 0:
        return None
    return _crop(template_png, (dx - half_w, dy - half_h, 2 * half_w, 2 * half_h))


class _PointerChecksHost:
    _active_delivery_region: Optional[Region]
    backend: Backend
    vision: Any

    def _asset_bytes(
        self, bundle_dir: Path, rel: str, *, workflow: Optional[Workflow] = None
    ) -> Optional[bytes]: ...
    def _cancel_guarded_coordinate(self) -> None: ...
    def _cancel_guarded_keyboard(self) -> None: ...

    _identity_gate_error: Any
    _requires_atomic_identity_pointer: Any
    _resolve_step: Any
    _step_needs_consequential_revalidation: Any
    _step_requires_remote_guarded_actuation: Any


if TYPE_CHECKING:
    _Base = _PointerChecksHost
else:
    _Base = object


class PointerChecks(_Base):
    """Check-to-click guard and landing-zone witness."""

    #: Class default, so a replayer built without ``__init__`` has it too.
    landing_zone_witness_mode: LandingZoneWitnessMode = "off"

    def _text_at(self, png: bytes, point: tuple[int, int]) -> str:
        """The text at ``point``, not merely near it.

        Keeps the lines whose box, padded by its own height sideways and half
        of it up and down, contains the point. A neighbouring control's label
        or the next table row is left out.
        """
        px, py = point
        frame = imgops.decode_bgr(png) if png else None
        if frame is None:
            return ""
        strip = clamp_region(
            (
                px - _LABEL_REACH_X,
                py - _LABEL_REACH_Y,
                2 * _LABEL_REACH_X,
                2 * _LABEL_REACH_Y,
            ),
            int(frame.shape[1]),
            int(frame.shape[0]),
        )
        if strip is None:
            return ""
        left, top, width, height = strip
        pixels = frame[top : top + height, left : left + width]
        # The OCR engine enlarges its input until the short side reaches a fixed
        # length, so a wide strip costs two to three times what a square does.
        side = 2 * _LABEL_REACH_X
        square = np.empty((side, side, 3), dtype=np.uint8)
        square[:] = np.median(pixels.reshape(-1, 3), axis=0).astype(np.uint8)
        square[:height, :width] = pixels
        encoded = imgops.encode_png(square)
        if encoded is None:
            return ""
        px, py = px - left, py - top
        rows = []
        for found in self.vision.ocr(encoded):
            x, y, w, h = found.region
            if x - h <= px <= x + w + h and y - h / 2 <= py <= y + h * 1.5:
                rows.append((x, str(found.text)))
        return "\n".join(text for _, text in sorted(rows))

    def _landing_zone_gate(
        self,
        step: Step,
        resolution: Optional[Resolution],
        checked_png: bytes,
        workflow: Workflow,
        bundle_dir: Path,
        result: StepResult,
    ) -> Optional[str]:
        """Witness a point that no later fresh-frame check will look at.

        A plain click is left to :meth:`_pixel_recheck`, which takes the last
        frame before it. A delivery bound to ``checked_png`` (a remote or
        identity lease) is checked on that frame, since another capture could
        disturb the lease. Anything else gets a fresh frame here.
        """
        if (
            self.landing_zone_witness_mode == "off"
            or resolution is None
            or resolution.rung != "grounder"
            or step.action not in _POINTER_ACTIONS
        ):
            return None
        if step.action in _CLICKS:
            bound = self._step_requires_remote_guarded_actuation(
                step, workflow
            ) or self._requires_atomic_identity_pointer(step, workflow)
            if not bound:
                return None
        else:
            bound = self._step_needs_consequential_revalidation(step, workflow)
        return self._landing_zone_refusal(
            step,
            resolution,
            checked_png if bound else self.backend.screenshot(),
            workflow,
            bundle_dir,
            result,
            checked_png=None if bound else checked_png,
        )

    def _landing_zone_refusal(
        self,
        step: Step,
        resolution: Resolution,
        live_png: bytes,
        workflow: Workflow,
        bundle_dir: Path,
        result: StepResult,
        *,
        checked_png: Optional[bytes] = None,
        region: Optional[Region] = None,
    ) -> Optional[str]:
        """Look under the grounder's point; the refusal in ``enforce`` mode.

        ``checked_png`` is the frame the step's identity was checked on. It is
        None when that is ``live_png`` itself, and then there is no gap to
        compare across. The evidence is kept on the step in both modes.
        """
        mode = self.landing_zone_witness_mode
        if mode == "off" or resolution.rung != "grounder":
            return None
        point = (int(resolution.point[0]), int(resolution.point[1]))
        anchor = step.anchor
        label: Optional[str] = None
        reference: Optional[bytes] = None
        if anchor is not None:
            label = anchor.ocr_text if _is_text_label(anchor.ocr_text) else None
            reference = _click_centred(
                self._asset_bytes(bundle_dir, anchor.template, workflow=workflow),
                anchor,
            )
        identity_region: Optional[Region] = None
        identity_png: Optional[bytes] = None
        if checked_png is not None:
            identity_region = self._check_regions(step, resolution, region).get(
                "identity"
            )
            if identity_region is not None:
                identity_png = _crop(checked_png, identity_region)
        evidence = verify_landing_zone(
            live_png,
            point,
            reference_crop_png=reference,
            expected_text=label,
            ocr_fn=lambda _crop_png: self._text_at(live_png, point),
            identity_region=identity_region,
            reference_identity_png=identity_png,
            mode=mode,
        )
        result.landing_zone_witness.append(evidence.to_dict())
        if mode == "observe" or evidence.corroborated:
            return None
        self._cancel_guarded_coordinate()
        self._cancel_guarded_keyboard()
        result.safety_halt = True
        result.failure_category = "safety_halt"
        return (
            f"Step '{step.id}' ({step.intent}): stopped before clicking because "
            f"{REASON_TEXT[evidence.reason]} ({evidence.reason}); no click was "
            "sent; run aborted"
        )

    def _check_regions(
        self, step: Step, resolution: Resolution, matched_region: Optional[Region]
    ) -> dict[str, Region]:
        """The regions a pixel step was checked on, at ``resolution``.

        ``target``: where the target matched (or a box of the recorded
        target's size at the point). ``identity``: the identifier region, or
        the identity band's row, when the step has identity evidence.
        ``hover``: the recorded hover response, when there is one.
        """
        anchor = step.anchor
        px, py = int(resolution.point[0]), int(resolution.point[1])
        regions: dict[str, Region] = {}
        if matched_region is not None:
            regions["target"] = matched_region
        elif anchor is not None:
            w, h = int(anchor.region[2]), int(anchor.region[3])
            regions["target"] = (px - w // 2, py - h // 2, w, h)
        else:
            regions["target"] = (px - 8, py - 8, 16, 16)
        if anchor is not None:
            if anchor.identifier_region is not None:
                rx, ry, rw, rh = anchor.identifier_region
                regions["identity"] = (
                    rx + px - anchor.click_point[0],
                    ry + py - anchor.click_point[1],
                    rw,
                    rh,
                )
            elif anchor.context_text or anchor.identity_template:
                h = int(anchor.region[3])
                regions["identity"] = (
                    0,
                    py - h // 2 - 4,
                    int(self.backend.viewport[0]),
                    h + 8,
                )
        if step.hover is not None and step.hover.region is not None:
            dx, dy, w, h = step.hover.region
            regions["hover"] = (px + dx, py + dy, w, h)
        return regions

    @staticmethod
    def _changed_regions(
        before_png: bytes, fresh_png: bytes, regions: Mapping[str, Region]
    ) -> list[str]:
        """Names of ``regions`` whose pixels differ between two frames."""
        import numpy as np
        from PIL import Image

        try:
            with (
                Image.open(io.BytesIO(before_png)) as a_img,
                Image.open(io.BytesIO(fresh_png)) as b_img,
            ):
                a = np.asarray(a_img.convert("RGB"), dtype=np.int16)
                b = np.asarray(b_img.convert("RGB"), dtype=np.int16)
        except Exception:  # noqa: BLE001 - an unreadable frame is a change
            return ["frame_size"]
        if a.shape != b.shape:
            return ["frame_size"]
        height, width = a.shape[:2]
        changed: list[str] = []
        for name, (x, y, w, h) in regions.items():
            x0, y0 = max(0, int(x)), max(0, int(y))
            x1, y1 = min(width, int(x + w)), min(height, int(y + h))
            if x1 <= x0 or y1 <= y0:
                continue
            diff = np.abs(a[y0:y1, x0:x1] - b[y0:y1, x0:x1]).max(axis=2)
            if int((diff > _PIXEL_RECHECK_LEVEL).sum()) >= _PIXEL_RECHECK_MIN_PIXELS:
                changed.append(name)
        return changed

    def _pixel_recheck(
        self,
        step: Step,
        resolution: Resolution,
        checked_png: bytes,
        params: Mapping[str, RuntimeParamScalar],
        workflow: Workflow,
        bundle_dir: Path,
        result: StepResult,
        run_dir: Path,
    ) -> Union[Resolution, str]:
        """Guard the gap between a pixel step's check and its click.

        Right before the click, take a fresh frame and compare the target,
        identity and hover regions with the frame the step was checked on (the
        hover frame when the step took a hover look). When one changed (a
        dialog opened over the target, the list re-sorted), do not click:
        re-resolve the target and re-run the identity check on the fresh
        frame, with no input, and compare again on the next frame. After
        :data:`_PIXEL_RECHECK_REOBSERVES` re-observations that still see
        changes, or when the target or its identity cannot be confirmed again,
        refuse the click. Structured (DOM / accessibility) targets are bound
        by element tokens instead and are not rechecked here.

        Returns the resolution to click, or the refusal.
        """
        if resolution.rung == "structural":
            return resolution
        baseline = self.__dict__.get("_hover_frames", {}).get(step.id) or checked_png
        current = resolution
        region = self._active_delivery_region
        # Every frame the target and identity were confirmed on, with that
        # check. A screen that flips between confirmed states of one layout (a
        # blinking caret inside the identity band) settles on one of them. An
        # older frame counts only when its target is where the latest check
        # put it: a list that keeps swapping two rows never settles.
        confirmed: list[
            tuple[bytes, Resolution, Optional[Region], Optional[IdentityCheck]]
        ] = [(baseline, current, region, result.identity)]
        for attempt in range(_PIXEL_RECHECK_REOBSERVES + 1):
            fresh = self.backend.screenshot()
            latest = confirmed[-1]
            eligible = [latest] + [
                entry
                for entry in reversed(confirmed[:-1])
                if entry[1].point == latest[1].point and entry[2] == latest[2]
            ]
            # Against the latest confirmed frame first; its changes are the ones
            # reported if no confirmed frame matches.
            changes = [
                self._changed_regions(
                    known, fresh, self._check_regions(step, known_res, known_region)
                )
                for known, known_res, known_region, _ in eligible
            ]
            for back, (
                (known, known_res, known_region, known_identity),
                known_changed,
            ) in enumerate(zip(eligible, changes)):
                if not known_changed:
                    if back:
                        # Matched an earlier confirmed frame, not the latest.
                        result.check_to_click.append(
                            CheckToClickRecheck(
                                changed=[], outcome="settled", settled_on=back
                            )
                        )
                    if known_res is not resolution:
                        result.resolution = known_res
                    # The step's identity evidence is the check on this frame.
                    result.identity = known_identity
                    refusal = self._landing_zone_refusal(
                        step,
                        known_res,
                        fresh,
                        workflow,
                        bundle_dir,
                        result,
                        checked_png=known,
                        region=known_region,
                    )
                    return known_res if refusal is None else refusal
            changed = changes[0]
            what = ", ".join(changed)
            if attempt == _PIXEL_RECHECK_REOBSERVES:
                result.check_to_click.append(
                    CheckToClickRecheck(changed=changed, outcome="aborted")  # type: ignore[arg-type]
                )
                break
            fresh_resolution, fresh_region, error = self._resolve_step(
                step, fresh, bundle_dir, workflow
            )
            if error is None and fresh_resolution is not None:
                error = self._identity_gate_error(
                    step,
                    fresh_resolution,
                    fresh,
                    params,
                    workflow,
                    bundle_dir,
                    result,
                    evidence_run_dir=run_dir,
                )
            if error is not None or fresh_resolution is None:
                result.check_to_click.append(
                    CheckToClickRecheck(changed=changed, outcome="aborted")  # type: ignore[arg-type]
                )
                result.safety_halt = True
                result.failure_category = "safety_halt"
                return (
                    f"Step '{step.id}' ({step.intent}): the screen changed at the "
                    f"{what} region between the check and the click, and the "
                    "target could not be confirmed again on a fresh frame "
                    f"({error or 'target not found'}) — click not delivered"
                )
            result.check_to_click.append(
                CheckToClickRecheck(changed=changed, outcome="reobserved")  # type: ignore[arg-type]
            )
            current, region, baseline = fresh_resolution, fresh_region, fresh
            confirmed.append((fresh, current, region, result.identity))
        result.safety_halt = True
        result.failure_category = "safety_halt"
        return (
            f"Step '{step.id}' ({step.intent}): the screen kept changing at the "
            f"{what} region between the check and the click — click not "
            "delivered; run aborted"
        )
