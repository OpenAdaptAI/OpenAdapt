"""Job identity: what a piece of work is, apart from who or what does it.

* :class:`JobSpecification` says what must be true afterwards, what must not
  change, who approves, when to stop and how the result is checked. It has no
  field for steps, coordinates, verifier settings, the worker or a record's
  values, so replacing the worker or redrawing the screen never changes
  :func:`compute_job_digest`.
* :class:`JobBinding` ties one run to a job. It goes on the run's signed
  receipt as ``predicate.job_binding`` (:mod:`openadapt_types.receipt`).

**The digest.** SHA-256 over the specification's canonical JSON: every field
present (``deadline_hours`` is ``null`` when unset), keys sorted, no extra
whitespace, UTF-8, and RFC 8785 number form (``24.0`` is ``24``), so Python and
JavaScript compute the same bytes. List order counts, so a list is given as a
list or tuple: a set, whose order varies between processes, is refused.

**Privacy.** A job digest is not salted: anyone who can guess the
specification can confirm the guess. :func:`compute_salted_job_digest` gives a
value that can't be guessed that way, but only where it is shown *instead of*
``job_digest`` and the salt stays private. A receipt's ``job_binding`` always
carries ``job_digest``, and its public card shares the same signed payload, so
adding ``salted_job_digest`` there doesn't hide the job.
"""

from __future__ import annotations

import hashlib
import re
from typing import Annotated, Any, Final, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator

from openadapt_types.report_digest import jcs

JOB_SPEC_SCHEMA: Final = "openadapt.job-spec/v1"

_JOB_DIGEST: Final = r"^sha256:[0-9a-f]{64}$"
_JOB_DIGEST_RE = re.compile(_JOB_DIGEST[1:-1])
#: An opaque id: never free text, a URL or a name with spaces, because it is
#: signed in plain text into a receipt and its public card.
_OPAQUE_ID: Final = r"^[A-Za-z0-9._:-]{1,80}$"

#: Text with at least one character that isn't whitespace.
NonBlank = Annotated[StrictStr, Field(pattern=r"\S")]
JobDigest = Annotated[StrictStr, Field(pattern=_JOB_DIGEST)]
OpaqueId = Annotated[StrictStr, Field(pattern=_OPAQUE_ID)]

MinimumCheck = Literal[
    "post_save_screen", "fresh_session_reopen", "independent_readback"
]
WorkerKind = Literal[
    "compiled_replay",
    "local_vlm",
    "external_agent",
    "api",
    "human",
    "read_only_reconciler",
]


class _Closed(BaseModel):
    # Instances are checked again wherever one is validated:
    # ``model_copy(update=...)`` and ``model_construct`` don't check anything.
    model_config = ConfigDict(
        extra="forbid", frozen=True, revalidate_instances="always"
    )


class JobSpecification(_Closed):
    """What a job must achieve, whoever or whatever does it."""

    schema_version: Literal["openadapt.job-spec/v1"] = "openadapt.job-spec/v1"
    job_id: NonBlank
    title: NonBlank
    required_outcomes: tuple[NonBlank, ...] = Field(min_length=1)
    prohibited_changes: tuple[NonBlank, ...] = ()
    approval_policy: NonBlank
    stop_rules: tuple[NonBlank, ...] = ()
    minimum_check: MinimumCheck
    deadline_hours: Optional[float] = Field(
        default=None, gt=0, allow_inf_nan=False, strict=True
    )

    @field_validator(
        "required_outcomes", "prohibited_changes", "stop_rules", mode="before"
    )
    @classmethod
    def _ordered(cls, value: Any) -> Any:
        # Before the tuple conversion, which accepts a set in whatever order
        # this process's hash seed gives it.
        if not isinstance(value, (list, tuple)):
            raise ValueError("give a list or tuple: order counts in the job digest")
        return value


class JobBinding(_Closed):
    """Which job, which item of work and which attempt one run was."""

    job_digest: JobDigest
    #: The inbound work item: the same on every attempt at it.
    obligation_id: OpaqueId
    #: This execution attempt: different on every attempt.
    attempt_id: OpaqueId
    #: What did the work, as the caller declared it.
    worker_kind: WorkerKind
    salted_job_digest: Optional[JobDigest] = None

    def wire_dict(self) -> dict[str, str]:
        """The signed form: ``salted_job_digest`` is left out when unset."""
        return self.model_dump(mode="json", exclude_none=True)


def compute_job_digest(spec: JobSpecification) -> str:
    """``sha256:<64 hex>`` over the specification's canonical JSON.

    Raises ``ValidationError`` for a specification that isn't valid, however it
    was made."""
    checked = JobSpecification.model_validate(spec)
    canonical = jcs(checked.model_dump(mode="json"))
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def compute_salted_job_digest(job_digest: str, salt: str) -> str:
    """``sha256:<64 hex>`` over ``<salt>:<job_digest>``.

    Use a random salt (``secrets.token_hex(32)``) and keep it private: a short
    or published salt can be guessed along with the job.
    """
    if not _JOB_DIGEST_RE.fullmatch(job_digest):
        raise ValueError("a job digest is sha256: and 64 lower-case hex")
    if not salt:
        raise ValueError("a salted job digest needs a salt")
    return (
        "sha256:" + hashlib.sha256(f"{salt}:{job_digest}".encode("utf-8")).hexdigest()
    )


__all__ = [
    "JOB_SPEC_SCHEMA",
    "JobBinding",
    "JobSpecification",
    "MinimumCheck",
    "WorkerKind",
    "compute_job_digest",
    "compute_salted_job_digest",
]
