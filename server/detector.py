"""LLM client for ad detection.

This module implements the ad-detector LLM layer (the 'detect' stage)
row. It provides:
- Prompt building (descriptor vs config fallback,)
- Context block assembly ( priority: job_options → youtube metadata → filename)
- LLM calls (openai/anthropic/ollama, hard timeout, retries)
- Payload parsing (tolerant JSON, ```-fenced support)
- Window executor (wires chunker.windows → LLM → spancompiler)

No API, no workers. Pure LLM client logic.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass
from typing import Any, Callable

import httpx


@dataclass
class LLMError(Exception):
    """Base exception for LLM-related errors."""

    code: str
    message: str


class LLMUnavailable(LLMError):
    """LLM endpoint is unavailable (timeout or connection error after retries)."""

    def __init__(self, message: str):
        super().__init__("detector.llm_unavailable", message)


class LLMTimeout(LLMError):
    """LLM call timed out after per-call timeout."""

    def __init__(self, message: str):
        super().__init__("detector.llm_timeout", message)


class ParseFailed(LLMError):
    """Failed to parse LLM payload."""

    def __init__(self, message: str):
        super().__init__("detector.parse_failed", message)


def build_system_prompt(descriptor: dict[str, Any], config: dict[str, Any]) -> str:
    """Build system prompt for LLM ad detection.

    : Prompt priority:
    - descriptor.detector.prompt if non-empty
    - config.llm.prompt if non-empty
    - Both empty => repo error idiom code detector.parse_failed (defensive)

    Args:
        descriptor: Model descriptor dict with optional 'detector' section.
        config: Config dict with 'llm' section.

    Returns:
        System prompt string.

    Raises:
        ParseFailed: If both descriptor.detector.prompt and config.llm.prompt are empty.
    """
    desc_prompt = ""
    try:
        detector_section = descriptor.get("detector", {})
        if isinstance(detector_section, dict):
            desc_prompt = detector_section.get("prompt", "") or ""
    except (AttributeError, TypeError):
        pass

    config_prompt = ""
    try:
        llm_section = config.get("llm", {})
        if isinstance(llm_section, dict):
            config_prompt = llm_section.get("prompt", "") or ""
    except (AttributeError, TypeError):
        pass

    if desc_prompt:
        return desc_prompt
    if config_prompt:
        return config_prompt

    # Defensive: both empty is repo error
    raise ParseFailed("Both descriptor.detector.prompt and config.llm.prompt are empty")


def build_context_block(
    job_options: dict[str, Any] | None,
    ingest_context: dict[str, Any] | None,
    config: dict[str, Any],
) -> str | None:
    """Build context block for LLM user message.

     priority (exactly one source):
    1. Explicit job_options.ad_detection.context
    2. YouTube title + description (from ingest_context) truncated to llm.context_max_chars
    3. Non-generic filename (config.is_generic_name,)

    Nothing informative => None (omit block).

    Args:
        job_options: Job options dict with optional ad_detection.context.
        ingest_context: Ingest context dict with 'title' and 'description'.
        config: Config dict with 'llm' and 'ingest' sections.

    Returns:
        Context block string with "CONTEXT:" prefix, or None to omit.
    """
    # 1. Explicit job_options.ad_detection.context
    if job_options:
        try:
            ad_det = job_options.get("ad_detection", {})
            if isinstance(ad_det, dict):
                explicit_ctx = ad_det.get("context", None)
                if explicit_ctx and isinstance(explicit_ctx, str) and explicit_ctx.strip():
                    return f"CONTEXT:\n{explicit_ctx.strip()}"
        except (AttributeError, TypeError):
            pass

    # 2. YouTube title + description (truncated to context_max_chars)
    if ingest_context:
        try:
            title = ingest_context.get("title", "") or ""
            description = ingest_context.get("description", "") or ""
            combined = f"{title}\n{description}".strip()
            if combined:
                max_chars = 2000  # default from config
                try:
                    llm_section = config.get("llm", {})
                    if isinstance(llm_section, dict):
                        max_chars = llm_section.get("context_max_chars", 2000) or 2000
                except (AttributeError, TypeError):
                    pass
                if len(combined) > max_chars:
                    combined = combined[:max_chars].strip()
                return f"CONTEXT:\n{combined}"
        except (AttributeError, TypeError):
            pass

    # 3. Non-generic filename (only if something informative)
    # Per: generic_name_patterns check
    #    If it matches a generic pattern, it's NOT informative
    try:
        ingest_section = config.get("ingest", {})
        if isinstance(ingest_section, dict):
            generic_patterns = ingest_section.get("generic_name_patterns", [])
            patterns = [re.compile(p, re.IGNORECASE) for p in generic_patterns]
    except (AttributeError, TypeError):
        patterns = []

    # We don't have the filename here - the caller must provide context
    # for this check. Since we can't determine filename informativeness
    # without external info, we skip this fallback.
    # In practice, the caller knows the filename and can decide.
    return None


def call_llm(
    system: str,
    user: str,
    *,
    config: dict[str, Any],
    http: Callable[[], httpx.Client] | None = None,
) -> str:
    """Call LLM API with style-specific request/response handling.

    Styles: openai, anthropic, ollama.
    Per-call HARD timeout = config.llm.timeout_seconds.
    Retries on 5xx/connect errors (not timeouts); total must not exceed 2x timeout.

    Args:
        system: System prompt.
        user: User message.
        config: Config dict with llm section (style, base_url, model, api_key, timeout_seconds, retries).
        http: HTTP client factory (default builds one with timeout). Injected for tests.

    Returns:
        LLM response text (content of assistant message).

    Raises:
        LLMTimeout: If per-call timeout exceeded.
        LLMUnavailable: If endpoint unreachable or exhausted retries.
    """
    llm_cfg = config.get("llm", {})
    style = (llm_cfg.get("style") or "openai").lower()
    base_url = llm_cfg.get("base_url") or ""
    model = llm_cfg.get("model") or ""
    api_key = llm_cfg.get("api_key") or ""
    timeout_seconds = llm_cfg.get("timeout_seconds", 120)
    retries = llm_cfg.get("retries", 1)

    if http is None:
        http = lambda: httpx.Client(timeout=timeout_seconds)

    # Build the client for this call
    client = http()

    # Retry loop: 5xx and connection errors only, not timeouts
    last_error: Exception | None = None
    num_retries = 0

    try:
        for attempt in range(retries + 1):
            try:
                if style == 'openai':
                    payload = {
                        'model': model,
                        'messages': [
                            {'role': 'system', 'content': system},
                            {'role': 'user', 'content': user},
                        ],
                    }
                    headers = {'Content-Type': 'application/json'}
                    if api_key:
                        headers['Authorization'] = f'Bearer {api_key}'

                    response = client.post(
                        f'{base_url}/chat/completions',
                        json=payload,
                        headers=headers,
                        timeout=timeout_seconds,
                    )
                    response.raise_for_status()
                    result = response.json()
                    return result['choices'][0]['message']['content']

                elif style == 'anthropic':
                    payload = {
                        'model': model,
                        'messages': [
                            {'role': 'user', 'content': user},
                        ],
                        'system': system,
                    }
                    headers = {
                        'Content-Type': 'application/json',
                        'x-api-key': api_key,
                        'anthropic-version': '2023-06-01',
                    }

                    response = client.post(
                        f'{base_url}/messages',
                        json=payload,
                        headers=headers,
                        timeout=timeout_seconds,
                    )
                    response.raise_for_status()
                    result = response.json()
                    return result['content'][0]['text']

                elif style == 'ollama':
                    payload = {
                        'model': model,
                        'prompt': f'System: {system}\n\nUser: {user}\n\nAssistant:',
                    }
                    headers = {'Content-Type': 'application/json'}

                    response = client.post(
                        f'{base_url}/api/generate',
                        json=payload,
                        headers=headers,
                        timeout=timeout_seconds,
                    )
                    response.raise_for_status()
                    result = response.json()
                    return result.get('response', '')

                else:
                    raise LLMUnavailable(f'Unknown LLM style: {style}')

            except httpx.TimeoutException as e:
                raise LLMTimeout(f'LLM call timed out after {timeout_seconds}s: {e}') from e
            except httpx.NetworkError as e:
                last_error = e
                num_retries += 1
                if num_retries > retries:
                    raise LLMUnavailable(f'LLM endpoint unreachable: {e}') from e
                time.sleep(0.1 * (2 ** (num_retries - 1)))
            except httpx.HTTPStatusError as e:
                if e.response.is_server_error and num_retries <= retries:
                    last_error = e
                    num_retries += 1
                    time.sleep(0.1 * (2 ** (num_retries - 1)))
                else:
                    last_error = e
                    raise LLMUnavailable(f'LLM API error {e.response.status_code}: {e}') from e
            except Exception as e:
                last_error = e
                raise LLMUnavailable(f'LLM error: {e}') from e

        if last_error:
            raise LLMUnavailable(
                f'LLM unavailable after {num_retries} retries: {last_error}'
            ) from last_error
        raise LLMUnavailable('LLM unavailable')
    finally:
        close = getattr(client, 'close', None)
        if callable(close):
            close()


def parse_llm_payload(raw: str) -> dict[str, Any] | None:
    """Parse LLM payload into structured dict.

    Expect: {"summary": str, "ads": [[start_ms, end_ms], ...]}
    Optional per-span confidence/evidence.

    Tolerate:
    - ```-fenced JSON (strips markdown code fences)
    - Absent/extra keys (tolerate)
    - Numeric strings in ads (convert to float)

    Args:
        raw: Raw LLM response text.

    Returns:
        Parsed dict with 'summary' and 'ads' keys, or None on parse failure.
    """
    if not raw:
        return None

    # Strip markdown code fences
    text = raw.strip()
    if text.startswith("```"):
        # Find and strip ```json or ``` and ```
        match = re.match(r"^```(?:\w*\n)?(.*?)```$", text, re.DOTALL)
        if match:
            text = match.group(1).strip()
        else:
            return None

    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None

    if not isinstance(data, dict):
        return None

    # Extract summary (optional in output, but we require it for notes)
    summary = data.get("summary", "")
    if not isinstance(summary, str):
        summary = ""

    # Extract ads array
    ads_raw = data.get("ads", [])
    if not isinstance(ads_raw, list):
        return None

    ads: list[list[float]] = []
    for item in ads_raw:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            continue
        try:
            start_ms = float(item[0])
            end_ms = float(item[1])
            ads.append([start_ms, end_ms])
        except (TypeError, ValueError):
            continue

    # Extract optional confidence and evidence arrays
    confidences_raw = data.get("confidences", [])
    if not isinstance(confidences_raw, list):
        confidences = []
    else:
        confidences = []
        for c in confidences_raw:
            try:
                confidences.append(float(c))
            except (TypeError, ValueError):
                pass

    evidence_raw = data.get("evidence", [])
    if not isinstance(evidence_raw, list):
        evidence = []
    else:
        evidence = [e for e in evidence_raw if isinstance(e, str)]

    return {
        "summary": summary,
        "ads": ads,
        "confidences": confidences,
        "evidence": evidence,
    }


def run_detection(
    windows: list[Any],
    *,
    descriptor: dict[str, Any],
    config: dict[str, Any],
    job_options: dict[str, Any] | None = None,
    ingest_context: dict[str, Any] | None = None,
    http: Callable[[], httpx.Client] | None = None,
) -> tuple[list[Any], dict[str, Any]]:
    """Run ad detection over windows.

    Per window:
    - User msg = whole-row timestamped lines + CONTEXT block when present
    - call_llm
    - parse (None counted in chunk_parse_failures)

    Pass all windows+outputs to spancompiler.compile_spans.

    Empty windows => delegate to compile_spans (raise, never call LLM).

    Args:
        windows: List of Window objects from chunker.build_windows().
        descriptor: Model descriptor dict.
        config: Config dict with llm section.
        job_options: Job options dict with optional ad_detection.context.
        ingest_context: Ingest context dict with 'title' and 'description'.
        http: HTTP client factory (injected for tests).

    Returns:
        Tuple of (spans, notes) from spancompiler.compile_spans.
        - spans: List of AdSpan objects
        - notes: Dict with chunk_parse_failures, llm_id, prompt_version, evidence
    """
    from .spancompiler import compile_spans, AdSpan

    # Empty windows => raise in compile_spans (per spec)
    if not windows:
        raise ParseFailed("Cannot detect ads in blank transcript")

    system = build_system_prompt(descriptor, config)
    prompt_hash = hashlib.sha1(system.encode("utf-8")).hexdigest()[:8]

    model_outputs: list[dict[str, Any] | None] = []
    llm_hard_failures = 0  # windows lost to LLMUnavailable/LLMTimeout

    for window in windows:
        # Build user message: timestamped transcript rows
        lines: list[str] = []
        for row in window.rows:
            try:
                text = getattr(row, "text", "") or ""
                t0 = getattr(row, "t0_ms", None)
                t1 = getattr(row, "t1_ms", None)
                if t0 is not None and t1 is not None:
                    lines.append(f"[{t0:.0f}-{t1:.0f}] {text}")
                else:
                    lines.append(text)
            except (AttributeError, TypeError):
                lines.append(str(row))

        user_content = "\n".join(lines)

        # Add context block if present
        context = build_context_block(job_options, ingest_context, config)
        if context:
            user_content = f"{context}\n\n{user_content}"

        try:
            raw_response = call_llm(system, user_content, config=config, http=http)
            parsed = parse_llm_payload(raw_response)
            if parsed is None:
                parsed = None  # Count as parse failure
            model_outputs.append(parsed)
        except LLMTimeout:
            # Count as parse failure (no output)
            llm_hard_failures += 1
            model_outputs.append(None)
        except LLMUnavailable:
            # Count as parse failure (no output)
            llm_hard_failures += 1
            model_outputs.append(None)

    # ALL-windows-LLM-down policy: a fully dead LLM endpoint is a FAILURE,
    # not a zero-ad transcript. Succeeding with zero spans + notes would
    # hand the caller ad-removed audio that was never actually
    # ad-removed. Partial failures keep the counted-notes behavior above.
    if llm_hard_failures == len(windows):
        raise LLMUnavailable(
            f"LLM detection failed for all {len(windows)} window(s) "
            "(unavailable or timed out)"
        )

    # Count parse failures
    chunk_parse_failures = sum(1 for o in model_outputs if o is None)

    # Call span compiler
    min_ad_seconds = 3.0
    try:
        cut_cfg = config.get("cut", {})
        if isinstance(cut_cfg, dict):
            min_ad_seconds = float(cut_cfg.get("min_ad_seconds", 3.0) or 3.0)
    except (TypeError, ValueError):
        pass

    spans, notes = compile_spans(
        windows,
        model_outputs,
        min_ad_seconds=min_ad_seconds,
        llm_id=config.get("llm", {}).get("model", "") or "unknown",
        prompt_version=prompt_hash,
    )

    # Merge chunk_parse_failures into notes
    notes["chunk_parse_failures"] = chunk_parse_failures

    return spans, notes
