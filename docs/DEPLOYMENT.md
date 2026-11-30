# transcribe-server deployment

Operational companion to the README: packaged install layout, systemd, reverse
proxy, security, routine checks, troubleshooting, upgrades, and uninstall. If
this file and the README disagree, the README wins; if either and the code
disagree, the code wins.

## Packaged layout

`scripts/install.sh` installs into `/opt/transcribe-server/<VERSION>/` and
points `/opt/transcribe-server/current` at that prefix:

```text
/opt/transcribe-server/current/
  bin/run-server.sh
  server/
  models/                 # descriptor JSON templates
  venv/
  config.json             # root:transcribe mode 640
  apache/*.example
/var/lib/transcribe-server/
  work/                   # runtime.work_dir (jobs scratch)
  cache/
```

The native transcribe.cpp library stays separate under
`/opt/transcribe.cpp/current`; the service unit sets `TRANSCRIBE_LIBRARY` at
`lib64/libtranscribe.so` (or `lib/` on installs that use it).

Dev checkouts can instead run `python -m server --config config.json` from the
repo root (see README).

## What install does

Run as any user; it re-executes under `sudo`. Does **not** install
transcribe.cpp itself.

- Resolves `libtranscribe.so` from `TRANSCRIBE_LIBRARY` or
  `$TRANSCRIBE_CPP/lib64|lib/` (default `TRANSCRIBE_CPP=/opt/transcribe.cpp/current`).
- Creates state dir `/var/lib/transcribe-server/{cache,work}` (override
  `TRANSCRIBE_STATE_DIR`).
- Creates system user `transcribe` (override `TRANSCRIBE_USER`) with home =
  state dir; `chmod 700` on the state dir.
- Adds the user to `video` / `render` when those groups exist.
- Installs into `/opt/transcribe-server/<VERSION>/` (rsync `server/`, copy
  `bin/`, model descriptor templates without `.gguf`, docs, apache examples,
  `VERSION`, `LICENSE`, `requirements.txt`).
- Seeds `config.json` from `config.example.json` on first install: absolute
  `work_dir` / `models_dir`, optional `TRANSCRIBE_BACKEND` /
  `TRANSCRIBE_DEVICE`; generates `auth.keys[0].token` (or
  `TRANSCRIBE_SERVER_API_KEY`); on upgrade keeps existing config but fills an
  empty token.
- Creates a venv; `pip install -r requirements.txt`; installs
  `transcribe-cpp==<native VERSION>` with `--no-deps` (or
  `TRANSCRIBE_CPP_WHEEL`).
- Permissions: prefix `root:root`; `config.json` `root:transcribe` mode
  `640`.
- Writes the systemd unit (sed paths/user/library), symlinks `current`,
  `systemctl daemon-reload`; enabling/starting stays manual.

```bash
sudoedit /opt/transcribe-server/current/config.json
sudo systemctl enable --now transcribe-server.service
journalctl -u transcribe-server -f
sudo systemctl restart transcribe-server.service   # after config edits
```

API token (packaged install):

```bash
sudo python3 -c "import json;print(json.load(open('/opt/transcribe-server/current/config.json'))['auth']['keys'][0]['token'])"
```

## systemd

The unit ships as
[`../systemd/transcribe-server.service`](../systemd/transcribe-server.service)
and is installed (with `daemon-reload`) by `scripts/install.sh`; enabling and
starting stays manual.

Config changes take effect on restart. The job table is in-memory, so a
process restart starts empty — in-flight and queued jobs are not recovered
(orphan dirs under `work_dir` may remain until TTL/manual cleanup). Clients
resubmit; that is the contract.

The unit runs as the service user (`User=transcribe` by default), with
`PrivateTmp`, `NoNewPrivileges`, `UMask=0027`, `Restart=on-failure`, and
`HOME`/`XDG_CACHE_HOME` inside the state dir.

Sizing: each worker in `runtime.pool_size` holds its **own** copy of the model
in RAM/VRAM, and jobs are serial at `pool_size: 1`. Idle workers exit after
`runtime.worker_idle_exit_seconds` and free that memory; the next job respawns
them. To free a big model earlier without killing the worker, set
`runtime.model_keep_alive_seconds` (> 0): an idle resident model is unloaded
inside the live worker and reloaded on the next job — whichever of the two
idle timers fires first wins.

## Reverse proxy

The API is namespaced under `/api/v1/`, and the web UI at `/` uses relative
asset paths and relative API calls, so a prefix mount needs no backend change.
TLS terminates at the proxy; the backend stays on `127.0.0.1`.

An Apache httpd example ships at
[`../apache/transcribe-proxy.conf.example`](../apache/transcribe-proxy.conf.example)
(mount `/transcribe/` → `:8010`). Copy it into your httpd `conf.d` (path
varies by distro), adjust `Require` rules, and reload the web server.

nginx sketch:

```nginx
location /transcribe/ {
    proxy_pass http://127.0.0.1:8010/;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto $scheme;
    client_max_body_size 1024m;   # match runtime.max_upload_bytes (default 1 GiB)
    proxy_read_timeout 3600s;     # long jobs: keep the read timeout above job runtime
}
```

The `Authorization: Bearer …` header is passed through untouched; the server
does no TLS of its own.

## Security

- systemd runs as **`transcribe`** (not root). Code under the prefix is
  root-owned; `config.json` is `root:transcribe` mode `640`; job scratch lives
  under the state dir (`chmod 700`).
- Bearer tokens in `auth.keys[]`; empty tokens are disabled by design. Default
  bind is `127.0.0.1:8010`. Off localhost, terminate **HTTPS** in front.
- No TLS, accounts, rate limiting, or webhooks in-process — put those at the
  proxy.
- Unit hardening: `PrivateTmp`, `NoNewPrivileges`, `UMask=0027`.
- LLM detector credentials live only in `config.json` and never appear in API
  responses.

## Routine checks

```bash
curl -s http://127.0.0.1:8010/api/v1/health                       # alive?
TOKEN=$(sudo python3 -c "import json;print(json.load(open('/opt/transcribe-server/current/config.json'))['auth']['keys'][0]['token'])")
curl -s -H "Authorization: Bearer $TOKEN" \
     http://127.0.0.1:8010/api/v1/models | python3 -m json.tool    # menu sane?
curl -s http://127.0.0.1:8010/api/openapi.json | python3 -c \
     'import json,sys; print(sorted(json.load(sys.stdin)["paths"]))'
journalctl -u transcribe-server -f
```

An empty `models` list means every descriptor was excluded — the startup log
names the reason for each one (missing GGUF, `id` ≠ filename stem, invalid
descriptor, or duplicate `id`).

## Troubleshooting

| Symptom | Likely cause / fix |
|---|---|
| `401 auth.invalid_key` on every route | `auth.keys[].token` is still `""` (disabled by design) or the client sends a different token |
| model missing from `/api/v1/models` | startup log line: missing GGUF, descriptor `id` not equal to its filename, invalid descriptor, or duplicate `id` |
| `ModuleNotFoundError: No module named server` | `python -m server` was started outside the checkout/prefix — set `WorkingDirectory`/`cd` (or use `bin/run-server.sh`) |
| `model.load_failed` | weights don't match the descriptor, or `runtime.backend` / `runtime.device` don't fit the host; the worker log carries the cross-check mismatch list |
| the wrong compute device is used | set `runtime.backend` + `runtime.device` (index from `transcribe-cli --list-devices`) and restart; the supervisor copies those onto workers |
| `ingest.youtube_unavailable` | `yt-dlp` missing/outdated or the video is gated |
| `ingest.download_failed` on a URL job | the URL isn't directly fetchable from the server |
| normalize/cut stages fail early | `ffmpeg`/`ffprobe` not on the service's `PATH` (systemd does not inherit your shell's) |
| `detector.llm_unavailable` / `detector.llm_timeout` | the configured `llm.base_url` endpoint is slow or down; transcription without `remove_ads` is unaffected |
| `internal.worker_lost` | worker died or stalled (`runtime.progress_stall_seconds`); the job is requeued once, then fails |
| `job.expired` (`410`) | past `runtime.job_ttl_seconds` — resubmit; nothing is archived |
| disk growth in `runtime.work_dir` | it self-purges on TTL; `rm -rf <work_dir>/jobs/*` is always safe (in-flight jobs fail and get resubmitted) |

## Upgrades

Upgrade the packaged server by installing a newer checkout (re-run
`./scripts/install.sh`); existing `config.json` is preserved (empty API token
filled if needed). Restart the unit; expect in-flight jobs to be lost (clients
resubmit).

The `transcribe-cpp` binding is 0.x and version-pinned to its native library.
Upgrade the engine by installing a new `/opt/transcribe.cpp/<ver>/`, pointing
`current` at it, refreshing `TRANSCRIBE_LIBRARY` + the venv wheel (or
re-running install), and restarting. Load each model once after an upgrade: a
descriptor that no longer matches the binding fails with `model.load_failed`
and a log line listing the cross-check mismatches, instead of quietly
producing bad transcripts.

## Uninstall

```bash
./scripts/uninstall.sh              # this VERSION
./scripts/uninstall.sh --all        # every /opt/transcribe-server/*
./scripts/uninstall.sh --purge      # also user + /var/lib/transcribe-server
```

Leaves `/opt/transcribe.cpp` and any web-server proxy drop-in untouched.
