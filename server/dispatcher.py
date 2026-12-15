"""Dispatcher loop wiring.

Bridges the job store (jobs.JobTable) and the worker pool
(supervisor.Supervisor):

- ``enqueue(job_dict)``: thin entry point called by the job API after a job
  record exists in the store. Queues the job for assignment.
- Assignment: pending jobs are submitted to the supervisor when a slot is
  free. ``RuntimeError`` from ``submit`` ("No worker available" / busy slot)
  triggers exponential backoff with capped attempts — never a busy-loop.
- Event consumption: ``supervisor.poll()`` events drive the store:
  progress events -> ``update_progress``; terminal events
  (succeeded / failed) -> terminal transition, applied EXACTLY ONCE per job
  (a ``_decided`` guard absorbs races such as a terminal event and a
  synthesized ``internal.worker_lost`` arriving together in either order).
- ``worker_lost`` handling: ``internal.worker_lost`` failures are retryable
  — the job is requeued up to ``max_requeue`` times (default 1), then fails
  permanently.
- Busy vs broken pool: when the supervisor advertises ``has_capacity()``
  and reports none (every slot RUNNING), the pending job simply WAITS — a
  busy pool is normal queueing, not a submit failure, and never counts
  toward ``max_submit_attempts``. That budget (and its
  ``internal.submit_exhausted`` verdict) applies only when capacity exists
  but ``submit()`` still refuses, or the supervisor cannot answer the
  capacity question at all.
- ``reconcile_on_start()``: any jobs left ``running`` in the in-memory store
  are marked failed with ``internal.worker_lost``; queued ones are re-enqueued.
  JobTable does not persist across process restart, so a real boot starts
  with an empty table (orphan job dirs on disk are not picked up).

Pinned worker payload (contract shared with the dispatcher, built by
``build_worker_payload``, keys pinned in ``PINNED_PAYLOAD_KEYS`` order):
``job_id``, ``model_id``, ``input_kind`` ("file"|"url"|"youtube"),
``input_ref`` (local path | URL), ``input_path`` (equals ``input_ref`` when
kind is "file", "" otherwise — the worker fetches url/youtube via ingest.py inside
the worker; the dispatcher stages nothing), ``output_dir``, ``formats``
(list of audio literals ⊆ {flac,wav,aac,opus,mp3}), ``ad_free_basename``,
``transcript_format`` (None when the record's outputs lack "transcript"),
``remove_ads``, ``model_options``, ``ad_context``, ``youtube_meta``,
``artifacts_base`` — a FILE PREFIX, ``artifacts_dir/job_id``, so the worker's
``base + '.' + fmt`` lands inside the artifacts dir, ``original_path``
(the ORIGINAL media: staged path for file jobs, the remote ref for
url/youtube — the cut stage must never consume the normalized WAV),
``include_original_audio`` / ``original_audio_basename`` (copy the staged
original into artifacts when ``original_audio`` is among outputs),
``descriptor_path`` (model descriptor resolved under ``models_dir``),
``cut_params`` (snapshot of ``config.cut`` for the cut stage),
``llm_config`` (snapshot of ``config.llm`` + ``detect_prompts`` for the
detect stage), ``ingest_config`` (``ytdlp_binary``, ``max_fetch_bytes``,
``generic_name_patterns`` so the worker does not ingest with ``Config()``
defaults).

Descriptor resolution mechanism (ONE documented convention): the payload
carries ``model_id`` and ``descriptor_path`` = ``models_dir/<model_id>.json``
— the registry's own layout (``Registry.scan`` globs ``models_dir/*.json``
and its duplicate-id detection assumes ``<id>.json`` naming).
``models_dir`` is ``config.models_dir`` verbatim (relative values resolve
against the server CWD, same policy as the registry). No existence probe at
dispatch time: descriptor/GGUF validity is the registry's job (WP6) and the
worker loads the descriptor from this path when it loads the model (WP2).

``model_options`` precedence (highest first): explicit model_options on the
record — the jobapi-nested ``job_options.model_options`` (real submit path)
provides the base, a job-level ``model_options`` (pre-built/legacy payloads)
overrides it key-by-key — > submit-time options ``timestamps`` /
``language`` / ``task`` (merged in only where the key is absent — never
silently dropped). ``timestamps`` always lands in the payload (the jobapi
default "segment" is materialised when the record omits it).

``ad_context`` canonical path: explicit record-level string wins, else the
jobapi CONTEXT_FIELDS hints in ``job_options`` (``topic_hints`` first) are
joined into one string — the single key the worker reads.

Design notes:
- The dispatcher itself imports neither ``supervisor`` (runtime) nor
  ``workerloop``: the supervisor is duck-typed (submit/poll/shutdown) and
  injected, so tests run without multiprocessing and no code path executed
  at test time imports workerloop.py.
- The ``_decided`` exactly-one-terminal guard is per-batch (it absorbs a
  terminal event and a synthesized worker_lost racing within one poll batch,
  in either order). Cross-batch staleness is contained by the supervisor's
  drain-before-synthesize ordering: straggler events of a dead run are
  drained before its worker_lost is synthesized, so no stale event can
  reach a requeued job's new run. Per-attempt-id hardening (making the
  guard race-proof in principle, not by ordering) is deferred to final
  review.
- Threading model: ``step()`` is a single non-reentrant iteration safe to
  call from the event loop (non-blocking poll) or from a background thread
  (blocking poll). The job table is owned by one loop/thread; the app wiring
  runs the loop as an asyncio task with non-blocking polls, matching the
  sweeper idiom in jobs.py.
"""

from __future__ import annotations

import json
import logging
import os.path
import threading
import time
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from.jobs import IllegalTransitionError, JobState, JobTable, Stage

if TYPE_CHECKING:  # pragma: no cover - typing only, never imported at runtime
    from.config import Config
    from.supervisor import Supervisor

logger = logging.getLogger(__name__)

WORKER_LOST_CODE = "internal.worker_lost"
SUBMIT_EXHAUSTED_CODE = "internal.submit_exhausted"

# Default cut audio format: mirrors the CutConfig.format schema default and
# is the fallback when a config carries no cut section at all (mapping-less
# test stubs). The real knob is ``config.cut.format``, resolved live by
# ``_cut_default_format`` below.
DEFAULT_CUT_FORMAT = "flac"

# Supported ad-free-audio containers (cutter.FORMAT_CODEC_MAP).
AUDIO_FORMAT_LITERALS = frozenset({"flac", "wav", "aac", "opus", "mp3"})

# jobapi.py:114 OUTPUTS_ALLOWED; "ad_free_audio" additionally accepted as
# the artifact category name for ad-free audio ("audio" is the wire
# value the real submit path stores). Anything else is a poisoned record.
OUTPUTS_CATEGORIES = frozenset(
    {'transcript', 'audio', 'ad_detection', 'ad_free_audio', 'original_audio'}
)
_AUDIO_CATEGORIES = frozenset({'audio', 'ad_free_audio'})

# Defaults mirroring config.CutConfig / workerloop.CutParams — the payload
# cut_params always carry every field so the cut stage never needs Config.
DEFAULT_CUT_PARAMS = {"merge_gap_ms": 2000, "margin_ms": 150, "min_ad_seconds": 3.0}

# Fallback models dir when Config is absent (repo-root ``models/``).
DEFAULT_MODELS_DIR = Path(__file__).parent.parent / "models"

# Mirror of jobapi.CONTEXT_FIELDS (kept here so the dispatcher never imports
# the FastAPI layer). These job_options free-text hints are mapped into the
# canonical ``ad_context`` string the worker reads — one canonical path.
AD_CONTEXT_FIELDS = (
    "topic_hints",
    "content_type",
    "brand_names",
    "program_names",
    "channel_names",
    "source",
)

# The pinned payload keys (same contract as the worker loop). The builder
# returns EXACTLY these keys, in this order (test_payload_contract pins it).
PINNED_PAYLOAD_KEYS = (
    "job_id",
    "model_id",
    "input_kind",
    "input_ref",
    "input_path",
    "output_dir",
    "formats",
    'ad_free_basename',
    'include_original_audio',
    'original_audio_basename',
    'transcript_format',
    'remove_ads',
    "model_options",
    "ad_context",
    "youtube_meta",
    "artifacts_base",
    "original_path",
    "descriptor_path",
    'cut_params',
    'llm_config',
    'ingest_config',
)


def _section(config: Any, name: str) -> Any:
    """A config sub-section (pydantic model / mapping / None), if present."""
    return getattr(config, name, None) if config is not None else None


def _section_get(section: Any, key: str, default: Any) -> Any:
    """Read ``key`` from a config sub-section that may be a pydantic model
    (real ``Config``) or a plain mapping (test stubs / legacy dicts). A
    present-but-None value falls back to ``default``."""
    if section is None:
        return default
    if isinstance(section, dict):
        value = section.get(key)
    else:
        value = getattr(section, key, default)
    return default if value is None else value


def _as_dict(section: Any) -> dict[str, Any]:
    """A config sub-section as a fresh plain dict (NEVER the live object —
    the payload builder must not mutate ``config``)."""
    if section is None:
        return {}
    if isinstance(section, dict):
        return dict(section)
    dump = getattr(section, "model_dump", None)  # pydantic v2
    if callable(dump):
        data = dump()
        if isinstance(data, dict):
            return data
    try:
        return dict(section)
    except (TypeError, ValueError):
        return {}


def _ingest_snapshot(config: Any) -> dict[str, Any]:
    """Live ingest knobs the worker needs (never a default Config())."""
    ingest = _section(config, 'ingest')
    runtime = _section(config, 'runtime')
    snapshot: dict[str, Any] = {
        'ytdlp_binary': str(_section_get(ingest, 'ytdlp_binary', 'yt-dlp')),
        'max_fetch_bytes': int(
            _section_get(runtime, 'max_fetch_bytes', 1073741824)
        ),
    }
    patterns = _section_get(ingest, 'generic_name_patterns', None)
    if isinstance(patterns, list) and patterns:
        snapshot['generic_name_patterns'] = [str(p) for p in patterns]
    return snapshot


def _cut_default_format(config: Any) -> str:
    """Config cut default audio format, with the flac fallback above."""
    fmt = _section_get(_section(config, "cut"), "format", None)
    return str(fmt) if fmt else DEFAULT_CUT_FORMAT


def _build_ad_context(job: dict[str, Any], job_options: dict[str, Any]) -> "str | None":
    """Canonical ad-detection context — ONE key, ``ad_context`` (str|None).

    Precedence: an explicit record-level ``ad_context`` string wins; else the
    jobapi CONTEXT_FIELDS hints in ``job_options`` (topic_hints first, fixed
    order) are joined as ``key: value`` pairs so they land in the key the
    worker already reads (workerloop.resolve_detect_context) instead of
    being silently dropped.
    """
    explicit = job.get("ad_context")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    parts = []
    for field in AD_CONTEXT_FIELDS:
        value = job_options.get(field)
        if isinstance(value, str) and value.strip():
            parts.append(f"{field}: {value.strip()}")
    return "; ".join(parts) if parts else None


def _descriptor_detect_prompt(descriptor_path: "Path | str") -> "str | None":
    """``detector.prompt`` from the descriptor JSON, or None.

    Best-effort: payload building must never fail on descriptor problems —
    descriptor validity is the registry's job (WP6) and the worker re-reads
    the descriptor when loading the model (WP2).
    """
    try:
        with open(str(descriptor_path), "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    detector = raw.get("detector")
    if isinstance(detector, dict):
        prompt = detector.get("prompt")
        if isinstance(prompt, str) and prompt.strip():
            return prompt
    return None


def _derive_input(
    job_id: str, input_spec: dict[str, Any], input_dir: str
) -> tuple[str, str]:
    """(input_kind, input_ref) from the REAL jobapi input_spec.

    Shapes (jobapi.py): upload = {kind:"upload", filename, content_type,
    size} (:680-685 multipart, :907-912 JSON); url = {kind:"url", url}
    (:942-945); youtube = {kind:"youtube", youtube} (:975-978). An upload
    is spooled to ``input_dir(job_id)/filename`` by the submit path
    (jobapi.py:766-772), so that is the staged path we reference — never
    the directory itself. url/youtube resolve INSIDE the worker (the worker via
    ingest.py); the payload just carries the URL as ``input_ref``.

    ``input_dir`` is the pre-resolved staged-input directory (the caller
    owns the work_dirs policy, including the no-JobTable fallback).
    """
    kind = input_spec.get("kind")
    if kind in ("upload", "file"):
        ref = input_spec.get("path")
        if not ref:
            filename = input_spec.get("filename")
            if not filename:
                raise ValueError(
                    f"input_spec kind={kind!r} has neither 'filename' nor 'path'"
                )
            ref = os.path.join(input_dir, os.path.basename(str(filename)))
        return "file", str(ref)
    if kind == "url":
        url = input_spec.get("url")
        if not url:
            raise ValueError("input_spec kind='url' is missing 'url'")
        return "url", str(url)
    if kind == "youtube":
        youtube = input_spec.get("youtube")
        if not youtube:
            raise ValueError("input_spec kind='youtube' is missing 'youtube'")
        return "youtube", str(youtube)
    raise ValueError(f"unsupported input_spec kind: {kind!r}")


def build_worker_payload(
    job: dict[str, Any],
    job_table: "JobTable | Any",
    *,
    config: "Config | Any | None" = None,
) -> dict[str, Any]:
    """Build the pinned worker payload from a jobapi-shaped store record.

    ``job_table`` supplies ``work_dirs`` (a ``JobDirs``); any object without
    it (unit tests, legacy pre-built payloads) falls back to ``JobDirs(".")``
    — string math only.

    Reads the REAL record shape produced by the jobapi submit path
    (jobs.Job.model_dump() / jobapi.py:680-700 + :868-978):
    - ``input_spec`` = {kind: upload|url|youtube, filename|url|youtube,
      content_type, size} -> ``input_kind``/``input_ref``/``input_path``
      per the job record (file: existing staged path; url/youtube: the URL,
      ``input_path`` empty — the worker fetches).
    - ``job_options.outputs`` = LIST of categories (jobapi.py:114) ->
      ``formats``: explicit record ``formats`` (list of literals) wins;
      else the audio category maps to ``[config cut default format]``;
      else ``[]`` (transcript-only is legal). ``transcript_format`` is
      None unless outputs carries "transcript" (then job_options
      ``transcript_format``, default "json").
    - ``artifacts_base`` is a FILE PREFIX: ``artifacts_dir/job_id``.

    Raises ValueError on records the dispatcher cannot honour (unknown
    output category, bad formats literal, unusable input_spec) — the
    dispatcher turns that into a permanent validation.option_unsupported
    failure rather than letting the exception escape the loop.

    A dict that already carries ``input_kind``/``input_ref`` (a pre-built
    payload) passes through unchanged.
    """
    job_id = job.get("job_id") or job.get("id")
    if not job_id:
        raise ValueError("enqueued job dict must carry 'job_id' (or 'id')")

    input_spec = job.get("input_spec") or {}
    job_options = job.get("job_options") or {}

    # Input/artifacts dirs come from the store's JobDirs. A record built
    # outside a live JobTable (unit tests, legacy payloads) falls back to
    # JobDirs(".") — string math only, no filesystem access.
    work_dirs = getattr(job_table, "work_dirs", None)
    if work_dirs is None:
        from .jobdirs import JobDirs
        work_dirs = JobDirs(".")
    artifacts = work_dirs.artifacts_dir(job_id)
    input_dir = str(work_dirs.input_dir(job_id))

    # --- input mapping -------------------------------------------- #
    if not input_spec and job.get("input_kind") and job.get("input_ref") is not None:
        input_kind, input_ref = str(job["input_kind"]), str(job["input_ref"])
    else:
        input_kind, input_ref = _derive_input(job_id, input_spec, input_dir)
    if input_kind not in ("file", "url", "youtube"):
        raise ValueError(f"invalid input_kind: {input_kind!r}")
    input_path = input_ref if input_kind == "file" else ""

    # --- outputs -> formats / transcript_format ------------------- #
    outputs = job_options.get("outputs")
    if outputs is None:
        outputs = ["transcript"]  # jobapi JobOptions default (jobapi.py:43-45)
    if not isinstance(outputs, list):
        raise ValueError(
            f"job_options.outputs must be a list of categories, got {outputs!r}"
        )
    unknown = [o for o in outputs if o not in OUTPUTS_CATEGORIES]
    if unknown:
        raise ValueError(
            f"unknown output categories {unknown} "
            f"(allowed: {sorted(OUTPUTS_CATEGORIES)})"
        )

    explicit_formats = job.get("formats")
    if explicit_formats is not None:
        if not isinstance(explicit_formats, list) or any(
            f not in AUDIO_FORMAT_LITERALS for f in explicit_formats
        ):
            raise ValueError(
                f"formats must be a list of {sorted(AUDIO_FORMAT_LITERALS)}, "
                f"got {explicit_formats!r}"
            )
        formats: list[str] = list(explicit_formats)
    elif _AUDIO_CATEGORIES & set(outputs):
        # Per-job audio_format (job_options or top-level) overrides cut.format.
        audio_fmt = job.get("audio_format") or job_options.get("audio_format")
        if audio_fmt:
            audio_fmt = str(audio_fmt).lower()
            if audio_fmt not in AUDIO_FORMAT_LITERALS:
                raise ValueError(
                    f"audio_format must be one of {sorted(AUDIO_FORMAT_LITERALS)}, "
                    f"got {audio_fmt!r}"
                )
            formats = [audio_fmt]
        else:
            formats = [_cut_default_format(config)]
    else:
        formats = []  # transcript-only / ad-detection-only: legal empty

    transcript_format: str | None = None
    if "transcript" in outputs:
        transcript_format = (
            job.get("transcript_format")
            or job_options.get("transcript_format")
            or "json"
        )

    ad_free_basename = job.get('ad_free_basename')
    if ad_free_basename is None:
        ad_free_basename = f'{job_id}_ad_free'

    include_original_audio = 'original_audio' in outputs
    original_audio_basename = job.get('original_audio_basename')
    if original_audio_basename is None:
        original_audio_basename = f'{job_id}_original'

    # --- model_id + descriptor resolution ---------------------------- #
    # Documented mechanism (module docstring): descriptor_path =
    # models_dir/<model_id>.json — the registry's own layout; no existence
    # probe here (validity is registry-side, WP6).
    model_id = str(job.get("model_id") or "").strip() or "default"
    models_dir = getattr(config, "models_dir", None) or DEFAULT_MODELS_DIR
    descriptor_path = Path(str(models_dir)) / f"{model_id}.json"

    # --- cut params (snapshot of config.cut) -------------------------- #
    cut_section = _section(config, "cut")
    cut_params = {
        "merge_gap_ms": int(
            _section_get(cut_section, "merge_gap_ms", DEFAULT_CUT_PARAMS["merge_gap_ms"])
        ),
        "margin_ms": int(
            _section_get(cut_section, "margin_ms", DEFAULT_CUT_PARAMS["margin_ms"])
        ),
        "min_ad_seconds": float(
            _section_get(cut_section, "min_ad_seconds", DEFAULT_CUT_PARAMS["min_ad_seconds"])
        ),
        # The ``cut.format`` knob mirrored into the payload; the artifact
        # containers actually rendered are pinned by payload ``formats``.
        "format": _cut_default_format(config),
    }

    # --- LLM/detect config (snapshot of config.llm + detect prompts) --- #
    # Fresh dict — never the live config object (no mutation of Config).
    # ``detect_prompts`` carries BOTH prompt inputs; the precedence
    # descriptor.detector.prompt > config.llm.prompt is applied at detect
    # time by detector.build_system_prompt (WP4) — the payload just makes
    # the worker independent of Config.
    llm_config = _as_dict(_section(config, "llm"))
    llm_config["detect_prompts"] = {
        "descriptor_prompt": _descriptor_detect_prompt(descriptor_path),
        "config_prompt": llm_config.get("prompt") or None,
    }

    # --- original path -------------------------------------------------- #
    # ORIGINAL media through the whole job (pipeline contract): file jobs
    # keep the staged original (== input_path); url/youtube carry the remote
    # ref (the worker's ingest fetches the original — WP3 cuts from it,
    # never from the normalized WAV).
    original_path = input_ref if input_kind in ("url", "youtube") else input_path

    # --- model_options merge (documented precedence) -------------------- #
    # Highest first:
    #   1. explicit model_options on the record: the jobapi-nested
    #      ``job_options.model_options`` (real submit path, jobapi
    #      JobOptions.model_options) provides the base; a job-level
    #      ``model_options`` (pre-built/legacy payloads, the canonical
    #      merged shape) overrides it key-by-key;
    #   2. submit-time ``timestamps``/``language``/``task`` (merged via
    #      setdefault — present keys are NEVER silently dropped, explicit
    #      model_options win on conflict);
    #   3. ``timestamps`` is always materialised (jobapi default "segment")
    #      so the worker sees one canonical shape; unset language/task stay
    #      unset (the model decides).
    model_options: dict[str, Any] = dict(job_options.get("model_options") or {})
    model_options.update(job.get("model_options") or {})
    for key in ("timestamps", "language", "task"):
        if key in job_options:
            value = job_options[key]
        elif key == "timestamps":
            value = "segment"  # jobapi JobOptions default, materialised
        else:
            continue
        if value is None:
            continue
        model_options.setdefault(key, value)

    return {
        "job_id": job_id,
        "model_id": model_id,
        "input_kind": input_kind,
        "input_ref": input_ref,
        "input_path": input_path,
        "output_dir": str(job.get("output_dir") or artifacts),
        "formats": formats,
        'ad_free_basename': ad_free_basename,
        'include_original_audio': include_original_audio,
        'original_audio_basename': original_audio_basename,
        'transcript_format': transcript_format,
        "remove_ads": bool(job_options.get("remove_ads", False)),
        "model_options": model_options,
        "ad_context": _build_ad_context(job, job_options),
        "youtube_meta": job.get("youtube_meta") or input_spec.get("youtube_meta"),
        # FILE PREFIX (artifacts_dir/job_id), not the dir itself:
        # the worker writes base + '.' + fmt inside the artifacts dir.
        "artifacts_base": os.path.join(str(artifacts), str(job_id)),
        "original_path": original_path,
        "descriptor_path": str(descriptor_path),
        'cut_params': cut_params,
        'llm_config': llm_config,
        'ingest_config': _ingest_snapshot(config),
    }


class Dispatcher:
    """Pending-queue -> supervisor assignment + poll-event consumer.

    Args:
        supervisor: Object with the Supervisor contract:
            ``submit(job_dict, worker_idx=None)``, ``poll(timeout=None)``,
            ``shutdown(drain=True, timeout=None)``. Injected (duck-typed) so
            tests never touch multiprocessing and app wiring can pass a real
            or absent supervisor.
        job_table: The job store to update.
        config: Optional Config; ``max_requeue`` is read from
            ``config.runtime`` when present (getattr), else the kwarg wins.
        max_requeue: How many times a job may be requeued after an
            ``internal.worker_lost`` failure (0 disables retry).
        poll_timeout: Blocking wait per ``supervisor.poll()`` inside
            ``run()``; pass ``None`` to ``step()`` for non-blocking polls.
        backoff_base / backoff_cap: Exponential backoff window applied after
            a ``submit`` RuntimeError (busy / no worker).
        max_submit_attempts: Consecutive submit failures tolerated for one
            job before it is failed permanently with
            internal.submit_exhausted.
        sleep: Injectable sleep function (tests run instantly).
        clock: Injectable time function (tests control the backoff gate).
    """

    # Hard bound on the _decided ledger: entries for jobs that are
    # already terminal/unknown are dropped oldest-first beyond this size.
    _DECIDED_MAX = 4096

    def __init__(
        self,
        supervisor: "Supervisor | Any",  # duck-typed: submit/poll/shutdown
        job_table: JobTable,
        config: "Config | None" = None,
        *,
        max_requeue: int = 1,
        poll_timeout: float | None = 0.2,
        backoff_base: float = 0.05,
        backoff_cap: float = 2.0,
        max_submit_attempts: int = 5,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.supervisor = supervisor
        self.job_table = job_table
        self.config = config  # forwarded to build_worker_payload (cut format)
        # NOTE: max_requeue is the kwarg only — runtime config has no
        # max_requeue key (RuntimeConfig is extra="forbid"), so the old
        # getattr(config.runtime, "max_requeue") lookup could never hit.
        self.max_requeue = max_requeue
        self.poll_timeout = poll_timeout
        self.backoff_base = backoff_base
        self.backoff_cap = backoff_cap
        self.max_submit_attempts = max_submit_attempts
        self._sleep = sleep
        self._clock = clock

        self._pending: deque[str] = deque()
        self._payloads: dict[str, dict[str, Any]] = {}
        # worker_lost requeues spent per job. Cleared when a run SUCCEEDS,
        # so the budget is per job lifetime-of-failures, not per process.
        self._requeue_used: dict[str, int] = {}
        # Consecutive submit failures per job (reset on successful submit).
        self._submit_failures: dict[str, int] = {}
        # Jobs whose CURRENT run already received a terminal decision.
        # Guards exactly-one-terminal-transition per run even when a terminal
        # event and a worker_lost race. Cleared when a job is (re)submitted.
        # Insertion-ordered dict used as a bounded set: beyond
        # _DECIDED_MAX, the oldest already-finished/unknown ids are dropped
        # so a storm of terminal events for unknown ids cannot grow it
        # without bound (see _mark_decided).
        self._decided: dict[str, None] = {}
        # Backoff gate: no submit attempts before this clock value.
        self._next_attempt_at: float = 0.0
        # Job currently in flight (at most one job per slot; with a
        # pool_size N supervisor the supervisor itself tracks per-slot state,
        # the dispatcher only needs in-flight payloads for requeue).
        self._inflight: set[str] = set()

        self._stop = threading.Event()

    # ------------------------------------------------------------------ #
    # Public API
    # ------------------------------------------------------------------ #

    def enqueue(self, job_dict: dict[str, Any]) -> str:
        """Queue a submitted job for assignment. Returns its job_id."""
        job_id = job_dict.get("job_id") or job_dict.get("id")
        if not job_id:
            raise ValueError("job_dict must carry 'job_id' (or 'id')")
        self._payloads[job_id] = dict(job_dict)
        self._pending.append(job_id)
        return job_id

    def abort(self, job_id: str) -> None:
        """Drop a queued or in-flight job so DELETE can wipe it.

        Removes it from the pending queue, marks it decided so a late
        worker event cannot succeed it, and asks the supervisor to kill
        the worker if this job is running. Does not mutate the job table
        (the API releases the record after this returns).
        """
        self._pending = deque(jid for jid in self._pending if jid != job_id)
        self._payloads.pop(job_id, None)
        self._inflight.discard(job_id)
        self._requeue_used.pop(job_id, None)
        self._submit_failures.pop(job_id, None)
        self._mark_decided(job_id)
        abort_job = getattr(self.supervisor, 'abort_job', None)
        if callable(abort_job):
            abort_job(job_id)

    def step(self, poll_timeout: "float | None | object" =...) -> list[dict[str, Any]]:
        """One dispatcher iteration: watchdog tick, try assignment, drain events.

        ``poll_timeout``: ``...`` (default) uses ``self.poll_timeout``;
        pass ``None`` for a non-blocking poll (event-loop friendly).
        Returns the events that were processed.

        The supervisor watchdog (``tick()``) is driven HERE because nothing
        else calls it: without this, ``runtime.progress_stall_seconds`` is
        dead config and a silent worker would hold its slot forever
         — supervisors without a ``tick`` attribute (test fakes) are
        skipped. Any tick error is logged and swallowed: the stall watchdog
        must never kill the dispatch loop.
        """
        timeout: float | None = self.poll_timeout if poll_timeout is Ellipsis else poll_timeout  # type: ignore[assignment]
        tick = getattr(self.supervisor, "tick", None)
        if callable(tick):
            try:
                tick()
            except Exception:  # pragma: no cover - watchdog bugs must not kill loop
                logger.exception("supervisor.tick() failed")
        # Busy-vs-broken: a fully-busy pool is ordinary queueing. Wait for
        # capacity WITHOUT counting a submit failure (a busy slot used to
        # exhaust max_submit_attempts in ~1s, failing every second
        # concurrent submit). Supervisors without has_capacity (test fakes)
        # keep the legacy counting behavior. NOTE: busy skips only the
        # ASSIGNMENT below — events must still be drained every step or a
        # running job's terminal event would never release its slot.
        busy = False
        has_capacity = getattr(self.supervisor, "has_capacity", None)
        if callable(has_capacity):
            try:
                busy = not has_capacity()
            except Exception:  # pragma: no cover - broken probe: stay optimistic
                logger.exception("supervisor.has_capacity() failed")
                busy = False
        if not busy:
            self._try_assign()
        elif logger.isEnabledFor(logging.DEBUG):
            logger.debug(
                "pool busy: %d pending job(s) waiting for a free slot",
                len(self._pending),
            )
        try:
            events = self.supervisor.poll(timeout=timeout)
        except Exception:  # pragma: no cover - supervisor bugs must not kill loop
            logger.exception("supervisor.poll() failed")
            return []
        self._handle_events(events)
        return events

    def run(self) -> None:
        """Blocking dispatcher loop (background thread style) until stop()."""
        while not self._stop.is_set():
            # Guard the loop body: an unexpected event/record shape must
            # never take the dispatcher down silently (a dead loop means
            # every later job sits 'queued' forever).
            try:
                self.step()
            except Exception:
                logger.exception("dispatcher.step() raised outside poll/tick; continuing")
                self._sleep(0.5)

    async def run_async(self, interval: float = 0.05) -> None:
        """Asyncio loop with non-blocking polls (matches jobs.py sweeper)."""
        import asyncio

        while not self._stop.is_set():
            # A crash escaping step() would kill this task and leave every
            # queued job stranded with no log — never fatal by design.
            try:
                self.step(poll_timeout=None)
            except Exception:
                logger.exception("dispatcher.step() raised outside poll/tick; continuing")
            await asyncio.sleep(interval)

    def stop(self) -> None:
        """Signal loops to exit."""
        self._stop.set()

    def shutdown(self, drain: bool = False, timeout: float | None = 5.0) -> None:
        """Stop loops, then shut the supervisor down (ladder delegated)."""
        self.stop()
        try:
            self.supervisor.shutdown(drain=drain, timeout=timeout)
        except Exception:  # pragma: no cover - best-effort on shutdown
            logger.exception("supervisor.shutdown() failed")

    def reconcile_on_start(self) -> list[str]:
        """Reconcile in-memory store state at dispatcher start.

        JobTable is process-local and empty after a real process restart, so
        this is a no-op on a fresh boot (orphan job dirs on disk are not
        reloaded). It matters when the dispatcher is rebuilt against a
        still-populated table: any ``running`` record is failed with
        ``internal.worker_lost`` (workers do not survive), and any
        ``queued`` record not already pending is re-enqueued.

        Returns the ids failed as stale running jobs (queued pickups are
        logged only; callers do not branch on them).
        """
        failed: list[str] = []
        picked_up: list[str] = []
        for job in self.job_table.list_jobs():
            if job.state == JobState.RUNNING:
                self._mark_decided(job.id)
                try:
                    self.job_table.mark_failed(
                        job.id,
                        {
                            "code": WORKER_LOST_CODE,
                            "message": "Worker lost (server restart)",
                            "detail": "Reconciled running job at boot",
                        },
                    )
                    failed.append(job.id)
                except (IllegalTransitionError, KeyError):  # pragma: no cover
                    logger.warning("reconcile: could not fail job %s", job.id, exc_info=True)
            elif job.state == JobState.QUEUED and job.id not in self._pending:
                # Startup pickup: re-enqueue the full store record (same
                # shape the API would have enqueued at submit time).
                self.enqueue(job.model_dump())
                picked_up.append(job.id)
        if failed:
            logger.info("reconcile_on_start: failed %d stale running job(s): %s", len(failed), failed)
        if picked_up:
            logger.info(
                "reconcile_on_start: requeued %d queued job(s): %s",
                len(picked_up), picked_up,
            )
        return failed

    @property
    def pending_ids(self) -> list[str]:
        return list(self._pending)

    def _mark_decided(self, job_id: str) -> None:
        """Record a terminal decision, keeping the ledger bounded.

        Beyond ``_DECIDED_MAX`` the oldest ids that are already terminal in
        the store (or unknown to it — forged/stale events) are dropped
        oldest-first, so a storm of terminal events can never grow the
        guard without bound. Entries still guarding a live requeue window
        are kept preferentially; if the ledger is nothing but active ids
        (pathological), the oldest is still dropped to honor the hard cap —
        a double terminal transition then hits the store's
        IllegalTransitionError guard, which the dispatcher already absorbs.
        """
        self._decided[job_id] = None
        if len(self._decided) <= self._DECIDED_MAX:
            return
        for stale in list(self._decided):
            if len(self._decided) <= self._DECIDED_MAX:
                return
            job = self.job_table.get(stale)
            if job is None or job.state in (
                JobState.SUCCEEDED, JobState.FAILED, JobState.EXPIRED
            ):
                self._decided.pop(stale, None)
        # All entries are active (pathological): enforce the hard bound.
        while len(self._decided) > self._DECIDED_MAX:
            self._decided.pop(next(iter(self._decided)))

    # ------------------------------------------------------------------ #
    # Assignment with backoff
    # ------------------------------------------------------------------ #

    def _try_assign(self) -> None:
        if not self._pending:
            return
        now = self._clock()
        if now < self._next_attempt_at:
            return  # inside backoff window: skip this tick, never busy-loop
        job_id = self._pending[0]  # peek; pop only on successful submit
        # Crash-safety: the builder runs INSIDE error handling. A record
        # it cannot honour is permanent bad input, not a transient: the job
        # fails with validation.option_unsupported and step() never sees the
        # exception (the loop — and later jobs — survive).
        try:
            payload = build_worker_payload(
                self._payloads[job_id], self.job_table, config=self.config
            )
        except Exception as exc:
            logger.exception("payload build failed for job %s", job_id)
            self._pending.popleft()
            self._payloads.pop(job_id, None)
            self._submit_failures.pop(job_id, None)
            self._fail_permanently(
                job_id,
                {
                    "code": "validation.option_unsupported",
                    "message": "Job record rejected by dispatcher",
                    "detail": str(exc),
                },
            )
            return
        try:
            self.supervisor.submit(payload)
        except RuntimeError as exc:
            # Busy slot / "No worker available": exponential backoff.
            fails = self._submit_failures.get(job_id, 0) + 1
            self._submit_failures[job_id] = fails
            if fails >= self.max_submit_attempts:
                logger.error(
                    "job %s: %d consecutive submit failures, failing permanently",
                    job_id, fails,
                )
                self._pending.popleft()
                self._fail_permanently(
                    job_id,
                    {
                        "code": SUBMIT_EXHAUSTED_CODE,
                        "message": "No worker available",
                        "detail": f"No worker accepted the job after {fails} attempts: {exc}",
                    },
                )
                self._submit_failures.pop(job_id, None)
                return
            delay = min(self.backoff_cap, self.backoff_base * (2 ** (fails - 1)))
            self._next_attempt_at = now + delay
            logger.debug("submit backoff job=%s attempt=%d delay=%.3fs", job_id, fails, delay)
        except Exception:  # pragma: no cover - unexpected supervisor errors
            logger.exception("submit raised non-RuntimeError for job %s", job_id)
            self._pending.popleft()
            self._fail_permanently(
                job_id,
                {"code": SUBMIT_EXHAUSTED_CODE, "message": "Dispatch failed",
                 "detail": "supervisor.submit error"},
            )
        else:
            self._pending.popleft()
            self._submit_failures.pop(job_id, None)
            self._next_attempt_at = 0.0
            self._decided.pop(job_id, None)  # new run starts: events apply again
            self._inflight.add(job_id)
            self._mark_running(job_id)

    def _mark_running(self, job_id: str) -> None:
        job = self.job_table.get(job_id)
        if job is None:  # released while queued
            return
        if job.state == JobState.QUEUED:
            try:
                self.job_table.mark_running(job_id, job.stage or Stage.INGEST)
            except (IllegalTransitionError, KeyError):  # pragma: no cover
                logger.warning("mark_running failed for %s", job_id, exc_info=True)

    # ------------------------------------------------------------------ #
    # Event consumption
    # ------------------------------------------------------------------ #

    def _handle_events(self, events: list[dict[str, Any]]) -> None:
        for event in events:
            if not isinstance(event, dict):
                continue
            job_id = event.get("job_id")
            if not job_id:
                continue
            status = event.get("status")
            if status in ("succeeded", "failed"):
                self._on_terminal(job_id, event)
            elif "stage" in event:
                self._on_progress(job_id, event)

    def _on_progress(self, job_id: str, event: dict[str, Any]) -> None:
        if job_id in self._decided:
            return  # stale progress after a terminal decision
        job = self.job_table.get(job_id)
        if job is None or job.state not in (JobState.QUEUED, JobState.RUNNING):
            return
        raw_stage = event.get("stage")
        try:
            stage: Stage | None = Stage(raw_stage)
        except ValueError:
            stage = job.stage  # unknown stage name: keep current
        if stage is None:
            return  # cannot record progress without a stage; ignore
        # Defensive coercion: a malformed progress event must not raise out
        # of the dispatcher (a ValueError here used to be able to kill the
        # asyncio dispatch task via step()).
        try:
            processed_ms = int(event.get("processed_ms") or 0)
            total_ms = int(event.get("total_ms") or 0)
        except (TypeError, ValueError):
            logger.debug("ignoring malformed progress event for %s: %r", job_id, event)
            return
        try:
            self.job_table.update_progress(job_id, stage, processed_ms, total_ms)
        except (KeyError, IllegalTransitionError):  # pragma: no cover
            logger.debug("progress ignored for %s", job_id, exc_info=True)

    def _on_terminal(self, job_id: str, event: dict[str, Any]) -> None:
        if job_id in self._decided:
            # Exactly-one terminal per run: a worker_lost racing a real
            # terminal event (either order) is absorbed here.
            logger.debug("terminal event ignored for decided job %s: %s", job_id, event.get("status"))
            return

        error = event.get("error") or {}
        is_worker_lost = isinstance(error, dict) and error.get("code") == WORKER_LOST_CODE

        if event["status"] == "failed" and is_worker_lost:
            used = self._requeue_used.get(job_id, 0)
            if used < self.max_requeue:
                self._requeue_used[job_id] = used + 1
                self._mark_decided(job_id)  # absorb the rest of this batch
                self._inflight.discard(job_id)
                self._reset_for_requeue(job_id)
                if job_id in self._payloads and job_id not in self._pending:
                    self._pending.append(job_id)
                logger.info("job %s: worker_lost -> requeued (%d/%d)", job_id, used + 1, self.max_requeue)
                return
            # Requeue budget exhausted: fail permanently.

        self._mark_decided(job_id)
        self._inflight.discard(job_id)
        # The run reached a FINAL decision: release the retained record copy
        # (kept across requeues, dropped once and for only here and abort()).
        self._payloads.pop(job_id, None)
        if event["status"] == "succeeded":
            # A successful run resets the requeue debt: the budget is
            # for surviving transient worker deaths, not a lifetime cap.
            self._requeue_used.pop(job_id, None)
            try:
                self.job_table.mark_succeeded(job_id)
            except IllegalTransitionError:  # idempotent guard (already terminal)
                logger.debug("mark_succeeded on terminal job %s ignored", job_id)
            except KeyError:
                pass  # job released
        else:
            self._fail_permanently(job_id, error)

    def _reset_for_requeue(self, job_id: str) -> None:
        """Return a worker_lost job to 'queued' so it can run again.

        FAILED is terminal in the store's state machine, so the dispatcher —
        owner of the requeue policy — resets the record explicitly.
        """
        job = self.job_table.get(job_id)
        if job is None:
            return
        job.state = JobState.QUEUED
        job.stage = None
        job.error = None
        job.started_at = None  # run timestamps cleared with the run 
        job.finished_at = None
        job.progress = None

    def _fail_permanently(self, job_id: str, error: dict[str, Any]) -> None:
        self._mark_decided(job_id)
        # No requeue can follow a permanent failure: drop the bookkeeping.
        self._requeue_used.pop(job_id, None)
        self._payloads.pop(job_id, None)
        err = error if isinstance(error, dict) and error.get("code") else {
            "code": WORKER_LOST_CODE,
            "message": "Job failed",
            "detail": None,
        }
        try:
            self.job_table.mark_failed(
                job_id,
                {
                    "code": err.get("code", WORKER_LOST_CODE),
                    "message": err.get("message", "Job failed"),
                    "detail": err.get("detail"),
                },
            )
        except IllegalTransitionError:  # already terminal: exactly-one guard
            logger.debug("mark_failed on terminal job %s ignored", job_id)
        except KeyError:
            pass  # job released
