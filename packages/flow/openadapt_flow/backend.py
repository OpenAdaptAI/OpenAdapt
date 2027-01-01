"""Backend protocols: the runtime boundary for observing and acting on a GUI.

Every backend provides fresh frames and bounded input. Browser and native
backends may additionally expose structural candidates and native operations;
opaque RDP/Citrix surfaces retain the visual/OCR/relational ladder. The
governed runtime owns uniqueness, identity, authorization, effect verification,
and refusal regardless of which observation or actuation rung is available.
"""

from __future__ import annotations

from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    ContextManager,
    Optional,
    Protocol,
    runtime_checkable,
)

if TYPE_CHECKING:  # pragma: no cover
    from openadapt_flow.ir import (
        ActionDeliveryReceipt,
        NativeSelectContract,
        Point,
        StructuralHandle,
        StructuralLocator,
        SubmitBinding,
    )


class StructuralResolutionRefused(RuntimeError):
    """A structural backend found candidates but could not prove uniqueness.

    This is a safety refusal, not an ordinary miss. The resolver must not hide
    it by falling through to a weaker visual rung that could choose one of the
    same ambiguous controls.
    """


class StructuralElementNotActionable(StructuralResolutionRefused):
    """A structural backend found exactly one candidate it cannot act on.

    The element exists in the live DOM, but it is covered, outside the
    viewport, zero-sized, or outside the recorded frame chain. Falling through
    to a visual rung could click whatever covers it, so this is never a miss.

    It subclasses :class:`StructuralResolutionRefused`, so any caller that
    does not handle it on its own halts. Only step resolution and scroll
    readiness treat it as "not ready yet" and poll until the step times out.
    """


class ChoiceRefused(RuntimeError):
    """A choice refused before every backend-owned mutation.

    Opening, search input, value assignment and option events already cross
    delivery boundaries. A failure after any of those is instead
    :class:`ActionDeliveryUncertain`. ``code`` never carries option text:
    option labels can be patient data.
    """

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}{': ' + detail if detail else ''}")
        self.code = code


class ActionDeliveryUncertain(RuntimeError):
    """An action API failed after delivery may already have begun.

    This is deliberately distinct from both a pre-delivery safety refusal and
    a successful delivery receipt.  The runtime must not retry the action.  It
    may report success only after the configured postcondition and independent
    effect contracts fully confirm the intended business outcome.

    The exception retains only bounded, non-payload metadata.  Backend error
    messages can contain page text, URLs, or identifiers and therefore are not
    copied into the run report.
    """

    def __init__(
        self,
        *,
        operation: str,
        native: bool,
        target_fingerprint: Optional[str] = None,
        cause_type: str = "BackendError",
    ) -> None:
        super().__init__(
            "action delivery may have occurred; independent verification required"
        )
        self.operation = operation
        self.native = native
        self.target_fingerprint = target_fingerprint
        self.cause_type = cause_type


class FreshActuationRequired(RuntimeError):
    """The observed surface changed before the first input edge.

    This exception is the narrow, retryable counterpart to
    :class:`ActionDeliveryUncertain`.  A backend may raise it only after it has
    proved that the current gesture emitted no input edge.  The runtime can
    then acquire a new frame and repeat target and identity resolution without
    risking a duplicate action.

    The diagnostic fields describe only pixel geometry and counts.  They never
    retain the rejected frame or any pixel values.
    """

    def __init__(
        self,
        *,
        operation: str,
        changed_pixel_count: int,
        changed_bbox: Optional[tuple[int, int, int, int]],
        frame_size: tuple[int, int],
    ) -> None:
        super().__init__(
            "surface changed before input because frame content changed; "
            "acquire a fresh actuation frame"
        )
        if changed_pixel_count < 1:
            raise ValueError("fresh-actuation mismatch must change at least one pixel")
        if frame_size[0] <= 0 or frame_size[1] <= 0:
            raise ValueError("fresh-actuation frame size must be positive")
        if changed_bbox is None:
            raise ValueError("fresh-actuation mismatch requires a bounding box")
        x, y, width, height = changed_bbox
        if x < 0 or y < 0 or width <= 0 or height <= 0:
            raise ValueError("fresh-actuation bounding box must be positive")
        if x + width > frame_size[0] or y + height > frame_size[1]:
            raise ValueError("fresh-actuation bounding box exceeds the frame")
        self.operation = operation
        self.changed_pixel_count = changed_pixel_count
        self.changed_bbox = changed_bbox
        self.frame_size = frame_size


class KeyboardFrameChangedBeforeInput(FreshActuationRequired):
    """A known one-shot keyboard lease refused before its keyboard gesture.

    Earlier phases (such as a focusing click) may have happened. Only the
    keyboard phase may be reacquired, after complete fresh revalidation.
    """

    def __init__(
        self, *, lease_sha256: str, target_fingerprint: str, **kwargs: Any
    ) -> None:
        import re

        if not re.fullmatch(r"[a-f0-9]{64}", lease_sha256) or not re.fullmatch(
            r"[a-f0-9]{64}", target_fingerprint
        ):
            raise ValueError("keyboard lease evidence requires exact digests")
        super().__init__(**kwargs)
        self.lease_sha256 = lease_sha256
        self.target_fingerprint = target_fingerprint


@runtime_checkable
class SystemOfRecordBackend(Protocol):
    """Optional system-of-record observation a backend MAY expose.

    Vision (and even structural URL/title) cannot see whether a consequential
    write actually reached the system of record — a partial save, a phantom
    optimistic-UI success, a duplicate submission all look identical on screen
    (``docs/LIMITS.md`` "5 of 7 write faults silent"). A backend that can read
    the app's authoritative store (a JSON records endpoint, an app's own
    API) exposes it here; the recorder snapshots it before and after each event
    (``sor_before`` / ``sor_after`` on the event, exactly as it already records
    ``url_before`` / ``url_after``), and the compiler's effect miner
    (``compiler.effect_mining``) derives typed ``record_written`` /
    ``field_equals`` effects from the observed delta.

    Backends without a readable system of record (pixel-only substrates) simply
    do not implement this; the miner then falls back to a flagged placeholder
    or an honest "no verifiable effect derivable" (never a fabricated binding).
    """

    @property
    def system_of_record(self) -> Optional[list[dict[str, Any]]]:
        """Current system-of-record records, or None if unobservable.

        None (not ``[]``) when the store cannot be read right now — the miner
        distinguishes "not observed" from "observed empty" (a legitimate
        baseline for a first write).
        """
        ...


@runtime_checkable
class StructuralBackend(Protocol):
    """Optional structural observations a backend MAY expose.

    Vision alone cannot see effects that never render in the frame — a
    new-tab click, an SPA route change below the fold. Backends that can
    cheaply observe URL / title / page count expose these read-only
    properties; the recorder captures them per event and the compiler mines
    *structural* postconditions (URL_CHANGED, TITLE_CHANGED, NEW_TAB_OPENED)
    as a fallback for steps that would otherwise assert nothing. Backends
    without these observations (native OS, RDP) simply don't implement them;
    such steps stay honestly unverified (docs/LIMITS.md).

    Each property returns None when the observation is momentarily
    unavailable (e.g. mid-navigation).
    """

    @property
    def url(self) -> Optional[str]:
        """Current page URL, or None if unobservable."""
        ...

    @property
    def page_title(self) -> Optional[str]:
        """Current page title, or None if unobservable."""
        ...

    @property
    def page_count(self) -> Optional[int]:
        """Number of open pages/tabs, or None if unobservable."""
        ...


@runtime_checkable
class IdentityBackend(Protocol):
    """Optional STRUCTURED-TEXT identity capability a backend MAY expose.

    The runtime resolves targets by VISION alone (screenshot in, clicks out);
    that never changes. But *identity verification* -- proving the resolved
    target is the recorded entity, not a look-alike sibling -- does not have
    to be OCR-based when the backend can hand back the real, structured
    characters under a point.

    An adversarial review proved the OCR-only identity path cannot close the
    same-name / same-DOB glyph-collapse case: two DIFFERENT patients whose MRN
    differs only by an O/0 or l/1 glyph ("MG4408" vs "MG44O8") render to a
    byte-identical OCR band -- the same input a legit re-read produces -- so
    no function downstream of OCR can distinguish them (see docs/LIMITS.md and
    benchmark/dense_surface/DENSE_SURFACE.md). The escape is to stop relying
    on OCR for identity where a higher-fidelity signal exists.

    ``structured_text_at`` returns that higher-fidelity signal: the accessible
    / DOM text at (or around) a coordinate, in the REAL characters --
    "MG4408" with a genuine digit 0, not an OCR guess. Backends implement it
    from whatever structured layer they own:

    - a browser backend (Playwright) reads the DOM element under the point
      (``elementFromPoint`` -> row/cell ``textContent`` + ``aria-label``);
    - a native desktop backend reads the accessibility tree -- Windows UI
      Automation ``Name``/``Value``/text, macOS AX attributes, or Linux AT-SPI
      accessible text. Crucially,
      an element lacking a stable ``AutomationId`` usually STILL exposes
      Name/Value text, so UIA/AX identity is viable on most native apps even
      where an AutomationId-keyed selector is not.

    The identity ladder treats DOM and UIA/AX text identically -- both are
    "structured text". A pure-pixel substrate (Citrix/RDP/VDI, or a backend
    with no a11y tree) returns None from every point, and identity falls back
    to the OCR name+DOB-primary tier (docs/LIMITS.md). This is an ADDITIVE
    identity capability: the 4-method vision resolution protocol
    (:class:`Backend`) is unchanged.
    """

    def structured_text_at(self, x: int, y: int) -> Optional[str]:
        """Return the structured (DOM / a11y) text at/around pixel (x, y).

        The coordinate space matches :meth:`Backend.click` -- the same pixels
        the resolver emits. Returns the target's row/element text in its REAL
        characters, or None when the backend cannot observe structured text at
        that point (pixel-only substrate, no a11y node, or a momentary
        failure -- never raises).
        """
        ...


@runtime_checkable
class IdentityCandidatesBackend(Protocol):
    """Optional census of rows that share the target's record identity.

    ``structured_text_at`` says what the row under a point is. It cannot say
    whether that text picks one record: two worklist rows that both read
    "John Smith Follow-up Dr Lee" are each an exact match for the recorded
    identity, and after the rows swap order the resolver lands on the other
    patient. ``identity_candidates_at`` counts every shown row whose identity
    equals the identity under the point and reads each row's stable record id
    (app-owned ``data-*`` ids, the row link's path). The runtime acts only
    when the target is the one shown row with that identity, or when the
    recorded record id picks exactly one of them.

    Returns a dict ``{"record_key": str | None, "incomplete": bool,
    "candidates": [{"self": bool, "record_key": str | None, "dx": float,
    "dy": float}, ...], "top_level": bool}``, where ``dx``/``dy`` are each
    row's offset from the row under the point in click coordinates;
    ``{"row": False}`` when the point has no row identity (a standalone
    control); or None when the census failed (never raises). A backend without
    this method cannot count rows, and the runtime halts a step that leads
    into a consequential write rather than assume the row is unique.
    """

    def identity_candidates_at(self, x: int, y: int) -> Optional[dict[str, Any]]:
        """Census of the shown rows with the same identity as (x, y)."""
        ...


@runtime_checkable
class FieldLabelBackend(Protocol):
    """Optional RECORD-TIME field-label capability a backend MAY expose.

    When a demonstrator types into a field, the RECORDER (not the replayer)
    asks the backend for the focused field's best available human label so a
    non-engineer never has to name parameters in code: the label becomes
    passive evidence (``field_label`` on the TYPE event and
    ``ir.Step.field_label``) that the compile-time parameter-proposal pass
    turns into a slugified, OPERATOR-CONFIRMED parameter name (see
    ``compiler.annotate.FieldLabelAnnotator``).

    Implementations read whatever structured layer they own:

    - a browser backend (Playwright) reads the focused element's associated
      DOM ``<label>``, ``aria-label`` / ``aria-labelledby``, ``placeholder``,
      ``name`` attribute, or ``title`` -- in that order;
    - a native desktop backend reads the accessibility label of the focused
      control (UIA ``Name``, macOS ``AXTitle``/``AXDescription``, AT-SPI
      accessible name) where that seam exists.

    This is PASSIVE metadata capture only: querying the label must never
    change focus, field contents, or timing beyond a cheap read, and a
    pixel-only substrate simply returns None (the compiler may then fall back
    to nearby-OCR evidence where the recording carries a field rectangle).
    Never called at replay.
    """

    def focused_field_label(self) -> Optional[str]:
        """Return the focused field's best available label, or None.

        Whitespace-collapsed; None when no field is focused, the backend has
        no structured layer, or on any momentary failure (never raises).
        """
        ...


@runtime_checkable
class CredentialFieldBackend(Protocol):
    """Optional RECORD-TIME capability: does the focused field take a sign-in
    credential?

    The recorder asks before an agent-driven TYPE. A ``password`` or
    ``username`` field's typed value becomes a SECRET parameter (see
    ``ir.Step.secret``): the event carries no text and the field's pixels are
    blacked out in every frame that shows it. The answer comes from the
    page's own markup only (field type, ``autocomplete`` and the sign-in
    form's field order), never from the value or a label's wording. Never
    called at replay.
    """

    def focused_field_credential(self) -> Optional[dict[str, Any]]:
        """Return password/new-password/username/unknown and an optional box.

        None means an observed ordinary control. Unknown means unreadable;
        absence of this capability is unsupported when withholding is requested.
        Never raises.
        """
        ...


@runtime_checkable
class ExecutionContextIdentityBackend(Protocol):
    """Optional live identities that cannot be inferred from record-row text."""

    def application_identity(self) -> Optional[str]:
        """Return the current application/window identity."""
        ...

    def session_identity(self) -> Optional[str]:
        """Return the current runner/remote-session identity digest."""
        ...

    def workflow_state_identity(self) -> Optional[str]:
        """Return the current application workflow-state identity."""
        ...


@runtime_checkable
class BrowserPresentationGeometryBackend(Protocol):
    """Optional exact browser geometry for an out-of-page presentation layer.

    This capability does not inject markup, expose a selector, or participate
    in target resolution.  It lets the presentation-only control-overlay rail
    normalize an already-resolved rectangle to the top-level browser CSS
    viewport.  Native desktop and pixel-only RDP/Citrix backends deliberately
    do not implement it; those coordinate spaces require their own contracts.
    """

    def browser_presentation_viewport(self) -> Optional[tuple[int, int, float]]:
        """Return ``(CSS width, CSS height, device pixel ratio)`` or ``None``."""
        ...


@runtime_checkable
class StructuralActionBackend(Protocol):
    """Optional STRUCTURAL action capability a backend MAY expose.

    The runtime resolves targets by a LADDER (see
    :mod:`openadapt_flow.runtime.resolver`). Its top rung is structural: where
    the backend owns a structured layer (a browser's DOM, a native app's UIA/AX
    tree) the runtime re-finds the recorded target as an ELEMENT and acts on its
    center DETERMINISTICALLY, instead of pixel-matching a template that render
    drift (relabel, theme, zoom, layout shift) can defeat. The desktop benchmark
    measured UIA execution 21/21 vs compiled visual replay 6/21 under drift.

    This is the thesis shift from "vision-only" to "deterministic compiled
    automation with visual FALLBACK". It is ADDITIVE and backend-optional: a
    pixel-only substrate (RDP/Citrix/canvas, or a backend with no structured
    layer) simply does not implement it, and resolution falls through to the
    visual rungs (template/ocr/geometry) UNCHANGED -- the healthcare/Citrix
    floor is never removed.

    Crucially, the structurally-resolved point flows through the IDENTICAL click
    path as any visual resolution, so the pre-click identity gate and the
    irreversible risk gate still fire on it: structure makes identity STRONGER
    (an exact element), it never bypasses it.

    Two methods, mirroring the record/replay split of the identity capability
    (:class:`IdentityBackend`):

    - ``structural_locator_at`` runs at RECORD time: given the demonstrated
      click point, return a STABLE structural locator the runtime can re-resolve
      later (a DOM ``#id`` / role+name, a UIA ``AutomationId`` / role+name,
      or an AT-SPI accessible ID / role+name).
    - ``locate_structural`` runs at REPLAY time: given that recorded locator,
      find the element on the LIVE surface and return its center point.

    Each returns None when the capability is momentarily unavailable, the
    element is absent, or the substrate has no structured layer at that
    point -- resolution then uses the visual ladder. ``locate_structural``
    may instead raise ``StructuralResolutionRefused`` (ambiguous) or its
    subclass ``StructuralElementNotActionable`` (one candidate, covered or
    off-viewport); both stop the step and never fall through to pixels.
    """

    def structural_locator_at(self, x: int, y: int) -> Optional["StructuralLocator"]:
        """Return a stable structural locator for the element at pixel (x, y).

        The coordinate space matches :meth:`Backend.click`. Returns None when
        the backend cannot derive a stable locator (no structured node under the
        point, or nothing that identifies the element durably) -- the step then
        relies on the visual anchor alone.
        """
        ...

    def locate_structural(
        self, locator: "StructuralLocator"
    ) -> Optional["StructuralHandle"]:
        """Locate ``locator``'s unique element on the live surface.

        A backend MUST raise :class:`StructuralResolutionRefused` when one or
        more candidates exist but uniqueness cannot be established. ``None``
        is reserved for an ordinary miss/unavailable structural substrate, so
        the runtime cannot hide ambiguity by falling through to visual match.
        """
        ...


@runtime_checkable
class PageRecordsBackend(Protocol):
    """Optional reading of typed rows from a page's own structure.

    Used by the EXTRACT step (:mod:`openadapt_flow.records.web`). A backend
    with no structured page (remote desktop, a canvas) does not implement it,
    and an EXTRACT step on it halts.
    """

    def page_records_scope(
        self,
        frame_path: tuple[str, ...],
        *,
        paging_query_parameters: tuple[str, ...] = (),
    ) -> ContextManager[None]:
        """Bind the exact authorized surface and frame chain for the entire walk."""
        ...

    def verify_page_records_scope(
        self, frame_path: tuple[str, ...], *, after_paging: bool = False
    ) -> Any:
        """Re-prove the bound context; rebind a document only after a fenced pager."""
        ...

    def click_page_control(
        self,
        role: str,
        name: str,
        frame_path: tuple[str, ...],
        before_click: Callable[[], None],
        before_dispatch: Callable[[], None],
        remaining_ms: Callable[[], int],
    ) -> None:
        """Freshly bind the named control and deliver only after reauthorization."""
        ...

    def read_page_records(
        self, plan: dict[str, Any], frame_path: tuple[str, ...] = ()
    ) -> Optional[dict[str, Any]]:
        """Read the rows in one instant; ``None`` when the page can't be read yet."""
        ...

    def page_control(
        self, role: str, name: str, frame_path: tuple[str, ...] = ()
    ) -> Optional[dict[str, Any]]:
        """Find the next-page control without clicking it."""
        ...


@runtime_checkable
class NativeStructuralActionBackend(Protocol):
    """Optional native element actuation after governed structural resolution.

    ``act_structural`` re-resolves the exact locator, requires the candidate
    fingerprint returned by ``locate_structural``, and uses the strongest UIA
    pattern available. Its receipt proves input delivery only; postconditions
    and independent effects remain authoritative for outcome verification.
    """

    def act_structural(
        self,
        locator: "StructuralLocator",
        handle: "StructuralHandle",
        *,
        double: bool = False,
    ) -> "ActionDeliveryReceipt":
        """Deliver a native action to the same unique structural candidate."""
        ...


@runtime_checkable
class GuardedCoordinateActionBackend(Protocol):
    """Optional atomic local coordinate actuation.

    A backend implementing this seam must bind the identity-verified target to
    delivery and reject a changed frame/element/record before the first input
    edge. A pixel backend can compare the expected frame under its input lock; a
    DOM backend can use an opaque element token plus a mutation guard and retain
    its native pointer-event semantics. This is the local counterpart to a
    remote backend's one-shot actuation lease.
    """

    def arm_guarded_coordinate(self, x: int, y: int) -> None:
        """Bind one identity-bearing actionable target before identity readback."""
        ...

    def cancel_guarded_coordinate(self) -> None:
        """Cancel and clean any unconsumed guarded-coordinate binding."""
        ...

    def act_guarded_coordinate(
        self,
        x: int,
        y: int,
        *,
        expected_frame_sha256: str,
        double: bool = False,
        button: str = "left",
    ) -> "ActionDeliveryReceipt":
        """Verify the exact frame and deliver one coordinate action atomically."""
        ...


@runtime_checkable
class SubmitBindingBackend(Protocol):
    """Optional DOM seam binding an unlabeled control to the form it submits.

    A consequential click on an icon-only control outside any record row has
    no row identity to verify. A backend with this seam can relate the control
    to the fields the program typed into (form ownership, submit role,
    position, and uniqueness; see :mod:`openadapt_flow.submit_binding`): the
    recorder stores that observation, the compiler turns it into a
    :class:`~openadapt_flow.ir.SubmitBinding`, and the runtime arms a guarded
    click only when the live observation matches it. A backend without the
    seam cannot verify a binding, and the runtime refuses such a click.
    """

    def submit_binding_at(self, x: int, y: int) -> Optional[dict[str, Any]]:
        """Record time: the PHI-free binding observation at a point, or None."""
        ...

    def arm_guarded_submit_coordinate(
        self, x: int, y: int, *, binding: "SubmitBinding"
    ) -> None:
        """Verify ``binding`` live and arm the guarded click, or refuse."""
        ...


@runtime_checkable
class FocusedElementActuationLeaseBackend(Protocol):
    """Optional focused-control binding layered onto a remote frame lease.

    Native backends that already use :class:`RemoteActuationBackend` for an
    exact frame/window lease can additionally bind the freshly resolved target
    point to one accessibility-focused element before final identity readback.
    Delivery must refuse if that opaque element changes while the pixels remain
    indistinguishable.
    """

    def arm_focused_element_lease(self, x: int, y: int) -> None:
        """Bind the current focused element to the resolved target point."""
        ...

    def cancel_focused_element_lease(self) -> None:
        """Cancel an unconsumed focused-element binding."""
        ...


@runtime_checkable
class NativeKeyboardLeaseBackend(Protocol):
    """A backend exposes actual native focus and its current one-shot lease."""

    def native_keyboard_lease_available(self) -> bool: ...

    def guarded_keyboard_target_fingerprint(self) -> Optional[str]: ...


@runtime_checkable
class GuardedKeyboardActionBackend(Protocol):
    """Optional browser-local focus/record lease for consequential keyboard I/O.

    The backend arms the exact focused element and its identity-bearing record
    before the runtime's final identity observation. Focus changes or any
    target/record mutation invalidate the one-shot lease before a key or text
    input can be delivered.
    """

    def guarded_keyboard_frame(self) -> bytes:
        """Capture the exact frame without mutating focused-element caret state."""
        ...

    def arm_guarded_keyboard(self, x: int, y: int) -> None:
        """Bind the focused element at the freshly resolved identity point."""
        ...

    def cancel_guarded_keyboard(self) -> None:
        """Cancel and clean any unconsumed guarded-keyboard binding."""
        ...

    def press_guarded(
        self,
        key: str,
        *,
        expected_frame_sha256: str,
    ) -> "ActionDeliveryReceipt":
        """Deliver one key/chord to the pre-identity focused-element lease."""
        ...

    def type_text_guarded(
        self,
        text: str,
        *,
        expected_frame_sha256: str,
    ) -> "ActionDeliveryReceipt":
        """Type into the pre-identity focused-element lease."""
        ...


@runtime_checkable
class TextValueBackend(Protocol):
    """Optional exact readback for the editable control under a point.

    A screenshot/OCR verifier cannot reliably distinguish a long unrendered
    value from password dots or platform-specific glyph noise. Backends with a
    structural accessibility surface can return the control's current value so
    the runtime can confirm text delivery without weakening to pixel change.
    The value is compared in memory only and must never be logged.
    """

    def text_value_at(self, x: int, y: int) -> Optional[str]:
        """Return the exact editable value, or None when unavailable."""
        ...

    def focused_text_value(self) -> Optional[str]:
        """Return the exact focused editable value, or None."""
        ...


@runtime_checkable
class DisplayedTextBackend(Protocol):
    """Optional read of the text an element shows, from the page structure.

    Used by a read-back the person demonstrated: a marked field is read from
    the DOM (or the accessibility tree) of the element under its center
    instead of by OCR. The text is compared in memory and never logged.
    """

    def displayed_text_at(self, x: int, y: int) -> Optional[str]:
        """Return the element's displayed text or value, or None."""
        ...


@runtime_checkable
class NativeSelectBackend(Protocol):
    """One exact HTML selection under the existing structural target lease."""

    def select_native_option_guarded(
        self,
        contract: "NativeSelectContract",
        *,
        locator: "StructuralLocator",
        handle: "StructuralHandle",
    ) -> "ActionDeliveryReceipt": ...

    def native_selected_option_at(self, x: int, y: int) -> Optional[dict[str, Any]]:
        """Read the committed option only while the delivered target is continuous."""
        ...


@runtime_checkable
class ChoiceBackend(Protocol):
    """Choose a dropdown option by its label or value (docs/CHOICES.md).

    ``choose_option`` may raise :class:`ChoiceRefused` only before every
    backend-owned mutation. After opening, search, assignment or option input,
    failures raise :class:`ActionDeliveryUncertain`. A successful choice has a
    stable shown and independent committed value; later confirmation remains
    an observation, never permission to repeat input.
    """

    def choose_option(
        self, contract: Any, wanted: str, *, point: tuple[int, int]
    ) -> dict[str, Any]: ...

    def confirm_choice(self) -> bool:
        """Read the chosen option back once more on the settled page."""
        ...


@runtime_checkable
class SelectOptionBackend(Protocol):
    """Atomic parameterized option selection for opaque/native controls.

    Implementations keep the type-ahead text and Enter/Tab commit under one
    input/focus lease. This protocol reports delivery only; the runtime still
    requires the intended committed value inside a compiler-qualified readback
    band mapped onto the freshly re-resolved live field before continuing.
    """

    def select_option(self, text: str, commit_key: str) -> None:
        """Type ``text`` and commit it with Enter/Tab as one input operation."""
        ...


@runtime_checkable
class GuardedSelectOptionBackend(Protocol):
    """Exact option selection bound to a fresh target/frame observation."""

    def select_option_guarded(
        self,
        text: str,
        commit_key: str,
        *,
        target_point: "Point",
        expected_frame_sha256: str,
    ) -> "ActionDeliveryReceipt":
        """Deliver text+commit and return a typed delivery-only receipt."""
        ...


@runtime_checkable
class RemoteActuationBackend(Protocol):
    """Optional two-phase actuation seam for opaque remote surfaces.

    A remote backend implements this when input crosses an RDP/Citrix/VDI
    boundary whose guest-side focus and contents can change after ordinary
    target resolution.  The method acquires the exact remote client/session,
    validates readiness, and captures the frame that the runtime must
    re-resolve immediately before a consequential action.

    The backend owns a one-shot content lease for the returned frame.  Its next
    input method captures once more under the backend input lock and refuses
    before the first input edge if the window/session, dimensions, readiness,
    or exact frame content changed.  A sealed remote frame contract can exclude
    reviewed volatile regions from a derived comparison.  Raw frame evidence
    and the exact lease stay unmodified.  The lease is consumed once so a
    multi-character type or double-click gesture cannot invalidate itself.
    """

    def acquire_actuation_frame(self) -> bytes:
        """Acquire focus/readiness and return the freshly leased PNG frame."""
        ...


@runtime_checkable
class RemoteFrameContractBackend(Protocol):
    """Optional pre-input protected-region binding for remote comparison masks."""

    def arm_remote_frame_contract(
        self, *, protected_regions: tuple[tuple[int, int, int, int], ...]
    ) -> None: ...


@runtime_checkable
class FreshActuationReacquisitionBackend(Protocol):
    """Reset one proved zero-input invalidation for bounded reacquisition.

    The runtime calls this seam only after :class:`FreshActuationRequired`.
    Implementations must refuse every lease state except the typed invalidated
    state.  The reset grants no actuation authority; the runtime must repeat
    its complete fresh-frame, target, identity, and authorization checks before
    another delivery attempt.
    """

    def reset_fresh_actuation_state(self) -> None:
        """Clear one typed invalidation so a complete fresh lease can be made."""
        ...


@runtime_checkable
class PageCloseExpectationBackend(Protocol):
    """Optional seam for a click that closes its own popup.

    A popup or tab that a step opened can close itself from the click that
    finishes it (an approval or sign-in window). The browser may then report
    the page closed while the click is still being delivered. Without an
    expectation, that error leaves delivery uncertain. The runtime arms an
    expectation only for a step whose recording shows it closed its page
    (``Step.closes_surface``); the backend then counts the click as delivered
    only when the page was open before the click, the browser reports the
    page closed, and the page is confirmed closed afterwards.
    """

    def expect_page_close(self) -> None:
        """Expect the next click on this page to close it. One-shot."""
        ...

    def cancel_page_close(self) -> None:
        """Drop an unconsumed expectation."""
        ...

    def page_closed(self) -> bool:
        """Whether this page surface has closed."""
        ...


@runtime_checkable
class PreparedPointerActuationBackend(Protocol):
    """Optional pointer pre-positioning for opaque remote-display clients.

    Moving a remote cursor can legitimately repaint hover, caret, or remote
    cursor pixels.  A backend implementing this seam positions the pointer
    *before* the runtime acquires its final consequential actuation frame.  The
    runtime then re-resolves the target and identity on that post-hover frame;
    delivery must use the same prepared point without another pointer move.
    """

    def prepare_pointer_actuation(self, x: int, y: int) -> None:
        """Position the pointer without pressing a button or claiming success."""
        ...


@runtime_checkable
class PointerHoverBackend(Protocol):
    """Optional: rest the pointer on a point without pressing a button.

    Used to read a control's hover response (highlight, tooltip, status-bar
    text) before an icon-only click on a pixel surface
    (:mod:`openadapt_flow.runtime.hover_evidence`), and by the recorder to
    capture that response. Emits no button edge.
    """

    def hover(self, x: int, y: int) -> None: ...


@runtime_checkable
class RichPointerActionBackend(Protocol):
    """Pointer actions beyond the primary/double click contract."""

    def right_click(self, x: int, y: int) -> None: ...

    def drag(self, x: int, y: int, end_x: int, end_y: int) -> None: ...


@runtime_checkable
class GuardedDragActionBackend(Protocol):
    """Consume a pre-identity coordinate lease for one exact drag."""

    def drag_guarded(
        self,
        x: int,
        y: int,
        end_x: int,
        end_y: int,
        *,
        expected_frame_sha256: str,
    ) -> "ActionDeliveryReceipt": ...


@runtime_checkable
class GuardedRemotePointerActionBackend(Protocol):
    """Consume one exact remote frame lease for a pointer gesture.

    The receipt proves which freshly observed frame and point received the
    input. It does not prove the workflow outcome. Postconditions and effect
    verification remain authoritative.
    """

    def click_guarded(
        self,
        x: int,
        y: int,
        *,
        expected_frame_sha256: str,
        double: bool = False,
    ) -> "ActionDeliveryReceipt": ...

    def right_click_guarded(
        self,
        x: int,
        y: int,
        *,
        expected_frame_sha256: str,
    ) -> "ActionDeliveryReceipt": ...

    def drag_guarded(
        self,
        x: int,
        y: int,
        end_x: int,
        end_y: int,
        *,
        expected_frame_sha256: str,
    ) -> "ActionDeliveryReceipt": ...


@runtime_checkable
class Backend(Protocol):
    @property
    def viewport(self) -> tuple[int, int]:
        """(width, height) of the screen surface in pixels."""
        ...

    def screenshot(self) -> bytes:
        """Return the current frame as PNG bytes."""
        ...

    def click(self, x: int, y: int, *, double: bool = False) -> None: ...

    def type_text(self, text: str) -> None:
        """Type text into the currently focused element."""
        ...

    def press(self, key: str) -> None:
        """Press a key or chord, e.g. 'Enter', 'Tab', 'Meta+a'."""
        ...

    def scroll(self, dx: int, dy: int) -> None:
        """Scroll by (dx, dy) pixels — a wheel gesture at the current
        pointer position (positive dy scrolls content up / view down)."""
        ...
