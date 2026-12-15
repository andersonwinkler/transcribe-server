"""Worker supervisor core.

This module provides:
- Supervisor: spawn-context worker pool with injectable worker targets
- Command/event queues per worker
- Poll-based event retrieval (no asyncio yet)
- Watchdog stall detection (progress_stall_seconds without event)
- Crash handling: kill worker, fail job, respawn
- Respawn thrash limit to prevent infinite loops

The Supervisor owns the lifecycle of worker processes. Each worker is a
multiprocessing process that runs a user-injectable target function. Workers
are disposable by design - crash or watchdog kill triggers immediate respawn.
"""

from __future__ import annotations

import logging
import multiprocessing as mp
import os
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Optional

from .config import Config

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

#: A worker that stayed alive at least this long was healthy: the death that
#: ended it (e.g. the scheduled extended-idle exit) is NOT respawn thrash, so
#: the consecutive-respawn counter resets before counting the next respawn.
HEALTHY_WORKER_SECONDS = 60.0


@dataclass
class WorkerCtx:
    """Context passed to worker processes."""
    slot: int
    cmd_queue: mp.Queue
    evt_queue: mp.Queue
    progress_stall: float
    # extended-idle: worker returns after this many seconds without a
    # command (workerloop.py consumes it; supervisor respawn covers re-arrival).
    worker_idle_exit_seconds: int = 3600
    # Idle model unload inside a LIVE worker (runtime.model_keep_alive_seconds;
    # 0 = disabled -> model stays resident until the worker exits). Consumed
    # by workerloop.worker_loop -> _ModelRuntime. Plain int: the ctx must stay
    # picklable for the spawn start method.
    model_keep_alive_seconds: int = 0
    # Compute placement from config.runtime.backend / config.runtime.device
    # (workerloop._ModelRuntime). Strings/ints/None stay spawn-picklable.
    model_backend: str = 'auto'
    model_device: Optional[int] = None


class WorkerState(Enum):
    """Worker state machine."""
    EMPTY = "empty"  # No job assigned
    RUNNING = "running"  # Processing a job
    DEAD = "dead"  # Worker process terminated


@dataclass
class JobInfo:
    """Tracking info for a job assigned to a worker."""
    job_id: str
    slot: int
    submitted_at: float = field(default_factory=time.time)
    last_event_at: float = field(default_factory=time.time)
    worker_pid: int | None = None
    # FLAT error object {code, message, detail} ( F16): the supervisor has no
    # JobTable here, but this tracking field must never hold a wrapped
    # {"error": {...}} envelope either — reads of .error would recreate
    # error.error. mark_failed()/flat_error() are the store-side equivalents.
    error: Optional[dict[str, Any]] = None  # Failure error


@dataclass
class WorkerSlot:
    """State for one worker slot."""
    pid: int | None = None  # Worker PID, None if no worker
    proc: Any | None = None  # multiprocessing.Process handle (liveness + reaping)
    state: WorkerState = WorkerState.EMPTY
    cmd_queue: mp.Queue | None = None  # Commands TO worker
    evt_queue: mp.Queue | None = None  # Events FROM worker
    job: JobInfo | None = None  # Currently assigned job, if any
    respawn_count: int = 0  # Consecutive respawn count for thrash detection
    spawned_at: float = 0.0  # time.time() the current process was spawned


class Supervisor:
    """Worker pool supervisor with spawn-context multiprocessing.

    Args:
        config: Service configuration (runtime settings).
        worker_target: Picklable callable(worker_ctx) that runs in each worker.
            The ctx dict contains: cmd_queue (recv), evt_queue (send), slot, etc.
        respawn_limit: Max consecutive respawns for a slot before it stays dead.

    Note:
        Uses ``multiprocessing.get_context("spawn")`` for cross-platform
        consistency (no fork). Workers are completely disposable - any crash
        or watchdog kill triggers immediate respawn.
    """

    def __init__(
        self,
        config: Config,
        *,
        worker_target: Callable[[dict[str, Any]], None],
        respawn_limit: int = 5,
    ) -> None:
        self.config = config
        self._worker_target = worker_target
        self._respawn_limit = respawn_limit
        self._pool_size = config.runtime.pool_size
        self._progress_stall = config.runtime.progress_stall_seconds
        self._worker_idle_exit = getattr(config.runtime, "worker_idle_exit_seconds", 3600)
        # config -> WorkerCtx wiring for the idle model-unload seam
        # (workerloop._ModelRuntime.maybe_unload_idle); 0 = disabled.
        self._model_keep_alive = int(getattr(config.runtime, "model_keep_alive_seconds", 0) or 0)
        # config -> WorkerCtx wiring for binding placement (vulkan/cuda/…).
        self._model_backend = str(getattr(config.runtime, 'backend', None) or 'auto')
        self._model_device = getattr(config.runtime, 'device', None)
        if self._model_device is not None:
            self._model_device = int(self._model_device)

        # Multiprocessing context (spawn for parity)
        self._ctx = mp.get_context("spawn")

        # Per-slot state
        self._slots: list[WorkerSlot] = [
            WorkerSlot() for _ in range(self._pool_size)
        ]

        # Job tracking
        self._jobs: dict[str, JobInfo] = {}  # job_id -> JobInfo
        self._last_progress: dict[str, dict[str, Any]] = {}  # job_id -> {stage, processed_ms, total_ms}

        # Shutdown state
        self._shutdown_called = False
        self._shutdown_timeout: float | None = None
        # Events synthesized by the watchdog (delivered on next poll())
        self._pending_events: list[dict[str, Any]] = []

        logger.info(
            "Supervisor initialized: pool_size=%d, respawn_limit=%d, stall=%ds",
            self._pool_size, self._respawn_limit, self._progress_stall
        )

    @property
    def workers(self) -> dict[int, int | None]:
        """Map slot index -> PID (or None if no LIVE worker)."""
        out: dict[int, int | None] = {}
        for i, slot in enumerate(self._slots):
            if slot.proc is not None and slot.proc.is_alive():
                out[i] = slot.pid
            else:
                out[i] = None
        return out

    def start(self) -> None:
        """Spawn the worker pool."""
        for slot in self._slots:
            self._spawn_worker(slot)

    def _spawn_worker(self, slot: WorkerSlot) -> None:
        """Spawn a single worker process."""
        cmd_q = self._ctx.Queue()
        evt_q = self._ctx.Queue()

        slot.cmd_queue = cmd_q
        slot.evt_queue = evt_q
        slot.state = WorkerState.EMPTY
        slot.job = None

        # Get slot index properly
        slot_idx = self._slots.index(slot)

        # Create worker context
        ctx = WorkerCtx(
            slot=slot_idx,
            cmd_queue=cmd_q,
            evt_queue=evt_q,
            progress_stall=self._progress_stall,
            worker_idle_exit_seconds=self._worker_idle_exit,
            model_keep_alive_seconds=self._model_keep_alive,
            model_backend=self._model_backend,
            model_device=self._model_device,
        )

        # Start worker process
        p = self._ctx.Process(target=self._worker_target, args=(ctx,))
        p.start()
        slot.proc = p
        slot.pid = p.pid
        slot.spawned_at = time.time()
        logger.info("Spawned worker slot=%d pid=%d", slot_idx, p.pid)

    def has_capacity(self) -> bool:
        """True when ``submit()`` would be expected to be accepted right now.

        Lets the DISPATCHER distinguish "the pool is busy" (a job must
        simply wait in the pending queue — not a failure) from "the pool is
        broken" (no live slot and every dead slot has exhausted its respawn
        budget — a genuine submit failure). Semantics mirror ``submit``'s
        own slot-selection ladder: a non-running slot with a live process
        is accepted; a dead slot is accepted while a respawn could still
        succeed (``_respawn_slot`` increments THEN rejects past the limit,
        so ``respawn_count < limit`` means a respawn is still allowed).
        """
        for slot in self._slots:
            if slot.state == WorkerState.RUNNING and slot.job is not None:
                continue
            if slot.proc is not None and slot.proc.is_alive():
                return True
            if slot.respawn_count < self._respawn_limit:
                return True
        return False

    def abort_job(self, job_id: str) -> bool:
        """Kill the worker running ``job_id`` without synthesizing worker_lost.

        The dispatcher marks the job decided and the API releases the
        record; a late death event must not requeue or succeed the job.
        Returns True if a slot was killed.
        """
        info = self._jobs.pop(job_id, None)
        slot = None
        if info is not None and 0 <= info.slot < len(self._slots):
            slot = self._slots[info.slot]
        else:
            for candidate in self._slots:
                if candidate.job is not None and candidate.job.job_id == job_id:
                    slot = candidate
                    break
        if slot is None:
            return False
        if slot.job is not None and slot.job.job_id == job_id:
            slot.job = None
        self._last_progress.pop(job_id, None)
        self._kill_slot(slot)
        # User cancel is not respawn thrash: reset the counter. Zeroing
        # spawned_at is not enough — it is falsy, so the healthy-worker
        # reset never runs and the next _respawn_slot still increments.
        slot.respawn_count = 0
        self._respawn_slot(slot)
        logger.info('abort_job: killed worker for job %s', job_id)
        return True

    def _kill_slot(self, slot: WorkerSlot) -> None:
        """Terminate a worker (graceful, then SIGKILL) and release its queues.

        Leaves slot.job untouched — the CALLER owns failed-job reporting and
        must capture the job before calling this (we clear no job state here).
        """
        p = slot.proc
        if p is not None:
            try:
                p.terminate()
                p.join(timeout=2.0)
                if p.is_alive():
                    p.kill()
                    p.join(timeout=2.0)
            except Exception:
                logger.warning("Failed to kill worker pid=%s", slot.pid, exc_info=True)
            slot.proc = None

        # Close and drop queues
        if slot.cmd_queue is not None:
            try:
                slot.cmd_queue.close()
                slot.cmd_queue.join_thread()
            except Exception:
                pass
            slot.cmd_queue = None
        if slot.evt_queue is not None:
            # Drain any emitted-but-unread worker events before closing —
            # the watchdog (tick) path must not silently drop them.
            while True:
                try:
                    ev = slot.evt_queue.get_nowait()
                except Exception:
                    break
                if isinstance(ev, dict):
                    self._pending_events.append(ev)
            try:
                slot.evt_queue.close()
                slot.evt_queue.join_thread()
            except Exception:
                pass
            slot.evt_queue = None

        slot.pid = None
        slot.state = WorkerState.DEAD

    def _respawn_slot(self, slot: WorkerSlot) -> bool:
        """Respawn a dead slot. Returns False if thrash limit reached."""
        # A worker that lived a healthy while before dying (the scheduled
        # extended-idle exit is the normal case) breaks the "consecutive"
        # streak: reset the counter BEFORE counting this respawn. Without
        # this, idle-exit respawns accumulate for the life of the process
        # and the slot is permanently killed off after respawn_limit idle
        # cycles (every later submit raising "No worker available").
        if slot.spawned_at and time.time() - slot.spawned_at >= HEALTHY_WORKER_SECONDS:
            slot.respawn_count = 0
        slot.respawn_count += 1

        if slot.respawn_count > self._respawn_limit:
            logger.error(
                "Slot %d exceeded respawn_limit=%d (thrash detected), leaving dead",
                self._slots.index(slot), self._respawn_limit
            )
            return False

        # Reap any straggler process handle before respawning.
        # (No filesystem 'cleanup' here: multiprocessing semaphore lifecycle is
        # owned by the resource tracker — deleting /dev/shm or /tmp entries from
        # product code is forbidden and was never needed.)
        if slot.proc is not None:
            try:
                if slot.proc.is_alive():
                    slot.proc.kill()
                slot.proc.join(timeout=2.0)
            except Exception:
                logger.debug("Failed to reap stale process for slot", exc_info=True)
            slot.proc = None
        slot.pid = None

        # Create fresh queues for the new process
        try:
            cmd_q = self._ctx.Queue()
            evt_q = self._ctx.Queue()
        except Exception as e:
            logger.error("Failed to create Queue for respawn slot=%d: %s", self._slots.index(slot), e)
            slot.pid = None
            return False

        # Reset slot state completely
        slot.cmd_queue = cmd_q
        slot.evt_queue = evt_q
        slot.state = WorkerState.EMPTY
        if slot.job is not None:
            # Contract: an in-flight job that was never reported failed (e.g.
            # death detected lazily at submit()) MUST synthesize the flat
            # internal.worker_lost event before the job reference is dropped.
            job = slot.job
            err = {
                "code": "internal.worker_lost",
                "message": "Worker process terminated unexpectedly",
                "detail": None,
            }
            job.error = err
            self._pending_events.append(
                {"job_id": job.job_id, "status": "failed", "error": err}
            )
            slot.job = None

        slot_idx = self._slots.index(slot)

        # Create worker context with fresh queues
        ctx = WorkerCtx(
            slot=slot_idx,
            cmd_queue=cmd_q,
            evt_queue=evt_q,
            progress_stall=self._progress_stall,
            worker_idle_exit_seconds=self._worker_idle_exit,
            model_keep_alive_seconds=self._model_keep_alive,
            model_backend=self._model_backend,
            model_device=self._model_device,
        )

        try:
            p = self._ctx.Process(target=self._worker_target, args=(ctx,))
            p.start()
            slot.proc = p
            slot.pid = p.pid
            slot.spawned_at = time.time()
            logger.info("Respawned worker slot=%d pid=%d", slot_idx, p.pid if p.pid else "unknown")
            return True
        except Exception as e:
            logger.error("Failed to spawn worker: %s", e)
            slot.proc = None
            slot.pid = None
            return False

    def submit(self, job: dict[str, Any], worker_idx: int | None = None) -> None:
        """Submit a job to a worker.

        Args:
            job: Job data dict to send to worker.
            worker_idx: Specific slot index (None = round-robin idle selection).
        """
        if self._shutdown_called:
            raise RuntimeError("Supervisor is shutting down")

        if worker_idx is None:
            # Round-robin selection of LIVE idle slots
            chosen: int | None = None
            for i, s in enumerate(self._slots):
                if s.state == WorkerState.EMPTY and s.proc is not None and s.proc.is_alive():
                    chosen = i
                    break
            if chosen is None:
                # No idle live slot: reuse a live non-running slot if any
                for i, s in enumerate(self._slots):
                    if s.state != WorkerState.RUNNING and s.proc is not None and s.proc.is_alive():
                        chosen = i
                        break
            if chosen is None:
                # All dead: revive the first slot whose respawn limit allows it
                for i, s in enumerate(self._slots):
                    if (s.proc is None or not s.proc.is_alive()) and self._respawn_slot(s):
                        chosen = i
                        break
            if chosen is None:
                raise RuntimeError("No worker available")
            worker_idx = chosen

        slot = self._slots[worker_idx]

        if slot.proc is None or not slot.proc.is_alive():
            # Worker is dead, try to respawn
            if not self._respawn_slot(slot):
                raise RuntimeError(f"Slot {worker_idx} is dead and respawn limit exceeded")
        elif slot.state == WorkerState.RUNNING and slot.job is not None:
            # Overwriting a live in-flight job would silently orphan it
            # (no worker_lost would ever fire). Callers must target idle
            # slots; the dispatcher owns queuing.
            raise RuntimeError(
                f"Slot {worker_idx} is busy with job {slot.job.job_id}"
            )

        job_id = job.get("job_id", str(uuid.uuid4().hex))
        slot.job = JobInfo(job_id=job_id, slot=worker_idx, worker_pid=slot.pid)
        slot.state = WorkerState.RUNNING
        self._jobs[job_id] = slot.job

        try:
            slot.cmd_queue.put({"type": "run_job", "job": job})
        except Exception:
            logger.error("Failed to submit job to worker slot=%d", worker_idx, exc_info=True)
            # Worker may be dead, mark slot for respawn. Leave slot.job SET:
            # _respawn_slot synthesizes the required worker_lost event
            # instead of the job being silently dropped.
            slot.state = WorkerState.DEAD
            if not self._respawn_slot(slot):
                raise RuntimeError(f"Slot {worker_idx} respawn failed")

    def poll(self, timeout: float | None = None) -> list[dict[str, Any]]:
        """Drain event queues and return events.

        Args:
            timeout: Max seconds to wait for events (None = non-blocking).

        Returns:
            List of event dicts from all workers.
        """
        events: list[dict[str, Any]] = []
        if self._pending_events:
            events.extend(self._pending_events)
            self._pending_events = []

        for slot in self._slots:
            evt_q = slot.evt_queue
            if evt_q is None:
                continue

            # Liveness: Process.is_alive() also REAPS zombies; a raw
            # os.kill(pid, 0) succeeds on zombies and must not be used here.
            worker_died = slot.proc is not None and not slot.proc.is_alive()

            try:
                # Blocking drain: `timeout` bounds the wait for the FIRST
                # event on this queue; once one event arrives, the rest are
                # drained non-blocking. Total worst case: timeout per slot.
                if timeout is not None:
                    try:
                        evt = evt_q.get(timeout=timeout)
                    except Exception:
                        evt = None
                    if evt is not None:
                        events.append(evt)
                        while True:
                            try:
                                evt = evt_q.get_nowait()
                            except Exception:
                                break
                            events.append(evt)
                else:
                    # Non-blocking - drain all
                    while True:
                        try:
                            evt = evt_q.get_nowait()
                            events.append(evt)
                        except Exception:
                            break  # No more events
            except Exception:
                logger.debug("Queue read error for slot=%d", self._slots.index(slot), exc_info=True)
            
            # If worker died, run the death transition (events already drained
            # above), then respawn the slot.
            if worker_died:
                slot_idx = self._slots.index(slot)
                logger.info("poll(): worker died at slot=%d, failing job + respawning", slot_idx)
                slot.proc = None
                slot.pid = None
                slot.state = WorkerState.DEAD
                job = slot.job
                slot.job = None
                if job is not None:
                    err = {
                        "code": "internal.worker_lost",
                        "message": "Worker process terminated unexpectedly",
                        "detail": None,
                    }
                    job.error = err
                    events.append({"job_id": job.job_id, "status": "failed", "error": err})
                for q in (slot.cmd_queue, slot.evt_queue):
                    if q is not None:
                        try:
                            q.close()
                            q.join_thread()
                        except Exception:
                            pass
                slot.cmd_queue = None
                slot.evt_queue = None
                self._respawn_slot(slot)

        # Process events for bookkeeping
        for evt in events:
            job_id = evt.get("job_id")
            # Heartbeat events (workerloop liveness pings) carry no stage or
            # status: they exist ONLY to reset the stall watchdog so a long
            # transcription (which emits no stage events) is not killed as
            # stalled. They must not touch _last_progress or the dispatcher.
            if job_id and evt.get("type") == "heartbeat":
                if job_id in self._jobs:
                    self._jobs[job_id].last_event_at = time.time()
                continue
            if job_id and evt.get("stage"):
                self._last_progress[job_id] = evt.copy()
                if job_id in self._jobs:
                    self._jobs[job_id].last_event_at = time.time()
            # A TERMINAL event from a still-live worker means that job is over:
            # the slot must go idle. Only worker DEATH used to clear a slot, so
            # after the first successful job the slot stayed RUNNING forever and
            # every later submit raised "No worker available" — a second job
            # could never run within the process' lifetime. (Found by the WP8
            # definition-of-done dry run: job 1 succeeded, job 2 failed with
            # internal.submit_exhausted.)
            if job_id and evt.get("status") in ("succeeded", "failed"):
                self._release_slot(job_id, evt.get("status") == "succeeded")

        return events

    def _release_slot(self, job_id: str, healthy: bool = False) -> None:
        """Free the slot whose worker reported a terminal event for ``job_id``.

        The worker process itself stays alive and reusable (its model stays
        resident); only the slot bookkeeping is cleared. A ``succeeded``
        (healthy) terminal event also clears the respawn-thrash counter: the
        worker demonstrably completed real work since its last respawn.
        Idempotent, and a no-op when the job is unknown or its slot already
        moved on — the worker-death paths clear ``slot.job`` themselves before
        respawning, so a synthesized ``worker_lost`` event can never
        double-free a live slot.
        """
        info = self._jobs.pop(job_id, None)
        # Terminal jobs are fully done with supervisor-side bookkeeping:
        # drop the progress snapshot too, or _last_progress grows unboundedly
        # for the lifetime of the process (it was only ever popped on abort).
        self._last_progress.pop(job_id, None)
        if info is None or not (0 <= info.slot < len(self._slots)):
            return
        slot = self._slots[info.slot]
        if slot.job is not None and slot.job.job_id == job_id:
            logger.info(
                "poll(): slot=%d finished job %s, slot released", info.slot, job_id
            )
            slot.job = None
            slot.state = WorkerState.EMPTY
            if healthy:
                slot.respawn_count = 0

    def tick(self, now: float | None = None) -> list[tuple[int, str]]:
        """Watchdog pass: check for stalled workers.

        Args:
            now: Current time (None = time.time()).

        Returns:
            List of (slot_idx, reason) for workers that were killed.
        """
        if now is None:
            now = time.time()

        stalled: list[tuple[int, str]] = []

        for slot in self._slots:
            if slot.pid is None or slot.job is None:
                continue

            # Liveness FIRST: a worker that crashed earlier must be reported
            # honestly as a lost worker, not mislabeled as a stall.
            if slot.proc is not None and not slot.proc.is_alive():
                logger.warning(
                    "Worker slot=%d pid=%d dead (detected by watchdog)",
                    self._slots.index(slot), slot.pid
                )
                stalled.append((self._slots.index(slot), "dead"))
                job = slot.job
                slot.job = None
                self._kill_slot(slot)
                if job is not None:
                    dead_err: dict[str, str | None] = {
                        "code": "internal.worker_lost",
                        "message": "Worker process terminated unexpectedly",
                        "detail": None,
                    }
                    job.error = dead_err
                    self._pending_events.append(
                        {"job_id": job.job_id, "status": "failed", "error": dead_err}
                    )
                self._respawn_slot(slot)
                continue

            # Check for stall
            elapsed = now - slot.job.last_event_at
            if elapsed > self._progress_stall:
                logger.warning(
                    "Worker slot=%d pid=%d stalled (no event for %.1fs)",
                    self._slots.index(slot), slot.pid, elapsed
                )
                stalled.append((self._slots.index(slot), "stall"))

                # Capture the in-flight job BEFORE killing (_kill_slot clears
                # the slot's process/queue state and the caller owns reporting).
                job = slot.job
                slot.job = None
                self._kill_slot(slot)

                if job is not None:
                    err: dict[str, str | None] = {
                        "code": "internal.worker_lost",
                        "message": "Worker stalled and was killed",
                        "detail": f"No progress for {elapsed:.1f}s",
                    }
                    job.error = err
                    self._pending_events.append(
                        {"job_id": job.job_id, "status": "failed", "error": err}
                    )

                #Respawn
                if not self._respawn_slot(slot):
                    # Slot stays dead, no respawn
                    pass

        return stalled

    def shutdown(self, drain: bool = True, timeout: float | None = None) -> None:
        """Shutdown the supervisor.

        Args:
            drain: If True, wait for workers to finish current jobs.
            timeout: Max seconds to wait for shutdown (None = wait forever).
        """
        self._shutdown_called = True
        self._shutdown_timeout = timeout

        # Send stop marker to all LIVE workers
        for slot in self._slots:
            cmd_q = slot.cmd_queue
            if slot.proc is not None and slot.proc.is_alive() and cmd_q is not None:
                try:
                    cmd_q.put({"type": "shutdown"})
                except Exception:
                    pass

        if drain:
            # Wait for workers to exit gracefully
            wait_until = time.time() + (timeout if timeout is not None else 60)
            while time.time() < wait_until:
                if all(slot.proc is None or not slot.proc.is_alive() for slot in self._slots):
                    break
                time.sleep(0.1)

        # Terminate any remaining workers (graceful ladder, reaping)
        for slot in self._slots:
            p = slot.proc
            if p is not None:
                try:
                    if p.is_alive():
                        p.terminate()
                        p.join(timeout=2.0)
                    if p.is_alive():
                        p.kill()
                        p.join(timeout=2.0)
                except Exception:
                    pass
            slot.proc = None
            slot.pid = None

        # Close all queues (mirror _kill_slot: close + join_thread)
        for slot in self._slots:
            for q in (slot.cmd_queue, slot.evt_queue):
                if q is not None:
                    try:
                        q.close()
                        q.join_thread()
                    except Exception:
                        pass
            slot.cmd_queue = None
            slot.evt_queue = None


# ============================================================================ #
# Fake worker targets for testing
# ============================================================================ #


def echo_worker(ctx: WorkerCtx | dict[str, Any]) -> None:
    """Worker that echoes events and stays alive for further jobs.

    Sends per job: {stage: "running"}, {stage: "done"}, then the TERMINAL
    event {status: "succeeded", artifacts: []} — the same contract the real
    workerloop honors, so poll() releases the slot and the worker is reused.
    """
    if isinstance(ctx, dict):
        cmd_q = ctx["cmd_queue"]
        evt_q = ctx["evt_queue"]
        slot = ctx["slot"]
    else:
        cmd_q = ctx.cmd_queue
        evt_q = ctx.evt_queue
        slot = ctx.slot

    evt_q.put({"job_id": "test", "stage": "queued", "processed_ms": 0, "total_ms": 1000})

    while True:
        try:
            cmd = cmd_q.get(timeout=0.5)
        except Exception:
            continue

        if cmd.get("type") == "shutdown":
            break

        if cmd.get("type") == "run_job":
            job_id = cmd["job"].get("job_id", "test")
            evt_q.put({"job_id": job_id, "stage": "running", "processed_ms": 0, "total_ms": 1000})
            evt_q.put({"job_id": job_id, "stage": "done", "processed_ms": 1000, "total_ms": 1000})
            evt_q.put({"job_id": job_id, "status": "succeeded", "artifacts": []})
            time.sleep(0.01)  # let the queue feeder flush the terminal event

    evt_q.close()
    cmd_q.close()


def silent_hang_worker(ctx: WorkerCtx | dict[str, Any]) -> None:
    """Worker that sleeps without sending events (for stall testing).

    Only sends initial queued event, then hangs indefinitely.
    """
    if isinstance(ctx, dict):
        cmd_q = ctx["cmd_queue"]
        evt_q = ctx["evt_queue"]
    else:
        cmd_q = ctx.cmd_queue
        evt_q = ctx.evt_queue
    evt_q.put({"job_id": "test", "stage": "queued", "processed_ms": 0, "total_ms": 1000})

    # Hang - no more events
    import time as _time
    while True:
        try:
            cmd = cmd_q.get(timeout=0.1)
            if cmd.get("type") == "shutdown":
                break
        except Exception:
            pass
        _time.sleep(0.1)

    evt_q.close()
    cmd_q.close()


def suicide_worker(ctx: WorkerCtx | dict[str, Any]) -> None:
    """Worker that crashes mid-job (os._exit) — crash ONLY.

    Emits no failed/error events: detecting the death and synthesizing
    internal.worker_lost is the SUPERVISOR's contract under test.
    """
    if isinstance(ctx, dict):
        cmd_q = ctx["cmd_queue"]
        evt_q = ctx["evt_queue"]
    else:
        cmd_q = ctx.cmd_queue
        evt_q = ctx.evt_queue

    evt_q.put({"job_id": "test", "stage": "queued", "processed_ms": 0, "total_ms": 1000})

    while True:
        try:
            cmd = cmd_q.get(timeout=0.5)
        except Exception:
            continue

        if cmd.get("type") == "shutdown":
            break

        if cmd.get("type") == "run_job":
            evt_q.put({
                "job_id": cmd["job"].get("job_id", "test"),
                "stage": "running",
                "processed_ms": 0,
                "total_ms": 1000,
            })
            time.sleep(0.01)  # let the queue feeder flush the event
            os._exit(3)

    evt_q.close()
    cmd_q.close()


def crash_later_worker(ctx: WorkerCtx | dict[str, Any]) -> None:
    """Worker that crashes on EVERY job (fresh process restarts its count).

    Each respawned instance dies on its first run_job, so repeated
    submit/poll cycles exercise the consecutive-respawn thrash limit.
    """
    if isinstance(ctx, dict):
        cmd_q = ctx["cmd_queue"]
        evt_q = ctx["evt_queue"]
    else:
        cmd_q = ctx.cmd_queue
        evt_q = ctx.evt_queue
    evt_q.put({"job_id": "test", "stage": "queued", "processed_ms": 0, "total_ms": 1000})

    while True:
        try:
            cmd = cmd_q.get(timeout=0.5)
        except Exception:
            continue

        if cmd.get("type") == "shutdown":
            break

        if cmd.get("type") == "run_job":
            os._exit(3)

    evt_q.close()
    cmd_q.close()
