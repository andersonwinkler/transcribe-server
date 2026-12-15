"""Job API endpoints for transcribe-server.

This module provides:
- POST /api/v1/jobs - Submit a transcription job with full submit-time validation
- GET /api/v1/jobs/{job_id} - Query job status
- GET /api/v1/jobs/{job_id}/result - Get job result metadata
- GET /api/v1/jobs/{job_id}/artifacts/{name} - Download individual artifacts
- DELETE /api/v1/jobs/{job_id} - Cancel a queued/running job, or release a terminal one

All validation runs at submit time () before queueing.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal, Optional, Union

from fastapi import APIRouter, Depends, HTTPException, Request, status, UploadFile
from starlette.datastructures import (
    UploadFile as StarletteUploadFile,  # what Request.form() actually returns
)
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field, ValidationError

from .config import Config, IngestConfig
from .errors import JobError, JobErrorCode
from .jobdirs import JobDirs, validate_job_id
from .jobs import JobTable, JobState, Stage
from .registry import ModelDescriptor, Registry

logger = logging.getLogger(__name__)

# starlette renamed HTTP_413_REQUEST_ENTITY_TOO_LARGE to
# HTTP_413_CONTENT_TOO_LARGE (the old name raises a deprecation warning on
# current starlette and is gone in future versions). Prefer the new constant,
# fall back for old starlette/fastapi installs that only ship the old name.
try:
    _HTTP_413 = status.HTTP_413_CONTENT_TOO_LARGE
except AttributeError:  # pragma: no cover - old starlette only
    _HTTP_413 = status.HTTP_413_REQUEST_ENTITY_TOO_LARGE


# ============================================================================
# Request/Response schemas
# ============================================================================

class JobOptions(BaseModel):
    """Job-specific options (model-independent)."""

    remove_ads: bool = False
    outputs: list[Literal["transcript", "audio", "ad_detection", "original_audio"]] = Field(
        default_factory=lambda: ["transcript"]
    )
    timestamps: str = "segment"  # enum: none, segment, word, token
    language: Optional[str] = None
    task: Optional[str] = None
    model_options: dict[str, Any] = Field(default_factory=dict)
    topic_hints: Optional[str] = None
    content_type: Optional[str] = None
    brand_names: Optional[str] = None
    program_names: Optional[str] = None
    channel_names: Optional[str] = None
    source: Optional[str] = None
    # Artifact format selectors (optional; defaults applied at dispatch).
    transcript_format: Optional[str] = None  # json|srt|vtt|txt
    audio_format: Optional[str] = None  # flac|wav|aac|opus|mp3


class UploadInput(BaseModel):
    """File upload input."""

    filename: str
    content_type: Optional[str] = None
    size: int


class URLInput(BaseModel):
    """URL input."""

    url: str


class YouTubeInput(BaseModel):
    """YouTube input."""

    youtube: str  # URL


class JobCreateRequest(BaseModel):
    """Job creation request - JSON variant."""

    model: str = Field(..., min_length=1)
    input: Union[UploadInput, URLInput, YouTubeInput]
    job_options: JobOptions = Field(default_factory=JobOptions)


class JobCreateMultipart(BaseModel):
    """Job creation request - multipart/form-data variant."""

    model: str = Field(..., min_length=1)
    outputs: Optional[str] = None  # comma-separated or repeated field
    remove_ads: bool = False
    timestamps: str = "segment"
    language: Optional[str] = None
    task: Optional[str] = None
    model_options: Optional[str] = None  # JSON string
    topic_hints: Optional[str] = None
    content_type: Optional[str] = None
    brand_names: Optional[str] = None
    program_names: Optional[str] = None
    channel_names: Optional[str] = None
    source: Optional[str] = None
    transcript_format: Optional[str] = None
    audio_format: Optional[str] = None


class JobCreateResponse(BaseModel):
    """Response after job creation."""

    job_id: str


# ============================================================================
# Validation helpers
# ============================================================================

def _safe_part_name(name: str | None) -> str:
    """Sanitize a client-supplied file name to a safe single path part.

    Strips path components and rejects the pure dot components: pathlib
    says Path("..").name == ".." (a directory component), and Path(".")
    and empty names address nothing — all of those would aim the spool at
    the input DIRECTORY itself. Returns "" when nothing safe remains;
    callers must reject.
    """
    stripped = (name or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    if stripped in (".", ".."):
        return ""
    return stripped


OUTPUTS_ALLOWED = {"transcript", "audio", "ad_detection", "original_audio"}

# job_options context fields: free-text provenance hints, str-only.
# (remove_ads/outputs/timestamps/... are validated elsewhere, not here.)
CONTEXT_FIELDS = (
    "topic_hints",
    "content_type",
    "brand_names",
    "program_names",
    "channel_names",
    "source",
)


def context_subset(options: dict[str, Any]) -> dict[str, Any]:
    """Extract the validated context fields (unset/None values skipped)."""
    return {
        key: value
        for key, value in options.items()
        if key in CONTEXT_FIELDS and value is not None
    }

# Valid timestamp kinds
TIMESTAMP_KINDS = ["none", "segment", "word", "token"]

# Input kind validation
URL_PATTERN = re.compile(r"^https?://")
YOUTUBE_PATTERN = re.compile(
    r"^(https?://)?(www\.)?(youtube\.com|youtu\.be)/", re.IGNORECASE
)


def validate_input_sources(
    has_file: bool, has_url: bool, has_youtube: bool
) -> tuple[bool, str]:
    """Validate that exactly one input source is provided.

    Args:
        has_file: Whether a file upload is present.
        has_url: Whether a URL input is present.
        has_youtube: Whether a YouTube input is present.

    Returns:
        (is_valid, error_message) where is_valid is False on error.
    """
    count = sum([has_file, has_url, has_youtube])

    if count == 0:
        return False, "validation.input: exactly one input source required"
    elif count > 1:
        return False, "validation.input: multiple input sources provided"

    return True, ""


def validate_url(url: str) -> tuple[bool, str]:
    """Validate a URL format.

    Args:
        url: URL to validate.

    Returns:
        (is_valid, error_message).
    """
    if not url or not URL_PATTERN.match(url):
        return False, f"validation.input: invalid URL '{url}'"

    return True, ""


def validate_timestamps_option(
    descriptor: ModelDescriptor,
    timestamps: str,
    outputs: list[str],
    transcript_format: str | None = None,
) -> tuple[bool, str]:
    """Validate timestamps option against model capabilities ( F10).

    The requested kind must be BOTH globally known AND advertised by the
    descriptor (``capabilities.timestamp_kinds``) — a word-timestamp request
    against a segment-only model is a guaranteed bad run, not a silent
    downgrade.

    ``srt``/``vtt`` require timestamps only when the *requested*
    ``transcript_format`` is one of those (not merely because the
    descriptor advertises them as available).

    Args:
        descriptor: Model descriptor.
        timestamps: Requested timestamp kind.
        outputs: List of requested outputs.
        transcript_format: Requested transcript artifact format, or None
            to use the default (``json``).

    Returns:
        (is_valid, error_message).
    """
    if timestamps not in TIMESTAMP_KINDS:
        return (
            False,
            f"validation.option_unsupported: invalid timestamps '{timestamps}'",
        )

    supported_kinds = list(descriptor.capabilities.timestamp_kinds or [])
    if supported_kinds and timestamps not in supported_kinds:
        return (
            False,
            f"validation.option_unsupported: timestamps '{timestamps}' not "
            f"supported by model '{descriptor.id}' "
            f"(supported: {', '.join(supported_kinds)})",
        )

    if "transcript" in outputs:
        fmt = (transcript_format or "json").lower()
        if fmt in ("srt", "vtt") and timestamps == "none":
            return False, (
                "validation.option_unsupported: srt/vtt transcript formats "
                "require timestamps"
            )

    return True, ""


AUDIO_FORMATS_ALLOWED = frozenset({"flac", "wav", "aac", "opus", "mp3"})


def validate_transcript_format(
    descriptor: ModelDescriptor, outputs: list[str], transcript_format: str | None
) -> tuple[bool, str]:
    """Validate transcript_format against the descriptor when transcript is requested."""
    if "transcript" not in outputs:
        return True, ""
    fmt = (transcript_format or "json").lower()
    supported = [f.lower() for f in (descriptor.transcript_formats or [])]
    if supported and fmt not in supported:
        return (
            False,
            f"validation.option_unsupported: transcript_format '{fmt}' not "
            f"supported by model '{descriptor.id}' "
            f"(supported: {', '.join(supported)})",
        )
    return True, ""


def validate_audio_format(
    outputs: list[str], audio_format: str | None
) -> tuple[bool, str]:
    """Validate audio_format when an audio output is requested."""
    if 'audio' not in outputs:
        return True, ''
    if audio_format is None or audio_format == "":
        return True, ""
    fmt = audio_format.lower()
    if fmt not in AUDIO_FORMATS_ALLOWED:
        return (
            False,
            f"validation.option_unsupported: audio_format '{audio_format}' "
            f"(allowed: {', '.join(sorted(AUDIO_FORMATS_ALLOWED))})",
        )
    return True, ""


def validate_task_language(
    descriptor: ModelDescriptor, task: Optional[str], language: Optional[str]
) -> tuple[bool, str]:
    """Validate task/language against descriptor capabilities ( F10).

    - ``task='translate'`` requires ``capabilities.translate`` OR
      ``languages.task_translate`` (mirrors registry.option_menu).
    - a concrete ``language`` must appear in ``languages.list`` when the
      descriptor advertises one; ``language='auto'`` additionally requires
      ``languages.auto_detect``.

    Returns:
        (is_valid, error_message) with all problems joined.
    """
    problems: list[str] = []

    if task == "translate":
        langs = descriptor.languages
        if not (descriptor.capabilities.translate or langs.task_translate):
            problems.append(
                f"task 'translate' not supported by model '{descriptor.id}'"
            )

    if language:
        langs = descriptor.languages
        if langs.list and language not in langs.list:
            problems.append(
                f"language '{language}' not supported by model "
                f"'{descriptor.id}' (supported: {', '.join(langs.list)})"
            )
        elif language == "auto" and not langs.auto_detect:
            problems.append(
                f"language 'auto' not supported by model '{descriptor.id}'"
            )

    if problems:
        return False, "validation.option_unsupported: " + "; ".join(problems)
    return True, ""


#: Shared, stateless Registry used as the SINGLE source of truth for
#: submit-time model-option validation: Registry.option_menu is the exact
#: vocabulary GET /models advertises, so validation can never drift from the
#: advertised menu (option names, enum values, int ranges).
_OPTION_REGISTRY = Registry()


def validate_model_options(
    descriptor: ModelDescriptor, model_options: dict[str, Any]
) -> tuple[bool, str]:
    """Validate model options through the registry's menu-based validator.

    Delegates to ``Registry.validate_model_options`` (derived menu entries —
    timestamps/language/task/threads — plus the descriptor's declared
    ``model_options``; unknown names, enum violations and int range
    violations are reported there). This replaces the old second, hand-rolled
    copy of the same checks.

    Args:
        descriptor: Model descriptor.
        model_options: Provided model options.

    Returns:
        (is_valid, error_message) where error_message lists all problems;
        the ``validation.option_unsupported`` prefix is the jobapi 4xx wire
        contract and stays.
    """
    problems = _OPTION_REGISTRY.validate_model_options(descriptor, model_options)
    if problems:
        return False, f"validation.option_unsupported: {'; '.join(problems)}"

    return True, ""


def validate_outputs(outputs: list[str]) -> tuple[bool, str]:
    """Validate outputs against allowed values.

    Args:
        outputs: List of requested outputs.

    Returns:
        (is_valid, error_message).
    """
    # Check each output
    for output in outputs:
        if output not in OUTPUTS_ALLOWED:
            return (
                False,
                f"validation.input: invalid output '{output}', allowed: {', '.join(sorted(OUTPUTS_ALLOWED))}",
            )

    # ad_detection requires transcript
    if "ad_detection" in outputs:
        if "transcript" not in outputs:
            return False, "validation.input: ad_detection requires transcript output"

    return True, ""


def validate_ad_detection_output(outputs: list[str], remove_ads: bool) -> tuple[bool, str]:
    """``ad_detection`` as an output requires ``remove_ads=true``.

    Detection only ever runs under ``remove_ads``; accepting the output
    without it promised an artifact the pipeline could never produce (the
    job silently delivered fewer artifacts than requested).
    """
    if "ad_detection" in outputs and not remove_ads:
        return False, (
            "validation.input: output 'ad_detection' requires remove_ads=true"
        )
    return True, ""


def validate_remove_ads(
    descriptor: ModelDescriptor, config: Config, remove_ads: bool
) -> tuple[bool, str]:
    """Validate remove_ads configuration.

    Args:
        descriptor: Model descriptor with detector.prompt.
        config: Server config with llm.prompt fallback.
        remove_ads: Whether remove_ads is requested.

    Returns:
        (is_valid, error_message).
    """
    if not remove_ads:
        return True, ''

    base_url = ''
    llm = getattr(config, 'llm', None)
    if llm is not None:
        base_url = str(getattr(llm, 'base_url', '') or '')
    if not base_url.strip():
        return (
            False,
            'validation.option_unsupported: remove_ads=true requires a configured LLM detector',
        )

    if descriptor.detector and descriptor.detector.prompt:
        return True, ''

    if llm is not None and getattr(llm, 'prompt', ''):
        return True, ''

    return False, 'validation.input: remove_ads enabled but no ad detector prompt available'


def validate_context_fields(
    context_data: dict[str, Any],
) -> tuple[bool, str]:
    """Validate context fields types.

    Args:
        context_data: Context data dictionary.

    Returns:
        (is_valid, error_message).
    """
    # All context fields should be str or list[str]
    for key, value in context_data.items():
        if isinstance(value, str):
            continue
        elif isinstance(value, list):
            if not all(isinstance(v, str) for v in value):
                return (
                    False,
                    f"validation.input: context field '{key}' must be string or list of strings",
                )
        else:
            return (
                False,
                f"validation.input: context field '{key}' must be string or list of strings, got {type(value).__name__}",
            )

    return True, ""


def parse_job_options(
    job_options_json: str | None,
    outputs_json: str | None,
) -> tuple[JobOptions, list[str] | None]:
    """Parse job options from JSON string or multipart fields.

    Args:
        job_options_json: JSON string of model_options.
        outputs_json: Comma-separated list of outputs.

    Returns:
        (JobOptions instance, list of outputs or None).
    """
    options = JobOptions()

    # Parse outputs
    if outputs_json:
        if "," in outputs_json:
            outputs = [o.strip() for o in outputs_json.split(",") if o.strip()]
        else:
            outputs = [outputs_json.strip()]
        options.outputs = outputs
    else:
        options.outputs = ["transcript"]  # default

    # Parse model_options JSON
    if job_options_json:
        try:
            options.model_options = json.loads(job_options_json)
        except json.JSONDecodeError as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "error": {
                        "code": "validation.input",
                        "message": f"Invalid model_options JSON: {e}",
                        "detail": None,
                    }
                },
            ) from e

    return options, options.outputs


# ============================================================================
# Router
# ============================================================================

def _get_job_dirs(request: Request) -> JobDirs:
    """Return the app-wide JobDirs (wired by create_app onto app.state)."""
    return request.app.state.job_dirs


def _get_job_table(request: Request) -> JobTable:
    """Return the app-wide JobTable (wired by create_app onto app.state)."""
    return request.app.state.job_table


def _deferred_rewipe(job_dirs: JobDirs, job_id: str) -> None:
    """Best-effort second wipe for a cancelled job (orphan-dir backstop).

    Runs via call_later AFTER the DELETE response. wipe() is idempotent and
    validates the job id, so this can never touch anything but this job's
    directory; any failure (already gone, permissions) is logged and dropped.
    """
    try:
        job_dirs.wipe(job_id)
    except Exception:  # pragma: no cover - backstop must never raise in the loop
        logger.debug("deferred re-wipe failed for job %s", job_id, exc_info=True)


def _enqueue_if_dispatching(request: Request, job: Any) -> None:
    """Hand a freshly-created store record to the app's Dispatcher.

    Called after record creation + input staging have succeeded. With no
    supervisor injected, app.state.dispatcher is None and this is a no-op
    (existing callers/tests unaffected). enqueue() only queues in memory
    (the dispatch loop performs the actual submit), so this never delays
    the 202; any error is logged and swallowed — response semantics stay
    '202 once the record exists'. JobTable is process-local: a lost enqueue
    is not recovered after a real process restart (reconcile_on_start only
    sees whatever is still in the in-memory table).
    """
    dispatcher = getattr(request.app.state, "dispatcher", None)
    if dispatcher is None:
        return
    try:
        dispatcher.enqueue(job.model_dump())
    except Exception:  # pragma: no cover - dispatch must not fail the 202
        logger.exception(
            "dispatcher.enqueue failed for job %s", getattr(job, "id", "?")
        )


router = APIRouter(prefix="/api/v1/jobs", tags=["jobs"])


@router.post(
    "",
    response_model=JobCreateResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def create_job(request: Request) -> JobCreateResponse:
    """Create a new transcription job.

    Accepts multipart/form-data (file upload) or application/json.

    Args:
        request: FastAPI request.
        config: Server config.
        registry: Model registry.
        job_table: JobTable instance (created from config if None).
        job_dirs: JobDirs instance (created from config if None).
        file: Uploaded file (for multipart).
        form_data: Form data (for multipart).

    Returns:
        JobCreateResponse with job_id.

    Raises:
        HTTPException with 401 if not authenticated.
        HTTPException with 400 for validation failures.
        HTTPException with 413 if file exceeds max_upload_bytes.
        HTTPException with 500 if job creation fails.
    """
    # Get auth result from request state (set by auth dependency)
    if not hasattr(request.state, "key_label"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "error": {
                    "code": "auth.invalid_key",
                    "message": "Missing or invalid Authorization header",
                    "detail": None,
                }
            },
        )

    key_label = request.state.key_label

    # App-wide state (wired by create_app)
    config: Config = request.app.state.config
    registry = request.app.state.registry
    job_table: JobTable = request.app.state.job_table
    job_dirs: JobDirs = request.app.state.job_dirs

    # Determine request type (multipart/form-data vs JSON)
    content_type = request.headers.get("content-type", "").lower()

    if (
        "multipart/form-data" in content_type
        or "application/x-www-form-urlencoded" in content_type
    ):
        # Form request: audio `file` part + flat option fields
        form = await request.form()
        uploaded = form.get("file")
        if not isinstance(uploaded, StarletteUploadFile):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "error": {
                        "code": "validation.input",
                        "message": "Form submit requires a 'file' part",
                        "detail": None,
                    }
                },
            )
        scalars = {
            key: value
            for key, value in form.items()
            if not isinstance(value, StarletteUploadFile)
        }
        # A multipart submit's input source is the `file` part; url/youtube
        # form fields would make it a second source ( exactly one).
        extra_sources = sorted(
            key for key in ("url", "youtube") if scalars.get(key)
        )
        if extra_sources:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "error": {
                        "code": "validation.input",
                        "message": (
                            "Multiple input sources: file upload cannot be "
                            "combined with " + ", ".join(extra_sources)
                        ),
                        "detail": None,
                    }
                },
            )
        try:
            form_data = JobCreateMultipart(**scalars)
        except (ValidationError, ValueError, TypeError) as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "error": {
                        "code": "validation.input",
                        "message": f"Invalid form fields: {e}",
                        "detail": None,
                    }
                },
            ) from e

        return await _handle_multipart_create(
            request=request,
            config=config,
            registry=registry,
            job_table=job_table,
            job_dirs=job_dirs,
            file=uploaded,
            form_data=form_data,
            key_label=key_label,
        )
    else:
        # JSON request
        try:
            body = await request.json()
        except (json.JSONDecodeError, ValueError) as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "error": {
                        "code": "validation.input",
                        "message": f"Invalid JSON: {e}",
                        "detail": None,
                    }
                },
            ) from e

        if not isinstance(body, dict):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "error": {
                        "code": "validation.input",
                        "message": "JSON body must be an object",
                        "detail": None,
                    }
                },
            )

        return await _handle_json_create(
            request=request,
            config=config,
            registry=registry,
            job_table=job_table,
            job_dirs=job_dirs,
            body=body,
            key_label=key_label,
        )


async def _handle_multipart_create(
    request: Request,
    config: Config,
    registry: Any,
    job_table: JobTable,
    job_dirs: JobDirs,
    file: UploadFile,
    form_data: JobCreateMultipart,
    key_label: str,
) -> JobCreateResponse:
    """Handle multipart/form-data job creation.

    Args:
        request: FastAPI request.
        config: Server config.
        registry: Model registry.
        job_table: JobTable instance.
        job_dirs: JobDirs instance.
        file: Uploaded file.
        form_data: Form data.
        key_label: Authentication key label.

    Returns:
        JobCreateResponse with job_id.
    """
    # Parse form data
    options, outputs = parse_job_options(form_data.model_options, form_data.outputs)

    # Validate model
    model_desc = registry.by_id(form_data.model)
    if model_desc is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "validation.model_unknown",
                    "message": f"Model '{form_data.model}' not found",
                    "detail": None,
                }
            },
        )

    # Mark model as unavailable if excluded
    if model_desc not in registry.available:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "validation.model_unknown",
                    "message": f"Model '{form_data.model}' is unavailable",
                    "detail": "Model descriptor exists but is excluded",
                }
            },
        )

    mo_ok, mo_err = validate_model_options(model_desc, options.model_options)
    if not mo_ok:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                'error': {
                    'code': 'validation.option_unsupported',
                    'message': mo_err,
                    'detail': None,
                }
            },
        )

    # Validate inputs
    has_file = file is not None
    has_url = False
    has_youtube = False

    if not has_file:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "validation.input",
                    "message": "File upload is required",
                    "detail": None,
                }
            },
        )

    # Validate file size ( F14).
    #
    # The declared part size is only a fast-path hint: it can be absent
    # (chunked encoding, some clients) or smaller than the real body. The
    # cap is therefore re-enforced against the REAL bytes while the body is
    # streamed to disk in chunks — an over-cap upload is cut off mid-body
    # with 413 instead of being buffered whole (OOM / 500) or trusted.
    _UPLOAD_CHUNK = 1024 * 1024

    def _too_large() -> HTTPException:
        return HTTPException(
            status_code=_HTTP_413,
            detail={
                "error": {
                    "code": "ingest.too_large",
                    "message": "File exceeds maximum upload size",
                    "detail": None,
                }
            },
        )

    if file.size is not None and file.size > config.runtime.max_upload_bytes:
        raise _too_large()

    # Sanitize the client filename ONCE and use the same value everywhere:
    # path parts are stripped and a pure-dot/empty residue ("", ".", "..")
    # is REJECTED AT SUBMIT, before the job directory is even created.
    # Previously the spec recorded "unknown" while the bytes were spooled
    # as "upload" (an empty name guaranteed a doomed job), and "."/".."
    # aimed the spool at the input DIRECTORY (a 500).
    safe_filename = _safe_part_name(file.filename)
    if not safe_filename:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "validation.input",
                    "message": "the 'file' part must carry a non-empty filename",
                    "detail": None,
                }
            },
        )

    # Prepare normalized job specification (real size recorded after spool)
    input_spec = {
        "kind": "upload",
        "filename": safe_filename,
        "content_type": file.content_type,
        "size": file.size,
    }

    transcript_format = form_data.transcript_format
    audio_format = form_data.audio_format

    job_options = {
        "remove_ads": form_data.remove_ads,
        "outputs": outputs,
        "timestamps": form_data.timestamps,
        "language": form_data.language,
        "task": form_data.task,
        "model_options": options.model_options,
        "topic_hints": form_data.topic_hints,
        "content_type": form_data.content_type,
        "brand_names": form_data.brand_names,
        "program_names": form_data.program_names,
        "channel_names": form_data.channel_names,
        "source": form_data.source,
        "transcript_format": transcript_format,
        "audio_format": audio_format,
    }

    # Additional validation
    if not validate_outputs(outputs)[0]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "validation.input",
                    "message": "Invalid outputs",
                    "detail": None,
                }
            },
        )

    ad_out_ok, ad_out_err = validate_ad_detection_output(
        outputs, bool(form_data.remove_ads)
    )
    if not ad_out_ok:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "validation.input",
                    "message": ad_out_err,
                    "detail": None,
                }
            },
        )

    ts_ok, ts_err = validate_timestamps_option(
        model_desc, form_data.timestamps, outputs, transcript_format
    )
    if not ts_ok:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "validation.option_unsupported",
                    "message": ts_err,
                    "detail": None,
                }
            },
        )

    tf_ok, tf_err = validate_transcript_format(
        model_desc, outputs, transcript_format
    )
    if not tf_ok:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "validation.option_unsupported",
                    "message": tf_err,
                    "detail": None,
                }
            },
        )

    af_ok, af_err = validate_audio_format(outputs, audio_format)
    if not af_ok:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "validation.option_unsupported",
                    "message": af_err,
                    "detail": None,
                }
            },
        )

    if not validate_task_language(
        model_desc, form_data.task, form_data.language
    )[0]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "validation.option_unsupported",
                    "message": validate_task_language(
                        model_desc, form_data.task, form_data.language
                    )[1],
                    "detail": None,
                }
            },
        )

    ads_ok, ads_err = validate_remove_ads(model_desc, config, form_data.remove_ads)
    if not ads_ok:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                'error': {
                    'code': (
                        'validation.option_unsupported'
                        if 'option_unsupported' in ads_err
                        else 'validation.input'
                    ),
                    'message': ads_err,
                    'detail': None,
                }
            },
        )

    if not validate_context_fields(context_subset(job_options))[0]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "validation.input",
                    "message": "Invalid context field types",
                    "detail": None,
                }
            },
        )

    # Create job, then materialize its directory (only after all validation
    # has passed, so rejected submits leave no orphan dirs)
    try:
        job = job_table.create(
            input_spec=input_spec,
            model_id=form_data.model,
            model_options=options.model_options,
            job_options=job_options,
            key_label=key_label,
        )
        job_id = job.id

        # Create jobs/<id>/{input,artifacts} and spool the upload in
        # chunks, enforcing max_upload_bytes against REAL bytes streamed
        # ( F14). On overflow: drop the spooled file, wipe + release the
        # job record, and answer 413 — never a whole-body buffer.
        job_dirs.ensure(job_id)
        input_path = job_dirs.input_dir(job_id)
        filename = safe_filename
        staged = input_path / filename
        total = 0
        try:
            with open(staged, "wb") as f:
                await file.seek(0)
                while True:
                    chunk = await file.read(_UPLOAD_CHUNK)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > config.runtime.max_upload_bytes:
                        raise _too_large()
                    f.write(chunk)
        except HTTPException:
            try:
                staged.unlink(missing_ok=True)
            except OSError:
                pass
            job_table.release(job_id)
            raise
        # Record the true byte count (the declared size may have been None).
        job.input_spec["size"] = total

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={
                "error": {
                    "code": "internal.server_error",
                    "message": f"Job creation failed: {e}",
                    "detail": None,
                }
            },
        ) from e

    _enqueue_if_dispatching(request, job)

    return JobCreateResponse(job_id=job_id)


async def _handle_json_create(
    request: Request,
    config: Config,
    registry: Any,
    job_table: JobTable,
    job_dirs: JobDirs,
    body: dict[str, Any],
    key_label: str,
) -> JobCreateResponse:
    """Handle JSON job creation.

    Args:
        request: FastAPI request.
        config: Server config.
        registry: Model registry.
        job_table: JobTable instance.
        job_dirs: JobDirs instance.
        body: JSON body.
        key_label: Authentication key label.

    Returns:
        JobCreateResponse with job_id.
    """
    # Extract model
    model = body.get("model")
    if not model:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "validation.input",
                    "message": "Model is required",
                    "detail": None,
                }
            },
        )

    # Validate model
    model_desc = registry.by_id(model)
    if model_desc is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "validation.model_unknown",
                    "message": f"Model '{model}' not found",
                    "detail": None,
                }
            },
        )

    if model_desc not in registry.available:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "validation.model_unknown",
                    "message": f"Model '{model}' is unavailable",
                    "detail": "Model descriptor exists but is excluded",
                }
            },
        )

    # Extract input
    input_data = body.get("input")
    if not input_data:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "validation.input",
                    "message": "Input is required",
                    "detail": None,
                }
            },
        )

    input_kind = input_data.get("kind")
    if not input_kind:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "validation.input",
                    "message": "Input kind is required",
                    "detail": None,
                }
            },
        )

    # Validate input kind
    has_file = False
    has_url = False
    has_youtube = False

    if input_kind == "upload":
        #  F13: a JSON body can never carry audio bytes — the upload
        # contract stages bytes only through multipart/form-data. Accepting
        # this produced jobs whose input file never existed (worker died at
        # ingest); reject at submit with 400, naming the right route.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "validation.input",
                    "message": (
                        "input.kind='upload' requires a multipart/form-data "
                        "submit with a 'file' part; JSON submissions cannot "
                        "carry audio bytes"
                    ),
                    "detail": None,
                }
            },
        )

    if input_kind == "url":
        has_url = True
        url = input_data.get("url", "")
        if not url:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "error": {
                        "code": "validation.input",
                        "message": "URL is required",
                        "detail": None,
                    }
                },
            )

        # Validate URL format
        if not validate_url(url)[0]:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "error": {
                        "code": "validation.input",
                        "message": validate_url(url)[1],
                        "detail": None,
                    }
                },
            )

        input_spec = {
            "kind": "url",
            "url": url,
        }

    elif input_kind == "youtube":
        has_youtube = True
        youtube = input_data.get("youtube", "")
        if not youtube:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "error": {
                        "code": "validation.input",
                        "message": "YouTube URL is required",
                        "detail": None,
                    }
                },
            )

        # Validate YouTube URL
        if not YOUTUBE_PATTERN.match(youtube):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "error": {
                        "code": "validation.input",
                        "message": "Invalid YouTube URL",
                        "detail": None,
                    }
                },
            )

        input_spec = {
            "kind": "youtube",
            "youtube": youtube,
        }

    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "validation.input",
                    "message": f"Invalid input kind '{input_kind}', expected upload, url, or youtube",
                    "detail": None,
                }
            },
        )

    # Validate exactly one input source
    is_valid, error_msg = validate_input_sources(has_file, has_url, has_youtube)
    if not is_valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "validation.input",
                    "message": error_msg,
                    "detail": None,
                }
            },
        )

    # Parse job options
    job_options_dict = body.get("job_options", {})
    if not isinstance(job_options_dict, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "validation.input",
                    "message": "job_options must be an object",
                    "detail": None,
                }
            },
        )

    try:
        options = JobOptions(**job_options_dict)
    except (ValidationError, TypeError) as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "validation.input",
                    "message": f"Invalid job_options: {e}",
                    "detail": None,
                }
            },
        ) from e

    # Validate outputs
    if not validate_outputs(options.outputs)[0]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "validation.input",
                    "message": "Invalid outputs",
                    "detail": None,
                }
            },
        )

    ad_out_ok, ad_out_err = validate_ad_detection_output(
        options.outputs, options.remove_ads
    )
    if not ad_out_ok:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "validation.input",
                    "message": ad_out_err,
                    "detail": None,
                }
            },
        )

    mo_ok, mo_err = validate_model_options(model_desc, options.model_options)
    if not mo_ok:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                'error': {
                    'code': 'validation.option_unsupported',
                    'message': mo_err,
                    'detail': None,
                }
            },
        )

    # Validate timestamps option
    ts_ok, ts_err = validate_timestamps_option(
        model_desc,
        options.timestamps,
        options.outputs,
        options.transcript_format,
    )
    if not ts_ok:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "validation.option_unsupported",
                    "message": ts_err,
                    "detail": None,
                }
            },
        )

    tf_ok, tf_err = validate_transcript_format(
        model_desc, options.outputs, options.transcript_format
    )
    if not tf_ok:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "validation.option_unsupported",
                    "message": tf_err,
                    "detail": None,
                }
            },
        )

    af_ok, af_err = validate_audio_format(options.outputs, options.audio_format)
    if not af_ok:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "validation.option_unsupported",
                    "message": af_err,
                    "detail": None,
                }
            },
        )

    # Validate task/language against descriptor capabilities (
    ok, err = validate_task_language(model_desc, options.task, options.language)
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "validation.option_unsupported",
                    "message": err,
                    "detail": None,
                }
            },
        )

    ads_ok, ads_err = validate_remove_ads(model_desc, config, options.remove_ads)
    if not ads_ok:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                'error': {
                    'code': (
                        'validation.option_unsupported'
                        if 'option_unsupported' in ads_err
                        else 'validation.input'
                    ),
                    'message': ads_err,
                    'detail': None,
                }
            },
        )

    # Validate context fields
    if not validate_context_fields(context_subset(job_options_dict))[0]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "validation.input",
                    "message": "Invalid context field types",
                    "detail": None,
                }
            },
        )

    # Create job, then materialize its directory (only after all validation
    # has passed, so rejected submits leave no orphan dirs)
    try:
        job = job_table.create(
            input_spec=input_spec,
            model_id=model,
            model_options=options.model_options,
            job_options=job_options_dict,
            key_label=key_label,
        )
        job_id = job.id
        job_dirs.ensure(job_id)

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={
                "error": {
                    "code": "internal.server_error",
                    "message": f"Job creation failed: {e}",
                    "detail": None,
                }
            },
        ) from e

    _enqueue_if_dispatching(request, job)

    return JobCreateResponse(job_id=job_id)


@router.get("/{job_id}")
async def get_job(job_id: str, job_table: Optional[JobTable] = Depends(_get_job_table)) -> dict[str, Any]:
    """Get job status.

    Args:
        job_id: Job ID.
        job_table: JobTable instance (created from config if None).

    Returns:
        Job status dict.

    Raises:
        HTTPException with 404 if job not found.
        HTTPException with 410 if job expired.
    """
    if job_table is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={
                "error": {
                    "code": "internal.server_error",
                    "message": "JobTable not provided",
                    "detail": None,
                }
            },
        )

    # Get job status
    try:
        status_dict = job_table.get_status_dict(job_id)
    except KeyError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "error": {
                    "code": "job.unknown",
                    "message": f"Job {job_id} not found",
                    "detail": None,
                }
            },
        )

    # Check for expired job
    if status_dict["state"] == "expired":
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail={
                "error": {
                    "code": "job.expired",
                    "message": "Job expired",
                    "detail": None,
                }
            },
        )

    return status_dict


@router.get("/{job_id}/result")
async def get_job_result(job_id: str, job_table: Optional[JobTable] = Depends(_get_job_table)) -> dict[str, Any]:
    """Get job result metadata.

    Args:
        job_id: Job ID.
        job_table: JobTable instance (created from config if None).

    Returns:
        Job result metadata (the job's meta.json, with download URLs merged
        into ``artifacts``). For a FAILED job, where no result document
        exists, the flat failure document ``{job_id, state, error,
        artifacts: []}`` instead ( F4).

    Raises:
        HTTPException with 409 if job not finished.
        HTTPException with 500 if a SUCCEEDED job has no meta.json.
        HTTPException with 410 if job expired.
        HTTPException with 404 if job not found.
    """
    if job_table is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={
                "error": {
                    "code": "internal.server_error",
                    "message": "JobTable not provided",
                    "detail": None,
                }
            },
        )

    # Get job status
    try:
        status_dict = job_table.get_status_dict(job_id)
    except KeyError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "error": {
                    "code": "job.unknown",
                    "message": f"Job {job_id} not found",
                    "detail": None,
                }
            },
        )

    # Check for expired job
    if status_dict["state"] == "expired":
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail={
                "error": {
                    "code": "job.expired",
                    "message": "Job expired",
                    "detail": None,
                }
            },
        )

    # Check if job is finished
    if status_dict["state"] not in ["succeeded", "failed"]:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error": {
                    "code": "validation.input",
                    "message": "Job not finished",
                    "detail": None,
                }
            },
        )

    # Read meta.json
    job_path = job_table.work_dirs.job_root(job_id)
    meta_path = job_table.work_dirs.meta_path(job_id)

    if not meta_path.exists():
        # A FAILED job legitimately has no result document: nothing was
        # produced, and the error the client wants is already on the record.
        # Returning the flat error beats the old 500 "worker_lost" for a
        # failure the worker reported cleanly ( F4/).
        if status_dict["state"] == "failed":
            return {
                "job_id": job_id,
                "state": "failed",
                "error": status_dict.get("error"),
                "artifacts": [],
            }
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={
                "error": {
                    "code": "internal.worker_lost",
                    "message": "Meta.json not found for completed job",
                    "detail": None,
                }
            },
        )

    with open(meta_path, "r") as f:
        meta = json.load(f)

    # Merge artifacts list with download URLs. Manifest entries may be plain
    # names or {name, url} dicts (see(e): names are the whitelist).
    result = meta.copy()
    if "artifacts" in result:
        base_url = f"/api/v1/jobs/{job_id}/artifacts"

        def _artifact_entry(entry: Any) -> dict[str, Any]:
            if isinstance(entry, dict):
                name = entry.get("name")
                url = entry.get("url") or f"{base_url}/{name}"
                return {**entry, "name": name, "url": url}
            return {"name": entry, "url": f"{base_url}/{entry}"}

        result["artifacts"] = [_artifact_entry(a) for a in result["artifacts"]]

    return result


@router.get("/{job_id}/artifacts/{name}")
async def get_artifact(
    job_id: str, name: str, job_table: Optional[JobTable] = Depends(_get_job_table)
) -> FileResponse:
    """Download an artifact file.

    Args:
        job_id: Job ID.
        name: Artifact name.
        job_table: JobTable instance (created from config if None).

    Returns:
        FileResponse with artifact.

    Raises:
        HTTPException with 409 if job not finished.
        HTTPException with 410 if job expired.
        HTTPException with 404 if artifact not found.
    """
    if job_table is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={
                "error": {
                    "code": "internal.server_error",
                    "message": "JobTable not provided",
                    "detail": None,
                }
            },
        )

    # Get job status
    try:
        status_dict = job_table.get_status_dict(job_id)
    except KeyError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "error": {
                    "code": "job.unknown",
                    "message": f"Job {job_id} not found",
                    "detail": None,
                }
            },
        )

    # Check for expired job
    if status_dict["state"] == "expired":
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail={
                "error": {
                    "code": "job.expired",
                    "message": "Job expired",
                    "detail": None,
                }
            },
        )

    # Check if job is finished
    if status_dict["state"] not in ["succeeded", "failed"]:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error": {
                    "code": "validation.input",
                    "message": "Job not finished",
                    "detail": None,
                }
            },
        )

    # Get meta.json to validate artifact name.(e): the manifest is the
    # only whitelist — no manifest means no name is serveable, which is the
    # same outcome as "name not in manifest" (404), not a state conflict.
    meta_path = job_table.work_dirs.meta_path(job_id)

    if not meta_path.exists():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "error": {
                    "code": "validation.input",
                    "message": f"Artifact '{name}' not found for job {job_id}",
                    "detail": None,
                }
            },
        )

    with open(meta_path, "r") as f:
        meta = json.load(f)

    # Manifest entries are ``{name, path, type, bytes}`` dicts as written by
    # the worker ( F4); a bare-name entry is tolerated too so a
    # hand-written/legacy manifest cannot 500 on this line.
    artifact_names = {
        name
        for name in (
            entry.get("name") if isinstance(entry, dict) else entry
            for entry in meta.get("artifacts") or []
        )
        if isinstance(name, str) and name
    }

    #(e): serve only names present in the job's result manifest
    if name not in artifact_names:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "error": {
                    "code": "validation.input",
                    "message": f"Artifact '{name}' not found for job {job_id}",
                    "detail": None,
                }
            },
        )

    # Validate job ID charset
    try:
        validate_job_id(job_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "error": {
                    "code": "validation.input",
                    "message": f"Invalid job ID '{job_id}'",
                    "detail": None,
                }
            },
        )

    # Build artifact path
    artifact_path = job_table.work_dirs.artifact_path(job_id, name)

    if not artifact_path.exists():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "error": {
                    "code": "validation.input",
                    "message": f"Artifact file not found: {name}",
                    "detail": None,
                }
            },
        )

    # Determine media type (per container, not one audio type for everything)
    media_type = "application/octet-stream"
    if name.endswith(".wav"):
        media_type = "audio/wav"
    elif name.endswith(".flac"):
        media_type = "audio/flac"
    elif name.endswith(('.mp3', '.aac')):
        media_type = 'audio/mpeg'
    elif name.endswith(('.opus', '.ogg')):
        media_type = 'audio/ogg'
    elif name.endswith('.m4a'):
        media_type = 'audio/mp4'
    elif name.endswith('.mp4'):
        media_type = 'video/mp4'
    elif name.endswith('.webm'):
        media_type = 'video/webm'
    elif name.endswith(".json"):
        media_type = "application/json"
    elif name.endswith((".srt", ".txt")):
        media_type = "text/plain"
    elif name.endswith(".vtt"):
        media_type = "text/vtt"

    return FileResponse(artifact_path, media_type=media_type)


@router.delete("/{job_id}")
async def delete_job(
    request: Request,
    job_id: str,
    job_table: Optional[JobTable] = Depends(_get_job_table),
) -> dict[str, str]:
    """Cancel a queued/running job, or release a terminal job.

    Returns:
        {"status": "released"}.

    Raises:
        HTTPException with 410 if job expired.
        HTTPException with 404 if job not found.
    """
    if job_table is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={
                "error": {
                    "code": "internal.server_error",
                    "message": "JobTable not provided",
                    "detail": None,
                }
            },
        )

    # Validate job ID
    try:
        validate_job_id(job_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "error": {
                    "code": "job.unknown",
                    "message": f"Invalid job ID '{job_id}'",
                    "detail": None,
                }
            },
        )

    # Get job status
    try:
        status_dict = job_table.get_status_dict(job_id)
    except KeyError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "error": {
                    "code": "job.unknown",
                    "message": f"Job {job_id} not found",
                    "detail": None,
                }
            },
        )

    # Check for expired job
    if status_dict["state"] == "expired":
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail={
                "error": {
                    "code": "job.expired",
                    "message": "Job expired",
                    "detail": None,
                }
            },
        )

    dispatcher = getattr(request.app.state, 'dispatcher', None)
    abort = getattr(dispatcher, 'abort', None) if dispatcher is not None else None
    was_active = status_dict['state'] in ('queued', 'running')
    if callable(abort) and was_active:
        abort(job_id)

    job_dirs = _get_job_dirs(request)

    try:
        job_table.release(job_id)
    except KeyError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "error": {
                    "code": "job.unknown",
                    "message": f"Job {job_id} not found",
                    "detail": None,
                }
            },
        )

    # Cancelled mid-run: the worker was killed and joined, but a killed
    # worker's late mkdir/write (or a surviving ffmpeg child) can still
    # re-create the wiped tree, and with the record gone NOTHING would ever
    # sweep it again. Re-wipe shortly after, off the request path.
    if was_active:
        try:
            asyncio.get_running_loop().call_later(
                5.0, _deferred_rewipe, job_dirs, job_id
            )
        except RuntimeError:  # pragma: no cover - no loop (sync test client)
            _deferred_rewipe(job_dirs, job_id)

    return {"status": "released"}
