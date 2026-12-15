"""In-memory job table with state machine, TTL sweeper, and tombstones.

This module provides:
- JobState enum: queued, running, succeeded, failed, expired 
- Stage enum: ingest, normalize, transcribe, detect, cut, render
- Job (pydantic v2): full job record with all required fields
- JobTable: in-memory store, state machine, TTL sweeper with tombstones
  (dispatch queueing lives in the Dispatcher, not here — )

The JobTable is not thread-safe and must be owned by a single asyncio loop.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Literal, Optional

logger = logging.getLogger(__name__)

from pydantic import BaseModel, Field

from .errors import JobError, JobErrorCode
from .jobdirs import JobDirs


class JobState(str, Enum):
    """Job lifecycle states."""

    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    EXPIRED = "expired"


def flat_error(error: object) -> Optional[dict]:
    """Normalise any error shape into ONE flat ``{code, message, detail}``.

    error.error double-wrap: ``JobError.to_dict()`` returns the HTTP envelope
    ``{"error": {...}}``, and the old store both saved that verbatim AND let
    ``get_status_dict()`` wrap it again — clients saw ``error.error.code``.
    Every write path funnels through here, and reads re-check it because the
    supervisor still assigns ``job.error`` directly on the worker-lost paths.

    ``detail`` is always present (nullable) so the shape never varies; an
    unknown-but-mapped code is kept as-is (the taxonomy grows faster than the
    enum — see F16).
    """
    if error is None:
        return None
    if isinstance(error, JobError):
        code = error.code
        if isinstance(code, JobErrorCode):
            code = code.value
        elif isinstance(code, Enum):
            code = code.value
        return {"code": code, "message": error.message, "detail": error.detail}
    if not isinstance(error, dict):
        return {"code": None, "message": str(error), "detail": None}
    payload = error
    # Unwrap any number of {"error": {...}} envelopes (legacy records and the
    # supervisor's direct writes) down to the flat object itself.
    while isinstance(payload.get("error"), dict):
        payload = payload["error"]
    code = payload.get("code")
    if isinstance(code, JobErrorCode):
        code = code.value
    elif isinstance(code, Enum):
        code = code.value
    return {"code": code, "message": payload.get("message"), "detail": payload.get("detail")}


class Stage(str, Enum):
    """Pipeline stages."""

    INGEST = "ingest"
    NORMALIZE = "normalize"
    TRANSCRIBE = "transcribe"
    DETECT = "detect"
    CUT = "cut"
    RENDER = "render"


class Job(BaseModel):
    """A job record.

    All fields are present but optional where appropriate (e.g., started_at,
    finished_at, error are None until relevant).
    """

    id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    state: JobState = JobState.QUEUED
    stage: Optional[Stage] = None
    created_at: float = field(default_factory=time.time)
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    error: Optional[dict[str, Any]] = None  # flat {code, message, detail} — one object, never error.error
    progress: Optional[dict[str, Optional[int]]] = None
    key_label: Optional[str] = None
    input_spec: dict = Field(default_factory=dict)
    model_id: str = ""
    model_options: dict = Field(default_factory=dict)
    job_options: dict = Field(default_factory=dict)
    # Set only on an EXPIRED tombstone: wall time the job finished+TTL, so the
    # sweeper can reap the tombstone after a grace window and keep _jobs from
    # growing without bound (tombstones are otherwise kept only for 410 replies).
    expired_at: Optional[float] = None


@dataclass
class JobTable:
    """In-memory job table with TTL sweeper and tombstones.

    Not thread-safe: must be owned by a single asyncio loop.

    Dispatch bookkeeping lives in the Dispatcher (its own pending deque,
    fed by ``enqueue`` / ``reconcile_on_start``); the table intentionally
    keeps NO second pending queue — an earlier ``_pending_queue`` here was
    never consumed and grew without bound ( F11), and its ``next_pending``
    existed twice (the second def shadowed the first).

    Args:
        work_dirs: JobDirs instance for disk layout.
        clock: Callable returning current time (default: time.time).
            Injected for testing with fake time.
        ttl_seconds: TTL in seconds after which finished jobs expire.
        on_job_cleanup: Optional callback when a job's directory is wiped.
        sweep_interval_seconds: Interval for sweep timer (default 30.0).
    """

    work_dirs: JobDirs
    clock: object = field(default_factory=time.time)  # Callable[[], float]
    ttl_seconds: int = 86400
    # Grace window AFTER a finished job has already expired: an EXPIRED
    # tombstone is kept for this long so the API can still answer 410
    # job.expired, then it is dropped from _jobs entirely (get() -> None, API
    # 404). Without this the tombstone set grows without bound over the life
    # of a long-running server. 0 disables tombstones altogether (immediate
    # removal: expired jobs answer 404 right away).
    tombstone_ttl_seconds: int = 86400
    on_job_cleanup: Callable[[str], None] | None = None
    sweep_interval_seconds: float = 30.0

    # Internal state
    _jobs: dict[str, Job] = field(default_factory=dict)
    _sweep_task: asyncio.Task[None] | None = None
    _sweep_cancelled: bool = False

    # ========================================================================
    # Public API
    # ========================================================================

    def create(
        self,
        *,
        input_spec: dict,
        model_id: str,
        model_options: dict | None = None,
        job_options: dict | None = None,
        key_label: str | None = None,
    ) -> Job:
        """Create a new job (state=queued) and register it in the table.

        Args:
            input_spec: Input specification dict (kind + fields).
            model_id: Model identifier.
            model_options: Model-specific options (default: {}).
            job_options: Job-level options (default: {}).
            key_label: API key label for provenance (optional).

        Returns:
            The newly created Job (state=queued).
        """
        job = Job(
            input_spec=input_spec,
            model_id=model_id,
            model_options=model_options or {},
            job_options=job_options or {},
            key_label=key_label,
        )
        self._jobs[job.id] = job
        return job

    def get(self, job_id: str) -> Job | None:
        """Get a job by ID.

        Returns:
            Job if found (including expired tombstones), None otherwise.

        Note: Expired jobs return their tombstone record with state 'expired'.
        """
        return self._jobs.get(job_id)

    def mark_running(self, job_id: str, stage: Stage) -> None:
        """Mark a job as running.

        Args:
            job_id: The job ID.
            stage: Initial stage for this job.

        Raises:
            IllegalTransitionError: If transition is not allowed.
            KeyError: If job_id not found.
        """
        self._transition(job_id, JobState.RUNNING)
        job = self._jobs[job_id]
        job.state = JobState.RUNNING
        job.stage = stage
        job.started_at = self._get_time()

    def advance_stage(self, job_id: str, stage: Stage) -> None:
        """Advance a running job to a new stage.

        Args:
            job_id: The job ID.
            stage: New stage.

        Raises:
            IllegalTransitionError: If job is not running.
            KeyError: If job_id not found.
        """
        job = self._jobs[job_id]
        if job.state != JobState.RUNNING:
            raise IllegalTransitionError(
                job_id, job.state, JobState.RUNNING, "advance_stage"
            )
        job.stage = stage

    def update_progress(
        self, job_id: str, stage: Stage, processed_ms: int, total_ms: int
    ) -> None:
        """Update progress for a job (last-write-wins snapshot).

        Args:
            job_id: The job ID.
            stage: Current stage.
            processed_ms: Milliseconds processed so far.
            total_ms: Total milliseconds to process.

        Raises:
            KeyError: If job_id not found.
        """
        job = self._jobs[job_id]
        job.progress = {
            "processed_ms": processed_ms,
            "total_ms": total_ms,
        }
        job.stage = stage

    def mark_succeeded(self, job_id: str) -> None:
        """Mark a job as succeeded.

        Args:
            job_id: The job ID.

        Raises:
            IllegalTransitionError: If transition is not allowed.
            KeyError: If job_id not found.
        """
        self._transition(job_id, JobState.SUCCEEDED)
        job = self._jobs[job_id]
        job.state = JobState.SUCCEEDED
        job.finished_at = self._get_time()

    def mark_failed(self, job_id: str, error: JobError | dict) -> None:
        """Mark a job as failed with an error.

        Args:
            job_id: The job ID.
            error: JobError instance or dict with 'code', 'message', 'detail'.

        Raises:
            IllegalTransitionError: If transition is not allowed.
            KeyError: If job_id not found.
        """
        self._transition(job_id, JobState.FAILED)
        job = self._jobs[job_id]
        job.state = JobState.FAILED
        # ONE flat object: JobError instances and dicts (dispatcher/worker
        # shape, or a legacy {"error": {...}} envelope) all funnel through
        # flat_error, so a client never reads error.error.
        job.error = flat_error(error)
        job.finished_at = self._get_time()

    def release(self, job_id: str) -> None:
        """Explicitly delete a job: wipe dir + cleanup callback + remove record.

        A released job is no longer known (get returns None, API 404).

        Args:
            job_id: The job ID.

        Raises:
            KeyError: If job_id not found.
        """
        if job_id not in self._jobs:
            raise KeyError(f"Job {job_id} not found")

        # Wipe job dir
        self.work_dirs.wipe(job_id)

        # Call cleanup callback if provided
        if self.on_job_cleanup is not None:
            self.on_job_cleanup(job_id)

        # Remove from table
        del self._jobs[job_id]

    def get_status_dict(self, job_id: str) -> dict:
        """Get a compact API-facing status snapshot.

        Args:
            job_id: The job ID.

        Returns:
            {job_id, state, stage, progress, error, key_label,
            started_at, finished_at} — ``error`` is ONE flat object
            ``{code, message, detail}`` (or None).

        Raises:
            KeyError: If job_id not found.
        """
        job = self._jobs[job_id]

        # For tombstones (expired), return job.expired error
        if job.state == JobState.EXPIRED:
            error = {
                "code": "job.expired",
                "message": "Job expired",
                "detail": None,
            }
        else:
            # Re-flatten on read: the supervisor's worker-lost paths assign
            # job.error directly (bypassing mark_failed), and pre- records
            # may still hold the nested envelope.
            error = flat_error(job.error)

        return {
            'job_id': job.id,
            'state': job.state.value,
            'stage': job.stage.value if job.stage else None,
            'progress': job.progress,
            'error': error,
            'key_label': job.key_label,
            'started_at': job.started_at,
            'finished_at': job.finished_at,
        }

    def list_jobs(self) -> list[Job]:
        """Return all live jobs (not tombstones), newest-first.

        Returns:
            List of Jobs (excludes expired tombstones).
        """
        jobs = list(self._jobs.values())
        # Exclude tombstones (state == EXPIRED)
        jobs = [j for j in jobs if j.state != JobState.EXPIRED]
        # Sort by created_at descending (newest first)
        jobs.sort(key=lambda j: j.created_at, reverse=True)
        return jobs

    # ========================================================================
    # TTL Sweep with tombstones ( semantics)
    # ========================================================================

    def sweep_expired(self) -> list[str]:
        """Sweep expired jobs: set to tombstone, wipe dir, call cleanup.

        A job expires when finished_at + ttl_seconds <= now().

        Per: expired jobs become tombstones (id + expired_at + minimal meta)
        so the API answers 410 job.expired, not 404. Tombstones are kept in
        _jobs with state='expired' and expired_at field.

        Returns:
            List of swept job IDs.
        """
        now = self._get_time()
        swept = []
        to_sweep = []

        for job_id, job in list(self._jobs.items()):
            if job.state in (JobState.SUCCEEDED, JobState.FAILED):
                if job.finished_at is not None:
                    expires_at = job.finished_at + self.ttl_seconds
                    if now >= expires_at:
                        to_sweep.append(job_id)

        for job_id in to_sweep:
            job = self._jobs[job_id]
            # Wipe directory
            self.work_dirs.wipe(job_id)

            # Call cleanup callback
            if self.on_job_cleanup is not None:
                self.on_job_cleanup(job_id)

            # Replace with tombstone
            tombstone = Job(
                id=job.id,
                state=JobState.EXPIRED,
                created_at=job.created_at,
                finished_at=job.finished_at,
                expired_at=now,
            )
            self._jobs[job_id] = tombstone
            swept.append(job_id)

        # Reap tombstones that have outlived their grace window LAST so a
        # tombstone created in THIS pass is eligible for immediate removal
        # when tombstone_ttl_seconds == 0 (expired jobs then answer 404 right
        # away, not after a further sweep). Reaping only trims memory — the
        # directories were already purged above — so an expired job answers
        # 404 (get() -> None) instead of 410 once its tombstone is gone.
        for job_id, job in list(self._jobs.items()):
            if job.state == JobState.EXPIRED and job.expired_at is not None:
                if now >= job.expired_at + self.tombstone_ttl_seconds:
                    del self._jobs[job_id]
                    if self.on_job_cleanup is not None:
                        try:
                            self.on_job_cleanup(job_id)
                        except Exception:  # pragma: no cover - defensive
                            logger.debug("cleanup callback failed for expired tombstone %s", job_id, exc_info=True)

        return swept

    def start_sweeper(self, loop: asyncio.AbstractEventLoop) -> asyncio.Task[None]:
        """Start background sweep task.

        Args:
            loop: The asyncio event loop.

        Returns:
            The started asyncio Task (can be cancelled).
        """
        self._sweep_cancelled = False
        task = loop.create_task(self._sweep_loop())
        self._sweep_task = task
        return task

    def stop_sweeper(self) -> None:
        """Cancel the sweep task if running."""
        if self._sweep_task and not self._sweep_task.done():
            self._sweep_task.cancel()
            self._sweep_task = None
        self._sweep_cancelled = True

    async def _sweep_loop(self) -> None:
        """Background sweep loop (run in asyncio)."""
        while not self._sweep_cancelled:
            try:
                await asyncio.sleep(self.sweep_interval_seconds)
                if self._sweep_cancelled:
                    break
                self.sweep_expired()
            except asyncio.CancelledError:
                break

    # ========================================================================
    # Helper methods
    # ========================================================================

    def _get_time(self) -> float:
        """Get current time from clock (handles dataclass field call)."""
        if callable(self.clock):
            return self.clock()
        return float(self.clock)

    # ========================================================================
    # State machine enforcement
    # ========================================================================

    def _transition(self, job_id: str, target_state: JobState) -> None:
        """Validate and perform a state transition.

        Args:
            job_id: The job ID.
            target_state: The target state.

        Raises:
            IllegalTransitionError: If transition is not allowed.
            KeyError: If job_id not found.
        """
        job = self._jobs[job_id]
        current = job.state

        # Allowed state transitions
        allowed = {
            JobState.QUEUED: {JobState.RUNNING, JobState.FAILED, JobState.EXPIRED},
            JobState.RUNNING: {JobState.SUCCEEDED, JobState.FAILED, JobState.EXPIRED},
            # Terminal states are final
            JobState.SUCCEEDED: set(),
            JobState.FAILED: set(),
            JobState.EXPIRED: set(),
        }

        if target_state not in allowed[current]:
            raise IllegalTransitionError(job_id, current, target_state, "transition")

    def is_terminal(self, job_id: str) -> bool:
        """Check if a job is in a terminal state.

        Args:
            job_id: The job ID.

        Returns:
            True if state is SUCCEEDED, FAILED, or EXPIRED.

        Raises:
            KeyError: If job_id not found.
        """
        job = self._jobs[job_id]
        return job.state in (JobState.SUCCEEDED, JobState.FAILED, JobState.EXPIRED)


class IllegalTransitionError(Exception):
    """Raised when an illegal state transition is attempted.

    Args:
        job_id: The job ID.
        from_state: The current state.
        to_state: The attempted target state.
        operation: The operation attempting the transition.
    """

    def __init__(
        self, job_id: str, from_state: JobState, to_state: JobState, operation: str
    ):
        self.job_id = job_id
        self.from_state = from_state
        self.to_state = to_state
        self.operation = operation
        super().__init__(
            f"Job {job_id}: illegal transition from {from_state.value} "
            f"to {to_state.value} via {operation}"
        )
