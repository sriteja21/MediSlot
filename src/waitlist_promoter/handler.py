"""Waitlist promoter: offers one held seat at a time to the earliest waiter.

Fed by a single-group FIFO queue (SlotSeatFreed, WaitlistOfferExpired), so
offers for a freed seat are never created concurrently.
"""

import json
import logging
import os
import time
import uuid
from datetime import datetime, timezone
from typing import Any

from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from shared.slots import get_slot_by_id, get_slot_by_key, release_slot_seat
from shared.config import get_ssm_parameter
from shared.observability import instrument, record as emit_metric
from shared.waitlist import (
    clear_slot_waitlist,
    patient_contact,
    patient_holds_slot,
    publish_waitlist_email,
    query_all_items,
    slot_allows_waitlist_offer,
    waitlist_offer_table,
    waitlist_table,
)

logger = logging.getLogger(__name__)


def waitlist_hold_seconds() -> int:
    parameter_name = os.environ.get("WAITLIST_HOLD_DURATION_PARAMETER_NAME", "").strip()
    if not parameter_name:
        raise RuntimeError("WAITLIST_HOLD_DURATION_PARAMETER_NAME is not configured.")
    value = int(get_ssm_parameter(parameter_name, decrypt=False))
    if value <= 0:
        raise RuntimeError("Waitlist hold duration must be greater than zero.")
    return value


def _live_offer_count(slot_id: str) -> int:
    offers = query_all_items(
        waitlist_offer_table(),
        KeyConditionExpression=Key("slot_ref").eq(slot_id),
        ConsistentRead=True,
    )
    return sum(1 for offer in offers if offer.get("status") == "OPEN" and offer.get("live_shard"))


def promote_waitlist(slot: dict[str, Any], *, seat_already_held: bool = False) -> dict[str, Any] | None:
    """Offer one held seat to the earliest waiter.

    Idempotent: a held seat already covered by a live offer is never offered
    twice, so a duplicate SlotSeatFreed event does nothing.
    """
    slot_id = str(slot["slot_id"])
    if not seat_already_held:
        raise ValueError("Waitlist promoter requires an already-held seat.")
    if slot.get("is_active") is False:
        clear_slot_waitlist(slot)
        if int(slot.get("held_count") or 0) > 0:
            release_slot_seat(slot, held=True)
        return None
    if not slot_allows_waitlist_offer(slot):
        if int(slot.get("held_count") or 0) > 0:
            release_slot_seat(slot, held=True)
        return None
    if int(slot.get("held_count") or 0) <= _live_offer_count(slot_id):
        return None

    queue = query_all_items(
        waitlist_table(),
        IndexName="lsi_queue",
        KeyConditionExpression=Key("slot_ref").eq(slot_id),
        ScanIndexForward=True,
    )
    for entry in queue:
        patient_id = str(entry["patient_id"])
        entry_key = {"slot_ref": slot_id, "patient_id": patient_id}
        now = int(time.time())
        contact = patient_contact(patient_id)
        # Skip anyone who expired, closed their account, or already holds this slot.
        if int(entry.get("expires_at") or 0) <= now or not contact or patient_holds_slot(patient_id, slot):
            waitlist_table().delete_item(Key=entry_key)
            continue
        if slot.get("doctor_id") and slot.get("slot_sk"):
            latest_slot = get_slot_by_key(str(slot["doctor_id"]), str(slot["slot_sk"]))
            if not latest_slot or latest_slot.get("is_active") is False:
                clear_slot_waitlist(slot)
                if latest_slot and int(latest_slot.get("held_count") or 0) > 0:
                    release_slot_seat(latest_slot, held=True)
                return None
        expires_at = now + waitlist_hold_seconds()
        offer = {
            "slot_ref": slot_id,
            "patient_id": patient_id,
            "doctor_id": str(slot["doctor_id"]),
            "slot_sk": str(slot["slot_sk"]),
            "offer_id": str(uuid.uuid4()),
            "slot_start": str(slot["start_time"]),
            "consultation_type_id": str(slot["consultation_type_id"]),
            "expires_at": expires_at,
            "live_shard": "ACTIVE",
            "status": "OPEN",
            "created_at": now,
        }
        try:
            # An earlier, finished offer for the same patient may be replaced;
            # a live one may not.
            waitlist_offer_table().put_item(
                Item=offer,
                ConditionExpression="attribute_not_exists(slot_ref) OR #status <> :open",
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues={":open": "OPEN"},
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
            waitlist_table().delete_item(Key=entry_key)
            continue

        if slot.get("doctor_id") and slot.get("slot_sk"):
            latest_slot = get_slot_by_key(str(slot["doctor_id"]), str(slot["slot_sk"]))
            if not latest_slot or latest_slot.get("is_active") is False:
                waitlist_offer_table().delete_item(
                    Key={"slot_ref": slot_id, "patient_id": patient_id}
                )
                clear_slot_waitlist(slot)
                if latest_slot and int(latest_slot.get("held_count") or 0) > 0:
                    release_slot_seat(latest_slot, held=True)
                return None

        waitlist_table().delete_item(Key=entry_key)
        expires_iso = datetime.fromtimestamp(expires_at, timezone.utc).isoformat()
        try:
            publish_waitlist_email(
                "WaitlistOfferIssued", offer["offer_id"], patient_id, slot_id,
                offer["consultation_type_id"], offer["slot_start"],
                f"A seat opened up. Accept it in MediSlot before {expires_iso}.",
            )
        except Exception:
            logger.exception("Offer %s was created but its email event failed.", offer["offer_id"])
        return offer

    release_slot_seat(slot, held=True)
    return None


@instrument
def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, list[dict[str, str]]]:
    failures: list[dict[str, str]] = []
    records = event.get("Records", [])
    logger.info("Waitlist promotion batch received.", extra={"record_count": len(records)})
    for record in records:
        try:
            envelope = json.loads(record.get("body") or "{}")
            detail = envelope.get("detail") or {}
            doctor_id = detail.get("doctor_id")
            slot_sk = detail.get("slot_sk")
            if doctor_id and slot_sk:
                slot = get_slot_by_key(str(doctor_id), str(slot_sk))
            else:
                # Compatibility for events queued before primary keys were included.
                slot = get_slot_by_id(str(detail["slot_id"]))
            if slot:
                offer = promote_waitlist(slot, seat_already_held=bool(detail.get("seat_held")))
                if offer:
                    emit_metric("WaitlistPromotions")
                    logger.info("Waitlist offer created.")
                else:
                    logger.info("No eligible waitlist entry remained for the held seat.")
            else:
                logger.warning("Waitlist promotion skipped because the slot was not found.")
        except Exception:
            logger.exception("Waitlist promotion failed.")
            emit_metric("WaitlistPromotionFailures")
            failures.append({"itemIdentifier": record.get("messageId", "")})
    logger.info(
        "Waitlist promotion batch completed.",
        extra={"record_count": len(records), "failed_count": len(failures)},
    )
    return {"batchItemFailures": failures}
