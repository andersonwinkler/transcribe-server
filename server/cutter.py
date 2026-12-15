"""Cutter: plan cuts, render ad-free audio, and generate transcripts.

This module implements the cut stage:
- plan_cuts: span → merged/culled list of [t0_ms, t1_ms] to remove
- keep_segments: complement of remove ranges over [0, duration]
- render_ad_free: ffmpeg render to ad-free audio (re-encode only)
- render_transcripts: json/txt/srt/vtt outputs from envelope/rows

No API, no workers. Pure logic + ffmpeg-injectable renderers.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any, Callable

from .errors import JobError, JobErrorCode, JobErrorException

#_ffprobe_duration_ms: probe audio duration via ffprobe
#_render_ad_free_single: ffmpeg concat filter over keep segments (one invocation)


# ============================================================================
# Utility: ffprobe duration
# ============================================================================


def probe_duration_ms(
    path: str | Path, *, runner: Callable[..., subprocess.CompletedProcess] | None = None
) -> int:
    """Probe audio duration in milliseconds via ffprobe.

    Args:
        path: Path to the audio file.
        runner: subprocess.run-compatible function (default: subprocess.run).

    Returns:
        Duration in integer milliseconds.

    Raises:
        JobErrorException with ingest.unsupported_media if file is unreadable
        or not a valid media file.
    """
    if runner is None:
        runner = subprocess.run

    path = Path(path)
    if not path.exists():
        raise JobErrorException(
            JobError(
                code=JobErrorCode.INGEST_UNSUPPORTED_MEDIA,
                message=f"File not found: {path}",
                detail=f"File does not exist: {path}",
            )
        )

    cmd = [
        "ffprobe",
        "-v", "error",
        "-show_entries", "format=duration",
        "-of", "json",
        str(path),
    ]

    try:
        result = runner(cmd, capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired:
        raise JobErrorException(
            JobError(
                code=JobErrorCode.INGEST_UNSUPPORTED_MEDIA,
                message="ffprobe timed out",
                detail=f"Timeout probing: {path}",
            )
        ) from None
    except OSError as e:
        raise JobErrorException(
            JobError(
                code=JobErrorCode.INGEST_UNSUPPORTED_MEDIA,
                message=f"ffprobe failed: {e}",
                detail=str(e),
            )
        ) from e

    if result.returncode != 0:
        detail = result.stderr if result.stderr else "ffprobe returned nonzero"
        raise JobErrorException(
            JobError(
                code=JobErrorCode.INGEST_UNSUPPORTED_MEDIA,
                message="ffprobe failed",
                detail=detail,
            )
        )

    try:
        output = json.loads(result.stdout)
        duration_sec = float(output.get("format", {}).get("duration", 0))
    except (json.JSONDecodeError, ValueError, TypeError) as e:
        raise JobErrorException(
            JobError(
                code=JobErrorCode.INGEST_UNSUPPORTED_MEDIA,
                message="Could not parse ffprobe output",
                detail=str(e),
            )
        ) from e

    if duration_sec <= 0:
        raise JobErrorException(
            JobError(
                code=JobErrorCode.INGEST_UNSUPPORTED_MEDIA,
                message="Invalid duration from ffprobe",
                detail=f"Duration: {duration_sec}",
            )
        )

    # Convert to integer milliseconds (round to nearest)
    return round(duration_sec * 1000)


# ============================================================================
# Utility: ffmpeg render with concat filter
# ============================================================================


def _ffmpeg_concat_render(
    input_path: str | Path,
    output_path: str | Path,
    segments: list[tuple[int, int]],  # [t0_ms, t1_ms] pairs
    codec: str,
    container: str,
    runner: Callable[..., subprocess.CompletedProcess] | None = None,
) -> None:
    """Render audio via ffmpeg concat filter over keep segments.

    Args:
        input_path: Input audio file path.
        output_path: Output audio file path (should end with .part during build).
        segments: List of (start_ms, end_ms) keep segments in ms.
        codec: FFmpeg codec name (from the fmt param, never filename-derived).
        container: FFmpeg muxer name, always passed as -f. The filename is
            never sniffed — the caller's fmt param is the sole authority.
        runner: subprocess.run-compatible function.

    Raises:
        JobErrorException with render.failed on any failure.
    """
    if runner is None:
        runner = subprocess.run

    input_path = Path(input_path)
    output_path = Path(output_path)

    if not input_path.exists():
        raise JobErrorException(
            JobError(
                code=JobErrorCode.RENDER_FAILED,
                message=f"Input file not found: {input_path}",
                detail=f"Input file does not exist: {input_path}",
            )
        )

    if not segments:
        raise JobErrorException(
            JobError(
                code=JobErrorCode.RENDER_FAILED,
                message="No keep segments provided",
                detail="Cannot render without at least one keep segment",
            )
        )

    # Build concat filter string
    # Format: [0:a]atrim=start=S0:duration=,asetpts=PTS-STARTPTS[s0];...
    #         [s0][s1]concat=n=N:v=0:a=1[out]
    n = len(segments)

    if n == 1:
        # Single segment: simple trim
        start_ms, end_ms = segments[0]
        start_sec = start_ms / 1000.0
        duration_sec = (end_ms - start_ms) / 1000.0

        # Container comes from the fmt param (via caller); never sniffed
        # from the output filename.
        cmd = [
            "ffmpeg",
            "-y",
            "-i", str(input_path),
            "-ss", f"{start_sec:.3f}",
            "-t", f"{duration_sec:.3f}",
            "-c:a", codec,
            "-f", container,
            str(output_path),
        ]
    else:
        # Multiple segments: concat filter
        parts = []
        for i, (t0, t1) in enumerate(segments):
            start_sec = t0 / 1000.0
            duration_sec = (t1 - t0) / 1000.0
            parts.append(
                f"[0:a]atrim=start={start_sec:.3f}:duration={duration_sec:.3f},"
                f"asetpts=PTS-STARTPTS[s{i}]"
            )

        concat_inputs = "".join(f"[s{i}]" for i in range(n))
        concat_filter = f"{concat_inputs}concat=n={n}:v=0:a=1[outa]"

        filter_complex = ";".join(parts + [concat_filter])

        # Container comes from the fmt param (via caller); never sniffed
        # from the output filename.
        cmd = [
            "ffmpeg",
            "-y",
            "-i", str(input_path),
            "-filter_complex", filter_complex,
            "-map", "[outa]",
            "-c:a", codec,
            "-f", container,
            str(output_path),
        ]

    try:
        result = runner(cmd, capture_output=True, text=True, timeout=300)
    except subprocess.TimeoutExpired:
        raise JobErrorException(
            JobError(
                code=JobErrorCode.RENDER_FAILED,
                message="ffmpeg render timed out",
                detail=f"Timeout rendering: {output_path}",
            )
        ) from None
    except OSError as e:
        raise JobErrorException(
            JobError(
                code=JobErrorCode.RENDER_FAILED,
                message=f"ffmpeg failed to start: {e}",
                detail=str(e),
            )
        ) from e

    if result.returncode != 0:
        detail = result.stderr if result.stderr else "ffmpeg returned nonzero"
        raise JobErrorException(
            JobError(
                code=JobErrorCode.RENDER_FAILED,
                message="ffmpeg render failed",
                detail=detail,
            )
        )

    if not output_path.exists() or output_path.stat().st_size == 0:
        raise JobErrorException(
            JobError(
                code=JobErrorCode.RENDER_FAILED,
                message="ffmpeg output is missing or empty",
                detail=f"Output path: {output_path}",
            )
        )


# ============================================================================
# Utility: format to codec mapping
# ============================================================================


FORMAT_CODEC_MAP = {
    "flac": "flac",
    "wav": "pcm_s16le",
    "aac": "aac",
    "opus": "libopus",  # the 'opus' encoder is experimental and fails renders
    "mp3": "libmp3lame",
}

FORMAT_EXT_MAP = {
    "flac": ".flac",
    "wav": ".wav",
    "aac": ".aac",
    "opus": ".opus",
    "mp3": ".mp3",
}

# ffmpeg muxer name per output format (aac streams use the adts muxer; not
# every ffmpeg build exposes an 'aac' muxer alias).
FORMAT_CONTAINER_MAP = {
    "flac": "flac",
    "wav": "wav",
    "aac": "adts",
    "opus": "opus",
    "mp3": "mp3",
}

# Suffixes recognized as audio containers: when output_path ends with one of
# these it must agree with fmt (see render_ad_free). Any other suffix — or no
# suffix at all — is ignored; the fmt param is the sole format authority.
KNOWN_AUDIO_SUFFIXES = frozenset(
    {".flac", ".wav", ".m4a", ".aac", ".opus", ".ogg", ".mp3"}
)


def _unsupported_format(fmt: str) -> JobErrorException:
    """Build the JobErrorException raised for unknown audio formats."""
    return JobErrorException(
        JobError(
            code=JobErrorCode.VALIDATION_OPTION_UNSUPPORTED,
            message=f"Unsupported audio format: {fmt}",
            detail=f"Supported formats: {sorted(FORMAT_CODEC_MAP)}",
        )
    )


def _get_codec_for_format(fmt: str) -> str:
    """Get ffmpeg codec for output format.

    Args:
        fmt: Output format name (flac, wav, aac, opus, mp3).

    Returns:
        FFmpeg codec name.

    Raises:
        JobErrorException with validation.option_unsupported if unsupported.
    """
    codec = FORMAT_CODEC_MAP.get(fmt.lower())
    if codec is None:
        raise _unsupported_format(fmt)
    return codec


def _get_extension_for_format(fmt: str) -> str:
    """Get file extension for output format.

    Args:
        fmt: Output format name.

    Returns:
        File extension including dot (e.g., ".flac").

    Raises:
        JobErrorException with validation.option_unsupported if unsupported.
    """
    ext = FORMAT_EXT_MAP.get(fmt.lower())
    if ext is None:
        raise _unsupported_format(fmt)
    return ext


def _get_container_for_format(fmt: str) -> str:
    """Get ffmpeg muxer name for output format.

    Args:
        fmt: Output format name.

    Returns:
        FFmpeg muxer name to pass as -f.

    Raises:
        JobErrorException with validation.option_unsupported if unsupported.
    """
    container = FORMAT_CONTAINER_MAP.get(fmt.lower())
    if container is None:
        raise _unsupported_format(fmt)
    return container


# ============================================================================
# Public API: plan_cuts
# ============================================================================


def plan_cuts(
    spans: list[dict[str, int] | Any],
    audio_duration_ms: int,
    *,
    merge_gap_ms: int,
    margin_ms: int,
    min_ad_seconds: float,
) -> list[tuple[int, int]]:
    """Plan which ranges to remove from audio.

    Order of operations (per spec):
    1. Drop spans with (t1-t0) < min_ad_seconds*1000
    2. Expand both sides by margin_ms
    3. Clamp to [0, audio_duration_ms]
    4. Merge spans that overlap OR are <= merge_gap_ms apart (after margin)
    5. Return sorted disjoint REMOVE ranges

    Args:
        spans: List of span dicts with t0_ms, t1_ms (from AdSpan or mapping).
        audio_duration_ms: Total audio duration in milliseconds.
        merge_gap_ms: Gap in ms within which adjacent spans merge.
        margin_ms: Margin in ms to expand each side.
        min_ad_seconds: Minimum ad duration in seconds.

    Returns:
        List of (start_ms, end_ms) tuples for ranges to remove.
    """
    min_ad_ms = min_ad_seconds * 1000

    # Extract spans and drop short ones
    filtered: list[tuple[int, int]] = []
    for span in spans:
        # Support both AdSpan objects and dict-like access
        t0_raw = getattr(span, "t0_ms", None)
        if t0_raw is None:
            t0_raw = span.get("t0_ms") if isinstance(span, dict) else None
        t1_raw = getattr(span, "t1_ms", None)
        if t1_raw is None:
            t1_raw = span.get("t1_ms") if isinstance(span, dict) else None

        t0 = int(t0_raw if t0_raw is not None else 0)
        t1 = int(t1_raw if t1_raw is not None else 0)

        if t1 - t0 < min_ad_ms:
            continue

        # Apply margin (expand both sides)
        t0_expanded = t0 - margin_ms
        t1_expanded = t1 + margin_ms

        # Clamp to [0, audio_duration_ms]
        t0_clamped = max(0, t0_expanded)
        t1_clamped = min(audio_duration_ms, t1_expanded)

        # Skip if clamped to invalid range
        if t1_clamped > t0_clamped:
            filtered.append((t0_clamped, t1_clamped))

    if not filtered:
        return []

    # Sort by start time
    filtered.sort(key=lambda x: x[0])

    # Merge overlapping or adjacent spans
    merged: list[tuple[int, int]] = []
    current = filtered[0]

    for start, end in filtered[1:]:
        # Merge if overlapping OR within merge_gap_ms (per spec: "within")
        # "within merge_gap_ms" means gap <= merge_gap_ms merges
        gap = start - current[1]
        if gap <= merge_gap_ms:
            # Merge: extend current span
            current = (current[0], max(current[1], end))
        else:
            merged.append(current)
            current = (start, end)

    merged.append(current)

    return merged


# ============================================================================
# Public API: keep_segments
# ============================================================================


def keep_segments(
    remove_ranges: list[tuple[int, int]], audio_duration_ms: int
) -> list[tuple[int, int]]:
    """Compute keep segments as complement of remove ranges.

    Args:
        remove_ranges: List of (start_ms, end_ms) to remove (must be sorted,
                       non-overlapping).
        audio_duration_ms: Total audio duration in milliseconds.

    Returns:
        List of (start_ms, end_ms) keep segments, dropping zero-length slivers.
    """
    if not remove_ranges:
        return [(0, audio_duration_ms)]

    keeps: list[tuple[int, int]] = []
    current_pos = 0

    for start, end in remove_ranges:
        # Add segment before this remove range
        if current_pos < start:
            keeps.append((current_pos, start))

        # Move past this remove range
        current_pos = max(current_pos, end)

    # Add segment after last remove range
    if current_pos < audio_duration_ms:
        keeps.append((current_pos, audio_duration_ms))

    # Drop zero-length slivers
    return [(s, e) for s, e in keeps if e > s]


# ============================================================================
# Public API: render_ad_free
# ============================================================================


def render_ad_free(
    input_path: str | Path,
    output_path: str | Path,
    spans: list[dict[str, int] | Any],
    *,
    cut: Any,  # CutConfig-like with merge_gap_ms, margin_ms, min_ad_seconds
    fmt: str,
    runner: Callable[..., subprocess.CompletedProcess] | None = None,
) -> str:
    """Render ad-free audio from input by removing ad spans.

    This is the main entry point for the cut stage:
    1. Probe duration if not given
    2. Call plan_cuts with config params
    3. Compute keep segments
    4. Render via ffmpeg concat filter

    Args:
        input_path: Input audio file path.
        output_path: Output path for ad-free audio (without .part suffix).
        spans: Raw span list to remove (from AdSpan or mapping).
        cut: CutConfig-like with merge_gap_ms, margin_ms, min_ad_seconds.
        fmt: Output format (flac, wav, aac, opus, mp3).
        runner: subprocess.run-compatible function for ffmpeg/ffprobe.

    Returns:
        Path to rendered output file.

    Raises:
        JobErrorException with validation.option_unsupported if fmt is not a
        supported audio format; render.failed on a recognized output suffix
        that contradicts fmt, or on any other render failure.
    """
    if runner is None:
        runner = subprocess.run

    # Get duration
    duration_ms = probe_duration_ms(input_path, runner=runner)

    # Plan cuts with config
    remove_ranges = plan_cuts(
        spans,
        duration_ms,
        merge_gap_ms=cut.merge_gap_ms,
        margin_ms=cut.margin_ms,
        min_ad_seconds=cut.min_ad_seconds,
    )

    # Compute keep segments
    keep_ranges = keep_segments(remove_ranges, duration_ms)

    if not keep_ranges:
        raise JobErrorException(
            JobError(
                code=JobErrorCode.RENDER_FAILED,
                message="No valid keep segments after cutting",
                detail=f"Duration: {duration_ms}ms, remove ranges: {remove_ranges}",
            )
        )

    # Get codec/container/expected-extension from the fmt param — the SOLE
    # format authority. The output filename is never sniffed.
    codec = _get_codec_for_format(fmt)
    container = _get_container_for_format(fmt)
    expected_ext = _get_extension_for_format(fmt)

    # Guard: if output_path carries a recognized audio suffix it must agree
    # with fmt (a mismatch means the caller would mislabel the container).
    # Missing or unknown suffixes are fine: fmt wins and -f forces the muxer.
    suffix = Path(output_path).suffix.lower()
    if suffix in KNOWN_AUDIO_SUFFIXES and suffix != expected_ext:
        raise JobErrorException(
            JobError(
                code=JobErrorCode.RENDER_FAILED,
                message=f"Output suffix '{suffix}' mismatches format '{fmt}'",
                detail=(
                    f"fmt '{fmt}' expects extension '{expected_ext}' but "
                    f"output_path ends with '{suffix}'"
                ),
            )
        )

    # Build temp path: the muxer is forced via -f from fmt, so the .part
    # suffix plays no role in format selection.
    output_part = Path(str(output_path) + ".part")

    try:
        # Render via concat filter
        _ffmpeg_concat_render(
            input_path, output_part, keep_ranges, codec, container, runner
        )

        # Atomic replace
        os.replace(output_part, output_path)
    finally:
        # Never leave a .part temp file behind on any failure path.
        output_part.unlink(missing_ok=True)

    return str(output_path)


# ============================================================================
# Utility: timestamp formatting
# ============================================================================


def _ms_to_srt_ms(ms: int) -> str:
    """Convert milliseconds to SRT timestamp milliseconds (3 digits).

    Args:
        ms: Milliseconds.

    Returns:
        Zero-padded 3-digit string.
    """
    return f"{ms % 1000:03d}"


def _ms_to_srt_time(ms: int) -> str:
    """Convert milliseconds to SRT timestamp (HH:MM:SS,mmm).

    Args:
        ms: Milliseconds.

    Returns:
        Timestamp string.
    """
    total_sec = ms // 1000
    hours = total_sec // 3600
    minutes = (total_sec % 3600) // 60
    seconds = total_sec % 60
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{_ms_to_srt_ms(ms)}"


def _ms_to_vtt_time(ms: int) -> str:
    """Convert milliseconds to VTT timestamp (HH:MM:SS.mmm).

    Args:
        ms: Milliseconds.

    Returns:
        Timestamp string.
    """
    total_sec = ms // 1000
    hours = total_sec // 3600
    minutes = (total_sec % 3600) // 60
    seconds = total_sec % 60
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{_ms_to_srt_ms(ms)}"


# ============================================================================
# Public API: render_transcripts
# ============================================================================


def _usable_rows(value: Any) -> list[Any]:
    """A non-empty list of timestamp-like rows, else empty."""
    if not isinstance(value, list) or not value:
        return []
    return value


def _subtitle_rows(envelope: dict[str, Any] | None) -> list[Any]:
    """Rows for SRT/VTT: the transcript's declared timestamp kind wins.

    ``returned_timestamp_kind`` is what the binding/model actually produced
    (``none``|``segment``|``word``|``token``). Honor it exactly so an
    SRT/VTT rendered for ``timestamps=segment`` never silently carries
    word/token boundaries — the requested granularity is the contract. A
    requested kind with no usable rows falls back to the next finer kind so
    the render never fails on a missing list.
    """
    if not isinstance(envelope, dict):
        return []
    words = _usable_rows(envelope.get('words'))
    tokens = _usable_rows(envelope.get('tokens'))
    segments = _usable_rows(envelope.get('segments'))
    kind = str(envelope.get('returned_timestamp_kind') or '').lower()
    if kind == 'word':
        return words or tokens or segments
    if kind == 'token':
        return tokens or words or segments
    if kind == 'segment':
        return segments or words or tokens
    # Unknown/empty kind: prefer the densest available so output is useful.
    if words:
        return words
    if tokens:
        return tokens
    return segments


def render_transcripts(
    rows_or_envelope: Any,
    *,
    formats: list[str],
    out_dir: str | Path,
    runner: Callable[..., subprocess.CompletedProcess] | None = None,
) -> list[str]:
    """Render transcript artifacts in requested formats.

    Args:
        rows_or_envelope: Envelope dict (with segments/words) or list of
            timestamped rows (each with text, t0_ms, t1_ms).
        formats: List of format names (json, txt, srt, vtt).
        out_dir: Output directory for artifacts.
        runner: Not used (kept for interface consistency).

    Returns:
        List of paths to rendered files.

    Raises:
        JobErrorException with validation.option_unsupported for unsupported
        formats or missing timestamps when needed.
    """
    out_dir = Path(out_dir)
    rendered: list[str] = []

    # Determine if we have envelope or raw rows
    # Envelope has "segments" or "words" key
    if isinstance(rows_or_envelope, dict):
        has_segments = "segments" in rows_or_envelope
        has_words = "words" in rows_or_envelope
        has_tokens = "tokens" in rows_or_envelope

        if not (has_segments or has_words or has_tokens):
            # Not an envelope, treat as raw rows
            rows = rows_or_envelope
            envelope = None
        else:
            envelope = rows_or_envelope
            rows = None
    else:
        envelope = None
        rows = rows_or_envelope

    # Validate formats
    valid_formats = {"json", "txt", "srt", "vtt"}
    for fmt in formats:
        if fmt.lower() not in valid_formats:
            raise JobErrorException(
                JobError(
                    code=JobErrorCode.VALIDATION_OPTION_UNSUPPORTED,
                    message=f"Unsupported transcript format: {fmt}",
                    detail=f"Supported formats: {sorted(valid_formats)}",
                )
            )

    # Render requested formats
    for fmt in formats:
        fmt_lower = fmt.lower()
        out_path = out_dir / f"transcript.{fmt_lower}"

        if fmt_lower == "json":
            # Envelope passthrough
            if envelope is None:
                raise JobErrorException(
                    JobError(
                        code=JobErrorCode.VALIDATION_OPTION_UNSUPPORTED,
                        message="JSON format requires envelope input",
                        detail="Envelope with segments/words required for JSON output",
                    )
                )
            with open(out_path, "w", encoding="utf-8") as f:
                json.dump(envelope, f, indent=2)
            rendered.append(str(out_path))

        elif fmt_lower == "txt":
            # Full text from rows or envelope
            if rows is None:
                if envelope is None:
                    raise JobErrorException(
                        JobError(
                            code=JobErrorCode.VALIDATION_OPTION_UNSUPPORTED,
                            message="TXT format requires rows input",
                            detail="Rows with text/t0_ms/t1_ms or envelope required",
                        )
                    )
                # Extract text from envelope
                full_text = envelope.get("full_text", "")
                if not full_text:
                    segments = envelope.get("segments", [])
                    if segments:
                        full_text = " ".join(s.get("text", "") for s in segments)
                    else:
                        words = envelope.get("words", [])
                        if words:
                            full_text = " ".join(w.get("text", "") for w in words)
                        else:
                            raise JobErrorException(
                                JobError(
                                    code=JobErrorCode.VALIDATION_OPTION_UNSUPPORTED,
                                    message="No text content in envelope",
                                    detail="Envelope has no segments/words/full_text",
                                )
                            )
                text = full_text
            else:
                # Extract text from rows
                if not rows:
                    raise JobErrorException(
                        JobError(
                            code=JobErrorCode.VALIDATION_OPTION_UNSUPPORTED,
                            message="TXT format requires non-empty rows",
                            detail="Rows list is empty",
                        )
                    )
                text_parts = []
                for row in rows:
                    row_text = getattr(row, "text", None)
                    if row_text is None:
                        row_text = row.get("text") if isinstance(row, dict) else None
                    if row_text:
                        text_parts.append(row_text)
                text = " ".join(text_parts)

            with open(out_path, "w", encoding="utf-8") as f:
                f.write(text)
            rendered.append(str(out_path))

        elif fmt_lower in ('srt', 'vtt'):
            fmt_upper = fmt_lower.upper()
            if rows is None:
                rows = _subtitle_rows(envelope)
                if not rows:
                    raise JobErrorException(
                        JobError(
                            code=JobErrorCode.VALIDATION_OPTION_UNSUPPORTED,
                            message=f'{fmt_upper} format requires timestamped rows',
                            detail='Envelope has no words, tokens, or segments',
                        )
                    )

            if not rows:
                fmt_upper = fmt_lower.upper()
                raise JobErrorException(
                    JobError(
                        code=JobErrorCode.VALIDATION_OPTION_UNSUPPORTED,
                        message=f"{fmt_upper} format requires non-empty rows",
                        detail="Rows list is empty",
                    )
                )

            # Render timestamped content
            lines: list[str] = []

            for i, row in enumerate(rows, start=1):
                # Extract timestamps
                t0_ms = getattr(row, "t0_ms", None)
                t1_ms = getattr(row, "t1_ms", None)

                if t0_ms is None or t1_ms is None:
                    if isinstance(row, dict):
                        t0_ms = row.get("t0_ms")
                        t1_ms = row.get("t1_ms")
                    else:
                        # Try to get from generic attributes
                        t0_ms = getattr(row, "t0", None)
                        t1_ms = getattr(row, "t1", None)

                if t0_ms is None or t1_ms is None:
                    raise JobErrorException(
                        JobError(
                            code=JobErrorCode.VALIDATION_OPTION_UNSUPPORTED,
                            message=f"Row {i} missing timestamps",
                            detail=f"Row {i} has no t0_ms/t1_ms: {row}",
                        )
                    )

                t0_ms = int(t0_ms)
                t1_ms = int(t1_ms)

                # Extract text
                row_text = getattr(row, "text", None)
                if row_text is None and isinstance(row, dict):
                    row_text = row.get("text")
                if row_text is None:
                    raise JobErrorException(
                        JobError(
                            code=JobErrorCode.VALIDATION_OPTION_UNSUPPORTED,
                            message=f"Row {i} missing text",
                            detail=f"Row {i} has no text: {row}",
                        )
                    )

                if fmt_lower == "srt":
                    lines.append(str(i))
                    lines.append(f"{_ms_to_srt_time(t0_ms)} --> {_ms_to_srt_time(t1_ms)}")
                    lines.append(row_text)
                    lines.append("")

                else:  # vtt
                    lines.append(f"{_ms_to_vtt_time(t0_ms)} --> {_ms_to_vtt_time(t1_ms)}")
                    lines.append(row_text)
                    lines.append("")

            # Write output
            with open(out_path, "w", encoding="utf-8") as f:
                if fmt_lower == "srt":
                    # SRT: blank line after last entry is optional but common
                    content = "\n".join(lines)
                    f.write(content)
                else:
                    # VTT: requires WEBVTT header
                    content = "WEBVTT FILE\r\n\r\n" + "\r\n".join(lines)
                    f.write(content)

            rendered.append(str(out_path))

    return rendered


# ============================================================================
# Module exports
# ============================================================================

__all__ = [
    "plan_cuts",
    "keep_segments",
    "probe_duration_ms",
    "render_ad_free",
    "render_transcripts",
]
