"""Shared DynamoDB waitlist hold and promotion operations."""

import logging
import os
import time
import uuid
from datetime import datetime, timezone
from typing import Any

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from read_api.service import (
    convert_booked_seat_to_hold,
    convert_held_seat_to_booked,
    get_slot_by_id,
    get_slots_table,
    release_slot_seat,
    slot_availability_state,
    slot_table_key,
)
from shared.config import get_ssm_parameter
from shared.database import database_transaction, execute_query
from shared.notifications import publish_appointment_notification, publish_domain_event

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


def waitlist_hold_seconds() -> int:
    parameter_name = os.environ.get("WAITLIST_HOLD_DURATION_PARAMETER_NAME", "").strip()
    if not parameter_name:
        raise RuntimeError("WAITLIST_HOLD_DURATION_PARAMETER_NAME is not configured.")
    value = int(get_ssm_parameter(parameter_name, decrypt=False))
    if value <= 0:
        raise RuntimeError("Waitlist hold duration must be greater than zero.")
    return value


def query_all_items(table: Any, **query_args: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    while True:
        page = table.query(**query_args)
        items.extend(page.get("Items", []))
        last_key = page.get("LastEvaluatedKey")
        if not last_key:
            return items
        query_args["ExclusiveStartKey"] = last_key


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


def join_waitlist(patient_id: str, slot_id: str) -> tuple[int, dict[str, Any]]:
    slot = get_slot_by_id(slot_id)
    state = slot_availability_state(slot)
    if state == "missing":
        return 404, {"message": "This time no longer exists."}
    if state == "past":
        return 409, {"message": "This time has already passed."}
    if state != "full":
        return 409, {"message": "This time still has free seats. Book it instead of joining the waitlist."}
    if patient_holds_slot(patient_id, slot):
        return 409, {"message": "You have already booked this time, so you cannot join its waitlist."}

    joined_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    entry = {
        "slot_ref": slot_id,
        "patient_id": patient_id,
        "slot_start": str(slot["start_time"]),
        "consultation_type_id": str(slot["consultation_type_id"]),
        "joined_at": joined_at,
        "expires_at": int(slot["expires_at"] or 0),
    }
    try:
        waitlist_table().put_item(
            Item=entry,
            ConditionExpression="attribute_not_exists(slot_ref)",
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return 200, {"message": "You are already on this waitlist.", "joined_at": joined_at}
        raise

    count = len(query_all_items(
        waitlist_table(),
        IndexName="gsi_patient",
        KeyConditionExpression=Key("patient_id").eq(patient_id) & Key("slot_start").gt(""),
    ))
    if count > 5:
        waitlist_table().delete_item(Key={"slot_ref": slot_id, "patient_id": patient_id})
        return 409, {"message": "A patient can join at most five waitlists."}
    try:
        publish_waitlist_email(
            "WaitlistJoined", f"waitlist-joined#{patient_id}#{slot_id}#{joined_at}", patient_id,
            slot_id, str(slot["consultation_type_id"]), str(slot["start_time"]),
            "You have been added to the waitlist for this appointment slot.",
        )
    except Exception:
        logger.exception("Waitlist entry was created but its email event failed.")
    return 201, {"message": "You joined the waitlist.", "joined_at": joined_at}


def remove_waitlist(patient_id: str, slot_id: str) -> tuple[int, dict[str, Any]]:
    response = waitlist_table().delete_item(
        Key={"slot_ref": slot_id, "patient_id": patient_id},
        ConditionExpression="attribute_exists(slot_ref)",
        ReturnValues="ALL_OLD",
    )
    if not response.get("Attributes"):
        return 404, {"message": "Waitlist entry not found."}
    entry = response["Attributes"]
    try:
        publish_waitlist_email(
            "WaitlistRemoved",
            f"waitlist-removed#{patient_id}#{slot_id}#{entry.get('joined_at', '')}", patient_id,
            slot_id, str(entry.get("consultation_type_id") or ""),
            str(entry.get("slot_start") or ""),
            "You have been removed from the waitlist for this appointment slot.",
        )
    except Exception:
        logger.exception("Waitlist entry was removed but its email event failed.")
    return 200, {"message": "You left the waitlist.", "slot_id": slot_id}


def list_waitlists(patient_id: str) -> dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    waitlists = query_all_items(
        waitlist_table(),
        IndexName="gsi_patient",
        KeyConditionExpression=Key("patient_id").eq(patient_id) & Key("slot_start").gt(now),
    )
    offers = query_all_items(
        waitlist_offer_table(),
        IndexName="gsi_patient_offer",
        KeyConditionExpression=Key("patient_id").eq(patient_id) & Key("expires_at").gte(int(time.time())),
    )
    return {"waitlists": waitlists, "offers": offers}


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


def _live_offer_count(slot_id: str) -> int:
    offers = query_all_items(
        waitlist_offer_table(),
        KeyConditionExpression=Key("slot_ref").eq(slot_id),
        ConsistentRead=True,
    )
    return sum(1 for offer in offers if offer.get("status") == "OPEN" and offer.get("live_shard"))


def _patient_contact(patient_id: str) -> dict[str, Any] | None:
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
        contact = _patient_contact(patient_id)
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
        publish_waitlist_email(
            "WaitlistOfferExpired", f"{offer['offer_id']}#expired",
            str(offer["patient_id"]), str(offer["slot_ref"]),
            str(offer["consultation_type_id"]), str(offer["slot_start"]),
            "Your waitlist offer expired before it was accepted.",
            extra_detail={"seat_held": True},
        )
        processed += 1
    return processed


def _restore_offer(offer: dict[str, Any]) -> None:
    waitlist_offer_table().update_item(
        Key={"slot_ref": offer["slot_ref"], "patient_id": offer["patient_id"]},
        UpdateExpression="SET #status = :open, live_shard = :live",
        ExpressionAttributeNames={"#status": "status"},
        ExpressionAttributeValues={":open": "OPEN", ":live": "ACTIVE"},
    )


def accept_waitlist_offer(patient_id: str, offer_id: str) -> tuple[int, dict[str, Any]]:
    now = int(time.time())
    offers = query_all_items(
        waitlist_offer_table(),
        IndexName="gsi_patient_offer",
        KeyConditionExpression=Key("patient_id").eq(patient_id) & Key("expires_at").gt(now),
    )
    offer = next((item for item in offers if item.get("offer_id") == offer_id), None)
    if not offer:
        return 404, {"message": "Active waitlist offer not found."}
    slot = get_slot_by_id(str(offer["slot_ref"]))
    if not slot:
        return 409, {"message": "The offered slot is no longer available."}

    # Claim the offer first so the expiry sweeper and a double click cannot race us.
    try:
        waitlist_offer_table().update_item(
            Key={"slot_ref": offer["slot_ref"], "patient_id": patient_id},
            UpdateExpression="SET #status = :accepted REMOVE live_shard",
            ConditionExpression="#status = :open AND offer_id = :offer AND expires_at > :now",
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={":accepted": "ACCEPTED", ":open": "OPEN", ":offer": offer_id, ":now": now},
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return 409, {"message": "This offer has expired or was already used."}
        raise

    try:
        convert_held_seat_to_booked(slot)
    except Exception:
        logger.exception("Could not convert held seat for offer %s.", offer_id)
        _restore_offer(offer)
        return 409, {"message": "The offered seat is no longer available."}

    appointment_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"waitlist:{offer_id}"))
    start = datetime.fromisoformat(str(slot["start_time"]).replace("Z", "+00:00")).astimezone(timezone.utc)
    try:
        with database_transaction() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT fee FROM consultation_types WHERE consultation_type_id = %s LIMIT 1",
                    (offer["consultation_type_id"],),
                )
                consultation = cursor.fetchone()
                if not consultation:
                    raise RuntimeError("Consultation type no longer exists.")
                cursor.execute(
                    """INSERT INTO appointments
                       (appointment_id, patient_id, doctor_id, consultation_type_id,
                        appointment_datetime, appointment_status)
                       VALUES (%s, %s, %s, %s, %s, 'CONFIRMED')""",
                    (appointment_id, patient_id, str(slot["doctor_id"]),
                     str(offer["consultation_type_id"]), start.strftime("%Y-%m-%d %H:%M:%S")),
                )
                if consultation["fee"] > 0:
                    cursor.execute(
                        """INSERT INTO payments
                           (payment_id, appointment_id, amount, payment_status, payment_method)
                           VALUES (%s, %s, %s, 'SUCCESS', 'PREPAID')""",
                        (str(uuid.uuid5(uuid.NAMESPACE_URL, f"payment:{offer_id}")),
                         appointment_id, consultation["fee"]),
                    )
    except Exception:
        logger.exception("Waitlist offer acceptance failed for %s.", offer_id)
        # Undo: the seat goes back to held and the offer is live again, so the
        # sweeper can still pass it on if the patient does not retry.
        convert_booked_seat_to_hold(slot)
        _restore_offer(offer)
        return 500, {"message": "Could not accept the waitlist offer. Please retry."}

    try:
        publish_appointment_notification(
            appointment_id=appointment_id,
            event_type="WAITLIST_OFFER_ACCEPTED",
            patient_id=patient_id,
            consultation_type_id=str(offer["consultation_type_id"]),
            appointment_datetime=start,
            message="Your waitlist offer was accepted and your appointment is confirmed.",
            patient_only=True,
            event_key=f"{offer_id}#accepted",
        )
    except Exception:
        logger.exception("Offer %s accepted but the booking event failed.", offer_id)
    return 201, {"appointment_id": appointment_id, "status": "CONFIRMED"}
