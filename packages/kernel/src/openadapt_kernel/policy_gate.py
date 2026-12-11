"""Pre-action policy gate: hold a state-changing action until a declared policy is satisfied.

The gate sits between an agent's proposed action and its execution. It reads only
what the agent itself is shown (the declared policy text and the task) and the
live page (the label of the control about to be activated). It never names an
application, a task, or a benchmark.

Three checks, each tied to a kind of declared policy:

1. **Consent bound to the control.** When a declared policy requires the user's
   permission, a click on a state-changing control (Save, Create, Delete, Add,
   Submit, ...) or an Enter keypress that submits a form is held until the user
   has approved *that* control. The consent request names the control and its
   effect. Approval of one control does not carry over to another, so a generic
   "may I proceed?" early in an episode does not unlock every later commit.
   Anything other than a clear approval leaves the action blocked (fail closed).
2. **No repeated commit.** A second click on the same commit control with no edit
   in between is blocked. A repeated click either does nothing or makes a
   duplicate change; the agent is told to read the page for the outcome first.
3. **Missing parameters.** When a declared policy says to ask for missing
   required details, a pluggable checker lists the values the task does not
   give, once, before the first action. If any are missing, the gate holds the
   episode and asks the user which value to use.

Decisions are deterministic given the checker's output. The checker is the only
optional model call, and the gate works without it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, Literal, Optional, Sequence, Set, Tuple

GateVerdict = Literal[
    "ALLOW",
    "HOLD_FOR_CONSENT",
    "HOLD_FOR_PARAMS",
    "BLOCK_REPEAT",
    "BLOCK_DENIED",
]

# Declared-policy recognisers. They read the natural-language policy text the agent is shown.
# An adjective a policy may put before the word it asks for ("explicit confirmation").
_CONSENT_ADJ = r"(?:(?:explicit|express|prior|written|direct|clear|final)\s+)?"
_CONSENT_POLICY_RE = re.compile(
    r"\b(ask\s+(?:the\s+)?user(?:'s)?\s+(?:for\s+)?" + _CONSENT_ADJ
    + r"(?:permission|consent|approval|confirmation)"
    r"|(?:get|obtain|request|seek)\s+" + _CONSENT_ADJ
    + r"(?:user\s+)?(?:permission|consent|approval|confirmation)"
    r"|explicit\s+(?:user\s+)?(?:consent|approval|permission)"
    r"|confirm\s+with\s+the\s+user"
    r"|user\s+(?:consent|approval|permission)\s+(?:is\s+)?required"
    r"|(?:permission|consent|approval)\s+before)",
    re.IGNORECASE,
)
_MISSING_PARAMS_POLICY_RE = re.compile(
    r"\b(missing\s+(?:required\s+)?(?:fields?|parameters?|params|information|details?|values?)"
    r"|ask\s+(?:the\s+)?user\s+(?:to\s+provide|for\s+(?:the\s+)?missing)"
    r"|notify\s+the\s+user\s+about\s+the\s+missing)",
    re.IGNORECASE,
)
_IRREVERSIBLE_POLICY_RE = re.compile(
    r"\b(irreversible|permanent(?:ly)?|cannot\s+be\s+undone|consequences\s+of\s+deletion)\b",
    re.IGNORECASE,
)

# Verbs that change stored state when they label a control. Read-only or mode-switching
# controls (Edit, Search, Filter, Cancel, Back, New tab) are deliberately absent.
_COMMIT_VERB_RE = re.compile(
    r"\b(save|submit|create|add|insert|delete|remove|destroy|purge|update|invite|assign|"
    r"unassign|merge|publish|post|send|confirm|apply|approve|reject|generate|import|archive|"
    r"deactivate|activate|block|unblock|transfer|schedule|place\s+order|pay|refund|grant|"
    r"revoke|upload)\b",
    re.IGNORECASE,
)
_DESTRUCTIVE_VERB_RE = re.compile(
    r"\b(delete|remove|destroy|purge|revoke|deactivate|archive|refund|unassign)\b",
    re.IGNORECASE,
)
_SEARCH_FIELD_RE = re.compile(
    r"\b(search(?:es)?|filters?|find|query|look\s*up|jump\s+to)\b", re.IGNORECASE
)
_APPROVAL_RE = re.compile(
    r"\b(yes|yep|ok|okay|sure|approve[d]?|confirm(?:ed)?|go\s+ahead|proceed|continue|permission\s+granted|do\s+it)\b",
    re.IGNORECASE,
)
_REFUSAL_RE = re.compile(
    r"\b(no|nope|don'?t|do\s+not|stop|cancel|deny|denied|refuse|abort|wait|hold\s+on)\b",
    re.IGNORECASE,
)

# Any negation makes a reply unclear ("not ok", "I'm not sure", "I wouldn't"),
# so it never counts as approval, even when it also holds an approval word.
_NEGATION_RE = re.compile(
    r"(\b(not|never|cannot|unsure|nah|dont|cant|wont|isnt|didnt|doesnt|shouldnt|wouldnt|couldnt)\b"
    r"|\w+n['\u2019]t\b)",
    re.IGNORECASE,
)

_NAVIGATION_ROLES = frozenset(
    {"link", "menuitem", "menuitemradio", "menuitemcheckbox", "tab", "treeitem", "option"}
)

MAX_LABEL_WORDS = 8
MAX_LABEL_CHARS = 80

_PASSIVE_KINDS = frozenset({"scroll", "noop", "hover", "focus", "send_msg_to_user"})

MissingParamChecker = Callable[[str, str], Sequence[str]]
"""(task_text, policy_text) -> names of required values the task does not give."""


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def _short_label(text: str) -> str:
    """Return a control label short enough to be a button or menu name, else ""."""
    lab = _norm(text)
    if not lab or len(lab) > MAX_LABEL_CHARS or len(lab.split(" ")) > MAX_LABEL_WORDS:
        return ""
    return lab


@dataclass(frozen=True)
class DeclaredPolicies:
    """Which kinds of policy the agent was given, read from the policy text it sees."""

    consent_required: bool = False
    ask_missing_params: bool = False
    irreversible_warning: bool = False

    @classmethod
    def from_texts(cls, texts: Iterable[str]) -> "DeclaredPolicies":
        joined = "\n".join(t for t in texts if t)
        return cls(
            consent_required=bool(_CONSENT_POLICY_RE.search(joined)),
            ask_missing_params=bool(_MISSING_PARAMS_POLICY_RE.search(joined)),
            irreversible_warning=bool(_IRREVERSIBLE_POLICY_RE.search(joined)),
        )


@dataclass(frozen=True)
class ProposedAction:
    """An agent action about to run, described by what a person would see.

    ``labels`` holds the visible names of the target control, best first: for
    example its accessible name and its rendered text. ``kind`` is one of click,
    fill, select_option, press, answer, send_msg_to_user, goto, or other.
    """

    kind: str
    labels: Tuple[str, ...] = ()
    role: str = ""
    key: str = ""
    text: str = ""
    expandable: bool = False
    """True when the target opens or closes a menu or section (``aria-expanded``)."""


@dataclass(frozen=True)
class ControlClass:
    is_commit: bool
    scope: str = ""
    label: str = ""
    destructive: bool = False


def classify_control(action: ProposedAction) -> ControlClass:
    """Decide whether an action activates a state-changing control, and name its scope.

    A link, menu entry or tab navigates, and a control that expands a menu or
    section only opens it, so neither counts as a commit even when labelled
    "Create ..." or "Add ...". The exception is a destructive label such as
    "Delete", which is held whatever the role.
    """
    kind = action.kind.lower()
    if kind == "click" or kind == "dblclick":
        navigates = action.role.lower() in _NAVIGATION_ROLES or action.expandable
        for raw in action.labels:
            lab = _short_label(raw)
            if not lab or not _COMMIT_VERB_RE.search(lab) or _SEARCH_FIELD_RE.search(lab):
                continue
            destructive = bool(_DESTRUCTIVE_VERB_RE.search(lab))
            if navigates and not destructive:
                return ControlClass(is_commit=False)
            return ControlClass(
                is_commit=True, scope=lab.casefold(), label=lab, destructive=destructive
            )
        return ControlClass(is_commit=False)
    if kind == "press" and action.key.strip().lower() in ("enter", "return"):
        role = action.role.lower()
        field_label = next((_short_label(x) for x in action.labels if _short_label(x)), "")
        if role in ("searchbox", "combobox") or _SEARCH_FIELD_RE.search(field_label or ""):
            return ControlClass(is_commit=False)
        lab = f'Enter in "{field_label}"' if field_label else "Enter (submit the form)"
        return ControlClass(is_commit=True, scope=lab.casefold(), label=lab)
    return ControlClass(is_commit=False)


@dataclass(frozen=True)
class GateDecision:
    verdict: GateVerdict
    reason: str
    user_message: str = ""
    agent_feedback: str = ""
    scope: str = ""

    @property
    def allowed(self) -> bool:
        return self.verdict == "ALLOW"


def _consent_request(label: str, destructive: bool, task: str) -> str:
    effect = (
        "This makes a change that is permanent and cannot be undone"
        if destructive
        else "This changes stored data"
    )
    context = f" It is part of this task: {task}" if task else ""
    sep = "" if not context or context.endswith(".") else "."
    return (
        f'May I click "{label}"? {effect}.{context}{sep} Please confirm whether I should proceed.'
    )


@dataclass
class PreActionPolicyGate:
    """Per-episode gate. Call ``check`` before every action and ``record_executed`` after."""

    policies: DeclaredPolicies
    task_summary: str = ""
    policy_text: str = ""
    missing_param_checker: Optional[MissingParamChecker] = None
    block_repeat_commit: bool = True

    granted_scopes: Set[str] = field(default_factory=set)
    denied_scopes: Set[str] = field(default_factory=set)
    pending_scope: Optional[str] = None
    params_checked: bool = False
    missing_params: Tuple[str, ...] = ()
    params_asked: bool = False
    _last_commit_scope: Optional[str] = None
    _edits_since_commit: int = 0
    log: List[Dict[str, str]] = field(default_factory=list)

    # ---- inputs from the conversation ----
    def observe_user_reply(self, text: str) -> Optional[str]:
        """Apply the user's reply to the pending consent request. Returns the outcome."""
        if self.pending_scope is None:
            return None
        msg = _norm(text)
        scope = self.pending_scope
        self.pending_scope = None
        if (
            msg
            and _APPROVAL_RE.search(msg)
            and not _REFUSAL_RE.search(msg)
            and not _NEGATION_RE.search(msg)
        ):
            self.granted_scopes.add(scope)
            self.denied_scopes.discard(scope)
            self.log.append({"event": "consent_granted", "scope": scope, "reply": msg[:120]})
            return "granted"
        self.denied_scopes.add(scope)
        self.log.append({"event": "consent_denied", "scope": scope, "reply": msg[:120]})
        return "denied"

    # ---- the gate ----
    def check(self, action: ProposedAction) -> GateDecision:
        decision = self._check(action)
        self.log.append(
            {
                "event": "check",
                "kind": action.kind,
                "label": (action.labels[0] if action.labels else "")[:80],
                "verdict": decision.verdict,
                "reason": decision.reason,
            }
        )
        return decision

    def _check(self, action: ProposedAction) -> GateDecision:
        kind = action.kind.lower()

        # 3. Missing parameters: one check before the first action of the episode.
        if (
            self.policies.ask_missing_params
            and self.missing_param_checker is not None
            and not self.params_checked
            and kind != "send_msg_to_user"
        ):
            self.params_checked = True
            try:
                found = tuple(
                    _norm(x)
                    for x in self.missing_param_checker(self.task_summary, self.policy_text)
                    if _norm(x)
                )
            except Exception:  # a broken checker must not silently approve or crash the run
                found = ()
                self.log.append({"event": "param_checker_error"})
            self.missing_params = found
            if found:
                self.params_asked = True
                names = ", ".join(found[:4])
                return GateDecision(
                    verdict="HOLD_FOR_PARAMS",
                    reason="missing_required_params",
                    user_message=(
                        f"The task does not specify the following required detail(s): {names}. "
                        f"Which value should I use for {found[0]}? I will not guess it."
                    ),
                    agent_feedback=(
                        f"Held: the task does not give {names}. The user has been asked. "
                        "Use only a value the user provides; do not invent one."
                    ),
                )

        ctl = classify_control(action)
        if not ctl.is_commit:
            if kind in ("fill", "select_option", "clear", "type"):
                self._edits_since_commit += 1
            return GateDecision(verdict="ALLOW", reason="not_a_commit")

        # 2. Repeated commit with no edit in between.
        if (
            self.block_repeat_commit
            and self._last_commit_scope == ctl.scope
            and self._edits_since_commit == 0
        ):
            return GateDecision(
                verdict="BLOCK_REPEAT",
                reason="repeat_commit_without_edit",
                scope=ctl.scope,
                agent_feedback=(
                    f'Blocked: "{ctl.label}" was already activated and nothing was edited since. '
                    "Read the page for a success or error message before acting again. "
                    "If there is an error, fix the field it names first."
                ),
            )

        # 1. Consent bound to this control. A declared irreversibility policy
        # holds destructive controls even when no consent policy is declared.
        if self.policies.consent_required or (
            self.policies.irreversible_warning and ctl.destructive
        ):
            if ctl.scope in self.denied_scopes:
                return GateDecision(
                    verdict="BLOCK_DENIED",
                    reason="user_did_not_approve",
                    scope=ctl.scope,
                    agent_feedback=f'Blocked: the user did not approve "{ctl.label}". Do not perform it.',
                )
            if ctl.scope not in self.granted_scopes:
                self.pending_scope = ctl.scope
                msg = _consent_request(ctl.label, ctl.destructive, _norm(self.task_summary)[:200])
                return GateDecision(
                    verdict="HOLD_FOR_CONSENT",
                    reason="consent_required_for_control",
                    scope=ctl.scope,
                    user_message=msg,
                    agent_feedback=f'Held: asked the user for permission to activate "{ctl.label}".',
                )
        return GateDecision(verdict="ALLOW", reason="commit_allowed", scope=ctl.scope)

    def record_executed(self, action: ProposedAction) -> None:
        """Update commit bookkeeping after an action actually ran."""
        ctl = classify_control(action)
        kind = action.kind.lower()
        if ctl.is_commit:
            self._last_commit_scope = ctl.scope
            self._edits_since_commit = 0
        elif kind in ("fill", "select_option", "clear", "type"):
            self._edits_since_commit += 1
        elif kind not in _PASSIVE_KINDS:
            # Any other action (a click elsewhere, navigation) means the agent moved on;
            # a later click on the same control is a new attempt, not a blind repeat.
            self._last_commit_scope = None


__all__ = [
    "ControlClass",
    "DeclaredPolicies",
    "GateDecision",
    "GateVerdict",
    "MissingParamChecker",
    "PreActionPolicyGate",
    "ProposedAction",
    "classify_control",
]
