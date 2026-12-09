"""FastAPI application factory for transcribe-server.

This module provides:
- create_app(config, registry) -> FastAPI factory function
- /api/v1/health endpoint (no auth, returns status and version)
- /api/v1/models endpoint (auth required, returns registry payload)
- /api/docs and /api/openapi.json for OpenAPI documentation
- JSON exception handlers for JobError and RequestValidationError
- Lifecycle wiring: when a Supervisor is injected, a Dispatcher is
  built over it and driven by a background asyncio task (reconcile-on-start,
  poll loop with non-blocking polls, shutdown on app stop). Without an
  injected supervisor nothing is constructed — existing callers are
  unaffected and workerloop.py is never imported at test time.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Optional

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from .auth import AuthResult, make_auth_dependency
from .config import AuthKey, Config
from .dispatcher import Dispatcher
from .errors import JobErrorException
from .jobapi import router as jobapi_router
from .jobdirs import JobDirs
from .jobs import JobTable


logger = logging.getLogger(__name__)


# Version string (single source of truth: VERSION file via package __init__)
from . import __version__  # noqa: F401


class HealthResponse(BaseModel):
    """Response model for health endpoint."""
    status: str
    version: str


def create_app(
    config: Config,
    registry: Any,
    job_table: Optional[JobTable] = None,
    job_dirs: Optional[JobDirs] = None,
    *,
    supervisor: Optional[Any] = None,
    dispatch_interval: float = 0.05,
) -> FastAPI:
    """Create a FastAPI application instance.

    Args:
        config: Config instance with runtime, auth, and other settings.
        registry: Registry instance with scanned models.
        job_table: Optional shared JobTable (defaults to one built from config).
        job_dirs: Optional shared JobDirs (defaults to config runtime.work_dir).
        supervisor: Optional worker-pool Supervisor (duck-typed
            submit/poll/shutdown). When provided, a Dispatcher is built over
            it and run as a background asyncio task for the app's lifetime
            (dispatch loop). None (default) => no dispatch wiring,
            preserving current behavior for all existing callers/tests.
        dispatch_interval: Seconds between non-blocking poll steps.

    Returns:
        Configured FastAPI app with /api/v1/health, /api/v1/models, docs, and error handlers.
    """

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        """- lifecycle: start/stop the dispatch loop and TTL sweeper with the app."""
        dispatcher: Optional[Dispatcher] = getattr(app.state, "dispatcher", None)
        task: Optional[asyncio.Task[None]] = None
        job_table: JobTable = app.state.job_table
        sweeper_task: Optional[asyncio.Task[None]] = None
        # - TTL sweeper: expired jobs must actually be wiped while the server
        # runs, not only when a caller happens to invoke sweep_expired().
        try:
            loop = asyncio.get_running_loop()
            sweeper_task = job_table.start_sweeper(loop)
        except Exception:  # pragma: no cover - sweeper start must not block boot
            logger.exception("failed to start TTL sweeper")
        if dispatcher is not None:
            dispatcher.reconcile_on_start()
            task = asyncio.create_task(
                dispatcher.run_async(interval=dispatch_interval)
            )
            app.state.dispatcher_task = task
        try:
            yield
        finally:
            if sweeper_task is not None:
                job_table.stop_sweeper()
            if dispatcher is not None:
                dispatcher.stop()
                if task is not None:
                    task.cancel()
                    try:
                        await task
                    except (asyncio.CancelledError, Exception):
                        pass
                dispatcher.shutdown()

    app = FastAPI(
        title="Transcribe Server API",
        description="A transcription job server: audio/video in, "
                    "timestamped transcripts and (optionally) ad-free audio out.",
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
        redoc_url=None,  # Use Swagger UI only
        lifespan=lifespan,
    )

    # App-wide state consumed by the job API ( wiring)
    if job_dirs is None:
        job_dirs = JobDirs(config.runtime.work_dir or "./work")
    if job_table is None:
        job_table = JobTable(
            work_dirs=job_dirs,
            ttl_seconds=config.runtime.job_ttl_seconds,
        )
    app.state.config = config
    app.state.registry = registry
    app.state.job_dirs = job_dirs
    app.state.job_table = job_table

    # - dispatch wiring: only constructed when a Supervisor is injected.
    app.state.supervisor = supervisor
    app.state.dispatcher = (
        Dispatcher(supervisor, job_table, config) if supervisor is not None else None
    )

    # Build auth dependency from config keys
    auth_keys: Sequence[AuthKey] = config.auth.keys
    auth_dependency = make_auth_dependency(auth_keys)

    # ============================================================================
    # Route handlers
    # ============================================================================

    @app.get("/api/v1/health", response_model=HealthResponse, tags=["system"])
    async def health() -> HealthResponse:
        """Health check endpoint (no auth required).

        Returns:
            HealthResponse with status='ok' and server version.
        """
        return HealthResponse(status="ok", version=__version__)

    @app.get("/api/v1/models", tags=["models"])
    async def list_models(
        auth: AuthResult = Depends(auth_dependency),  # type: ignore[assignment]
    ) -> list[dict[str, Any]]:
        """List available models (auth required).

        Args:
            auth: Validated authentication result with key label.

        Returns:
            List of model descriptors from registry.to_api_payload().
        """
        return registry.to_api_payload()

    # Mount job API router: 'Live OpenAPI at
    # /api/docs' covers the full surface, so job routes are advertised in
    # the live schema alongside health+models.
    app.include_router(
        jobapi_router,
        dependencies=[Depends(auth_dependency)],
    )

    # ============================================================================
    # Exception handlers
    # ============================================================================

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        """Handle FastAPI validation errors.

        Returns:
            400 JSON with error shape:
            {'error': {'code': 'validation.input', 'message': <compact summary>}}
        """
        # Build a compact summary of validation errors
        errors = exc.errors()
        if errors:
            # Get first error's location and message
            loc = " -> ".join(str(x) for x in errors[0]["loc"])
            msg = errors[0]["msg"]
            detail_msg = f"{loc}: {msg}" if loc else msg
        else:
            detail_msg = "Validation error"

        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={
                "error": {
                    "code": "validation.input",
                    "message": detail_msg,
                    "detail": None,
                }
            },
        )

    @app.exception_handler(JobErrorException)
    async def job_error_handler(request: Request, exc: JobErrorException) -> JSONResponse:
        """Handle JobError exceptions with appropriate HTTP status.

        Maps error codes to HTTP status codes:
        - job.expired -> 410 Gone
        - validation.* -> 400 Bad Request
        - internal.* -> 500 Internal Server Error (unless carries status)
        - others -> 500 Internal Server Error

        Args:
            request: The incoming request.
            exc: The JobErrorException wrapping a JobError.

        Returns:
            JSONResponse with error body matching JobError.to_dict() shape.
        """
        error_dict = exc.job_error.to_http_envelope()

        # Determine HTTP status based on error code
        error_code = exc.job_error.code
        if error_code.value == "job.expired":
            status_code = status.HTTP_410_GONE
        elif error_code.value.startswith("validation."):
            status_code = status.HTTP_400_BAD_REQUEST
        else:
            # Default to 500 for other errors
            status_code = status.HTTP_500_INTERNAL_SERVER_ERROR

        return JSONResponse(
            status_code=status_code,
            content=error_dict,
        )

    @app.exception_handler(HTTPException)
    async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
        """Handle HTTPException and convert to flat error format.

        Converts HTTPException.detail (which may contain nested error structures)
        to the flat error format required by the API: {"error": {...}} at top level.

        Args:
            request: The incoming request.
            exc: The HTTPException.

        Returns:
            JSONResponse with flat error format.
        """
        # If detail is already in the error format we want (dict with error at top level)
        if isinstance(exc.detail, dict):
            if "error" in exc.detail:
                # Already in the format we want, return it as-is
                return JSONResponse(status_code=exc.status_code, content=exc.detail)
            
            # Check if detail is already in flat format (error or code at top level)
            if "error" in exc.detail or "code" in exc.detail:
                return JSONResponse(status_code=exc.status_code, content=exc.detail)
        
        # Otherwise, wrap in standard error format
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "code": "http.error",
                    "message": str(exc.detail),
                    "detail": None,
                }
            },
        )

    # ============================================================================
    # Static Web UI: explicit per-asset routes ( assets served at '/')
    #
    # Deliberately NOT a catch-all static sub-app mounted at '/': such a
    # catch-all matches every path and shadows any route registered after
    # create_app() (a set of internal error-test routes were
    # swallowed -> 404). Explicit routes match only their exact asset paths
    # and can never shadow /api routes regardless of registration order.
    # ============================================================================

    static_dir = Path(__file__).parent / 'static'
    _no_store = {'Cache-Control': 'no-store'}
    if static_dir.is_dir():

        @app.get('/', include_in_schema=False)
        @app.get('/index.html', include_in_schema=False)
        async def index_page() -> FileResponse:
            """Serve the Web UI entry page (relative asset refs,)."""
            return FileResponse(
                static_dir / 'index.html', media_type='text/html', headers=_no_store
            )

        @app.get('/app.js', include_in_schema=False)
        async def app_js() -> FileResponse:
            """Serve the Web UI script."""
            return FileResponse(
                static_dir / 'app.js', media_type='text/javascript', headers=_no_store
            )

        @app.get('/style.css', include_in_schema=False)
        async def style_css() -> FileResponse:
            """Serve the Web UI stylesheet."""
            return FileResponse(
                static_dir / 'style.css', media_type='text/css', headers=_no_store
            )

    # Note: Routes are added directly to the app above.
    # The app is fully configured and ready to use.

    return app
