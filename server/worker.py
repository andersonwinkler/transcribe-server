"""Worker binding adapter.

This module is the *only* place that talks to the transcribe.cpp Python
binding. It owns two contracts and nothing else:

* :func:`load_model` — construct the binding handle for a descriptor and run
  the "cross-check at first load" requirement: descriptor claims are compared
  against the binding's real probes; any mismatch is logged loudly and marks
  the model unavailable (never guessed, never raised).
* :func:`transcribe_job` — run one job on an already-loaded model and return
  the native transcribe envelope, with ``{stage, processed_ms, total_ms}``
  progress events and taxonomy errors (``model.run_failed``).
* :func:`close_model` — release the handle, idempotent.

Deliberately absent (other milestones): process supervision and queueing,
HTTP/API, ad detection. ``model_options`` arrive already validated
against the descriptor by the submit-time checks (), so this module
does **not** re-validate them — it only maps names onto binding parameters.

The binding is imported lazily inside the default loader/runner so that the
rest of the service (and the whole test suite) never touches native code.
"""

from __future__ import annotations

import dataclasses
import logging
import sys
import wave
from array import array
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from .config import Config
from .errors import JobError, JobErrorCode, JobErrorException
from .registry import ModelDescriptor, crosscheck_descriptor

logger = logging.getLogger(__name__)

__all__ = ["LoadedModel", "load_model", "transcribe_job", "close_model"]


# ============================================================================ #
# Constants (storage & model contracts)
# ============================================================================ #

#: Normalize contract: every family is fed 16 kHz mono PCM. A model
#: whose probe reports a different native rate breaks that contract.
NORMALIZE_SAMPLE_RATE_HZ = 16_000

#: Runtime features probed through ``Model.supports(feature)``.
RUNTIME_FEATURES: tuple[str, ...] = (
    "initial_prompt",
    "context_prompt",
    "instruct",
    "pnc",
    "itn",
    "diarization",
    "long_form",
    "temperature_fallback",
    "transcript_prefix",
    "vocabulary",
    "cancellation",
)

#: Descriptor capability claims that are backed by a runtime feature probe.
_CAPABILITY_FEATURES: dict[str, str] = {"pnc": "pnc", "itn": "itn"}

#: A descriptor ``model_options`` name that only makes sense if the binding
#: advertises the matching runtime feature.
_OPTION_FEATURES: dict[str, str] = {
    "pnc": "pnc",
    "itn": "itn",
    "diarize": "diarization",
    "prompt": "initial_prompt",
    "prefix": "transcript_prefix",
    "vocabulary": "vocabulary",
    "instruct": "instruct",
    "context_prompt": "context_prompt",
    "long_form": "long_form",
    "temperature_fallback": "temperature_fallback",
    "cancellation": "cancellation",
}

#: Descriptor option name -> ``Session.run(...)`` keyword.
RUN_OPTIONS: dict[str, str] = {
    "timestamps": "timestamps",
    "language": "language",
    "target_language": "target_language",
    "task": "task",
    "pnc": "pnc",
    "itn": "itn",
    "diarize": "diarize",
    "keep_special_tags": "keep_special_tags",
    "spec_k_drafts": "spec_k_drafts",
    "vocabulary": "vocabulary",
    "prompt": "prompt",
    "prefix": "prefix",
}

#: Options carried as booleans in a descriptor but tri-state in the binding.
TRI_STATE_OPTIONS: frozenset[str] = frozenset({"pnc", "itn", "diarize"})

#: Descriptor option name -> ``Model.session(...)`` keyword.
SESSION_OPTIONS: dict[str, str] = {"threads": "n_threads", "kv_type": "kv_type", "n_ctx": "n_ctx"}

#: Family-specific options that map onto a binding family extension.
#: ``beam_size`` has no binding equivalent and is dropped (logged).
FAMILY_EXTENSIONS: dict[str, str] = {"whisper": "WhisperRunOptions"}
FAMILY_OPTIONS: dict[str, dict[str, str]] = {"whisper": {"temperature": "temperature"}}

#: Row fields of the binding result payload (verified against the binding).
_ROW_FIELDS: tuple[str, ...] = (
    "text",
    "t0_ms",
    "t1_ms",
    "id",
    "p",
    "seg_index",
    "word_index",
    "first_word",
    "n_words",
    "first_token",
    "n_tokens",
    "speaker_id",
)

_TIMING_FIELDS: tuple[str, ...] = ("load_ms", "mel_ms", "encode_ms", "decode_ms")


# ============================================================================ #
# Loaded model handle
# ============================================================================ #

@dataclass
class LoadedModel:
    """A model handle plus the outcome of the descriptor cross-check.

    Attributes:
        descriptor: The descriptor this handle was loaded from.
        model: The binding handle (``transcribe_cpp.Model``) or injected fake.
        available: False when the descriptor cross-check found any mismatch; such a
            model is never run (: "model marked unavailable, never guessed").
        mismatches: Human-readable mismatch descriptions ( "worker reports").
    """

    descriptor: ModelDescriptor
    model: Any
    available: bool = True
    mismatches: list[str] = field(default_factory=list)
    _closed: bool = field(default=False, repr=False)


# ============================================================================ #
# descriptor cross-check
# ============================================================================ #

class _BindingProbe:
    """Adapter from a binding handle to the registry's ``CapabilityProbe``.

    Duck-typed on the real binding surface (verified): ``arch``,
    ``variant``, ``capabilities`` (fields ``native_sample_rate``, ``languages``,
    ``max_timestamp_kind``, ``supports_language_detect``, ``supports_translate``,
    ``supports_streaming``, ``max_audio_ms``, ``translate_target_languages``)
    and ``supports(feature)``.
    """

    def __init__(self, handle: Any) -> None:
        self._handle = handle
        self._caps: Any = getattr(handle, "capabilities", None)

    # --- registry.CapabilityProbe surface --------------------------------- #
    @property
    def arch(self) -> str:
        return str(self._handle.arch)

    @property
    def variant(self) -> str:
        return str(self._handle.variant or "")

    @property
    def native_sample_rate(self) -> int:
        return int(self._caps.native_sample_rate)

    @property
    def max_timestamp_kind(self) -> Any:  # binding Literal[none|segment|word|token]
        return str(self._caps.max_timestamp_kind)

    @property
    def supports_language_detect(self) -> bool:
        return bool(self._caps.supports_language_detect)

    @property
    def supports_translate(self) -> bool:
        return bool(self._caps.supports_translate)

    @property
    def supports_streaming(self) -> bool:
        return bool(self._caps.supports_streaming)

    @property
    def max_audio_ms(self) -> int | None:
        value = self._caps.max_audio_ms
        return None if value in (None, 0) else int(value)

    def supports(self, feature: str) -> Any:
        # Deliberately uncoerced: the sweep reports a probe that answers
        # with something other than a bool instead of guessing at it.
        return self._handle.supports(feature)

    # --- extra probes used by this module's checks --------------------- #
    @property
    def languages(self) -> tuple[str, ...]:
        return tuple(self._caps.languages or ())

    @property
    def translate_target_languages(self) -> tuple[str, ...]:
        return tuple(self._caps.translate_target_languages or ())

    @property
    def has_vad(self) -> bool:
        """VAD has no ``Feature`` literal — it is a separate session object.

        ``vad_info`` raises on models without a VAD head, so a failed read is
        read as "no VAD" rather than as a crash.
        """
        try:
            return getattr(self._handle, "vad_info", None) is not None
        except Exception:
            return False


def _probe_failure(mismatches: list[str], field_name: str, error: Exception) -> None:
    """Record a probe that could not be read (: never guess, never raise)."""
    message = f"probe failure: {field_name} unreadable ({type(error).__name__}: {error})"
    logger.warning("%s", message)
    mismatches.append(message)


def _extra_crosschecks(descriptor: ModelDescriptor, probe: _BindingProbe) -> list[str]:
    """ checks that go beyond ``registry.crosscheck_descriptor``.

    Direction convention (spec choice, matches the descriptor contract's curated menus):
    a descriptor may advertise *less* than the binding can do, but it may
    never claim something the binding does not provide. Two-sided checks
    (arch, variant, translate, diarize, streaming, max_audio_ms, auto_detect)
    already live in :func:`server.registry.crosscheck_descriptor`.
    """
    mismatches: list[str] = []
    caps = descriptor.capabilities
    langs = descriptor.languages

    # native_sample_rate: the normalize stage hard-promises 16 kHz mono ().
    try:
        rate = probe.native_sample_rate
        if rate != NORMALIZE_SAMPLE_RATE_HZ:
            mismatches.append(
                f"native_sample_rate mismatch: normalize stage feeds {NORMALIZE_SAMPLE_RATE_HZ} Hz, "
                f"probe reports {rate} Hz"
            )
    except Exception as exc:  # pragma: no cover - defensive probe guard
        _probe_failure(mismatches, "native_sample_rate", exc)

    # languages: the descriptor's selectable list must exist in the probe.
    try:
        claimed = set(langs.list)
        offered = set(probe.languages)
        missing = sorted(claimed - offered)
        if missing:
            mismatches.append(
                f"languages mismatch: descriptor lists {missing}, probe reports {sorted(offered)}"
            )
    except Exception as exc:  # pragma: no cover - defensive probe guard
        _probe_failure(mismatches, "languages", exc)

    # translate task + target-language inventory.
    try:
        targets = probe.translate_target_languages
        if langs.task_translate and not probe.supports_translate:
            mismatches.append(
                f"task_translate mismatch: descriptor claims translate task, probe reports no translate support"
            )
        if not probe.supports_translate and targets:
            mismatches.append(
                f"translate_target_languages mismatch: probe reports no translate support but targets {sorted(targets)}"
            )
    except Exception as exc:  # pragma: no cover - defensive probe guard
        _probe_failure(mismatches, "translate_target_languages", exc)

    # capability claims backed by runtime feature probes.
    for claim, feature in _CAPABILITY_FEATURES.items():
        if not getattr(caps, claim, False):
            continue
        try:
            if not probe.supports(feature):
                mismatches.append(
                    f"{claim} capability mismatch: descriptor says True, "
                    f"probe supports('{feature}') says False"
                )
        except Exception as exc:
            _probe_failure(mismatches, f"supports('{feature}')", exc)

    # a declared model_option implies the matching runtime feature.
    for option, feature in _OPTION_FEATURES.items():
        if option not in descriptor.model_options or option in _CAPABILITY_FEATURES:
            continue
        try:
            if not probe.supports(feature):
                mismatches.append(
                    f"model_option '{option}' mismatch: probe supports('{feature}') says False"
                )
        except Exception as exc:
            _probe_failure(mismatches, f"supports('{feature}')", exc)

    # VAD has no Feature literal; it is exposed as a separate session object.
    if caps.vad and not probe.has_vad:
        mismatches.append("vad capability mismatch: descriptor says True, probe exposes no vad session/info")

    # runtime feature sweep: every listed feature must be probeable.
    for feature in RUNTIME_FEATURES:
        try:
            value = probe.supports(feature)
        except Exception as exc:
            _probe_failure(mismatches, f"supports('{feature}')", exc)
            continue
        if not isinstance(value, bool):
            mismatches.append(f"probe failure: supports('{feature}') returned {type(value).__name__}, not bool")

    return mismatches


def _cross_check(descriptor: ModelDescriptor, handle: Any) -> list[str]:
    """Run the full descriptor cross-check for a freshly loaded handle.

    Returns a list of mismatch descriptions (empty == descriptor agrees).
    Never raises: a broken probe is itself reported as a mismatch.
    """
    probe = _BindingProbe(handle)
    mismatches: list[str] = []

    try:
        mismatches.extend(crosscheck_descriptor(descriptor, probe))
    except Exception as exc:
        _probe_failure(mismatches, "registry crosscheck", exc)

    mismatches.extend(_extra_crosschecks(descriptor, probe))
    return mismatches


# ============================================================================ #
# load / close
# ============================================================================ #

def _resolve_gguf_path(descriptor: ModelDescriptor, models_dir: str | Path) -> Path:
    """Resolve ``descriptor.gguf`` — same rule as ``Registry._resolve_gguf_path``."""
    gguf = Path(descriptor.gguf)
    if gguf.is_absolute():
        return gguf
    return Path(models_dir) / gguf


def _load_error(descriptor: ModelDescriptor, message: str, detail: str | None = None) -> JobErrorException:
    logger.error("model.load_failed (%s): %s", descriptor.id, message)
    return JobErrorException(
        JobError(code=JobErrorCode.MODEL_LOAD_FAILED, message=message, detail=detail)
    )


def _default_loader(
    gguf_path: Path, *, backend: str, device: int | None, descriptor: ModelDescriptor
) -> Any:
    """Construct the real binding handle (``transcribe_cpp.Model``).

    Only reached in production (or an explicit smoke run); tests inject a
    ``loader`` so no native model file is ever opened.
    """
    import transcribe_cpp as tc  # pyright: ignore[reportMissingImports]  # deferred: native library

    if not Path(gguf_path).is_file():
        raise _load_error(descriptor, f"model file missing: {gguf_path}")

    device_arg = None
    if device is not None:
        device_arg = next((d for d in tc.backends() if d.index == device), None)
        if device_arg is None:
            raise _load_error(descriptor, f"device index {device} is not available", detail=str(backend))

    return tc.Model(str(gguf_path), backend=backend, device=device_arg)


def load_model(
    descriptor: ModelDescriptor,
    config: Config | None = None,
    *,
    loader: Callable[..., Any] | None = None,
    models_dir: str | Path | None = None,
    backend: str | None = None,
    device: int | None = None,
) -> LoadedModel:
    """Load one model and cross-check it against its descriptor.

    Args:
        descriptor: Registry descriptor for the model to load.
        config: Optional service config — supplies ``models_dir`` for path
            resolution and ``runtime.backend`` / ``runtime.device`` for
            construction. A Config-independent worker (the WP2 workerloop
            model runtime) may omit it and pass the overrides below instead.
        loader: Injection seam for the binding construction, called as
            ``loader(gguf_path, backend=..., device=..., descriptor=...)``
            and expected to return a handle (or raise). Tests pass a fake.
        models_dir: Overrides ``config.models_dir`` for GGUF resolution
            (the workerloop passes the descriptor file's own directory).
        backend: Overrides ``config.runtime.backend`` (binding ``Backend``).
        device: Overrides ``config.runtime.device`` (index into
            ``transcribe_cpp.backends()``); ``None`` lets the backend choose.

    Returns:
        :class:`LoadedModel`; ``available=False`` with ``mismatches`` when the
        descriptor cross-check disagrees (logged loudly, never raised).

    Raises:
        JobErrorException: with ``model.load_failed`` when the handle cannot be
            constructed (missing file, native load error, unknown device).
    """
    if config is not None:
        if models_dir is None:
            models_dir = config.models_dir
        if backend is None:
            backend = config.runtime.backend
        if device is None:
            device = config.runtime.device
    if models_dir is None:
        models_dir = "models"
    if backend is None:
        backend = "auto"
    gguf_path = _resolve_gguf_path(descriptor, models_dir)
    build = loader or _default_loader

    try:
        handle = build(
            gguf_path,
            backend=backend,
            device=device,
            descriptor=descriptor,
        )
    except JobErrorException:
        raise
    except Exception as exc:
        raise _load_error(
            descriptor,
            f"failed to load model '{descriptor.id}': {type(exc).__name__}: {exc}",
            detail=str(gguf_path),
        ) from exc

    mismatches = _cross_check(descriptor, handle)
    if mismatches:
        #: loud log + marked unavailable.
        logger.error(
            "MODEL CROSS-CHECK FAILED for '%s' (%s): %s — model marked unavailable",
            descriptor.id,
            descriptor.family,
            "; ".join(mismatches),
        )
    else:
        logger.info("model '%s' loaded and cross-checked clean", descriptor.id)

    return LoadedModel(descriptor=descriptor, model=handle, available=not mismatches, mismatches=mismatches)


def close_model(loaded: LoadedModel) -> None:
    """Release the binding handle. Idempotent; never raises."""
    if loaded is None or loaded._closed:
        return
    loaded._closed = True
    handle = loaded.model
    close = getattr(handle, "close", None)
    if close is None:
        return
    try:
        close()
    except Exception:
        logger.warning("error closing model '%s'", loaded.descriptor.id, exc_info=True)


# ============================================================================ #
# native transcribe envelope
# ============================================================================ #

def _run_error(message: str, detail: str | None = None) -> JobErrorException:
    logger.error("model.run_failed: %s%s", message, f" ({detail})" if detail else "")
    return JobErrorException(
        JobError(code=JobErrorCode.MODEL_RUN_FAILED, message=message, detail=detail)
    )


def _to_float32(raw: bytes, sample_width: int) -> array:
    """Convert WAV PCM bytes to the float32 samples the binding expects."""
    if sample_width == 2:
        samples = array("h")
        samples.frombytes(raw)
        if sys.byteorder == "big":
            samples.byteswap()
        return array("f", (s / 32768.0 for s in samples))
    if sample_width == 4:
        samples = array("f")
        samples.frombytes(raw)
        if sys.byteorder == "big":
            samples.byteswap()
        return samples
    if sample_width == 1:
        return array("f", ((b - 128) / 128.0 for b in raw))
    raise _run_error(f"unsupported WAV sample width: {sample_width} bytes")


def _read_pcm(wav_path: str | Path) -> tuple[array, int]:
    """Read the normalized 16 kHz mono WAV as float32 PCM plus its duration.

    Blank or unreadable input is a ``model.run_failed`` error — the pipeline
    never emits a silent empty envelope ().
    """
    path = Path(wav_path)
    if not path.is_file():
        raise _run_error(f"input file missing: {path}", str(path))
    try:
        if path.stat().st_size == 0:
            raise _run_error(f"input file is empty: {path}", str(path))
    except OSError as exc:
        raise _run_error(f"cannot stat input file: {exc}", str(path)) from exc

    try:
        with wave.open(str(path), "rb") as reader:
            channels = reader.getnchannels()
            sample_width = reader.getsampwidth()
            rate = reader.getframerate()
            frames = reader.getnframes()
            raw = reader.readframes(frames)
    except Exception as exc:
        raise _run_error(f"cannot read WAV input: {type(exc).__name__}: {exc}", str(path)) from exc

    if frames == 0 or not raw:
        raise _run_error(f"input WAV contains no audio frames: {path}", str(path))
    if channels != 1:
        raise _run_error(f"expected mono WAV (normalize contract), got {channels} channels", str(path))
    if rate <= 0:
        raise _run_error(f"invalid sample rate in WAV input: {rate}", str(path))

    pcm = _to_float32(raw, sample_width)
    total_ms = int(round(frames * 1000 / rate))
    if total_ms <= 0:
        raise _run_error(f"input WAV is blank (0 ms of audio): {path}", str(path))
    return pcm, total_ms


def _emit_progress(progress: Callable[[dict[str, Any]], None] | None, processed_ms: int, total_ms: int) -> None:
    """Emit one progress event. A failing callback must not kill the job."""
    if progress is None:
        return
    try:
        progress({"stage": "transcribe", "processed_ms": int(processed_ms), "total_ms": int(total_ms)})
    except Exception:
        logger.warning("progress callback raised; continuing transcription", exc_info=True)


def _with_descriptor_defaults(
    model_options: dict[str, Any] | None, descriptor: ModelDescriptor
) -> dict[str, Any]:
    """Fill in descriptor-declared defaults for options the job omitted.

    A descriptor's ``model_options[name].default`` is the operator's statement
    of intent (e.g. ``diarize: true`` on a diarizing model); jobs that do not
    name the option explicitly receive it here. Client-provided values always
    win, including explicit ``false``/``0``.
    """
    merged = dict(model_options or {})
    for name, schema in (descriptor.model_options or {}).items():
        if name not in merged and schema.default is not None:
            merged[name] = schema.default
    return merged


def _split_options(
    model_options: dict[str, Any] | None, *, family: str
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Map descriptor option names onto binding parameters (no re-validation).

    Returns ``(run_kwargs, session_kwargs, family_kwargs)``. Options with no
    binding equivalent in the binding are logged and dropped.
    """
    run_kwargs: dict[str, Any] = {}
    session_kwargs: dict[str, Any] = {}
    family_kwargs: dict[str, Any] = {}
    family_map = FAMILY_OPTIONS.get(family, {})

    for name, value in (model_options or {}).items():
        if value is None:
            continue
        if name in TRI_STATE_OPTIONS and isinstance(value, bool):
            run_kwargs[RUN_OPTIONS[name]] = "on" if value else "off"
        elif name in RUN_OPTIONS:
            run_kwargs[RUN_OPTIONS[name]] = value
        elif name in SESSION_OPTIONS:
            session_kwargs[SESSION_OPTIONS[name]] = value
        elif name in family_map:
            family_kwargs[family_map[name]] = value
        else:
            logger.debug("option '%s' has no transcribe_cpp equivalent; not passed to the binding", name)

    return run_kwargs, session_kwargs, family_kwargs


def _family_extension(family: str, family_kwargs: dict[str, Any]) -> Any | None:
    """Build the binding family extension for family-specific options, if any."""
    if not family_kwargs:
        return None
    ext_name = FAMILY_EXTENSIONS.get(family)
    if ext_name is None:
        logger.debug("family '%s' has no binding extension; dropping options %s", family, sorted(family_kwargs))
        return None
    try:
        import transcribe_cpp as tc  # pyright: ignore[reportMissingImports]  # deferred: native library

        extension = getattr(tc, ext_name)(**family_kwargs)
    except Exception:
        logger.warning("could not build %s for options %s; dropping", ext_name, sorted(family_kwargs), exc_info=True)
        return None
    return extension


def _default_runner(
    loaded: LoadedModel, pcm: Any, run_kwargs: dict[str, Any], session_kwargs: dict[str, Any], family_kwargs: dict[str, Any]
) -> Any:
    """Run one transcription on the real binding: a session per job, closed after."""
    extension = _family_extension(loaded.descriptor.family, family_kwargs)
    if extension is not None:
        accepts = getattr(loaded.model, "accepts", None)
        if accepts is None or accepts(extension):
            run_kwargs = {**run_kwargs, "family": extension}
        else:
            logger.debug("model '%s' does not accept its family extension; options dropped", loaded.descriptor.id)

    session = loaded.model.session(**session_kwargs)
    try:
        return session.run(pcm, **run_kwargs)
    finally:
        try:
            session.close()
        except Exception:
            logger.warning("error closing session for '%s'", loaded.descriptor.id, exc_info=True)


def _row_to_dict(row: Any) -> dict[str, Any]:
    """Serialize one binding result row using its own field names ()."""
    if dataclasses.is_dataclass(row) and not isinstance(row, type):
        return dataclasses.asdict(row)
    if isinstance(row, dict):
        return dict(row)
    return {name: getattr(row, name) for name in _ROW_FIELDS if hasattr(row, name)}


def _rows(collection: Iterable[Any] | None) -> list[dict[str, Any]]:
    return [_row_to_dict(row) for row in (collection or ())]


def _timings(timings: Any) -> dict[str, Any]:
    if timings is None:
        return {name: None for name in _TIMING_FIELDS}
    if dataclasses.is_dataclass(timings) and not isinstance(timings, type):
        values = dataclasses.asdict(timings)
        return {name: values.get(name) for name in _TIMING_FIELDS}
    return {name: getattr(timings, name, None) for name in _TIMING_FIELDS}


def _build_envelope(
    job_id: str,
    loaded: LoadedModel,
    model_options: dict[str, Any] | None,
    result: Any,
) -> dict[str, Any]:
    """Assemble the native envelope from a binding result (row contract)."""
    descriptor = loaded.descriptor
    envelope: dict[str, Any] = {
        "job_id": job_id,
        "model": {
            "id": descriptor.id,
            "family": descriptor.family,
            "variant": descriptor.variant,
        },
        "model_options": dict(model_options or {}),
        "detected_language": getattr(result, "language", None),
        "returned_timestamp_kind": getattr(result, "timestamp_kind", None),
        "timings": _timings(getattr(result, "timings", None)),
        "full_text": getattr(result, "text", "") or "",
        "segments": _rows(getattr(result, "segments", None)),
        "words": _rows(getattr(result, "words", None)),
        "tokens": _rows(getattr(result, "tokens", None)),
    }

    speaker_segments = _rows(getattr(result, "speaker_segments", None))
    if speaker_segments:
        envelope["speaker_segments"] = speaker_segments

    return envelope


def transcribe_job(
    loaded: LoadedModel,
    wav_path: str | Path,
    *,
    job_id: str,
    model_options: dict[str, Any] | None,
    progress: Callable[[dict[str, Any]], None] | None = None,
    runner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Transcribe one normalized WAV and return the native envelope.

    Args:
        loaded: Handle from :func:`load_model`; must be ``available``.
        wav_path: 16 kHz mono WAV produced by the normalize stage ().
        job_id: Correlation id echoed into the envelope.
        model_options: Descriptor-validated options (validated at submit time,
            ) — mapped onto binding parameters, never re-validated here.
            Options the job omitted take the descriptor's declared ``default``
            (see :func:`_with_descriptor_defaults`); the envelope echoes the
            effective set.
        progress: Optional ``({stage, processed_ms, total_ms})`` callback
            (contract consumed by the job pipeline). The binding exposes no
            incremental progress hook anywhere on the batch path — neither
            ``Session.run`` nor ``Session.run_batch`` nor the module-level
            ``transcribe()`` helper takes one (verified by introspection;
            ``Session.stream`` is the only incremental surface and streaming
            is a v1 non-goal), so progress is emitted at start (0) and at
            completion (``processed_ms == total_ms``) — monotonically
            increasing, with ``total_ms`` measured from the input file.
        runner: Low-level injection seam around the binding call, invoked as
            ``runner(loaded, pcm, run_kwargs, session_kwargs, family_kwargs)``
            and expected to return a binding-shaped result object. Tests use a
            fake so no native class is ever constructed.

    Returns:
        The native envelope dict: ``job_id``, ``model{id,family,variant}``,
        ``model_options`` echo, ``detected_language``,
        ``returned_timestamp_kind``, ``timings``, ``full_text``,
        ``segments``/``words``/``tokens`` (and ``speaker_segments`` when the
        binding produced any).

    Raises:
        JobErrorException: ``model.load_failed`` if the model was marked
            unavailable by the descriptor cross-check; ``model.run_failed`` for blank
            or unreadable input, any binding exception (``InputTooLong``,
            ``TranscribeError`` …), or an empty result. A silent empty
            envelope is never emitted ().
    """
    if not loaded.available:
        raise JobErrorException(
            JobError(
                code=JobErrorCode.MODEL_LOAD_FAILED,
                message=f"model '{loaded.descriptor.id}' is unavailable (descriptor cross-check failed)",
                detail="; ".join(loaded.mismatches) or None,
            )
        )
    if loaded._closed:
        raise _run_error(f"model '{loaded.descriptor.id}' handle is already closed")

    pcm, total_ms = _read_pcm(wav_path)

    model_options = _with_descriptor_defaults(model_options, loaded.descriptor)
    run_kwargs, session_kwargs, family_kwargs = _split_options(
        model_options, family=loaded.descriptor.family
    )

    _emit_progress(progress, 0, total_ms)

    execute = runner or _default_runner
    try:
        result = execute(loaded, pcm, run_kwargs, session_kwargs, family_kwargs)
    except JobErrorException:
        raise
    except Exception as exc:
        raise _run_error(
            f"transcription failed for job '{job_id}' on model '{loaded.descriptor.id}': "
            f"{type(exc).__name__}: {exc}",
            detail=str(wav_path),
        ) from exc

    _emit_progress(progress, total_ms, total_ms)

    envelope = _build_envelope(job_id, loaded, model_options, result)
    if not envelope["full_text"].strip() and not (
        envelope["segments"] or envelope["words"] or envelope["tokens"]
    ):
        raise _run_error(
            f"binding returned an empty transcript for job '{job_id}'",
            detail=str(wav_path),
        )

    return envelope
