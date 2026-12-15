"""Entry point for transcribe-server: python -m server.

This module (production wiring):
- Loads config from the --config argument (--host/--port override it)
- Scans the models directory
- Creates JobDirs and JobTable (cleanup wired to wipe)
- Constructs the worker-pool Supervisor (pool size from
  config.runtime.pool_size) over workerloop.worker_loop and injects it into
  create_app, which builds the Dispatcher and drives the dispatch loop for
  the app's lifetime (- wiring)
- Starts the worker pool, then runs uvicorn with the built app

The construction is split so tests can exercise it without side effects:
- ``build_app(config)`` -> FastAPI: builds registry, store, supervisor and
  app. Inert: spawns no processes (Supervisor.start() is not called) and
  binds no socket.
- ``main(argv)``: build_app + supervisor.start() + uvicorn.run(app, host,
  port). Only main() touches the network.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys

from fastapi import FastAPI

from .app import create_app
from .config import Config, load_config
from .jobdirs import JobDirs
from .jobs import JobTable
from .registry import Registry
from .supervisor import Supervisor
from .workerloop import worker_loop

logger = logging.getLogger(__name__)

# Version for health endpoint (single source of truth: VERSION file)
from . import __version__  # noqa: F401


def parse_args(args: list[str] | None = None) -> argparse.Namespace:
    """Parse command line arguments.

    Args:
        args: Command line arguments (defaults to sys.argv[1:]).

    Returns:
        Parsed arguments with config path and optional host/port overrides.
    """
    parser = argparse.ArgumentParser(
        prog="transcribe-server",
        description="Transcription server — audio/video job API and UI",
    )
    parser.add_argument(
        "--config",
        type=str,
        default=None,
        help="Path to config.json file "
             "(falls back to the TRANSCRIBE_SERVER_CONFIG environment variable)",
    )
    parser.add_argument(
        "--host",
        type=str,
        default=None,
        help="Override host from config",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Override port from config",
    )
    return parser.parse_args(args)


def build_app(config: Config) -> FastAPI:
    """Build the fully wired FastAPI app for this config.

    Constructs the real worker-pool Supervisor (pool_size comes from
    config.runtime.pool_size inside Supervisor; construction spawns
    nothing) and injects it, so create_app wires the Dispatcher and the
    dispatch loop for the app's lifetime. JobDirs/JobTable are
    shared app-wide so submitted jobs land in the store the dispatcher
    reads.

    The registry scan runs with ``gguf_check=True`` (): a descriptor
    whose GGUF file is missing is EXCLUDED, so GET /api/v1/models only
    advertises models that can actually load (submitting a hidden model
    would only burn a worker slot and fail at model load).

    Inert by design: no processes started, no socket bound. Callers that
    serve (main) must call supervisor.start() themselves.
    """
    registry = Registry()
    registry.scan(config.models_dir, gguf_check=True)

    jobdirs = JobDirs(config.work_dir_path)
    job_table = JobTable(
        work_dirs=jobdirs,
        ttl_seconds=config.runtime.job_ttl_seconds,
        on_job_cleanup=jobdirs.wipe,
    )

    # worker_loop takes the WorkerCtx positionally (Supervisor passes it as
    # the sole positional arg); the narrower Callable type is a typing-only
    # mismatch, runtime contract is exact (supervisor._spawn_worker).
    supervisor = Supervisor(config, worker_target=worker_loop)  # type: ignore[arg-type]

    return create_app(
        config,
        registry,
        job_table=job_table,
        job_dirs=jobdirs,
        supervisor=supervisor,
    )


def ensure_package_importable() -> None:
    """Make ``import server.*`` work in spawned child processes ( F16-adjacent).

    The worker pool uses the ``spawn`` start method: every child re-imports
    ``server.workerloop`` (the pickled target) using a sys.path inherited
    from the parent. Under ``python -m server`` from the repo root that
    holds, but a launch from any other CWD (or via a script path) can leave
    the package dir off sys.path — then EVERY worker dies at import and the
    server spins respawns. Prepend the package's parent directory
    defensively; a no-op when it is already on the path.
    """
    import os
    import sys

    package_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if package_root not in sys.path:
        sys.path.insert(0, package_root)
        logger.debug("added %s to sys.path for spawn workers", package_root)


def preflight_media_tools() -> list[str]:
    """Warn (never crash) about missing ffmpeg/ffprobe on PATH.

    ffmpeg (normalize, cut/render) and ffprobe (duration probing, format
    detection) are mandatory at RUNTIME for most jobs, but the server can
    still boot, serve /health and run jobs that never touch them; a hard
    exit would hide the actual problem behind a dead process. Returns the
    list of missing binaries (empty when everything is present) so callers
    and tests can assert.
    """
    import shutil

    missing: list[str] = []
    for tool in ("ffmpeg", "ffprobe"):
        if shutil.which(tool) is None:
            missing.append(tool)
    if missing:
        logger.warning(
            "preflight: %s not found on PATH — jobs needing normalize/cut/"
            "probe (ingest.normalize, remove_ads, audio outputs) will fail at "
            "runtime with ingest/render errors. Install ffmpeg to fix.",
            ", ".join(missing),
        )
    return missing


def main(args: list[str] | None = None) -> None:
    """Main entry point: build the app, start workers, serve over uvicorn.

    Args:
        args: Command line arguments (defaults to sys.argv[1:]).
    """
    parsed = parse_args(args)

    # Resolve the config path: explicit --config wins, else the env var the
    # launcher (bin/run-server.sh) exports, else a clear usage error. --config
    # was previously mandatory, which made the documented TRANSCRIBE_SERVER_CONFIG
    # env var silently dead.
    config_path = parsed.config or os.environ.get("TRANSCRIBE_SERVER_CONFIG")
    if not config_path:
        sys.stderr.write(
            "error: the --config argument or the TRANSCRIBE_SERVER_CONFIG "
            "environment variable is required\n"
        )
        sys.exit(2)

    # Load config
    config: Config = load_config(config_path)

    # Override host/port if provided
    if parsed.host is not None:
        config.runtime.host = parsed.host
    if parsed.port is not None:
        config.runtime.port = parsed.port

    ensure_package_importable()
    preflight_media_tools()

    app = build_app(config)

    # Spawn the worker pool before serving: the dispatch loop (driven by
    # the app's lifespan) submits jobs to these workers.
    supervisor = getattr(app.state, "supervisor", None)
    if supervisor is not None:
        supervisor.start()

    import uvicorn

    logger.info(
        "Starting transcribe-server on %s:%d (pool_size=%d)",
        config.runtime.host,
        config.runtime.port,
        config.runtime.pool_size,
    )
    uvicorn.run(
        app,
        host=config.runtime.host,
        port=config.runtime.port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
