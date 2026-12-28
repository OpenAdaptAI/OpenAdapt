#!/usr/bin/env python3
"""Serve leased OpenAdapt Commons environments over HTTP and MCP.

Run python commons_env_server.py --port 8080. POST /v1/sessions with
{"task_id":"track1a-calc-budget-reconcile-v1","seed":0}. For /v1/sessions/
{lease_id}/step, POST an action such as
{"action":{"item":"Cloud Storage","category":"Operations","amount_cents":45000,
           "recompute_total":true}}. POST {} to .../reopen for the final grade.
DELETE /v1/sessions/{lease_id} even when a rollout fails. Expiry is Unix time
in seconds. A non-null abstain_reason means discard the rollout. /healthz
counts the first scored reopen as completed and failed rollouts separately.

Register trusted backend factories with EnvServer(backends={task_id: factory}).
Each factory gets a private directory. Set deadlines on remote backend calls.
Leases and counters are process-local. Route each lease to its issuing worker
and put TLS and request deadlines at the proxy. COMMONS_ENV_TOKEN enables
bearer authentication and is required for non-loopback binds.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import logging
import math
import os
import re
import secrets
import signal
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from socketserver import ThreadingMixIn
from tempfile import TemporaryDirectory
from typing import Any, Protocol

Object = dict[str, Any]
TASK_ID = "track1a-calc-budget-reconcile-v1"
MAX_BODY = 1 << 20
MCP_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
SCORES = {"verified": 1.0, "wrong_effect": 0.0, "halted_before_effect": 0.0}
LOG = logging.getLogger("commons.env")


def canonical_json(value: Any) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


class Problem(Exception):
    """A client-visible error. Never include backend exception text."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class Backend(Protocol):
    """One instance per lease. Raise on transport failure or missing evidence."""

    def reset(self, seed: int) -> Object: ...

    def step(self, action: Object) -> tuple[Object, float, bool]:
        """Return observation, provisional reward and done. Reject bad input
        with InvalidAction before mutating state.
        """
        ...

    def reopen(self) -> tuple[str, Object]:
        """Return a Commons verdict and the freshly read state it grades."""
        ...

    def close(self) -> None: ...


class InvalidAction(ValueError):
    """A correctable input error that leaves the lease usable."""


class BudgetLedger:
    """Standalone CSV version of the Commons track1a_sample_calc_budget fixture."""

    columns = ["item", "category", "amount_cents"]

    def __init__(self, workspace: Path):
        self.path = workspace / "budget.csv"

    def _write(self, rows: Object) -> None:
        with self.path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(self.columns)
            for item, row in rows.items():
                writer.writerow((item, row["category"], row["amount_cents"]))

    def _read(self) -> Object:
        rows: Object = {}
        with self.path.open(encoding="utf-8", newline="") as stream:
            reader = csv.reader(stream, strict=True)
            if next(reader) != self.columns:
                raise ValueError("Invalid ledger header")
            for item, category, amount in reader:
                if item in rows:
                    raise ValueError("Duplicate ledger row")
                rows[item] = {"category": category, "amount_cents": int(amount)}
        if list(rows) != list(self.before):
            raise ValueError("missing or unexpected ledger rows")
        return rows

    def reset(self, seed: int) -> Object:
        office = 15000 + (seed % 5) * 1000
        bandwidth = 22000 + (seed % 3) * 500
        self.before = {
            "Office Supplies": {"category": "Operations", "amount_cents": office},
            "Bandwidth": {"category": "Infrastructure", "amount_cents": bandwidth},
            "Cloud Storage": {"category": "Unassigned", "amount_cents": 30000},
            "Total": {
                "category": "Summary",
                "amount_cents": office + bandwidth + 30000,
            },
        }
        self.expected = {
            **self.before,
            "Cloud Storage": {"category": "Operations", "amount_cents": 45000},
            "Total": {
                "category": "Summary",
                "amount_cents": office + bandwidth + 45000,
            },
        }
        self._write(self.before)
        return {
            "instruction": (
                "Set Cloud Storage to 450.00 in Operations and update Total. "
                "Submit item, category, amount_cents (integer) and recompute_total (boolean)."
            ),
            "rows": self._read(),
        }

    def step(self, action: Object) -> tuple[Object, float, bool]:
        item = action.get("item")
        if (
            not isinstance(item, str)
            or item not in self.before
            or not isinstance(action.get("category"), str)
            or len(action["category"]) > csv.field_size_limit()
            or type(action.get("amount_cents")) is not int
            or type(action.get("recompute_total", False)) is not bool
            or type(action.get("total_override_cents", 0)) is not int
        ):
            raise InvalidAction("Expected item, category and integer amount_cents")
        rows = self._read()
        rows[item] = {k: action[k] for k in ("category", "amount_cents")}
        if action.get("recompute_total"):
            rows["Total"]["amount_cents"] = sum(
                row["amount_cents"] for name, row in rows.items() if name != "Total"
            )
        elif "total_override_cents" in action:
            rows["Total"]["amount_cents"] = action["total_override_cents"]
        self._write(rows)
        persisted = self._read()
        if persisted != rows:
            raise OSError("Ledger write did not persist")
        return persisted, float(persisted == self.expected), True

    def reopen(self) -> tuple[str, Object]:
        rows = self._read()
        if rows == self.before:
            return "halted_before_effect", rows
        return ("verified" if rows == self.expected else "wrong_effect"), rows

    def close(self) -> None:
        pass


@dataclass
class Lease:
    backend: Backend
    resources: ExitStack
    deadline: float
    busy: bool = False
    done: bool = False
    final: Object | None = None


def abstention(reason: str, verdict: str = "failed_platform") -> Object:
    return {
        "observation": None,
        "done": True,
        "reward": None,
        "abstain_reason": reason,
        "verdict": verdict,
        "score": None,
        "end_state_digest": None,
    }


class Sessions:
    """The registry lock never spans backend calls or filesystem operations."""

    def __init__(self, backends, limit: int, ttl: float, root: Path | None):
        self.backends = dict(backends)
        self.limit = limit
        self.ttl = ttl
        self.root = root
        self.lock = threading.Lock()
        self.slots = threading.BoundedSemaphore(limit)
        self.leases: dict[str, Lease] = {}
        self.completed = self.abstained = 0

    def health(self) -> Object:
        with self.lock:
            return {
                "active_sessions": len(self.leases),
                "max_sessions": self.limit,
                "total_completed": self.completed,
                "total_abstained": self.abstained,
            }

    def reset(self, task_id: str, seed: int) -> Object:
        factory = self.backends.get(task_id)
        if factory is None:
            raise Problem(404, "Unknown task_id")
        if not self.slots.acquire(blocking=False):
            raise Problem(429, "Session capacity reached")
        try:
            with ExitStack() as stack:
                path = stack.enter_context(
                    TemporaryDirectory(prefix="oa_", dir=self.root)
                )
                backend = factory(Path(path))
                stack.callback(backend.close)
                observation = backend.reset(seed)
                if not isinstance(observation, dict):
                    raise ValueError("Invalid reset observation")
                canonical_json(observation)
                lease_id = secrets.token_urlsafe(24)
                expires_at = time.time() + self.ttl
                lease = Lease(backend, stack.pop_all(), time.monotonic() + self.ttl)
                with self.lock:
                    self.leases[lease_id] = lease
                return {
                    "lease_id": lease_id,
                    "task_id": task_id,
                    "seed": seed,
                    "expires_at": expires_at,
                    "observation": observation,
                }
        except Exception:
            self.slots.release()
            LOG.exception("Backend reset failed")
            with self.lock:
                self.abstained += 1
            return abstention("reset_failed")

    def _dispose(self, lease_id: str, lease: Lease) -> bool:
        try:
            lease.resources.close()
            return True
        except Exception:
            LOG.exception("Lease cleanup failed")
            return False
        finally:
            with self.lock:
                del self.leases[lease_id]
                self.slots.release()

    def reap(self, *, all_leases: bool = False) -> None:
        with self.lock:
            now = time.monotonic()
            expired = [
                (key, lease)
                for key, lease in self.leases.items()
                if not lease.busy and (all_leases or now >= lease.deadline)
            ]
            for _, lease in expired:
                lease.busy = True
        for key, lease in expired:
            self._dispose(key, lease)

    def run(self, operation: str, args: Object) -> Object:
        validate(operation, args)
        if operation == "reset":
            return self.reset(args["task_id"], args.get("seed", 0))
        key = args["lease_id"]
        with self.lock:
            lease = self.leases.get(key)
            if lease is None or time.monotonic() >= lease.deadline:
                raise Problem(404, "Unknown or expired lease")
            if lease.busy:
                raise Problem(409, "Lease in use")
            lease.busy = True
        if operation == "release":
            if not self._dispose(key, lease):
                raise Problem(503, "Lease removed but backend cleanup failed")
            return {"released": True}
        try:
            if lease.final is not None:
                if operation == "reopen" or lease.final["abstain_reason"]:
                    return lease.final
                raise Problem(409, "Lease already graded")
            return self._evaluate(lease, operation, args)
        finally:
            with self.lock:
                lease.busy = False

    def _evaluate(self, lease: Lease, operation: str, args: Object) -> Object:
        if operation == "step" and lease.done:
            raise Problem(409, "Episode complete, call reopen")
        try:
            if operation == "step":
                obs, reward, done = lease.backend.step(args["action"])
                if (
                    not isinstance(obs, dict)
                    or type(done) is not bool
                    or type(reward) not in (float, int)
                    or not math.isfinite(reward)
                ):
                    raise ValueError("Invalid step result")
                canonical_json(obs)
                lease.done = done
                return dict(
                    observation=obs, reward=reward, done=done, abstain_reason=None
                )

            verdict, state = lease.backend.reopen()
            if verdict in ("failed_platform", "reconciliation_required"):
                result = abstention(verdict, verdict)
            else:
                if not isinstance(state, dict):
                    raise ValueError("Missing end state")
                result = {
                    "verdict": verdict,
                    "score": SCORES[verdict],
                    "end_state_digest": hashlib.sha256(
                        canonical_json(state)
                    ).hexdigest(),
                    "abstain_reason": None,
                }
        except InvalidAction as error:
            raise Problem(400, str(error)) from error
        except Exception:
            LOG.exception("Backend %s failed", operation)
            result = abstention(f"{operation}_failed")

        # Commit once. Retrying reopen cannot rescore a failed transport.
        lease.final = result
        with self.lock:
            if result["abstain_reason"]:
                self.abstained += 1
            else:
                self.completed += 1
        return result


def tool(name: str, description: str, **fields: str) -> Object:
    return {
        "name": f"commons_{name}",
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": {key: {"type": kind} for key, kind in fields.items()},
            "required": [key for key in fields if key != "seed"],
            "additionalProperties": False,
        },
    }


TOOLS = {
    "reset": tool("reset", "Lease a seeded task.", task_id="string", seed="integer"),
    "step": tool("step", "Apply one action.", lease_id="string", action="object"),
    "reopen": tool("reopen", "Read saved state and grade once.", lease_id="string"),
    "release": tool(
        "release", "Close the lease and delete its files.", lease_id="string"
    ),
}
TYPES = {"integer": int, "string": str, "object": dict}
OPERATIONS = {spec["name"]: op for op, spec in TOOLS.items()}


def validate(operation: str, args: Object) -> None:
    schema = TOOLS[operation]["inputSchema"]
    fields = schema["properties"]
    if not isinstance(args, dict) or not args.keys() <= fields.keys():
        raise Problem(400, "Unexpected arguments")
    for key, spec in fields.items():
        if key not in args and key not in schema["required"]:
            continue
        value = args.get(key)
        if type(value) is not TYPES[spec["type"]] or value == "":
            raise Problem(400, f"Missing or invalid {key}")


def rpc_error(request_id, code: int, message: str) -> Object:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message},
    }


def rpc(sessions: Sessions, message: Any) -> tuple[int, Object | None]:
    if (
        not isinstance(message, dict)
        or message.get("jsonrpc") != "2.0"
        or not isinstance(message.get("method"), str)
        or ("id" in message and type(message["id"]) not in (str, int))
    ):
        return 400, rpc_error(None, -32600, "Invalid Request")
    if "id" not in message:
        return 202, None
    request_id, method = message["id"], message["method"]
    params = message.get("params", {})
    if not isinstance(params, dict):
        return 200, rpc_error(request_id, -32602, "Invalid params")

    if method == "initialize":
        version = params.get("protocolVersion")
        result = {
            "protocolVersion": version if version in MCP_VERSIONS else MCP_VERSIONS[0],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "openadapt-commons", "version": "1.0.0"},
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        tools = deepcopy(TOOLS)
        properties = tools["reset"]["inputSchema"]["properties"]
        properties["task_id"]["enum"] = sorted(sessions.backends)
        properties["seed"]["default"] = 0
        result = {"tools": list(tools.values())}
    elif method == "tools/call":
        name = params.get("name")
        if not isinstance(name, str) or name not in OPERATIONS:
            return 200, rpc_error(request_id, -32602, "Unknown tool")
        try:
            payload = sessions.run(OPERATIONS[name], params.get("arguments", {}))
        except Problem as error:
            if error.status == 400:
                return 200, rpc_error(request_id, -32602, str(error))
            payload = {"error": str(error), "status": error.status}
        result = {
            "content": [{"type": "text", "text": canonical_json(payload).decode()}],
            "structuredContent": payload,
            "isError": "error" in payload or bool(payload.get("abstain_reason")),
        }
    else:
        return 200, rpc_error(request_id, -32601, "Method not found")
    return 200, {"jsonrpc": "2.0", "id": request_id, "result": result}


class Handler(BaseHTTPRequestHandler):
    server: EnvServer
    server_version = "Commons/1.0"
    sys_version = ""
    timeout = 15

    def log_request(self, code="-", size="-"):
        # URLs contain lease credentials.
        LOG.debug("%s %s", self.command, code)

    def _body(self) -> Any:
        lengths = self.headers.get_all("Content-Length", [])
        if "Transfer-Encoding" in self.headers or len(lengths) > 1:
            raise Problem(400, "Expected a single Content-Length")
        raw = lengths[0] if lengths else "0"
        if not re.fullmatch(r"[0-9]{1,18}", raw):
            raise Problem(400, "Invalid Content-Length")
        size = int(raw)
        if size > MAX_BODY:
            raise Problem(413, "Body too large")
        if not size and self.path != "/mcp":
            return {}
        if self.headers.get_content_type() != "application/json":
            raise Problem(415, "Expected application/json")
        body = self.rfile.read(size)
        if len(body) != size:
            raise Problem(400, "Truncated body")
        value = json.loads(body.decode("utf-8"))
        canonical_json(value)  # Reject non-finite numbers and invalid Unicode.
        return value

    def _route(self) -> tuple[int, Object | None]:
        origin = self.headers.get("Origin")
        if origin is not None and origin not in self.server.origins:
            raise Problem(403, "Origin denied")
        if self.server.token and not secrets.compare_digest(
            self.headers.get("Authorization", "").encode(),
            b"Bearer " + self.server.token,
        ):
            raise Problem(401, "Unauthorized")
        sessions = self.server.sessions
        if self.command == "GET" and self.path == "/healthz":
            return 200, sessions.health()
        if self.path == "/mcp":
            if self.command != "POST":
                raise Problem(405, "Use POST")
            if (
                self.headers.get("MCP-Protocol-Version", MCP_VERSIONS[0])
                not in MCP_VERSIONS
            ):
                raise Problem(400, "Unsupported MCP version")
            try:
                message = self._body()
            except (ValueError, RecursionError):
                return 400, rpc_error(None, -32700, "Parse error")
            return rpc(sessions, message)
        if self.command == "POST" and self.path == "/v1/sessions":
            result = sessions.run("reset", self._body())
            return (503 if result.get("abstain_reason") else 201), result
        match = re.fullmatch(r"/v1/sessions/([\w-]+)(?:/(step|reopen))?", self.path)
        if not match:
            raise Problem(404, "Unknown endpoint")
        key, operation = match.groups()
        if self.command == "DELETE" and not operation:
            return 200, sessions.run("release", {"lease_id": key})
        if self.command == "POST" and operation:
            args = self._body()
            if not isinstance(args, dict) or "lease_id" in args:
                raise Problem(400, "Expected an object without lease_id")
            return 200, sessions.run(operation, dict(args, lease_id=key))
        raise Problem(405, "Method not allowed")

    def _handle(self) -> None:
        try:
            status, payload = self._route()
        except Problem as error:
            status, payload = error.status, {"error": str(error)}
        except (ValueError, RecursionError):
            status, payload = 400, {"error": "Invalid JSON"}
        except TimeoutError:
            status, payload = 408, {"error": "Request timed out"}
        except Exception:
            LOG.exception("Request failed")
            status, payload = 500, {"error": "Internal server error"}
        data = b"" if payload is None else canonical_json(payload)
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            if status == 401:
                self.send_header("WWW-Authenticate", "Bearer")
            if status == 429:
                self.send_header("Retry-After", "1")
            self.end_headers()
            self.wfile.write(data)
        except (ConnectionError, TimeoutError):
            pass

    do_GET = do_POST = do_DELETE = _handle


class EnvServer(ThreadingMixIn, HTTPServer):
    """Bound request threads before spawning them. Join them before cleanup."""

    request_queue_size = 128

    def __init__(
        self,
        address: tuple[str, int] = ("127.0.0.1", 8080),
        *,
        backends: Mapping[str, Callable[[Path], Backend]] | None = None,
        max_concurrent_sessions: int = 32,
        max_workers: int = 64,
        lease_seconds: float = 600,
        reap_interval: float = 1,
        workspace_root: Path | None = None,
        token: str | None = None,
    ):
        if any(
            type(n) is not int or n <= 0 for n in (max_concurrent_sessions, max_workers)
        ):
            raise ValueError("Session and worker limits must be positive integers")
        if any(not math.isfinite(t) or t <= 0 for t in (lease_seconds, reap_interval)):
            raise ValueError("Lease and reap intervals must be finite and positive")
        if not token and address[0] not in ("127.0.0.1", "localhost"):
            raise ValueError("Set COMMONS_ENV_TOKEN for non-loopback binds")
        self.token = token.encode() if token else None
        self.workers = threading.BoundedSemaphore(max_workers)
        self.sessions = Sessions(
            {TASK_ID: BudgetLedger} if backends is None else backends,
            max_concurrent_sessions,
            lease_seconds,
            workspace_root,
        )
        self.stop_reaper = threading.Event()
        self.reaper = threading.Thread(
            target=self._reap, args=(reap_interval,), name="commons-reaper", daemon=True
        )
        super().__init__(address, Handler)
        self.origins = {
            f"http://{host}:{self.server_port}" for host in ("localhost", "127.0.0.1")
        }
        self.reaper.start()

    def _reap(self, interval: float) -> None:
        while not self.stop_reaper.wait(interval):
            self.sessions.reap()

    def process_request(self, request, client_address):
        if not self.workers.acquire(blocking=False):
            try:
                request.settimeout(0.1)
                request.sendall(
                    b"HTTP/1.0 503 Service Unavailable\r\nRetry-After: 1\r\n"
                    b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                )
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.workers.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.workers.release()

    def server_close(self):
        self.stop_reaper.set()
        if self.reaper.is_alive():
            self.reaper.join()
        super().server_close()
        self.sessions.reap(all_leases=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="OpenAdapt Commons environment server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--max-concurrent-sessions", type=int, default=32)
    parser.add_argument("--max-workers", type=int, default=64)
    parser.add_argument("--lease-seconds", type=float, default=600)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    with EnvServer(
        (args.host, args.port),
        max_concurrent_sessions=args.max_concurrent_sessions,
        max_workers=args.max_workers,
        lease_seconds=args.lease_seconds,
        token=os.environ.get("COMMONS_ENV_TOKEN"),
    ) as server:
        signal.signal(signal.SIGTERM, signal.default_int_handler)
        LOG.info("Serving on %s:%d", *server.server_address)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
