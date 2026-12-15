"""Ingest and normalize pipeline stages for transcribe-server.

This module implements:
- ingest(): fetch source media to local file with provenance
- normalize(): convert to 16kHz mono PCM WAV

See docs/PIPELINE.md for the full pipeline contract.
"""

from __future__ import annotations

import glob
import json
import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from .config import Config
from .errors import JobError, JobErrorCode, JobErrorException
from .jobdirs import JobDirs

# Size cap for streaming downloads (default matches runtime.max_fetch_bytes)
DEFAULT_MAX_FETCH_BYTES = 1073741824


class IngestError(Exception):
    """Base exception for ingest failures."""
    pass


class TooLargeError(IngestError):
    """Raised when download exceeds size limit."""
    pass


class NormalizeError(Exception):
    """Base exception for normalize failures."""
    pass


@dataclass
class IngestResult:
    """Result of the ingest stage.

    Args:
        local_path: Path to the local media file (post-ingest).
        provenance: Echo of input_spec with added metadata (source type, timestamps).
        context: Optional context metadata (filename if non-generic, YouTube title+desc).
    """
    local_path: Path
    provenance: dict[str, Any]
    context: dict[str, Any] | None


def _echo_provenance(input_spec: dict[str, Any]) -> dict[str, Any]:
    """Build provenance dict echoing input_spec with ingest metadata."""
    provenance = {
        "ingested_at": time.time(),
        **input_spec,
    }
    return provenance


def _build_context(
    config: Config,
    input_spec: dict[str, Any],
    filename: str | None = None,
    title: str | None = None,
    description: str | None = None,
) -> dict[str, Any] | None:
    """Build context metadata per the ingest contract.

    Rules:
    - Filename kept only if not generic (is_generic_name returns False)
    - YouTube title + description share context_max_chars budget
    - Title truncated first, description gets remaining budget
    - Return None if no context available
    """
    context: dict[str, Any] = {}
    remaining_chars = config.llm.context_max_chars

    # Handle filename (kept only if not generic)
    if filename is not None:
        if not config.ingest.is_generic_name(filename, config):
            context["filename"] = filename

    # Handle YouTube metadata: title first, then description gets remaining budget
    if title is not None:
        context["title"] = title[:remaining_chars]
        remaining_chars -= len(title[:remaining_chars])
    if description is not None and remaining_chars > 0:
        desc_truncated = description[:remaining_chars]
        if desc_truncated:
            context["description"] = desc_truncated

    # Return None if no context data
    if not context:
        return None
    return context


def _streaming_get_with_cap(
    url: str,
    max_bytes: int,
    runner: Any = None,
    dest_path: str | Path | None = None,
) -> int:
    """Fetch URL via HTTP GET with streaming size cap, streamed to DISK.

    Chunks are written through to ``dest_path`` as they arrive — a download
    is never buffered whole in memory (the old implementation accumulated
    every chunk and returned it, so a job could hold up to
    ``runtime.max_fetch_bytes`` — 1 GiB by default — in RAM on top of the
    on-disk copy).

    Args:
        url: The URL to fetch.
        max_bytes: Maximum bytes to fetch before aborting.
        runner: Optional httpx-like client with a ``stream`` method (testing).
        dest_path: Local path to stream the body into.

    Returns:
        Number of bytes written.

    Raises:
        IngestError: If download fails.
        TooLargeError: If the size cap is exceeded (partial file removed).
    """
    if dest_path is None:  # defensive: callers are expected to pass a path
        import tempfile

        with tempfile.NamedTemporaryFile(delete=False) as probe:
            dest_path = probe.name
        try:
            return _streaming_get_with_cap(url, max_bytes, runner, dest_path)
        finally:
            try:
                os.unlink(dest_path)
            except OSError:
                pass

    dest_path = Path(dest_path)
    client = runner if runner is not None and hasattr(runner, "stream") else httpx
    total_bytes = 0
    written = False
    try:
        with client.stream("GET", url, timeout=60.0) as response:
            response.raise_for_status()
            with open(dest_path, "wb") as fh:
                written = True
                for chunk in response.iter_bytes(chunk_size=8192):
                    total_bytes += len(chunk)
                    if total_bytes > max_bytes:
                        raise TooLargeError(
                            f"Download exceeded size limit: {total_bytes} > {max_bytes}"
                        )
                    fh.write(chunk)
        return total_bytes
    except TooLargeError:
        if written:
            try:
                dest_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise
    except httpx.RequestError as e:
        if written:
            try:
                dest_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise IngestError(f"Download failed: {e}") from e
    except httpx.HTTPStatusError as e:
        if written:
            try:
                dest_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise IngestError(f"Download failed with status {e.response.status_code}") from e


def _safe_part_name(name: str | None) -> str:
    """Sanitize a supplied file name to a safe single path part.

    Path components are stripped and the pure dot components ("", ".",
    "..") are dropped — Path("..").name is ".." (pathlib treats it as a
    DIRECTORY component), and joining it would address the parent
    directory, not a file. Returns "" when nothing safe remains.
    """
    stripped = (name or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    if stripped in (".", ".."):
        return ""
    return stripped


def _ytdlp_youtube_args(ytdlp_binary: str) -> list[str]:
    """Common yt-dlp flags for YouTube ingest.

    Default yt-dlp format is bestvideo+bestaudio, which fetches video
    streams that YouTube often 403s without a JS runtime / PO token.
    Transcription only needs audio. Enable Node for nsig/EJS (yt-dlp
    2026+ enables only deno by default).
    """
    args = [ytdlp_binary, '--no-playlist', '--no-warnings', '-f', 'bestaudio/best']
    node = shutil.which('node')
    if node:
        args.extend(['--js-runtimes', f'node:{node}'])
    else:
        args.extend(['--js-runtimes', 'node'])
    # yt-dlp 2026+ nsig solver; without this, some videos 403 on media URLs.
    args.extend(['--remote-components', 'ejs:github'])
    return args


def _run_subprocess(
    cmd: list[str],
    runner: Any = None,
) -> subprocess.CompletedProcess:
    """Run a subprocess command.

    Args:
        cmd: Command and arguments.
        runner: Optional subprocess runner (default: subprocess.run).

    Returns:
        CompletedProcess result.

    Raises:
        IngestError: If subprocess fails.
    """
    if runner is None:
        runner = subprocess.run

    result = runner(cmd, capture_output=True, text=True)
    return result


def ingest(
    config: Config,
    job_dirs: JobDirs,
    job_id: str,
    input_spec: dict[str, Any],
    *,
    runner: Any = None,
) -> IngestResult:
    """Ingest source media into the job's input directory.

    Three input kinds supported per input_spec:
    - {"kind": "upload", "filename": str, "content_type": str, "size": int}
      → Validate file already spooled in <jobdir>/input/
    - {"kind": "url", "url": str}
      → Streaming GET with size cap (config.runtime.max_fetch_bytes)
    - {"kind": "youtube", "youtube": str}
      → yt-dlp subprocess to download single video

    Args:
        config: Config instance.
        job_dirs: JobDirs instance.
        job_id: Job ID.
        input_spec: Input specification dict.
        runner: Optional subprocess runner for yt-dlp/ffmpeg (for testing).

    Returns:
        IngestResult with local_path, provenance, and context.

    Raises:
        JobErrorException: With appropriate error code for failures.
    """
    kind = input_spec.get("kind")
    if kind not in ("upload", "url", "youtube"):
        raise JobErrorException(
            JobError(
                code=JobErrorCode.VALIDATION_INPUT,
                message=f"Invalid input kind: {kind}",
                detail=f"Expected 'upload', 'url', or 'youtube', got '{kind}'",
            )
        )

    job_dir = job_dirs.job_root(job_id)
    input_dir = job_dirs.input_dir(job_id)
    input_dir.mkdir(parents=True, exist_ok=True)

    if kind == "upload":
        return _ingest_upload(config, job_dirs, job_id, input_spec, runner=runner)
    elif kind == "url":
        return _ingest_url(config, job_dirs, job_id, input_spec, runner=runner)
    elif kind == "youtube":
        return _ingest_youtube(config, job_dirs, job_id, input_spec, runner=runner)
    else:
        raise JobErrorException(
            JobError(
                code=JobErrorCode.VALIDATION_INPUT,
                message=f"Unknown input kind: {kind}",
                detail=f"Expected 'upload', 'url', or 'youtube', got '{kind}'",
            )
        )


def _ingest_upload(
    config: Config,
    job_dirs: JobDirs,
    job_id: str,
    input_spec: dict[str, Any],
    *,
    runner: Any = None,
) -> IngestResult:
    """Handle upload input: validate already-spooled file.

    Args:
        config: Config instance.
        job_dirs: JobDirs instance.
        job_id: Job ID.
        input_spec: Input spec with upload fields.
        runner: Unused for upload (kept for signature consistency).

    Returns:
        IngestResult with path to existing file.

    Raises:
        JobErrorException: If file doesn't exist or is too large.
    """
    filename = input_spec.get("filename", "")
    size = input_spec.get("size", 0)

    # Sanitize filename to prevent path traversal attacks. An empty residue
    # (".", "..", or "") cannot address a file — fall back to the name the
    # upload path spools under.
    filename = _safe_part_name(filename) or "upload"

    input_dir = job_dirs.input_dir(job_id)
    file_path = input_dir / filename

    if not file_path.exists():
        raise JobErrorException(
            JobError(
                code=JobErrorCode.INGEST_DOWNLOAD_FAILED,
                message=f"Uploaded file not found: {filename}",
                detail=f"Expected file at {file_path}",
            )
        )

    # Validate size (should already be within cap from API validation)
    if size > config.runtime.max_upload_bytes:
        raise JobErrorException(
            JobError(
                code=JobErrorCode.INGEST_TOO_LARGE,
                message="File too large",
                detail=f"File size {size} exceeds limit {config.runtime.max_upload_bytes}",
            )
        )

    # Build provenance
    provenance = _echo_provenance(input_spec)

    # Build context (filename kept only if non-generic)
    context = _build_context(config, input_spec, filename=filename)

    return IngestResult(
        local_path=file_path,
        provenance=provenance,
        context=context,
    )


def _ingest_url(
    config: Config,
    job_dirs: JobDirs,
    job_id: str,
    input_spec: dict[str, Any],
    *,
    runner: Any = None,
) -> IngestResult:
    """Handle URL input: streaming GET with size cap.

    Args:
        config: Config instance.
        job_dirs: JobDirs instance.
        job_id: Job ID.
        input_spec: Input spec with 'url' field.
        runner: Unused for URL (kept for signature consistency).

    Returns:
        IngestResult with path to downloaded file.

    Raises:
        JobErrorException: If download fails or size cap exceeded.
    """
    url = input_spec.get("url", "")

    if not url:
        raise JobErrorException(
            JobError(
                code=JobErrorCode.VALIDATION_INPUT,
                message="URL input missing 'url' field",
                detail="input_spec must contain 'url' for kind=url",
            )
        )

    # Sanitize the URL basename (see _safe_part_name): a path like "/.."
    # would otherwise download straight into the job's PARENT directory.
    from urllib.parse import urlparse
    parsed = urlparse(url)
    filename = _safe_part_name(os.path.basename(parsed.path)) or "downloaded"

    # Streaming download with size cap (written straight to disk)
    input_dir = job_dirs.input_dir(job_id)
    input_dir.mkdir(parents=True, exist_ok=True)
    file_path = input_dir / filename

    try:
        downloaded_bytes = _streaming_get_with_cap(
            url,
            config.runtime.max_fetch_bytes,
            runner=runner,
            dest_path=file_path,
        )
    except TooLargeError as e:
        raise JobErrorException(
            JobError(
                code=JobErrorCode.INGEST_TOO_LARGE,
                message=str(e),
                detail=None,
            )
        ) from e
    except IngestError as e:
        raise JobErrorException(
            JobError(
                code=JobErrorCode.INGEST_DOWNLOAD_FAILED,
                message=str(e),
                detail=None,
            )
        ) from e

    # Build provenance
    provenance = _echo_provenance(input_spec)
    provenance["downloaded_bytes"] = downloaded_bytes

    # Build context (filename kept only if non-generic)
    context = _build_context(config, input_spec, filename=filename)

    return IngestResult(
        local_path=file_path,
        provenance=provenance,
        context=context,
    )


def _ingest_youtube(
    config: Config,
    job_dirs: JobDirs,
    job_id: str,
    input_spec: dict[str, Any],
    *,
    runner: Any = None,
) -> IngestResult:
    """Handle YouTube input: yt-dlp subprocess.

    Args:
        config: Config instance.
        job_dirs: JobDirs instance.
        job_id: Job ID.
        input_spec: Input spec with 'youtube' field (the video URL).
        runner: Optional subprocess runner (default: subprocess.run).

    Returns:
        IngestResult with path to downloaded file, context with title+description.

    Raises:
        JobErrorException: If yt-dlp fails or video unavailable.
    """
    youtube_url = input_spec.get("youtube", "")

    if not youtube_url:
        raise JobErrorException(
            JobError(
                code=JobErrorCode.VALIDATION_INPUT,
                message="YouTube input missing 'youtube' field",
                detail="input_spec must contain 'youtube' for kind=youtube",
            )
        )

    ytdlp_binary = config.ingest.ytdlp_binary
    ytdlp_base = _ytdlp_youtube_args(ytdlp_binary)

    # Use yt-dlp to extract metadata and download
    # First, extract info without downloading to get title/description
    extract_cmd = [
        *ytdlp_base,
        '--dump-json',
        youtube_url,
    ]

    try:
        result = _run_subprocess(extract_cmd, runner=runner)
    except Exception as e:
        raise JobErrorException(
            JobError(
                code=JobErrorCode.INGEST_YOUTUBE_UNAVAILABLE,
                message="Failed to run yt-dlp",
                detail=str(e),
            )
        ) from e

    if result.returncode != 0:
        # YouTube unavailable or invalid URL
        raise JobErrorException(
            JobError(
                code=JobErrorCode.INGEST_YOUTUBE_UNAVAILABLE,
                message="YouTube video unavailable or invalid URL",
                detail=result.stderr or result.stdout or "yt-dlp returned nonzero",
            )
        )

    # Parse the JSON output to get metadata
    try:
        info = json.loads(result.stdout)
    except json.JSONDecodeError as e:
        raise JobErrorException(
            JobError(
                code=JobErrorCode.INGEST_YOUTUBE_UNAVAILABLE,
                message="Failed to parse yt-dlp output",
                detail=f"JSON decode error: {e}",
            )
        ) from e

    # Extract metadata
    title = info.get("title", "")
    description = info.get("description", "")

    # Now download the video
    input_dir = job_dirs.input_dir(job_id)
    input_dir.mkdir(parents=True, exist_ok=True)

    # Download with yt-dlp with size cap
    download_cmd = [
        *ytdlp_base,
        '--quiet',
        '--max-filesize', str(config.runtime.max_fetch_bytes),
        '-o', f'{input_dir}/{job_id}.%(ext)s',
        youtube_url,
    ]

    try:
        download_result = _run_subprocess(download_cmd, runner=runner)
    except Exception as e:
        raise JobErrorException(
            JobError(
                code=JobErrorCode.INGEST_YOUTUBE_UNAVAILABLE,
                message="Failed to download YouTube video",
                detail=str(e),
            )
        ) from e

    if download_result.returncode != 0:
        # Size-limit abort detection. When --max-filesize is exceeded, yt-dlp
        # prints (yt_dlp/downloader/http.py, HTTPDownloader.real_download):
        #   [download] File is larger than max-filesize (N bytes > M bytes).
        #   Aborting.
        # That phrase is the abort signal we match (case-insensitive). It is
        # emitted via to_screen(), which lands on stdout or stderr depending
        # on yt-dlp version/verbosity, so scan both streams. Matching the
        # exact wording avoids misclassifying unrelated failures that merely
        # mention "size" (the old `"size" in stderr.lower()` heuristic did).
        stderr = download_result.stderr or ""
        stdout = download_result.stdout or ""
        output_lower = f"{stdout}\n{stderr}".lower()
        if "larger than max-filesize" in output_lower and "aborting" in output_lower:
            raise JobErrorException(
                JobError(
                    code=JobErrorCode.INGEST_TOO_LARGE,
                    message="YouTube download exceeded size limit",
                    detail=stderr,
                )
            )
        raise JobErrorException(
            JobError(
                code=JobErrorCode.INGEST_YOUTUBE_UNAVAILABLE,
                message="YouTube download failed",
                detail=stderr or download_result.stdout or "yt-dlp returned nonzero",
            )
        )

    # Find the downloaded file using glob (extension may vary).
    # sorted() makes the choice deterministic instead of filesystem-order.
    pattern = str(input_dir / f"{job_id}.*")
    files = sorted(glob.glob(pattern))
    if not files:
        raise JobErrorException(
            JobError(
                code=JobErrorCode.INGEST_YOUTUBE_UNAVAILABLE,
                message="YouTube download did not produce expected file",
                detail=None,
            )
        )
    final_path = Path(files[0])

    # Build provenance
    provenance = _echo_provenance(input_spec)
    provenance["title"] = title

    # Build context: title+description truncated, filename NOT kept for YouTube
    # (since it's a dynamic URL, not user-uploaded filename)
    context = _build_context(
        config,
        input_spec,
        filename=None,  # Don't include YouTube filename
        title=title,
        description=description,
    )

    return IngestResult(
        local_path=final_path,
        provenance=provenance,
        context=context,
    )


def normalize(
    config: Config,
    job_dirs: JobDirs,
    job_id: str,
    *,
    runner: Any = None,
) -> Path:
    """Normalize the ingested media to 16kHz mono PCM WAV.

    Uses ffmpeg to convert the source file to the standard format
    required by the transcription engine.

    Args:
        config: Config instance.
        job_dirs: JobDirs instance.
        job_id: Job ID.
        runner: Optional subprocess runner (default: subprocess.run).

    Returns:
        Path to the normalized WAV file.

    Raises:
        JobErrorException: If normalization fails.
    """
    job_dir = job_dirs.job_root(job_id)
    input_dir = job_dirs.input_dir(job_id)

    # Find the ingested file (should be one file in input_dir). Only actual
    # files qualify: a stray directory sorting first (leftover scratch,
    # aborted staging) must not be handed to ffmpeg, which would surface as
    # the misleading "FFmpeg failed" for what is really a missing input.
    input_files = [p for p in sorted(input_dir.iterdir()) if p.is_file()]
    if not input_files:
        raise JobErrorException(
            JobError(
                code=JobErrorCode.INGEST_UNSUPPORTED_MEDIA,
                message="No input file found for normalization",
                detail="Run ingest() before normalize()",
            )
        )

    # For now, assume the first file (sorted) is the source
    # Ingest should ensure only one media file exists in input_dir
    source_path = input_files[0]

    # Check if already the target format (16kHz mono PCM WAV)
    # We'll use ffprobe to check, but for simplicity just always re-encode
    # to ensure consistency

    output_path = job_dirs.normalized_wav(job_id)

    # ffmpeg command: convert to 16kHz mono PCM WAV
    # -y: overwrite output without asking
    # -i: input file
    # -ar: sample rate 16000
    # -ac: audio channels 1 (mono)
    # -acodec: pcm_s16le (16-bit little-endian PCM)
    ffmpeg_cmd = [
        "ffmpeg",
        "-y",
        "-i", str(source_path),
        "-ar", "16000",
        "-ac", "1",
        "-acodec", "pcm_s16le",
        str(output_path),
    ]

    try:
        result = _run_subprocess(ffmpeg_cmd, runner=runner)
    except Exception as e:
        raise JobErrorException(
            JobError(
                code=JobErrorCode.INGEST_UNSUPPORTED_MEDIA,
                message="FFmpeg failed",
                detail=str(e),
            )
        ) from e

    if result.returncode != 0:
        raise JobErrorException(
            JobError(
                code=JobErrorCode.INGEST_UNSUPPORTED_MEDIA,
                message="FFmpeg failed to normalize media",
                detail=result.stderr or result.stdout or f"ffmpeg returned {result.returncode}",
            )
        )

    # Verify output exists and is not empty
    if not output_path.exists() or output_path.stat().st_size == 0:
        raise JobErrorException(
            JobError(
                code=JobErrorCode.INGEST_UNSUPPORTED_MEDIA,
                message="Normalized output is empty or missing",
                detail=None,
            )
        )

    return output_path
