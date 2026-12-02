import logging

from handler import (
    TERMINAL_STATUSES,
    _appointment_ids,
    _get_request,
    _mark_confirmed,
    _mark_declined,
    _release_reserved_slot_and_decline,
    _request_from_message,
    _utc_datetime,
)
from shared.slots import slot_sk_for
from shared.database import execute_query
from shared.observability import instrument, record as record_metric

logger = logging.getLogger()
FAILURE_MESSAGE = "We could not complete your booking. Please try again."
CANCELLED = {"CANCELLED", "CANCELLED_BY_PATIENT", "CANCELLED_BY_DOCTOR"}


def _appointment_status(appointment_id):
    rows = execute_query(
        "SELECT appointment_status FROM appointments WHERE appointment_id = %s LIMIT 1",
        (appointment_id,),
    )
    return rows[0]["appointment_status"] if rows else None


@instrument
def lambda_handler(event, context):
    failures = []
    records = event.get("Records", [])
    logger.info("Booking DLQ batch received.", extra={"record_count": len(records)})
    for record in records:
        try:
            user_id, scope_key = _request_from_message(record)
            request = _get_request(user_id, scope_key)
            if not request or request.get("status") in TERMINAL_STATUSES:
                logger.info("Booking DLQ record already completed.")
                continue

            request["user_id"], request["scope_key"] = user_id, scope_key
            request["slot_sk"] = slot_sk_for(
                request["consultation_type_id"], _utc_datetime(request["appointment_datetime"]),
            )
            appointment_id, _ = _appointment_ids(request)
            status = _appointment_status(appointment_id)
            if status:
                # RDS committed; only the request status update was lost. If the
                # appointment was cancelled since, the cancel already freed the seat.
                _mark_confirmed(request, appointment_id, status not in CANCELLED)
                logger.info("Booking DLQ recovered the committed appointment.")
            elif request.get("slot_reserved"):
                _release_reserved_slot_and_decline(request, FAILURE_MESSAGE)
                logger.info("Booking DLQ released the reserved seat and declined the request.")
            else:
                _mark_declined(request, FAILURE_MESSAGE, slot_reserved=False)
                logger.info("Booking DLQ declined the request without a reserved seat.")
        except Exception:
            logger.exception("DLQ processor failed for a record.")
            record_metric("BookingDlqProcessingFailures")
            failures.append({"itemIdentifier": record.get("messageId", "")})
    logger.info(
        "Booking DLQ batch completed.",
        extra={"record_count": len(records), "failed_count": len(failures)},
    )
    return {"batchItemFailures": failures}
