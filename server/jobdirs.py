"""Job directory layout helpers for transcribe-server.

This module provides path helpers for the job storage layout:
work_dir/jobs/<job_id>/
  input/           fetched or uploaded source (post-ingest)
  normalized.wav   ffmpeg output: 16 kHz mono PCM (ASR input only)
  artifacts/       the ONLY serveable files, named by basename:
                   <basename(artifacts_base)>.<transcript_format> (dispatcher:
                   <job_id>.json) and <ad_free_basename>.<ext> (dispatcher:
                   <job_id>_ad_free.wav). The worker writes them directly
                   here (payload output_dir IS this directory) and lists them
                   in meta.json — that manifest is the download whitelist.
  meta.json        result document: envelope summary, ad spans, timings,
                   artifact manifest ({name, path, type, bytes} per entry)

All paths are confined under work_dir. Job IDs must match ^[A-Za-z0-9_-]{1,64}$.
"""

from __future__ import annotations

import re
from pathlib import Path


# Centralized job ID validation pattern
_JOB_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def validate_job_id(job_id: str) -> None:
    """Validate a job ID matches the required pattern.

    Args:
        job_id: The job ID to validate.

    Raises:
        ValueError: If the job ID doesn't match ^[A-Za-z0-9_-]{1,64}$.
    """
    if not _JOB_ID_PATTERN.match(job_id):
        raise ValueError(
            f"Invalid job ID '{job_id}': must match ^[A-Za-z0-9_-]{{1,64}}$"
        )


class JobDirs:
    """Job directory layout helpers confined under work_dir.

    Args:
        work_dir: Root directory for all job storage. All paths are
            guaranteed to be under this directory (traversal-style IDs are
            rejected in validate_job_id).
    """

    def __init__(self, work_dir: str | Path) -> None:
        self._work_dir = Path(work_dir).resolve()

    @property
    def work_dir(self) -> Path:
        """Return the resolved work directory."""
        return self._work_dir

    def job_root(self, job_id: str) -> Path:
        """Return the root directory for a job.

        Args:
            job_id: The job ID.

        Returns:
            Path to work_dir/jobs/<job_id>.

        Raises:
            ValueError: If job_id is invalid (contains path traversal).
        """
        validate_job_id(job_id)
        return self._work_dir / "jobs" / job_id

    def input_dir(self, job_id: str) -> Path:
        """Return the input directory for a job.

        Args:
            job_id: The job ID.

        Returns:
            Path to work_dir/jobs/<job_id>/input.

        Raises:
            ValueError: If job_id is invalid.
        """
        return self.job_root(job_id) / "input"

    def artifacts_dir(self, job_id: str) -> Path:
        """Return the artifacts directory for a job.

        Args:
            job_id: The job ID.

        Returns:
            Path to work_dir/jobs/<job_id>/artifacts.

        Raises:
            ValueError: If job_id is invalid.
        """
        return self.job_root(job_id) / "artifacts"

    def meta_path(self, job_id: str) -> Path:
        """Return the meta.json path for a job.

        Args:
            job_id: The job ID.

        Returns:
            Path to work_dir/jobs/<job_id>/meta.json.

        Raises:
            ValueError: If job_id is invalid.
        """
        return self.job_root(job_id) / "meta.json"

    def normalized_wav(self, job_id: str) -> Path:
        """Return the normalized WAV path for a job.

        Args:
            job_id: The job ID.

        Returns:
            Path to work_dir/jobs/<job_id>/normalized.wav.

        Raises:
            ValueError: If job_id is invalid.
        """
        return self.job_root(job_id) / "normalized.wav"

    def artifact_path(self, job_id: str, name: str) -> Path:
        """Return a path to an artifact file.

        Args:
            job_id: The job ID.
            name: Artifact filename (e.g., 'a1b2c3.json', 'a1b2c3_ad_free.flac'
                — the basename of an entry in the job's meta.json manifest).

        Returns:
            Path to work_dir/jobs/<job_id>/artifacts/<name>.

        Raises:
            ValueError: If job_id is invalid.
        """
        validate_job_id(job_id)
        return self.artifacts_dir(job_id) / name

    def ensure(self, job_id: str) -> Path:
        """Create job directories if they don't exist.

        Creates:
            - work_dir/jobs/<job_id>/input/
            - work_dir/jobs/<job_id>/artifacts/

        Args:
            job_id: The job ID.

        Returns:
            Path to work_dir/jobs/<job_id>.

        Raises:
            ValueError: If job_id is invalid.
        """
        validate_job_id(job_id)
        job_path = self.job_root(job_id)
        job_path.mkdir(parents=True, exist_ok=True)
        (job_path / "input").mkdir(exist_ok=True)
        (job_path / "artifacts").mkdir(exist_ok=True)
        return job_path

    def wipe(self, job_id: str) -> None:
        """Remove job directory and all contents, idempotent.

        Never raises if the job directory doesn't exist.

        Args:
            job_id: The job ID.

        Raises:
            ValueError: If job_id is invalid (prevents path traversal).
        """
        validate_job_id(job_id)
        job_path = self.job_root(job_id)
        if job_path.exists():
            import shutil

            shutil.rmtree(job_path, ignore_errors=True)
