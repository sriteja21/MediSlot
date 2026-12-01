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

from read_api.service import get_slot_by_id, get_slots_table, release_slot_seat, slot_table_key
from shared.config import get_ssm_parameter
from shared.database import execute_query
from shared.metrics import emit_metric
from shared.notifications import publish_domain_event
from shared.waitlist import patient_holds_slot, query_all_items, waitlist_offer_table, waitlist_table
from shared.observability import instrument, record as record_metric

logger = logging.getLogger(__name__)


def waitlist_hold_seconds() -> int:
    parameter_name = os.environ.get("WAITLIST_HOLD_DURATION_PARAMETER_NAME", "").strip()
    if not parameter_name:
        raise RuntimeError("WAITLIST_HOLD_DURATION_PARAMETER_NAME is not configured.")
    value = int(get_ssm_parameter(parameter_name, decrypt=False))
    if value <= 0:
        raise RuntimeError("Waitlist hold duration must be greater than zero.")
    return value


def hold_slot_seat(slot: dict[str, Any]) -> bool:
    table = get_slots_table()
    try:
        table.update_item(
            Key=slot_table_key(slot),
            UpdateExpression="SET held_count = if_not_exists(held_count, :zero) + :one",
            ConditionExpression=(
                "is_active = :active AND #capacity > (booked_count + if_not_exists(held_count, :zero))"
            ),
            ExpressionAttributeNames={"#capacity": "capacity"},
            ExpressionAttributeValues={":one": 1, ":zero": 0, ":active": True},
        )
        return True
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return False
        raise


def _live_offer_count(slot_id: str) -> int:
    offers = query_all_items(
        waitlist_offer_table(),
        KeyConditionExpression=Key("slot_ref").eq(slot_id),
        ConsistentRead=True,
    )
    return sum(1 for offer in offers if offer.get("status") == "OPEN" and offer.get("live_shard"))


def _patient_contact(patient_id: str) -> dict[str, Any] | None:
    rows = execute_query(
        """SELECT u.user_id, u.email FROM patients p JOIN users u ON u.user_id = p.user_id
           WHERE p.patient_id = %s AND u.is_active = TRUE LIMIT 1""",
        (patient_id,),
    )
    return rows[0] if rows else None


def promote_waitlist(slot: dict[str, Any], *, seat_already_held: bool = False) -> dict[str, Any] | None:
    """Offer one held seat to the earliest waiter.

    Idempotent: a held seat already covered by a live offer is never offered
    twice, so a duplicate SlotSeatFreed event does nothing.
    """
    slot_id = str(slot["slot_id"])
    if seat_already_held:
        if int(slot.get("held_count") or 0) <= _live_offer_count(slot_id):
            return None
    elif not hold_slot_seat(slot):
        return None
    else:
        record_metric("SeatsHeld")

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
        contact = _patient_contact(patient_id)
        # Skip anyone who expired, closed their account, or already holds this slot.
        if int(entry.get("expires_at") or 0) <= now or not contact or patient_holds_slot(patient_id, slot):
            waitlist_table().delete_item(Key=entry_key)
            continue
        expires_at = now + waitlist_hold_seconds()
        offer = {
            "slot_ref": slot_id,
            "patient_id": patient_id,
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

        waitlist_table().delete_item(Key=entry_key)
        expires_iso = datetime.fromtimestamp(expires_at, timezone.utc).isoformat()
        try:
            publish_domain_event("WaitlistOfferIssued", {
                "event_key": offer["offer_id"],
                "appointment_id": offer["offer_id"],
                "consultation_type_id": offer["consultation_type_id"],
                "appointment_datetime": offer["slot_start"],
                "message": f"A seat opened up. Accept it in MediSlot before {expires_iso}.",
                "recipients": [{"user_id": str(contact["user_id"]), "email": str(contact["email"]), "role": "patient"}],
            }, source="medislot.waitlist")
        except Exception:
            logger.exception("Offer %s was created but its email event failed.", offer["offer_id"])
        return offer

    release_slot_seat(slot, held=True)
    return None


@instrument
def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, list[dict[str, str]]]:
    failures: list[dict[str, str]] = []
    for record in event.get("Records", []):
        try:
            envelope = json.loads(record.get("body") or "{}")
            detail = envelope.get("detail") or {}
            slot = get_slot_by_id(str(detail["slot_id"]))
            if slot:
                offer = promote_waitlist(slot, seat_already_held=bool(detail.get("seat_held")))
                if offer:
                    emit_metric("WaitlistPromotions")
                    logger.info("Created waitlist offer %s.", offer["offer_id"])
        except Exception:
            logger.exception("Waitlist promotion failed.")
            failures.append({"itemIdentifier": record.get("messageId", "")})
    return {"batchItemFailures": failures}
