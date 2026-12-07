"""Waitlist pieces used by more than one Lambda.

- Table access and paging: patient, promoter, sweeper, appointment, reschedule.
- hand_over_freed_seat / has_waiters: appointment (cancel) and reschedule (release).
- patient_holds_slot: patient (join rule) and promoter (skip rule).
- publish_waitlist_email / patient_contact: patient (join, leave), promoter
  (offer), sweeper (expiry).

Everything owned by a single Lambda lives with that Lambda.
"""

import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any

import boto3
from boto3.dynamodb.conditions import Key

from shared.slots import (
    convert_booked_seat_to_hold,
    get_slot_by_key,
    get_slots_table,
    release_slot_seat,
    slot_table_key,
)
from shared.database import execute_query
from shared.notifications import publish_domain_event
from shared.observability import record

logger = logging.getLogger(__name__)
_dynamodb = None
WAITLIST_OFFER_MINIMUM_LEAD_TIME = timedelta(hours=2)


def _table(environment_name: str) -> Any:
    global _dynamodb
    table_name = os.environ.get(environment_name, "").strip()
    if not table_name:
        raise RuntimeError(f"{environment_name} is not configured.")
    if _dynamodb is None:
        _dynamodb = boto3.resource("dynamodb", region_name=os.environ.get("AWS_REGION", "ap-south-1"))
    return _dynamodb.Table(table_name)


def waitlist_table() -> Any:
    return _table("WAITLIST_TABLE")


def waitlist_offer_table() -> Any:
    return _table("WAITLIST_OFFER_TABLE")


def query_all_items(table: Any, **query_args: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    while True:
        page = table.query(**query_args)
        items.extend(page.get("Items", []))
        last_key = page.get("LastEvaluatedKey")
        if not last_key:
            return items
        query_args["ExclusiveStartKey"] = last_key


def clear_slot_waitlist(slot: dict[str, Any]) -> tuple[int, int]:
    """Delete every queued patient and offer associated with a slot."""
    slot_id = str(slot["slot_id"])
    entries = query_all_items(
        waitlist_table(),
        IndexName="lsi_queue",
        KeyConditionExpression=Key("slot_ref").eq(slot_id),
        ConsistentRead=True,
    )
    offers = query_all_items(
        waitlist_offer_table(),
        KeyConditionExpression=Key("slot_ref").eq(slot_id),
        ConsistentRead=True,
    )
    for entry in entries:
        waitlist_table().delete_item(
            Key={"slot_ref": slot_id, "patient_id": str(entry["patient_id"])}
        )
    for offer in offers:
        waitlist_offer_table().delete_item(
            Key={"slot_ref": slot_id, "patient_id": str(offer["patient_id"])}
        )
    return len(entries), len(offers)


def deactivate_slot_and_clear_waitlist(
    slot: dict[str, Any],
    *,
    reason: str = "DOCTOR_CLOSED",
    manual: bool = True,
) -> tuple[int, int]:
    """Stop booking a slot, clear held seats, and remove its waitlist data."""
    values: dict[str, Any] = {
        ":inactive": False,
        ":blocked": True,
        ":reason": reason,
        ":zero": 0,
    }
    update = (
        "SET is_active = :inactive, is_blocked = :blocked, "
        "inactive_reason = :reason, held_count = :zero"
    )
    if manual:
        update += ", doctor_inactive = :doctor_inactive"
        values[":doctor_inactive"] = True
    get_slots_table().update_item(
        Key=slot_table_key(slot),
        UpdateExpression=update,
        ConditionExpression="attribute_exists(doctor_id)",
        ExpressionAttributeValues=values,
    )
    return clear_slot_waitlist(slot)


def slot_allows_waitlist_offer(
    slot: dict[str, Any],
    *,
    now: datetime | None = None,
) -> bool:
    """Only allow waitlist offers when the slot starts more than two hours away."""
    starts_at = datetime.fromisoformat(str(slot["start_time"]).replace("Z", "+00:00"))
    if starts_at.tzinfo is None:
        starts_at = starts_at.replace(tzinfo=timezone.utc)
    current_time = now or datetime.now(timezone.utc)
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone.utc)
    return starts_at.astimezone(timezone.utc) - current_time.astimezone(timezone.utc) > (
        WAITLIST_OFFER_MINIMUM_LEAD_TIME
    )


def patient_holds_slot(patient_id: str, slot: dict[str, Any]) -> bool:
    """True when the patient already has a live booking for this exact slot."""
    start = datetime.fromisoformat(str(slot["start_time"]).replace("Z", "+00:00")).astimezone(timezone.utc)
    rows = execute_query(
        """SELECT 1 FROM appointments
           WHERE patient_id = %s AND consultation_type_id = %s AND appointment_datetime = %s
             AND appointment_status IN ('PENDING', 'CONFIRMED')
           LIMIT 1""",
        (patient_id, str(slot["consultation_type_id"]), start.strftime("%Y-%m-%d %H:%M:%S")),
    )
    return bool(rows)


def has_waiters(slot_id: str) -> bool:
    """Return whether anyone is queued for a slot (one-item lsi_queue read)."""
    page = waitlist_table().query(
        IndexName="lsi_queue",
        KeyConditionExpression=Key("slot_ref").eq(slot_id),
        Limit=1,
        ConsistentRead=True,
    )
    return bool(page.get("Items"))


def hand_over_freed_seat(slot: dict[str, Any]) -> None:
    """Give a freed booked seat to the waitlist, or back to the public.

    With waiters the seat becomes a hold first, so nobody can book it in the
    gap before the promoter issues the offer.
    """
    slot_id = str(slot["slot_id"])
    try:
        if slot.get("doctor_id") and slot.get("slot_sk"):
            latest_slot = get_slot_by_key(str(slot["doctor_id"]), str(slot["slot_sk"]))
            if latest_slot and latest_slot.get("is_active") is False:
                release_slot_seat(latest_slot)
                return
        if slot.get("is_active") is False:
            release_slot_seat(slot)
            return
        if not slot_allows_waitlist_offer(slot):
            release_slot_seat(slot)
            return
        if not has_waiters(slot_id):
            release_slot_seat(slot)
            return
        convert_booked_seat_to_hold(slot)
        record("SeatsHeld")
        try:
            publish_domain_event(
                "SlotSeatFreed",
                {
                    "slot_id": slot_id,
                    "doctor_id": str(slot["doctor_id"]),
                    "slot_sk": str(slot.get("slot_sk") or ""),
                    "seat_held": True,
                },
                source="medislot.waitlist",
            )
        except Exception:
            # Never leave a held seat with no promoter event.
            logger.exception("SlotSeatFreed publish failed; releasing hold on %s.", slot_id)
            release_slot_seat(slot, held=True)
            record("SeatHandoverEventFailures")
    except Exception:
        record("SeatHandoverFailures")
        raise


def patient_contact(patient_id: str) -> dict[str, Any] | None:
    rows = execute_query(
        """SELECT u.user_id, u.email,
                  CONCAT_WS(' ', p.first_name, p.last_name) AS name
           FROM patients p JOIN users u ON u.user_id = p.user_id
           WHERE p.patient_id = %s AND u.is_active = TRUE LIMIT 1""",
        (patient_id,),
    )
    return rows[0] if rows else None


def publish_waitlist_email(
    detail_type: str,
    event_key: str,
    patient_id: str,
    slot_id: str,
    consultation_type_id: str,
    appointment_datetime: str,
    message: str,
    *,
    extra_detail: dict[str, Any] | None = None,
) -> None:
    contact = None
    doctor_name = ""
    try:
        contact = patient_contact(patient_id)
        doctor_rows = execute_query(
            """SELECT CONCAT_WS(' ', d.first_name, d.last_name) AS doctor_name
               FROM consultation_types ct JOIN doctors d ON d.doctor_id = ct.doctor_id
               WHERE ct.consultation_type_id = %s LIMIT 1""",
            (consultation_type_id,),
        ) if consultation_type_id else []
        doctor_name = str(doctor_rows[0].get("doctor_name") or "") if doctor_rows else ""
    except Exception:
        logger.exception("Could not enrich waitlist event %s with contact details.", event_key)
    detail = {
        "event_key": event_key,
        "appointment_id": slot_id,
        "slot_id": slot_id,
        "consultation_type_id": consultation_type_id,
        "appointment_datetime": appointment_datetime,
        "doctor_name": doctor_name,
        "message": message,
        "recipients": ([{
            "user_id": str(contact["user_id"]),
            "email": str(contact["email"]),
            "name": str(contact.get("name") or ""),
            "role": "patient",
        }] if contact else []),
    }
    detail.update(extra_detail or {})
    publish_domain_event(detail_type, detail, source="medislot.waitlist")
