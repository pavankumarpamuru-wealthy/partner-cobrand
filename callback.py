"""
Terminal-status callback.

The render is fire-and-forget triggered by hydra-go. On completion this service
POSTs the terminal status back to the callback URL supplied in the job (tag
master's cobrand status endpoint), keyed by the co-branded object id. The call
is best-effort: a failed callback is logged, never raised -- the render itself
has already succeeded or failed by then.
"""

import logging

import requests

logger = logging.getLogger("videobranding")

CALLBACK_TIMEOUT_SECONDS = 30

STATUS_SUCCESS = "SUCCESS"
STATUS_FAILED = "FAILED"


def report_status(callback_url, object_id, status):
    if not callback_url:
        logger.warning(
            "no status_callback_url for %s; status %s not reported",
            object_id, status,
        )
        return
    try:
        response = requests.post(
            callback_url,
            json={"cobranded_object_id": object_id, "status": status},
            timeout=CALLBACK_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
    except requests.RequestException as error:
        # Best-effort: the render has already completed. Log concisely (not a
        # full traceback) -- the callback endpoint being unreachable is expected
        # in some setups and must not read as a render failure.
        logger.warning(
            "status callback failed for %s (%s): %s", object_id, status, error
        )
