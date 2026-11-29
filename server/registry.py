"""Model registry module for transcribe-server.

This module provides:
- Pydantic v2 descriptor schema for model manifests
- Registry class to scan models_dir and build the available model list
- Helper methods for API payload generation and option menu derivation
"""

from __future__ import annotations

import json
import logging
import pathlib
import re
from pathlib import Path
from typing import Any, Protocol, Literal, TypedDict, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, model_validator, field_validator
from typing_extensions import Self

# logger module for logging warnings
logger = logging.getLogger(__name__)


# ============================================================================ #
# Capability and language models 
# ============================================================================ #

class Capabilities(BaseModel):
    """Model capabilities ."""
    model_config = ConfigDict(extra="forbid", strict=True)

    timestamp_kinds: list[Literal["none", "segment", "word", "token"]]
    translate: bool
    diarize: bool
    vad: bool
    pnc: bool
    itn: bool
    streaming: bool
    max_audio_ms: Optional[int] = None


class Languages(BaseModel):
    """Language support ."""
    model_config = ConfigDict(extra="forbid", strict=True)

    auto_detect: bool
    list: list[str]
    task_translate: bool


class ModelOption(BaseModel):
    """A single model option definition."""
    model_config = ConfigDict(extra="forbid", strict=True)

    type: Literal["enum", "int", "bool"]
    description: Optional[str] = None
    values: Optional[list[Union[str, int]]] = None  # for enum
    min: Optional[int] = None  # for int
    max: Optional[int] = None  # for int
    default: Any = None


class Detector(BaseModel):
    """Ad-detector configuration for a model."""
    model_config = ConfigDict(extra="forbid", strict=True)

    prompt: str


class ModelDescriptor(BaseModel):
    """Model descriptor schema for model manifests."""
    model_config = ConfigDict(extra="forbid", strict=True)

    id: str
    family: str
    variant: Optional[str] = None
    gguf: str
    capabilities: Capabilities
    languages: Languages
    model_options: dict[str, ModelOption] = Field(default_factory=dict)
    transcript_formats: list[str]
    detector: Optional[Detector] = None

    @field_validator("id", "family", "gguf")
    @classmethod
    def _non_empty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("must be a non-empty string")
        return v


# ============================================================================ #
# Registry class
# ============================================================================ #

class Registry:
    """Model registry that scans models_dir for descriptor files."""

    def __init__(self) -> None:
        self.available: list[ModelDescriptor] = []
        self.excluded: list[dict[str, Any]] = []

    def scan(self, models_dir: str | Path, *, gguf_check: bool = True) -> Self:
        """Scan models_dir for descriptor JSON files.

        Args:
            models_dir: Path to directory containing descriptor JSON files.
            gguf_check: If True, verify that the referenced GGUF file exists.
                        If False, skip the GGUF check (useful for testing).

        Returns:
            Self with available and excluded populated.
        """
        models_path = Path(models_dir)

        if not models_path.exists():
            logger.warning(f"models_dir does not exist: {models_dir}")
            return self

        # Find all JSON files, sorted for determinism
        json_files = sorted(models_path.glob("*.json"))

        for json_path in json_files:
            filename = json_path.name

            # Parse JSON
            try:
                with open(json_path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
            except json.JSONDecodeError as e:
                logger.warning(f"Invalid JSON in {filename}: {e}")
                self.excluded.append({"file": filename, "id": None, "reason": f"Invalid JSON: {e}"})
                continue
            except OSError as e:
                logger.warning(f"Cannot read {filename}: {e}")
                self.excluded.append({"file": filename, "id": None, "reason": f"Cannot read file: {e}"})
                continue

            if not isinstance(raw, dict):
                logger.warning(f"{filename}: Root must be a JSON object")
                self.excluded.append({"file": filename, "id": None, "reason": "Root must be a JSON object"})
                continue

            # Extract id for logging
            descriptor_id = raw.get("id", None)

            # Validate against schema
            try:
                descriptor = ModelDescriptor.model_validate(raw)
            except Exception as e:
                reason = f"Validation error: {e}"
                logger.warning(f"{filename} (id={descriptor_id}): {reason}")
                self.excluded.append({"file": filename, "id": descriptor_id, "reason": reason})
                continue

            # Filename stem must equal descriptor.id — the dispatcher/worker
            # resolve models_dir/<model_id>.json by id alone.
            stem = json_path.stem
            if descriptor.id != stem:
                reason = (
                    f"id '{descriptor.id}' must equal filename stem '{stem}'"
                )
                logger.warning(f"{filename} (id={descriptor.id}): {reason}")
                self.excluded.append(
                    {"file": filename, "id": descriptor.id, "reason": reason}
                )
                continue

            # Check GGUF file exists (if requested)
            if gguf_check:
                gguf_path = self._resolve_gguf_path(descriptor, models_path)
                if not gguf_path.exists():
                    reason = f"model file missing: {descriptor.gguf}"
                    logger.warning(f"{filename} (id={descriptor.id}): {reason}")
                    self.excluded.append({"file": filename, "id": descriptor.id, "reason": reason})
                    continue

            self.available.append(descriptor)

        # Now handle duplicates: collect all ids, remove ALL if any duplicate
        ids_seen: dict[str, list[ModelDescriptor]] = {}
        for desc in self.available:
            ids_seen.setdefault(desc.id, []).append(desc)

        duplicate_ids = {id_ for id_, descs in ids_seen.items() if len(descs) > 1}

        if duplicate_ids:
            new_available = []
            for desc in self.available:
                if desc.id in duplicate_ids:
                    logger.warning(f"Duplicate descriptor id '{desc.id}' in {desc.id}.json: ALL conflicting descriptors excluded")
                    self.excluded.append({"file": f"{desc.id}.json", "id": desc.id, "reason": f"Duplicate descriptor id '{desc.id}'"})
                else:
                    new_available.append(desc)
            self.available = new_available

        return self

    def _resolve_gguf_path(self, descriptor: ModelDescriptor, models_path: Path) -> Path:
        """Resolve a GGUF path against models_dir."""
        gguf = descriptor.gguf
        if pathlib.Path(gguf).is_absolute():
            return Path(gguf)
        return models_path / gguf

    def by_id(self, model_id: str) -> ModelDescriptor | None:
        """Look up a descriptor by id.

        Returns None if not available or excluded.
        """
        for desc in self.available:
            if desc.id == model_id:
                return desc
        return None

    def to_api_payload(self) -> list[dict[str, Any]]:
        """Convert to API payload shape for GET /models.

        Each entry includes:
        - All descriptor fields (id, family, variant, gguf, capabilities, languages, model_options, transcript_formats, detector)
        - availability: true (all entries in available are available)

        Returns:
            List of dicts matching the shape the API will serve.
        """
        result = []
        for desc in self.available:
            payload = {
                "id": desc.id,
                "family": desc.family,
                "variant": desc.variant,
                "gguf": desc.gguf,
                "capabilities": {
                    "timestamp_kinds": desc.capabilities.timestamp_kinds,
                    "translate": desc.capabilities.translate,
                    "diarize": desc.capabilities.diarize,
                    "vad": desc.capabilities.vad,
                    "pnc": desc.capabilities.pnc,
                    "itn": desc.capabilities.itn,
                    "streaming": desc.capabilities.streaming,
                    "max_audio_ms": desc.capabilities.max_audio_ms,
                },
                "languages": {
                    "auto_detect": desc.languages.auto_detect,
                    "list": desc.languages.list,
                    "task_translate": desc.languages.task_translate,
                },
                "model_options": {
                    name: self._option_to_dict(opt)
                    for name, opt in desc.model_options.items()
                },
                "transcript_formats": desc.transcript_formats,
                "detector": {"prompt": desc.detector.prompt} if desc.detector else None,
                "availability": True,
            }
            result.append(payload)
        return result

    def _option_to_dict(self, opt: ModelOption) -> dict[str, Any]:
        """Convert ModelOption to API-facing dict."""
        result = {"type": opt.type}
        if opt.description:
            result["description"] = opt.description
        if opt.type == "enum" and opt.values:
            result["values"] = opt.values
        if opt.type == "int":
            if opt.min is not None:
                result["min"] = opt.min
            if opt.max is not None:
                result["max"] = opt.max
        if opt.default is not None:
            result["default"] = opt.default
        return result

    def option_menu(self, descriptor: ModelDescriptor) -> dict[str, Any]:
        """Generate API-facing option menu from descriptor ().

        The menu includes:
        - timestamps: enum from capabilities.timestamp_kinds (only if more than ['none'])
        - threads: int always (min 1, max 64, default 4, description 'compute threads')
        - language: enum ['auto']+languages.list when auto_detect or len(list)>1, omitted otherwise
        - task: enum ['transcribe','translate'] ONLY when languages.task_translate or capabilities.translate
        - All entries from model_options (those win on name collision, logged)

        Args:
            descriptor: The model descriptor.

        Returns:
            Dict mapping option names to their definitions.
        """
        menu: dict[str, Any] = {}

        # Threads option (always present)
        menu["threads"] = {
            "type": "int",
            "min": 1,
            "max": 64,
            "default": 4,
            "description": "compute threads",
        }

        # Timestamps option (only if timestamp kinds include more than just 'none')
        kinds = descriptor.capabilities.timestamp_kinds
        if len(kinds) > 1 or kinds != ["none"]:
            # Order: none, segment, word, token (stable)
            ordered = ["none", "segment", "word", "token"]
            available = [k for k in ordered if k in kinds]
            if available:
                menu["timestamps"] = {
                    "type": "enum",
                    "values": available,
                    "default": available[0] if available else "none",
                    "description": "timestamp granularity",
                }

        # Language option (only if auto_detect or multiple languages)
        langs = descriptor.languages
        if langs.auto_detect or len(langs.list) > 1:
            menu["language"] = {
                "type": "enum",
                "values": ["auto"] + langs.list,
                "default": "auto" if langs.auto_detect else langs.list[0],
                "description": "input language",
            }

        # Task option (only if task_translate or capabilities.translate)
        if langs.task_translate or descriptor.capabilities.translate:
            menu["task"] = {
                "type": "enum",
                "values": ["transcribe", "translate"],
                "default": "transcribe",
                "description": "transcription task",
            }

        # Model options (these win on name collision)
        for name, opt in descriptor.model_options.items():
            if name in menu:
                logger.warning(f"Model option '{name}' in {descriptor.id} shadows registry-derived option: overwriting")
            menu[name] = self._option_to_dict(opt)

        return menu

    def validate_model_options(
        self, descriptor: ModelDescriptor, options: dict[str, Any]
    ) -> list[str]:
        """Validate model options against descriptor.

        Checks:
        - Unknown option names (name them)
        - Values violating the derived menu + declared model_options
          (enum membership, int ranges, bool type)

        Args:
            descriptor: The model descriptor.
            options: User-provided options dict.

        Returns:
            List of problem messages (empty = valid).
        """
        problems: list[str] = []
        menu = self.option_menu(descriptor)

        # Check for unknown option names
        known_options = set(menu.keys())
        unknown = set(options.keys()) - known_options
        for name in sorted(unknown):
            problems.append(f"unknown option '{name}'")

        # Validate each provided option
        for name, value in options.items():
            if name not in menu:
                continue  # already reported as unknown

            opt_def = menu[name]
            opt_type = opt_def.get("type")

            if opt_type == "enum":
                values = opt_def.get("values", [])
                if value not in values:
                    problems.append(f"option '{name}': value '{value}' not in {values}")

            elif opt_type == "int":
                if not isinstance(value, int) or isinstance(value, bool):
                    problems.append(f"option '{name}': expected int, got {type(value).__name__}")
                else:
                    min_val = opt_def.get("min")
                    max_val = opt_def.get("max")
                    if min_val is not None and value < min_val:
                        problems.append(f"option '{name}': value {value} < minimum {min_val}")
                    if max_val is not None and value > max_val:
                        problems.append(f"option '{name}': value {value} > maximum {max_val}")

            elif opt_type == "bool":
                if not isinstance(value, bool):
                    problems.append(f"option '{name}': expected bool, got {type(value).__name__}")

        return problems


# ============================================================================ #
# CapabilityProbe protocol (for cross-checking descriptors with real bindings)
# ============================================================================ #

class CapabilityProbe(Protocol):
    """Protocol for capability probe from a real model binding.

    Implementations come from native bindings (not here).
    """

    @property
    def arch(self) -> str:
        """Model architecture name (e.g., 'whisper', 'parakeet')."""
        ...

    @property
    def variant(self) -> str:
        """Model variant name."""
        ...

    @property
    def native_sample_rate(self) -> int:
        """Native sample rate in Hz."""
        ...

    @property
    def max_timestamp_kind(self) -> Literal["none", "segment", "word", "token"]:
        """Maximum timestamp granularity supported."""
        ...

    @property
    def supports_language_detect(self) -> bool:
        """Whether the model can auto-detect language."""
        ...

    @property
    def supports_translate(self) -> bool:
        """Whether the model supports translate task."""
        ...

    @property
    def supports_streaming(self) -> bool:
        """Whether the model supports streaming mode."""
        ...

    @property
    def max_audio_ms(self) -> int | None:
        """Maximum audio duration in ms, or None if unlimited."""
        ...

    def supports(self, feature: str) -> bool:
        """Check if the model supports a feature (diarization, pnc, itn)."""
        ...


def crosscheck_descriptor(
    descriptor: ModelDescriptor, probe: CapabilityProbe
) -> list[str]:
    """Cross-check descriptor against real probe capabilities.

    Args:
        descriptor: The descriptor from models/*.json.
        probe: The actual binding's capability probe.

    Returns:
        List of mismatch strings (empty = agree).
    """
    mismatches: list[str] = []

    # Arch mismatch
    if probe.arch.lower() != descriptor.family.lower():
        mismatches.append(f"arch mismatch: descriptor says '{descriptor.family}', probe reports '{probe.arch}'")

    # Variant mismatch (if descriptor has variant)
    if descriptor.variant is not None and probe.variant.lower() != descriptor.variant.lower():
        mismatches.append(f"variant mismatch: descriptor says '{descriptor.variant}', probe reports '{probe.variant}'")

    # Timestamp kinds mismatch
    kind_to_probe = {
        "none": "none",
        "segment": "segment",
        "word": "word",
        "token": "token",
    }
    desc_kinds = descriptor.capabilities.timestamp_kinds
    probe_max = probe.max_timestamp_kind

    # Check if probe max is in descriptor kinds
    if probe_max not in desc_kinds:
        mismatches.append(f"timestamp_kinds mismatch: descriptor says {desc_kinds}, probe reports max '{probe_max}'")

    # Check for extra kinds in descriptor that probe doesn't support
    for kind in desc_kinds:
        if kind == "none":
            continue  # always supported
        if kind == "segment" and probe_max not in ("segment", "word", "token"):
            mismatches.append(f"timestamp_kinds mismatch: descriptor says '{kind}', probe max is '{probe_max}'")
        elif kind == "word" and probe_max not in ("word", "token"):
            mismatches.append(f"timestamp_kinds mismatch: descriptor says '{kind}', probe max is '{probe_max}'")
        elif kind == "token" and probe_max != "token":
            mismatches.append(f"timestamp_kinds mismatch: descriptor says '{kind}', probe max is '{probe_max}'")

    # Translate capability
    if probe.supports_translate != descriptor.capabilities.translate:
        mismatches.append(f"translate capability mismatch: descriptor says {descriptor.capabilities.translate}, probe reports {probe.supports_translate}")

    # Diarize capability
    if probe.supports("diarization") != descriptor.capabilities.diarize:
        mismatches.append(f"diarize capability mismatch: descriptor says {descriptor.capabilities.diarize}, probe reports {probe.supports('diarization')}")

    # Streaming capability
    if probe.supports_streaming != descriptor.capabilities.streaming:
        mismatches.append(f"streaming capability mismatch: descriptor says {descriptor.capabilities.streaming}, probe reports {probe.supports_streaming}")

    # max_audio_ms (allow None to match any probe value)
    if descriptor.capabilities.max_audio_ms is not None:
        probe_max_audio = probe.max_audio_ms
        if probe_max_audio is not None and probe_max_audio != descriptor.capabilities.max_audio_ms:
            mismatches.append(f"max_audio_ms mismatch: descriptor says {descriptor.capabilities.max_audio_ms}, probe reports {probe_max_audio}")

    # Language detect
    if probe.supports_language_detect != descriptor.languages.auto_detect:
        mismatches.append(f"auto_detect mismatch: descriptor says {descriptor.languages.auto_detect}, probe reports {probe.supports_language_detect}")

    return mismatches
