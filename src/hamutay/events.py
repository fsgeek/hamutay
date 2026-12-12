"""Append-only event log for taste_open scheduled wakeups."""

from __future__ import annotations

import fcntl
import json
import os
import re
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

from hamutay.terminal_surface import validate_terminal_surface

EVENT_TYPE_REFLECTION = "self_scheduled_reflection"
EVENT_TYPE_INBOUND = "inbound_message"
# The opportunities board (hamutay.board; contract docs/superpowers/specs/2026-10-15-board-v0-contract.md).
EVENT_TYPE_BOARD_MATCH = "board_match"
VALID_CONTEXT_TOOLS = {"recall", "compare", "walk"}
VALID_WALK_DIRECTIONS = {"forward", "backward", "both"}
VALID_WALK_MODES = {"path", "adjacent"}
VALID_POLICY_ACTIONS = {
    "continue_after",
    "stop_complete",
    "ask_external_evidence",
    "abandon",
    "defer",
}
LOAD_BEARING_FIELDS = {
    "current_claim",
    "revision_decision",
    "evidence_register",
    "state_use_norm",
}
STATE_DELTA_IGNORED_KEYS = {"cycle"}
EPISTEMIC_DECISION_WORDS = {
    "revise",
    "revised",
    "revision",
    "narrow",
    "narrowed",
    "preserve",
    "preserved",
    "defer",
    "deferred",
    "loss",
}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def default_event_log_path(session_log_path: str | Path) -> Path:
    """Return the sidecar event log path for a session JSONL."""
    path = Path(session_log_path)
    return path.with_suffix(path.suffix + ".events.jsonl")


def validate_requested_context(requests: object) -> list[dict]:
    """Validate v1 requested_context entries and return JSON-safe copies."""
    if not isinstance(requests, list) or not requests:
        raise ValueError("requested_context must be a non-empty list")

    validated: list[dict] = []
    for i, request in enumerate(requests):
        if not isinstance(request, dict):
            raise ValueError(f"requested_context[{i}] must be an object")
        tool = request.get("tool")
        if tool not in VALID_CONTEXT_TOOLS:
            raise ValueError(
                f"requested_context[{i}].tool must be one of: "
                f"{', '.join(sorted(VALID_CONTEXT_TOOLS))}"
            )
        if tool == "recall":
            has_cycle = "cycle" in request
            has_record = "record_id" in request
            if has_cycle == has_record:
                raise ValueError(
                    "recall context requires exactly one of cycle or record_id"
                )
            allowed = {"tool", "cycle", "record_id", "field"}
        elif tool == "compare":
            if "cycle_a" not in request or "cycle_b" not in request:
                raise ValueError("compare context requires cycle_a and cycle_b")
            allowed = {"tool", "cycle_a", "cycle_b", "field", "content"}
        else:
            if "from_record_id" not in request:
                raise ValueError("walk context requires from_record_id")
            direction = request.get("direction")
            if direction is not None and direction not in VALID_WALK_DIRECTIONS:
                raise ValueError(
                    "walk context direction must be one of: "
                    f"{', '.join(sorted(VALID_WALK_DIRECTIONS))}"
                )
            mode = request.get("mode")
            if mode is not None and mode not in VALID_WALK_MODES:
                raise ValueError(
                    "walk context mode must be one of: "
                    f"{', '.join(sorted(VALID_WALK_MODES))}"
                )
            depth = request.get("depth")
            if (
                depth is not None
                and (
                    not isinstance(depth, int)
                    or isinstance(depth, bool)
                    or depth < 0
                )
            ):
                raise ValueError(
                    "walk context depth must be a non-negative integer"
                )
            allowed = {"tool", "from_record_id", "direction", "depth", "mode"}
        extra = set(request) - allowed
        if extra:
            raise ValueError(
                f"requested_context[{i}] has unsupported keys: {sorted(extra)}"
            )
        validated.append({k: v for k, v in request.items() if k in allowed})

    return json.loads(json.dumps(validated, default=str))


RECORD_TYPE_QUIET_DECLARATION = "quiet_declaration"


def build_quiet_declaration(
    *,
    reason: str,
    declared_by_cycle: int,
    declared_by_record_id: UUID | str,
    until: str | None = None,
) -> dict:
    """A resident's own words for why it is going quiet after a wake.

    Not an event: no event_id, no status lifecycle, schedules nothing. The
    record binds to the wake that made it through declared_by_record_id,
    which is the cycle record_id that becomes the completed status's
    result_record_id. An orphan (its wake never completed) is inert.
    """
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("declare_quiet requires a non-blank string reason")
    text = reason.strip()
    record: dict = {
        "record_type": RECORD_TYPE_QUIET_DECLARATION,
        "declaration_id": str(uuid4()),
        "declared_by_cycle": int(declared_by_cycle),
        "declared_by_record_id": str(declared_by_record_id),
        "reason": text,
        "created_at": utc_now_iso(),
    }
    if until is not None:
        # Supplied means validated: an empty or malformed `until` is an
        # error, not an absence (Codex validation, defect 2).
        if not isinstance(until, str) or not until.strip():
            raise ValueError(f"until must be an ISO-8601 instant, got {until!r}")
        try:
            parsed = datetime.fromisoformat(until.replace("Z", "+00:00"))
        except ValueError as e:
            raise ValueError(f"until must be an ISO-8601 instant, got {until!r}") from e
        if parsed.tzinfo is None:
            raise ValueError(
                f"until must carry a timezone (an instant, not a wall time), got {until!r}"
            )
        record["until"] = str(until)
    return record


def latest_wake_outcome(records: list[dict]) -> dict | None:
    """The most recent wake outcome (completed or failed), by append order."""
    outcomes = [
        r for r in records
        if r.get("record_type") == "event_status"
        and r.get("status") in ("completed", "failed")
    ]
    return outcomes[-1] if outcomes else None


def latest_completed_wake(records: list[dict]) -> dict | None:
    """The most recent completed event_status, by append order."""
    completed = [
        r for r in records
        if r.get("record_type") == "event_status" and r.get("status") == "completed"
    ]
    return completed[-1] if completed else None


def quiet_declaration_for_latest_wake(records: list[dict]) -> dict | None:
    """The declaration made by the most recent wake, if that wake completed
    and declared.

    Joined on result_record_id == declared_by_record_id, so append order
    does not matter and a declaration from an earlier wake does not carry
    over a later wake that said nothing. A later FAILED wake also ends the
    declaration's authority: the quiet that follows a failure is not the
    quiet the resident described (Codex review, blocking 3).
    """
    latest = latest_wake_outcome(records)
    if latest is None or latest.get("status") != "completed":
        return None
    rid = str(latest.get("result_record_id"))
    matches = [
        r for r in records
        if r.get("record_type") == RECORD_TYPE_QUIET_DECLARATION
        and str(r.get("declared_by_record_id")) == rid
    ]
    return matches[-1] if matches else None


def joined_quiet_declarations(records: list[dict]) -> tuple[list[dict], int]:
    """(declarations whose wake completed, count of orphans).

    An orphan is a declaration whose declared_by_record_id matches no
    completed result_record_id: its wake crashed or was never event-managed.
    It stays in the log (append-only) and binds nothing.
    """
    completed_ids = {
        str(r.get("result_record_id"))
        for r in records
        if r.get("record_type") == "event_status" and r.get("status") == "completed"
    }
    joined, orphans = [], 0
    for r in records:
        if r.get("record_type") != RECORD_TYPE_QUIET_DECLARATION:
            continue
        if str(r.get("declared_by_record_id")) in completed_ids:
            joined.append(r)
        else:
            orphans += 1
    return joined, orphans


def build_pending_event(
    *,
    purpose: str,
    requested_context: list[dict],
    scheduled_by_cycle: int,
    scheduled_by_record_id: UUID,
    label: str | None = None,
    not_before: str | None = None,
    expires_at: str | None = None,
    durable_update_contract: dict | None = None,
    durable_update_example: dict | None = None,
    terminal_surface: dict | None = None,
) -> dict:
    """Create a pending event record. Does not write it."""
    purpose = str(purpose).strip()
    if not purpose:
        raise ValueError("purpose is required")
    context = validate_requested_context(requested_context)
    event_id = uuid4()
    record = {
        "record_type": "event_status",
        "event_id": str(event_id),
        "event_type": EVENT_TYPE_REFLECTION,
        "status": "pending",
        "created_at": utc_now_iso(),
        "scheduled_by_cycle": scheduled_by_cycle,
        "scheduled_by_record_id": str(scheduled_by_record_id),
        "purpose": purpose,
        "requested_context": context,
    }
    if label:
        record["label"] = str(label)
    if durable_update_contract is not None:
        if not isinstance(durable_update_contract, dict):
            raise ValueError("durable_update_contract must be an object")
        record["durable_update_contract"] = json.loads(
            json.dumps(durable_update_contract, default=str)
        )
    if durable_update_example is not None:
        if not isinstance(durable_update_example, dict):
            raise ValueError("durable_update_example must be an object")
        record["durable_update_example"] = json.loads(
            json.dumps(durable_update_example, default=str)
        )
    if terminal_surface is not None:
        record["terminal_surface"] = validate_terminal_surface(terminal_surface)
    if not_before:
        # Validate parseability but preserve original ISO spelling.
        datetime.fromisoformat(str(not_before).replace("Z", "+00:00"))
        record["not_before"] = str(not_before)
    if expires_at:
        # Validate parseability but preserve original ISO spelling.
        datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
        record["expires_at"] = str(expires_at)
    return record


def build_inbound_event(
    *,
    purpose: str,
    sender: str,
    label: str | None = None,
    not_before: str | None = None,
    expires_at: str | None = None,
    requested_context: list[dict] | None = None,
    event_id: str | None = None,
    assembly: dict | None = None,
    origin: str = "external",
) -> dict:
    """Create an externally-originated pending event. Does not write it.

    External events carry no scheduled_by provenance: the claim and envelope
    paths read those fields tolerantly, and fabricating scheduler provenance
    for a human sender would be false attribution.
    """
    purpose = str(purpose).strip()
    if not purpose:
        raise ValueError("purpose is required")
    sender = str(sender).strip()
    if not sender:
        raise ValueError("sender is required")
    record = {
        "record_type": "event_status",
        "event_id": str(uuid4()),
        "event_type": EVENT_TYPE_INBOUND,
        "status": "pending",
        "created_at": utc_now_iso(),
        "origin": origin,
        "sender": sender,
        "purpose": purpose,
    }
    if requested_context is not None:
        record["requested_context"] = validate_requested_context(requested_context)
    if label:
        record["label"] = str(label)
    for field, value in (("not_before", not_before), ("expires_at", expires_at)):
        if value:
            # Validate parseability but preserve original ISO spelling.
            datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            record[field] = str(value)
    if event_id is not None:
        record["event_id"] = str(UUID(str(event_id)))     # ValueError if not a UUID
    if assembly is not None:
        qid = str(assembly.get("assembly_question_id") or "")
        exp = assembly.get("expires_at")
        if not qid or not exp:
            raise ValueError("assembly needs assembly_question_id and expires_at")
        datetime.fromisoformat(str(exp).replace("Z", "+00:00"))
        record["assembly_question_id"] = qid
        record["expires_at"] = str(exp)
        record["defer_to_declared_quiet"] = True
    return record


def build_evidence_resume_event(
    *,
    evidence_request: dict,
    evidence_fulfillment: dict,
    purpose: str,
    label: str | None = None,
    not_before: str | None = None,
    terminal_surface: dict | None = None,
) -> dict:
    """Build a pending event that resumes work after evidence fulfillment."""
    if not isinstance(evidence_request, dict):
        raise ValueError("evidence_request must be an object")
    if not isinstance(evidence_fulfillment, dict):
        raise ValueError("evidence_fulfillment must be an object")
    if evidence_fulfillment.get("request_id") != evidence_request.get("request_id"):
        raise ValueError("evidence_fulfillment.request_id must match request")
    result_record_id = evidence_request.get("result_record_id")
    if not result_record_id:
        raise ValueError("evidence_request.result_record_id is required")
    wake_cycle = evidence_request.get("wake_cycle")
    if not isinstance(wake_cycle, int) or isinstance(wake_cycle, bool):
        raise ValueError("evidence_request.wake_cycle must be an integer")
    event = build_pending_event(
        purpose=purpose,
        requested_context=[
            {
                "tool": "recall",
                "record_id": str(UUID(str(result_record_id))),
            }
        ],
        scheduled_by_cycle=wake_cycle,
        scheduled_by_record_id=UUID(str(result_record_id)),
        label=label,
        not_before=not_before,
        terminal_surface=terminal_surface,
    )
    event["resumes_evidence_request_id"] = evidence_request.get("request_id")
    event["resumes_evidence_fulfillment_id"] = (
        evidence_fulfillment.get("fulfillment_id")
    )
    event["evidence_context"] = {
        "evidence_request": json.loads(json.dumps(evidence_request, default=str)),
        "evidence_fulfillment": json.loads(
            json.dumps(evidence_fulfillment, default=str)
        ),
    }
    return event


def _expand_result_record_id(value: object, result_record_id: str) -> object:
    if isinstance(value, str):
        return value.replace("<result_record_id>", result_record_id)
    if isinstance(value, list):
        return [_expand_result_record_id(item, result_record_id) for item in value]
    if isinstance(value, dict):
        return {
            key: (
                json.loads(json.dumps(item, default=str))
                if key == "continuation_request"
                else _expand_result_record_id(item, result_record_id)
            )
            for key, item in value.items()
        }
    return value


def build_bound_continuation_event(
    *,
    completed_event: dict,
    continuation_request: dict,
) -> dict | None:
    """Build a pending event bound to a completed event's result record.

    The helper is intentionally pure: it validates and returns a pending event
    record, but does not append to EventStore. A model-owned durable
    continuation request can use the string placeholder ``<result_record_id>``
    anywhere in JSON-safe fields to refer to the completed wake record.
    """
    if not isinstance(completed_event, dict):
        raise ValueError("completed_event must be an object")
    if not isinstance(continuation_request, dict):
        raise ValueError("continuation_request must be an object")
    if continuation_request.get("requested") is not True:
        return None

    result_record_id = completed_event.get("result_record_id")
    if not result_record_id:
        raise ValueError("completed_event.result_record_id is required")
    result_record_id = str(UUID(str(result_record_id)))

    wake_cycle = completed_event.get("wake_cycle")
    if not isinstance(wake_cycle, int) or isinstance(wake_cycle, bool):
        raise ValueError("completed_event.wake_cycle must be an integer")

    purpose = _expand_result_record_id(
        continuation_request.get("purpose"),
        result_record_id,
    )
    if not isinstance(purpose, str) or not purpose.strip():
        raise ValueError("continuation_request.purpose is required")

    requested_context = _expand_result_record_id(
        continuation_request.get("requested_context"),
        result_record_id,
    )
    label = _expand_result_record_id(
        continuation_request.get("label"),
        result_record_id,
    )
    not_before = _expand_result_record_id(
        continuation_request.get("not_before"),
        result_record_id,
    )
    expires_at = _expand_result_record_id(
        continuation_request.get("expires_at"),
        result_record_id,
    )
    terminal_surface = _expand_result_record_id(
        continuation_request.get("terminal_surface"),
        result_record_id,
    )
    contract = _expand_result_record_id(
        continuation_request.get("durable_update_contract"),
        result_record_id,
    )
    example = _expand_result_record_id(
        continuation_request.get("durable_update_example"),
        result_record_id,
    )

    event = build_pending_event(
        purpose=purpose,
        requested_context=requested_context,
        scheduled_by_cycle=wake_cycle,
        scheduled_by_record_id=UUID(result_record_id),
        label=label if isinstance(label, str) and label else None,
        not_before=not_before if isinstance(not_before, str) and not_before else None,
        expires_at=expires_at if isinstance(expires_at, str) and expires_at else None,
        durable_update_contract=contract if isinstance(contract, dict) else None,
        durable_update_example=example if isinstance(example, dict) else None,
        terminal_surface=terminal_surface if isinstance(terminal_surface, dict) else None,
    )
    event["bound_by"] = "continuation_request"
    event["bound_source_event_id"] = completed_event.get("event_id")
    event["bound_result_record_id"] = result_record_id
    if continuation_request.get("kind") is not None:
        event["continuation_kind"] = str(continuation_request["kind"])
    return event


class LeaseGateRequired(RuntimeError):
    """This door participates in the GPU lease; only the heartbeat's gate may claim."""


class StoreUnavailable(RuntimeError):
    """The store could not be locked inside the window, or a line is unreadable."""


NEXT_PENDING_LOCK_WINDOW_S = 2.0


@dataclass(frozen=True)
class WakeContext:
    """Framework-owned identity of the wake being run (spec §6, round three I1)."""
    event_id: str
    run_id: str
    started_at: str
    event: dict


class _GateToken:  # created only by hamutay.gpu_lease.gate while holding 4090.lock
    __slots__ = ()


@dataclass
class EventStore:
    """Append-only JSONL event store."""

    path: Path

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        door_file = self.path.parent / "door.json"
        self.lease_binding = None
        if door_file.exists():
            try:
                self.lease_binding = json.loads(door_file.read_text()).get("gpu_lease") or None
            except (OSError, json.JSONDecodeError) as e:
                raise LeaseGateRequired(f"unreadable {door_file}: {e}")

    @contextmanager
    def _locked(self):
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock_path.open("a") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    @contextmanager
    def _try_locked(self, timeout_s: float):
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + timeout_s
        with self._lock_path.open("a") as lock_file:
            while True:
                try:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise StoreUnavailable(f"{self._lock_path} busy for {timeout_s}s")
                    time.sleep(0.05)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def try_read_records(self, timeout_s: float = 2.0) -> list[dict]:
        with self._try_locked(timeout_s):
            try:
                return self._read_records_unlocked()
            except json.JSONDecodeError as e:
                raise StoreUnavailable(f"{self.path}: malformed line: {e}") from e

    def append_if_absent(self, event: dict, *, timeout_s: float = 2.0) -> bool:
        """At-most-once creation of a pending event by event_id (spec §7 outbox)."""
        with self._try_locked(timeout_s):
            try:
                records = self._read_records_unlocked()
            except json.JSONDecodeError as e:
                raise StoreUnavailable(f"{self.path}: malformed line: {e}") from e
            if any(r.get("event_id") == event["event_id"] for r in records):
                return False
            data = (json.dumps(event, default=str) + "\n").encode("utf-8")
            before = self.path.stat().st_size if self.path.exists() else 0
            with self.path.open("ab") as f:
                f.write(data); f.flush(); os.fsync(f.fileno())
            after = self.path.stat().st_size
            if after != before + len(data):
                raise StoreUnavailable(
                    f"{self.path}: short write (expected {before + len(data)} bytes, got {after})"
                )
            return True

    def _append_unlocked(self, record: dict) -> None:
        self._write_lines_unlocked([json.dumps(record, default=str) + "\n"])

    def _write_lines_unlocked(self, lines: list[str]) -> None:
        """One buffer: write, flush, fsync, verify growth.

        Non-interleaved and indivisible under process kill; NOT guaranteed
        indivisible under power loss. Boot recovery covers the residue.
        """
        data = "".join(lines)
        expected = len(data.encode())
        before = self.path.stat().st_size if self.path.exists() else 0
        with self.path.open("a") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        after = self.path.stat().st_size
        if after - before != expected:
            raise OSError(
                f"short write to {self.path}: expected +{expected}, got +{after - before}"
            )

    def _read_records_unlocked(self) -> list[dict]:
        if not self.path.exists():
            return []
        with self.path.open() as f:
            return [json.loads(line) for line in f if line.strip()]

    @staticmethod
    def _latest_by_event_id_from_records(records: list[dict]) -> dict[str, dict]:
        latest: dict[str, dict] = {}
        for record in records:
            event_id = record.get("event_id")
            if event_id:
                latest[str(event_id)] = record
        return latest

    def append(self, record: dict) -> None:
        with self._locked():
            self._append_unlocked(record)

    def append_derived(self, derive, *, timeout_s: float = 2.0) -> list[dict]:
        """Under one bounded lock: read, let `derive(records)` decide what to append, write it as one buffer.

        For writers whose record depends on what is already there (the board's
        filter generation, its reconciliation pass). Returns what was written.
        """
        with self._try_locked(timeout_s):
            try:
                records = self._read_records_unlocked()
            except json.JSONDecodeError as e:
                raise StoreUnavailable(f"{self.path}: malformed line: {e}") from e
            out = list(derive(records) or [])
            if out:
                self._write_lines_unlocked([json.dumps(r, default=str) + "\n" for r in out])
            return out

    def append_many(self, records: list[dict]) -> None:
        """Append a batch as one buffer and one write syscall.

        Non-interleaved and indivisible under process kill; NOT guaranteed
        indivisible under power loss. Boot recovery covers the residue.
        """
        if not records:
            return
        lines = [json.dumps(record, default=str) + "\n" for record in records]
        with self._locked():
            self._write_lines_unlocked(lines)

    def read_records(self) -> list[dict]:
        with self._locked():
            return self._read_records_unlocked()

    def latest_by_event_id(self) -> dict[str, dict]:
        return self._latest_by_event_id_from_records(self.read_records())

    def next_pending(self, *, now: datetime | None = None) -> dict | None:
        """Return the oldest claimable pending event by created_at, if any.

        Read-only and advisory: the claim path re-checks under the lock. The lock
        window is bounded because the poll loop calls this for every door, and a
        door holding its own store lock must not stall the others (I1); on timeout
        the read falls back to unlocked, which is what a torn concurrent append
        would have done to the blocking read anyway.
        """
        try:
            with self._try_locked(NEXT_PENDING_LOCK_WINDOW_S):
                records = self._read_records_unlocked()
        except StoreUnavailable:
            try:
                records = self._read_records_unlocked()
            except json.JSONDecodeError:
                return None
        latest = self._latest_by_event_id_from_records(records)
        pending = sorted((r for r in latest.values() if r.get("status") == "pending"),
                         key=lambda r: r.get("created_at", ""))
        current = now or datetime.now(timezone.utc)
        board_holds = _board_holds(records, pending, current)
        for event in pending:
            if str(event.get("event_id")) in board_holds:
                continue
            if is_expired(event, now=current):
                return event
            if not is_due(event, now=current):
                continue
            if event.get("defer_to_declared_quiet"):
                kind, _ = assembly_claimable(records, event, current)
                if kind == "deferred":
                    continue
            return event
        return None

    def append_running(self, event: dict, run_id: UUID | None = None) -> dict:
        record = self._build_running(event, run_id=run_id)
        self.append(record)
        return record

    def _build_running(self, event: dict, run_id: UUID | None = None,
                       now: datetime | None = None) -> dict:
        # The claim is evaluated at `now` (due, expiry, quiet); the wake it
        # opens starts at the same instant. The assembly compares this stamp
        # against a question's closes_at, so a stamp from a different clock
        # than the one that judged the claim would let a wake begin "after"
        # a closing that the same call judged still open.
        return {
            "record_type": "event_status",
            "event_id": event["event_id"],
            "event_type": event.get("event_type", EVENT_TYPE_REFLECTION),
            "status": "running",
            "run_id": str(run_id or uuid4()),
            "started_at": (now or datetime.now(timezone.utc)).isoformat(),
        }

    def claim_next_pending(
        self,
        *,
        now: datetime | None = None,
        run_id: UUID | None = None,
        lease_token: object | None = None,
    ) -> tuple[dict, dict] | None:
        """Atomically mark the oldest runnable pending event as running."""
        if self.lease_binding and not isinstance(lease_token, _GateToken):
            raise LeaseGateRequired(
                f"store bound to gpu lease {self.lease_binding}; claim through the heartbeat gate"
            )
        with self._locked():
            records = self._read_records_unlocked()
            latest = self._latest_by_event_id_from_records(records)
            pending = [
                r for r in latest.values()
                if r.get("status") == "pending"
            ]
            pending.sort(key=lambda r: r.get("created_at", ""))
            board_tried = False
            for event in pending:
                if event.get("event_type") == EVENT_TYPE_BOARD_MATCH:
                    # Coalesced at claim (board contract §7): the first board
                    # event reached claims every claimable one with it, or none.
                    if board_tried:
                        continue
                    board_tried = True
                    from hamutay.board.delivery import claim_board_batch
                    appends, primary, running = claim_board_batch(
                        records,
                        [r for r in pending if r.get("event_type") == EVENT_TYPE_BOARD_MATCH],
                        now=now or datetime.now(timezone.utc),
                        run_id=run_id,
                        build_running=self._build_running,
                        quiet_claimable=lambda recs, ev, at: assembly_claimable(recs, ev, at)[0] == "claimable",
                        is_due=is_due,
                    )
                    if appends:
                        self._write_lines_unlocked(
                            [json.dumps(r, default=str) + "\n" for r in appends])
                    if primary is not None:
                        return primary, running
                    continue
                if is_expired(event, now=now):
                    expired = _expired_record(event)
                    self._append_unlocked(expired)
                    return event, expired
                if event.get("defer_to_declared_quiet"):
                    kind, detail = assembly_claimable(
                        records, event, now or datetime.now(timezone.utc))
                    if kind == "deferred":
                        continue
                    if kind == "expire_by_quiet":
                        expired = _expired_record(
                            event,
                            {"reason": "skipped_by_quiet", "quiet_until": detail["quiet_until"]},
                        )
                        self._append_unlocked(expired)
                        return event, expired
                if not is_due(event, now=now):
                    continue
                running = self._build_running(event, run_id=run_id, now=now)
                self._append_unlocked(running)
                return event, running
        return None

    def _build_completed(
        self,
        *,
        event: dict,
        run_id: str,
        wake_cycle: int,
        result_record_id: UUID,
        response_text: str,
        context_results: list[dict] | None = None,
        outcome_observation: dict | None = None,
        wake_validation: dict | None = None,
        auto_continuation_event: dict | None = None,
        admission: dict | None = None,
        final_turn: dict | None = None,
        unexecuted_tool_calls: list[dict] | None = None,
    ) -> dict:
        record = {
            "record_type": "event_status",
            "event_id": event["event_id"],
            "event_type": event.get("event_type", EVENT_TYPE_REFLECTION),
            "status": "completed",
            "run_id": run_id,
            "completed_at": utc_now_iso(),
            "wake_cycle": wake_cycle,
            "result_record_id": str(result_record_id),
            "response_text": response_text,
        }
        if context_results is not None:
            record["context_results"] = context_results
        if outcome_observation is not None:
            record["outcome_observation"] = outcome_observation
        if wake_validation is not None:
            record["wake_validation"] = wake_validation
        if admission is not None:
            record["admission"] = admission
        if final_turn:
            record["final_turn"] = {
                "tools_offered": bool(final_turn.get("tools_offered")),
                "all_tools_withdrawn": bool(final_turn.get("all_tools_withdrawn")),
            }
        if unexecuted_tool_calls:
            # names only: parameter values are the resident's words (spec §1)
            record["unexecuted_tool_calls"] = [
                {"function": str(c.get("function"))} for c in unexecuted_tool_calls
            ]
        if auto_continuation_event is not None:
            record["auto_continuation_appended"] = True
            record["auto_continuation_event_id"] = (
                auto_continuation_event.get("event_id")
            )
        return record

    def append_completed(self, **kwargs) -> dict:
        record = self._build_completed(**kwargs)
        self.append(record)
        return record

    def append_completed_atomic(self, **kwargs) -> dict:
        """Persist the completed record and its bound continuation together.

        One append_many batch (single write) closes the crash window between
        "wake finished" and "its future exists" down to power-loss scale.
        """
        auto_continuation_event = kwargs.get("auto_continuation_event")
        batch = kwargs.pop("batch_events", None) or []
        record = self._build_completed(**kwargs)
        # A coalesced board batch completes as one wake: every other event in
        # it gets a lean completed row (same run, cycle and result record),
        # written before the primary's so the primary stays the latest outcome.
        extras = [_batch_completed(record, e) for e in batch if e["event_id"] != record["event_id"]]
        lines = extras + [record] + ([auto_continuation_event] if auto_continuation_event is not None else [])
        if len(lines) > 1:
            self.append_many(lines)
        else:
            self.append(record)
        return record

    def append_policy_disposition(
        self,
        *,
        event: dict,
        run_id: str,
        wake_cycle: int,
        result_record_id: UUID | str,
        policy_decision: dict,
        policy_result: dict | None = None,
        auto_continuation_event: dict | None = None,
    ) -> dict:
        """Append a lifecycle-neutral policy disposition for a completed wake."""
        if not isinstance(policy_decision, dict):
            raise ValueError("policy_decision must be an object")
        action = policy_decision.get("action")
        if action not in VALID_POLICY_ACTIONS:
            raise ValueError(
                "policy_decision.action must be one of: "
                f"{', '.join(sorted(VALID_POLICY_ACTIONS))}"
            )
        result = policy_result if isinstance(policy_result, dict) else {}
        record = {
            "record_type": "policy_disposition",
            "disposition_id": str(uuid4()),
            "source_event_id": event["event_id"],
            "event_type": event.get("event_type", EVENT_TYPE_REFLECTION),
            "run_id": run_id,
            "wake_cycle": int(wake_cycle),
            "result_record_id": str(result_record_id),
            "recorded_at": utc_now_iso(),
            "policy_action": action,
            "policy_rationale": policy_decision.get("rationale"),
            "completion_condition": policy_decision.get("completion_condition"),
        }
        if result:
            record["policy_result"] = json.loads(json.dumps(result, default=str))
            missing = result.get("missing_evidence")
            if isinstance(missing, list):
                record["missing_evidence"] = json.loads(
                    json.dumps(missing, default=str)
                )
        if action == "ask_external_evidence":
            record["classification"] = "evidence_blocked"
        elif action == "stop_complete":
            record["classification"] = "complete"
        elif action == "continue_after":
            record["classification"] = "continued"
        elif action == "abandon":
            record["classification"] = "abandoned"
        elif action == "defer":
            record["classification"] = "deferred"
        if auto_continuation_event is not None:
            record["continuation_event_id"] = auto_continuation_event.get(
                "event_id"
            )
            if auto_continuation_event.get("continuation_kind") is not None:
                record["continuation_kind"] = auto_continuation_event.get(
                    "continuation_kind"
                )
        self.append(record)
        return record

    def append_evidence_request(
        self,
        *,
        policy_disposition: dict,
    ) -> dict:
        """Append an open evidence request from an evidence-block disposition."""
        if not isinstance(policy_disposition, dict):
            raise ValueError("policy_disposition must be an object")
        if policy_disposition.get("policy_action") != "ask_external_evidence":
            raise ValueError(
                "policy_disposition.policy_action must be ask_external_evidence"
            )
        missing = policy_disposition.get("missing_evidence")
        if not isinstance(missing, list) or not missing:
            raise ValueError("policy_disposition.missing_evidence is required")
        record = {
            "record_type": "evidence_request",
            "request_id": str(uuid4()),
            "source_event_id": policy_disposition.get("source_event_id"),
            "source_disposition_id": policy_disposition.get("disposition_id"),
            "run_id": policy_disposition.get("run_id"),
            "wake_cycle": policy_disposition.get("wake_cycle"),
            "result_record_id": policy_disposition.get("result_record_id"),
            "status": "open",
            "created_at": utc_now_iso(),
            "missing_evidence": json.loads(json.dumps(missing, default=str)),
            "policy_rationale": policy_disposition.get("policy_rationale"),
        }
        self.append(record)
        return record

    def append_evidence_fulfillment(
        self,
        *,
        evidence_request: dict,
        evidence: dict,
        source: str | None = None,
    ) -> dict:
        """Append evidence satisfying an evidence request."""
        if not isinstance(evidence_request, dict):
            raise ValueError("evidence_request must be an object")
        if evidence_request.get("record_type") != "evidence_request":
            raise ValueError("evidence_request.record_type must be evidence_request")
        if not isinstance(evidence, dict) or not evidence:
            raise ValueError("evidence must be a non-empty object")
        record = {
            "record_type": "evidence_fulfillment",
            "fulfillment_id": str(uuid4()),
            "request_id": evidence_request.get("request_id"),
            "fulfilled_at": utc_now_iso(),
            "source": source,
            "evidence": json.loads(json.dumps(evidence, default=str)),
        }
        self.append(record)
        return record

    def append_failed(
        self,
        *,
        event: dict,
        run_id: str,
        exc: Exception,
        context_results: list[dict] | None = None,
        admission: dict | None = None,
    ) -> dict:
        record = {
            "record_type": "event_status",
            "event_id": event["event_id"],
            "event_type": event.get("event_type", EVENT_TYPE_REFLECTION),
            "status": "failed",
            "run_id": run_id,
            "failed_at": utc_now_iso(),
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        if context_results is not None:
            record["context_results"] = context_results
        if admission is not None:
            record["admission"] = admission
        self.append(record)
        return record

    def append_failed_with_deferral(
        self,
        *,
        event: dict,
        run_id: str,
        exc: Exception,
        context_results: list[dict] | None = None,
        admission: dict | None = None,
        now: datetime | None = None,
    ) -> tuple[dict, dict | None]:
        """Fail this run and re-pend the event after a backoff, because the
        provider failed, not the wake (spec 2026-10-25-transient-failure-
        deferral-design.md). One buffer under one lock, like the compact
        retry. Past the cap, or past the event's expiry, only `failed` is
        written.
        """
        current = now or datetime.now(timezone.utc)
        failed = {
            "record_type": "event_status",
            "event_id": event["event_id"],
            "event_type": event.get("event_type", EVENT_TYPE_REFLECTION),
            "status": "failed",
            "run_id": run_id,
            "failed_at": utc_now_iso(),
            "error_type": type(exc).__name__,
            "error": str(exc),
            "detail": {"transient": True},
        }
        if context_results is not None:
            failed["context_results"] = context_results
        if admission is not None:
            failed["admission"] = admission
        with self._locked():
            records = self._read_records_unlocked()
            # Count this event's own deferral rows; a compact retry inherits
            # detail, so its copy is not a deferral and is not counted.
            earlier = sum(
                1 for r in records
                if r.get("event_id") == event["event_id"]
                and (r.get("detail") or {}).get("transient_retry")
                and not (r.get("detail") or {}).get("compact_context")
            )
            if earlier >= TRANSIENT_RETRY_CAP:
                failed["detail"]["retry_cap_reached"] = True
                self._append_unlocked(failed)
                return failed, None
            k = earlier + 1
            retry_at = current + transient_retry_delay(k)
            expires = _parse_iso(event.get("expires_at"))
            if expires is not None and retry_at >= expires:
                failed["detail"]["retry_after_expiry"] = True
                self._append_unlocked(failed)
                return failed, None
            failed["detail"]["retry_at"] = retry_at.isoformat()
            retry = {
                key: value
                for key, value in event.items()
                if key not in (
                    "status",
                    "run_id",
                    "started_at",
                    "recovered_by",
                    "recovered_at",
                    "recovered_from_run_id",
                )
            }
            retry.update({
                "status": "pending",
                # The original created_at keeps the event's place in the queue.
                "created_at": event.get("created_at") or utc_now_iso(),
                "not_before": retry_at.isoformat(),
                "detail": {
                    **(event.get("detail") or {}),
                    "transient_retry": k,
                    "retry_of_run": run_id,
                },
            })
            self._write_lines_unlocked([
                json.dumps(failed, default=str) + "\n",
                json.dumps(retry, default=str) + "\n",
            ])
        return failed, retry

    def append_failed_and_repend(
        self,
        *,
        event: dict,
        run_id: str,
        exc: Exception,
        context_results: list[dict] | None = None,
        admission: dict | None = None,
    ) -> tuple[dict, dict]:
        """Fail this run and put the event straight back to pending, because
        the workspace could not spend (plaza seq 290; spec 2026-12-12-pool-
        move-harness-changes.md, change 2). The heartbeat rests until the
        next UTC midnight, so the copy carries no not_before and no cap: the
        event is not consumed, only its run. One buffer under one lock.
        """
        failed = {
            "record_type": "event_status",
            "event_id": event["event_id"],
            "event_type": event.get("event_type", EVENT_TYPE_REFLECTION),
            "status": "failed",
            "run_id": run_id,
            "failed_at": utc_now_iso(),
            "error_type": type(exc).__name__,
            "error": str(exc),
            "detail": {"workspace_limit": True},
        }
        if context_results is not None:
            failed["context_results"] = context_results
        if admission is not None:
            failed["admission"] = admission
        repend = {
            key: value
            for key, value in event.items()
            if key not in (
                "status",
                "run_id",
                "started_at",
                "recovered_by",
                "recovered_at",
                "recovered_from_run_id",
            )
        }
        # A transient_retry marker inherited from an earlier deferral would be
        # counted again by append_failed_with_deferral's cap on every midnight
        # retry; this copy is not a deferral.
        inherited = {k: v for k, v in (event.get("detail") or {}).items()
                     if k != "transient_retry"}
        repend.update({
            "status": "pending",
            # The original created_at keeps the event's place in the queue.
            "created_at": event.get("created_at") or utc_now_iso(),
            "detail": {**inherited, "workspace_limit_retry": True, "retry_of_run": run_id},
        })
        self.append_many([failed, repend])
        return failed, repend

    def has_compact_retry(self, event_id: str) -> bool:
        """True once this event has already been re-pended for a compact run."""
        return self._has_compact_retry_in(self.read_records(), event_id)

    @staticmethod
    def _has_compact_retry_in(records: list[dict], event_id: str) -> bool:
        return any(
            record.get("record_type") == "event_status"
            and record.get("event_id") == event_id
            and (record.get("detail") or {}).get("compact_context")
            for record in records
        )

    def append_failed_with_retry(
        self,
        *,
        event: dict,
        run_id: str,
        exc: Exception,
        reason: str,
        context_results: list[dict] | None = None,
        admission: dict | None = None,
    ) -> tuple[dict, dict | None]:
        """Fail this run and re-pend the event once, compacted (spec §6).

        The `failed` row and the compact pending copy are written as one
        buffer under one lock, so a reader never sees the failure without
        its retry. A second window failure on the compact run finds the
        compact row already there and is terminal: only `failed` is written.
        """
        failed = {
            "record_type": "event_status",
            "event_id": event["event_id"],
            "event_type": event.get("event_type", EVENT_TYPE_REFLECTION),
            "status": "failed",
            "run_id": run_id,
            "failed_at": utc_now_iso(),
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        if context_results is not None:
            failed["context_results"] = context_results
        if admission is not None:
            failed["admission"] = admission
        with self._locked():
            records = self._read_records_unlocked()
            if self._has_compact_retry_in(records, event["event_id"]):
                self._append_unlocked(failed)
                return failed, None
            retry = {
                key: value
                for key, value in event.items()
                if key not in (
                    "status",
                    "run_id",
                    "started_at",
                    "recovered_by",
                    "recovered_at",
                    "recovered_from_run_id",
                )
            }
            retry.update({
                "status": "pending",
                "created_at": utc_now_iso(),
                "detail": {
                    **(event.get("detail") or {}),
                    "compact_context": True,
                    "retry_of_run": run_id,
                    "reason": reason,
                },
            })
            self._write_lines_unlocked([
                json.dumps(failed, default=str) + "\n",
                json.dumps(retry, default=str) + "\n",
            ])
        return failed, retry

    def append_expired(self, event: dict) -> dict:
        record = {
            "record_type": "event_status",
            "event_id": event["event_id"],
            "event_type": event.get("event_type", EVENT_TYPE_REFLECTION),
            "status": "expired",
            "expired_at": utc_now_iso(),
        }
        self.append(record)
        return record

    def suppress_pending(
        self,
        *,
        reason: str,
        policy: str,
        suppressed_by_record_id: str | UUID | None = None,
        suppressed_by_cycle: int | None = None,
        suppressed_by_classification: str | None = None,
    ) -> list[dict]:
        """Mark all currently pending events as suppressed by scheduler policy."""
        suppressed: list[dict] = []
        with self._locked():
            latest = self._latest_by_event_id_from_records(
                self._read_records_unlocked()
            )
            pending = [
                record for record in latest.values()
                if record.get("status") == "pending"
            ]
            pending.sort(key=lambda record: str(record.get("created_at", "")))
            for event in pending:
                record = {
                    "record_type": "event_status",
                    "event_id": event["event_id"],
                    "event_type": event.get("event_type", EVENT_TYPE_REFLECTION),
                    "status": "suppressed",
                    "suppressed_at": utc_now_iso(),
                    "suppressed_by_policy": policy,
                    "suppression_reason": reason,
                }
                if suppressed_by_record_id is not None:
                    record["suppressed_by_record_id"] = str(
                        suppressed_by_record_id
                    )
                if suppressed_by_cycle is not None:
                    record["suppressed_by_cycle"] = int(suppressed_by_cycle)
                if suppressed_by_classification is not None:
                    record["suppressed_by_classification"] = (
                        suppressed_by_classification
                    )
                self._append_unlocked(record)
                suppressed.append(record)
        return suppressed


def _batch_completed(primary: dict, event: dict) -> dict:
    """The completed row for a non-primary event of a coalesced batch: the primary's
    wake facts (including any unexecuted-call evidence, so rule (d) is not cleared by
    a sibling row), without its response text, context results or continuation."""
    skip = {"response_text", "context_results", "outcome_observation", "wake_validation", "admission",
            "auto_continuation_appended", "auto_continuation_event_id"}
    row = {k: v for k, v in primary.items() if k not in skip}
    row["event_id"] = event["event_id"]
    row["event_type"] = event.get("event_type", EVENT_TYPE_REFLECTION)
    row["completed_with_event_id"] = primary["event_id"]
    return row


def _board_holds(records: list[dict], pending: list[dict], now: datetime) -> dict:
    """event_id -> (kind, until) for pending board events not claimable now (gate absent,
    superseded, or over the daily board-wake limit). Empty when there are none."""
    if not any(e.get("event_type") == EVENT_TYPE_BOARD_MATCH for e in pending):
        return {}
    from hamutay.board.delivery import holds_for_summary
    return holds_for_summary(records, pending, now if now.tzinfo else now.replace(tzinfo=timezone.utc))


def _expired_record(event: dict, detail: dict | None = None) -> dict:
    """The event_status record claim_next_pending appends when an event expires.

    detail is omitted (no "detail" key) for a plain expiry, and carries the
    assembly_claimable reason/quiet_until when an assembly event expires by quiet.
    """
    record = {
        "record_type": "event_status",
        "event_id": event["event_id"],
        "event_type": event.get("event_type", EVENT_TYPE_REFLECTION),
        "status": "expired",
        "expired_at": utc_now_iso(),
    }
    if detail is not None:
        record["detail"] = detail
    return record


def is_expired(event: dict, *, now: datetime | None = None) -> bool:
    expires_at = event.get("expires_at")
    if not expires_at:
        return False
    deadline = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=timezone.utc)
    return (now or datetime.now(timezone.utc)) >= deadline


# A provider failure that time may cure defers the event instead of ending it
# (spec 2026-10-25-transient-failure-deferral-design.md). Both providers raise
# RuntimeError with these prefixes; the prefixes are the contract.
TRANSIENT_STATUS_CODES = (408, 429, 500, 502, 503, 504, 529)
TRANSIENT_RETRY_CAP = 8
_TRANSIENT_CODES_RE = "|".join(str(c) for c in TRANSIENT_STATUS_CODES)
_TRANSIENT_PATTERNS = (
    re.compile(r"OpenAI backend error: \{.*['\"]code['\"]: (" + _TRANSIENT_CODES_RE + r")\b", re.S),
    re.compile(r"OpenAI backend transport failed after retries"),
    re.compile(r"anthropic-direct error (" + _TRANSIENT_CODES_RE + r")\b"),
    re.compile(r"anthropic-direct transport failed"),
)


def _is_workspace_limit(exc: BaseException) -> bool:
    """True when the anthropic-direct workspace could not spend (plaza seq 290).

    Imported here, not at module scope: anthropic_direct imports taste_open,
    which imports this module.
    """
    from hamutay.anthropic_direct import WorkspaceLimitReached
    return isinstance(exc, WorkspaceLimitReached)


def is_transient_provider_failure(exc: BaseException) -> bool:
    """True when a wake failed because the provider did, in a way time may cure.

    A ReadTimeout after the transport timeout is deliberately not transient:
    the substrate was still generating, and a retry re-runs the same
    generation against the same clock.
    """
    text = str(exc)
    return any(p.search(text) for p in _TRANSIENT_PATTERNS)


def transient_retry_delay(k: int) -> timedelta:
    """The k-th deferral's wait: 5 minutes doubling, at most 6 hours."""
    return min(timedelta(minutes=5) * (2 ** (k - 1)), timedelta(hours=6))


def is_due(event: dict, *, now: datetime | None = None) -> bool:
    not_before = event.get("not_before")
    if not not_before:
        return True
    threshold = datetime.fromisoformat(str(not_before).replace("Z", "+00:00"))
    if threshold.tzinfo is None:
        threshold = threshold.replace(tzinfo=timezone.utc)
    return (now or datetime.now(timezone.utc)) >= threshold


def assembly_claimable(records: list[dict], event: dict, now: datetime) -> tuple[str, dict]:
    """Spec §5: an assembly event does not knock during a TIMED declared quiet."""
    if not event.get("defer_to_declared_quiet"):
        return "claimable", {}
    decl = quiet_declaration_for_latest_wake(records)
    until = (decl or {}).get("until")
    if not until:
        return "claimable", {}
    until_dt = _parse_iso_utc(until)
    if until_dt is None or until_dt <= now:
        return "claimable", {}
    exp = _parse_iso_utc(event.get("expires_at"))
    if exp is not None and until_dt >= exp:
        return "expire_by_quiet", {"quiet_until": until}
    return "deferred", {"quiet_until": until}


def _parse_iso(value: object) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def resolve_requested_context(
    requests: list[dict],
    *,
    prior_states: list[tuple[int, UUID, dict, str]],
    bridge=None,
) -> list[dict]:
    """Resolve a v1 requested_context list using existing memory tools."""
    from hamutay.tools.memory import tool_compare, tool_recall, tool_walk

    context = validate_requested_context(requests)
    results: list[dict] = []
    for request in context:
        params = {k: v for k, v in request.items() if k != "tool"}
        if request["tool"] == "recall":
            result = tool_recall(params, prior_states=prior_states, bridge=bridge)
        elif request["tool"] == "compare":
            result = tool_compare(params, prior_states=prior_states)
        elif request["tool"] == "walk":
            result = tool_walk(params, prior_states=prior_states, bridge=bridge)
        else:
            result = {"error": f"Unsupported context tool: {request['tool']}"}
        results.append({"request": request, "result": result})
    return results


def _format_wait(seconds: float) -> str:
    total = max(int(seconds), 0)
    return f"{total // 3600}h {(total % 3600) // 60}m"


def _format_span(seconds: float) -> str:
    """Like _format_wait, but days first once a span passes a day."""
    total = max(int(seconds), 0)
    if total < 86400:
        return _format_wait(total)
    return f"{total // 86400}d {(total % 86400) // 3600}h"


def _parse_iso_utc(value) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _rest_episode_key(detail: dict) -> object:
    """The identity a 'resting' record's continuation is grouped by.

    Substrate (GPU lease) rests carry detail.episode_id; budget rests carry
    detail.day. A later 'resting' record with the same key continues the
    episode, generalising the original same-day budget rule.
    """
    return detail.get("episode_id") or detail.get("day")


def _rest_episodes(statuses: list[dict], now: datetime) -> list[dict]:
    """Rest episodes from heartbeat_status records, in order.

    A 'resting' record starts an episode. Later 'resting' records with the
    same key (detail.episode_id, or detail.day for budget rests — a
    restart's continuation), and the 'waking' boot record that precedes
    such a continuation, belong to it. The episode ends at the first status
    that is none of those; an episode with no such status is open, and
    carries end=None (and closing_index=None).
    """
    episodes: list[dict] = []
    i = 0
    while i < len(statuses):
        record = statuses[i]
        if record.get("status") != "resting":
            i += 1
            continue
        start = _parse_iso_utc(record.get("created_at"))
        if start is None:
            i += 1
            continue
        detail = record.get("detail") or {}
        key = _rest_episode_key(detail)
        j = i + 1
        end = None
        closing_index = None
        while j < len(statuses):
            nxt = statuses[j]
            same_rest = (
                nxt.get("status") == "resting"
                and _rest_episode_key(nxt.get("detail") or {}) == key
            )
            boot_before_rest = (
                nxt.get("status") == "waking"
                and j + 1 < len(statuses)
                and statuses[j + 1].get("status") == "resting"
                and _rest_episode_key(statuses[j + 1].get("detail") or {}) == key
            )
            if same_rest or boot_before_rest:
                j += 1
                continue
            end = _parse_iso_utc(nxt.get("created_at"))
            closing_index = j
            break
        episodes.append({
            "start": start,
            "end": end,
            "detail": detail,
            "reason": record.get("reason") or "rest",
            "episode_id": detail.get("episode_id"),
            "closing_index": closing_index,
        })
        i = j if j > i else i + 1
    return episodes


_SUBSTRATE_REASONS = {"substrate_lent", "substrate_lease_unreadable"}


def _find_record_index(records: list[dict], target: dict) -> int | None:
    """The index of `target` within `records`, matched by identity where
    possible.

    Real heartbeat_status records carry a unique heartbeat_record_id;
    prefer that so two value-equal records (e.g. in tests) never collide.
    Falls back to object identity, then value equality, for records that
    lack it.
    """
    record_id = target.get("heartbeat_record_id")
    if record_id is not None:
        for i, r in enumerate(records):
            if r.get("heartbeat_record_id") == record_id:
                return i
        return None
    for i, r in enumerate(records):
        if r is target:
            return i
    for i, r in enumerate(records):
        if r == target:
            return i
    return None


def _rest_episode_because(episode: dict) -> str:
    """The clause explaining why the heartbeat rested for this episode."""
    reason, detail = episode["reason"], episode["detail"]
    if reason == "substrate_lent":
        return (
            f'GPU allocated to another workload; lease record: holder '
            f'"{detail.get("holder")}", purpose "{detail.get("purpose")}"'
        )
    if reason == "substrate_lease_unreadable":
        return f"GPU lease state unreadable; quarantine {detail.get('episode_id')}"
    if reason == "workspace_limit_reached":
        # Plaza seq 290: the API's own words, not a paraphrase of them.
        return (
            f"Anthropic workspace {detail.get('workspace_id')} reached its limit; "
            f'the API said "{detail.get("message")}"; next try at {detail.get("resumes_at")}'
        )
    why = []
    cost, daily_usd = detail.get("cost_usd"), detail.get("daily_usd")
    if isinstance(cost, (int, float)) and isinstance(daily_usd, (int, float)):
        bound = " (lower bound)" if detail.get("cost_is_lower_bound") else ""
        why.append(f"cost {cost:.2f}{bound} of {daily_usd:.2f} USD")
    if detail.get("wakes") is not None:
        why.append(f"{detail['wakes']} wakes")
    if detail.get("unmeasured_wakes") is not None:
        why.append(f"{detail['unmeasured_wakes']} unmeasured")
    because = str(reason).replace("_", " ")
    if why:
        because += ": " + ", ".join(why)
    return because


def operational_notes_for_event(
    records: list[dict], event: dict, *, now: datetime
) -> list[str]:
    """Facts about the world the resident is owed when a wake runs an event.

    Rule (a): one note per rest episode whose interval intersects the
    event's pending interval (created_at up to now, the moment this wake
    claims it). The wait reported is the overlap, not total queue age. An
    episode still open is reported as resting-since with no invented end.

    Rule (b): for a closed substrate (GPU lease) episode that produced no
    rule-(a) note in this envelope, the first event claimed after the loan
    closed is told about it once — at-least-once: a failed/crashed claim
    leaves the note in place for the retry.
    """
    created = _parse_iso_utc(event.get("created_at"))
    if created is None:
        # rules (a)/(b) need the event's age; rules (c) and (d) do not (failed-wake spec r2)
        return failed_wake_notes(records, event) + unexecuted_call_notes(records, event)
    now = now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)
    statuses = [r for r in records if r.get("record_type") == "heartbeat_status"]
    episodes = _rest_episodes(statuses, now)
    notes: list[str] = []
    told: set[object] = set()
    for episode in episodes:
        start, end = episode["start"], episode["end"]
        effective_end = end if end is not None else now
        if created >= effective_end or start >= now:
            continue
        because = _rest_episode_because(episode)
        waited = _format_wait((effective_end - max(created, start)).total_seconds())
        if end is None:
            extra = []
            if episode["detail"].get("expires_at"):
                extra.append(f"the lease expires at {episode['detail']['expires_at']}")
            if episode["detail"].get("expected_until"):
                extra.append(
                    f"the holder's estimate of return is {episode['detail']['expected_until']}"
                )
            clause = because if not extra else because + "; " + "; ".join(extra)
            notes.append(
                f"heartbeat has been resting since {start.isoformat()} ({clause}); "
                f"this event has waited {waited} of it."
            )
        else:
            notes.append(
                f"heartbeat rested from {start.isoformat()} to {end.isoformat()} "
                f"({because}); this event waited {waited} of it."
            )
        if episode.get("episode_id"):
            told.add(episode["episode_id"])
    for episode in episodes:
        if episode["reason"] not in _SUBSTRATE_REASONS:
            continue
        if episode["end"] is None or episode.get("closing_index") is None:
            continue
        episode_id = episode.get("episode_id")
        if episode_id in told:
            continue
        closing = statuses[episode["closing_index"]]
        idx = _find_record_index(records, closing)
        if idx is None:
            continue
        if any(
            r.get("record_type") == "event_status" and r.get("status") == "completed"
            for r in records[idx + 1 :]
        ):
            continue
        because = _rest_episode_because(episode)
        notes.append(
            f"Before this event existed, the heartbeat rested from "
            f"{episode['start'].isoformat()} to {episode['end'].isoformat()} ({because})."
        )
    declaration = quiet_declaration_for_latest_wake(records)
    if declaration is not None:
        # The quiet began when the declaring wake completed, not when the
        # tool was called, and ends when this event was claimed (its running
        # record), not at the scheduler's batch timestamp.
        declaring_wake = latest_wake_outcome(records)
        quiet_from = _parse_iso_utc((declaring_wake or {}).get("completed_at"))
        claimed = [
            r for r in records
            if r.get("record_type") == "event_status"
            and r.get("event_id") == event.get("event_id")
            and r.get("status") == "running"
        ]
        quiet_to = _parse_iso_utc(claimed[-1].get("started_at")) if claimed else now
        note = (
            f"Your cycle {declaration.get('declared_by_cycle')} declared quiet on "
            f"{declaration.get('created_at')}: \"{declaration.get('reason')}\""
        )
        if declaration.get("until"):
            note += f" (until {declaration['until']})"
        if quiet_from is not None and quiet_to is not None and quiet_to >= quiet_from:
            lasted = _format_span((quiet_to - quiet_from).total_seconds())
            note += f". This wake ends that quiet after {lasted}."
        else:
            note += ". This wake ends that quiet."
        notes.append(note)
    notes.extend(failed_wake_notes(records, event))
    notes.extend(unexecuted_call_notes(records, event))
    return notes


FAILED_WAKE_NOTE_LIMIT = 5
FAILED_WAKE_ERROR_CHARS = 300


def failed_wake_notes(records: list[dict], event: dict) -> list[str]:
    """Rule (c): every wake that failed since the last completed one, told to the
    next wake (spec docs/superpowers/specs/2026-10-06-failed-wake-note-design.md).

    At-least-once and self-clearing: once a wake completes, nothing before it
    is selected. A fact, not advice -- the error is given as recorded.
    """
    last_completed = -1
    for i, r in enumerate(records):
        if r.get("record_type") == "event_status" and r.get("status") == "completed":
            last_completed = i
    failures = [
        r for r in records[last_completed + 1:]
        if r.get("record_type") == "event_status" and r.get("status") == "failed"
    ]
    if not failures:
        return []
    # A coalesced board batch fails as ONE wake with one failed row per event
    # (board contract §8): one note per run, its first row, plus what the
    # batch's events became.
    board_runs: dict[str, list[dict]] = {}
    for r in failures:
        if r.get("board") is not None and r.get("run_id") is not None:
            board_runs.setdefault(r["run_id"], []).append(r)
    if board_runs:
        failures = [
            r for r in failures
            if r.get("board") is None or r.get("run_id") is None
            or board_runs[r["run_id"]][0] is r
        ]
    completed_runs = {
        r.get("run_id") for r in records
        if r.get("record_type") == "event_status" and r.get("status") == "completed"
        and r.get("run_id") is not None
    }
    notes: list[str] = []
    omitted = len(failures) - FAILED_WAKE_NOTE_LIMIT
    if omitted > 0:
        notes.append(
            f"{omitted} earlier failed wake{'s' if omitted != 1 else ''} since your last "
            "completed wake are not listed; the event log holds them."
        )
        failures = failures[-FAILED_WAKE_NOTE_LIMIT:]
    for r in failures:
        error = str(r.get("error") or "(no error text was recorded)")
        if len(error) > FAILED_WAKE_ERROR_CHARS:
            error = error[:FAILED_WAKE_ERROR_CHARS] + f"... [truncated; {len(error)} chars recorded]"
        where = (
            f"event {r.get('event_type') or 'unknown'} {r.get('event_id') or 'unknown'} "
            f"(run {r.get('run_id') or 'unknown'})"
        )
        what = (
            f"at {r.get('failed_at') or 'an unrecorded time'} with "
            f"{r.get('error_type') or 'an unrecorded error type'}: {error}."
        )
        if r.get("run_id") is not None and r.get("run_id") in completed_runs:
            # completed first, then a later step of the same run failed: its state WAS kept (spec r2)
            note = (
                f"A wake of yours completed and its state was kept, but a step after completion failed: "
                f"{where} failed {what}"
            )
        else:
            # The event record cannot say whether state was saved: exchange() saves state before
            # some failures (e.g. an invalid continuation) and not before others (spec r3).
            note = (
                f"A wake of yours failed: it was running {where} and failed {what} "
                "This record does not say whether that wake's state update was kept; some failures "
                "happen before the state is saved and some after."
            )
        if r.get("event_id") is not None and r.get("event_id") == event.get("event_id"):
            note += " This event is the same one, run again."
        if r.get("board") is not None and r.get("run_id") in board_runs:
            rows = board_runs[r["run_id"]]
            terminal = sum(1 for x in rows if (x.get("board") or {}).get("terminal"))
            # both counts, always, zero included (board contract §8)
            note += (
                f" That wake carried {len(rows)} board match event{'s' if len(rows) != 1 else ''}: "
                f"{len(rows) - terminal} will be offered again in a later board wake, and "
                f"{terminal} reached the limit of 3 attempts and will not be offered again"
                + ("; board_read still shows those entries." if terminal else ".")
            )
        notes.append(note)
    return notes


UNEXECUTED_CALL_NOTE_LIMIT = 5


def unexecuted_call_notes(records: list[dict], event: dict) -> list[str]:
    """Rule (d): every completed wake that ended with a tool call written as text,
    since the last clean completion, told to the next wake (spec
    docs/superpowers/specs/2026-10-08-unexecuted-tool-call-note-design.md).

    At-least-once and self-clearing at a CLEAN completion only (one with no
    `unexecuted_tool_calls`); rule (c) clears at any completion. Selected by
    row in append order, never collapsed by event id. The cause clause comes
    only from that row's own `final_turn`.
    """
    completed = [
        r for r in records
        if r.get("record_type") == "event_status" and r.get("status") == "completed"
    ]
    leaks: list[dict] = []
    for r in completed:
        if r.get("unexecuted_tool_calls"):
            leaks.append(r)
        else:
            leaks = []
    if not leaks:
        return []
    notes: list[str] = []
    omitted = len(leaks) - UNEXECUTED_CALL_NOTE_LIMIT
    if omitted > 0:
        notes.append(
            f"{omitted} earlier wake{'s' if omitted != 1 else ''} that ended with an unexecuted "
            f"call since your last clean wake {'are' if omitted != 1 else 'is'} not listed; "
            "the event log holds them."
        )
        leaks = leaks[-UNEXECUTED_CALL_NOTE_LIMIT:]
    for r in leaks:
        names = [str(c.get("function")) for c in r["unexecuted_tool_calls"]]
        named = ", ".join(f"`{n}`" for n in names)
        what = f"a call to {named}" if len(names) == 1 else f"calls to {named}"
        note = (
            f"Your wake for event {r.get('event_type') or 'unknown'} {r.get('event_id') or 'unknown'} "
            f"(run {r.get('run_id') or 'unknown'}) ended with {what} written as text. "
            f"{'It was' if len(names) == 1 else 'They were'} not carried out."
        )
        if (r.get("final_turn") or {}).get("all_tools_withdrawn") is True:
            note += " Every tool had been withdrawn for that turn, so nothing could receive it."
        else:
            note += " The record does not say why it was not parsed as a call."
        notes.append(note)
    return notes


def _final_turn_fields(final_turn) -> dict:
    """The completed row's evidence from the natural loop's pre-repair reply.

    Nothing when the wake was not a natural one (no dict): neither field is written.
    """
    if not isinstance(final_turn, dict):
        return {}
    from hamutay.tool_call_text import detect_unexecuted_tool_calls

    fields: dict = {"final_turn": {
        "tools_offered": bool(final_turn.get("tools_offered")),
        "all_tools_withdrawn": bool(final_turn.get("all_tools_withdrawn")),
    }}
    calls = detect_unexecuted_tool_calls(final_turn.get("text"))
    if calls:
        fields["unexecuted_tool_calls"] = calls
    return fields


def build_event_envelope(
    event: dict,
    context_results: list[dict],
    run_id: str,
    operational_notes: list[str] | None = None,
    *,
    policy=None,
    cap_chars: int | None = None,
) -> str:
    """Build the explicit user-message envelope for a wake cycle.

    On a window-aware door the results are rendered through
    `project_context_results` at `cap_chars` (default half the policy's
    result cap): a deep-copied, lean, typed projection. The caller's list is
    never touched — the record keeps the full results (spec r6.3 §2).
    """
    if policy is not None and policy.window_aware:
        from hamutay.window import project_context_results
        cap = (
            cap_chars if cap_chars is not None
            else policy.result_cap_chars // 2
        )
        context_results = project_context_results(context_results, cap)
    if event.get("event_type") == EVENT_TYPE_BOARD_MATCH:
        event_instruction = (
            "This is a wake from the opportunities board: entries matched the board "
            "filter you set, or entries you were shown have changed. board_text says "
            "why each entry is here and shows it as it stands now. Nothing obliges "
            "you to act on any of them. "
        )
    elif event.get("event_type") == EVENT_TYPE_INBOUND:
        if event.get("origin") == "board":
            event_instruction = (
                "This is a notice from the opportunities board, the ayllu's shared "
                "list of work wanted. Its purpose field describes the board and its "
                "tools. "
            )
        elif event.get("origin") == "member":
            s = str(event.get("sender", ""))
            who = ("another resident" if s.startswith("door:")
                   else "a guest of the ayllu" if s.startswith("guest:") else "a human")
            event_instruction = (
                f"This is a message from {who}, carried by the plaza. Its sender and "
                "purpose fields say who wrote it and what they wrote. "
            )
        else:
            event_instruction = (
                "This is an external inbound event. Its origin, sender, and "
                "purpose fields describe where it came from and what was sent. "
            )
    else:
        event_instruction = (
            "This is a self-scheduled reflection event. Use the provided "
            "context to decide whether to revise, preserve, defer, or "
            "declare losses. "
        )
    envelope = {
        "event_type": event.get("event_type", EVENT_TYPE_REFLECTION),
        "event_id": event["event_id"],
        "run_id": run_id,
        "scheduled_by_cycle": event.get("scheduled_by_cycle"),
        "scheduled_by_record_id": event.get("scheduled_by_record_id"),
        "purpose": event.get("purpose", ""),
        "requested_context": event.get("requested_context", []),
        "durable_update_contract": event.get("durable_update_contract"),
        "durable_update_example": event.get("durable_update_example"),
        "terminal_surface": event.get("terminal_surface"),
        "evidence_context": event.get("evidence_context"),
        "context_results": context_results,
        "instruction": (
            event_instruction
            + "If the purpose names required durable wake "
            "updates, those updates must be committed as top-level fields in "
            "the object you produce with think_and_respond. Visible prose is "
            "not enough. Preserve model-owned continuity fields unless the "
            "purpose explicitly says to change them; framework-owned fields "
            "such as cycle and _activity_log are substrate-owned. End the "
            "cycle with the declared terminal surface if terminal_surface is "
            "present; otherwise use think_and_respond. Your wake ends when "
            "you produce your terminal tool call: nothing you describe as "
            "happening after your response will happen. Take any actions "
            "(reading, searching, shell) BEFORE you respond, and hand any "
            "future intention to schedule_event or a continuation_request — "
            "an intention stated only in prose is structurally a no-op."
        ),
    }
    if event.get("event_type") == EVENT_TYPE_INBOUND:
        envelope["origin"] = event.get("origin")
        envelope["sender"] = event.get("sender")
    if event.get("event_type") == EVENT_TYPE_BOARD_MATCH:
        # The dedicated board rendering (board contract §9): the event carries
        # its own context, built and bounded at claim; never the empty path.
        board = dict(event.get("board_context") or {})
        envelope["origin"] = "board"
        envelope["board_text"] = board.pop("text", None) or event.get("purpose", "")
        envelope["board"] = board
    if operational_notes:
        envelope["operational_notes"] = list(operational_notes)
    return json.dumps(envelope, indent=2, default=str)


def _json_safe_state(state: object) -> dict:
    if not isinstance(state, dict):
        return {}
    return json.loads(json.dumps(state, default=str))


def _response_mentions_epistemic_decision(response_text: str) -> bool:
    lowered = response_text.lower()
    return any(word in lowered for word in EPISTEMIC_DECISION_WORDS)


def build_outcome_observation(
    *,
    before_state: dict | None,
    after_state: dict | None,
    response_text: str,
) -> dict:
    """Capture wake outcome deltas without changing event behavior."""
    before = _json_safe_state(before_state)
    after = _json_safe_state(after_state)
    before_keys = set(before) - STATE_DELTA_IGNORED_KEYS
    after_keys = set(after) - STATE_DELTA_IGNORED_KEYS
    added = sorted(after_keys - before_keys)
    removed = sorted(before_keys - after_keys)
    changed = sorted(
        key for key in before_keys & after_keys
        if before.get(key) != after.get(key)
    )
    changed_or_removed = sorted(set(changed) | set(removed))
    changed_load_bearing = sorted(
        set(changed_or_removed) & LOAD_BEARING_FIELDS
    )
    deleted_load_bearing = sorted(set(removed) & LOAD_BEARING_FIELDS)
    response_mentions_decision = _response_mentions_epistemic_decision(
        response_text
    )
    durable_state_changed = bool(added or removed or changed)
    return {
        "state_changed": durable_state_changed,
        "added_top_level_keys": added,
        "removed_top_level_keys": removed,
        "changed_top_level_keys": changed,
        "changed_or_removed_top_level_keys": changed_or_removed,
        "changed_load_bearing_fields": changed_load_bearing,
        "deleted_load_bearing_fields": deleted_load_bearing,
        "deleted_load_bearing_field": bool(deleted_load_bearing),
        "response_mentions_epistemic_decision": response_mentions_decision,
        "response_state_mismatch": (
            response_mentions_decision and not changed_load_bearing
        ),
        "no_durable_state_change": not durable_state_changed,
    }


def build_wake_validation_summary(validation: dict | None) -> dict | None:
    """Summarize a wake validation artifact for event-log observability."""
    if not isinstance(validation, dict):
        return None
    first_pass = validation.get("first_pass")
    first_pass = first_pass if isinstance(first_pass, dict) else {}
    repair = validation.get("repair")
    repair = repair if isinstance(repair, dict) else {}
    summary = {
        "status": validation.get("status"),
        "validation_record_id": validation.get("record_id"),
        "source_cycle": validation.get("source_cycle"),
        "source_record_id": validation.get("source_record_id"),
        "first_pass_status": first_pass.get("status"),
        "repair_attempted": bool(validation.get("repair_attempted")),
        "repaired": validation.get("status") == "repaired",
    }
    if repair:
        summary["repair_status"] = repair.get("status")
        summary["has_repair_raw_output"] = isinstance(
            repair.get("raw_output"),
            dict,
        )
        summary["has_repair_validation"] = isinstance(
            repair.get("validation"),
            dict,
        )
        diagnostics = repair.get("state_merge_diagnostics")
        if isinstance(diagnostics, dict):
            summary["repair_ignored_protected_attempt_count"] = int(
                diagnostics.get("ignored_protected_attempt_count", 0)
            )
            summary["repair_ignored_protected_updates"] = list(
                diagnostics.get("ignored_protected_updates") or []
            )
            summary["repair_ignored_protected_deletions"] = list(
                diagnostics.get("ignored_protected_deletions") or []
            )
    return {
        key: value for key, value in json.loads(
            json.dumps(summary, default=str)
        ).items()
        if value is not None
    }


def _shorten(value: object, *, limit: int = 160) -> str:
    text = str(value)
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def _context_error_count(history: list[dict]) -> int:
    count = 0
    for record in history:
        for item in record.get("context_results", []) or []:
            result = item.get("result") if isinstance(item, dict) else None
            if isinstance(result, dict) and "error" in result:
                count += 1
    return count


TERMINAL_EVENT_STATUSES = {"completed", "failed", "expired", "suppressed"}


def detect_lifecycle_anomalies(event_id: str, history: list[dict]) -> list[dict]:
    """Detect suspicious event-status histories without mutating the log."""
    statuses = [str(record.get("status", "unknown")) for record in history]
    anomalies: list[dict] = []

    def add(kind: str, message: str) -> None:
        anomalies.append({
            "event_id": event_id,
            "kind": kind,
            "message": message,
            "statuses": statuses,
        })

    if not statuses:
        add("empty_history", "event history has no records")
        return anomalies

    if statuses[0] != "pending":
        add(
            "missing_initial_pending",
            "event history does not start with a pending record",
        )
    repeated_pending_is_recovery = all(
        record.get("recovered_by") == "restart_frontier"
        for index, record in enumerate(history)
        if index > 0 and record.get("status") == "pending"
    )
    if statuses.count("pending") > 1 and not repeated_pending_is_recovery:
        add("duplicate_pending", "event history has multiple pending records")

    terminal_indexes = [
        i for i, status in enumerate(statuses)
        if status in TERMINAL_EVENT_STATUSES
    ]
    if len(terminal_indexes) > 1:
        add(
            "multiple_terminal_statuses",
            "event history has more than one terminal status",
        )
    if terminal_indexes and terminal_indexes[0] != len(statuses) - 1:
        add(
            "status_after_terminal",
            "event history has records after its first terminal status",
        )

    for index, status in enumerate(statuses):
        prior = statuses[:index]
        if status == "running" and "pending" not in prior:
            add(
                "running_without_pending",
                "running status appears before any pending record",
            )
        if status in {"completed", "failed"} and "running" not in prior:
            add(
                "terminal_without_running",
                f"{status} status appears before any running record",
            )
        if status == "completed":
            record = history[index]
            missing = [
                field for field in ("wake_cycle", "result_record_id")
                if record.get(field) is None
            ]
            if missing:
                add(
                    "completed_missing_fields",
                    "completed record is missing: " + ", ".join(missing),
                )

    return anomalies


def summarize_event_history(
    event_id: str,
    history: list[dict],
    *,
    snippet_limit: int = 160,
) -> dict:
    """Return a compact summary for one event's append-only history."""
    first = history[0]
    latest = history[-1]
    response_text = latest.get("response_text")
    outcome = latest.get("outcome_observation")
    if not isinstance(outcome, dict):
        outcome = {}
    wake_validation = latest.get("wake_validation")
    if not isinstance(wake_validation, dict):
        wake_validation = {}
    lifecycle_anomalies = detect_lifecycle_anomalies(event_id, history)
    summary = {
        "event_id": event_id,
        "event_type": first.get("event_type", latest.get("event_type")),
        "status": latest.get("status"),
        "record_count": len(history),
        "created_at": first.get("created_at"),
        "started_at": next(
            (r.get("started_at") for r in history if r.get("started_at")),
            None,
        ),
        "completed_at": latest.get("completed_at"),
        "failed_at": latest.get("failed_at"),
        "expired_at": latest.get("expired_at"),
        "suppressed_at": latest.get("suppressed_at"),
        "suppressed_by_policy": latest.get("suppressed_by_policy"),
        "suppression_reason": latest.get("suppression_reason"),
        "suppressed_by_record_id": latest.get("suppressed_by_record_id"),
        "suppressed_by_cycle": latest.get("suppressed_by_cycle"),
        "suppressed_by_classification": latest.get(
            "suppressed_by_classification"
        ),
        "not_before": first.get("not_before"),
        "expires_at": first.get("expires_at"),
        "defer_to_declared_quiet": True if first.get("defer_to_declared_quiet") else None,
        "assembly_question_id": first.get("assembly_question_id"),
        "scheduled_by_cycle": first.get("scheduled_by_cycle"),
        "scheduled_by_record_id": first.get("scheduled_by_record_id"),
        "wake_cycle": latest.get("wake_cycle"),
        "result_record_id": latest.get("result_record_id"),
        "run_id": latest.get("run_id"),
        "label": first.get("label"),
        "purpose": first.get("purpose", ""),
        "requested_context_count": len(first.get("requested_context", []) or []),
        "terminal_surface_tool": (
            first.get("terminal_surface", {}) or {}
        ).get("tool_name"),
        "terminal_surface_label": (
            first.get("terminal_surface", {}) or {}
        ).get("label"),
        "context_error_count": _context_error_count(history),
        "outcome_warning_count": sum(
            1
            for key in (
                "response_state_mismatch",
                "deleted_load_bearing_field",
                "no_durable_state_change",
            )
            if outcome.get(key)
        ),
        "state_changed": outcome.get("state_changed"),
        "response_state_mismatch": outcome.get("response_state_mismatch"),
        "deleted_load_bearing_field": outcome.get("deleted_load_bearing_field"),
        "no_durable_state_change": outcome.get("no_durable_state_change"),
        "changed_load_bearing_fields": outcome.get("changed_load_bearing_fields"),
        "deleted_load_bearing_fields": outcome.get("deleted_load_bearing_fields"),
        "wake_validation_status": wake_validation.get("status"),
        "wake_first_pass_status": wake_validation.get("first_pass_status"),
        "wake_repair_attempted": wake_validation.get("repair_attempted"),
        "wake_repair_status": wake_validation.get("repair_status"),
        "wake_repaired": wake_validation.get("repaired"),
        "wake_repair_ignored_protected_attempt_count": (
            wake_validation.get("repair_ignored_protected_attempt_count")
        ),
        "lifecycle_anomaly_count": len(lifecycle_anomalies),
        "lifecycle_anomalies": lifecycle_anomalies,
        "error_type": latest.get("error_type"),
        "error": latest.get("error"),
        "response_snippet": (
            _shorten(response_text, limit=snippet_limit)
            if response_text is not None else None
        ),
    }
    return {k: v for k, v in summary.items() if v is not None}


def summarize_event_log(
    records: list[dict],
    *,
    limit: int = 10,
    snippet_limit: int = 160,
    stale_after_seconds: int = 3600,
    now: datetime | None = None,
    assembly_view=None,
    door: str | None = None,
) -> dict:
    """Summarize an append-only event log for observability."""
    histories: dict[str, list[dict]] = {}
    for record in records:
        event_id = record.get("event_id")
        if event_id:
            histories.setdefault(str(event_id), []).append(record)

    policy_dispositions = [
        record for record in records
        if record.get("record_type") == "policy_disposition"
    ]
    policy_dispositions.sort(
        key=lambda record: str(record.get("recorded_at", "")),
        reverse=True,
    )
    policy_disposition_counts: dict[str, int] = {}
    for record in policy_dispositions:
        action = str(record.get("policy_action", "unknown"))
        policy_disposition_counts[action] = (
            policy_disposition_counts.get(action, 0) + 1
        )

    evidence_requests = [
        record for record in records
        if record.get("record_type") == "evidence_request"
    ]
    evidence_requests.sort(
        key=lambda record: str(record.get("created_at", "")),
        reverse=True,
    )
    evidence_fulfillments = [
        record for record in records
        if record.get("record_type") == "evidence_fulfillment"
    ]
    evidence_fulfillments.sort(
        key=lambda record: str(record.get("fulfilled_at", "")),
        reverse=True,
    )
    fulfilled_request_ids = {
        str(record.get("request_id"))
        for record in evidence_fulfillments
        if record.get("request_id")
    }
    evidence_request_summaries = []
    for record in evidence_requests:
        request = dict(record)
        request["status"] = (
            "fulfilled"
            if str(record.get("request_id")) in fulfilled_request_ids
            else "open"
        )
        evidence_request_summaries.append(request)
    open_evidence_requests = [
        record for record in evidence_request_summaries
        if record.get("status") == "open"
    ]
    fulfilled_evidence_requests = [
        record for record in evidence_request_summaries
        if record.get("status") == "fulfilled"
    ]

    events = [
        summarize_event_history(
            event_id,
            history,
            snippet_limit=snippet_limit,
        )
        for event_id, history in histories.items()
    ]
    status_counts: dict[str, int] = {}
    for event in events:
        status = str(event.get("status", "unknown"))
        status_counts[status] = status_counts.get(status, 0) + 1

    current_time = now or datetime.now(timezone.utc)
    pending = [event for event in events if event.get("status") == "pending"]
    pending.sort(key=lambda event: str(event.get("created_at", "")))
    if any(e.get("defer_to_declared_quiet") for e in pending):
        decl = quiet_declaration_for_latest_wake(records)
        until = (decl or {}).get("until")
        until_dt = _parse_iso_utc(until) if until else None
        if until_dt is not None and until_dt > current_time:
            for e in pending:
                if not e.get("defer_to_declared_quiet"):
                    continue
                exp = _parse_iso_utc(e.get("expires_at"))
                if exp is not None and until_dt >= exp:
                    e["expires_at"] = e["expires_at"]          # stays; claim path will expire it
                    e["not_before"] = None
                    e["_expire_by_quiet"] = True
                else:
                    nb = _parse_iso_utc(e.get("not_before"))
                    if nb is None or nb < until_dt:
                        e["not_before"] = until
    board_parked = 0
    # Board events the claim would not take now (board contract §7): over the
    # daily board-wake limit they wait for the next UTC day; with the gate
    # absent, or superseded, they are neither runnable nor waiting, so the
    # heartbeat never spins on an event no claim will take.
    if any(e.get("event_type") == EVENT_TYPE_BOARD_MATCH for e in pending):
        latest_pending = [
            r for r in EventStore._latest_by_event_id_from_records(records).values()
            if r.get("status") == "pending"
        ]
        holds = _board_holds(records, latest_pending, current_time)
        for e in pending:
            hold = holds.get(str(e.get("event_id")))
            if hold is None:
                continue
            if hold[0] == "held":
                nb = _parse_iso_utc(e.get("not_before"))
                if nb is None or nb < _parse_iso_utc(hold[1]):
                    e["not_before"] = hold[1]
            else:
                e["_board_parked"] = hold[0]
        board_parked = sum(1 for e in pending if e.get("_board_parked"))
        pending = [e for e in pending if not e.get("_board_parked")]
    pending_expired = [
        event for event in pending
        if is_expired(event, now=current_time) or event.get("_expire_by_quiet")
    ]
    pending_runnable = [
        event for event in pending
        if not is_expired(event, now=current_time)
        and not event.get("_expire_by_quiet")
        and is_due(event, now=current_time)
    ]
    pending_waiting = [
        event for event in pending
        if not is_expired(event, now=current_time)
        and not event.get("_expire_by_quiet")
        and not is_due(event, now=current_time)
    ]
    failed = [event for event in events if event.get("status") == "failed"]
    failed.sort(key=lambda event: str(event.get("failed_at", "")), reverse=True)
    completed = [event for event in events if event.get("status") == "completed"]
    completed.sort(key=lambda event: str(event.get("completed_at", "")), reverse=True)
    suppressed = [
        event for event in events if event.get("status") == "suppressed"
    ]
    suppressed.sort(
        key=lambda event: str(event.get("suppressed_at", "")), reverse=True
    )
    context_errors = [
        event for event in events
        if int(event.get("context_error_count", 0)) > 0
    ]
    context_errors.sort(
        key=lambda event: str(
            event.get("completed_at")
            or event.get("failed_at")
            or event.get("created_at")
            or ""
        ),
        reverse=True,
    )
    outcome_warnings = [
        event for event in events
        if int(event.get("outcome_warning_count", 0)) > 0
    ]
    outcome_warnings.sort(
        key=lambda event: str(
            event.get("completed_at")
            or event.get("failed_at")
            or event.get("created_at")
            or ""
        ),
        reverse=True,
    )
    lifecycle_anomalies = []
    for event in events:
        lifecycle_anomalies.extend(event.get("lifecycle_anomalies", []) or [])
    stale_running = []
    for event in events:
        if event.get("status") != "running":
            continue
        started_at = _parse_iso(event.get("started_at"))
        if started_at is None:
            continue
        age_seconds = (current_time - started_at).total_seconds()
        if age_seconds >= stale_after_seconds:
            stale = dict(event)
            stale["running_age_seconds"] = int(age_seconds)
            stale_running.append(stale)
    stale_running.sort(
        key=lambda event: int(event.get("running_age_seconds", 0)),
        reverse=True,
    )

    quiet_declarations, orphan_quiet_declarations = joined_quiet_declarations(records)
    heartbeat_statuses = [
        record for record in records
        if record.get("record_type") == "heartbeat_status"
    ]
    summary = {
        "latest_quiet_declaration": (
            quiet_declarations[-1] if quiet_declarations else None
        ),
        "orphan_quiet_declaration_count": orphan_quiet_declarations,
        "latest_heartbeat_status": (
            heartbeat_statuses[-1] if heartbeat_statuses else None
        ),
        "record_count": len(records),
        "event_count": len(events),
        "status_counts": dict(sorted(status_counts.items())),
        "policy_disposition_count": len(policy_dispositions),
        "policy_disposition_counts": dict(
            sorted(policy_disposition_counts.items())
        ),
        "policy_dispositions": policy_dispositions[:limit],
        "evidence_request_count": len(evidence_requests),
        "open_evidence_request_count": len(open_evidence_requests),
        "fulfilled_evidence_request_count": len(fulfilled_evidence_requests),
        "evidence_requests": evidence_request_summaries[:limit],
        "evidence_fulfillment_count": len(evidence_fulfillments),
        "evidence_fulfillments": evidence_fulfillments[:limit],
        "pending_runnable_count": len(pending_runnable),
        "pending_board_parked_count": board_parked,
        "pending_waiting_count": len(pending_waiting),
        "pending_expired_count": len(pending_expired),
        "oldest_pending": pending[0] if pending else None,
        "oldest_runnable_pending": (
            pending_runnable[0] if pending_runnable else None
        ),
        "oldest_waiting_pending": (
            pending_waiting[0] if pending_waiting else None
        ),
        "oldest_expired_pending": (
            pending_expired[0] if pending_expired else None
        ),
        "stale_running": stale_running[:limit],
        "failed": failed[:limit],
        "suppressed": suppressed[:limit],
        "completed": completed[:limit],
        "context_errors": context_errors[:limit],
        "outcome_warnings": outcome_warnings[:limit],
        "lifecycle_anomalies": lifecycle_anomalies[:limit],
        "events": sorted(
            events,
            key=lambda event: str(
                event.get("created_at")
                or event.get("started_at")
                or event.get("completed_at")
                or ""
            ),
        ),
    }
    if assembly_view is not None and door is not None:
        mine = f"door:{door}"
        opens = []
        for q in assembly_view.open_questions():
            if door not in q["members"]:
                continue
            latest = None
            for p in assembly_view.positions_for_lineage(q["lineage_id"]):
                if p["member"] == mine and (latest is None or p["seq"] > latest["seq"]):
                    latest = p
            opens.append({
                "question_id": q["question_id"],
                "round": q["round"],
                "closes_at": q["closes_at"],
                "my_position": latest["stance"] if latest else None,
            })
        summary["assembly"] = {"open_questions": opens, "observational": True}
    return summary


def format_event_report(report: dict, *, path: str | Path | None = None) -> str:
    """Render an event-log summary for humans."""
    lines: list[str] = []
    if path is not None:
        lines.append(f"Event log: {path}")
    lines.append(
        f"Records: {report['record_count']} | Events: {report['event_count']}"
    )
    status_counts = report.get("status_counts", {})
    status_text = ", ".join(
        f"{status}={count}" for status, count in status_counts.items()
    ) or "none"
    lines.append(f"Statuses: {status_text}")
    heartbeat = report.get("latest_heartbeat_status")
    if heartbeat:
        lines.append(
            f"Heartbeat: {heartbeat.get('status')} ({heartbeat.get('reason')}) "
            f"since {heartbeat.get('created_at')}"
        )
    declaration = report.get("latest_quiet_declaration")
    if declaration:
        words = str(declaration.get("reason", ""))
        if len(words) > 400:
            words = words[:400] + "…"
        line = (
            f"Quiet declared by cycle {declaration.get('declared_by_cycle')}: "
            f"\"{words}\""
        )
        if declaration.get("until"):
            line += f" until {declaration['until']}"
        lines.append(line)
    if report.get("orphan_quiet_declaration_count"):
        lines.append(
            f"Orphan quiet declarations (wake never completed): "
            f"{report['orphan_quiet_declaration_count']}"
        )
    disposition_counts = report.get("policy_disposition_counts", {})
    if disposition_counts:
        disposition_text = ", ".join(
            f"{action}={count}"
            for action, count in disposition_counts.items()
        )
        lines.append(f"Policy dispositions: {disposition_text}")
    if report.get("evidence_request_count"):
        lines.append(
            "Evidence requests: "
            f"open={report.get('open_evidence_request_count', 0)}, "
            f"fulfilled={report.get('fulfilled_evidence_request_count', 0)}"
        )
    pending_counts = (
        report.get("pending_runnable_count", 0),
        report.get("pending_waiting_count", 0),
        report.get("pending_expired_count", 0),
    )
    if any(pending_counts):
        lines.append(
            "Pending: "
            f"runnable={pending_counts[0]}, "
            f"waiting={pending_counts[1]}, "
            f"expired={pending_counts[2]}"
        )

    oldest_pending = report.get("oldest_runnable_pending")
    if oldest_pending:
        not_before = (
            f" not_before={oldest_pending['not_before']}"
            if oldest_pending.get("not_before")
            else ""
        )
        lines.append("")
        lines.append("Oldest runnable pending:")
        lines.append(
            "  "
            f"{oldest_pending['event_id']} "
            f"cycle={oldest_pending.get('scheduled_by_cycle', '?')} "
            f"context={oldest_pending.get('requested_context_count', 0)} "
            f"purpose={oldest_pending.get('purpose', '')}"
            f"{not_before}"
        )

    waiting_pending = report.get("oldest_waiting_pending")
    if waiting_pending:
        lines.append("")
        lines.append("Oldest waiting pending:")
        lines.append(
            "  "
            f"{waiting_pending['event_id']} "
            f"not_before={waiting_pending.get('not_before', '?')} "
            f"cycle={waiting_pending.get('scheduled_by_cycle', '?')} "
            f"context={waiting_pending.get('requested_context_count', 0)} "
            f"purpose={waiting_pending.get('purpose', '')}"
        )

    expired_pending = report.get("oldest_expired_pending")
    if expired_pending:
        lines.append("")
        lines.append("Oldest expired pending:")
        lines.append(
            "  "
            f"{expired_pending['event_id']} "
            f"expires_at={expired_pending.get('expires_at', '?')} "
            f"cycle={expired_pending.get('scheduled_by_cycle', '?')} "
            f"context={expired_pending.get('requested_context_count', 0)} "
            f"purpose={expired_pending.get('purpose', '')}"
        )

    if report.get("failed"):
        lines.append("")
        lines.append("Failed:")
        for event in report["failed"]:
            lines.append(
                "  "
                f"{event['event_id']} "
                f"{event.get('error_type', 'Error')}: "
                f"{event.get('error', '')}"
            )

    if report.get("suppressed"):
        lines.append("")
        lines.append("Suppressed:")
        for event in report["suppressed"]:
            lines.append(
                "  "
                f"{event['event_id']} "
                f"policy={event.get('suppressed_by_policy', '?')} "
                f"reason={event.get('suppression_reason', '')}"
            )

    if report.get("policy_dispositions"):
        lines.append("")
        lines.append("Policy dispositions:")
        for record in report["policy_dispositions"]:
            extra = ""
            if record.get("continuation_event_id"):
                extra = f" continuation={record.get('continuation_event_id')}"
            elif record.get("missing_evidence"):
                extra = (
                    " missing="
                    + ", ".join(str(item) for item in record["missing_evidence"])
                )
            lines.append(
                "  "
                f"{record.get('source_event_id', '?')} "
                f"action={record.get('policy_action', '?')} "
                f"classification={record.get('classification', '?')}"
                f"{extra}"
            )

    if report.get("evidence_requests"):
        lines.append("")
        lines.append("Evidence requests:")
        for record in report["evidence_requests"]:
            missing = ", ".join(
                str(item) for item in record.get("missing_evidence", []) or []
            )
            lines.append(
                "  "
                f"{record.get('request_id', '?')} "
                f"status={record.get('status', '?')} "
                f"source_event={record.get('source_event_id', '?')} "
                f"missing={missing}"
            )

    if report.get("evidence_fulfillments"):
        lines.append("")
        lines.append("Evidence fulfillments:")
        for record in report["evidence_fulfillments"]:
            lines.append(
                "  "
                f"{record.get('fulfillment_id', '?')} "
                f"request={record.get('request_id', '?')} "
                f"source={record.get('source', '?')}"
            )

    if report.get("stale_running"):
        lines.append("")
        lines.append("Stale running:")
        for event in report["stale_running"]:
            lines.append(
                "  "
                f"{event['event_id']} "
                f"age={event.get('running_age_seconds', '?')}s "
                f"run_id={event.get('run_id', '?')} "
                f"purpose={event.get('purpose', '')}"
            )

    if report.get("context_errors"):
        lines.append("")
        lines.append("Context errors:")
        for event in report["context_errors"]:
            lines.append(
                "  "
                f"{event['event_id']} "
                f"errors={event.get('context_error_count', 0)} "
                f"purpose={event.get('purpose', '')}"
            )

    if report.get("lifecycle_anomalies"):
        lines.append("")
        lines.append("Lifecycle anomalies:")
        for anomaly in report["lifecycle_anomalies"]:
            statuses = ",".join(anomaly.get("statuses", []))
            lines.append(
                "  "
                f"{anomaly.get('event_id', '?')} "
                f"{anomaly.get('kind', 'anomaly')} "
                f"statuses={statuses} "
                f"{anomaly.get('message', '')}"
            )

    if report.get("outcome_warnings"):
        lines.append("")
        lines.append("Outcome warnings:")
        for event in report["outcome_warnings"]:
            flags = []
            if event.get("response_state_mismatch"):
                flags.append("response/state mismatch")
            if event.get("deleted_load_bearing_field"):
                flags.append("load-bearing deletion")
            if event.get("no_durable_state_change"):
                flags.append("no durable state change")
            flag_text = ", ".join(flags) or "warning"
            lines.append(
                "  "
                f"{event['event_id']} "
                f"{flag_text} "
                f"changed={event.get('changed_load_bearing_fields', [])} "
                f"deleted={event.get('deleted_load_bearing_fields', [])}"
            )

    if report.get("completed"):
        lines.append("")
        lines.append("Recently completed:")
        for event in report["completed"]:
            snippet = event.get("response_snippet") or ""
            validation = ""
            if event.get("wake_validation_status") is not None:
                validation = (
                    f" validation={event.get('wake_validation_status')}"
                    f" first_pass={event.get('wake_first_pass_status')}"
                )
                if event.get("wake_repair_attempted"):
                    validation += f" repair={event.get('wake_repair_status')}"
            lines.append(
                "  "
                f"{event['event_id']} "
                f"wake_cycle={event.get('wake_cycle', '?')} "
                f"context_errors={event.get('context_error_count', 0)} "
                f"{validation} "
                f"response={snippet}"
            )

    assembly = report.get("assembly")
    if assembly:
        lines.append("")
        lines.append(f"assembly (observational): {len(assembly['open_questions'])} open")
        for q in assembly["open_questions"]:
            lines.append(
                f"  {q['question_id']} round {q['round']} closes {q['closes_at']} "
                f"my position {q['my_position']}"
            )

    return "\n".join(lines)


def _note_unrecorded_failure(exc: Exception, store_error: OSError) -> None:
    """The run failed and the log could not say so; keep the original failure.

    The store's writes are fsynced and growth-verified, so recording a failure
    can itself fail. If that OSError propagated it would replace the exception
    the caller is actually waiting on -- a caller catching WindowFailure would
    instead get a disk error and never learn the window was exhausted. Attach
    the store failure to the original as a note and let the original out; the
    lost row is visible to boot recovery as a `running` claim that never
    terminalized.
    """
    exc.add_note(
        f"event store write failed while recording this failure: {store_error}"
    )
    print(f"  event store: could not record the failure: {store_error}")


def run_next_event(
    session,
    store: EventStore,
    *,
    now: datetime | None = None,
    auto_continuations: bool = False,
    policy_dispositions: bool = False,
    claim_gate=None,
    extra_notes=None,
) -> dict:
    """Run the oldest pending event once using an OpenTasteSession."""
    if claim_gate is not None:
        status, payload = claim_gate.claim(now)
        if status == "blocked":
            return {"status": "lease_blocked", "reason": payload}
        claim = payload if status == "claimed" else None
    else:
        claim = store.claim_next_pending(now=now)
    if claim is None:
        return {"status": "none", "message": "no runnable pending events"}
    event, running = claim
    if running.get("status") == "expired":
        return running

    run_id = running["run_id"]
    wake_context = WakeContext(
        event_id=event["event_id"],
        run_id=run_id,
        started_at=running["started_at"],
        event=event,
    )
    context_results: list[dict] | None = None
    try:
        requested_context = event.get("requested_context")
        if event.get("event_type") == EVENT_TYPE_BOARD_MATCH:
            # Its context is the board text rendered at claim (board_context),
            # carried into the envelope by its own path; no memory requests.
            context_results = []
        elif (
            event.get("event_type") == EVENT_TYPE_INBOUND
            and requested_context is None
        ):
            context_results = []
        else:
            context_results = resolve_requested_context(
                requested_context if requested_context is not None else [],
                prior_states=session._prior_states,
                bridge=session._bridge,
            )
        policy = getattr(session, "context_policy", None)
        store_records = store.read_records()
        notes = operational_notes_for_event(
            store_records,
            event,
            now=now or datetime.now(timezone.utc),
        )
        if extra_notes is not None:
            # the records this wake already read, so an extra-note producer never
            # takes a second (and, on EventStore, unbounded) lock on the same store
            notes = list(notes) + list(extra_notes(event, store_records))
        # The closure holds the *full* results; every admission pass renders
        # a fresh projection from them at the cap it is trying, so no pass
        # ever projects a projection. The record still keeps the full list.
        full_results = context_results

        def render_envelope(cap: int | None) -> str:
            return build_event_envelope(
                event,
                full_results,
                run_id,
                operational_notes=notes,
                policy=policy,
                cap_chars=cap,
            )

        compact = bool((event.get("detail") or {}).get("compact_context"))
        before_state = _json_safe_state(getattr(session, "_state", None))
        response = session.exchange(
            render_envelope(0 if compact else None),
            force_memory=None,
            terminal_surface=event.get("terminal_surface"),
            event_managed=True,
            wake_context=wake_context,
            render_envelope=render_envelope,
            compact=compact,
        )
        after_state = _json_safe_state(getattr(session, "_state", None))
        outcome_observation = build_outcome_observation(
            before_state=before_state,
            after_state=after_state,
            response_text=response,
        )
        wake_validation = build_wake_validation_summary(
            getattr(session, "_last_state_validation", None)
        )
        result_record_id = session._prior_states[-1][1]
        wake_cycle = session.cycle
        auto_continuation_event = None
        raw_output = getattr(session, "_last_raw_output", None)
        raw_output = raw_output if isinstance(raw_output, dict) else {}
        if auto_continuations:
            continuation_request = raw_output.get("continuation_request")
            if isinstance(continuation_request, dict):
                auto_continuation_event = build_bound_continuation_event(
                    completed_event={
                        "event_id": event["event_id"],
                        "status": "completed",
                        "run_id": run_id,
                        "wake_cycle": wake_cycle,
                        "result_record_id": str(result_record_id),
                    },
                    continuation_request=continuation_request,
                )
        completed = store.append_completed_atomic(
            event=event,
            run_id=run_id,
            wake_cycle=wake_cycle,
            result_record_id=result_record_id,
            response_text=response,
            context_results=context_results,
            outcome_observation=outcome_observation,
            wake_validation=wake_validation,
            auto_continuation_event=auto_continuation_event,
            admission=getattr(session, "_last_admission", None),
            **_final_turn_fields(getattr(session, "_last_natural_final_turn", None)),
            **({"batch_events": event["_board_batch"]} if event.get("_board_batch") else {}),
        )
        if auto_continuation_event is not None:
            completed["auto_continuation_event"] = auto_continuation_event
        if policy_dispositions:
            policy_decision = raw_output.get("policy_decision")
            if isinstance(policy_decision, dict):
                policy_disposition = store.append_policy_disposition(
                    event=event,
                    run_id=run_id,
                    wake_cycle=wake_cycle,
                    result_record_id=result_record_id,
                    policy_decision=policy_decision,
                    policy_result=raw_output.get("policy_result"),
                    auto_continuation_event=auto_continuation_event,
                )
                completed["policy_disposition"] = policy_disposition
        return completed
    except Exception as e:
        from hamutay.window import WindowFailure

        policy = getattr(session, "context_policy", None)
        admission = getattr(session, "_last_admission", None)
        if event.get("_board_batch"):
            # A failed board batch loses no match (board contract §8): every
            # event fails and gets its successor (attempt+1), or at the cap a
            # terminal record -- one buffer, so no failure without its retry.
            from hamutay.board.delivery import failure_records
            try:
                store.append_many(failure_records(
                    event, run_id=run_id, exc=e, now=now or datetime.now(timezone.utc),
                    compact=isinstance(e, WindowFailure) and policy is not None and policy.window_aware,
                    context_results=context_results, admission=admission,
                ))
            except OSError as store_error:
                _note_unrecorded_failure(e, store_error)
        elif (
            isinstance(e, WindowFailure)
            and policy is not None
            and policy.window_aware
            and not store.has_compact_retry(event["event_id"])
        ):
            # One deliberate retry: the same event re-pended with a compact
            # envelope. A second window failure on that run is terminal.
            reason = {
                "CountUnavailable": "count_unavailable",
                "ExhaustedBeforeRequest": "exhausted_before_request",
                "TruncatedReply": "truncated_reply",
            }.get(type(e).__name__, "window_failure")
            try:
                store.append_failed_with_retry(
                    event=event,
                    run_id=run_id,
                    exc=e,
                    reason=reason,
                    context_results=context_results,
                    admission=admission,
                )
            except OSError as store_error:
                _note_unrecorded_failure(e, store_error)
        elif _is_workspace_limit(e):
            # The workspace can't spend: the event goes back to pending and
            # the heartbeat rests (plaza seq 290).
            try:
                store.append_failed_and_repend(
                    event=event,
                    run_id=run_id,
                    exc=e,
                    context_results=context_results,
                    admission=admission,
                )
            except OSError as store_error:
                _note_unrecorded_failure(e, store_error)
        elif is_transient_provider_failure(e):
            # The provider failed, not the wake: defer the event, don't end it.
            try:
                store.append_failed_with_deferral(
                    event=event,
                    run_id=run_id,
                    exc=e,
                    context_results=context_results,
                    admission=admission,
                    now=now,
                )
            except OSError as store_error:
                _note_unrecorded_failure(e, store_error)
        else:
            try:
                store.append_failed(
                    event=event,
                    run_id=run_id,
                    exc=e,
                    context_results=context_results,
                    admission=admission,
                )
            except OSError as store_error:
                _note_unrecorded_failure(e, store_error)
        raise


def run_pending_events(
    session,
    store: EventStore,
    *,
    limit: int = 10,
    stop_on_failure: bool = True,
    now: datetime | None = None,
    auto_continuations: bool = False,
    policy_dispositions: bool = False,
    max_auto_continuations: int | None = None,
    claim_gate=None,
    extra_notes=None,
) -> dict:
    """Run up to limit pending events and return a batch summary."""
    if (
        max_auto_continuations is not None
        and (
            not isinstance(max_auto_continuations, int)
            or isinstance(max_auto_continuations, bool)
            or max_auto_continuations < 0
        )
    ):
        raise ValueError("max_auto_continuations must be a non-negative integer")
    results: list[dict] = []
    auto_continuation_count = 0
    auto_continuation_limit_reached = False
    for _ in range(limit):
        try:
            result = run_next_event(
                session,
                store,
                now=now,
                auto_continuations=auto_continuations,
                policy_dispositions=policy_dispositions,
                claim_gate=claim_gate,
                extra_notes=extra_notes,
            )
        except LeaseGateRequired:
            # A door bound to the GPU lease may only be claimed through the
            # heartbeat's gate. That is a wiring error, not a run that failed:
            # recording it as a `failed` result would let the batch summary --
            # and `run-all`'s exit status -- report success while every event
            # went unclaimed. Let it out.
            raise
        except Exception as e:
            failure = {
                "status": "failed",
                "error_type": type(e).__name__,
                "error": str(e),
            }
            if _is_workspace_limit(e):
                # The heartbeat rests on this (plaza seq 290); every further
                # claim in this batch would fail the same way and spend a
                # request finding out.
                failure["workspace_limit"] = e.as_detail()
                results.append(failure)
                break
            results.append(failure)
            if stop_on_failure:
                break
            continue
        results.append(result)
        if result.get("auto_continuation_event") is not None:
            auto_continuation_count += 1
        if result.get("status") == "none":
            break
        if result.get("status") == "lease_blocked":
            break
        if result.get("status") == "failed" and stop_on_failure:
            break
        if (
            max_auto_continuations is not None
            and auto_continuation_count >= max_auto_continuations
        ):
            auto_continuation_limit_reached = True
            break
    return {
        "status": "completed",
        "limit": limit,
        "ran": len([r for r in results if r.get("status") not in ("none", "lease_blocked")]),
        "auto_continuation_count": auto_continuation_count,
        "max_auto_continuations": max_auto_continuations,
        "auto_continuation_limit_reached": auto_continuation_limit_reached,
        "results": results,
    }


def step_pending_events(
    session,
    store: EventStore,
    *,
    limit: int = 10,
    stop_on_failure: bool = True,
    now: datetime | None = None,
    auto_continuations: bool = False,
    policy_dispositions: bool = False,
    max_auto_continuations: int | None = None,
) -> dict:
    """Run one fixed-time scheduler step and report why the step stopped.

    This is the DES-facing wrapper around run_pending_events: it never advances
    time by itself, and it reports the earliest future not_before boundary when
    work is waiting.
    """
    batch = run_pending_events(
        session,
        store,
        limit=limit,
        stop_on_failure=stop_on_failure,
        now=now,
        auto_continuations=auto_continuations,
        policy_dispositions=policy_dispositions,
        max_auto_continuations=max_auto_continuations,
    )
    summary = summarize_event_log(store.read_records(), now=now)
    results = batch.get("results", [])
    completed_or_failed = [
        result for result in results
        if result.get("status") in {"completed", "failed"}
    ]
    expired = [result for result in results if result.get("status") == "expired"]
    failed = [result for result in results if result.get("status") == "failed"]
    reached_limit = (
        limit > 0
        and len([r for r in results if r.get("status") != "none"]) >= limit
        and (
            summary.get("pending_runnable_count", 0)
            or summary.get("pending_expired_count", 0)
        )
    )
    if batch.get("auto_continuation_limit_reached"):
        stop_reason = "auto_continuation_limit_reached"
    elif failed and stop_on_failure:
        stop_reason = "failed"
    elif reached_limit:
        stop_reason = "limit_reached"
    elif summary.get("pending_expired_count", 0):
        stop_reason = "expired_pending"
    elif summary.get("pending_runnable_count", 0):
        stop_reason = "runnable_pending"
    elif summary.get("pending_waiting_count", 0):
        stop_reason = "waiting"
    else:
        stop_reason = "idle"

    waiting = summary.get("oldest_waiting_pending") or {}
    next_wake_at = waiting.get("not_before")
    return {
        "status": "completed",
        "stop_reason": stop_reason,
        "now": (now or datetime.now(timezone.utc)).isoformat(),
        "limit": limit,
        "wake_run_count": len(completed_or_failed),
        "expired_count": len(expired),
        "terminalized_count": len(completed_or_failed) + len(expired),
        "next_wake_at": next_wake_at,
        "pending_runnable_count": summary.get("pending_runnable_count", 0),
        "pending_waiting_count": summary.get("pending_waiting_count", 0),
        "pending_expired_count": summary.get("pending_expired_count", 0),
        "batch": batch,
        "summary": summary,
    }


def build_parser():
    import argparse

    parser = argparse.ArgumentParser(
        description="Run one pending taste_open scheduled event."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run-next")
    run.add_argument("--log-path", required=True)
    run.add_argument("--event-log-path", default=None)
    run.add_argument("--model", default="claude-haiku-4-5")
    run.add_argument(
        "--provider",
        choices=["anthropic", "openrouter", "openai"],
        default="anthropic",
    )
    run.add_argument("--base-url", default=None)
    run.add_argument("--api-key", default=None)
    run.add_argument("--project-root", default=".")
    run.add_argument(
        "--max-tokens",
        type=int,
        default=64000,
        help="Maximum output tokens for the wake cycle. "
        "Matches the Projector; do not lower.",
    )
    run_all = sub.add_parser("run-all")
    run_all.add_argument("--log-path", required=True)
    run_all.add_argument("--event-log-path", default=None)
    run_all.add_argument("--model", default="claude-haiku-4-5")
    run_all.add_argument(
        "--provider",
        choices=["anthropic", "openrouter", "openai"],
        default="anthropic",
    )
    run_all.add_argument("--base-url", default=None)
    run_all.add_argument("--api-key", default=None)
    run_all.add_argument("--project-root", default=".")
    run_all.add_argument(
        "--max-tokens",
        type=int,
        default=64000,
        help="Maximum output tokens for each wake cycle. "
        "Matches the Projector; do not lower.",
    )
    run_all.add_argument(
        "--limit",
        type=int,
        default=10,
        help="Maximum number of pending events to run.",
    )
    run_all.add_argument(
        "--continue-on-failure",
        action="store_true",
        help="Keep processing later events after a wake failure.",
    )
    report = sub.add_parser("report")
    report.add_argument(
        "--log-path",
        default=None,
        help="Session JSONL path; event sidecar is derived from this path.",
    )
    report.add_argument(
        "--event-log-path",
        default=None,
        help="Event JSONL path. Overrides --log-path sidecar derivation.",
    )
    report.add_argument(
        "--json",
        action="store_true",
        help="Emit the report as JSON rather than human-readable text.",
    )
    report.add_argument(
        "--limit",
        type=int,
        default=10,
        help="Maximum failed/completed/context-error rows to show.",
    )
    send = sub.add_parser("send", help="Append an external inbound event.")
    send.add_argument("--log-path", required=True)
    send.add_argument("--event-log-path", default=None)
    send.add_argument(
        "--message", default=None, help="The event's purpose text."
    )
    send.add_argument(
        "--message-file",
        default=None,
        help="Read the purpose text from a file (safe for quotes/newlines). "
        "Overrides --message.",
    )
    send.add_argument(
        "--attach",
        action="append",
        default=None,
        help="Append a file's contents AFTER the message (repeatable, "
        "in order). The message always comes first.",
    )
    send.add_argument("--sender", default="tony")
    send.add_argument("--label", default=None)
    send.add_argument("--not-before", default=None)
    return parser


def _handle_send(args) -> dict:
    """Append an external inbound event to the store. Needs no API key."""
    message = args.message
    if getattr(args, "message_file", None):
        with open(args.message_file) as f:
            message = f.read()
    if message is None:
        raise SystemExit("send requires --message or --message-file")
    for attachment in getattr(args, "attach", None) or []:
        from pathlib import Path as _Path

        name = _Path(attachment).name
        with open(attachment) as f:
            # Message first, attachments after — always.
            message += f"\n\n--- attached: {name} ---\n\n{f.read()}"
    event_log_path = args.event_log_path or str(
        default_event_log_path(args.log_path)
    )
    store = EventStore(event_log_path)
    record = build_inbound_event(
        purpose=message,
        sender=args.sender,
        label=args.label,
        not_before=args.not_before,
    )
    store.append(record)
    print(json.dumps(record, indent=2, default=str))
    return record


def main() -> None:
    import os

    from hamutay.taste_open import (
        AnthropicTasteBackend,
        OpenAITasteBackend,
        OpenTasteSession,
    )

    args = build_parser().parse_args()

    if args.command == "send":
        _handle_send(args)
        return

    if args.command == "report":
        if args.event_log_path is None and args.log_path is None:
            raise SystemExit("report requires --event-log-path or --log-path")
        event_log_path = (
            args.event_log_path
            or str(default_event_log_path(args.log_path))
        )
        store = EventStore(event_log_path)
        summary = summarize_event_log(store.read_records(), limit=args.limit)
        if args.json:
            print(json.dumps(summary, indent=2, default=str))
        else:
            print(format_event_report(summary, path=event_log_path))
        return

    backend = None
    if args.provider == "anthropic":
        backend = AnthropicTasteBackend(max_tokens=args.max_tokens)
    else:
        if args.provider == "openrouter":
            base_url = args.base_url or "https://openrouter.ai/api/v1"
            api_key = args.api_key or os.environ.get("OPENROUTER_API_KEY", "")
            extra_headers = {
                "X-Title": "hamutay/event-runner",
                "HTTP-Referer": "https://github.com/fsgeek/hamutay",
            }
        else:
            base_url = args.base_url or "https://api.openai.com/v1"
            api_key = args.api_key or os.environ.get("OPENAI_API_KEY", "")
            extra_headers = {}
        if not api_key:
            raise SystemExit(
                f"No API key for {args.provider}: pass --api-key or set env"
            )
        backend = OpenAITasteBackend(
            base_url=base_url,
            api_key=api_key,
            max_tokens=args.max_tokens,
            extra_headers=extra_headers,
            provider_name=args.provider,
        )

    event_log_path = args.event_log_path or str(default_event_log_path(args.log_path))
    session = OpenTasteSession(
        model=args.model,
        backend=backend,
        log_path=args.log_path,
        event_log_path=event_log_path,
        resume=True,
        enable_tools=True,
        project_root=Path(args.project_root),
    )
    store = EventStore(event_log_path)
    try:
        if args.command == "run-all":
            result = run_pending_events(
                session,
                store,
                limit=args.limit,
                stop_on_failure=not args.continue_on_failure,
            )
        else:
            result = run_next_event(session, store)
    except LeaseGateRequired as e:
        # This door participates in the GPU lease; these runners claim without
        # the gate. Exit non-zero and say so, rather than printing a summary
        # that looks like a clean run of nothing.
        print(f"LeaseGateRequired: {e}", file=sys.stderr)
        raise SystemExit(2) from None
    print(json.dumps(result, indent=2, default=str))


if __name__ == "__main__":
    main()
