"""Error taxonomy for transcribe-server job lifecycle.

This module defines the complete error taxonomy as an enum (JobErrorCode)
plus JobError(code, message, detail=None) exception with to_dict() method
matching the exact machine-readable shape used across all endpoints.
"""

from __future__ import annotations
from enum import Enum
from typing import NamedTuple


class JobErrorCode(str, Enum):
    """Job error codes shared across all stages.

    Machine-readable error codes for job failures.
    """

    VALIDATION_MODEL_UNKNOWN = "validation.model_unknown"
    VALIDATION_OPTION_UNSUPPORTED = "validation.option_unsupported"
    VALIDATION_INPUT = "validation.input"
    INGEST_DOWNLOAD_FAILED = "ingest.download_failed"
    INGEST_YOUTUBE_UNAVAILABLE = "ingest.youtube_unavailable"
    INGEST_TOO_LARGE = "ingest.too_large"
    INGEST_UNSUPPORTED_MEDIA = "ingest.unsupported_media"
    MODEL_LOAD_FAILED = "model.load_failed"
    MODEL_RUN_FAILED = "model.run_failed"
    DETECTOR_LLM_UNAVAILABLE = "detector.llm_unavailable"
    DETECTOR_LLM_TIMEOUT = "detector.llm_timeout"
    DETECTOR_PARSE_FAILED = "detector.parse_failed"
    RENDER_FAILED = "render.failed"
    JOB_EXPIRED = "job.expired"
    JOB_UNKNOWN = "job.unknown"
    INTERNAL_WORKER_LOST = "internal.worker_lost"
    INTERNAL_SUBMIT_EXHAUSTED = "internal.submit_exhausted"
    INTERNAL_SERVER_ERROR = "internal.server_error"
    INTERNAL_CRASH = "internal.crash"
    AUTH_INVALID_KEY = "auth.invalid_key"
    HTTP_ERROR = "http.error"


class JobError(NamedTuple):
    """A job error with machine-readable taxonomy.

    Args:
        code: One of JobErrorCode enum values.
        message: Human-readable error message.
        detail: Optional additional detail (e.g., stack trace, context).
    """

    code: JobErrorCode
    message: str
    detail: str | None = None

    def to_dict(self) -> dict[str, str | None]:
        """Return the FLAT machine-readable error object ( F16).

        This is the shape stored on job records and surfaced by the status
        API: ONE object ``{code, message, detail}`` — never a wrapped
        ``{"error": {...}}`` envelope, so no call site can ever recreate
        ``error.error``. Use :meth:`to_http_envelope` for HTTP response
        bodies, which legitimately wrap the object in an ``error`` key.

        Returns:
            {'code': str, 'message': str, 'detail': str | None}
        """
        return {
            "code": self.code.value,
            "message": self.message,
            "detail": self.detail,
        }

    def to_http_envelope(self) -> dict[str, dict[str, str | None]]:
        """Return the HTTP response envelope wrapping :meth:`to_dict`.

        Returns:
            {'error': {'code': str, 'message': str, 'detail': str | None}}
        """
        return {"error": self.to_dict()}


class JobErrorException(Exception):
    """Exception wrapper for JobError that can be used with FastAPI exception handlers.

    This exception wraps a JobError so it can be raised and caught by FastAPI's
    exception handler system (which requires Exception subclasses).
    """

    def __init__(self, job_error: JobError):
        self.job_error = job_error
        super().__init__(job_error.message)

    def to_response(self) -> dict[str, dict[str, str | None]]:
        """Return the HTTP envelope for this error ( F16).

        HTTP bodies keep the ``{"error": {...}}`` envelope; job records use
        the FLAT :meth:`JobError.to_dict` so ``error.error`` cannot recur.
        """
        return self.job_error.to_http_envelope()


def job_error_from_dict(data: dict[str, str | None]) -> JobError:
    """Create a JobError from a dict with code, message, and optional detail.

    Args:
        data: Dict with keys 'code', 'message', and optionally 'detail'.

    Returns:
        A JobError instance.

    Raises:
        ValueError: If 'code' or 'message' is missing.
    """
    code_str = data.get("code")
    message = data.get("message")
    detail = data.get("detail")

    if not code_str:
        raise ValueError("'code' is required")
    if not message:
        raise ValueError("'message' is required")

    # Validate code is a known JobErrorCode
    try:
        code = JobErrorCode(code_str)
    except ValueError:
        raise ValueError(f"Unknown job error code: {code_str}") from None

    return JobError(code=code, message=message, detail=detail)
