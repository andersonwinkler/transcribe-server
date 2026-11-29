"""Configuration management for transcribe-server."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Optional

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)


class RuntimeConfig(BaseModel):
    """Runtime configuration section."""

    model_config = ConfigDict(extra="forbid", strict=True)

    host: str = "127.0.0.1"
    port: int = 8010
    pool_size: int = 1
    work_dir: Optional[str] = None
    max_upload_bytes: int = 1073741824
    max_fetch_bytes: int = 1073741824
    job_ttl_seconds: int = 86400
    # Idle model residency INSIDE a live worker: > 0 unloads the resident
    # model after this many seconds without a job (the worker process stays
    # up and reloads on the next job). 0 = disabled — residency is then
    # bounded only by worker_idle_exit_seconds (the worker exits and frees
    # the model). Wiring: runtime -> Supervisor WorkerCtx -> worker_loop
    # -> _ModelRuntime.keep_alive_seconds.
    model_keep_alive_seconds: int = 0
    worker_idle_exit_seconds: int = 3600
    progress_stall_seconds: int = 1800
    backend: str = "auto"
    device: Optional[int] = None


class CutConfig(BaseModel):
    """Cut configuration section."""

    model_config = ConfigDict(extra="forbid", strict=True)

    merge_gap_ms: int = 2000
    margin_ms: int = 150
    min_ad_seconds: int = 3
    # Ad-free-audio container for the <job_id>_ad_free.<ext> artifact.
    # Validated against cutter.FORMAT_EXT_MAP (the containers the cutter can
    # actually render) so a garbage value fails load_config, not a job.
    format: str = "flac"

    @field_validator("format")
    @classmethod
    def _known_container(cls, value: str) -> str:
        """Reject containers the cutter cannot render (load-time validation)."""
        # Lazy import: keeps the config import graph light (cutter -> errors
        # only, so no cycle either way).
        from .cutter import FORMAT_EXT_MAP

        if value.lower() not in FORMAT_EXT_MAP:
            raise ValueError(
                f"unknown audio container {value!r}; "
                f"must be one of {sorted(FORMAT_EXT_MAP)}"
            )
        return value


class AuthKey(BaseModel):
    """An authentication key entry."""

    model_config = ConfigDict(strict=True)

    label: str
    token: str = ""


class AuthConfig(BaseModel):
    """Authentication configuration section."""

    model_config = ConfigDict(extra="forbid", strict=True)

    keys: list[AuthKey] = [AuthKey(label="local", token="")]


class LLMConfig(BaseModel):
    """LLM (ad detector) configuration section."""

    model_config = ConfigDict(extra="forbid", strict=True)

    style: str = "openai"
    base_url: str = ""
    model: str = ""
    api_key: str = ""
    timeout_seconds: int = 120
    max_chunk_tokens: int = 6000
    retries: int = 1
    prompt: str = ""
    context_max_chars: int = 2000


class IngestConfig(BaseModel):
    """Ingest configuration section."""

    model_config = ConfigDict(extra="forbid", strict=True)

    ytdlp_binary: str = "yt-dlp"
    generic_name_patterns: list[str] = Field(
        default_factory=lambda: [
            "rec(ording|ord)?[-_ ]*\\d*",
            "vid[-_ ]*\\d*",
            "dsc[-_ ]*\\d*",
            "img[-_ ]*\\d*",
            "audio[-_ ]*\\d*",
            "untitled",
            "unknown",
            "new[-_ ]*.*",
        ]
    )

    @model_validator(mode="after")
    def compile_patterns(self) -> IngestConfig:
        """Compile regex patterns for generic_name_patterns with IGNORECASE."""
        self._compiled_patterns = [
            re.compile(p, re.IGNORECASE) for p in self.generic_name_patterns
        ]
        return self

    def compiled_patterns(self) -> list[re.Pattern[str]]:
        """Return compiled regex patterns (case-insensitive)."""
        return getattr(self, "_compiled_patterns", [])

    @staticmethod
    def is_generic_name(filename: str | Path, config: Config) -> bool:
        """Check if a filename (by its stem) matches a generic name pattern.

        A filename is considered generic if its stem (filename without extension)
        fully matches any of the compiled generic_name_patterns from the config.
        Matching is case-insensitive.

        Args:
            filename: The filename to check (path or string).
            config: The configuration containing the patterns.

        Returns:
            True if the stem fully matches any pattern, False otherwise.
        """
        stem = Path(filename).stem
        for pattern in config.ingest.compiled_patterns():
            if pattern.fullmatch(stem):
                return True
        return False


class Config(BaseModel):
    """Main configuration model."""

    model_config = ConfigDict(extra="forbid", strict=True)

    runtime: RuntimeConfig = Field(default_factory=RuntimeConfig)
    cut: CutConfig = Field(default_factory=CutConfig)
    auth: AuthConfig = Field(default_factory=AuthConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    ingest: IngestConfig = Field(default_factory=IngestConfig)
    models_dir: str = "models"

    @property
    def work_dir_path(self) -> Path:
        """Return resolved work directory path.

        If runtime.work_dir is None, returns Path.cwd() / 'work'.
        Otherwise returns the resolved path of runtime.work_dir.
        """
        if self.runtime.work_dir is None:
            return Path.cwd() / "work"
        return Path(self.runtime.work_dir).resolve()


class ConfigError(Exception):
    """Configuration loading error with detailed context."""

    def __init__(self, message: str, *, path: str | None = None, key: str | None = None):
        self.path = path
        self.key = key
        full_msg = message
        if path:
            full_msg = f"Config file '{path}': {message}"
        if key:
            full_msg = f"{full_msg.rstrip('.')} at '{key}'."
        super().__init__(full_msg)


def load_config(path: str | Path) -> Config:
    """Load and validate config from a JSON file.

    Args:
        path: Path to the config JSON file.

    Returns:
        A validated Config instance.

    Raises:
        ConfigError: If the file is missing, invalid JSON, has unknown keys,
                    or values have wrong types.
    """
    path = Path(path)

    if not path.exists():
        raise ConfigError("File not found", path=str(path))

    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except json.JSONDecodeError as e:
        raise ConfigError(f"Invalid JSON: {e}", path=str(path)) from e
    except OSError as e:
        raise ConfigError(f"Cannot read file: {e}", path=str(path)) from e

    if not isinstance(raw, dict):
        raise ConfigError("Root must be a JSON object", path=str(path))

    # Validate top-level keys
    allowed_top_level = {"runtime", "cut", "auth", "llm", "ingest", "models_dir"}
    unknown_top = set(raw.keys()) - allowed_top_level
    if unknown_top:
        raise ConfigError(
            f"Unknown top-level key(s): {', '.join(sorted(unknown_top))}",
            path=str(path),
            key=sorted(unknown_top)[0],
        )

    # Build config dict and validate sections
    config_dict: dict[str, Any] = {}
    section_validators: dict[str, type[BaseModel]] = {
        "runtime": RuntimeConfig,
        "cut": CutConfig,
        "auth": AuthConfig,
        "llm": LLMConfig,
        "ingest": IngestConfig,
    }

    for section, model_cls in section_validators.items():
        if section not in raw:
            config_dict[section] = model_cls()
            continue

        section_data = raw[section]
        if not isinstance(section_data, dict):
            raise ConfigError(
                f"Section '{section}' must be a JSON object",
                path=str(path),
                key=section,
            )

        # Check for unknown keys in section
        allowed_section_keys = set(model_cls.model_fields.keys())
        unknown_section = set(section_data.keys()) - allowed_section_keys
        if unknown_section:
            raise ConfigError(
                f"Unknown key(s) in '{section}': {', '.join(sorted(unknown_section))}",
                path=str(path),
                key=f"{section}.{sorted(unknown_section)[0]}",
            )

        try:
            config_dict[section] = model_cls(**section_data)
        except ValidationError as e:
            # Extract the first error's field name for the key
            error = e.errors()[0]
            field_name = error["loc"][0] if error["loc"] else section
            raise ConfigError(
                f"Invalid value for '{field_name}' in '{section}': {error['msg']}",
                path=str(path),
                key=f"{section}.{field_name}",
            ) from e
        except Exception as e:
            raise ConfigError(
                f"Invalid value(s) in '{section}': {e}",
                path=str(path),
                key=section,
            ) from e

    # Handle models_dir
    if "models_dir" in raw:
        if not isinstance(raw["models_dir"], str):
            raise ConfigError(
                "Field 'models_dir' must be a string",
                path=str(path),
                key="models_dir",
            )
        config_dict["models_dir"] = raw["models_dir"]

    return Config(**config_dict)


def default_config() -> Config:
    """Return a Config instance with all default values."""
    return Config()
