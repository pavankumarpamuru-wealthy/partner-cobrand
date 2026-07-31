# ADR-001: Personalised Branding Video as a Python Cloud Run Service

## Status
Accepted (2026-07-23)

---

## Context

We generate **personalised co-branded videos** for mutual fund distributors: an
admin's source video is watermarked with the advisor's logo and a personalised
branding outro (name, phone, ARN, address) is appended — rendered in the
advisor's language, including Indic scripts (Bengali, Tamil, Telugu, Kannada,
Gujarati).

The rendering engine lives in Python — `build_video.py`
(`PersonalisedVideoService`):

- **Pillow (+RAQM)** draws the outro overlay (auto-wrapped/auto-shrunk text,
  alpha-masked circular logo) to a PNG, with complex-script shaping.
- **fontTools** pre-checks glyph coverage to catch tofu before rendering.
- **ffmpeg / ffprobe** do the whole composite in a single pass (watermark →
  letterbox-normalise to 1080×1920 → concat), avoiding a double re-encode of the
  main video.

This workload does not fit a request/response API process:

- **CPU-bound and slow** — tens of seconds of `libx264` encoding per video, which
  would block an API worker or starve a shared queue.
- **Heavy native dependencies** — `ffmpeg`, `libraqm`, and bundled fonts do not
  belong in the API image.
- **Bursty and independent** — render volume is unrelated to API traffic and
  should scale (and cost) on its own.

This ADR settles **which language** the renderer is written in, **where** it
runs, **how** a render is triggered and tracked, and **how** the co-branded
video is linked and served in place of the original.

---

## Decision

Render personalised videos in a **Python Cloud Run service**, **triggered
fire-and-forget by wealthy-cdn** and orchestrated by **hydra-go**. Generation is
asynchronous: the caller gets a new `object_id` immediately, tracks readiness via
a **status cache** it polls, and the co-branded object is linked to the original
in **tag master**, per agent. Serving substitutes the co-branded object for the
original when a **ready** one exists; otherwise it serves the original.

### Generation

```
Frontend        hydra-go            wealthy-cdn                Cloud Run (Python)
   │               │                    │                           │
   │─1 cobrand────▶│                    │                           │
   │ (src_obj_id,  │                    │                           │
   │  branding,    │─2 create-cobrand──▶│                           │
   │  agent_id)    │                    │─3 CreateObject            │
   │               │                    │   → new_obj_id + PUT url   │
   │               │                    │─4 status[new_obj_id]=PENDING
   │               │                    │─5 fire-and-forget ───────▶│  (trigger, no wait)
   │               │◀─6 new_obj_id ─────│   {put_url, src url,       │
   │               │                    │    branding, obj_id}       │
   │               │─7 tag master: link new_obj_id (parent=src_obj_id, agent=agent_id)
   │◀─8 new_obj_id │                    │                           │─9 build() render
   │               │                    │                           │─10 PUT mp4 → put_url
   │               │                    │                           │─11 write status → cache
   │               │                    │                           │    (READY / FAILED)
   │─12 poll status(new_obj_id)────────▶│ (hydra-go reads cache)     │
   │◀── PENDING … then READY ──────────│                           │
```

- **hydra-go orchestrates**; the render engine stays Python. Go drives the
  workflow, Python does the pixels.
- **wealthy-cdn creates the destination object and triggers the render.** It
  mints `new_obj_id` + a presigned **PUT** URL, sets status `PENDING`, and
  fire-and-forgets Cloud Run — it does **not** wait for the render.
- **Cloud Run is a thin wrapper** around `PersonalisedVideoService.build(...)`:
  pull the source, render, **PUT** the mp4 to the presigned URL, then **write its
  terminal status (`READY`/`FAILED`) straight to the shared status cache**.
- **Readiness is a polled status**, not a blocking call. The frontend polls
  hydra-go for `new_obj_id` until `READY`.
- **The link lives in tag master** — `new_obj_id` with `parent = src_obj_id`,
  scoped to `agent_id`. hydra-go writes it immediately after wealthy-cdn returns.
- `ffmpeg`, `libraqm`, and the fonts are **baked into the Cloud Run image**.

### Serving (substitution)

```
consumer requests the video for (agent, src_obj_id)
   └─ tag master: is there a cobranded child of src_obj_id for this agent?
        ├─ yes AND status READY → serve cobranded object  (GET /public/wcdn/{id}/{name})
        └─ else                 → serve the original object
```

The original is always the safe fallback: no link, or a link still `PENDING`/
`FAILED`, serves the original video.

---

## Status & Readiness

- **Status cache** keyed by `object_id`: `PENDING → READY | FAILED`. It is the
  single source of truth for "is the co-branded video usable yet," and is shared
  infrastructure (e.g. Redis) reachable by the writers and reader below.
- **Writers:** wealthy-cdn sets `PENDING` when it creates the object; **Cloud Run
  writes the terminal `READY`/`FAILED` directly** when the render finishes or
  fails. The fire-and-forget trigger needs **no completion callback** — the cache
  is the completion signal.
- **Reader:** hydra-go exposes the poll API the frontend calls, reading the cache
  by `object_id`.
- **Terminal `FAILED`** is surfaced to the poller so the UI can retry; the tag
  master link stays non-serving until `READY`.
- Because Cloud Run writes it directly, the render service **needs network access
  to the shared cache** (e.g. a Serverless VPC connector to Redis).

---

## Service Shape (Cloud Run)

| Concern | Choice |
|---|---|
| Runtime | Cloud Run (2nd gen), Python 3.x |
| Interface | `POST /render` wrapping `PersonalisedVideoService.build` |
| Trigger | Fire-and-forget from wealthy-cdn (no synchronous wait) |
| Output | `PUT` the mp4 to the presigned URL for the pre-created object |
| Completion | Write terminal status (`READY`/`FAILED`) directly to the shared status cache |
| Concurrency | `--concurrency=1` — each render saturates a CPU |
| CPU / memory | ~2 vCPU / 2–4 GiB (sized to `libx264` + Pillow canvas) |
| Request timeout | up to `3600s` (Cloud Run max 60 min) |
| Scaling | `--min-instances=0` (scale to zero), `--max-instances=N` (cost ceiling) |

### Container

```dockerfile
FROM python:3.11-slim
# ffmpeg for the encode; libraqm so Pillow shapes Indic scripts correctly
RUN apt-get update && apt-get install -y --no-install-recommends \
      ffmpeg libraqm0 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt   # Pillow>=10.1, fontTools, framework
COPY assets/fonts ./assets/fonts                      # bundled TTFs (VIDEO_FONT_DIR)
COPY build_video.py app.py ./
ENV VIDEO_FONT_DIR=/app/assets/fonts
CMD ["functions-framework", "--target=render", "--port=8080"]
```

**`libraqm` is mandatory**, not optional: `build_video.py` requests the RAQM
layout engine, and without the native library Pillow silently falls back to
basic layout and misshapes every Indic video. It must be present in the image
and verified at container build.

---

## Components

| Component | Role | New work |
|---|---|---|
| **hydra-go** | Orchestrator: co-brand endpoint, writes tag master link, serves the status poll API (reads cache) | co-brand handler, poll endpoint |
| **wealthy-cdn** | Creates destination object + presigned PUT URL, sets `PENDING`, fire-and-forget triggers Cloud Run | `create-cobrand` endpoint, presigned **PUT** (only GET today), Cloud Run trigger |
| **Cloud Run (Python)** | Renders via `PersonalisedVideoService`, PUTs the mp4, writes terminal status to the cache | the service + `POST /render` wrapper + Dockerfile |
| **tag master** | Stores `cobranded_object → parent(original), agent` link | link record + lookup for serving |
| **Status cache** | Shared `object_id → PENDING/READY/FAILED`; wealthy-cdn sets `PENDING`, Cloud Run sets terminal, hydra-go reads | keys + TTL |

---

## Alternatives Considered

### 1. Write the production renderer in Go (inside `hydra-go`)

Since hydra-go orchestrates, one option was to also reimplement the renderer in
Go and avoid a second runtime. **Rejected** because:

- It creates a **second renderer** to keep in sync with the Python one — every
  layout tweak, language, or font change would have to be made twice, forever.
- Faithful output requires **complex-script shaping** (the Indic languages),
  which in Go means adopting a HarfBuzz-equivalent stack (`go-text`) and
  re-deriving Pillow's geometry and baseline math by hand — accuracy we already
  have for free in Python.
- There is **no performance requirement** that Go satisfies and Python does not:
  wall-clock is dominated by `ffmpeg`, which is identical from either language.
- The team already owns and ships the Python engine.

hydra-go still orchestrates the workflow; only the pixel rendering stays Python.

### 2. Render inside the API process (hydra-go / a worker)

**Rejected** — long CPU-bound encodes starve request handling, memory spikes on
the API image, and render scaling gets coupled to API traffic. The native deps
(`ffmpeg`, `libraqm`, fonts) also bloat the API image.

### 3. AWS Lambda (container image)

**Rejected** — the 15-minute hard timeout and constrained ephemeral storage are
a poor fit for multi-minute renders of large source videos. Cloud Run's 60-minute
timeout and larger CPU/memory envelope fit the workload.

### 4. Managed transcoding (GCP Transcoder API / AWS MediaConvert)

**Rejected** — these transcode and do simple overlays, but cannot render our
per-advisor Pillow layout (auto-fit multilingual text, alpha-masked circular
logo). The overlay is the whole point.

---

## Consequences

### Good

- **Isolation** — renders can't degrade the API; the API image stays slim.
- **Independent, scale-to-zero scaling** — cost tracks render volume, not traffic.
- **One renderer** — the proven Pillow/RAQM engine is the single source of truth.
- **Native deps contained** — `ffmpeg`/`libraqm`/fonts live only in this image.
- **No rewrite** — `PersonalisedVideoService` runs as-is behind a thin handler.
- **Safe serving** — the original video is always the fallback; a missing or
  not-ready co-branded object never breaks playback.
- **Non-blocking UX** — fire-and-forget + polling means no request waits on a
  render.

### Bad

- **Another deployable** — a service, image, and pipeline to own and monitor.
- **Distributed status** — a shared status cache that Cloud Run must reach and
  write; one more cross-service dependency to keep truthful.
- **wealthy-cdn gains a responsibility** — it now triggers renders, not just
  stores/serves bytes.
- **Cold starts** — scale-to-zero adds startup latency (acceptable for async).

### Risks & Mitigations

| Risk | Mitigation |
|---|---|
| Missing `libraqm` → silent Indic misrender | Install in image; assert RAQM is active at build/startup; keep `check_coverage` gate |
| Render exceeds request timeout | Async by design; cap input size/length; Cloud Run timeout up to 3600s |
| Cost runaway under a burst | `--max-instances` ceiling; `--concurrency=1` keeps sizing predictable |
| Cross-cloud egress (S3 objects ↔ Cloud Run) | Co-locate region / prefer same-cloud storage; measure egress |
| Serving a not-ready object | Serve co-branded only on `READY`; original is the fallback |
| Cloud Run crashes before writing status → stuck `PENDING` | Status TTL flips to `FAILED`; poller re-requests; idempotent object key |
| Cloud Run can't reach the cache to write status | Serverless VPC connector to Redis; alarm on write failures; retry within the job |
| Fire-and-forget trigger dropped | wealthy-cdn logs/retries the trigger; a `PENDING` with no progress past TTL re-triggers |
| Font/`ffmpeg` drift between envs | Pin apt + `pip` versions; fonts bundled and version-controlled |

---

## Rollout

1. **Containerise** the engine (Dockerfile above) and deploy to Cloud Run; verify
   RAQM shaping and an end-to-end render (source → PUT → status) by manual invoke.
2. **wealthy-cdn** — add `create-cobrand` (CreateObject + presigned PUT +
   fire-and-forget trigger + `PENDING` status).
3. **hydra-go** — add the co-brand endpoint, the tag master link write, and the
   status poll API (reads the shared cache; no completion endpoint needed).
4. **Serving** — substitute co-branded (READY) for original in the agent's video
   resolution; original as fallback.

---

## References

- Engine: `build_video.py` — `PersonalisedVideoService`, `VideoSources`,
  `UserBranding`, `EncodeSettings`
- Bundled fonts: `assets/fonts/` (`VIDEO_FONT_DIR`)
- Object store + CDN: `wealthy-cdn` — `CreateObject`, presigned URLs, serve
  `GET /public/wcdn/{object_id}/{name}`; `ObjectStorage` maps `object_id → S3 key`
- tag master: `TAGMASTER_BASE_URL` (proxied today via hydra
  `partneroffice` `/tagmaster/<path>`) — stores the co-branded↔original link
- Cloud Run request timeout (max 60 min) and concurrency model
