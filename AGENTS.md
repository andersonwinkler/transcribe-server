# AGENTS.md — getting a working transcribe-server

Instructions for autonomous agents: install this project and leave it in a
**working, verified** state. Human docs: [`README.md`](README.md) and
[`docs/`](docs). Do not improvise around unknowns — the failure modes below
are the ones that actually bite.

## 0. Ground rules

- The loader is **strict**: any unknown key or wrong type in `config.json`
  aborts startup naming the section/key. Edit, don't regenerate.
- Never commit or echo `config.json` (it holds the API token; it is
  `.gitignore`d). To read the token back, use `python3 -c` on the file, and
  don't paste it into logs or reports.
- Model **weights are not in this repo**. A descriptor whose `.gguf` file is
  missing is silently excluded from `/api/v1/models`. No weights ⇒ no
  transcribable model, and that is a config state, not a bug.
- Verify every step against the live server before claiming success. "The
  server started" is not "a working installation" — a working installation
  completes a job end-to-end (§6).

## 1. Prerequisites

Check all of these first; install what's missing:

```bash
python3 --version                      # ≥ 3.9
ffmpeg -version | head -1 && ffprobe -version | head -1
command -v yt-dlp || echo "optional: only for url/youtube inputs"
```

Native backend: a transcribe.cpp installation providing the shared library
(`lib64/libtranscribe.so` or `lib/libtranscribe.so`) and the Python binding
`transcribe-cpp` **matching the native version** (it is version-pinned and
0.x). Locate it and note the version (packaged layout shown; other prefixes
are fine — ask the user if neither path exists):

```bash
ls /opt/transcribe.cpp/current/lib64/libtranscribe.so 2>/dev/null || \
  ls /opt/transcribe.cpp/current/lib/libtranscribe.so 2>/dev/null || \
  echo "libtranscribe.so not in default prefix — ask where it is installed"
cat /opt/transcribe.cpp/current/VERSION 2>/dev/null
```

If no native library exists, stop and ask the user where their transcribe.cpp
installation is (or whether to install one) — the server boots fine without
it, but every job fails at `model.load_failed`. Do **not** scan the whole
filesystem for the library.

## 2. Packaged install (system service)

Default path when the user wants a system service. Use `scripts/install.sh`
(re-executes under `sudo`; needs the transcribe.cpp prefix from §1; honors
`TRANSCRIBE_CPP`, `TRANSCRIBE_BACKEND`, `TRANSCRIBE_DEVICE`,
`TRANSCRIBE_SERVER_API_KEY`, `TRANSCRIBE_USER`). It creates user
`transcribe`, `/opt/transcribe-server/<VERSION>/`, venv, and the systemd unit
— enabling/starting stays manual. Details:
[`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md).

```bash
export TRANSCRIBE_CPP=/opt/transcribe.cpp/current
./scripts/install.sh
sudoedit /opt/transcribe-server/current/config.json
# point models/*.json gguf at real weights under models_dir
sudo systemctl enable --now transcribe-server.service
journalctl -u transcribe-server -n 50
```

Rollback: `scripts/uninstall.sh` (`--all`, `--purge`); leaves transcribe.cpp
untouched.

## 3. Dev checkout (no systemd)

Only when the user wants a repo-local process instead of `/opt`:

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
pip install --no-deps transcribe-cpp==<version matching the native library>
export TRANSCRIBE_LIBRARY=/path/to/libtranscribe.so   # persist in the unit or shell profile
python -c "import server, transcribe_cpp; print('imports ok')"
```

`--no-deps` is required (the binding must not pull its own deps). If no wheel
exists for this Python, prefer a newer Python in the venv over building from
source; report what you did.

## 4. Config / secrets (and a model)

Packaged installs already seed `config.json` and an API token. For a
checkout:

```bash
cp config.example.json config.json
# set a real token (empty tokens are disabled BY DESIGN — nothing authenticates):
python3 - <<'PY'
import json, secrets
c = json.load(open("config.json"))
c["auth"]["keys"][0]["token"] = secrets.token_hex(24)
json.dump(c, open("config.json", "w"), indent=2)
PY
TOKEN=$(python3 -c "import json;print(json.load(open('config.json'))['auth']['keys'][0]['token'])")
```

Packaged token read (never echo in reports):

```bash
TOKEN=$(sudo python3 -c "import json;print(json.load(open('/opt/transcribe-server/current/config.json'))['auth']['keys'][0]['token'])")
```

Optional, only if the user requested specific compute placement: set
`runtime.backend` / `runtime.device` (list devices with
`transcribe-cli --list-devices`). Defaults (`auto` / `null`) are correct for
headless first runs — do not guess device indices.

Copy a descriptor template and point `gguf` at weights that **exist on disk**:

```bash
cp models/whisper-large-v3-turbo.json models/my-model.json
# edit models/my-model.json: "id": "my-model"  (MUST equal the filename stem)
#                            "gguf": "<weights filename, inside models_dir>"
```

If the user has GGUF weights, use them (place/symlink under `models_dir`).
If they do not, ask — do **not** fabricate a "working" model with an empty
placeholder file just to make `/api/v1/models` non-empty (presence is the
only gate; the job would then fail `model.load_failed` and you would report
a false success). Descriptor schema:
[`docs/CONFIGURATION.md`](docs/CONFIGURATION.md).

## 5. Start & verify boot

Packaged: unit already started in §2. Dev:

```bash
python -m server --config config.json        # run from the repo root (the checkout IS the package)
# or: ./bin/run-server.sh
```

Run a checkout server as a background process and watch its startup log: it
names every excluded descriptor and why. Then:

```bash
curl -s http://127.0.0.1:8010/api/v1/health
# must be exactly: {"status":"ok","version":"<VERSION>"}
curl -s -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8010/api/v1/models
# must contain your model id (an empty list = §4 not done)
curl -s -o /dev/null -w '%{http_code}\n' -H "Authorization: Bearer $TOKEN" \
  http://127.0.0.1:8010/api/v1/jobs/nonexistent0000   # must be 404
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8010/api/v1/models  # must be 401
```

## 6. End-to-end proof (required before claiming success)

Generate a short test recording and drive one job through:

```bash
ffmpeg -y -f lavfi -i "sine=frequency=440:duration=3" -ar 16000 /tmp/tone.wav
ID=$(curl -s -X POST http://127.0.0.1:8010/api/v1/jobs \
  -H "Authorization: Bearer $TOKEN" \
  -F file=@/tmp/tone.wav -F model=my-model -F timestamps=segment \
  | python3 -c 'import json,sys;print(json.load(sys.stdin)["job_id"])')
# poll (state: queued|running|succeeded|failed; transcription progress is
# coarse — 0 then 100 — silence is not a hang until progress_stall_seconds):
curl -s -H "Authorization: Bearer $TOKEN" "http://127.0.0.1:8010/api/v1/jobs/$ID"
curl -s -H "Authorization: Bearer $TOKEN" "http://127.0.0.1:8010/api/v1/jobs/$ID/result"
```

Success = `state:"succeeded"` and a non-empty `artifacts` list; then download
one artifact via its manifest `url` and confirm HTTP 200 with real bytes. An
empty-result transcript from a sine tone can legitimately surface as
`model.run_failed` — if so, retry with a speech sample before calling the
install broken. Never conclude from a single failed poll: read `error.code`
and match it against [`docs/API.md`](docs/API.md) § Error taxonomy.

API-only variant (no real weights available, e.g. CI): say so explicitly in
your report and verify only §5's checks — do not describe it as a working
transcription install.

## 7. Failure modes you will actually hit

| Symptom | Cause / fix |
|---|---|
| startup aborts `Unknown key(s)…` | you added a key `config.py` doesn't define — check `docs/CONFIGURATION.md`, don't "fix" the code |
| everything answers `401 auth.invalid_key` | token is still `""` (§4) or header missing/malformed (`Bearer`, not `Token`) |
| `/api/v1/models` → `[]` | descriptor excluded: filename ≠ `id`, GGUF missing, invalid JSON — the startup log names the reason |
| `ModuleNotFoundError: No module named server` | not run from the checkout; `cd` to the repo root (or set `PYTHONPATH`) |
| `model.load_failed` | binding/native version mismatch, wrong weights, or descriptor cross-check mismatch (worker log lists it) |
| non-WAV/URL jobs die early | `ffmpeg`/`ffprobe` not on the service's `PATH` |
| `pip install transcribe-cpp` pulls deps / fails | you forgot `--no-deps`, or no wheel for this Python (§3) |

## 8. Optional reverse proxy

If the user wants Apache/nginx in front, use
[`apache/transcribe-proxy.conf.example`](apache/transcribe-proxy.conf.example)
(`/transcribe/` → `:8010`). After reload, re-check health and an authenticated
`/api/v1/models` through the public prefix. See
[`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md).

## 9. Report

Your final answer must state, with the command outputs as evidence: binding +
native library version used, which model descriptor is active (and that its
GGUF is real), health/models/401/404 probe results, the job id and its final
state + artifact manifest, anything you could NOT verify, and anything you
changed outside the repo (systemd units, users, `/opt`, reverse-proxy
configs). Never include the raw API token or LLM secrets in the report.
