"""Publish MediSlot domain events to EventBridge."""

import json
import logging
import os
from typing import Any

import boto3


logger = logging.getLogger(__name__)
_events = None

DETAIL_TYPES = {
    "APPOINTMENT_BOOKED": "AppointmentBooked",
    "APPOINTMENT_CANCELLED_BY_PATIENT": "AppointmentCancelledByPatient",
    "APPOINTMENT_CANCELLED_BY_DOCTOR": "AppointmentCancelledByDoctor",
    "APPOINTMENT_RESCHEDULED": "AppointmentRescheduled",
    "APPOINTMENT_COMPLETED": "AppointmentCompleted",
    "WAITLIST_OFFER_ACCEPTED": "WaitlistOfferAccepted",
    "WAITLIST_OFFER_ISSUED": "WaitlistOfferIssued",
    "WAITLIST_OFFER_EXPIRED": "WaitlistOfferExpired",
    "WAITLIST_JOINED": "WaitlistJoined",
    "WAITLIST_REMOVED": "WaitlistRemoved",
    "REMINDER_24H": "AppointmentReminder24h",
    "REMINDER_2H": "AppointmentReminder2h",
    "NO_SHOW": "AppointmentNoShow",
}


def publish_domain_event(
    detail_type: str,
    detail: dict[str, Any],
    source: str = "medislot.appointments",
) -> None:
    """Put one event on the MediSlot bus; raises if EventBridge rejects it."""
    global _events
    if _events is None:
        _events = boto3.client("events", region_name=os.environ.get("AWS_REGION", "ap-south-1"))
    from shared.observability import current_correlation_id

    # Consumers continue the same request's correlation ID (design doc 2.1).
    detail = {**detail, "correlation_id": detail.get("correlation_id") or current_correlation_id()}
    response = _events.put_events(Entries=[{
        "EventBusName": os.environ["EVENT_BUS_NAME"],
        "Source": source,
        "DetailType": detail_type,
        "Detail": json.dumps(detail, default=str),
    }])
    if response.get("FailedEntryCount"):
        raise RuntimeError(f"EventBridge rejected the event: {response.get('Entries', [])}")


def publish_appointment_notification(
    *,
    appointment_id: str,
    event_type: str,
    patient_id: str,
    consultation_type_id: str,
    appointment_datetime: Any,
    message: str,
    patient_only: bool = False,
    event_key: str | None = None,
) -> None:
    """Resolve the patient (and doctor) contacts and publish one email event.

    event_key is the dispatch-log identity; it defaults to the appointment ID,
    so retries of the same change never send a second email.
    """
    from shared.database import execute_query

    rows = execute_query(
        """
         SELECT pu.user_id AS patient_user_id, pu.email AS patient_email,
             CONCAT_WS(' ', p.first_name, p.last_name) AS patient_name,
               du.user_id AS doctor_user_id, du.email AS doctor_email,
               CONCAT_WS(' ', d.first_name, d.last_name) AS doctor_name
        FROM patients p
        JOIN users pu ON pu.user_id = p.user_id
        JOIN consultation_types ct ON ct.consultation_type_id = %s
        JOIN doctors d ON d.doctor_id = ct.doctor_id
        JOIN users du ON du.user_id = d.user_id
        WHERE p.patient_id = %s
        LIMIT 1
        """,
        (consultation_type_id, patient_id),
    )
    if not rows:
        logger.warning("Notification recipient lookup returned no rows.")
        return

    contacts = rows[0]
    recipients = [{
        "user_id": str(contacts["patient_user_id"]),
        "email": str(contacts["patient_email"]),
        "name": str(contacts["patient_name"] or ""),
        "role": "patient",
    }]
    if not patient_only:
        recipients.append({
            "user_id": str(contacts["doctor_user_id"]),
            "email": str(contacts["doctor_email"]),
            "name": str(contacts["doctor_name"] or ""),
            "role": "doctor",
        })

    timestamp = (
        appointment_datetime.isoformat()
        if hasattr(appointment_datetime, "isoformat")
        else str(appointment_datetime)
    )
    publish_domain_event(DETAIL_TYPES[event_type], {
        "event_key": event_key or str(appointment_id),
        "appointment_id": str(appointment_id),
        "consultation_type_id": str(consultation_type_id),
        "appointment_datetime": timestamp,
        "message": message,
        "doctor_name": contacts["doctor_name"],
        "recipients": recipients,
    })
