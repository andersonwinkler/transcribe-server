# transcribe-server

A self-hosted transcription service: audio or video in, timestamped transcript
out — optionally with detected advertisement segments cut from the audio.

It exposes an HTTP job API and a bundled web UI. Jobs are submitted over HTTP,
processed by a pool of disposable worker processes, and stored on local disk
for a limited time. Nothing is archived: finished jobs expire after a
configurable TTL and their files are wiped. The server keeps no catalog of
your media — a client that needs a result later downloads it within the TTL or
resubmits.

Transcription itself is performed by a local **transcribe.cpp** installation
(`libtranscribe` + its backends + the `transcribe-cpp` Python binding).
transcribe-server is the job server around it: ingest, normalize, transcribe,
optional LLM ad-detection, ad-free rendering, artifact storage.

Pipeline: `ingest` → `normalize` → `transcribe` → `detect` → `cut` → `render`
(the last three run only when ad removal is requested).

* **Python 3.9+**, async job API + live OpenAPI (there is **no**
  OpenAI-shaped API), bundled web UI at `/`.
* Model **weights are not in this repository**: `models/*.json` are descriptor
  *templates*; you supply the `.gguf` files.
* Version: see [`VERSION`](VERSION) (independent of the `transcribe.cpp` /
  binding version).

## Documentation

| Document | Contents |
|---|---|
| [`docs/API.md`](docs/API.md) | HTTP API: endpoints, request/response shapes, `job_options`, result document, artifacts, authentication, error taxonomy |
| [`docs/CONFIGURATION.md`](docs/CONFIGURATION.md) | every `config.json` key and default, the model-descriptor schema, model installation |
| [`docs/PIPELINE.md`](docs/PIPELINE.md) | pipeline semantics, ad removal, job storage & artifact naming, worker pool behaviour |
| [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) | packaged service, systemd, reverse proxies, routine checks, troubleshooting, upgrades, uninstall |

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
| Python **3.9+** | the code and dependency ranges are held to the 3.9 floor |
| A working local **transcribe.cpp** installation (`libtranscribe` shared library + backends) and the matching **`transcribe-cpp`** Python binding | the transcription backend; the packaged install points at a prefix such as `/opt/transcribe.cpp/current` (set via `TRANSCRIBE_CPP` / `TRANSCRIBE_LIBRARY`) |
| `ffmpeg` on `PATH` | decode + normalize to 16 kHz mono PCM, ad-free-audio render |
| `ffprobe` on `PATH` | duration/format probing during ingest, cut and render |
| `yt-dlp` on `PATH` (optional) | only for `url` / `youtube` inputs; path configurable via `ingest.ytdlp_binary` |
| An OpenAI/Anthropic/Ollama-style HTTP completion endpoint (optional) | only for ad detection (`remove_ads`) |

Missing `ffmpeg`/`ffprobe` does **not** stop the server from booting: startup
logs a warning and `/api/v1/health` still answers, but URL/YouTube ingest, any
non-WAV input and ad removal fail at run time.

## Install (packaged, `/opt`)

Prerequisite: a working **transcribe.cpp** prefix (shared library + backends),
e.g. `/opt/transcribe.cpp/current` containing `lib64/libtranscribe.so` (or
`lib/libtranscribe.so`).

```bash
# 1) transcribe.cpp itself — use its own installer/build.
#    Result: /opt/transcribe.cpp/current/lib64/libtranscribe.so exists

# 2) transcribe-server
export TRANSCRIBE_CPP=/opt/transcribe.cpp/current
# Optional overrides (defaults: auto-detect backend, device chosen by backend):
#   TRANSCRIBE_BACKEND=<backend> TRANSCRIBE_DEVICE=<index>
#   TRANSCRIBE_SERVER_API_KEY=<token>   # skip auto-generation
./scripts/install.sh

# 3) Edit secrets / models / compute placement
sudoedit /opt/transcribe-server/current/config.json   # mode 640

# 4) Point models/*.json `gguf` at your weights (or place files under
#    models_dir), then enable:
sudo systemctl enable --now transcribe-server.service
```

API + UI: `http://127.0.0.1:8010` · OpenAPI: `/api/docs` · optional Apache
example: [`apache/transcribe-proxy.conf.example`](apache/transcribe-proxy.conf.example)
(`/transcribe/` → `:8010`).

`install.sh` (run as any user; it re-executes under `sudo`):

- Installs the code into `/opt/transcribe-server/<VERSION>/` and points
  `/opt/transcribe-server/current` at it.
- Creates a system user `transcribe` (override with `TRANSCRIBE_USER=…`) with
  home `/var/lib/transcribe-server`; generates `auth.keys[0].token` on first
  install unless `TRANSCRIBE_SERVER_API_KEY` is set.
- Installs code **root-owned**; `config.json` is `root:transcribe` mode `640`;
  job scratch lives under the state dir (`runtime.work_dir`).
- Creates a local venv, installs `requirements.txt`, and installs the
  pure-Python `transcribe-cpp` binding matching `$TRANSCRIBE_CPP/VERSION`
  (`--no-deps`); the service resolves the native library via
  `TRANSCRIBE_LIBRARY`.
- Adds the service user to `video` / `render` groups when they exist (device
  access for GPU backends).
- Installs `transcribe-server.service` and runs `systemctl daemon-reload`
  (enabling/starting stays manual, step 4 above).

## Uninstall

```bash
./scripts/uninstall.sh              # stop service, remove this VERSION under /opt
./scripts/uninstall.sh --all        # remove every /opt/transcribe-server/* version
./scripts/uninstall.sh --purge      # also drop the service user and state dir
```

The transcribe.cpp installation and any web-server proxy drop-in are left
untouched. Details: [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md).

## Dev checkout (venv, no `/opt`)

```bash
git clone <repository-url> transcribe-server
cd transcribe-server
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# transcribe-cpp binding matching your native transcribe.cpp install:
pip install --no-deps transcribe-cpp==<native-base-version>
export TRANSCRIBE_LIBRARY=/path/to/transcribe.cpp/lib64/libtranscribe.so
```

Run:

```bash
cp config.example.json config.json      # then set auth.keys[0].token to a
                                        # long random string — empty tokens
                                        # are disabled by design
python -m server --config config.json   # binds runtime.host:runtime.port
curl -s http://127.0.0.1:8010/api/v1/health
# {"status":"ok","version":"<VERSION>"}
```

`python -m server` must run from the repository checkout (that directory is
the package; set `PYTHONPATH` otherwise). `--host`/`--port` override the
config; defaults are `127.0.0.1:8010`.

Adding a model: copy a descriptor template from `models/`, set `id` (must
equal the filename) and `gguf`, place your weights in `models_dir` —
see [`docs/CONFIGURATION.md`](docs/CONFIGURATION.md).

Submitting a job (multipart upload; full API: [`docs/API.md`](docs/API.md)):

```bash
TOKEN=$(python3 -c "import json;print(json.load(open('config.json'))['auth']['keys'][0]['token'])")
curl -s -X POST http://127.0.0.1:8010/api/v1/jobs \
  -H "Authorization: Bearer $TOKEN" \
  -F file=@episode.mp3 \
  -F model=whisper-large-v3-turbo \
  -F timestamps=segment
# 202 {"job_id":"<32-hex>"}
```

## Current limitations

* **Weights are not bundled** and nothing here downloads them; descriptors
  name GGUF files you place yourself.
* **Not a pip-installable distribution** — no wheel, no console script; run
  `python -m server` from a checkout (or put the checkout on `PYTHONPATH`).
* The `transcribe-cpp` binding is version-pinned to its native library and
  may have no wheel for every Python/platform combination; install the
  version matching your transcribe.cpp build (newer Pythons usually have
  wider wheel coverage).
* Progress reporting is coarse (start/end of transcription) because the
  binding exposes no incremental hook on the batch path.
* Default audio container is `cut.format` (FLAC); a job may override it with
  `audio_format`. Transcript container defaults to JSON; override with
  `transcript_format` (JSON or multipart).
* No TLS, no accounts, no rate limiting, no webhooks — put a reverse proxy in
  front and poll.
* The job table is in-memory: a process restart does not recover in-flight
  jobs (clients resubmit). Model residency is bounded by
  `runtime.worker_idle_exit_seconds` and, when set (> 0),
  `runtime.model_keep_alive_seconds` — whichever fires first frees memory;
  the next job pays a cold start or worker respawn.

## License

MIT
