"""Teach-Once, Replay-Forever, Self-Heal-on-Drift loop for Local-LAN VLM Computer Use (hardened).

Safety invariants enforced per security review:
1. NEVER persists a compiled or healed locator unless ``receipt_outcome == "confirmed"``
   AND ``ed25519_verified is True``. Raises ``WrapBlockedError`` on ``refuted``.
2. Replacing an existing compiled locator during self-heal requires explicit
   human confirmation via ``heal_approval_cb`` (fails closed if absent or False).
3. ``SelfHealingPixelExecutor`` enforces ``identity_check``, ``post_check``, and
   ``heal_approval_cb`` before saving or overwriting any pixel anchor.
"""

from __future__ import annotations

import io
import json
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from PIL import Image
from playwright.sync_api import Page

from openadapt.lan_thin_client import LANEncryptedGrounder
from openadapt.wrap_sdk import WrapBlockedError, WrapLedger, WrapOutcome, verify_wrap_receipt, wrap

__all__ = [
    "CompiledStep",
    "CompiledWorkflowStore",
    "ExecutionStepReport",
    "PixelAnchorStep",
    "SelfHealingLANExecutor",
    "SelfHealingPixelExecutor",
]


@dataclass
class CompiledStep:
    workflow_name: str
    step_name: str
    instruction: str
    selector: str
    expected_text: str
    last_xy: list[int]
    vlm_teach_count: int = 1
    deterministic_replay_count: int = 0
    self_heal_count: int = 0


@dataclass(frozen=True)
class ExecutionStepReport:
    mode: str  # "teach_vlm" | "deterministic_replay" | "self_heal_vlm"
    selector_used: str
    vlm_called: bool
    latency_ms: float
    ed25519_verified: bool
    receipt_outcome: str


class CompiledWorkflowStore:
    """JSON store for compiled deterministic steps learned from LAN VLM runs."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _load_all(self) -> dict[str, dict[str, Any]]:
        if not self.path.exists():
            return {}
        return json.loads(self.path.read_text(encoding="utf-8"))

    def get(self, workflow_name: str, step_name: str) -> CompiledStep | None:
        key = f"{workflow_name}::{step_name}"
        raw = self._load_all().get(key)
        if not raw:
            return None
        return CompiledStep(**raw)

    def save(self, step: CompiledStep) -> None:
        data = self._load_all()
        data[f"{step.workflow_name}::{step.step_name}"] = asdict(step)
        self.path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _extract_dom_locator_at_point(page: Page, x: int, y: int) -> tuple[str, str]:
    """Inspect the live DOM at ``(x, y)`` to learn a stable structural selector + visible label."""
    info = page.evaluate(
        """([px, py]) => {
            const el = document.elementFromPoint(px, py);
            if (!el) return { selector: "", text: "" };
            const text = (el.innerText || el.value || el.getAttribute("aria-label") || "").trim();
            if (el.id) return { selector: "#" + CSS.escape(el.id), text };
            const tid = el.getAttribute("data-testid");
            if (tid) return { selector: `[data-testid="${tid}"]`, text };
            const name = el.getAttribute("name");
            if (name) return { selector: `${el.tagName.toLowerCase()}[name="${name}"]`, text };
            return { selector: "", text };
        }""",
        [x, y],
    )
    return str(info.get("selector", "")), str(info.get("text", ""))


class SelfHealingLANExecutor:
    """Executes steps via 0-VLM compiled replay, teaching on Run 1 and human-gated self-healing on drift."""

    def __init__(
        self,
        *,
        grounder: LANEncryptedGrounder,
        store: CompiledWorkflowStore,
        ledger_path: Path,
        signing_key: Ed25519PrivateKey | None = None,
    ) -> None:
        self.grounder = grounder
        self.store = store
        self.ledger = WrapLedger(ledger_path)
        self.signing_key = signing_key or Ed25519PrivateKey.generate()

    def click_step(
        self,
        *,
        page: Page,
        workflow_name: str,
        step_name: str,
        instruction: str,
        post_check: Callable[[Page], bool],
        heal_approval_cb: Callable[[dict[str, Any]], bool] | None = None,
        approval_cb: Callable[[dict[str, Any]], bool] | None = None,
        dry_run: bool = False,
    ) -> ExecutionStepReport:
        """Click a target: 0-VLM replay if compiled & valid; else human-approved teach or self-heal.

        BOTH Run-1 Teach AND Self-Heal require explicit human confirmation via
        ``approval_cb`` (or ``heal_approval_cb``) BEFORE clicking. Pass
        ``dry_run=True`` to inspect the proposed target without clicking.
        """
        t0 = time.perf_counter()
        # CRITICAL: Check emergency abort switch BEFORE compiled replay or VLM grounding!
        if self.grounder.is_aborted:
            raise WrapBlockedError("Human takeover / abort switch active", code="human_takeover_abort")

        compiled = self.store.get(workflow_name, step_name)

        # Path A: Fast 0-VLM Deterministic Replay
        if compiled is not None and compiled.selector:
            loc = page.locator(compiled.selector)
            if loc.count() == 1 and loc.is_visible():
                live_text = (loc.inner_text() or "").strip()
                if not compiled.expected_text or live_text == compiled.expected_text:
                    if dry_run:
                        return ExecutionStepReport(
                            mode="dry_run_replay_proposal",
                            selector_used=compiled.selector,
                            vlm_called=False,
                            latency_ms=round((time.perf_counter() - t0) * 1000, 1),
                            ed25519_verified=True,
                            receipt_outcome="proposed_only",
                        )
                    def _replay_click(*, step_key: str) -> dict[str, Any]:
                        loc.click()
                        return {"step_key": step_key, "selector": compiled.selector, "vlm_called": False}

                    wrapped = wrap(
                        _replay_click,
                        name=f"replay:{workflow_name}:{step_name}",
                        pinned={"step_key": f"{workflow_name}::{step_name}"},
                        identity_keys=("step_key",),
                        check=lambda out, *a, **kw: bool(post_check(page)),
                        checked_how="same_screen",
                        ledger=self.ledger,
                        return_receipt=True,
                        signing_key=self.signing_key,
                        agent_id="openadapt-self-healing-executor",
                    )
                    res = wrapped(step_key=f"{workflow_name}::{step_name}")
                    outcome = str(getattr(res.receipt.outcome, "value", res.receipt.outcome))
                    sig_ok = bool(verify_wrap_receipt(res.receipt, trusted_keys=[self.signing_key.public_key()]))
                    if outcome != WrapOutcome.CONFIRMED.value or not sig_ok:
                        raise WrapBlockedError(
                            f"Deterministic replay failed verification (outcome={outcome}, sig_ok={sig_ok})",
                            code="replay_refuted",
                        )
                    compiled.deterministic_replay_count += 1
                    self.store.save(compiled)
                    return ExecutionStepReport(
                        mode="deterministic_replay",
                        selector_used=compiled.selector,
                        vlm_called=False,
                        latency_ms=round((time.perf_counter() - t0) * 1000, 1),
                        ed25519_verified=sig_ok,
                        receipt_outcome=outcome,
                    )

        # Path B: Teach (Run 1) or Self-Heal (UI Drift) via Local-LAN VLM
        is_heal = compiled is not None
        png = page.screenshot(full_page=False)
        img = Image.open(io.BytesIO(png))
        grounded = self.grounder.ground_frame(img, instruction)
        learned_selector, learned_text = _extract_dom_locator_at_point(page, grounded.x, grounded.y)

        proposal = {
            "mode": "self_heal_vlm" if is_heal else "teach_vlm",
            "workflow_name": workflow_name,
            "step_name": step_name,
            "old_selector": compiled.selector if compiled else None,
            "new_selector": learned_selector,
            "new_text": learned_text,
            "new_xy": [grounded.x, grounded.y],
            "confidence": grounded.confidence,
        }
        if dry_run:
            return ExecutionStepReport(
                mode="dry_run_proposal",
                selector_used=learned_selector,
                vlm_called=True,
                latency_ms=round((time.perf_counter() - t0) * 1000, 1),
                ed25519_verified=grounded.ed25519_verified,
                receipt_outcome="proposed_only",
            )

        # Require explicit human approval BEFORE clicking on BOTH Run-1 Teach AND Self-Heal!
        gate_cb = approval_cb or heal_approval_cb
        if gate_cb is None or not bool(gate_cb(proposal)):
            raise WrapBlockedError(
                f"{'Self-heal' if is_heal else 'Teach'} refused without human approval "
                f"(proposed {learned_selector!r} / {learned_text!r})",
                code="heal_approval_required" if is_heal else "teach_approval_required",
            )

        def _vlm_click(*, step_key: str) -> dict[str, Any]:
            page.mouse.click(grounded.x, grounded.y)
            return {"step_key": step_key, "xy": [grounded.x, grounded.y], "selector": learned_selector}

        wrapped_vlm = wrap(
            _vlm_click,
            name=f"{'heal' if is_heal else 'teach'}:{workflow_name}:{step_name}",
            pinned={"step_key": f"{workflow_name}::{step_name}"},
            identity_keys=("step_key",),
            check=lambda out, *a, **kw: bool(post_check(page)),
            checked_how="same_screen",
            ledger=self.ledger,
            return_receipt=True,
            signing_key=self.signing_key,
            agent_id="openadapt-self-healing-executor",
        )
        res = wrapped_vlm(step_key=f"{workflow_name}::{step_name}")
        outcome = str(getattr(res.receipt.outcome, "value", res.receipt.outcome))
        sig_ok = bool(verify_wrap_receipt(res.receipt, trusted_keys=[self.signing_key.public_key()]))

        # CRITICAL: NEVER persist a refuted or unverified locator!
        if outcome != WrapOutcome.CONFIRMED.value or not sig_ok:
            raise WrapBlockedError(
                f"VLM {'self-heal' if is_heal else 'teach'} click was not confirmed "
                f"(outcome={outcome}, sig_ok={sig_ok}); locator {learned_selector!r} NOT saved.",
                code="step_refuted",
            )

        new_step = CompiledStep(
            workflow_name=workflow_name,
            step_name=step_name,
            instruction=instruction,
            selector=learned_selector,
            expected_text=learned_text,
            last_xy=[grounded.x, grounded.y],
            vlm_teach_count=(compiled.vlm_teach_count if compiled else 1),
            deterministic_replay_count=(compiled.deterministic_replay_count if compiled else 0),
            self_heal_count=((compiled.self_heal_count + 1) if compiled else 0),
        )
        self.store.save(new_step)

        return ExecutionStepReport(
            mode="self_heal_vlm" if is_heal else "teach_vlm",
            selector_used=learned_selector,
            vlm_called=True,
            latency_ms=round((time.perf_counter() - t0) * 1000, 1),
            ed25519_verified=sig_ok,
            receipt_outcome=outcome,
        )


# --- Pixel-Anchor Self-Healing Executor for Pixel-Only Surfaces (Citrix / RDP / Desktop) ---


@dataclass
class PixelAnchorStep:
    workflow_name: str
    step_name: str
    instruction: str
    anchor_png_b64: str
    anchor_w: int
    anchor_h: int
    last_xy: list[int]
    replay_count: int = 0
    self_heal_count: int = 0


def _crop_anchor_b64(img: Image.Image, x: int, y: int, half: int = 24) -> tuple[str, int, int]:
    import base64

    rgb = img.convert("RGB")
    x0 = max(0, x - half)
    y0 = max(0, y - half)
    x1 = min(rgb.width, x + half)
    y1 = min(rgb.height, y + half)
    crop = rgb.crop((x0, y0, x1, y1))
    buf = io.BytesIO()
    crop.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii"), crop.width, crop.height


def _match_pixel_anchor(frame: Image.Image, anchor_png_b64: str, min_score: float = 0.95) -> tuple[int, int, float] | None:
    """Zero-VLM CPU pixel-anchor matcher (normalized cross-correlation via NumPy)."""
    import base64
    import numpy as np

    anchor = Image.open(io.BytesIO(base64.b64decode(anchor_png_b64))).convert("L")
    gray = frame.convert("L")
    f_arr = np.asarray(gray, dtype=np.float32)
    t_arr = np.asarray(anchor, dtype=np.float32)
    th, tw = t_arr.shape
    fh, fw = f_arr.shape
    if th > fh or tw > fw:
        return None

    t_zero = t_arr - t_arr.mean()
    t_norm = float(np.linalg.norm(t_zero))
    if t_norm < 1e-6:
        return None

    best_score = -1.0
    best_xy = (0, 0)
    stride = 8
    for y in range(0, fh - th + 1, stride):
        for x in range(0, fw - tw + 1, stride):
            patch = f_arr[y : y + th, x : x + tw]
            p_zero = patch - patch.mean()
            p_norm = float(np.linalg.norm(p_zero))
            if p_norm < 1e-6:
                continue
            score = float(np.sum(p_zero * t_zero) / (p_norm * t_norm))
            if score > best_score:
                best_score = score
                best_xy = (x, y)

    bx, by = best_xy
    for y in range(max(0, by - stride), min(fh - th + 1, by + stride + 1)):
        for x in range(max(0, bx - stride), min(fw - tw + 1, bx + stride + 1)):
            patch = f_arr[y : y + th, x : x + tw]
            p_zero = patch - patch.mean()
            p_norm = float(np.linalg.norm(p_zero))
            if p_norm < 1e-6:
                continue
            score = float(np.sum(p_zero * t_zero) / (p_norm * t_norm))
            if score > best_score:
                best_score = score
                best_xy = (x, y)

    if best_score < min_score:
        return None
    return best_xy[0] + tw // 2, best_xy[1] + th // 2, best_score


class SelfHealingPixelExecutor:
    """Identity- & post-check-gated Pixel-Anchor Executor for Citrix/RDP/Desktop surfaces."""

    def __init__(self, *, grounder: LANEncryptedGrounder, store_path: Path, min_match_score: float = 0.95) -> None:
        self.grounder = grounder
        self.store_path = store_path
        self.min_match_score = min_match_score
        self.store_path.parent.mkdir(parents=True, exist_ok=True)

    def _load(self) -> dict[str, dict[str, Any]]:
        if not self.store_path.exists():
            return {}
        return json.loads(self.store_path.read_text(encoding="utf-8"))

    def _save(self, step: PixelAnchorStep) -> None:
        data = self._load()
        data[f"{step.workflow_name}::{step.step_name}"] = asdict(step)
        self.store_path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def locate_on_frame(
        self,
        *,
        frame: Image.Image,
        workflow_name: str,
        step_name: str,
        instruction: str,
        identity_check: Callable[[Image.Image], bool],
        post_check: Callable[[int, int], bool],
        heal_approval_cb: Callable[[dict[str, Any]], bool] | None = None,
    ) -> dict[str, Any]:
        """Locate target with mandatory window/patient identity check, post-check, and human heal approval."""
        if not bool(identity_check(frame)):
            raise WrapBlockedError("Window/patient identity check failed on pixel surface", code="pixel_identity_failed")

        raw = self._load().get(f"{workflow_name}::{step_name}")
        existing = PixelAnchorStep(**raw) if raw else None

        if existing is not None:
            matched = _match_pixel_anchor(frame, existing.anchor_png_b64, min_score=self.min_match_score)
            if matched is not None:
                mx, my, score = matched
                if not bool(post_check(mx, my)):
                    raise WrapBlockedError("Pixel anchor replay failed post_check", code="pixel_replay_refuted")
                existing.replay_count += 1
                existing.last_xy = [mx, my]
                self._save(existing)
                return {"x": mx, "y": my, "mode": "pixel_anchor_replay", "vlm_called": False, "match_score": round(score, 4)}

        # Teach (Run 1) or Self-Heal (pixel drift) via Local-LAN VLM — BOTH require human approval!
        is_heal = existing is not None
        grounded = self.grounder.ground_frame(frame, instruction)
        proposal = {
            "mode": "self_heal_vlm" if is_heal else "teach_vlm",
            "workflow_name": workflow_name,
            "step_name": step_name,
            "new_xy": [grounded.x, grounded.y],
            "confidence": grounded.confidence,
        }
        if heal_approval_cb is None or not bool(heal_approval_cb(proposal)):
            raise WrapBlockedError(
                f"Pixel {'self-heal' if is_heal else 'teach'} refused without human approval",
                code="pixel_heal_approval_required" if is_heal else "pixel_teach_approval_required",
            )

        if not bool(post_check(grounded.x, grounded.y)):
            raise WrapBlockedError("Pixel VLM click+verify failed; anchor NOT saved", code="pixel_step_refuted")

        anchor_b64, aw, ah = _crop_anchor_b64(frame, grounded.x, grounded.y)
        step = PixelAnchorStep(
            workflow_name=workflow_name,
            step_name=step_name,
            instruction=instruction,
            anchor_png_b64=anchor_b64,
            anchor_w=aw,
            anchor_h=ah,
            last_xy=[grounded.x, grounded.y],
            replay_count=(existing.replay_count if existing else 0),
            self_heal_count=((existing.self_heal_count + 1) if existing else 0),
        )
        self._save(step)
        return {
            "x": grounded.x,
            "y": grounded.y,
            "mode": "self_heal_vlm" if is_heal else "teach_vlm",
            "vlm_called": True,
            "match_score": grounded.confidence,
        }
