"""Request workbench: isolated workspaces, cited drafts, approvals and learning.

One engine handles every kind of request. What differs between a support
ticket, a referral and a denied claim is data in ``vertical_packs``; nothing
here checks which pack it has.

- Each workspace has its own folder under ``<data_dir>/clients/<workspace_id>/``.
  Search, drafts and learned rules never read another workspace's folder.
- Local documents are searched with BM25 in this process, and a citation names
  the exact file and lines.
- A draft says whether a model or the pack's template wrote it. Before a remote
  model call, the pack's patterns replace sensitive values in the whole prompt:
  the request, the document excerpts and the learned rules.
- Learned rules and notes are internal. They never go into the reply.
- Approving a draft needs the saved draft itself, in its own workspace, once.
  It saves the text and any rule. It sends nothing and runs nothing.

The module, folder and older command names say "ticket" and "client" because
existing installs use them.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from openadapt_desktop.private_fs import ensure_private_dir
from openadapt_desktop.private_fs import read_private_text as _read_private_text_nofollow
from openadapt_desktop.private_fs import write_private_text as _write_private_text
from openadapt_desktop.triage_service import (
    ModelUnavailable,
    TriageService,
    collect_workflow_inputs,
    detect_prompt_injection_lines,
    shared_triage_service,
    validate_extracted_parameters,
)
from openadapt_desktop.vertical_packs import (
    BUILTIN_PACKS,
    DEFAULT_PACK_ID,
    ROLE_CATEGORY,
    ROLE_DETAIL,
    ROLE_NOTES,
    ROLE_REPLY,
    ROLE_STEPS,
    ROLE_SUMMARY,
    VerticalPack,
    VerticalPackRegistry,
)
from openadapt_desktop.work_request import (
    WorkRequest,
    build_receipt_proof_report,
    build_work_request,
    scope_values,
)

_DRAFT_ID_RE = re.compile(r"^draft-[0-9a-f]{10}$")
#: After this long the request may have changed, so a draft needs a new analysis.
DRAFT_MAX_AGE_S = 7 * 24 * 3600
_DRAFT_NOT_FOUND = "OpenAdapt has no draft with that id in this workspace."

_CLIENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9._-]{1,}")
_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "that",
        "this",
        "from",
        "have",
        "into",
        "when",
        "then",
        "your",
        "user",
        "will",
        "cannot",
        "after",
        "before",
        "their",
        "they",
        "them",
        "were",
        "been",
        "about",
        "into",
        "please",
    }
)

def validate_client_id(client_id: str) -> str:
    slug = str(client_id or "").strip().lower()
    if not _CLIENT_ID_RE.match(slug):
        raise ValueError(
            "client_id must be 1-48 lowercase letters, digits, hyphens, or underscores."
        )
    return slug


def _clean_domains(domains: Any) -> list[str]:
    if isinstance(domains, str):
        domains = domains.split(",")
    if not isinstance(domains, Sequence):
        return []
    cleaned = (str(item).strip().lower().removeprefix("*.") for item in domains)
    return list(dict.fromkeys(item for item in cleaned if item))[:50]


def _tokenize(text: str) -> list[str]:
    return [t for t in _TOKEN_RE.findall(text.lower()) if t not in _STOPWORDS]


@dataclass(frozen=True)
class KBChunk:
    chunk_id: str
    source_file: str
    heading: str
    line_start: int
    line_end: int
    text: str


class LocalKBIndex:
    """Pure-Python BM25 retriever scoped strictly to one client's KB directory."""

    def __init__(self, kb_dir: Path) -> None:
        self._kb_dir = Path(kb_dir).resolve()

    def _load_chunks(self) -> list[KBChunk]:
        if not self._kb_dir.is_dir():
            return []
        chunks: list[KBChunk] = []
        for path in sorted(self._kb_dir.iterdir()):
            if not path.is_file() or path.suffix.lower() not in (".md", ".txt"):
                continue
            resolved = path.resolve()
            if self._kb_dir not in resolved.parents:
                continue
            try:
                raw = resolved.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            lines = raw.splitlines()
            heading = resolved.stem
            buf: list[str] = []
            start_line = 1
            idx = 0

            def _flush(end_line: int) -> None:
                nonlocal idx
                text = "\n".join(buf).strip()
                if text:
                    idx += 1
                    chunks.append(
                        KBChunk(
                            chunk_id=f"{resolved.name}#c{idx}",
                            source_file=resolved.name,
                            heading=heading,
                            line_start=start_line,
                            line_end=end_line,
                            text=text,
                        )
                    )

            for line_no, line in enumerate(lines, start=1):
                stripped = line.strip()
                if stripped.startswith("#"):
                    _flush(line_no - 1)
                    heading = stripped.lstrip("#").strip() or resolved.stem
                    buf = [stripped]
                    start_line = line_no
                elif not stripped and len("\n".join(buf)) >= 120:
                    _flush(line_no - 1)
                    buf = []
                    start_line = line_no + 1
                else:
                    if not buf and stripped:
                        start_line = line_no
                    buf.append(line)
            _flush(len(lines))
        return chunks

    def search(self, query: str, *, top_k: int = 3) -> list[dict[str, Any]]:
        chunks = self._load_chunks()
        if not chunks:
            return []
        q_tokens = _tokenize(query)
        if not q_tokens:
            return []

        doc_tokens = [_tokenize(f"{c.heading} {c.text}") for c in chunks]
        avgdl = sum(len(dt) for dt in doc_tokens) / max(len(doc_tokens), 1)
        df: dict[str, int] = {}
        for dt in doc_tokens:
            for tok in set(dt):
                df[tok] = df.get(tok, 0) + 1

        n_docs = len(chunks)
        k1 = 1.5
        b = 0.75
        scored: list[tuple[float, KBChunk]] = []
        for chunk, dt in zip(chunks, doc_tokens):
            if not dt:
                continue
            tf_map: dict[str, int] = {}
            for tok in dt:
                tf_map[tok] = tf_map.get(tok, 0) + 1
            score = 0.0
            dl = len(dt)
            for qt in q_tokens:
                tf = tf_map.get(qt, 0)
                if tf == 0:
                    continue
                idf = math.log(1.0 + (n_docs - df.get(qt, 0) + 0.5) / (df.get(qt, 0) + 0.5))
                denom = tf + k1 * (1.0 - b + b * (dl / max(avgdl, 1.0)))
                score += idf * ((tf * (k1 + 1.0)) / max(denom, 1e-6))
            if score > 0.0:
                scored.append((score, chunk))

        scored.sort(key=lambda item: item[0], reverse=True)
        out: list[dict[str, Any]] = []
        for score, chunk in scored[: max(1, min(top_k, 8))]:
            out.append(
                {
                    "chunk_id": chunk.chunk_id,
                    "source_file": chunk.source_file,
                    "heading": chunk.heading,
                    "line_start": chunk.line_start,
                    "line_end": chunk.line_end,
                    "snippet": chunk.text[:400],
                    "score": round(score, 4),
                }
            )
        return out


def _month(now: float) -> str:
    return time.strftime("%Y-%m", time.gmtime(now))


def _repeats_a_rule(reply: str, rules: Sequence[str]) -> bool:
    """Whether a reply holds a learned rule word for word."""

    def words(text: str) -> str:
        return " " + " ".join(re.findall(r"[^\W_]+", text.lower())) + " "

    plain = words(reply)
    return any(len(rule.split()) >= 3 and words(rule) in plain for rule in rules)


class TicketWorkbenchService:
    """Workspaces, local documents, cited drafts and edit learning for any pack."""

    def __init__(
        self,
        data_dir: Path,
        triage_service: TriageService | None = None,
        packs: VerticalPackRegistry = BUILTIN_PACKS,
    ) -> None:
        self._packs = packs
        self._approval_lock = threading.Lock()
        self._data_dir = Path(data_dir)
        self._clients_root = self._data_dir / "clients"
        self._triage = triage_service or TriageService(self._data_dir)

    def _client_dir(self, client_id: str) -> Path:
        slug = validate_client_id(client_id)
        root = ensure_private_dir(self._clients_root).resolve()
        cdir = (root / slug).resolve()
        if root not in cdir.parents:
            raise ValueError("Invalid client workspace path.")
        return cdir

    def _exists(self, client_id: str) -> bool:
        return self._client_dir(client_id).is_dir()

    def _meta(self, cdir: Path) -> dict[str, Any]:
        try:
            meta = json.loads(_read_private_text_nofollow(cdir / "workspace.json", root=cdir) or "")
        except ValueError:
            return {}
        return meta if isinstance(meta, dict) else {}

    def _pack(self, cdir: Path) -> VerticalPack:
        """The workspace's pack. One made before packs existed is IT support."""
        return self._packs.get(self._meta(cdir).get("pack_id"))

    def _ensure_client(
        self,
        client_id: str,
        display_name: str | None = None,
        pack_id: str = DEFAULT_PACK_ID,
    ) -> Path:
        slug = validate_client_id(client_id)
        cdir = self._client_dir(slug)
        already_existed = cdir.exists()
        ensure_private_dir(cdir)
        ensure_private_dir(cdir / "kb")
        ensure_private_dir(cdir / "drafts")
        meta_path = cdir / "workspace.json"
        if not meta_path.exists() and not already_existed:
            meta = {
                "client_id": slug,
                "pack_id": pack_id,
                "display_name": (display_name or slug).strip() or slug,
                "vdi_session_prefix": f"vdi-{slug}",
                "retention_days": 30,
                "created_at": time.time(),
            }
            _write_private_text(meta_path, json.dumps(meta, indent=2) + "\n")
        mem_path = cdir / "edit_memory.json"
        if not mem_path.exists():
            init_mem = {
                "client_id": slug,
                "learned_rules": [],
                "stats": {
                    "drafts_generated": 0,
                    "accepted_unchanged": 0,
                    "accepted_with_edits": 0,
                    "rejected": 0,
                },
            }
            _write_private_text(mem_path, json.dumps(init_mem, indent=2) + "\n")
        return cdir

    def list_clients(self) -> dict[str, Any]:
        if not self._clients_root.is_dir():
            return {"ok": True, "clients": []}
        clients: list[dict[str, Any]] = []
        for entry in sorted(self._clients_root.iterdir()):
            if not entry.is_dir():
                continue
            meta_path = entry / "workspace.json"
            if not meta_path.exists():
                continue
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            kb_count = (
                len(
                    [
                        p
                        for p in (entry / "kb").iterdir()
                        if p.is_file() and p.suffix.lower() in (".md", ".txt")
                    ]
                )
                if (entry / "kb").is_dir()
                else 0
            )
            try:
                self._prune_decision_book(entry)
            except (OSError, ValueError):
                continue
            mem = self._load_memory(entry)
            # An earlier version saved an invented 6.5 minutes per draft here.
            stats = dict(mem.get("stats", {}))
            stats.pop("estimated_minutes_saved", None)
            clients.append(
                {
                    **meta,
                    "workspace_id": entry.name,
                    "pack_id": meta.get("pack_id") or DEFAULT_PACK_ID,
                    "kb_doc_count": kb_count,
                    "learned_rule_count": len(mem.get("learned_rules", [])),
                    "stats": stats,
                }
            )
        return {"ok": True, "clients": clients}

    def create_client(
        self,
        *,
        client_id: str,
        display_name: str | None = None,
        vdi_session_prefix: str | None = None,
        retention_days: int = 30,
        pack_id: str | None = None,
        allowed_domains: Sequence[str] | None = None,
        must_be_new: bool = False,
    ) -> dict[str, Any]:
        try:
            slug = validate_client_id(client_id)
            pack = self._packs.get(pack_id)
            if must_be_new and self._exists(slug):
                return {"ok": False, "error": f"A workspace named {slug} already exists."}
            if pack_id and self._exists(slug) and self._pack(self._client_dir(slug)) is not pack:
                return {"ok": False, "error": "A workspace can't change to another pack."}
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        cdir = self._ensure_client(slug, display_name=display_name, pack_id=pack.pack_id)
        meta_path = cdir / "workspace.json"
        if meta_path.exists():
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        else:
            meta = {
                "client_id": slug,
                "pack_id": pack.pack_id,
                "display_name": (display_name or slug).strip() or slug,
                "vdi_session_prefix": f"vdi-{slug}",
                "retention_days": 30,
                "created_at": time.time(),
            }
        if display_name is not None and display_name.strip():
            meta["display_name"] = display_name.strip()
        if vdi_session_prefix is not None and vdi_session_prefix.strip():
            meta["vdi_session_prefix"] = vdi_session_prefix.strip()
        if allowed_domains is not None:
            meta["allowed_domains"] = _clean_domains(allowed_domains)
        meta["retention_days"] = max(1, min(int(retention_days), 3650))
        _write_private_text(meta_path, json.dumps(meta, indent=2) + "\n")
        return {"ok": True, "client": meta}

    def seed_synthetic_sandbox(self, pack_id: str | None = None) -> dict[str, Any]:
        """Make the pack's synthetic workspace, with sample documents and requests."""
        try:
            pack = self._packs.get(pack_id)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        sample = pack.sample_workspace
        cdir = self._ensure_client(
            sample.workspace_id, display_name=sample.display_name, pack_id=pack.pack_id
        )
        for filename, content in sample.documents.items():
            _write_private_text(cdir / "kb" / filename, content)
        requests = [dict(item) for item in sample.requests]
        return {
            "ok": True,
            "pack_id": pack.pack_id,
            "client_id": sample.workspace_id,
            "workspace_id": sample.workspace_id,
            "kb_docs": sorted(sample.documents),
            "synthetic_tickets": requests,
            "sample_requests": requests,
        }

    def upsert_kb_doc(self, *, client_id: str, filename: str, content: str) -> dict[str, Any]:
        try:
            slug = validate_client_id(client_id)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        safe_name = Path(str(filename or "").strip()).name
        if not safe_name or not re.match(r"^[A-Za-z0-9._-]{1,80}\.(md|txt)$", safe_name):
            return {
                "ok": False,
                "error": (
                    "KB filename must end with .md or .txt and use only "
                    "letters, digits, '.', '_', or '-'."
                ),
            }
        cdir = self._ensure_client(slug)
        kb_dir = (cdir / "kb").resolve()
        target = (kb_dir / safe_name).resolve()
        if kb_dir not in target.parents:
            return {"ok": False, "error": "Invalid KB document path."}
        _write_private_text(target, str(content or ""))
        return {"ok": True, "client_id": slug, "filename": safe_name, "bytes": len(content or "")}

    def list_kb_docs(self, *, client_id: str) -> dict[str, Any]:
        try:
            cdir = self._client_dir(client_id)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        kb_dir = cdir / "kb"
        if not kb_dir.is_dir():
            return {"ok": True, "client_id": client_id, "docs": []}
        docs = [
            {"filename": p.name, "bytes": p.stat().st_size}
            for p in sorted(kb_dir.iterdir())
            if p.is_file() and p.suffix.lower() in (".md", ".txt")
        ]
        return {"ok": True, "client_id": client_id, "docs": docs}

    def _load_memory(self, cdir: Path) -> dict[str, Any]:
        mem_path = cdir / "edit_memory.json"
        default = {
            "client_id": cdir.name,
            "learned_rules": [],
            "stats": {
                "drafts_generated": 0,
                "accepted_unchanged": 0,
                "accepted_with_edits": 0,
                "rejected": 0,
            },
        }
        if not mem_path.exists():
            return default
        try:
            loaded = json.loads(mem_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                return loaded
        except (OSError, ValueError):
            pass
        return default

    def _save_memory(self, cdir: Path, memory: Mapping[str, Any]) -> None:
        _write_private_text(cdir / "edit_memory.json", json.dumps(dict(memory), indent=2) + "\n")

    def _workspace_retention_days(self, cdir: Path) -> int:
        meta_path = cdir / "workspace.json"
        raw = _read_private_text_nofollow(meta_path, root=cdir)
        if raw is None:
            raise ValueError("Client workspace policy is missing; refusing retention.")
        try:
            meta = json.loads(raw)
        except ValueError as exc:
            raise ValueError(
                f"Client workspace policy is unreadable; refusing retention: {exc}"
            ) from exc
        if not isinstance(meta, dict):
            raise ValueError("Client workspace policy must be a JSON object.")
        raw_days = meta.get("retention_days")
        if isinstance(raw_days, bool) or not isinstance(raw_days, int) or raw_days < 1:
            raise ValueError(
                "Client workspace policy has invalid retention_days; refusing retention."
            )
        return min(raw_days, 3650)

    def _prune_decision_book(
        self, cdir: Path, *, now: float | None = None
    ) -> tuple[list[dict[str, Any]], int]:
        """Purge expired or corrupt Decision Book records under current workspace policy."""
        book_path = cdir / "decision_book.jsonl"
        now_ts = time.time() if now is None else float(now)
        raw = _read_private_text_nofollow(book_path, root=cdir)
        if raw is None:
            return [], 0
        workspace_cap = self._workspace_retention_days(cdir)
        cap_seconds = workspace_cap * 86400.0
        kept_lines: list[str] = []
        kept_records: list[dict[str, Any]] = []
        pruned = 0
        for raw_line in raw.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
                if not isinstance(parsed, dict):
                    pruned += 1
                    continue
                expires_at = float(parsed.get("expires_at", 0.0))
                recorded_at = float(parsed.get("recorded_at", 0.0))
                effective_expiry = min(expires_at, recorded_at + cap_seconds)
                if effective_expiry > now_ts:
                    kept_lines.append(line)
                    kept_records.append(parsed)
                else:
                    pruned += 1
            except (ValueError, TypeError):
                pruned += 1
        if pruned > 0:
            if kept_lines:
                _write_private_text(book_path, "\n".join(kept_lines) + "\n")
            else:
                book_path.unlink(missing_ok=True)
            memory = self._load_memory(cdir)
            memory.setdefault("stats", {})["decision_examples_retained"] = len(kept_records)
            self._save_memory(cdir, memory)
        return kept_records, pruned

    def list_decision_examples(self, *, client_id: str, now: float | None = None) -> dict[str, Any]:
        """Return active, non-expired Decision Book records for ``client_id``."""
        try:
            slug = validate_client_id(client_id)
            cdir = self._client_dir(slug)
            records, pruned = self._prune_decision_book(cdir, now=now)
        except (ValueError, OSError) as exc:
            return {"ok": False, "error": str(exc)}
        return {
            "ok": True,
            "client_id": slug,
            "examples": records,
            "pruned_expired": pruned,
        }

    def _prune_drafts(self, cdir: Path, *, now: float) -> None:
        """Delete drafts older than the workspace keeps them.

        Without a readable policy nothing is deleted.
        """
        try:
            cutoff = now - self._workspace_retention_days(cdir) * 86400.0
        except (OSError, ValueError):
            return
        for path in (cdir / "drafts").glob("draft-*.json"):
            try:
                if not path.is_symlink() and path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError:
                continue

    def get_edit_memory(self, *, client_id: str) -> dict[str, Any]:
        try:
            cdir = self._client_dir(client_id)
            self._prune_decision_book(cdir)
        except (ValueError, OSError) as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, **self._load_memory(cdir)}

    def analyze_and_draft(
        self,
        *,
        client_id: str,
        ticket_text: str = "",
        workflows: Sequence[Mapping[str, Any]] = (),
        workflow_inputs: Mapping[str, Sequence[Any]] | None = None,
        allowed_domains: Sequence[str] = (),
        chat_transport: Callable[..., dict[str, Any]] | None = None,
        pack_id: str | None = None,
        scope: Mapping[str, Any] | None = None,
        document: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Read one request, match a workflow, and draft with cited local documents.

        ``document`` may hold ``document_path``, or ``document_name`` and
        ``document_base64``. ``allowed_domains`` adds to the workspace's own.
        """
        try:
            slug = validate_client_id(client_id)
            if not self._exists(slug):
                return {"ok": False, "error": "Create this workspace first."}
            cdir = self._ensure_client(slug)
            pack = self._pack(cdir)
            if pack_id and pack_id != pack.pack_id:
                return {"ok": False, "error": f"This workspace handles {pack.display_name}."}
            request = build_work_request(
                pack,
                workspace_id=slug,
                text=str(ticket_text or ""),
                scope=scope,
                upload_dir=cdir,
                **(document or {}),
            )
        except (ValueError, OSError) as exc:
            return {"ok": False, "error": str(exc)}
        return self._draft(
            cdir,
            pack,
            request,
            workflows=workflows,
            workflow_inputs=workflow_inputs or {},
            domains=[
                *_clean_domains(self._meta(cdir).get("allowed_domains") or ()),
                *_clean_domains(allowed_domains),
            ],
            transport=chat_transport,
        )

    def _draft(
        self,
        cdir: Path,
        pack: VerticalPack,
        request: WorkRequest,
        *,
        workflows: Sequence[Mapping[str, Any]],
        workflow_inputs: Mapping[str, Sequence[Any]],
        domains: Sequence[str],
        transport: Callable[..., dict[str, Any]] | None,
    ) -> dict[str, Any]:
        text = request.raw_text
        self._prune_drafts(cdir, now=request.received_at)
        citations = LocalKBIndex(cdir / "kb").search(text, top_k=3)
        memory = self._load_memory(cdir)
        learned_rules = [
            str(r.get("rule", "")).strip()
            for r in memory.get("learned_rules", [])[-8:]
            if isinstance(r, dict) and str(r.get("rule", "")).strip()
        ]

        specs = {
            workflow_id: [
                item if isinstance(item, Mapping) else {"name": str(item), "required": True}
                for item in inputs
            ]
            for workflow_id, inputs in workflow_inputs.items()
        }
        match = self._triage.auto_select_workflow(
            text,
            workflows,
            workflow_inputs={
                workflow_id: [str(item["name"]) for item in inputs]
                for workflow_id, inputs in specs.items()
            },
            transport=transport,
            scrub_patterns=pack.scrubber_patterns,
        )
        matched_id = match.get("matched_workflow_id")
        matched_inputs = list(specs.get(str(matched_id), ())) if matched_id else []
        extracted = {
            str(name): value for name, value in (match.get("extracted_params") or {}).items()
        }
        if matched_id:
            # Only the workflow's own inputs can fill in a run.
            declared = {str(item["name"]) for item in matched_inputs}
            extracted = {name: value for name, value in extracted.items() if name in declared}

        note = ""
        try:
            values = self._model_draft(pack, text, citations, learned_rules, transport)
            generation = "model"
        except ModelUnavailable as exc:
            values = self._template_draft(pack, text, citations, learned_rules)
            generation, note = "template_fallback", str(exc)

        def role(name: str) -> Any:
            return values[pack.output(name).name]

        domain_flags = validate_extracted_parameters(
            {**extracted, "request": text}, allowed_domains=domains
        )
        draft_id = f"draft-{uuid.uuid4().hex[:10]}"
        result = {
            "ok": True,
            "draft_id": draft_id,
            "status": "pending",
            "client_id": cdir.name,
            "workspace_id": cdir.name,
            "pack_id": pack.pack_id,
            "request": request.reference(),
            "scope": scope_values(pack, request.scope),
            "generation_mode": generation,
            "generation_note": note,
            "category": role(ROLE_CATEGORY),
            "summary": role(ROLE_SUMMARY),
            "client_reply": role(ROLE_REPLY),
            "internal_notes": role(ROLE_NOTES),
            "troubleshooting_steps": role(ROLE_STEPS),
            "outputs": [
                {
                    "name": item.name,
                    "label": item.label,
                    "role": item.role,
                    "audience": item.audience,
                    "value": values[item.name],
                }
                for item in pack.output_fields
            ],
            "citations": citations,
            "applied_learned_rules": learned_rules,
            "flagged_instructions": detect_prompt_injection_lines(text),
            "parameter_domain_flags": domain_flags,
            # The same flags in plain words, for the window.
            "domain_warnings": _warnings((), domain_flags),
            # With no domain listed there is nothing to compare with. That
            # isn't the same as a check that passed.
            "domain_check": "checked" if domains else "not_set_up",
            "matched_workflow_id": matched_id,
            "matched_workflow_name": match.get("matched_workflow_name"),
            "match_mode": "model" if match.get("mode") == "llm" else "keywords",
            "match_reason": match.get("reason") or "",
            "workflow_inputs": matched_inputs,
            "extracted_params": extracted,
            "requires_human_approval": True,
            "created_at": request.received_at,
        }
        # Save the draft before counting it.
        _write_private_text(
            cdir / "drafts" / f"{draft_id}.json", json.dumps(result, indent=2) + "\n"
        )
        self._count(memory, "drafts_generated", now=request.received_at)
        self._save_memory(cdir, memory)
        return result

    @staticmethod
    def _count(memory: dict[str, Any], *names: str, now: float) -> None:
        """Add one to each draft counter, in total and for the month."""
        stats = memory.setdefault("stats", {})
        month = memory.setdefault("activity", {}).setdefault(_month(now), {})
        for name in names:
            month[name] = int(month.get(name, 0)) + 1
        if "drafts_generated" in names:
            stats["drafts_generated"] = int(stats.get("drafts_generated", 0)) + 1

    def _model_draft(
        self,
        pack: VerticalPack,
        text: str,
        citations: Sequence[Mapping[str, Any]],
        learned_rules: Sequence[str],
        transport: Callable[..., dict[str, Any]] | None,
    ) -> dict[str, Any]:
        """The model's draft in the pack's fields, or raise ModelUnavailable."""
        excerpts = (
            "\n\n".join(
                f"[{c['source_file']} L{c['line_start']}-{c['line_end']} ({c['heading']})]\n"
                f"{c['snippet']}"
                for c in citations
            )
            or "(None matched.)"
        )
        rules = "\n".join(f"- {rule}" for rule in learned_rules) or "(None yet.)"
        parsed = self._triage.complete_json(
            system_prompt=pack.system_prompt(),
            user_prompt=(
                f"{pack.request_noun}:\n{text}\n\n"
                f"{pack.kb_noun} excerpts:\n{excerpts}\n\n"
                f"Internal rules for how to write:\n{rules}"
            ),
            scrub_patterns=pack.scrubber_patterns,
            transport=transport,
            timeout_s=12.0,
            temperature=0.1,
        )
        values: dict[str, Any] = {}
        for item in pack.output_fields:
            raw = parsed.get(item.name)
            if item.kind == "list":
                entries = raw if isinstance(raw, list) else [raw] if raw else []
                values[item.name] = [str(entry).strip() for entry in entries if str(entry).strip()]
            else:
                values[item.name] = "" if raw is None else str(raw).strip()
        reply = values[pack.output(ROLE_REPLY).name]
        if not reply or not values[pack.output(ROLE_NOTES).name]:
            raise ModelUnavailable("The model left the reply or the notes empty.")
        if _repeats_a_rule(reply, learned_rules):
            raise ModelUnavailable("The model copied an internal rule into the reply.")
        category, summary = pack.output(ROLE_CATEGORY).name, pack.output(ROLE_SUMMARY).name
        values[category] = values[category] or pack.classify(text)
        values[summary] = values[summary] or text.strip().splitlines()[0][:120]
        steps = pack.output(ROLE_STEPS).name
        values[steps] = values[steps] or list(pack.fallback_steps)
        return values

    def _template_draft(
        self,
        pack: VerticalPack,
        text: str,
        citations: Sequence[Mapping[str, Any]],
        learned_rules: Sequence[str],
    ) -> dict[str, Any]:
        """A draft from the pack's template. Nothing here is inferred by a model."""
        summary = text.strip().splitlines()[0].strip()[:120]
        category = pack.classify(text)
        steps = [
            re.sub(r"^\d+\.\s+", "", line.strip())
            for c in citations
            for line in str(c.get("snippet") or "").splitlines()
            if re.match(r"^\d+\.\s+", line.strip())
        ] or list(pack.fallback_steps)
        sources = (
            ", ".join(f"{c['source_file']} (L{c['line_start']}-{c['line_end']})" for c in citations)
            or "none matched"
        )
        notes = [f"Category: {category}", f"{pack.kb_noun}: {sources}", "Steps to consider:"]
        notes += [f"- {step}" for step in steps[:4]]
        if learned_rules:
            # For the person editing the reply. The template can't apply them.
            notes += ["Workspace rules to apply by hand:"]
            notes += [f"- {rule}" for rule in learned_rules]
        by_role = {
            ROLE_CATEGORY: category,
            ROLE_SUMMARY: summary,
            # No runbook step and no rule: those are internal text.
            ROLE_REPLY: pack.fallback_reply.replace("{summary}", summary),
            ROLE_NOTES: "\n".join(notes),
            ROLE_STEPS: steps[:5],
        }
        return {
            item.name: ([] if item.kind == "list" else "")
            if item.role == ROLE_DETAIL
            else by_role[item.role]
            for item in pack.output_fields
        }

    def load_draft(self, *, client_id: str, draft_id: str) -> dict[str, Any]:
        """The saved draft, only from its own workspace.

        A draft in another workspace gets the same answer as one that doesn't
        exist, and a refused lookup creates no folder.
        """
        cdir = self._client_dir(client_id)
        if not _DRAFT_ID_RE.match(str(draft_id or "")):
            raise ValueError(_DRAFT_NOT_FOUND)
        try:
            raw = _read_private_text_nofollow(cdir / "drafts" / f"{draft_id}.json", root=cdir)
            draft = json.loads(raw) if raw else None
        except (OSError, ValueError):
            draft = None
        if (
            not isinstance(draft, dict)
            or draft.get("draft_id") != draft_id
            or draft.get("client_id") != cdir.name
        ):
            raise ValueError(_DRAFT_NOT_FOUND)
        return draft

    def _undecided_draft(self, client_id: str, draft_id: str, original: str | None) -> dict:
        """A draft that can still be approved or rejected, or a ValueError."""
        draft = self.load_draft(client_id=client_id, draft_id=draft_id)
        if draft.get("status") != "pending":
            raise ValueError("This draft was already approved or rejected.")
        created = draft.get("created_at")
        if not isinstance(created, (int, float)) or time.time() - created > DRAFT_MAX_AGE_S:
            raise ValueError("This draft is more than 7 days old. Analyze the request again.")
        if original is not None and original.strip() != str(draft.get("client_reply")).strip():
            raise ValueError("This isn't the draft that was saved. Analyze the request again.")
        return draft

    def workspace_domains(self, client_id: str) -> list[str]:
        return _clean_domains(self._meta(self._client_dir(client_id)).get("allowed_domains") or ())

    def proof_report(
        self, *, client_id: str, period: str, db: Any, show_openadapt_badge: bool = True
    ) -> dict[str, Any]:
        """The workspace's proof report for one month, from its run records."""
        try:
            slug = validate_client_id(client_id)
            if not self._exists(slug):
                return {"ok": False, "error": "OpenAdapt has no workspace with that id."}
            cdir = self._client_dir(slug)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        activity = self._load_memory(cdir).get("activity")
        month = activity.get(period) if isinstance(activity, Mapping) else None
        return build_receipt_proof_report(
            db,
            workspace_id=slug,
            display_name=str(self._meta(cdir).get("display_name") or slug),
            period=period,
            reports_dir=cdir / "reports",
            draft_activity=month if isinstance(month, Mapping) else None,
            show_openadapt_badge=show_openadapt_badge,
        )

    def record_approval_and_learn(
        self,
        *,
        client_id: str,
        draft_id: str,
        decision: str,
        final_reply: str,
        original_reply: str | None = None,
        learned_rule: str | None = None,
        measured_handling_seconds: float | None = None,
        retain_decision_examples: bool = False,
        retention_days: int | None = None,
        blind_entry: bool = False,
        input_text: str | None = None,
        provider_revision: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record a person's decision on one saved draft, once.

        The draft is loaded from this workspace. A draft that is missing, from
        another workspace, already decided, too old, or different from the one
        the person saw is refused, and nothing is stored. Approval saves the
        text and any rule. It doesn't send the reply.

        When ``retain_decision_examples=True`` (explicit literal boolean opt-in;
        off by default), also writes a client-isolated Decision Book record
        containing the draft, final human answer, optional blind-entry flag, and
        provider revision capped by the client workspace's retention policy.
        Expired Decision Book entries are always purged on every call.
        """
        if not isinstance(retain_decision_examples, bool):
            return {
                "ok": False,
                "error": "retain_decision_examples must be a boolean.",
            }
        if not isinstance(blind_entry, bool):
            return {"ok": False, "error": "blind_entry must be a boolean."}
        if retention_days is not None and (
            isinstance(retention_days, bool)
            or not isinstance(retention_days, int)
            or retention_days < 1
        ):
            return {
                "ok": False,
                "error": "retention_days must be a positive integer.",
            }
        try:
            slug = validate_client_id(client_id)
            raw_cdir = self._client_dir(slug)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        # Distinguish brand-new workspace creation from an existing workspace whose
        # workspace.json policy was deleted: never silently recreate a 30-day default
        # policy for an already-existing workspace when retention is requested.
        if (
            retain_decision_examples is True
            and raw_cdir.exists()
            and not (raw_cdir / "workspace.json").exists()
        ):
            return {
                "ok": False,
                "error": (
                    "Existing client workspace is missing workspace.json policy; "
                    "refusing retention."
                ),
            }
        dec = str(decision or "").strip().lower()
        if dec not in ("approved", "rejected"):
            return {"ok": False, "error": "decision must be 'approved' or 'rejected'."}
        if dec == "approved" and not final_reply.strip():
            return {"ok": False, "error": "The reply is empty, so there is nothing to approve."}
        with self._approval_lock:
            try:
                draft = self._undecided_draft(slug, draft_id, original_reply)
            except (OSError, ValueError) as exc:
                return {"ok": False, "error": str(exc)}
            return self._decide(
                slug,
                raw_cdir,
                draft,
                dec=dec,
                final_reply=final_reply,
                learned_rule=learned_rule,
                measured_handling_seconds=measured_handling_seconds,
                retain_decision_examples=retain_decision_examples,
                retention_days=retention_days,
                blind_entry=blind_entry,
                input_text=input_text,
                provider_revision=provider_revision,
            )

    def _decide(
        self,
        slug: str,
        cdir: Path,
        draft: dict[str, Any],
        *,
        dec: str,
        final_reply: str,
        learned_rule: str | None,
        measured_handling_seconds: float | None,
        retain_decision_examples: bool,
        retention_days: int | None,
        blind_entry: bool,
        input_text: str | None,
        provider_revision: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        draft_id = str(draft["draft_id"])
        original_reply = str(draft.get("client_reply") or "")
        try:
            active_records, _ = self._prune_decision_book(cdir)
        except (OSError, ValueError) as exc:
            return {"ok": False, "error": str(exc)}
        memory = self._load_memory(cdir)
        stats = memory.setdefault("stats", {})
        stats["decision_examples_retained"] = len(active_records)

        edited = original_reply.strip() != final_reply.strip()
        time_saved_basis = "none"
        if dec == "rejected":
            stats["rejected"] = int(stats.get("rejected", 0)) + 1
        else:
            key = "accepted_with_edits" if edited else "accepted_unchanged"
            stats[key] = int(stats.get(key, 0)) + 1
            if measured_handling_seconds is not None and measured_handling_seconds >= 0.0:
                stats["measured_reviews"] = int(stats.get("measured_reviews", 0)) + 1
                stats["measured_handling_seconds_total"] = round(
                    float(stats.get("measured_handling_seconds_total", 0.0))
                    + float(measured_handling_seconds),
                    2,
                )
                time_saved_basis = "measured"

        rule_text = str(learned_rule or "").strip()
        if not rule_text and dec == "approved" and edited:
            # Capture concise structural preference without storing raw PII.
            if len(final_reply.strip()) < len(original_reply.strip()) * 0.75:
                rule_text = "Keep client replies shorter and more direct."
            elif "call" in final_reply.lower() and "call" not in original_reply.lower():
                rule_text = "Offer a direct callback option for urgent requests."

        if rule_text:
            rules = memory.setdefault("learned_rules", [])
            rules.append(
                {
                    "id": f"rule-{uuid.uuid4().hex[:8]}",
                    "draft_id": draft_id,
                    "rule": rule_text[:240],
                    "created_at": time.time(),
                }
            )
            memory["learned_rules"] = rules[-50:]

        decision_example_id: str | None = None
        if retain_decision_examples is True:
            now = time.time()
            try:
                workspace_cap = self._workspace_retention_days(cdir)
            except (OSError, ValueError) as exc:
                return {"ok": False, "error": str(exc)}
            requested_days = workspace_cap if retention_days is None else retention_days
            ttl_days = min(requested_days, workspace_cap)
            decision_example_id = f"case-{uuid.uuid4().hex[:12]}"
            record = {
                "schema_version": "openadapt.decision-example/v1",
                "example_id": decision_example_id,
                "client_id": slug,
                "draft_id": draft_id,
                "decision": dec,
                "edited": edited,
                "blind_entry": blind_entry,
                "input_digest": (
                    hashlib.sha256(input_text.encode("utf-8")).hexdigest()
                    if input_text is not None
                    else None
                ),
                "input_text": input_text,
                "proposed_output": original_reply,
                "reviewed_output": final_reply,
                "provider_revision": dict(provider_revision or {}),
                "measured_handling_seconds": measured_handling_seconds,
                "recorded_at": now,
                "expires_at": now + ttl_days * 86400.0,
            }
            book_path = cdir / "decision_book.jsonl"
            existing_lines = [json.dumps(rec, sort_keys=True) for rec in active_records]
            existing_lines.append(json.dumps(record, sort_keys=True))
            try:
                _write_private_text(book_path, "\n".join(existing_lines) + "\n")
            except OSError as exc:
                return {"ok": False, "error": str(exc)}
            stats["decision_examples_retained"] = len(existing_lines)

        decided_at = time.time()
        counters = [f"drafts_{dec}"]
        if dec == "approved" and edited:
            counters.append("drafts_edited")
        self._count(memory, *counters, now=decided_at)
        draft.update(status=dec, decided_at=decided_at)
        if dec == "approved":
            draft["approved_reply"] = final_reply
        try:
            # The draft first: once it is marked, it can't be counted again.
            _write_private_text(
                cdir / "drafts" / f"{draft_id}.json", json.dumps(draft, indent=2) + "\n"
            )
            self._save_memory(cdir, memory)
        except OSError as exc:
            return {"ok": False, "error": str(exc)}
        stats.pop("estimated_minutes_saved", None)
        return {
            "ok": True,
            "client_id": slug,
            "workspace_id": slug,
            "draft_id": draft_id,
            "decision": dec,
            "edited": edited,
            "learned_rule_saved": rule_text or None,
            "stats": stats,
            "learned_rule_count": len(memory.get("learned_rules", [])),
            "time_saved_basis": time_saved_basis,
            "decision_example_id": decision_example_id,
        }


_DOMAIN_FLAG = re.compile(r"^unverified_(email|host)_domain:.*=([^=]+)$")


def _warnings(flagged: Sequence[str], domain_flags: Sequence[str]) -> list[str]:
    """Everything a person must read before running a workflow from this request."""
    found = [f"The request tries to give instructions: “{line}”" for line in flagged]
    for flag in domain_flags:
        match = _DOMAIN_FLAG.match(flag)
        if match:
            kind = "email domain" if match.group(1) == "email" else "site"
            found.append(f"This {kind} isn't on the workspace's list: {match.group(2)}")
        else:
            found.append(flag)
    return list(dict.fromkeys(found))


def propose_from_draft(
    workbench: TicketWorkbenchService,
    intents: Any,
    *,
    workspace_id: str,
    draft_id: str,
    params: Mapping[str, Any] | None = None,
    record_text: str | None = None,
) -> dict[str, Any]:
    """Turn a draft's matched workflow into a proposal in the shared list.

    The workflow and the warnings come from the saved draft, so a caller can't
    swap one or drop the other. ``params`` are the values the person reviewed;
    without them, the extracted ones are used.
    """
    from openadapt_desktop.voice_intent_service import IntentRefused, answer_request

    def request() -> dict[str, Any]:
        try:
            draft = workbench.load_draft(client_id=workspace_id, draft_id=draft_id)
            domains = workbench.workspace_domains(workspace_id)
        except ValueError as exc:
            raise IntentRefused(str(exc)) from None
        if time.time() - float(draft.get("created_at") or 0) > DRAFT_MAX_AGE_S:
            raise IntentRefused("This request is more than 7 days old. Analyze it again.")
        if not draft.get("matched_workflow_id"):
            raise IntentRefused("No saved workflow matched this request.")
        if params is not None and not isinstance(params, Mapping):
            raise IntentRefused("params must be a set of named values.")
        values = dict(draft.get("extracted_params") or {}) if params is None else dict(params)
        return intents.propose_work_request(
            str(draft["matched_workflow_id"]),
            values,
            origin={
                "workspace_id": str(draft["client_id"]),
                "work_request_id": str((draft.get("request") or {}).get("request_id") or ""),
            },
            warnings=_warnings(
                draft.get("flagged_instructions") or (),
                [
                    *(draft.get("parameter_domain_flags") or ()),
                    *validate_extracted_parameters(values, allowed_domains=domains),
                ],
            ),
            record_text=record_text,
        )

    return answer_request("commit_final", request)


def _workspace_param(params: Mapping[str, Any]) -> str:
    return str(params.get("workspace_id") or params.get("client_id") or "")


def ticket_workbench_handlers(dispatcher: Any) -> dict[str, Callable[..., dict[str, Any]]]:
    """IPC handlers for the request workbench, under the new and the older names."""

    def _svc() -> TicketWorkbenchService:
        svc = getattr(dispatcher, "_ticket_workbench_service", None)
        if svc is None:
            svc = TicketWorkbenchService(
                dispatcher.config.data_dir, triage_service=shared_triage_service(dispatcher)
            )
            dispatcher._ticket_workbench_service = svc
        return svc

    def list_vertical_packs(**params: Any) -> dict[str, Any]:
        return {"ok": True, "packs": [pack.public() for pack in BUILTIN_PACKS.all()]}

    def list_msp_clients(**params: Any) -> dict[str, Any]:
        return _svc().list_clients()

    def list_workspaces(**params: Any) -> dict[str, Any]:
        found = _svc().list_clients()["clients"]
        pack_id = params.get("pack_id")
        return {
            "ok": True,
            "workspaces": [item for item in found if not pack_id or item["pack_id"] == pack_id],
        }

    def create_msp_client(**params: Any) -> dict[str, Any]:
        return _svc().create_client(
            client_id=_workspace_param(params),
            display_name=params.get("display_name"),
            vdi_session_prefix=params.get("vdi_session_prefix"),
            retention_days=int(params.get("retention_days") or 30),
        )

    def create_workspace(**params: Any) -> dict[str, Any]:
        name = str(params.get("display_name") or "").strip()
        workspace_id = _workspace_param(params) or re.sub(r"[^a-z0-9]+", "-", name.lower()).strip(
            "-"
        )[:48].rstrip("-")
        if not workspace_id:
            return {"ok": False, "error": "Give the workspace a name with letters or digits."}
        created = _svc().create_client(
            client_id=workspace_id,
            display_name=name or None,
            retention_days=int(params.get("retention_days") or 30),
            pack_id=str(params.get("pack_id") or DEFAULT_PACK_ID),
            allowed_domains=params.get("allowed_domains"),
            must_be_new=True,
        )
        if not created["ok"]:
            return created
        return {"ok": True, "workspace": {**created["client"], "workspace_id": workspace_id}}

    def seed_synthetic_ticket_sandbox(**params: Any) -> dict[str, Any]:
        return _svc().seed_synthetic_sandbox()

    def seed_workspace_sandbox(**params: Any) -> dict[str, Any]:
        return _svc().seed_synthetic_sandbox(params.get("pack_id"))

    def upsert_client_kb_doc(**params: Any) -> dict[str, Any]:
        return _svc().upsert_kb_doc(
            client_id=_workspace_param(params),
            filename=str(params.get("filename") or ""),
            content=str(params.get("content") or ""),
        )

    def upsert_workspace_kb_doc(**params: Any) -> dict[str, Any]:
        workspace_id = _workspace_param(params)
        known = {item["workspace_id"] for item in _svc().list_clients()["clients"]}
        if workspace_id not in known:
            return {"ok": False, "error": "OpenAdapt has no workspace with that id."}
        if not str(params.get("content") or "").strip():
            return {"ok": False, "error": "The document is empty."}
        return upsert_client_kb_doc(**params)

    def list_client_kb_docs(**params: Any) -> dict[str, Any]:
        return _svc().list_kb_docs(client_id=_workspace_param(params))

    def analyze_work_request(**params: Any) -> dict[str, Any]:
        try:
            workflows = dispatcher.get_workflows()
        except (OSError, ValueError, RuntimeError, AttributeError):
            workflows = []
        if isinstance(workflows, Mapping):
            workflows = workflows.get("workflows")
        workflows = list(workflows) if isinstance(workflows, list) else []
        return _svc().analyze_and_draft(
            client_id=_workspace_param(params),
            ticket_text=str(params.get("text") or params.get("ticket_text") or ""),
            workflows=workflows,
            workflow_inputs=collect_workflow_inputs(dispatcher, workflows),
            allowed_domains=params.get("allowed_domains") or (),
            pack_id=params.get("pack_id"),
            scope=params.get("scope"),
            document={
                name: params[name]
                for name in ("document_path", "document_name", "document_base64")
                if params.get(name)
            },
        )

    def create_work_proposal(**params: Any) -> dict[str, Any]:
        answer = propose_from_draft(
            _svc(),
            dispatcher.voice_intents,
            workspace_id=_workspace_param(params),
            draft_id=str(params.get("draft_id") or ""),
            params=params.get("params"),
            record_text=params.get("record_text"),
        )
        # The window shows the values for review, so it gets the whole proposal.
        waiting = {
            item["proposal_id"]: item for item in dispatcher.voice_intents.list_proposals()
        }
        return {**answer, "proposal": waiting.get(answer.get("proposal_id"))}

    def approve_ticket_draft(**params: Any) -> dict[str, Any]:
        raw_retain = params.get("retain_decision_examples", False)
        if not isinstance(raw_retain, bool):
            return {
                "ok": False,
                "error": "retain_decision_examples must be a boolean.",
            }
        raw_blind = params.get("blind_entry", False)
        if not isinstance(raw_blind, bool):
            return {"ok": False, "error": "blind_entry must be a boolean."}
        raw_retention_days = params.get("retention_days")
        if raw_retention_days is not None and (
            isinstance(raw_retention_days, bool) or not isinstance(raw_retention_days, int)
        ):
            return {
                "ok": False,
                "error": "retention_days must be a positive integer.",
            }
        original = params.get("original_reply")
        return _svc().record_approval_and_learn(
            client_id=_workspace_param(params),
            draft_id=str(params.get("draft_id") or ""),
            # No default: a missing decision is never an approval.
            decision=str(params.get("decision") or ""),
            original_reply=None if original is None else str(original),
            final_reply=str(params.get("final_reply") or ""),
            learned_rule=params.get("learned_rule"),
            measured_handling_seconds=(
                float(params["measured_handling_seconds"])
                if params.get("measured_handling_seconds") is not None
                else None
            ),
            retain_decision_examples=raw_retain,
            retention_days=raw_retention_days,
            blind_entry=raw_blind,
            input_text=(
                str(params["input_text"]) if params.get("input_text") is not None else None
            ),
            provider_revision=(
                params.get("provider_revision")
                if isinstance(params.get("provider_revision"), Mapping)
                else None
            ),
        )

    def get_client_edit_memory(**params: Any) -> dict[str, Any]:
        return _svc().get_edit_memory(client_id=_workspace_param(params))

    def export_receipt_proof_report(**params: Any) -> dict[str, Any]:
        # Any count in ``params`` is ignored: only run records are counted.
        return _svc().proof_report(
            client_id=_workspace_param(params),
            period=str(
                params.get("period") or params.get("period_label") or _month(time.time())
            ).strip(),
            db=dispatcher.services.db,
            show_openadapt_badge=(
                params.get("show_openadapt_badge", True) is not False
                and dispatcher.discovery.org_policy().proof_report_badge is not False
            ),
        )

    return {
        "list_vertical_packs": list_vertical_packs,
        "list_workspaces": list_workspaces,
        "create_workspace": create_workspace,
        "seed_workspace_sandbox": seed_workspace_sandbox,
        "upsert_workspace_kb_doc": upsert_workspace_kb_doc,
        "list_workspace_kb_docs": list_client_kb_docs,
        "analyze_work_request": analyze_work_request,
        "create_work_proposal": create_work_proposal,
        "approve_work_draft": approve_ticket_draft,
        "export_receipt_proof_report": export_receipt_proof_report,
        # Older names for the same commands.
        "list_msp_clients": list_msp_clients,
        "create_msp_client": create_msp_client,
        "seed_synthetic_ticket_sandbox": seed_synthetic_ticket_sandbox,
        "upsert_client_kb_doc": upsert_client_kb_doc,
        "list_client_kb_docs": list_client_kb_docs,
        "draft_ticket_response": analyze_work_request,
        "approve_ticket_draft": approve_ticket_draft,
        "get_client_edit_memory": get_client_edit_memory,
        "export_msp_monthly_report": export_receipt_proof_report,
    }
