# wealthy-video-branding

Personalised **co-branded video** renderer, deployed as a **Cloud Run service**.

An admin's source video is watermarked with an advisor's logo and a personalised
branding outro (name, phone, ARN, address) is appended — rendered in the
advisor's language, including Indic scripts (Bengali, Tamil, Telugu, Kannada,
Gujarati) — in a **single ffmpeg pass**.

This repo is the render engine plus a thin HTTP wrapper. It does **not** decide
what to render or where the result is served — that orchestration lives in
hydra-go / wealthy-cdn (see [`docs/ADR-001`](docs/ADR-001-personalised-video-cloudrun-service.md)).

## How it fits

```
frontend ─▶ hydra-go ──(fire-and-forget)──▶ THIS SERVICE (Cloud Run)
               │  wealthy-cdn: object + presigned PUT      │ render
               │  tag master link PENDING (per agent)      │ PUT mp4 → presigned url
               │                                           │ POST SUCCESS/FAILED → status_callback_url
   tag master flips the link status; its object APIs substitute the cobranded video
   frontend polls hydra-go (→ tag master) for status
```

## Layout

```
app.py            HTTP handler (Functions Framework): parse job → render → PUT → callback
build_video.py    the engine — PersonalisedVideoService (Pillow overlay + ffmpeg)
callback.py       POST terminal status (SUCCESS / FAILED) to status_callback_url
assets/videos/branding_master.mp4  bundled outro template (the LAYOUT is measured against it)
assets/fonts/     bundled TTFs (Poppins + Noto Indic); read via VIDEO_FONT_DIR
Dockerfile        python:3.11-slim + ffmpeg + libraqm; asserts RAQM at build
docs/             the architecture decision record
```

## Inputs

The **source video** and **logo** are per-request **presigned URLs** (a local
path also works, for the CLI). The caller sends these **without a scheme**
(`dcdn.wlthy.in/public/wcdn/<id>/video.mp4`), so `absolute_url` in `app.py`
resolves a bare host+path to `https://` before anything touches it — ffmpeg
would otherwise read the string as a local *file* path and fail with
`No such file or directory`, and would skip the reconnect options too.
Absolute URLs and local paths pass through untouched.

**Nothing is downloaded to disk:**

- the **source video is streamed into ffmpeg** straight from its presigned URL
  (with reconnect-on-drop for long encodes), and
- the **logo is fetched into memory** for the Pillow overlay (and streamed by
  ffmpeg for the corner watermark).

The **branding master is bundled in the image** at `assets/videos/branding_master.mp4`
— it is the fixed outro template the `LAYOUT` geometry is measured against, so it
ships with the code rather than arriving per request. Override the path with
`BRANDING_MASTER_PATH`.

**Nothing is written to disk at all** — the rendered video is streamed from
ffmpeg into memory (fragmented MP4, which a non-seekable pipe requires) and PUT
straight to the destination presigned URL. The upload is tagged
`Content-Disposition: attachment; filename="<output_name>"` so the stored object
serves under the **source video's name**, supplied as `output_name`.

## Request

`POST /` (Functions Framework serves the `render` target):

```json
{
  "object_id": "obj_abc123",
  "put_url": "https://.../presigned-put",
  "output_name": "main.mp4",
  "status_callback_url": "https://tagmaster/tag/cobrand/status/callback/",
  "inputs": {
    "main_video_url": "https://.../main.mp4",
    "logo_url":       "https://.../logo.png"
  },
  "branding": {
    "name": "Pavan Kumar",
    "phone": "+91 98765 43210",
    "arn": "123456",
    "address": "No 12, 3rd Cross, Indiranagar, Bengaluru 560038",
    "language": "en"
  },
  "encode": { "crf": 20, "preset": "medium" }
}
```

The response (`200` SUCCESS / `500` FAILED) is advisory only — on completion the
service **POSTs the terminal status to `status_callback_url`** (tag master),
which is the source of truth, since the caller fires and forgets.

## Environment

| Var | Default | Purpose |
|---|---|---|
| `VIDEO_FONT_DIR` | `/app/assets/fonts` | bundled TTFs |
| `LOGO_FETCH_TIMEOUT_SECONDS` | `60` | in-memory logo fetch timeout |
| `UPLOAD_TIMEOUT_SECONDS` | `300` | presigned PUT timeout |
| `PORT` | `8080` | injected by Cloud Run |

## Run the service locally

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt          # needs ffmpeg + libraqm on the host
functions-framework --target=render --debug
# then POST a job (see Request) to http://localhost:8080
```

> **RAQM is mandatory.** Without it Pillow falls back to basic layout and every
> Indic video misrenders. The Docker build asserts `features.check('raqm')`; on a
> host install, verify with
> `python -c "from PIL import features; print(features.check('raqm'))"`.

## Deploy (Cloud Run)

```bash
gcloud run deploy wealthy-video-branding \
  --source . \
  --region <region> \
  --no-allow-unauthenticated \
  --concurrency 1 \
  --cpu 2 --memory 4Gi \
  --timeout 3600 \
  --min-instances 0 --max-instances <N>
# status is reported via the per-job status_callback_url (no Redis/VPC needed);
# the callback host must be reachable from Cloud Run's egress.
```

`--concurrency 1` because each render saturates a CPU. See the ADR for the full
rationale (Cloud Run **service** over Cloud Run functions: the native
`ffmpeg`/`libraqm`/font dependencies require a custom image).
