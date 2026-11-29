"""Span compiler: convert LLM ad detection outputs to canonical span lists.

This module implements the span compiler for the ad-detector stage
per the detect-stage contract. It processes LLM outputs (ad spans
in milliseconds) and produces canonical AdSpan objects with proper
clamping, snapping, sorting, and merging.

No LLM client, HTTP, or file I/O in this module — pure logic only.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .errors import (
    JobErrorCode,
    JobErrorException,
    JobError,
)

# Type alias for row data (timestamped transcript segments/words/tokens)
Row = Any


@dataclass
class AdSpan:
    """A canonical ad detection span.

    Args:
        t0_ms: Start timestamp in milliseconds.
        t1_ms: End timestamp in milliseconds.
        confidence: Optional confidence score from the LLM (0.0-1.0).
        evidence: Optional evidence text explaining why this span was flagged.
    """

    t0_ms: int
    t1_ms: int
    confidence: float | None = None
    evidence: str | None = None


@dataclass
class Window:
    """A window of transcript rows for LLM processing."""

    rows: list[Row]
    window_start_ms: float
    window_end_ms: float


def _clamp_to_window(t_ms: float, window: Window) -> float:
    """Clamp a timestamp to the window's time range.

    Args:
        t_ms: Timestamp in milliseconds.
        window: The Window to clamp to.

    Returns:
        Clamped timestamp within [window.window_start_ms, window.window_end_ms].
    """
    return max(window.window_start_ms, min(t_ms, window.window_end_ms))


def _snap_to_row_boundary(
    t_ms: float,
    window_rows: list[Row],
    window_start_ms: float,
    window_end_ms: float,
    is_start: bool,
) -> float:
    """Snap a timestamp to the nearest row boundary.

    Ties resolve toward KEEPING audio:
    - For start: prefer LATER boundary (toward window end)
    - For end: prefer EARLIER boundary (toward window start)

    Args:
        t_ms: Timestamp in milliseconds.
        window_rows: The rows in the window, in chronological order.
        window_start_ms: The window's start time in milliseconds.
        window_end_ms: The window's end time in milliseconds.
        is_start: True if snapping a start boundary, False for end.

    Returns:
        Timestamp snapped to a row boundary (t0_ms or t1_ms of some row).
    """
    if not window_rows:
        return t_ms

    # Get all boundaries (t0_ms and t1_ms of each row)
    boundaries: list[tuple[float, str]] = []
    for row in window_rows:
        t0 = getattr(row, "t0_ms", 0)
        t1 = getattr(row, "t1_ms", t0)
        boundaries.append((t0, "start"))
        boundaries.append((t1, "end"))

    # Find the boundary closest to t_ms
    # If tie, prefer based on is_start:
    # - start: prefer LATER (toward window end)
    # - end: prefer EARLIER (toward window start)
    best_boundary = boundaries[0][0]
    best_diff = abs(boundaries[0][0] - t_ms)

    for boundary_ms, boundary_type in boundaries[1:]:
        diff = abs(boundary_ms - t_ms)
        if diff < best_diff:
            best_diff = diff
            best_boundary = boundary_ms
        elif diff == best_diff:
            # Tie: prefer boundary that keeps more audio
            if is_start:
                # For start: prefer LATER (closer to window end)
                if boundary_ms > best_boundary:
                    best_boundary = boundary_ms
            else:
                # For end: prefer EARLIER (closer to window start)
                if boundary_ms < best_boundary:
                    best_boundary = boundary_ms

    return best_boundary


def _coerce_to_int_ms(t_ms: float) -> int:
    """Coerce a timestamp to integer milliseconds.

    Args:
        t_ms: Timestamp in milliseconds (float).

    Returns:
        Integer milliseconds (rounded to nearest).
    """
    return round(t_ms)


def _merge_spans(spans: list[AdSpan]) -> list[AdSpan]:
    """Merge overlapping or adjacent spans.

    Args:
        spans: List of AdSpan objects (must be sorted by t0_ms).

    Returns:
        List of merged AdSpan objects.
    """
    if not spans:
        return []

    merged: list[AdSpan] = []
    current = spans[0]

    for span in spans[1:]:
        # Check if spans overlap or are adjacent
        if span.t0_ms <= current.t1_ms:
            # Merge: extend current span
            current = AdSpan(
                t0_ms=current.t0_ms,
                t1_ms=max(current.t1_ms, span.t1_ms),
                confidence=current.confidence if span.confidence is None else span.confidence,
                evidence=span.evidence if span.evidence else current.evidence,
            )
        else:
            merged.append(current)
            current = span

    merged.append(current)
    return merged


def _sort_spans(spans: list[AdSpan]) -> list[AdSpan]:
    """Sort spans by start time.

    Args:
        spans: List of AdSpan objects.

    Returns:
        List of AdSpan objects sorted by t0_ms.
    """
    return sorted(spans, key=lambda s: s.t0_ms)


def compile_spans(
    windows: list[Window],
    model_outputs: list[dict[str, Any] | None],
    *,
    min_ad_seconds: float,
    llm_id: str,
    prompt_version: str,
) -> tuple[list[AdSpan], dict[str, Any]]:
    """Compile LLM ad detection outputs into canonical span lists.

    Detect-stage rules:
    - Per-window model output is {"summary": str, "ads": [[start_ms, end_ms], ...]}
      plus optional per-span confidence/evidence.
    - Windows with output None (parse failures) contribute to
      detector_notes["chunk_parse_failures"] count.
    - Returned ranges are:
      - Clamped to the window the model actually saw
      - Snapped to real timestamp-row boundaries (ties resolve toward keeping audio)
      - Coerced to int ms
      - Sorted
      - Merged (overlapping/adjacent)
    - Spans shorter than min_ad_seconds are dropped as false positives.
    - Blank transcript input raises a taxonomy-style error (hard failure, never "no ads").

    Args:
        windows: List of Window objects from build_windows().
        model_outputs: List of LLM outputs, one per window.
            Each is a dict with keys:
            - "summary": str
            - "ads": list of [start_ms, end_ms] pairs
            - Optionally: "confidences": list of floats
            - Optionally: "evidence": list of strings
            Or None if parsing failed.
        min_ad_seconds: Minimum ad duration in seconds (default from config).
        llm_id: The LLM model ID used for detection.
        prompt_version: The prompt version string used.

    Returns:
        Tuple of (ad_spans, detector_notes) where:
        - ad_spans: List of AdSpan objects (sorted, merged, clamped, snapped)
        - detector_notes: Dict with keys:
            - "chunk_parse_failures": int
            - "llm_id": str
            - "prompt_version": str
            - "evidence": list of evidence strings for removed segments:
              for each surviving span, the concatenated texts of transcript
              rows overlapping it, plus any LLM-provided evidence strings
              (additive).

    Raises:
        JobErrorException: If the transcript is blank -- an empty windows
            list (no rows at all) -- or if windows and model_outputs have
            different lengths. Whitespace-only row texts count as content by
            design (binding adjudication); blank means truly empty.
    """
    min_ad_ms = min_ad_seconds * 1000
    parse_failures = 0
    all_spans: list[AdSpan] = []
    evidence_list: list[str] = []

    # Detect-stage rule: a blank transcript must RAISE, never silently return "no ads".
    # An empty windows list means the transcript produced no rows at all --
    # blank by definition -- so it goes through the same all-blank check
    # (with no windows, all_blank stays True and we raise below).
    all_blank = True
    for window in windows:
        if window.rows:  # Only check non-empty windows
            for row in window.rows:
                row_text = getattr(row, "text", "")
                if isinstance(row_text, str) and row_text != "":
                    all_blank = False
                    break
            if not all_blank:
                break
    if all_blank:
        raise JobErrorException(
            JobError(
                code=JobErrorCode.DETECTOR_PARSE_FAILED,
                message="Cannot detect ads in blank transcript",
                detail="LLM cannot process empty transcript",
            )
        )

    # Check length match - zip silently truncates, so raise explicitly
    if len(windows) != len(model_outputs):
        raise JobErrorException(
            JobError(
                code=JobErrorCode.DETECTOR_PARSE_FAILED,
                message="Window/model_outputs length mismatch",
                detail=f"windows has {len(windows)} elements, model_outputs has {len(model_outputs)}",
            )
        )
    for window, model_output in zip(windows, model_outputs):
        if model_output is None:
            parse_failures += 1
            continue
        if not isinstance(model_output, dict):
            parse_failures += 1
            continue

        # Parse ads from model output
        ads = model_output.get("ads", [])
        if not isinstance(ads, list):
            parse_failures += 1
            continue

        # Get optional confidence and evidence
        confidences = model_output.get("confidences", [])
        if not isinstance(confidences, list):
            confidences = []

        evidence_list_for_window = model_output.get("evidence", [])
        if not isinstance(evidence_list_for_window, list):
            evidence_list_for_window = []

        # Process each ad span
        for i, ad in enumerate(ads):
            if not isinstance(ad, (list, tuple)) or len(ad) != 2:
                continue

            try:
                start_ms = float(ad[0])
                end_ms = float(ad[1])
            except (TypeError, ValueError):
                continue

            # Clamp to window time range
            start_ms = _clamp_to_window(start_ms, window)
            end_ms = _clamp_to_window(end_ms, window)

            # Snap to row boundaries
            start_ms = _snap_to_row_boundary(
                start_ms, window.rows, window.window_start_ms, window.window_end_ms, is_start=True
            )
            end_ms = _snap_to_row_boundary(
                end_ms, window.rows, window.window_start_ms, window.window_end_ms, is_start=False
            )

            # Coerce to int ms
            start_ms = _coerce_to_int_ms(start_ms)
            end_ms = _coerce_to_int_ms(end_ms)

            # Skip if invalid (end <= start after processing)
            if end_ms <= start_ms:
                continue

            # Get confidence and evidence
            confidence = None
            if i < len(confidences):
                try:
                    confidence = float(confidences[i])
                except (TypeError, ValueError):
                    pass

            evidence = None
            if i < len(evidence_list_for_window):
                ev = evidence_list_for_window[i]
                if isinstance(ev, str) and ev:
                    evidence = ev

            all_spans.append(
                AdSpan(
                    t0_ms=start_ms,
                    t1_ms=end_ms,
                    confidence=confidence,
                    evidence=evidence,
                )
            )

        # Collect evidence from removed segments
        for ev in evidence_list_for_window:
            if isinstance(ev, str) and ev:
                evidence_list.append(ev)

    # Sort spans by start time
    all_spans = _sort_spans(all_spans)

    # Merge overlapping/adjacent spans
    all_spans = _merge_spans(all_spans)

    # Now drop merged spans shorter than min_ad_seconds (per the detect-stage clause order)
    all_spans = [span for span in all_spans if span.t1_ms - span.t0_ms >= min_ad_ms]

    # Detect-stage rule: evidence for the removed segments = the transcript ROW TEXTS
    # actually covered by each surviving (to-be-cut) span. For every surviving
    # span, concatenate the texts of all rows (across all windows) that
    # strictly overlap its time range, in chronological order. LLM-provided
    # evidence strings collected above stay additive alongside the row texts.
    if all_spans:
        all_rows = [row for window in windows for row in window.rows]
        chronological_rows = sorted(
            all_rows, key=lambda r: getattr(r, "t0_ms", 0.0)
        )
        for span in all_spans:
            row_text_parts: list[str] = []
            for row in chronological_rows:
                r0 = getattr(row, "t0_ms", None)
                r1 = getattr(row, "t1_ms", None)
                if not isinstance(r0, (int, float)) or not isinstance(r1, (int, float)):
                    continue
                # Strict overlap: rows merely touching a span boundary are excluded.
                if r0 < span.t1_ms and r1 > span.t0_ms:
                    text = getattr(row, "text", "")
                    if isinstance(text, str) and text.strip():
                        row_text_parts.append(text.strip())
            if row_text_parts:
                evidence_list.append(" ".join(row_text_parts))

    notes = {
        "chunk_parse_failures": parse_failures,
        "llm_id": llm_id,
        "prompt_version": prompt_version,
        "evidence": evidence_list,
    }

    return all_spans, notes
