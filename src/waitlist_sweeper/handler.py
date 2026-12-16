"""Waitlist sweeper: expires unaccepted offers every minute.

The held seat stays held; a WaitlistOfferExpired event lets the promoter offer
it to the next waiter or release it.
"""

import logging
import time
from typing import Any

from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from shared.observability import record as emit_metric
from shared.waitlist import publish_waitlist_email, query_all_items, waitlist_offer_table
from shared.observability import instrument

logger = logging.getLogger(__name__)


def expire_waitlist_offers() -> int:
    now = int(time.time())
    expired = query_all_items(
        waitlist_offer_table(),
        IndexName="gsi_live",
        KeyConditionExpression=Key("live_shard").eq("ACTIVE") & Key("expires_at").lte(now),
    )
    logger.info("Expired waitlist offers loaded.", extra={"offer_count": len(expired)})
    processed = 0
    for offer in expired:
        try:
            waitlist_offer_table().update_item(
                Key={"slot_ref": offer["slot_ref"], "patient_id": offer["patient_id"]},
                UpdateExpression="SET #status = :expired REMOVE live_shard",
                ConditionExpression="#status = :open AND expires_at <= :now",
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues={":expired": "EXPIRED", ":open": "OPEN", ":now": now},
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                logger.info("Waitlist offer expiry skipped because offer state changed.")
                continue
            raise
        # The seat stays held; the promoter offers it to the next waiter or releases it.
        publish_waitlist_email(
            "WaitlistOfferExpired", f"{offer['offer_id']}#expired",
            str(offer["patient_id"]), str(offer["slot_ref"]),
            str(offer["consultation_type_id"]), str(offer["slot_start"]),
            "Your waitlist offer expired before it was accepted.",
            extra_detail={
                "seat_held": True,
                "doctor_id": str(offer.get("doctor_id") or ""),
                "slot_sk": str(offer.get("slot_sk") or ""),
            },
        )
        processed += 1
    logger.info("Waitlist offer expiry pass completed.", extra={"expired_count": processed})
    return processed


@instrument
def lambda_handler(event: dict[str, Any] | None, context: Any = None) -> dict[str, int]:
    logger.info("Waitlist sweeper run started.")
    processed = expire_waitlist_offers()
    if processed:
        emit_metric("OffersExpired", processed)
    logger.info("Waitlist sweeper run completed.", extra={"expired_count": processed})
    return {"expired_offers_processed": processed}
