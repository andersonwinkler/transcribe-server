"""In-process worker loop: the real Supervisor ``worker_target``.

Runs inside a spawned worker process. Consumes commands from
``ctx.cmd_queue`` and emits events on ``ctx.evt_queue__:

- ``{"type": "shutdown"}``  -> return promptly (no terminal event).
- ``{"type": "run_job", "job": J}`` -> run the pipeline, emit
  ``{"job_id","stage","processed_ms","total_ms"}`` progress events and
  EXACTLY ONE terminal event::

      {"job_id", "status": "succeeded", "artifacts": [<abs paths actually written>]}
      {"job_id", "status": "failed", "error": {"code", "message", "detail"}}

Job payload ``J`` (contract shared with the dispatcher)::

    {"job_id": str,
     "input_kind": "file"|"url"|"youtube", "input_ref": str
       (staged local path for file; URL for url; YouTube URL/id for youtube),
     "input_path": str (== input_ref when kind=="file", "" otherwise;
       payloads lacking input_kind are legacy file jobs — input_path only),
     "output_dir": str (exists), "formats": list[str] (ad-free-audio fmts),
     "ad_free_basename": str, "include_original_audio": bool,
     "original_audio_basename": str,
     "transcript_format": "json"|"srt"|"vtt"|None,
     "remove_ads": bool, "model_options": dict, "ad_context": str|None,
     "youtube_meta": {"title","description"}|None, "artifacts_base": str,
     "model_id": str, "descriptor_path": str (models_dir/<model_id>.json —
       registry naming; the loop's _ModelRuntime loads the model from it and
       publishes it via set_default_model — never unbound at ASR time),
     "original_path": str (file: the staged ORIGINAL media, == input_path;
       url/youtube: the remote ref — resolved by the loop to the staged
       download; cut/render consume the original media, never the
       normalized WAV),
     "cut_params": dict (config.cut snapshot: merge_gap_ms, margin_ms,
       min_ad_seconds, format — merged OVER the worker-level CutParams
       defaults),
     "llm_config": dict (config.llm snapshot + detect_prompts
       {descriptor_prompt, config_prompt} — consumed by the detect stage;
       remove_ads=true without a usable endpoint fails fast, WP5),
     "ingest_config": dict (ytdlp_binary, max_fetch_bytes,
       optional generic_name_patterns — used by default_stage_fn instead of
       Config() defaults)}

Loop-internal (NOT dispatcher contract): after the ingest/normalize pre-steps
the job dict handed to the stages carries "normalized_path" — the 16 kHz mono
WAV produced by ``normalize`` (the ONLY ASR input) and "original_path"/
"input_path" pointing at the ORIGINAL staged media (the ONLY cut input).

For url/youtube kinds the loop runs an ``ingest`` pre-step inside the job
run: ``stage_fn(J, dest_dir) -> staged path`` (default: lazy call into the
public ``ingest.py`` API), staging into a per-job temp dir under
``output_dir`` that is removed in a finally. Non-conforming inputs (not
already 16 kHz mono PCM WAV) additionally pass through
``normalize_fn(J, dest_dir) -> wav path`` (default: lazy ``ingest.normalize``)
before transcribe; the temp dirs are removed in a finally. Unknown payload
KEYS are ignored (forward-compat); unknown input_kind VALUES are
``validation.input``.

Error taxonomy (, FLAT error object). An unexpected job-level exception
maps to ``internal.crash`` with the traceback tail as ``detail`` —
``internal.worker_lost`` belongs to the SUPERVISOR, never the worker.

: model residency is the loop-level ``_ModelRuntime`` below: payload
``descriptor_path`` -> ``worker.load_model`` -> ``set_default_model``,
resident until the worker exits (``ctx.worker_idle_exit_seconds``
release-and-exit covers memory reclaim; the supervisor's respawn path
covers job re-arrival). ``runtime.model_keep_alive_seconds`` (> 0) rides
the WorkerCtx into the loop and unloads the resident model once the worker
idles past it (0 = disabled; see ``_ModelRuntime`` below).

Pipeline composition (all stages injectable so tests never touch native or
an LLM): ``transcribe_fn(J, model_options, progress_cb) -> native envelope``,
``detect_fn(J, rows, context) -> (spans, notes)`` (context resolved per
priority: ad_context -> YouTube title+description -> non-generic filename ->
None; the DEFAULT consumes the payload ``llm_config`` + ``detect_prompts`` and
the ``detect_http`` seam below injects a stand-in LLM HTTP client), then REAL
``cutter.render_ad_free`` / ``cutter.render_transcripts``.

Result document (, F4): on pipeline success the loop writes ``meta.json``
at the job's ``JobDirs`` meta path (``<job_root>/meta.json``, resolved from
payload ``output_dir``, which IS the artifacts dir) containing exactly what
``GET .../result`` and ``GET .../artifacts/{name}`` read: envelope summary,
ad spans + detector notes (when detection ran), per-stage timings and the
artifact manifest (``{name, path, type, bytes}`` per entry). A success
without a writable meta.json is a FAILED job — a succeeded job whose result
document is missing is exactly the state F4 describes.

Artifact naming contract (single source of truth — worker, jobapi and README
all follow this): every serveable artifact is a file directly inside
``work_dir/jobs/<job_id>/artifacts/``; its NAME is that file's basename and
the only token ``/artifacts/{name}`` accepts (the meta manifest is the
whitelist). ``artifacts_base`` is a FILE PREFIX inside that directory, so the
transcript artifact is ``<basename(artifacts_base)>.<transcript_format>``
(dispatcher: ``<job_id>.json``; worker fallback when the payload omits the
prefix: ``transcript.<fmt>``) and ad-free audio is
``<ad_free_basename>.<ext>`` (dispatcher: ``<job_id>_ad_free.<ext>``; worker
fallback: ``audio_ad_free.<ext>``). ``normalized.wav`` and ``meta.json`` are
job internals, never artifacts.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import shutil
import tempfile
import threading
import time
import traceback
import wave
from dataclasses import dataclass, replace
from dataclasses import fields as dataclass_fields
from pathlib import Path
from typing import Any, Callable, Optional

from .errors import JobError, JobErrorCode, JobErrorException
from .supervisor import WorkerCtx

logger = logging.getLogger(__name__)

INTERNAL_CRASH = "internal.crash"

#: Worker liveness pings during a job (fixes the stall-watchdog collision):
#: the binding has no incremental progress hook, so between the start/finish
#: progress events of `transcribe` the supervisor would see NO events for a
#: long run and `Supervisor.tick()` would kill a healthy worker after
#: `runtime.progress_stall_seconds`. A daemon thread emits
#: `{"job_id", "type": "heartbeat"}` every interval; the supervisor refreshes
#: the stall clock on heartbeats and the dispatcher ignores them (they carry
#: no stage/status, so progress semantics are unchanged).
HEARTBEAT_SECONDS = 60.0

ProgressCb = Callable[[int, int], None]
TranscribeFn = Callable[[dict[str, Any], dict[str, Any], ProgressCb], dict[str, Any]]
DetectFn = Callable[[dict[str, Any], list[Any], Optional[str]], Any]
StageFn = Callable[[dict[str, Any], str], str]  # (J, dest_dir) -> staged path
NormalizeFn = Callable[[dict[str, Any], str], str]  # (J, dest_dir) -> normalized WAV path

INPUT_KINDS = ("file", "url", "youtube")

#: normalize contract (ingest.normalize / worker.NORMALIZE_SAMPLE_RATE_HZ):
#: 16 kHz mono 16-bit PCM. A staged WAV matching this is already ASR-ready.
NORMALIZE_SAMPLE_RATE_HZ = 16_000

#: meta.json document version (result-document shape, not the payload contract).
META_SCHEMA_VERSION = 1

#: Artifact ``type`` values in the meta manifest (the API's ``type`` field).
ARTIFACT_TYPE_TRANSCRIPT = 'transcript'
ARTIFACT_TYPE_AD_FREE_AUDIO = 'ad_free_audio'
ARTIFACT_TYPE_ORIGINAL_AUDIO = 'original_audio'

#: Worker-side fallbacks for the artifact naming contract (see module
#: docstring). The dispatcher always pins both keys; these apply only to
#: hand-built/legacy payloads that omit them.
DEFAULT_TRANSCRIPT_BASENAME = "transcript"
DEFAULT_AD_FREE_BASENAME = "audio_ad_free"


@dataclass
class CutParams:
    """Cut-stage rules ( defaults); injectable for tests."""

    merge_gap_ms: int = 2000
    margin_ms: int = 150
    min_ad_seconds: float = 3.0
    #: Default ad-free-audio format (payload ``cut_params.format``, the
    #: ``config.cut`` snapshot). The artifact formats actually rendered are
    #: pinned by payload ``formats`` (the dispatcher already resolved
    #: ``config.cut.format`` into that list); this field keeps the whole
    #: cut_params snapshot consumable by the worker instead of dropped (WP5).
    format: str = "flac"


@dataclass
class TranscriptRow:
    """Attribute-style transcript row for chunker/spancompiler/detector.

    Those modules read rows via ``getattr(row, "text")`` etc.; native
    envelope rows are plain dicts, so the loop normalizes before detect.
    """

    text: str
    t0_ms: int
    t1_ms: int
    speaker: Optional[str] = None


# --------------------------------------------------------------------------- #
# Default stage callables (lazy imports; tests inject fakes instead)
# --------------------------------------------------------------------------- #

# WP2 model residency: the loop binds a LoadedModel per worker process through
# _ModelRuntime below (payload descriptor_path -> worker.load_model ->
# set_default_model), so default_transcribe_fn is never unbound in production.
# Tests either inject ``transcribe_fn`` or pre-bind via set_default_model().
_DEFAULT_LOADED_MODEL: Any = None


def set_default_model(loaded: Any) -> None:
    """Configure the process-wide LoadedModel used by the default transcribe."""
    global _DEFAULT_LOADED_MODEL
    _DEFAULT_LOADED_MODEL = loaded


def _asr_path_from_payload(J: dict[str, Any]) -> str:
    """ASR input for a job: the normalized WAV, else the staged original.

    ``normalized_path`` is NOT a dispatcher payload key — the worker pipeline
    injects it into the (copied) job dict after the WP3 normalize stage. A
    transcribe stage must never re-derive it: cut/render keep using
    ``original_path``, ASR uses this.
    """
    normalized = str(J.get("normalized_path") or "")
    if normalized:
        return normalized
    return str(J.get("input_path") or J.get("input_ref") or "")


def default_transcribe_fn(
    J: dict[str, Any],
    model_options: dict[str, Any],
    progress_cb: ProgressCb,
) -> dict[str, Any]:
    """Default transcribe: lazily call ``worker.transcribe_job`` (native).

    Consumes the normalized WAV staged by the WP3 pipeline stage (falls back
    to the staged original for legacy callers that run stages directly).
    """
    if _DEFAULT_LOADED_MODEL is None:
        raise JobErrorException(
            JobError(
                code=JobErrorCode.MODEL_LOAD_FAILED,
                message="no model configured for this worker (load_model/set_default_model never ran)",
                detail=None,
            )
        )
    from . import worker  # lazy: tests must never import the native binding

    def _cb(evt: dict[str, Any]) -> None:
        progress_cb(int(evt.get("processed_ms", 0)), int(evt.get("total_ms", 0)))

    return worker.transcribe_job(
        _DEFAULT_LOADED_MODEL,
        _asr_path_from_payload(J),
        job_id=str(J.get("job_id", "")),
        model_options=model_options or None,
        progress=_cb,
    )


# --------------------------------------------------------------------------- #
# WP2: per-worker model runtime (descriptor_path -> LoadedModel, resident)
# --------------------------------------------------------------------------- #

class _ModelRuntime:
    """Per-worker-process model residency, Config-independent.

    Resolution per job payload: ``descriptor_path`` (dispatcher-pinned key)
    is read and validated as a ``registry.ModelDescriptor``; the GGUF is
    resolved against the descriptor's own directory (the registry layout is
    ``models_dir/<model_id>.json``, so that directory IS models_dir);
    ``backend``/``device`` come from the constructor (worker-level defaults,
    matching the Config defaults ``"auto"``/``None``). A successfully loaded
    model stays resident and is (re)published via :func:`set_default_model`.

    Any resolution/load failure raises ``model.load_failed`` immediately —
    no retry, no hang (the loop classifies it into the failed terminal event).

    ``keep_alive_seconds`` (``> 0``) unloads an idle resident model on
    :meth:`maybe_unload_idle`; the default ``None`` keeps the model resident
    for the worker's lifetime — residency is then bounded by the extended-idle
    worker exit (``ctx.worker_idle_exit_seconds``), which frees the memory
    when the process exits. Production wiring: ``runtime.
    model_keep_alive_seconds`` (> 0) travels config -> WorkerCtx ->
    ``worker_loop`` -> here; 0 keeps the idle-exit bound only.
    """

    def __init__(
        self,
        *,
        backend: str = "auto",
        device: Optional[int] = None,
        loader: Optional[Callable[..., Any]] = None,
        keep_alive_seconds: Optional[float] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.backend = backend
        self.device = device
        self.loader = loader
        self.keep_alive_seconds = keep_alive_seconds
        self._clock = clock
        self._loaded: Any = None
        self._key: str = ""
        self._last_use = 0.0

    @property
    def loaded(self) -> Any:
        return self._loaded

    def get_for(self, J: dict[str, Any]) -> Any:
        """Return the resident LoadedModel for this payload, loading on demand."""
        descriptor_path = str(J.get("descriptor_path") or "")
        if not descriptor_path:
            raise JobErrorException(
                JobError(
                    code=JobErrorCode.MODEL_LOAD_FAILED,
                    message="job payload carries no descriptor_path — worker cannot resolve a model",
                    detail="dispatcher must pin descriptor_path (models_dir/<model_id>.json)",
                )
            )
        if self._loaded is not None and self._key == descriptor_path:
            self._last_use = self._clock()
            return self._loaded

        # Different model than resident: release the old handle first.
        self._release()
        loaded = self._load(descriptor_path)
        self._loaded = loaded
        self._key = descriptor_path
        self._last_use = self._clock()
        set_default_model(loaded)
        logger.info(
            "worker loaded model '%s' from descriptor %s", loaded.descriptor.id, descriptor_path
        )
        return loaded

    def _load(self, descriptor_path: str) -> Any:
        from . import worker
        from .registry import ModelDescriptor

        path = Path(descriptor_path)
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise JobErrorException(
                JobError(
                    code=JobErrorCode.MODEL_LOAD_FAILED,
                    message=f"model descriptor not readable: {descriptor_path}",
                    detail=f"{type(exc).__name__}: {exc}",
                )
            ) from exc
        try:
            descriptor = ModelDescriptor(**json.loads(raw))
        except Exception as exc:
            raise JobErrorException(
                JobError(
                    code=JobErrorCode.MODEL_LOAD_FAILED,
                    message=f"invalid model descriptor '{descriptor_path}': {type(exc).__name__}: {exc}",
                    detail=None,
                )
            ) from exc

        # models_dir = descriptor's own directory (registry naming layout);
        # backend/device are worker-level (Config-independent) constructor values.
        loaded = worker.load_model(
            descriptor,
            models_dir=str(path.resolve().parent),
            backend=self.backend,
            device=self.device,
            loader=self.loader,
        )
        if not loaded.available:
            raise JobErrorException(
                JobError(
                    code=JobErrorCode.MODEL_LOAD_FAILED,
                    message=f"model '{descriptor.id}' failed the descriptor cross-check; marked unavailable",
                    detail="; ".join(loaded.mismatches) or None,
                )
            )
        return loaded

    def maybe_unload_idle(self) -> None:
        """Unload the resident model if it has been idle past keep_alive_seconds."""
        if (
            self._loaded is not None
            and self.keep_alive_seconds
            and self.keep_alive_seconds > 0
            and self._clock() - self._last_use > self.keep_alive_seconds
        ):
            logger.info(
                "unloading idle model '%s' after %ss keep-alive",
                self._loaded.descriptor.id,
                self.keep_alive_seconds,
            )
            self._release()

    def _release(self) -> None:
        if self._loaded is None:
            return
        from . import worker

        loaded, self._loaded, self._key = self._loaded, None, ""
        if _DEFAULT_LOADED_MODEL is loaded:
            set_default_model(None)
        worker.close_model(loaded)

    def shutdown(self) -> None:
        self._release()


def _default_transcribe_with_runtime(runtime: _ModelRuntime) -> TranscribeFn:
    """Build the loop's default transcribe: resident model via ``runtime``.

    The closure is the loop's injection seam: the native binding is only ever
    reached through ``worker`` (lazy import), and a load failure raises
    ``model.load_failed`` before the pipeline's other stages run.
    """

    def _transcribe(
        J: dict[str, Any],
        model_options: dict[str, Any],
        progress_cb: ProgressCb,
    ) -> dict[str, Any]:
        from . import worker

        loaded = runtime.get_for(J)

        def _cb(evt: dict[str, Any]) -> None:
            progress_cb(int(evt.get("processed_ms", 0)), int(evt.get("total_ms", 0)))

        return worker.transcribe_job(
            loaded,
            _asr_path_from_payload(J),
            job_id=str(J.get("job_id", "")),
            model_options=model_options or None,
            progress=_cb,
        )

    return _transcribe


# --------------------------------------------------------------------------- #
# WP3: normalize-for-ASR helpers (cut/render always stay on the original)
# --------------------------------------------------------------------------- #

def _config_for_ingest(J: dict[str, Any]) -> Any:
    """Build a Config from the payload ingest/llm snapshots (not Config())."""
    from .config import Config, IngestConfig, LLMConfig, RuntimeConfig

    snap = dict(J.get('ingest_config') or {})
    llm = dict(J.get('llm_config') or {})
    ingest_kwargs: dict[str, Any] = {}
    binary = snap.get('ytdlp_binary')
    if binary:
        ingest_kwargs['ytdlp_binary'] = str(binary)
    patterns = snap.get('generic_name_patterns')
    if isinstance(patterns, list) and patterns:
        ingest_kwargs['generic_name_patterns'] = [str(p) for p in patterns]
    runtime_kwargs: dict[str, Any] = {}
    max_fetch = snap.get('max_fetch_bytes')
    if max_fetch is not None:
        try:
            runtime_kwargs['max_fetch_bytes'] = int(max_fetch)
        except (TypeError, ValueError):
            pass
    llm_kwargs: dict[str, Any] = {}
    chars = llm.get('context_max_chars')
    if chars is not None:
        try:
            llm_kwargs['context_max_chars'] = int(chars)
        except (TypeError, ValueError):
            pass
    return Config(
        ingest=IngestConfig(**ingest_kwargs) if ingest_kwargs else IngestConfig(),
        runtime=RuntimeConfig(**runtime_kwargs) if runtime_kwargs else RuntimeConfig(),
        llm=LLMConfig(**llm_kwargs) if llm_kwargs else LLMConfig(),
    )


def default_normalize_fn(J: dict[str, Any], dest_dir: str) -> str:
    """Default normalize: lazily call the public ``ingest.normalize()`` API.

    ``ingest.normalize`` reads the staged media from ``JobDirs(dest_dir)``'s
    input dir and writes ``<jobdir>/normalized.wav`` (16 kHz mono PCM). The
    loop stages the original into that layout first (file inputs are
    hard-linked, url/youtube inputs are already staged there by
    ``default_stage_fn``). The Config is the payload snapshot; normalize
    itself consumes no ingest knobs.
    """
    from . import ingest  # lazy: tests inject normalize_fn
    from .jobdirs import JobDirs

    job_id = str(J.get('job_id') or 'job')
    return str(ingest.normalize(_config_for_ingest(J), JobDirs(dest_dir), job_id))


def _needs_normalize(path: str) -> bool:
    """True unless ``path`` is already a 16 kHz mono 16-bit PCM WAV.

    Anything that does not open as a conforming WAV (non-WAV container,
    wrong rate/channels, unreadable) must go through normalize before ASR.
    """
    try:
        with wave.open(path, "rb") as reader:
            return not (
                reader.getnchannels() == 1
                and reader.getframerate() == NORMALIZE_SAMPLE_RATE_HZ
                and reader.getsampwidth() == 2
            )
    except Exception:
        return True


def _stage_for_normalize(source: str, dest_dir: str, job_id: str) -> None:
    """Make ``source`` visible to ``ingest.normalize`` under ``dest_dir``.

    ``ingest.normalize`` only looks inside ``JobDirs(dest_dir).input_dir(job_id)``;
    for file inputs the staged original lives elsewhere, so it is hard-linked
    (cheap, same filesystem) with a copy fallback.
    """
    from .jobdirs import JobDirs

    input_dir = JobDirs(dest_dir).input_dir(job_id)
    os.makedirs(input_dir, exist_ok=True)
    target = os.path.join(input_dir, os.path.basename(source) or "source.media")
    if os.path.exists(target):
        return
    try:
        os.link(source, target)
    except OSError:
        shutil.copy2(source, target)


def _resolve_original_for_cut(J: dict[str, Any], input_path: str, input_kind: str) -> str:
    """The ORIGINAL media the cut/render stage must consume (never the WAV).

    - url/youtube: ``J["original_path"]`` is the REMOTE ref (WP1 handoff);
      it resolves to the file the loop's ingest pre-step staged for this job.
    - file/legacy: the payload's ``original_path`` when it is a readable
      file, else the validated staged ``input_path``.
    """
    if input_kind in ("url", "youtube"):
        return input_path  # staged download == the original media
    payload_original = str(J.get("original_path") or "")
    if payload_original and os.path.isfile(payload_original):
        return payload_original
    return input_path


def default_stage_fn(J: dict[str, Any], dest_dir: str) -> str:
    """Default ingest staging: lazily call the public ``ingest.ingest`` API.

    Maps the amended payload contract to ingest.py's input_spec kinds
    (url -> {kind:"url", url}, youtube -> {kind:"youtube", youtube}) and
    stages into ``dest_dir`` (a per-job temp dir owned by the loop).
    ``JobErrorException`` from ingest propagates unchanged for mapping.
    """
    from . import ingest  # lazy: tests inject stage_fn and never touch network
    from .jobdirs import JobDirs

    kind = str(J.get('input_kind') or '').lower()
    ref = str(J.get('input_ref') or '')
    if kind == 'url':
        input_spec: dict[str, Any] = {'kind': 'url', 'url': ref}
    elif kind == 'youtube':
        input_spec = {'kind': 'youtube', 'youtube': ref}
    else:
        raise JobErrorException(
            JobError(
                code=JobErrorCode.VALIDATION_INPUT,
                message=f'input_kind {kind!r} requires no staging',
                detail='default_stage_fn handles url/youtube only',
            )
        )
    job_id = str(J.get('job_id') or 'job')
    result = ingest.ingest(_config_for_ingest(J), JobDirs(dest_dir), job_id, input_spec)
    ctx = result.context if isinstance(result.context, dict) else {}
    provenance = result.provenance if isinstance(result.provenance, dict) else {}
    title = str(ctx.get('title') or provenance.get('title') or '')
    description = str(ctx.get('description') or '')
    if title or description:
        J['youtube_meta'] = {'title': title, 'description': description}
    return str(result.local_path)


def _llm_detect_settings(J: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], str]:
    """Split payload ``llm_config`` into (llm section, detect_prompts, endpoint).

    Returns the detector-ready llm section (payload copy WITHOUT the nested
    ``detect_prompts`` — the descriptor prompt is handed to
    ``detector.build_system_prompt`` via a synthesized descriptor), the
    ``detect_prompts`` mapping, and the normalized endpoint (``base_url``,
    ``server`` alias accepted). Never raises: an unusable config is reported
    as an empty endpoint and turned into a job error by the caller.
    """
    llm_section = dict(J.get("llm_config") or {})
    detect_prompts = dict(llm_section.pop("detect_prompts", None) or {})
    endpoint = str(llm_section.get("base_url") or llm_section.get("server") or "").strip()
    llm_section["base_url"] = endpoint
    return llm_section, detect_prompts, endpoint


def default_detect_fn(
    J: dict[str, Any],
    rows: list[Any],
    context: str | None,
    *,
    http: Any = None,
) -> tuple[list[Any], dict[str, Any]]:
    """Default detect (WP5): payload llm_config -> chunker -> detector -> spancompiler.

    Consumes the dispatcher snapshot — ``llm_config`` (style/base_url/model/
    api_key/timeout/retries/max_chunk_tokens/prompt/context_max_chars) plus
    ``detect_prompts {descriptor_prompt, config_prompt}`` (precedence
    descriptor.detector.prompt > config.llm.prompt applied by
    ``detector.build_system_prompt``) — and ``cut_params.min_ad_seconds`` so
    detection and cutting agree on the minimum ad length. No hardcoded/demo
    LLM config: ``remove_ads=true`` reaching this function without a usable
    endpoint (missing/empty ``base_url``) is a config error and fails the job
    BEFORE any chunking or HTTP work with one flat
    ``validation.option_unsupported`` error (no meta.json, no artifacts).

    ``http`` is the LLM HTTP-client factory seam (same contract as
    ``detector.call_llm(http=...)``); production leaves it None and the real
    ``httpx`` client is built per call.
    """
    from. import chunker, detector

    llm_section, detect_prompts, endpoint = _llm_detect_settings(J)
    if not endpoint:
        raise JobErrorException(
            JobError(
                code=JobErrorCode.VALIDATION_OPTION_UNSUPPORTED,
                message=(
                    "remove_ads=true requires a configured LLM detector, but the job "
                    "payload carries no usable llm_config endpoint"
                ),
                detail=(
                    "payload llm_config is missing/empty base_url; set config.llm.base_url "
                    "(style/model/api_key) or submit with remove_ads=false"
                ),
            )
        )

    try:
        max_chunk_tokens = int(llm_section.get("max_chunk_tokens") or 6000)
    except (TypeError, ValueError):
        max_chunk_tokens = 6000
    cut_params = dict(J.get("cut_params") or {})
    # The detector consumes plain dicts; keep it Config-independent (payload only).
    config: dict[str, Any] = {
        "llm": llm_section,
        "cut": {"min_ad_seconds": cut_params.get("min_ad_seconds", 3.0)},
        "ingest": {},
    }
    descriptor: dict[str, Any] = {
        "detector": {"prompt": str(detect_prompts.get("descriptor_prompt") or "")}
    }
    windows = chunker.build_windows(rows, max_chunk_tokens=max_chunk_tokens)
    job_options = {"ad_detection": {"context": context}} if context else None
    spans, notes = detector.run_detection(
        windows,
        descriptor=descriptor,
        config=config,
        job_options=job_options,
        ingest_context=None,
        http=http,
    )
    return spans, notes


# --------------------------------------------------------------------------- #
# context resolution
# --------------------------------------------------------------------------- #

def _is_generic_filename(name: str | Path, J: dict[str, Any] | None = None) -> bool:
    """Generic-name check via payload ingest patterns, else Config defaults."""
    try:
        from .config import IngestConfig

        return IngestConfig.is_generic_name(name, _config_for_ingest(J or {}))
    except Exception:
        return False


def resolve_detect_context(J: dict[str, Any]) -> str | None:
    """priority: ad_context -> youtube_meta title+desc -> non-generic
    filename -> omit (None)."""
    ad_ctx = J.get('ad_context')
    if isinstance(ad_ctx, str) and ad_ctx.strip():
        return ad_ctx.strip()

    yt = J.get('youtube_meta')
    if isinstance(yt, dict):
        combined = f"{yt.get('title') or ''}\n{yt.get('description') or ''}".strip()
        if combined:
            return combined

    input_path = J.get('input_path')
    if input_path:
        if not _is_generic_filename(str(input_path), J):
            return Path(str(input_path)).stem
    return None


# --------------------------------------------------------------------------- #
# Error classification
# --------------------------------------------------------------------------- #


def _classify_exception(exc: BaseException) -> JobError | dict[str, Any]:
    """Map any stage exception to a flat error object."""
    if isinstance(exc, JobErrorException):
        je = exc.job_error
        code = je.code.value if isinstance(je.code, JobErrorCode) else str(je.code)
        return {"code": code, "message": str(je.message), "detail": je.detail}
    try:
        from. import detector as _det

        if isinstance(exc, _det.LLMTimeout):
            return {
                "code": JobErrorCode.DETECTOR_LLM_TIMEOUT.value,
                "message": f"LLM timed out: {exc}",
                "detail": None,
            }
        if isinstance(exc, _det.LLMUnavailable):
            return {
                "code": JobErrorCode.DETECTOR_LLM_UNAVAILABLE.value,
                "message": f"LLM endpoint unavailable: {exc}",
                "detail": None,
            }
        if isinstance(exc, _det.ParseFailed):
            return {
                "code": JobErrorCode.DETECTOR_PARSE_FAILED.value,
                "message": f"LLM response could not be parsed: {exc}",
                "detail": None,
            }
    except Exception:
        pass
    tb = traceback.format_exc()
    return {
        "code": INTERNAL_CRASH,
        "message": f"{type(exc).__name__}: {exc}",
        "detail": tb[-2000:],
    }


# --------------------------------------------------------------------------- #
# Result document ( F4): meta.json + artifact manifest
# --------------------------------------------------------------------------- #


def _elapsed_ms(start: float) -> int:
    """Wall milliseconds since ``start`` (monotonic clock)."""
    return max(0, int(round((time.monotonic() - start) * 1000)))


def _span_records(spans: Any) -> list[dict[str, Any]]:
    """JSON-safe ad spans: int t0_ms/t1_ms plus whatever else the span carries.

    Accepts spancompiler span objects and plain dicts (the detect seam lets
    callers/tests return either). Extra fields — confidence, evidence, source —
    survive because the result document IS the ad-cut record the client keeps.
    Entries without usable timestamps are skipped: the manifest must never
    break on a span the cut stage already ignored.
    """
    records: list[dict[str, Any]] = []
    for span in spans or []:
        if isinstance(span, dict):
            raw: dict[str, Any] = dict(span)
        else:
            raw = dict(getattr(span, "__dict__", None) or {})
        try:
            raw["t0_ms"] = int(raw.get("t0_ms", 0) or 0)
            raw["t1_ms"] = int(raw.get("t1_ms", 0) or 0)
        except (TypeError, ValueError):
            continue
        records.append(raw)
    return records


def _artifact_manifest(artifacts: list) -> list[dict[str, Any]]:
    """Manifest entries ``{name, path, type, bytes}`` for the written files.

    ``name`` is the basename — the only token ``/artifacts/{name}`` accepts —
    and ``path`` is job-root-relative (``artifacts/<name>``), so the document
    describes the documented layout without ever exposing absolute server
    paths through the API (the manifest is also the download whitelist).
    """
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for path, kind in artifacts:
        name = os.path.basename(str(path))
        if not name or name in seen:
            continue
        seen.add(name)
        try:
            size: Optional[int] = os.path.getsize(str(path))
        except OSError:
            size = None
        entries.append(
            {
                "name": name,
                "path": os.path.join("artifacts", name),
                "type": str(kind),
                "bytes": size,
            }
        )
    return entries


def _meta_document(
    J: dict[str, Any],
    *,
    envelope: dict[str, Any],
    spans: Any,
    notes: Any,
    timings: dict[str, Any],
    artifacts: list,
) -> dict[str, Any]:
    """Build the result document: envelope summary, ad spans, timings, manifest.

    Everything ``GET .../result`` echoes and everything the download routes
    need comes from here; per-payload secrets (descriptor paths, LLM prompts,
    the normalized WAV location) deliberately stay out of it.
    """
    model_raw = envelope.get("model")
    model: dict[str, Any] = model_raw if isinstance(model_raw, dict) else {}
    original = str(J.get("original_path") or J.get("input_path") or "")
    doc: dict[str, Any] = {
        "schema_version": META_SCHEMA_VERSION,
        "job_id": str(J.get("job_id") or envelope.get("job_id") or ""),
        "state": "succeeded",
        "model": {
            "id": model.get("id") or str(J.get("model_id") or ""),
            "family": model.get("family"),
            "variant": model.get("variant"),
        },
        "model_options": dict(J.get("model_options") or {}),
        "detected_language": envelope.get("detected_language"),
        "returned_timestamp_kind": envelope.get("returned_timestamp_kind"),
        "transcript_format": J.get("transcript_format"),
        "text": str(envelope.get("full_text") or ""),
        "counts": {
            "segments": len(envelope.get("segments") or []),
            "words": len(envelope.get("words") or []),
            "tokens": len(envelope.get("tokens") or []),
        },
        "input": {
            "kind": str(J.get("input_kind") or "file"),
            "name": os.path.basename(original) or None,
            # url/youtube: the ref IS the request, so echo it. file: the ref
            # is a server-side staged path the client never asked about, so
            # the document keeps only its basename.
            "ref": (
                None
                if str(J.get("input_kind") or "file") == "file"
                else str(J.get("input_ref") or "")
            ),
        },
        "timings": dict(timings),
        "artifacts": _artifact_manifest(artifacts),
    }
    if J.get("remove_ads"):
        # Ad-cut record: the removed spans (with confidence/evidence when the
        # detector provided them) plus the detector's notes.
        doc["ad_spans"] = _span_records(spans)
        doc["detector_notes"] = notes if isinstance(notes, dict) else {"notes": notes}
    return doc


def _meta_target(output_dir: str, job_id: str) -> Path:
    """Where meta.json belongs: the job's ``JobDirs`` meta path.

    The dispatcher pins ``output_dir`` to ``JobDirs.artifacts_dir(job_id)``,
    so the job root is its parent and ``JobDirs`` can rebuild the canonical
    ``<job_root>/meta.json`` (re-validating the job id on the way). Any other
    ``output_dir`` (legacy payload pointing at an arbitrary directory) keeps
    the document next to its artifacts.
    """
    from .jobdirs import JobDirs

    artifacts_dir = Path(output_dir).resolve()
    job_root = artifacts_dir.parent
    if artifacts_dir.name == "artifacts" and job_root.name == str(job_id):
        try:
            return JobDirs(job_root.parents[1]).meta_path(job_id)
        except (ValueError, IndexError):
            pass
    return artifacts_dir / "meta.json"


def _write_meta(J: dict[str, Any], doc: dict[str, Any]) -> Path:
    """Write the result document atomically (a partial meta.json is no result)."""
    target = _meta_target(str(J.get("output_dir") or ""), str(J.get("job_id") or ""))
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".part")
    tmp.write_text(json.dumps(doc, indent=2, default=str) + "\n", encoding="utf-8")
    os.replace(str(tmp), str(target))
    return target


# --------------------------------------------------------------------------- #
# Pipeline
# --------------------------------------------------------------------------- #


def _row_dicts(envelope: dict[str, Any]) -> list[dict[str, Any]]:
    """Finest-granularity timestamp rows from a native envelope."""
    for key in ("tokens", "words", "segments"):
        rows = envelope.get(key)
        if isinstance(rows, list) and rows:
            return [r for r in rows if isinstance(r, dict)]
    return []


def _to_transcript_rows(rows: list[dict[str, Any]]) -> list[TranscriptRow]:
    out: list[TranscriptRow] = []
    for r in rows:
        try:
            out.append(
                TranscriptRow(
                    text=str(r.get("text", "") or ""),
                    t0_ms=int(r.get("t0_ms", 0) or 0),
                    t1_ms=int(r.get("t1_ms", 0) or 0),
                    speaker=r.get("speaker"),
                )
            )
        except (TypeError, ValueError):
            continue
    return out


def _span_pairs(spans: Any) -> list[dict[str, int]]:
    pairs: list[dict[str, int]] = []
    for s in spans or []:
        t0 = getattr(s, "t0_ms", None)
        t1 = getattr(s, "t1_ms", None)
        if t0 is None and isinstance(s, dict):
            t0 = s.get("t0_ms")
            t1 = s.get("t1_ms")
        if t0 is None or t1 is None:
            continue
        pairs.append({"t0_ms": int(t0), "t1_ms": int(t1)})
    return pairs


#: Coercion rules payload ``cut_params`` -> CutParams fields (WP5: every
#: CutParams field is merged, ``format`` included; unknown payload keys stay
#: ignored and non-coercible values keep the worker default).
_CUT_PARAM_COERCIONS: dict[str, Callable[[Any], Any]] = {
    "merge_gap_ms": int,
    "margin_ms": int,
    "min_ad_seconds": float,
    "format": str,
}


def _merged_cut_params(defaults: CutParams, payload_cut_params: dict[str, Any]) -> CutParams:
    """Payload ``cut_params`` applied OVER worker-level CutParams defaults.

    This is the WP3/WP5 merge point from the WP1 handoff: the dispatcher
    ships a config.cut snapshot; the worker keeps its own defaults for keys
    the payload does not carry. Every CutParams field present in the payload
    is merged — including ``format`` (the default ad-free-audio format; the
    artifact formats actually rendered are pinned by payload ``formats``,
    into which the dispatcher has already resolved ``config.cut.format``).
    """
    overrides: dict[str, Any] = {}
    for field in dataclass_fields(CutParams):
        cast = _CUT_PARAM_COERCIONS.get(field.name)
        if cast is None or field.name not in payload_cut_params:
            continue
        value = payload_cut_params[field.name]
        if value is None or (cast is str and not str(value).strip()):
            continue  # an empty format must not clobber the default
        try:
            overrides[field.name] = cast(value)
        except (TypeError, ValueError):
            logger.warning(
                "payload cut_params.%s=%r is not coercible to %s; keeping worker default",
                field.name,
                value,
                cast.__name__,
            )
    return replace(defaults, **overrides) if overrides else defaults


@dataclass
class PipelineOutcome:
    """What a successful pipeline hands back: files + result-document inputs.

    ``artifacts`` is a list of ``(absolute path, artifact type)`` pairs —
    the type is decided by the stage that wrote the file, never guessed from
    the extension. ``meta`` is the result document (written by
    :func:`_write_meta` before the loop emits ``succeeded``).
    """

    artifacts: list
    meta: dict[str, Any]


def _run_stages(
    J: dict[str, Any],
    original_path: str,
    output_dir: str,
    progress: Callable[[str, int, int], None],
    *,
    transcribe_fn: TranscribeFn,
    detect_fn: DetectFn,
    cut: CutParams,
    cut_runner: Any,
    timings: dict[str, Any],
) -> PipelineOutcome:
    """Transcribe -> detect -> cut -> render, given resolved job paths.

    ``J["normalized_path"]`` (injected by _run_pipeline's normalize stage)
    is the ASR input the default transcribe consumes; ``original_path`` is
    the ORIGINAL staged media and the ONLY path the cut stage may feed to
    ``render_ad_free`` (pipeline contract: ad-free audio is never rendered
    from the normalized WAV). Ad-free artifacts land in ``output_dir``.
    """
    total_ms = 0

    # --- transcribe ------------------------------------------------------ #
    def progress_cb(processed: int, total: int) -> None:
        nonlocal total_ms
        if total:
            total_ms = int(total)
        progress("transcribe", processed, total_ms or int(processed))

    started = time.monotonic()
    envelope = transcribe_fn(J, dict(J.get("model_options") or {}), progress_cb)
    timings["transcribe_ms"] = _elapsed_ms(started)
    if not isinstance(envelope, dict):
        raise TypeError(f"transcribe_fn returned {type(envelope).__name__}, expected envelope dict")

    rows = _row_dicts(envelope)
    if not total_ms and rows:
        total_ms = max(int(r.get("t1_ms", 0) or 0) for r in rows)
    # audio_ms: length of what was processed (from progress total_ms or the
    # last row); model_ms: the binding's own timings, kept under one key so
    # the stage timings above stay the API-facing set.
    timings["audio_ms"] = int(total_ms or 0)
    if isinstance(envelope.get("timings"), dict):
        timings["model"] = dict(envelope["timings"])

    # --- detect (, only when remove_ads) -------------------------------- #
    spans: list[dict[str, int]] = []
    raw_spans: Any = []
    notes: Any = {}
    if J.get("remove_ads"):
        progress("detect", 0, total_ms)
        started = time.monotonic()
        context = resolve_detect_context(J)
        result = detect_fn(J, _to_transcript_rows(rows), context)
        if isinstance(result, tuple) and len(result) == 2:
            raw_spans, notes = result
        else:
            raw_spans = result
        spans = _span_pairs(raw_spans)
        timings["detect_ms"] = _elapsed_ms(started)
        progress("detect", total_ms, total_ms)

    # --- cut: ad-free audio per requested format ------------------------- #
    # ``artifacts`` entries are (path, type) pairs; the basename is the
    # artifact NAME (the one /artifacts/{name} and the manifest speak).
    artifacts: list = []
    formats = list(J.get("formats") or [])
    if formats:
        from. import cutter

        progress("cut", 0, total_ms)
        started = time.monotonic()
        basename = str(J.get("ad_free_basename") or DEFAULT_AD_FREE_BASENAME)
        for fmt in formats:
            ext = cutter.FORMAT_EXT_MAP.get(str(fmt).lower())
            if ext is None:
                raise JobErrorException(
                    JobError(
                        code=JobErrorCode.VALIDATION_OPTION_UNSUPPORTED,
                        message=f"Unsupported ad-free-audio format: {fmt}",
                        detail=f"Supported formats: {sorted(cutter.FORMAT_EXT_MAP)}",
                    )
                )
            out_path = os.path.join(output_dir, f"{basename}{ext}")
            rendered = cutter.render_ad_free(
                original_path,
                out_path,
                spans,
                cut=cut,
                fmt=str(fmt),
                runner=cut_runner,
            )
            if os.path.isfile(rendered):
                artifacts.append((os.path.abspath(rendered), ARTIFACT_TYPE_AD_FREE_AUDIO))
        timings['cut_ms'] = _elapsed_ms(started)
        progress('cut', total_ms, total_ms)

    if J.get('include_original_audio'):
        src = str(original_path or '')
        if not src or not os.path.isfile(src):
            raise JobErrorException(
                JobError(
                    code=JobErrorCode.RENDER_FAILED,
                    message='Original media is missing; cannot copy original_audio',
                    detail=f'original_path={src!r}',
                )
            )
        ext = os.path.splitext(src)[1] or '.bin'
        basename = str(J.get('original_audio_basename') or f'{J.get("job_id") or "job"}_original')
        dest = os.path.join(output_dir, f'{basename}{ext}')
        shutil.copy2(src, dest)
        if os.path.isfile(dest):
            artifacts.append((os.path.abspath(dest), ARTIFACT_TYPE_ORIGINAL_AUDIO))

    # --- render: transcript artifact ------------------------------------- #
    transcript_format = J.get("transcript_format")
    if transcript_format:
        from. import cutter

        progress("render", 0, total_ms)
        started = time.monotonic()
        base = str(
            J.get("artifacts_base")
            or os.path.join(output_dir, DEFAULT_TRANSCRIPT_BASENAME)
        )
        base_dir = os.path.dirname(base) or output_dir
        os.makedirs(base_dir, exist_ok=True)
        rendered = cutter.render_transcripts(
            envelope,
            formats=[str(transcript_format)],
            out_dir=base_dir,
        )
        target = f"{base}.{str(transcript_format).lower()}"
        for p in rendered:
            if os.path.abspath(p) != os.path.abspath(target):
                os.replace(p, target)
        if os.path.isfile(target):
            artifacts.append((os.path.abspath(target), ARTIFACT_TYPE_TRANSCRIPT))
        timings["render_ms"] = _elapsed_ms(started)
        progress("render", total_ms, total_ms)

    written = [(p, kind) for (p, kind) in artifacts if os.path.isfile(p)]
    meta = _meta_document(
        J,
        envelope=envelope,
        spans=raw_spans,
        notes=notes,
        timings=timings,
        artifacts=written,
    )
    return PipelineOutcome(artifacts=written, meta=meta)


def _run_pipeline(
    ctx: WorkerCtx,
    J: dict[str, Any],
    *,
    transcribe_fn: TranscribeFn,
    detect_fn: DetectFn,
    cut: CutParams,
    cut_runner: Any,
    stage_fn: StageFn,
    normalize_fn: NormalizeFn,
) -> list[str]:
    job_id = str(J["job_id"])
    timings: dict[str, Any] = {}

    def progress(stage: str, processed_ms: int, total_ms: int) -> None:
        ctx.evt_queue.put(
            {
                "job_id": job_id,
                "stage": stage,
                "processed_ms": int(processed_ms),
                "total_ms": int(total_ms),
            }
        )

    # --- validate staged payload ---------------------------------------- #
    # Unknown payload KEYS are ignored (forward-compat). input_kind
    # absent => legacy file payload (backward compat).
    raw_kind = J.get("input_kind")
    input_kind = str(raw_kind).lower() if raw_kind is not None else "file"
    input_ref = str(J.get("input_ref") or "")
    input_path = str(J.get("input_path") or "")
    output_dir = str(J.get("output_dir") or "")

    if input_kind not in INPUT_KINDS:
        raise JobErrorException(
            JobError(
                code=JobErrorCode.VALIDATION_INPUT,
                message=f"Unknown input_kind: {raw_kind!r}",
                detail=f"Expected one of {INPUT_KINDS}",
            )
        )
    if input_kind == "file":
        if not input_path:
            input_path = input_ref
        if not input_path or not os.path.isfile(input_path):
            raise JobErrorException(
                JobError(
                    code=JobErrorCode.INGEST_UNSUPPORTED_MEDIA,
                    message=f"staged input file not found: {input_path!r}",
                    detail="ingest must stage input_path before dispatch",
                )
            )
    elif not input_ref:
        raise JobErrorException(
            JobError(
                code=JobErrorCode.VALIDATION_INPUT,
                message=f"input_ref missing from {input_kind} job payload",
                detail=None,
            )
        )
    if not output_dir:
        raise JobErrorException(
            JobError(
                code=JobErrorCode.VALIDATION_INPUT,
                message="output_dir missing from job payload",
                detail=None,
            )
        )
    os.makedirs(output_dir, exist_ok=True)

    # --- WP1 contract keys (consumed here since WP2/WP3) ---------------- #
    # model_id/descriptor_path identify the model the loop's _ModelRuntime
    # binds before transcribe (WP2; resolution is lazy inside the closure so
    # a stage failure before ASR never touches the binding);
    # original_path keeps the ORIGINAL media addressable for the cut/render
    # stage (pipeline contract: cut never uses the normalized WAV);
    # cut_params snapshot config.cut and is merged OVER the worker-level
    # CutParams defaults below (WP3/WP5 merge point); llm_config is the
    # detect-stage snapshot (consumed by detect_fn, WP4/WP5). These
    # resolutions must never raise on legacy payloads missing the keys.
    model_id = str(J.get("model_id") or "")
    descriptor_path = str(J.get("descriptor_path") or "")
    payload_cut_params = dict(J.get("cut_params") or {})
    payload_llm_config = dict(J.get("llm_config") or {})
    if payload_cut_params:
        cut = _merged_cut_params(cut, payload_cut_params)
    logger.debug(
        "job %s payload contract: model_id=%r descriptor_path=%r "
        "cut_param_keys=%s llm_keys=%s",
        job_id,
        model_id,
        descriptor_path,
        sorted(payload_cut_params),
        sorted(payload_llm_config),
    )

    # --- ingest pre-step (url/youtube) + normalize-for-ASR (WP3) --------- #
    staged_dir: str | None = None
    norm_dir: str | None = None
    try:
        if input_kind in ("url", "youtube"):
            # ingest.py exposes no progress callback: best-effort 0/0.
            progress("ingest", 0, 0)
            staged_dir = tempfile.mkdtemp(prefix=f"ingest-{job_id}-", dir=output_dir)
            input_path = str(stage_fn(J, staged_dir))
            if not input_path or not os.path.isfile(input_path):
                raise JobErrorException(
                    JobError(
                        code=JobErrorCode.INGEST_UNSUPPORTED_MEDIA,
                        message=f"ingest produced no media file: {input_path!r}",
                        detail=f"staging {input_kind} input into {staged_dir!r}",
                    )
                )

        # ORIGINAL media for detect -> cut -> render_ad_free (never the WAV).
        # url/youtube: the payload's original_path is the REMOTE ref; it is
        # resolved to the staged download here (WP1 handoff).
        original_path = _resolve_original_for_cut(J, input_path, input_kind)

        # Normalize FOR ASR ONLY: transcribe consumes a 16 kHz mono WAV;
        # cut/render keep consuming original_path.
        if _needs_normalize(original_path):
            progress("normalize", 0, 0)
            if staged_dir is not None:
                # default_stage_fn already staged the download inside
                # JobDirs(staged_dir); normalize() reads it from there.
                norm_dest = staged_dir
            else:
                norm_dest = norm_dir = tempfile.mkdtemp(prefix=f"norm-{job_id}-", dir=output_dir)
                _stage_for_normalize(original_path, norm_dest, job_id)
            normalize_started = time.monotonic()
            normalized_path = str(normalize_fn(J, norm_dest))
            timings["normalize_ms"] = _elapsed_ms(normalize_started)
            if not normalized_path or not os.path.isfile(normalized_path):
                raise JobErrorException(
                    JobError(
                        code=JobErrorCode.INGEST_UNSUPPORTED_MEDIA,
                        message=f"normalize produced no WAV: {normalized_path!r}",
                        detail=f"normalizing {original_path!r} into {norm_dest!r}",
                    )
                )
            progress("normalize", 0, 0)
        else:
            # Already 16 kHz mono PCM WAV — it is its own normalized form.
            normalized_path = original_path

        # Ephemeral loop-internal keys (NOT dispatcher contract): the copy
        # keeps the pinned payload untouched for other consumers while stages
        # read the resolved ASR/original paths.
        J = {
            **J,
            "input_path": original_path,
            "original_path": original_path,
            "normalized_path": normalized_path,
        }

        outcome = _run_stages(
            J,
            original_path,
            output_dir,
            progress,
            transcribe_fn=transcribe_fn,
            detect_fn=detect_fn,
            cut=cut,
            cut_runner=cut_runner,
            timings=timings,
        )

        # Result document LAST, after every artifact exists: GET result and
        # the download routes read nothing but this file, so a success is
        # only announced once it is on disk.
        _write_meta(J, outcome.meta)
        return [path for (path, _kind) in outcome.artifacts]
    finally:
        if staged_dir is not None:
            shutil.rmtree(staged_dir, ignore_errors=True)
        if norm_dir is not None:
            shutil.rmtree(norm_dir, ignore_errors=True)


def _run_job(
    ctx: WorkerCtx,
    job: Any,
    *,
    transcribe_fn: TranscribeFn,
    detect_fn: DetectFn,
    cut: CutParams,
    cut_runner: Any,
    stage_fn: StageFn,
    normalize_fn: NormalizeFn,
) -> None:
    J = job if isinstance(job, dict) else None
    job_id = str((J or {}).get("job_id") or "")

    if J is None or not job_id:
        ctx.evt_queue.put(
            {
                "job_id": job_id,
                "status": "failed",
                "error": {
                    "code": JobErrorCode.VALIDATION_INPUT.value,
                    "message": "run_job command missing job dict or job_id",
                    "detail": repr(job)[:500],
                },
            }
        )
        return

    # Liveness heartbeat: keeps the supervisor's stall watchdog satisfied
    # for the whole run. Stage events stay exactly as before.
    stop_hb = threading.Event()

    def _heartbeat() -> None:
        while not stop_hb.wait(HEARTBEAT_SECONDS):
            try:
                ctx.evt_queue.put({"job_id": job_id, "type": "heartbeat"})
            except Exception:
                return  # queue gone: the supervisor is not listening anymore

    hb_thread = threading.Thread(
        target=_heartbeat, name=f"heartbeat-{job_id[:12]}", daemon=True
    )
    hb_thread.start()
    try:
        try:
            artifacts = _run_pipeline(
                ctx,
                J,
                transcribe_fn=transcribe_fn,
                detect_fn=detect_fn,
                cut=cut,
                cut_runner=cut_runner,
                stage_fn=stage_fn,
                normalize_fn=normalize_fn,
            )
        except BaseException as exc:  # noqa: BLE001 — must always emit a terminal
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            err = _classify_exception(exc)
            ctx.evt_queue.put({"job_id": job_id, "status": "failed", "error": err})
        else:
            ctx.evt_queue.put({"job_id": job_id, "status": "succeeded", "artifacts": artifacts})
    finally:
        stop_hb.set()


# --------------------------------------------------------------------------- #
# The loop
# --------------------------------------------------------------------------- #


def worker_loop(
    ctx: WorkerCtx,
    *,
    transcribe_fn: TranscribeFn | None = None,
    detect_fn: DetectFn | None = None,
    stage_fn: StageFn | None = None,
    normalize_fn: NormalizeFn | None = None,
    cut: CutParams | None = None,
    cut_runner: Any = None,
    detect_http: Callable[[], Any] | None = None,
    clock: Callable[[], float] | None = None,
    poll_interval: float = 0.1,
    model_loader: Callable[..., Any] | None = None,
    model_backend: str | None = None,
    model_device: int | None = None,
    model_keep_alive_seconds: float | None = None,
) -> None:
    """Supervisor ``worker_target``: consume cmd_queue, emit events on evt_queue.

    Returns on ``{"type": "shutdown"}`` or after
    ``ctx.worker_idle_exit_seconds`` without a command ( extended-idle
    release-and-exit; the supervisor respawns on demand).

    WP2 model residency: without an injected ``transcribe_fn`` the loop binds
    a :class:`_ModelRuntime` (payload ``descriptor_path`` -> worker
    ``load_model`` -> :func:`set_default_model`) and never runs ASR against an
    unbound model; ``model_loader`` / ``model_backend`` / ``model_device`` are
    the injection/override seams (defaults match the Config defaults; the
    worker stays Config-independent). ``model_keep_alive_seconds`` > 0 unloads
    the resident model while the loop idles; when the kwarg is omitted the
    value is read from ``ctx.model_keep_alive_seconds`` (production wiring of
    ``runtime.model_keep_alive_seconds``; 0 = disabled). Likewise
    ``model_backend`` / ``model_device`` fall back to ``ctx.model_backend`` /
    ``ctx.model_device`` (Supervisor copies ``runtime.backend`` /
    ``runtime.device``).

    WP3 normalize: without an injected ``normalize_fn``, inputs that are not
    already 16 kHz mono PCM WAVs are normalized via ``ingest.normalize`` for
    ASR; the cut/render stage always consumes the ORIGINAL staged media.

    WP5 detect: the default ``detect_fn`` consumes the payload ``llm_config``
    (endpoint/model/api_key/prompts) — no hardcoded LLM config. ``detect_http``
    is the mock seam for the detector's HTTP client factory (same contract as
    ``detector.call_llm(http=...)``; ignored when ``detect_fn`` is injected).
    """
    clock = clock or time.monotonic
    normalize_fn = normalize_fn or default_normalize_fn
    keep_alive = model_keep_alive_seconds
    if keep_alive is None:
        # Production wiring: Supervisor copies
        # runtime.model_keep_alive_seconds onto the ctx (spawn-safe int).
        keep_alive = getattr(ctx, "model_keep_alive_seconds", None)
    if not keep_alive or keep_alive <= 0:
        keep_alive = None  # 0/disabled -> unlimited residency (idle-exit bound)
    # Production wiring: Supervisor copies runtime.backend / runtime.device
    # onto the ctx. Explicit kwargs (tests) win when provided.
    if model_backend is None:
        model_backend = getattr(ctx, 'model_backend', None) or 'auto'
    if model_device is None and hasattr(ctx, 'model_device'):
        # Use ctx even when it is None (auto device). Tests that need to
        # override must pass model_device explicitly (including 0).
        model_device = ctx.model_device
    runtime = _ModelRuntime(
        backend=model_backend,
        device=model_device,
        loader=model_loader,
        keep_alive_seconds=keep_alive,
        clock=clock,
    )
    transcribe_fn = transcribe_fn or _default_transcribe_with_runtime(runtime)
    if detect_fn is None and detect_http is not None:
        def _detect_with_http(J, rows, context):  # seam: mock LLM transport
            return default_detect_fn(J, rows, context, http=detect_http)

        detect_fn = _detect_with_http
    else:
        detect_fn = detect_fn or default_detect_fn
    stage_fn = stage_fn or default_stage_fn
    cut = cut or CutParams()
    idle_raw = getattr(ctx, "worker_idle_exit_seconds", 3600)
    idle_limit = 3600 if idle_raw is None else max(0, int(idle_raw))
    last_activity = clock()

    try:
        while True:
            try:
                cmd = ctx.cmd_queue.get(timeout=poll_interval)
            except queue.Empty:
                runtime.maybe_unload_idle()
                if clock() - last_activity > idle_limit:
                    # Final re-check before the extended-idle exit: a submit
                    # may have raced in while we decided to leave. Taking it
                    # beats exiting and having the supervisor fail the job
                    # with internal.worker_lost on a queue nobody reads.
                    try:
                        cmd = ctx.cmd_queue.get_nowait()
                    except queue.Empty:
                        logger.info("worker slot=%s idle-exit after %ss ()", ctx.slot, idle_limit)
                        return
                else:
                    continue
            except Exception:
                # Queue closed/broken (supervisor tore it down): exit.
                return

            last_activity = clock()
            if not isinstance(cmd, dict):
                continue
            ctype = cmd.get("type")
            if ctype == "shutdown":
                return
            if ctype == "run_job":
                _run_job(
                    ctx,
                    cmd.get("job"),
                    transcribe_fn=transcribe_fn,
                    detect_fn=detect_fn,
                    cut=cut,
                    cut_runner=cut_runner,
                    stage_fn=stage_fn,
                    normalize_fn=normalize_fn,
                )
    finally:
        # Worker exit always releases the resident model handle.
        runtime.shutdown()
