# transcribe-server HTTP API

Base URL (default): `http://127.0.0.1:8010` — `runtime.host`/`runtime.port`
(see [`CONFIGURATION.md`](CONFIGURATION.md)).

Interactive Swagger UI: `GET /api/docs` · Schema: `GET /api/openapi.json`.

All transcription work is **asynchronous**: submit a job, poll its status,
fetch the result. There is **no** OpenAI-compatible
`/v1/audio/transcriptions` route, no list-jobs route and no streaming route —
the overview table below is the whole surface (also reflected in
`GET /api/openapi.json`).

Model loading and compute placement are **server-side only** (`config.json` +
model descriptors): clients never select a backend, device, context size, or
weights path. Pipeline semantics: [`PIPELINE.md`](PIPELINE.md). Deployment:
[`DEPLOYMENT.md`](DEPLOYMENT.md).

If this file and the README disagree, the README wins; if either and the code
disagree, the code wins.

## Overview

| Method | Path | Auth | Notes |
|---|---|---|---|
| `GET` | `/api/v1/health` | no | `{"status":"ok","version":…}` |
| `GET` | `/api/v1/models` | yes | available model descriptors + option menus |
| `POST` | `/api/v1/jobs` | yes | JSON or multipart → `202 {"job_id":…}` |
| `GET` | `/api/v1/jobs/{job_id}` | yes | status snapshot |
| `GET` | `/api/v1/jobs/{job_id}/result` | yes | result document (terminal only) |
| `GET` | `/api/v1/jobs/{job_id}/artifacts/{name}` | yes | download one manifest artifact |
| `DELETE` | `/api/v1/jobs/{job_id}` | yes | cancel queued/running, or release a terminal job |
| `GET` | `/api/docs`, `/api/openapi.json` | no | Swagger UI, OpenAPI schema |
| `GET` | `/` | no | bundled single-page web UI |

Typical client flow:

```text
POST /api/v1/jobs
        ↓
   { job_id }
        ↓
GET /api/v1/jobs/{job_id}     (repeat until state is succeeded|failed|expired)
        ↓
GET /api/v1/jobs/{job_id}/result
        ↓
GET /api/v1/jobs/{job_id}/artifacts/{name}
```

---

## Authentication

Every route except `/api/v1/health` requires:

```http
Authorization: Bearer <token>
```

* Tokens come from `auth.keys[]`; compared in constant time. A key with an
  empty `token` is **disabled** — with the shipped template config no token
  authenticates, and every route answers
  `401 {"error":{"code":"auth.invalid_key",…}}` (an empty bearer value gets
  its own `Empty token in Authorization header` message).
* Malformed headers (e.g. `Authorization: Token <token>`) are rejected, and
  the matched key's `label` is recorded on the job and echoed in its status
  (`key_label`).
* No TLS, no user accounts, no rate limiting: bind to loopback and terminate
  TLS/auth in a proxy ([`DEPLOYMENT.md`](DEPLOYMENT.md)).

The bundled browser UI on the same origin is a thin client for this API: the
page is public, asks for a token when the API requires one, stores it in
`sessionStorage` by default (optional "Remember on this computer" →
`localStorage`), attaches it to every API call, and returns to the key gate on
any `401`. The UI exposes no knobs beyond what the API accepts.

## Error envelope

Errors are always JSON and always **one flat object** — never nested:

```json
{"error": {"code": "…", "message": "…", "detail": …}}
```

The same `{code, message, detail}` object appears as `error` on the job
record and in the failed `/result` document. Full code list in [Error taxonomy](#error-taxonomy) below.

---

## Error taxonomy

Job failures carry one flat machine-readable object, both in the job record
(`GET /api/v1/jobs/{job_id}` → `error`) and in the failed `/result` document;
HTTP error bodies wrap the same object in `{"error": …}`.

Every code the server can emit:

| Code | Raised when |
|---|---|
| `validation.model_unknown` | Model not in the registry (or excluded: missing GGUF, `id` ≠ filename stem, bad descriptor). |
| `validation.option_unsupported` | Option the model or the server cannot honour (timestamps kind, transcript/audio format, task/language, model options, or `remove_ads` with no LLM endpoint at detect time). |
| `validation.input` | Malformed request: missing/extra input source, `kind=upload` over JSON, bad URL, bad `job_options`, `remove_ads` with no prompt, wrong job/artifact name, job not in the required state. |
| `ingest.download_failed` | Fetch of a URL input failed. |
| `ingest.youtube_unavailable` | YouTube link unresolved/downloadable (`yt-dlp` missing, blocked, video gone). |
| `ingest.too_large` | Input exceeds `runtime.max_upload_bytes` / `runtime.max_fetch_bytes` (HTTP `413` on upload). |
| `ingest.unsupported_media` | Downloaded media cannot be decoded/normalized. |
| `model.load_failed` | GGUF missing/unreadable, binding load error, or descriptor cross-check failure. |
| `model.run_failed` | Transcription aborted, unreadable input, or an empty result. |
| `detector.llm_unavailable` | Detector endpoint unreachable or every window failed after `llm.retries`. |
| `detector.llm_timeout` | Detector call exceeded `llm.timeout_seconds`. |
| `detector.parse_failed` | Detector reply was not the expected JSON span format. |
| `render.failed` | `ffmpeg`/`ffprobe` failed while cutting or encoding ad-free audio. |
| `job.expired` | Job is past its TTL; files gone (HTTP `410`). |
| `job.unknown` | Unknown job id or invalid job id format (HTTP `404`). |
| `internal.worker_lost` | Worker died or stalled; the supervisor killed it or it vanished mid-job (retryable, requeued once). |
| `internal.submit_exhausted` | Job could not be handed to any worker within the submit retry budget. |
| `internal.server_error` | Unexpected server-side failure while handling a request. |
| `internal.crash` | Unexpected error inside a worker pipeline; `detail` carries a traceback tail. |
| `auth.invalid_key` | Missing, malformed or unknown bearer token (HTTP `401`). |
| `http.error` | Generic wrapper for any other HTTP exception. |
## Endpoints

### `GET /api/v1/health`

No auth. `{"status":"ok","version":"<VERSION>"}` (version comes from the
repo `VERSION` file).

---

### `GET /api/v1/models`

Array of every descriptor that passed the registry scan, each with `id`,
`family`, `variant`, `gguf`, `capabilities`, `languages`, `model_options`,
`transcript_formats`, `detector`, `availability`. Drive client UIs from
this: options outside a model's advertised menu are rejected at submit, never
silently ignored.

The scan runs with a GGUF-file check: a descriptor whose weights file is
missing is **excluded** (logged at startup) and never selectable, so
`/api/v1/models` only advertises models that can actually load. The gate is
file *presence* — an empty placeholder file makes the model appear in the
list, and the real failure (if the file is not loadable) surfaces later as
`model.load_failed`.

An empty list means every descriptor was excluded; the startup log names the
reason for each one (missing GGUF, `id` ≠ filename stem, invalid descriptor,
duplicate `id`). Descriptor schema: [`CONFIGURATION.md`](CONFIGURATION.md).

---

### `POST /api/v1/jobs`

One endpoint, two encodings, exactly **one** input source per job.
`202 {"job_id":…}` once the record exists and the input has been staged
(multipart) — the job then runs in the background. `job_id` is a 32-hex
string; both submit modes return the same shape.

#### Multipart form (file upload)

The audio part must be named `file`; options are flat form fields
(`outputs` comma-separated, `model_options` a JSON string,
`transcript_format` / `audio_format` optional):

```bash
curl -s -X POST http://127.0.0.1:8010/api/v1/jobs \
  -H "Authorization: Bearer $TOKEN" \
  -F file=@episode.mp3 \
  -F model=whisper-large-v3-turbo \
  -F timestamps=segment \
  -F transcript_format=json \
  -F 'model_options={"threads":4}'
# 202 {"job_id":"<32-hex>"}
```

#### JSON body (links)

`input.kind` selects the variant and is required; `kind: "upload"` is
rejected because a JSON body cannot carry audio bytes:

```bash
curl -s -X POST http://127.0.0.1:8010/api/v1/jobs \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"model": "whisper-large-v3-turbo",
       "input": {"kind": "url", "url": "https://example.com/episode.m4a"},
       "job_options": {"timestamps": "segment", "language": "en"}}'
# 202 {"job_id":"<32-hex>"}
```

```json
{"model":"whisper-large-v3-turbo",
 "input":{"kind":"youtube","youtube":"https://www.youtube.com/watch?v=…"}}
```

```text
An upload submitted as JSON is refused at submit time:
400 {"error":{"code":"validation.input","message":"input.kind='upload'
     requires a multipart/form-data submit with a 'file' part;
     JSON submissions cannot carry audio bytes","detail":null}}
```

`remove_ads=true` is accepted when an ad-detection prompt exists (the model
descriptor's `detector.prompt` or `llm.prompt`), but the job then **fails in
the detect stage** unless `llm.base_url` points at a usable completion
endpoint — see [`PIPELINE.md`](PIPELINE.md).

#### Submit-time validation

Submit-time validation is exhaustive and returns `4xx` before a worker is
ever burned:

| Situation | Status / code |
|---|---|
| unknown or excluded model | `400 validation.model_unknown` |
| `input.kind: "upload"` in a JSON body | `400 validation.input` |
| missing `input.kind`, bad URL, bad YouTube URL | `400 validation.input` |
| `file` part combined with `url`/`youtube` | `400 validation.input` ("Multiple input sources") |
| `outputs` outside `transcript`/`audio`/`ad_detection` | `400 validation.input` |
| `timestamps` kind the model does not advertise | `400 validation.option_unsupported` |
| `transcript_format` srt/vtt with `timestamps=none` | `400 validation.option_unsupported` |
| `transcript_format` / `audio_format` not allowed | `400 validation.option_unsupported` |
| `task: "translate"` / `language` not supported | `400 validation.option_unsupported` |
| `model_options` unknown or out of range / bad JSON | `400 validation.option_unsupported` / `validation.input` |
| `remove_ads` with no detector prompt anywhere | `400 validation.input` |
| body larger than `runtime.max_upload_bytes` | `413 ingest.too_large` |
| missing / bad bearer token | `401 auth.invalid_key` |
| unknown job id | `404 job.unknown` |
| `/result` or `/artifacts/{name}` before the job is terminal | `409 validation.input` |
| delete of an expired job | `410 job.expired` |
| anything after TTL | `410 job.expired` |

Example bodies (exact shapes):

```text
400 {"error":{"code":"validation.option_unsupported","message":"validation.option_unsupported: timestamps 'word' not supported by model 'whisper-large-v3-turbo' (supported: none, segment)"}}
400 {"error":{"code":"validation.model_unknown","message":"Model 'nope' not found"}}
413 {"error":{"code":"ingest.too_large","message":"File exceeds maximum upload size"}}
409 {"error":{"code":"validation.input","message":"Job not finished"}}
404 {"error":{"code":"job.unknown","message":"Job deadbeefdeadbeef not found"}}
401 {"error":{"code":"auth.invalid_key","message":"Invalid or expired API key"}}
```

Upload size is enforced against the **streamed bytes**, not the client's
declared size: the body is spooled to disk in 1 MiB chunks and the request is
cut off with `413` as soon as it passes `runtime.max_upload_bytes` (a job
record created for that request is released, so rejected uploads leave
nothing behind).

#### `job_options`

(JSON object; the same names as flat multipart fields.)

| Field | Default | Meaning |
|---|---|---|
| `remove_ads` | `false` | run ad detection; when `audio` is also requested, render with ads cut out |
| `outputs` | `["transcript"]` | subset of `transcript`, `audio`, `original_audio`, `ad_detection` (`ad_detection` also needs `transcript` **and** `remove_ads=true` — requesting it without ad removal is a `400`; `audio` re-encodes, cutting ads when `remove_ads` is set; `original_audio` copies the staged media as-is) |
| `timestamps` | `"segment"` | `none` \| `segment` \| `word` \| `token` — must be advertised by the model |
| `language` | `null` | ISO code or `auto`; gated by the descriptor's `languages` |
| `task` | `null` | `transcribe` \| `translate`; `translate` needs model translate support |
| `model_options` | `{}` | object validated against the descriptor's `model_options` schema (e.g. `threads`, `diarize` on diarizing models) |

The legal `model_options` keys are exactly the keys the descriptor schema
declares (visible in `GET /api/v1/models`). A descriptor option's `default`
is applied at run time when the job omits that option; passing the option
explicitly always wins (including `false`/`0`). On a model with
`capabilities.diarize: true` the descriptor usually defaults `diarize` to
`true`, so speaker-attributed output is the default — send
`"model_options": {"diarize": false}` to opt out (see `speaker_segments`
below).
| `topic_hints` | `null` | free text: what the recording is about (sharpens ad judgment) |
| `content_type`, `brand_names`, `program_names`, `channel_names`, `source` | `null` | free-text provenance/context hints (strings) |
| `transcript_format` | `"json"` | format the descriptor lists (`json`, `srt`, `vtt`, `txt`); multipart field of the same name. `srt`/`vtt` require `timestamps` ≠ `none` |
| `audio_format` | `cut.format` | container when `audio` is requested (`flac`, `wav`, `aac`, `opus`, `mp3`); multipart field of the same name |

---

### `GET /api/v1/jobs/{job_id}`

```json
{"job_id":"<32-hex>","state":"succeeded","stage":"render",
 "progress":{"processed_ms":3000,"total_ms":3000},"error":null,"key_label":"local",
 "started_at":1734048000.0,"finished_at":1734048012.5}
```

* `state`: `queued` \| `running` \| `succeeded` \| `failed` \| `expired`
* `stage`: `ingest` \| `normalize` \| `transcribe` \| `detect` \| `cut` \|
  `render` (or `null`)
* `progress`: `{processed_ms, total_ms}` — coarse: the binding has no
  incremental progress hook on the batch path, so progress reports 0 at the
  start of transcription and completion at its end. A quiet `transcribe`
  stage is expected, not a hang, until `progress_stall_seconds`.
* `error`: one flat `{code, message, detail}` object or `null` — never nested
* `key_label`: the `auth.keys[].label` that submitted the job
* `started_at` / `finished_at`: unix seconds, or `null` until the job starts / ends

---

### `GET /api/v1/jobs/{job_id}/result`

For a **succeeded** job, the result document (written as `meta.json` inside
the job directory) with a `url` added to each artifact. For a **failed** job,
the flat failure document (`200`, not an error):

```json
{"job_id":"<32-hex>","state":"failed",
 "error":{"code":"validation.option_unsupported",
          "message":"remove_ads=true requires a configured LLM detector, …","detail":"…"},
 "artifacts":[]}
```

Succeeded document (illustrative):

```json
{
  "schema_version": 1,
  "job_id": "<32-hex>",
  "state": "succeeded",
  "model": {"id": "whisper-large-v3-turbo", "family": "whisper", "variant": "large-v3-turbo"},
  "model_options": {"threads": 2, "timestamps": "segment"},
  "detected_language": "en",
  "returned_timestamp_kind": "segment",
  "transcript_format": "json",
  "text": "…full transcript text…",
  "counts": {"segments": 2, "words": 0, "tokens": 0},
  "input": {"kind": "file", "name": "episode.wav", "ref": null},
  "timings": {"normalize_ms": 264, "transcribe_ms": 19, "audio_ms": 3000,
              "model": {"load_ms": 1, "mel_ms": 2, "encode_ms": 3, "decode_ms": 4},
              "render_ms": 0},
  "artifacts": [
    {"name": "<32-hex>.json",
     "path": "artifacts/<32-hex>.json",
     "type": "transcript", "bytes": 905,
     "url": "/api/v1/jobs/<32-hex>/artifacts/<32-hex>.json"}
  ]
}
```

* `input.name` is the basename of the staged input; `input.ref` is the URL
  for `url`/`youtube` jobs and `null` for uploads (server-side paths are
  never leaked).
* For `remove_ads` jobs two more fields appear: `ad_spans` — the removed
  windows as `{t0_ms, t1_ms, confidence, evidence}` (`confidence`/`evidence`
  are `null` unless the detector supplied them) — and `detector_notes`:
  `{chunk_parse_failures, llm_id, prompt_version, evidence}`, where
  `chunk_parse_failures` counts detector windows that could not be parsed.
  `prompt_version` is a hash of the detector prompt, so you can tell which
  prompt produced a given cut.
* Timings: `audio_ms` is the **length of the audio processed**, not time
  spent; `normalize_ms` / `transcribe_ms` / `detect_ms` / `cut_ms` /
  `render_ms` are per-stage wall-clock milliseconds (absent when a stage did
  not run); `timings.model` is what the **binding** reports about itself
  (`load_ms`, `mel_ms`, `encode_ms`, `decode_ms`) — a different thing from
  the stage timings next to it.

---

### `GET /api/v1/jobs/{job_id}/artifacts/{name}`

Streams one artifact. `name` is the basename from the result manifest — read
artifact names from `/result`, never guess them. The manifest is the **only**
download whitelist, so `meta.json`, `normalized.wav` and invented names all
`404`. Manifest `type` is `transcript`, `ad_free_audio`, or `original_audio`; the response
content type is chosen per container (JSON transcript, subtitle text,
`audio/wav`, `audio/flac`, `audio/mpeg`, `audio/ogg`, …).

The default `json` transcript artifact is a **document**, not a bare string:
`{job_id, model, model_options, detected_language, returned_timestamp_kind,
timings, full_text, segments, words, tokens}` — `full_text` is the whole
transcript and `segments` carries `{text, t0_ms, t1_ms, …}` rows. When the
job ran with `diarize=true`, the document also carries
`speaker_segments`: `{speaker_id, t0_ms, t1_ms, text, p}` speaker turns on
their own timeline (turns may have empty `text` or zero times depending on
how the model attributes speakers; treat `segments`/`words` as the text
timeline and `speaker_segments` as the diarization source of truth). The
`timings` inside this artifact are the **binding's** model timings only, not
the job's stage timings (those live in the result document). `srt`/`vtt`
artifacts are plain subtitle text; `txt` is the bare transcript.

Artifact naming and the on-disk layout: [`PIPELINE.md`](PIPELINE.md).

---

### `DELETE /api/v1/jobs/{job_id}`

Cancels a **queued or running** job (worker killed, files wiped, record
dropped) or releases a **terminal** job early. Response is
`{"status":"released"}`; later access is `404 job.unknown`. Expiry (TTL)
does the same thing on a timer but leaves a
tombstone that answers `410 job.expired`.

---

## Shared schemas

Job status fields are documented under [`GET /api/v1/jobs/{job_id}`](#get-apiv1jobsjob_id).
Succeeded and failed result documents are under
[`GET /api/v1/jobs/{job_id}/result`](#get-apiv1jobsjob_idresult). Artifact naming
and on-disk layout: [`PIPELINE.md`](PIPELINE.md). Model descriptor schema:
[`CONFIGURATION.md`](CONFIGURATION.md).

## Full client recipe

```bash
BASE=http://127.0.0.1:8010
TOKEN=$(python3 -c "import json;print(json.load(open('config.json'))['auth']['keys'][0]['token'])")

ID=$(curl -sS -X POST "$BASE/api/v1/jobs"   -H "Authorization: Bearer $TOKEN"   -F file=@episode.mp3   -F model=whisper-large-v3-turbo   -F timestamps=segment   | python3 -c 'import json,sys;print(json.load(sys.stdin)["job_id"])')

while true; do
  ST=$(curl -sS -H "Authorization: Bearer $TOKEN" "$BASE/api/v1/jobs/$ID")
  echo "$ST"
  STATE=$(printf '%s' "$ST" | python3 -c 'import sys,json; print(json.load(sys.stdin)["state"])')
  case "$STATE" in succeeded|failed|expired) break ;; esac
  sleep 2
done

curl -sS -H "Authorization: Bearer $TOKEN" "$BASE/api/v1/jobs/$ID/result" -o result.json
# download artifacts via manifest url fields from result.json
```

## Notes for integrators

1. **Auth:** send `Authorization: Bearer <token>` from `auth.keys[]`. Empty
   tokens never authenticate. Keep the service on loopback and/or protect it at
   the reverse proxy ([`DEPLOYMENT.md`](DEPLOYMENT.md)).
2. **Timeouts:** jobs have no absolute wall-clock limit. A worker with no
   progress for `runtime.progress_stall_seconds` (default 1800) is killed and
   the job fails `internal.worker_lost` (requeued once). HTTP/proxy timeouts
   should cover upload, polls, and artifact download — not necessarily the
   whole transcription.
3. **Concurrency:** `runtime.pool_size` workers; each holds its own model copy.
   At `pool_size: 1` jobs are serial.
4. **Models:** `/api/v1/models` only lists descriptors whose GGUF file is
   present; missing weights are excluded at scan time. Submit options outside a
   model's advertised menus are rejected (`validation.option_unsupported`).
5. **Artifacts:** download only names from the result manifest; `meta.json` and
   `normalized.wav` are not downloadable. Layout:
   [`PIPELINE.md`](PIPELINE.md).
6. **TTL:** finished jobs expire after `runtime.job_ttl_seconds` (default
   86400) → `410 job.expired`. `DELETE` cancels a queued/running job or
   releases a terminal job early.
7. **No OpenAI-shaped API:** there is no `/v1/audio/transcriptions` route.
8. **Secrets:** LLM detector credentials live only in `config.json`; they never
   appear in results. Rotate tokens in config and restart.

