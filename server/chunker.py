"""Chunker: build windows from timestamped transcript rows.

This module implements the pure-logic chunker for the ad-detector stage
per the detect-stage contract. It operates on timestamped transcript
rows (segments/words/tokens with t0_ms, t1_ms) and builds windows for
LLM ad detection, with ~20% tail overlap for boundary-spanning ads.

No LLM client, HTTP, or file I/O in this module — pure logic only.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TypeVar

# Type variable for row data (timestamped transcript segments/words/tokens)
Row = TypeVar("Row")


@dataclass
class Window:
    """A chunk of timestamped transcript rows for LLM ad detection.

    Args:
        rows: List of timestamped transcript rows the model would see,
              in chronological order.
        window_start_ms: Start timestamp of this window in milliseconds.
        window_end_ms: End timestamp of this window in milliseconds.
    """

    rows: list[Row]
    window_start_ms: float
    window_end_ms: float


def estimate_row_tokens(row: Row) -> int:
    """Estimate token count for a transcript row.

    Uses a simple heuristic: approximately 1 token per 4 characters.
    This is deterministic and replaceable later (e.g., with a real tokenizer).

    Args:
        row: A transcript row with a 'text' field containing the transcript text.

    Returns:
        Estimated token count (len(text) // 4).
    """
    text = getattr(row, "text", "")
    if isinstance(text, str):
        return len(text) // 4
    return 0


def build_windows(
    rows: list[Row],
    *,
    max_chunk_tokens: int,
    overlap_ratio: float = 0.2,
) -> list[Window]:
    """Build windows of transcript rows for LLM ad detection.

    Windows are built to fit within max_chunk_tokens (estimated),
    with ~20% tail overlap so ad runs straddling boundaries are re-seen.

    Detect-stage chunking rules:
    - Windows contain WHOLE timestamp rows (never partial).
    - Accumulate rows while estimated tokens <= max_chunk_tokens.
    - ~20% tail overlap for boundary-spanning ads.
    - A single row exceeding the budget gets its own window.
    - Deterministic; no infinite loops (guarantees progress even with
      zero-width overlap edges).

    Args:
        rows: List of timestamped transcript rows (segments/words/tokens).
              Each row must have a 'text' field and t0_ms/t1_ms timestamps.
        max_chunk_tokens: Maximum estimated tokens per window.
        overlap_ratio: Fraction of previous window to overlap (default 0.2).

    Returns:
        List of Window objects, each containing a list of rows and
        the window's time range.

    Raises:
        ValueError: If overlap_ratio is not in [0, 1).
    """
    if overlap_ratio < 0 or overlap_ratio >= 1:
        raise ValueError(f"overlap_ratio must be in [0, 1), got {overlap_ratio}")

    if not rows:
        return []

    windows: list[Window] = []
    i = 0
    n = len(rows)

    while i < n:
        window_rows: list[Row] = []
        total_tokens = 0
        row_start_ms = None
        row_end_ms = None

        # Accumulate rows while within budget
        while i < n:
            row = rows[i]
            row_tokens = estimate_row_tokens(row)

            # Check if adding this row would exceed budget
            if total_tokens + row_tokens > max_chunk_tokens:
                # If this is the first row in window, it must fit alone
                # (rule: single row exceeding budget gets its own window)
                if not window_rows:
                    window_rows.append(row)
                    row_start_ms = getattr(row, "t0_ms", 0)
                    row_end_ms = getattr(row, "t1_ms", row_start_ms)
                    i += 1
                    break
                # Otherwise, stop here — this row goes in the next window
                break

            window_rows.append(row)
            total_tokens += row_tokens

            if row_start_ms is None:
                row_start_ms = getattr(row, "t0_ms", 0)
            row_end_ms = getattr(row, "t1_ms", row_start_ms)

            i += 1

        if not window_rows:
            # Safety: should not happen, but guard against infinite loop
            break

        window = Window(
            rows=window_rows,
            window_start_ms=row_start_ms or 0,
            window_end_ms=row_end_ms or 0,
        )
        windows.append(window)

        # Calculate overlap: remove ~overlap_ratio from the end of this window
        # so the next window starts earlier (overlapping)
        if len(window_rows) > 1 and i < n:
            overlap_count = max(1, int(len(window_rows) * overlap_ratio))
            # Move index back to create overlap
            i -= overlap_count
            if i < 0:
                i = 0

    return windows
