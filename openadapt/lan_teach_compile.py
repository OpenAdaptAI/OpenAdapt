"""Teach-Once, Replay-Forever, Self-Heal-on-Drift loop for Local-LAN VLM Computer Use.

Bridges OpenAdapt's local-LAN VLM grounder (``LANEncryptedGrounder``) with
deterministic zero-VLM replay:

1. **Run 1 (Teach):** Local LAN VLM (e.g., ``qwen2.5vl:7b``) grounds the target
   element on screen. The workstation inspects the live element at ``(x, y)``
   (DOM selector + visible text) and compiles a deterministic ``CompiledStep``
   to ``workflow.json``.
2. **Runs 2..N (0-VLM Replay):** Replays directly via the compiled structural
   locator with **0 VLM calls** (sub-20 ms local execution).
3. **UI Drift (Self-Heal & Re-Compile):** If an EMR/app update renames or moves
   the control, deterministic replay fails closed, automatically wakes the
   encrypted LAN VLM to re-ground, learns the new locator, and re-compiles
   ``workflow.json`` so subsequent runs are back to 0 VLM calls.
"""

from __future__ import annotations

import io
import json
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from PIL import Image
from playwright.sync_api import Page

from openadapt.lan_thin_client import LANEncryptedGrounder
from openadapt.wrap_sdk import WrapLedger, verify_wrap_receipt, wrap

__all__ = [
    "CompiledStep",
    "CompiledWorkflowStore",
    "ExecutionStepReport",
    "SelfHealingLANExecutor",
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
    """Executes steps via 0-VLM compiled replay, teaching on Run 1 and self-healing on UI drift."""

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
        post_check: Any,
    ) -> ExecutionStepReport:
        """Click a target: 0-VLM replay if compiled & valid; else teach or self-heal via LAN VLM."""
        t0 = time.perf_counter()
        compiled = self.store.get(workflow_name, step_name)

        # Path A: Fast 0-VLM Deterministic Replay
        if compiled is not None and compiled.selector:
            loc = page.locator(compiled.selector)
            if loc.count() == 1 and loc.is_visible():
                live_text = (loc.inner_text() or "").strip()
                if not compiled.expected_text or live_text == compiled.expected_text:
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
                    compiled.deterministic_replay_count += 1
                    self.store.save(compiled)
                    sig_ok = bool(verify_wrap_receipt(res.receipt, trusted_keys=[self.signing_key.public_key()]))
                    return ExecutionStepReport(
                        mode="deterministic_replay",
                        selector_used=compiled.selector,
                        vlm_called=False,
                        latency_ms=round((time.perf_counter() - t0) * 1000, 1),
                        ed25519_verified=sig_ok,
                        receipt_outcome=str(getattr(res.receipt.outcome, "value", res.receipt.outcome)),
                    )

        # Path B: Teach (Run 1) or Self-Heal (UI Drift) via Local-LAN VLM
        is_heal = compiled is not None
        png = page.screenshot(full_page=False)
        img = Image.open(io.BytesIO(png))
        grounded = self.grounder.ground_frame(img, instruction)
        learned_selector, learned_text = _extract_dom_locator_at_point(page, grounded.x, grounded.y)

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
        sig_ok = bool(verify_wrap_receipt(res.receipt, trusted_keys=[self.signing_key.public_key()]))

        # Compile / re-compile the learned structural locator for 0-VLM future runs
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
            receipt_outcome=str(getattr(res.receipt.outcome, "value", res.receipt.outcome)),
        )
