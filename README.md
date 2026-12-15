# transcribe-server

Transcription job server: audio or video in, timestamped transcript out —
optionally with detected advertisement segments cut from the audio.

It exposes an HTTP job API and a bundled web UI. Jobs are submitted over HTTP,
processed by a pool of disposable worker processes, and stored on local disk
for a limited time. Nothing is archived: finished jobs expire after a
configurable TTL and their files are wiped.

Transcription is performed by a local **transcribe.cpp** installation
(`libtranscribe` + backends + the `transcribe-cpp` Python binding).
transcribe-server is the job layer around it: ingest, normalize, transcribe,
optional LLM ad-detection, ad-free rendering, artifact storage.

Version: see [`VERSION`](VERSION) (independent of the `transcribe.cpp` /
binding version). Live OpenAPI: `http://<host>:8010/api/docs`.

## Why this exists

transcribe.cpp provides the native ASR engine and Python binding. It does not
ship a multi-job HTTP service, upload/URL ingest, artifact TTL, or a browser
UI.

**transcribe-server** adds that operational layer:

| | Raw `transcribe.cpp` / CLI | This project |
|--|---------------------------|--------------|
| Request model | Local CLI / library call | Job queue → poll → result + artifacts |
| Ingest | Caller supplies a file | Upload, URL, or YouTube (`yt-dlp`) |
| Progress | N/A | Coarse job stages (binding has no batch incremental hook) |
| Ad removal | Not included | Optional LLM detect → cut → render |
| Delivery | Caller-managed files | TTL-bounded artifacts under `work_dir` |
| Secrets / models | Ad hoc | Server `config.json` + model descriptors |
| UI | None | Drop-zone UI at `/` |
| Install | Native prefix | `/opt/transcribe-server/<ver>/` next to transcribe.cpp |

Pipeline: `ingest` → `normalize` → `transcribe` → `detect` → `cut` → `render`
(the last three run only when ad removal is requested).

## Documentation

| Document | Contents |
|---|---|
| [`docs/API.md`](docs/API.md) | HTTP API: endpoints, `job_options`, result document, artifacts, auth, errors |
| [`docs/CONFIGURATION.md`](docs/CONFIGURATION.md) | Every `config.json` key and default, model-descriptor schema |
| [`docs/PIPELINE.md`](docs/PIPELINE.md) | Pipeline semantics, ad removal, job storage, worker pool |
| [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) | Packaged service, systemd, proxy, checks, upgrades, uninstall |

## Layout

```text
transcribe-server/
  VERSION
  config.example.json
  README.md                 ← this file
  AGENTS.md                 ← runbook for AI agents installing this project
  docs/                     ← API, configuration, pipeline, deployment
  bin/run-server.sh         ← starts API+UI with the install venv + TRANSCRIBE_LIBRARY
  server/                   ← FastAPI app (no GGUF weights)
  models/                   ← descriptor *templates* only (*.json)
  scripts/install.sh        → /opt/transcribe-server/<VERSION>/
  scripts/uninstall.sh      ← stop service; remove prefix (optional --all/--purge)
  systemd/transcribe-server.service
  apache/transcribe-proxy.conf.example
```

## Requirements

| Requirement | Why |
|---|---|
| Python **3.9+** | Code and dependency ranges hold to the 3.9 floor |
| Local **transcribe.cpp** (`libtranscribe` + backends) and matching **`transcribe-cpp`** binding | Transcription backend; packaged install points at e.g. `/opt/transcribe.cpp/current` |
| `ffmpeg` on `PATH` | Decode + normalize to 16 kHz mono PCM; ad-free render |
| `ffprobe` on `PATH` | Duration/format probing during ingest, cut, and render |
| `yt-dlp` on `PATH` (optional) | Only for `url` / `youtube` inputs (`ingest.ytdlp_binary`) |
| OpenAI/Anthropic/Ollama-style HTTP completion endpoint (optional) | Only for ad detection (`remove_ads`) |

Missing `ffmpeg`/`ffprobe` does **not** stop the server from booting: startup
logs a warning and `/api/v1/health` still answers, but URL/YouTube ingest,
inputs that need re-encode (anything that is not already 16 kHz mono 16-bit
PCM WAV), and ad removal fail at run time.

## Install (packaged, `/opt`)

Prerequisite: a working **transcribe.cpp** prefix, e.g.
`/opt/transcribe.cpp/current` containing `lib64/libtranscribe.so` (or
`lib/libtranscribe.so`).

```bash
# 1) transcribe.cpp itself — use its own installer/build.
#    Result: /opt/transcribe.cpp/current/lib64/libtranscribe.so exists

# 2) transcribe-server
export TRANSCRIBE_CPP=/opt/transcribe.cpp/current
# Optional: TRANSCRIBE_BACKEND=… TRANSCRIBE_DEVICE=…
#           TRANSCRIBE_SERVER_API_KEY=…   # skip auto-generation
./scripts/install.sh

# 3) Edit secrets / models / compute placement
sudoedit /opt/transcribe-server/current/config.json   # mode 640

# 4) Point models/*.json `gguf` at your weights (or place files under
#    models_dir), then enable:
sudo systemctl enable --now transcribe-server.service
```

`install.sh` (run as any user; it re-executes under `sudo`):

- Installs into `/opt/transcribe-server/<VERSION>/` and points
  `/opt/transcribe-server/current` at it
- Creates system user `transcribe` (override `TRANSCRIBE_USER`) with home
  `/var/lib/transcribe-server`; generates `auth.keys[0].token` on first
  install unless `TRANSCRIBE_SERVER_API_KEY` is set
- Installs code **root-owned**; `config.json` is `root:transcribe` mode
  `640`; job scratch under `runtime.work_dir` in the state dir
- Creates a local venv, installs `requirements.txt`, and installs the
  pure-Python `transcribe-cpp` binding matching `$TRANSCRIBE_CPP/VERSION`
  (`--no-deps`); the service resolves the native library via
  `TRANSCRIBE_LIBRARY`
- Adds the service user to `video` / `render` when they exist
- Installs the systemd unit and runs `daemon-reload` (enable/start stays
  manual)

API + UI: `http://127.0.0.1:8010` · OpenAPI: `/api/docs`

Details: [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md).

## Uninstall

```bash
./scripts/uninstall.sh              # stop service, remove this VERSION under /opt
./scripts/uninstall.sh --all        # remove every /opt/transcribe-server/* version
./scripts/uninstall.sh --purge      # also drop the service user and state dir
```

Leaves the transcribe.cpp installation and any web-server proxy drop-in
untouched.

## Configuration

File: `/opt/transcribe-server/<ver>/config.json` (see `config.example.json`).
Packaged service: `TRANSCRIBE_SERVER_CONFIG` → `<prefix>/config.json`
(`bin/run-server.sh` passes `--config` for you). `--host` / `--port` override
bind settings.

The loader is **strict**: unknown keys or wrong types abort startup.

Must-set / commonly edited:

| Key | Meaning |
|-----|---------|
| `auth.keys[].token` | Bearer token(s); empty tokens are disabled by design |
| `models_dir` + descriptors | Point `gguf` at real weights; `id` must match filename stem |
| `runtime.host` / `runtime.port` | Bind (default `127.0.0.1:8010`) |
| `runtime.backend` / `runtime.device` | Compute placement (`auto`, …) |
| `runtime.work_dir` | Job scratch (packaged default under `/var/lib/transcribe-server/work`) |
| `llm.*` | Required only for `remove_ads` |

Full key reference: [`docs/CONFIGURATION.md`](docs/CONFIGURATION.md). Restart
after editing.

## API

Full reference: [`docs/API.md`](docs/API.md). There is **no** OpenAI-shaped
transcription route.

```text
GET  /api/v1/health              (no auth)
GET  /api/v1/models
POST /api/v1/jobs                → 202 { job_id }  (multipart upload or JSON url/youtube)
GET  /api/v1/jobs/{id}
GET  /api/v1/jobs/{id}/result
GET  /api/v1/jobs/{id}/artifacts/{name}
DELETE /api/v1/jobs/{id}
```

Authenticated routes: `Authorization: Bearer <token>` from `auth.keys[]`.

## UI

Bundled browser UI at `/`. Same origin, asks for a token when auth is
required, submits jobs and polls status. Exposes no knobs beyond what the API
accepts.

## Behavior notes

- Stages: `ingest` → `normalize` → `transcribe` → (`detect` → `cut` →
  `render` when ad removal is requested).
- Normalize produces 16 kHz mono PCM for ASR only; ad-free audio is cut from
  the **original** media.
- Finished jobs expire after `runtime.job_ttl_seconds` (default 86400); files
  are wiped. No long-term media catalog.
- Worker pool: disposable processes (`runtime.pool_size`, default 1); idle
  exit / optional model keep-alive free memory.

Details: [`docs/PIPELINE.md`](docs/PIPELINE.md).

## Relation to transcribe.cpp

The native prefix under `TRANSCRIBE_CPP` / `TRANSCRIBE_LIBRARY` remains usable
on its own (CLI / library). Stopping transcribe-server does not remove it.
Avoid saturating the same GPU/device with a heavy local CLI job and a server
worker at once.

## Development

```bash
git clone <repository-url> transcribe-server
cd transcribe-server
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
pip install --no-deps transcribe-cpp==<native-base-version>
export TRANSCRIBE_LIBRARY=/path/to/transcribe.cpp/lib64/libtranscribe.so

cp config.example.json config.json
# set auth.keys[0].token to a long random string — empty tokens authenticate nothing
python -m server --config config.json
# or: ./bin/run-server.sh   (uses .venv or venv + probes TRANSCRIBE_LIBRARY)
curl -s http://127.0.0.1:8010/api/v1/health
# {"status":"ok","version":"<VERSION>"}
```

`python -m server` must run from the repository checkout (or put that
directory on `PYTHONPATH`). Adding a model: copy a descriptor template from
`models/`, set `id` (== filename stem) and `gguf`, place weights under
`models_dir` — see [`docs/CONFIGURATION.md`](docs/CONFIGURATION.md).

Example job (multipart; full API: [`docs/API.md`](docs/API.md)):

```bash
TOKEN=$(python3 -c "import json;print(json.load(open('config.json'))['auth']['keys'][0]['token'])")
curl -s -X POST http://127.0.0.1:8010/api/v1/jobs \
  -H "Authorization: Bearer $TOKEN" \
  -F file=@episode.mp3 \
  -F model=whisper-large-v3-turbo \
  -F timestamps=segment
# 202 {"job_id":"<32-hex>"}

# Speaker diarization + timestamps (models with capabilities.diarize=true;
# diarize defaults to true there — pass model_options to override per job):
curl -s -X POST http://127.0.0.1:8010/api/v1/jobs \
  -H "Authorization: Bearer $TOKEN" \
  -F file=@meeting.ogg \
  -F model=multitalker-parakeet-streaming-0.6b-v1 \
  -F timestamps=token \
  -F 'model_options={"diarize": true}'
```

## Reverse proxy

Optional Apache example:
[`apache/transcribe-proxy.conf.example`](apache/transcribe-proxy.conf.example)
(`/transcribe/` → `:8010`). See [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md).

## Security

- Runs as **`transcribe`** (not root); code root-owned; `config.json` mode
  `640`; job scratch under the state dir.
- Bearer tokens in `auth.keys`; empty tokens disabled. Default bind is
  loopback; use HTTPS off localhost.
- No TLS, accounts, rate limiting, or webhooks in-process — terminate those
  at the proxy.

More: [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md).

## Current limitations

- Not a pip-installable distribution — run `python -m server` from a checkout
  (or packaged `/opt` install).
- The `transcribe-cpp` binding is version-pinned to its native library; install
  the version matching your transcribe.cpp build.
- Progress reporting is coarse (start/end of transcription) because the
  binding exposes no incremental hook on the batch path.
- Default ad-free audio container is `cut.format` (FLAC); override per job with
  `audio_format` (`flac` \| `wav` \| `aac` \| `opus` \| `mp3`). Transcript
  container defaults to JSON; override with `transcript_format` (`json` \|
  `srt` \| `vtt` \| `txt`).
- The job table is in-memory: a process restart does not recover in-flight
  jobs (clients resubmit). Model residency is bounded by
  `runtime.worker_idle_exit_seconds` and, when set (> 0),
  `runtime.model_keep_alive_seconds`.

## License

MIT — see [`LICENSE`](LICENSE).

This project does **not** redistribute transcribe.cpp or model weights;
operators supply the native library prefix, GGUF files, and secrets in
`config.json` (not in this repository).
