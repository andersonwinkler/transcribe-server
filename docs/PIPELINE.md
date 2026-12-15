# transcribe-server pipeline & job behaviour

How a job flows through the server, what it writes, and how the worker pool
behaves under failure. Endpoint shapes: [`API.md`](API.md); the knobs
mentioned here: [`CONFIGURATION.md`](CONFIGURATION.md).

If this file and the README disagree, the README wins; if either and the code
disagree, the code wins.

## Pipeline semantics

```text
stage original media (upload bytes / URL / yt-dlp download)
  → normalize()  → 16 kHz mono PCM WAV      # ASR input ONLY
  → transcribe(normalized WAV)
  → [remove_ads] detect ads on the transcript
  → [remove_ads] cut + render ad-free audio FROM THE ORIGINAL media
  → write meta.json + transcript/ad-free artifacts
  → emit succeeded with the artifact list
```

Stages: `ingest` → `normalize` → `transcribe` → `detect` → `cut` → `render`
(the last three run only when ad removal is requested).

* Normalization is an ASR input detail. It is skipped when the input is
  already a 16 kHz mono 16-bit PCM WAV; otherwise `ffmpeg` produces it.
  `normalized.wav` is never downloadable and never a cut source.
* Ad-free audio is always rendered from the **original staged media**, so the
  normalize step costs no quality. A 44.1 kHz stereo input produces a
  44.1 kHz stereo ad-free file, not the 16 kHz mono the ASR stage works in.
* The original path stays available for the whole job; `url`/`youtube`
  inputs resolve to their staged download.

## Job storage & artifact naming

Under `runtime.work_dir` (default `./work`):

```text
work_dir/jobs/<job_id>/
  input/            the uploaded or fetched source, untouched
  normalized.wav    16 kHz mono PCM for ASR (not an artifact, not downloadable)
  artifacts/        <job_id>.<fmt>              transcript
                    <job_id>_ad_free.<ext>      audio when `audio` is requested
                    <job_id>_original.<ext>     staged media when `original_audio` is requested
  meta.json         the result document (read by GET /result; not downloadable)
```

Names come from the result manifest, which is also the **download
whitelist** — `meta.json`, `normalized.wav` and invented names all answer
`404`.

* The default transcript artifact is `<job_id>.json`;
  `job_options.transcript_format` (JSON body or multipart field) selects
  another format the descriptor lists (`srt`, `vtt`, `txt`).
* Audio output is `<job_id>_ad_free.<ext>` when `audio` is among `outputs`
  (with or without `remove_ads`). Extension comes from
  `job_options.audio_format` if set, otherwise `cut.format` (default
  `flac`). The render keeps the source geometry (see above).
* Original audio is `<job_id>_original.<ext>` when `original_audio` is among
  `outputs`: a copy of the staged media, not a re-encode. `<ext>` is the
  source suffix.
* Nothing is archived: when `runtime.job_ttl_seconds` elapses after a job
  finishes, its files are wiped and its record becomes a `410 job.expired`
  tombstone. `DELETE /api/v1/jobs/{job_id}` cancels a queued/running job
  or releases a terminal job early.

## Ad removal

`remove_ads=true` runs the LLM detector over the timestamped transcript in
windows sized by `llm.max_chunk_tokens`, merges the answers into spans
(`cut.min_ad_seconds`, `cut.margin_ms`, `cut.merge_gap_ms`), and — when
`audio` is among `outputs` — renders the ad-free file.

* A prompt must exist: descriptor `detector.prompt` (wins) or `llm.prompt`.
  Without either, submit fails with `400 validation.input`.
* An endpoint must exist: `remove_ads=true` reaching detect with an empty
  `llm.base_url` fails the job immediately (before any HTTP call) with
  `validation.option_unsupported` and produces no artifacts.
* Endpoint failure policy: if **every** window fails, the job fails with
  `detector.llm_unavailable` (or `detector.llm_timeout`). Partial failures
  do not fail the job; they are counted in the result document's
  `detector_notes` (`chunk_parse_failures`).
* The LLM endpoint, key and prompt never appear in the result document or
  any API response.
* Context hints sharpen detection: `job_options.topic_hints` and the
  provenance fields (`content_type`, `brand_names`, `program_names`,
  `channel_names`, `source`); after YouTube ingest the worker writes
  `youtube_meta` `{title, description}` from yt-dlp and uses that when no
  hint is given. A generic upload filename
  (`ingest.generic_name_patterns`) is omitted.
* URL/YouTube ingest in the worker uses the payload `ingest_config`
  snapshot (`ytdlp_binary`, `runtime.max_fetch_bytes`, generic-name
  patterns), not a default `Config()`.

## Progress semantics

Progress reporting is coarse: the binding exposes no incremental hook on the
batch path, so transcription reports `processed_ms: 0` at its start and
completion at its end. Job `stage` values:
`ingest` → `normalize` → `transcribe` → `detect` → `cut` → `render` (the last
three only when ad removal runs).

## Workers & failure

* Workers are disposable processes (`spawn`ed, not forked). `runtime.pool_size`
  slots; a slot is reused for the next job as soon as it reports a terminal
  event. While every slot is busy, later submissions simply wait in
  `queued` — a busy pool never fails a job (`internal.submit_exhausted`
  is reserved for pools that cannot accept at all: all slots dead past the
  respawn limit, or an unexpected submit refusal). Each worker holds its
  **own** copy of the model, so sizing the pool past one costs one model's
  memory per slot.
* An idle worker exits after `runtime.worker_idle_exit_seconds` and frees
  the model's memory; the pool respawns it on demand. When
  `runtime.model_keep_alive_seconds` is set (> 0), a model idle inside a live
  worker is unloaded first — whichever idle timer fires first releases the
  memory, and the next job pays a cold start.
* A running job with no progress event for `runtime.progress_stall_seconds`
  has its worker killed and the job failed with `internal.worker_lost`.
  Liveness is not the same as transcription progress: while a job runs, the
  worker also emits a `heartbeat` event every 60 s, which resets the stall
  clock without moving reported progress. The watchdog therefore kills
  wedged workers (no events at all), never a healthy long transcription —
  the binding offers no incremental progress events on the batch path.
* Consecutive respawns of a slot are counted and, past the limit, the slot is
  left dead so a deterministically crashing model cannot spin the machine;
  submits then surface the exhaustion (`internal.submit_exhausted` on the
  job side).
* The job table is **in-memory**: a process restart starts empty (job dirs on
  disk are not reloaded). If the dispatcher is rebuilt against a still-populated
  table, jobs left `running` are failed with `internal.worker_lost`. A job that
  failed because its worker vanished is requeued (once) before failing
  permanently. Clients treat `internal.worker_lost` as "resubmit if the requeue
  also failed" — that is the contract.
