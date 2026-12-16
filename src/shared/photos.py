"""Doctor profile photos: short-lived links to the private photos bucket.

The bucket blocks public access, so every page that shows a photo gets a
presigned GET URL. Signing is local (no network call), so it is cheap and
works from Lambdas inside the VPC.
"""

import logging
import os
from typing import Any

import boto3

logger = logging.getLogger(__name__)
PHOTO_URL_SECONDS = 3600
_s3 = None


def _bucket() -> str:
    return (os.environ.get("PROFILE_PHOTO_BUCKET") or os.environ.get("PROFILE_PHOTOS_BUCKET") or "").strip()


def photo_url(key: Any) -> str | None:
    """Return a 1-hour URL for a stored photo key, or None when there is no photo."""
    global _s3
    bucket = _bucket()
    if not key or not bucket:
        return None
    if _s3 is None:
        _s3 = boto3.client("s3", region_name=os.environ.get("AWS_REGION", "ap-south-1"))
    try:
        return _s3.generate_presigned_url(
            "get_object",
            Params={"Bucket": bucket, "Key": str(key)},
            ExpiresIn=PHOTO_URL_SECONDS,
        )
    except Exception:
        # A missing photo must never break a page; the UI falls back to initials.
        logger.exception("Could not sign a doctor photo URL.")
        return None
