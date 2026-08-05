"""
Cloud Run render handler for personalised co-branded videos.

Fire-and-forget entrypoint (Functions Framework). hydra-go POSTs a render job;
this service:

    1. renders the video with build_video.PersonalisedVideoService -- the
       source is streamed into ffmpeg from its presigned URL and the logo is
       fetched into memory; nothing is ever written to disk,
    2. PUTs the in-memory mp4 to the presigned URL, tagged with output_name,
    3. POSTs the terminal status (SUCCESS / FAILED) to status_callback_url
       (tag master), keyed by the object id.

The trigger is fire-and-forget: the caller does not await the response, so the
render runs to completion inside the request and the callback is the only
completion signal.

Expected JSON body:

    {
      "object_id": "obj_abc123",
      "put_url": "https://.../presigned-put",
      "output_name": "main.mp4",               // same name as the source
      "status_callback_url": "https://tagmaster/tag/cobrand/status/callback/",
      "inputs": {                              // presigned URLs (streamed)
        "main_video_url": "https://.../main.mp4?X-Amz-...",
        "logo_url":       "https://.../logo.png?X-Amz-..."
        // branding master is bundled in the image, not an input
      },
      "branding": {
        "name": "Pavan Kumar", "phone": "+91 98765 43210",
        "arn": "123456", "address": "No 12, ...", "language": "en"
      },
      "encode": {"crf": 20, "preset": "medium"}  // optional
    }
"""

import logging
import os

import functions_framework
import requests

from build_video import (
    BRANDING_MASTER_PATH,
    EncodeSettings,
    PersonalisedVideoService,
    UserBranding,
    VideoSources,
)
from callback import STATUS_FAILED, STATUS_SUCCESS, report_status

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("videobranding")

UPLOAD_TIMEOUT_SECONDS = int(os.environ.get("UPLOAD_TIMEOUT_SECONDS", 300))

REQUIRED_JOB_FIELDS = (
    "object_id",
    "put_url",
    "output_name",
    "inputs",
    "branding",
)
# The logo is optional: an advisor without a published logo still gets the
# personalised branding outro, just no corner watermark or branding circle.
REQUIRED_INPUT_URLS = ("main_video_url",)

video_service = PersonalisedVideoService()


@functions_framework.http
def render(request):
    """HTTP entrypoint. Always resolves the job to a terminal status, reported
    to the job's status_callback_url."""
    try:
        job = parse_job(request)
    except ValueError as error:
        logger.warning("rejecting job: %s", error)
        return {"error": str(error)}, 400

    object_id = job["object_id"]
    callback_url = job.get("status_callback_url")
    try:
        process_job(job)
    except Exception as error:  # any failure is terminal for this object
        logger.exception("render failed for %s", object_id)
        report_status(callback_url, object_id, STATUS_FAILED)
        return {
            "object_id": object_id,
            "status": STATUS_FAILED,
            "error": str(error),
        }, 500

    report_status(callback_url, object_id, STATUS_SUCCESS)
    logger.info("render succeeded for %s", object_id)
    return {"object_id": object_id, "status": STATUS_SUCCESS}, 200


def parse_job(request):
    payload = request.get_json(silent=True)
    if not payload:
        raise ValueError("missing or invalid JSON body")
    # Log what actually arrived: a rejection below is almost always a caller
    # sending the wrong shape, and the keys pinpoint it immediately.
    logger.info(
        "received job: top-level keys=%s inputs keys=%s",
        sorted(payload), sorted(payload.get("inputs") or {}),
    )
    for field in REQUIRED_JOB_FIELDS:
        if not payload.get(field):
            raise ValueError(f"missing required field: {field}")
    for url_field in REQUIRED_INPUT_URLS:
        if not payload["inputs"].get(url_field):
            raise ValueError(f"missing input url: {url_field}")
    return payload


def process_job(job):
    """Each stage is logged so a failure in the logs names the stage that
    raised -- the render is a long opaque ffmpeg pass otherwise."""
    object_id = job["object_id"]

    logger.info("[%s] 1/4 building branding + encode settings", object_id)
    branding = build_user_branding(job["branding"])
    encode = build_encode_settings(job.get("encode"))
    logger.info(
        "[%s] branding: name=%r language=%s | encode: crf=%s preset=%s",
        object_id, branding.name, branding.language, encode.crf, encode.preset,
    )

    logger.info("[%s] 2/4 resolving sources", object_id)
    sources = build_sources(job["inputs"])
    logger.info(
        "[%s] main=%s logo=%s master=%s",
        object_id, sources.main_video, sources.logo, sources.branding_master,
    )

    logger.info("[%s] 3/4 rendering (ffmpeg single pass)", object_id)
    video_bytes, duration = video_service.render(sources, branding, encode)
    logger.info(
        "[%s] render done: %.1f MB, %.2fs of video",
        object_id, len(video_bytes) / 1_048_576, duration,
    )

    logger.info("[%s] 4/4 uploading to put_url", object_id)
    upload_output(video_bytes, job["put_url"], job["output_name"])
    logger.info("[%s] upload complete", object_id)


def build_user_branding(branding):
    return UserBranding(
        name=branding["name"],
        phone=branding.get("phone"),
        arn=branding.get("arn"),
        address=branding.get("address"),
        language=branding.get("language", "en"),
    )


def build_encode_settings(encode):
    if not encode:
        return EncodeSettings()
    return EncodeSettings(
        crf=int(encode.get("crf", EncodeSettings().crf)),
        preset=encode.get("preset", EncodeSettings().preset),
    )


def build_sources(inputs):
    """Pass the presigned URLs through. The source video is streamed by ffmpeg
    and the logo is fetched into memory by the overlay -- nothing is downloaded
    to disk. The branding master is the bundled asset, not an input.
    """
    return VideoSources(
        main_video=absolute_url(inputs["main_video_url"]),
        branding_master=BRANDING_MASTER_PATH,
        logo=absolute_url(inputs.get("logo_url")) or None,
    )


def absolute_url(value):
    """Normalise a scheme-less host+path ('dcdn.wlthy.in/...') to https.

    The caller sends CDN urls without a scheme, by contract -- so this is the
    normal path, not a fallback. ffmpeg reads a scheme-less string as a local
    *file* path, so without this the render dies on "No such file or
    directory" and the http reconnect options are never applied either.
    """
    if not value or value.startswith(("http://", "https://", "/", ".")):
        return value
    host = value.split("/", 1)[0]
    if "." not in host:  # not a hostname -- a relative local path, leave it
        return value
    logger.info("input url has no scheme, resolving as https: %s", value)
    return f"https://{value}"


def upload_output(video_bytes, put_url, output_name):
    """PUT the in-memory video to the presigned URL. Content-Disposition
    carries the source video's name so the stored object serves under it."""
    response = requests.put(
        put_url,
        data=video_bytes,
        headers={
            "Content-Type": "video/mp4",
            "Content-Disposition": f'attachment; filename="{output_name}"',
        },
        timeout=UPLOAD_TIMEOUT_SECONDS,
    )
    if not response.ok:
        # The presigned PUT's body carries the real reason (expired signature,
        # header mismatch); raise_for_status alone would discard it.
        logger.error(
            "upload rejected: HTTP %s -- %s",
            response.status_code, response.text[:500],
        )
    response.raise_for_status()
