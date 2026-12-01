"""Waitlist sweeper: expires unaccepted offers every minute.

The held seat stays held; a WaitlistOfferExpired event lets the promoter offer
it to the next waiter or release it.
"""

import time
from typing import Any

from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from shared.metrics import emit_metric
from shared.notifications import publish_domain_event
from shared.waitlist import query_all_items, waitlist_offer_table
from shared.observability import instrument


def expire_waitlist_offers() -> int:
    now = int(time.time())
    expired = query_all_items(
        waitlist_offer_table(),
        IndexName="gsi_live",
        KeyConditionExpression=Key("live_shard").eq("ACTIVE") & Key("expires_at").lte(now),
    )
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
                continue
            raise
        # The seat stays held; the promoter offers it to the next waiter or releases it.
        publish_domain_event("WaitlistOfferExpired", {
            "slot_id": str(offer["slot_ref"]), "seat_held": True,
        }, source="medislot.waitlist")
        processed += 1
    return processed


@instrument
def lambda_handler(event: dict[str, Any] | None, context: Any = None) -> dict[str, int]:
    processed = expire_waitlist_offers()
    if processed:
        emit_metric("OffersExpired", processed)
    return {"expired_offers_processed": processed}
