# transcribe-server configuration

Everything is driven by a single JSON document — `config.json` — plus model
descriptors (one JSON file per model under `models_dir`). The behaviour these
knobs produce is described in [`PIPELINE.md`](PIPELINE.md) and
[`DEPLOYMENT.md`](DEPLOYMENT.md).

If this file and the README disagree, the README wins; if either and the code
disagree, the code wins.

## Config resolution

```bash
python -m server --config /path/config.json    # required
# packaged service: TRANSCRIBE_SERVER_CONFIG → <prefix>/config.json
#   (bin/run-server.sh passes --config for you)
```

`--host` / `--port` override the config values; defaults are
`127.0.0.1:8010`. `config.example.json` is a working localhost config and the
authoritative template — it carries exactly these keys.

Every key is optional — omitted sections take the defaults below — and the
loader is **strict**: unknown keys and wrong types are rejected at startup
with a message naming the offending section/key (`"8010"` as a string is an
error), so a typo fails at boot instead of at the first job.

The packaged install seeds `/opt/transcribe-server/current/config.json` from
the template, fills `auth.keys[0].token` (generated, or
`TRANSCRIBE_SERVER_API_KEY`), and can seed compute placement via
`TRANSCRIBE_BACKEND` / `TRANSCRIBE_DEVICE`.

`config.json` is `.gitignore`d in a checkout. Set an API key before exposing
anything: with the shipped `auth.keys = [{label: "local", token: ""}]` **no
key can authenticate** (empty tokens are disabled by design), so every route
except `/api/v1/health` answers `401 auth.invalid_key` until you fill one in.
Pick any long random string.

## Top level

| Key | Default | Meaning |
|---|---|---|
| `models_dir` | `"models"` | Directory scanned for descriptors + weights. |

(Plus the sections below: `runtime`, `cut`, `auth`, `llm`, `ingest`.)

## `runtime`

| Key | Default | Meaning |
|---|---|---|
| `host` | `"127.0.0.1"` | Bind address. Keep loopback unless something in front terminates TLS/auth. |
| `port` | `8010` | Bind port (`--port` overrides). |
| `pool_size` | `1` | Worker processes; each holds one job and its own model copy. |
| `work_dir` | `null` | Job storage root; `null` means `./work` under the server's working directory. |
| `max_upload_bytes` | `1073741824` | Upload cap enforced against streamed bytes → `413`. |
| `max_fetch_bytes` | `1073741824` | Cap for URL / YouTube downloads. |
| `job_ttl_seconds` | `86400` | How long a finished job stays downloadable before being wiped. |
| `model_keep_alive_seconds` | `0` | Idle model residency inside a live worker: unload the model after this many seconds without a job (`0` = keep it until the worker exits). Whichever fires first between this and `worker_idle_exit_seconds` releases the memory; a reloaded model pays a cold start. |
| `worker_idle_exit_seconds` | `3600` | Idle worker exits and frees model memory; pool respawns on demand. |
| `progress_stall_seconds` | `1800` | Stall watchdog → kill worker, fail job `internal.worker_lost`. |
| `backend` | `"auto"` | Passed to the binding when constructing a model (`auto`, `cpu`, `metal`, `cuda`, `vulkan`, …; whichever your binding build provides). Packaged install can seed via `TRANSCRIBE_BACKEND`. |
| `device` | `null` | Device index from `transcribe-cli --list-devices` (also `transcribe_cpp.backends()`); `null` lets the backend choose. Packaged install can seed via `TRANSCRIBE_DEVICE`. |

## `cut`

Applied to detected ad spans before rendering: spans shorter than the minimum
are dropped, survivors widened by the margin, then overlapping or gap-close
spans merged into one cut.

| Key | Default | Meaning |
|---|---|---|
| `merge_gap_ms` | `2000` | Spans separated by at most this many ms are cut as one. |
| `margin_ms` | `150` | Extra milliseconds removed on each side of a span. |
| `min_ad_seconds` | `3` | Detections shorter than this are ignored (also sizes detection). |
| `format` | `"flac"` | Default audio container for the `<job_id>_ad_free.<ext>` artifact when a job requests `audio`: `flac`, `wav`, `aac`, `opus` or `mp3` (validated at config load). A job may override this with `job_options.audio_format` / the multipart `audio_format` field. |

## `auth`

| Key | Default | Meaning |
|---|---|---|
| `keys` | `[{"label": "local", "token": ""}]` | List of `{label, token}` keys. Empty `token` ⇒ disabled (never authenticates). `label` is stored on each job and echoed in its status (`key_label`). |

## `llm` (ad detection)

Used only when `remove_ads` is requested. The endpoint, key and prompt never
appear in the result document or any API response.

| Key | Default | Meaning |
|---|---|---|
| `style` | `"openai"` | Wire protocol: `openai` posts to `{base_url}/chat/completions`, `anthropic` to `{base_url}/messages`, `ollama` to `{base_url}/api/generate`. Anything else fails detect. |
| `base_url` | `""` | Endpoint base. Without it, `remove_ads` jobs fail fast. |
| `model` | `""` | Model name sent to the endpoint. |
| `api_key` | `""` | `Authorization: Bearer` for `openai`, `x-api-key` for `anthropic`; unused by `ollama`. |
| `timeout_seconds` | `120` | Hard per-call timeout → `detector.llm_timeout`. |
| `max_chunk_tokens` | `6000` | Transcript window size per request. |
| `retries` | `1` | Extra attempts per window before it counts as failed. |
| `prompt` | `""` | Ad-detection prompt; the descriptor's `detector.prompt` wins when both exist. |
| `context_max_chars` | `2000` | Cap on the context hint (topic hints, else the ingested title/description). |

## `ingest`

| Key | Default | Meaning |
|---|---|---|
| `ytdlp_binary` | `"yt-dlp"` | Executable used for link/YouTube downloads. |
| `generic_name_patterns` | `["rec(ording|ord)?[-_ ]*\\d*", "vid[-_ ]*\\d*", "dsc[-_ ]*\\d*", "img[-_ ]*\\d*", "audio[-_ ]*\\d*", "untitled", "unknown", "new[-_ ]*.*"]` | Case-insensitive regexes matched against the filename stem; a match counts the name as meaningless, so ad detection uses other context instead of a junk filename. |

## `config.example.json`

The authoritative template is [`../config.example.json`](../config.example.json)
(same keys and defaults as the tables above). Copy it to `config.json` and
set a non-empty `auth.keys[].token` before use.

The packaged install writes `config.json` under the install prefix with
absolute `work_dir` / `models_dir` under the state and prefix directories
(defaults: `/var/lib/transcribe-server/work` and
`/opt/transcribe-server/<VERSION>/models`). The service unit supplies
`TRANSCRIBE_LIBRARY`, optional `TRANSCRIBE_BACKEND` /
`TRANSCRIBE_DEVICE` (seeded into `runtime`), and
`TRANSCRIBE_SERVER_CONFIG`.

## Models: descriptor template + your weights

`models_dir` holds one JSON **descriptor** per model plus the weights file it
names:

```text
models/
  whisper-large-v3-turbo.json           # descriptor (ships in this repo)
  whisper-large-v3-turbo-q5_k_m.gguf    # weights (you provide these)
```

To add a model:

1. Copy a shipped template:
   `cp models/whisper-large-v3-turbo.json models/my-model.json`.
2. Set `id` to `my-model` — **the descriptor's `id` must equal its filename
   without `.json`** (the registry excludes mismatches); the worker resolves
   a job's descriptor as `models_dir/<model_id>.json`. Set `gguf` to the
   weights filename (resolved inside `models_dir`) **or** an absolute path
   to the `.gguf` file.
3. Place your GGUF file at that path (nothing in this repo downloads or
   stores weights).
4. Point `models_dir` at the directory if it is not `./models`.
5. Start the server and confirm it is visible:

```bash
curl -s -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8010/api/v1/models
```

Templates ship under [`../models/`](../models) (Whisper, Parakeet —
including the multitalker diarizing bundle — and Granite Speech).
They are **templates**: point `gguf` at wherever your `.gguf` files actually
live. When no descriptor validates, `/api/v1/models` returns `[]`.

### Descriptor schema

One JSON file per model in `models_dir`; the filename stem must equal `id`.
Extra keys are rejected; `id`, `family` and `gguf` must be non-empty.

| Field | Meaning |
|---|---|
| `id` | The `model` value in job requests; also the descriptor filename. |
| `family`, `variant` | Echoed to clients and into results; `family` selects binding family options. |
| `gguf` | Weights filename (resolved inside `models_dir`) or absolute path; missing file ⇒ descriptor excluded. |
| `capabilities.timestamp_kinds` | Which `timestamps` values the model accepts (`none`, `segment`, `word`, `token`). |
| `capabilities.translate`, `.diarize`, `.vad`, `.pnc`, `.itn`, `.streaming` | Capability flags surfaced to clients and cross-checked against the binding at first load. |
| `capabilities.max_audio_ms` | Largest audio length the model accepts (`null` = unlimited). |
| `languages.auto_detect`, `.list`, `.task_translate` | Language selection surface; gates `language` and `task`. |
| `model_options` | Per-option schema (`type`, `values`/`min`/`max`, `default`, `description`) that submit-time validation and `GET /api/v1/models` both use. A job that omits an option receives its `default` at run time; explicit client values always win. |
| `transcript_formats` | Formats this model can emit (`json`, `srt`, `vtt`, `txt`). |
| `detector.prompt` | Default ad-detection prompt for this model (wins over `llm.prompt`). |

At first load the worker cross-checks the descriptor against the binding
(arch, variant, timestamp kinds, translate/diarize/streaming, sample rate,
language list, feature probes). Any mismatch is logged loudly and the model
is marked unavailable (`model.load_failed`) rather than guessed — a
descriptor that lies about its model fails fast and visibly.

## Tuning knobs

| Knob | Default | Raise when | Lower when |
|---|---|---|---|
| `runtime.pool_size` | `1` | There is enough RAM/VRAM for **one model copy per worker** and you want concurrent jobs | Only one model fits; keep `1` (jobs run serially) |
| `runtime.job_ttl_seconds` | `86400` | Clients need longer to download results | Disk pressure / privacy: shorter is fine |
| `runtime.max_upload_bytes` | `1 GiB` | Large local uploads (also raise the proxy's body-size limit) | Untrusted clients |
| `runtime.max_fetch_bytes` | `1 GiB` | Long URL/YouTube pulls | Cap untrusted URL inputs |
| `runtime.worker_idle_exit_seconds` | `3600` | Steady job flow; avoid repeat model load | Idle hosts should free model memory sooner |
| `runtime.model_keep_alive_seconds` | `0` (off) | Set **> 0** to unload an idle model inside a live worker (frees memory sooner without exiting) | Leave `0` if job traffic is steady and warm residency beats cold start |
| `runtime.progress_stall_seconds` | `1800` | Very long jobs legitimately silent inside the binding | Interactive use wants stuck jobs failed sooner |
| `llm.max_chunk_tokens` | `6000` | Small/cheap detector LLM (more, smaller windows) | Large context window; fewer calls |
| `llm.timeout_seconds` | `120` | Slow / loaded detector LLM | Fail fast, transcript-only jobs |
| `llm.retries` | `1` | Flaky detector endpoint | Fail fast |
| `cut.merge_gap_ms` | `2000` | Detector returns many tiny ad fragments | Music/effects between speech risk being merged into one cut |
| `cut.min_ad_seconds` | `3` | Real ads on this content run long | Short sponsor reads need catching |
| `cut.format` | `flac` | Archive quality (lossless) | Prefer smaller `mp3`/`opus` for delivery |
