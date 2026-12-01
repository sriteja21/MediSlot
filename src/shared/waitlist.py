"""Waitlist pieces used by more than one Lambda.

- Table access and paging: patient, promoter, sweeper, appointment, reschedule.
- hand_over_freed_seat / has_waiters: appointment (cancel) and reschedule (release).
- patient_holds_slot: patient (join rule) and promoter (skip rule).

Everything owned by a single Lambda lives with that Lambda.
"""

import logging
import os
from datetime import datetime, timezone
from typing import Any

import boto3
from boto3.dynamodb.conditions import Key

from read_api.service import convert_booked_seat_to_hold, release_slot_seat
from shared.database import execute_query
from shared.notifications import publish_domain_event
from shared.observability import record

logger = logging.getLogger(__name__)
_dynamodb = None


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
    )
    return bool(page.get("Items"))


def hand_over_freed_seat(slot: dict[str, Any]) -> None:
    """Give a freed booked seat to the waitlist, or back to the public.

    With waiters the seat becomes a hold first, so nobody can book it in the
    gap before the promoter issues the offer.
    """
    slot_id = str(slot["slot_id"])
    if not has_waiters(slot_id):
        release_slot_seat(slot)
        return
    convert_booked_seat_to_hold(slot)
    record("SeatsHeld")
    try:
        publish_domain_event(
            "SlotSeatFreed", {"slot_id": slot_id, "seat_held": True}, source="medislot.waitlist",
        )
    except Exception:
        # Never leave a held seat that no promoter will ever hand on. The seat
        # is now simply public again, so this is not raised: a retry by the
        # caller would otherwise free the same seat twice.
        logger.exception("SlotSeatFreed publish failed; releasing hold on %s.", slot_id)
        release_slot_seat(slot, held=True)
