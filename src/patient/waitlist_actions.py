"""Patient-facing waitlist actions: join, leave, list and accept a held seat."""

import logging
import time
import uuid
from datetime import datetime, timezone
from typing import Any

from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from shared.slots import (
    convert_booked_seat_to_hold,
    convert_held_seat_to_booked,
    get_slot_by_id,
    get_slot_by_key,
    release_slot_seat,
    slot_availability_state,
)
from shared.appointments import create_confirmed_appointment, ensure_prepaid_payment
from shared.database import database_transaction
from shared.notifications import publish_appointment_notification, publish_domain_event
from shared.observability import record
from shared.waitlist import (
    patient_holds_slot,
    publish_waitlist_email,
    query_all_items,
    waitlist_offer_table,
    waitlist_table,
)

logger = logging.getLogger(__name__)


class WaitlistAppointmentLimitReached(Exception):
    """Raised when accepting an offer would exceed the per-doctor booking limit."""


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

    current_slot = get_slot_by_key(str(slot["doctor_id"]), str(slot["slot_sk"]))
    if not current_slot or current_slot.get("is_active") is False:
        waitlist_table().delete_item(
            Key={"slot_ref": slot_id, "patient_id": patient_id},
            ConditionExpression="joined_at = :joined_at",
            ExpressionAttributeValues={":joined_at": joined_at},
        )
        return 409, {"message": "This slot was closed and is no longer accepting waitlist entries."}

    try:
        count = len(query_all_items(
            waitlist_table(),
            IndexName="gsi_patient",
            KeyConditionExpression=Key("patient_id").eq(patient_id),
        ))
    except Exception:
        logger.exception("Could not verify waitlist limit after creating entry; removing the entry.")
        try:
            waitlist_table().delete_item(
                Key={"slot_ref": slot_id, "patient_id": patient_id},
                ConditionExpression="joined_at = :joined_at",
                ExpressionAttributeValues={":joined_at": joined_at},
            )
        except Exception:
            logger.exception("Could not remove waitlist entry after the limit check failed.")
        raise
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
    if offer.get("doctor_id") and offer.get("slot_sk"):
        slot = get_slot_by_key(str(offer["doctor_id"]), str(offer["slot_sk"]))
    else:
        slot = get_slot_by_id(str(offer["slot_ref"]))
    if not slot or slot.get("is_active") is False:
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
        latest_slot = get_slot_by_key(str(offer["doctor_id"]), str(offer["slot_sk"])) \
            if offer.get("doctor_id") and offer.get("slot_sk") else None
        if not latest_slot or latest_slot.get("is_active") is False:
            waitlist_offer_table().delete_item(
                Key={"slot_ref": offer["slot_ref"], "patient_id": patient_id}
            )
            return 409, {"message": "The offered slot was closed and is no longer available."}
        _restore_offer(offer)
        return 409, {"message": "The offered seat is no longer available."}

    appointment_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"waitlist:{offer_id}"))
    start = datetime.fromisoformat(str(slot["start_time"]).replace("Z", "+00:00")).astimezone(timezone.utc)
    try:
        with database_transaction() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT patient_id
                    FROM patients
                    WHERE patient_id = %s
                    FOR UPDATE
                    """,
                    (patient_id,),
                )
                if not cursor.fetchone():
                    raise RuntimeError("Patient account was not found.")

                cursor.execute(
                    """
                    SELECT COUNT(*) AS active_count
                    FROM appointments
                    WHERE patient_id = %s
                      AND doctor_id = %s
                      AND appointment_status IN ('PENDING', 'CONFIRMED')
                      AND appointment_datetime > UTC_TIMESTAMP(3)
                    """,
                    (patient_id, str(slot["doctor_id"])),
                )
                active_appointments = int(cursor.fetchone()["active_count"])
                if active_appointments >= 3:
                    raise WaitlistAppointmentLimitReached

                cursor.execute(
                    "SELECT fee FROM consultation_types WHERE consultation_type_id = %s LIMIT 1",
                    (offer["consultation_type_id"],),
                )
                consultation = cursor.fetchone()
                if not consultation:
                    raise RuntimeError("Consultation type no longer exists.")
                create_confirmed_appointment(
                    cursor,
                    appointment_id=appointment_id,
                    patient_id=patient_id,
                    doctor_id=str(slot["doctor_id"]),
                    consultation_type_id=str(offer["consultation_type_id"]),
                    appointment_datetime=start.strftime("%Y-%m-%d %H:%M:%S"),
                )
                ensure_prepaid_payment(
                    cursor,
                    payment_id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"payment:{offer_id}")),
                    appointment_id=appointment_id,
                    fee=consultation["fee"],
                )
    except WaitlistAppointmentLimitReached:
        convert_booked_seat_to_hold(slot)
        _restore_offer(offer)
        return 409, {
            "message": "You can have at most three active appointments with the same doctor."
        }
    except Exception:
        logger.exception("Waitlist offer acceptance failed for %s.", offer_id)
        # Undo: the seat goes back to held and the offer is live again, so the
        # sweeper can still pass it on if the patient does not retry.
        convert_booked_seat_to_hold(slot)
        _restore_offer(offer)
        return 500, {"message": "Could not accept the waitlist offer. Please retry."}

    record("AppointmentsBooked", Source="waitlist")
    record("WaitlistOffersAccepted")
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


def decline_waitlist_offer(patient_id: str, offer_id: str) -> tuple[int, dict[str, Any]]:
    now = int(time.time())
    offers = query_all_items(
        waitlist_offer_table(),
        IndexName="gsi_patient_offer",
        KeyConditionExpression=Key("patient_id").eq(patient_id) & Key("expires_at").gt(now),
    )
    offer = next((item for item in offers if item.get("offer_id") == offer_id), None)
    if not offer:
        return 404, {"message": "Active waitlist offer not found."}

    if offer.get("doctor_id") and offer.get("slot_sk"):
        slot = get_slot_by_key(str(offer["doctor_id"]), str(offer["slot_sk"]))
    else:
        slot = get_slot_by_id(str(offer["slot_ref"]))
    if not slot or slot.get("is_active") is False:
        return 409, {"message": "The offered slot is no longer available."}

    try:
        waitlist_offer_table().update_item(
            Key={"slot_ref": offer["slot_ref"], "patient_id": patient_id},
            UpdateExpression="SET #status = :declined REMOVE live_shard",
            ConditionExpression="#status = :open AND offer_id = :offer AND expires_at > :now",
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={
                ":declined": "DECLINED",
                ":open": "OPEN",
                ":offer": offer_id,
                ":now": now,
            },
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return 409, {"message": "This offer has expired or was already used."}
        raise

    record("WaitlistOffersDeclined")
    try:
        publish_domain_event(
            "SlotSeatFreed",
            {
                "slot_id": str(offer["slot_ref"]),
                "doctor_id": str(offer.get("doctor_id") or slot["doctor_id"]),
                "slot_sk": str(offer.get("slot_sk") or slot["slot_sk"]),
                "seat_held": True,
            },
            source="medislot.waitlist",
        )
    except Exception:
        logger.exception("Offer %s was declined but the next-waiter event failed.", offer_id)
        record("SeatHandoverEventFailures")
        release_slot_seat(slot, held=True)

    return 200, {"message": "You declined the waitlist offer.", "offer_id": offer_id}
