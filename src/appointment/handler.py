"""Appointment Lambda: the single owner of appointment state changes.

Routes
  POST /patients/me/appointments/{appointment_id}/cancel
  POST /doctors/me/appointments/{appointment_id}/cancel
  POST /doctors/me/appointments/{appointment_id}/complete
  POST /doctors/me/appointments/{appointment_id}/no-show
  POST /patients/me/appointments/{appointment_id}/reschedule
  GET  /patients/me/reschedules/{reschedule_name}

Order of operations for a cancel: RDS commits first (source of truth), then
the seat is released or handed to the waitlist. A failure after the commit can
only leave a seat temporarily unsold, never sold twice.
"""

import hashlib
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

import boto3
from botocore.exceptions import ClientError

from shared.refunds import calculate_refund, load_refund_policy
from shared.database import database_transaction, execute_query
from shared.notifications import publish_appointment_notification
from shared.reschedule_rules import MAX_RESCHEDULES, RESCHEDULE_CUTOFF_HOURS
from shared.waitlist import deactivate_slot_and_clear_waitlist, hand_over_freed_seat
from shared.slots import get_slot_by_id, release_slot_seat, slot_id_for_datetime
from shared.observability import current_correlation_id, instrument, record

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

OWNER_COLUMN = {"patient": "patient_id", "doctor": "doctor_id"}  # fixed map, safe in SQL
CANCEL_STATUS = {"patient": "CANCELLED_BY_PATIENT", "doctor": "CANCELLED_BY_DOCTOR"}
_RESCHEDULE_NAME_PATTERN = re.compile(r"[0-9a-f-]{36}-\d+(?:-[0-9a-f]{8})?")
_IDEMPOTENCY_KEY_PATTERN = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_sfn = None
IDEMPOTENCY_TABLE_NAME = os.environ.get("IDEMPOTENCY_TABLE", "").strip()
_dynamodb = boto3.resource(
    "dynamodb",
    region_name=os.environ.get("AWS_REGION", "ap-south-1"),
)
_idempotency_table = (
    _dynamodb.Table(IDEMPOTENCY_TABLE_NAME) if IDEMPOTENCY_TABLE_NAME else None
)


class Conflict(Exception):
    """A state check failed; reported to the caller as 409."""


def _response(status_code: int, payload: dict[str, Any]) -> dict[str, Any]:
    def default(value: Any) -> Any:
        if isinstance(value, Decimal):
            return float(value)
        if isinstance(value, datetime):
            return value.isoformat()
        return str(value)

    return {
        "statusCode": status_code,
        "headers": {"Content-Type": "application/json", "Cache-Control": "no-store"},
        "body": json.dumps(payload, default=default),
    }


def _utc(value: Any) -> datetime:
    if not isinstance(value, datetime):
        value = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _load_appointment(appointment_id: str, role: str, actor_id: str) -> dict[str, Any] | None:
    rows = execute_query(
        f"""SELECT a.appointment_id, a.patient_id, a.doctor_id, a.consultation_type_id,
                   a.appointment_datetime, a.appointment_status, a.reschedule_count,
                   p.payment_id, COALESCE(p.amount, ct.fee) AS fee_amount
            FROM appointments a
            JOIN consultation_types ct ON ct.consultation_type_id = a.consultation_type_id
            LEFT JOIN payments p ON p.appointment_id = a.appointment_id
            WHERE a.appointment_id = %s AND a.{OWNER_COLUMN[role]} = %s
            LIMIT 1""",
        (appointment_id, actor_id),
    )
    if not rows:
        return None
    appointment = rows[0]
    appointment["appointment_datetime"] = _utc(appointment["appointment_datetime"])
    return appointment


def refund_tier(percent: Any) -> str:
    """Bounded metric dimension for the refund policy outcome."""
    value = int(percent or 0)
    return "FULL_REFUND" if value >= 100 else "NO_REFUND" if value <= 0 else "PARTIAL_REFUND"


def record_cancellation(initiator: str, refund: dict[str, Any], paid: bool) -> None:
    record("CancellationsByTier", Tier=refund_tier(refund["refund_percent"]), Initiator=initiator)
    if paid and float(refund["refund_amount"]) > 0:
        record("RefundAmountTotal", float(refund["refund_amount"]), "None")


def _close_appointment(appt: dict[str, Any], status: str, refund: dict[str, Any] | None,
                       extra_sql: str | None = None) -> None:
    """Move a CONFIRMED appointment to a final status, writing the refund row if any."""
    stamp = ", cancelled_at = UTC_TIMESTAMP(3)" if status.startswith("CANCELLED") else ""
    with database_transaction() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                f"""UPDATE appointments SET appointment_status = %s{stamp}
                    WHERE appointment_id = %s AND appointment_status = 'CONFIRMED'""",
                (status, appt["appointment_id"]),
            )
            if cursor.rowcount != 1:
                raise Conflict("Appointment was changed by another request.")
            if refund and appt.get("payment_id") and refund["refund_amount"] > 0:
                cursor.execute(
                    """INSERT INTO refunds (refund_id, payment_id, refund_amount, refund_status)
                       VALUES (%s, %s, %s, 'PENDING')""",
                    (str(uuid.uuid4()), appt["payment_id"], refund["refund_amount"]),
                )
            if extra_sql:
                cursor.execute(extra_sql, (appt["appointment_id"],))


def _notify(appt: dict[str, Any], event_type: str, message: str) -> None:
    try:
        publish_appointment_notification(
            appointment_id=appt["appointment_id"],
            event_type=event_type,
            patient_id=str(appt["patient_id"]),
            consultation_type_id=str(appt["consultation_type_id"]),
            appointment_datetime=appt["appointment_datetime"],
            message=message,
        )
    except Exception:
        logger.exception("Notification for %s failed.", appt["appointment_id"])


def cancel_appointment(appointment_id: str, role: str, actor_id: str) -> tuple[int, dict[str, Any]]:
    appt = _load_appointment(appointment_id, role, actor_id)
    if not appt:
        logger.warning("Appointment cancellation rejected: appointment not found.")
        return 404, {"message": "Appointment not found."}
    if appt["appointment_status"] != "CONFIRMED":
        logger.warning(
            "Appointment cancellation rejected: appointment is not confirmed.",
            extra={"status": appt["appointment_status"]},
        )
        return 409, {"message": "Only confirmed appointments can be cancelled."}

    start = appt["appointment_datetime"]
    refund = calculate_refund(
        appt["fee_amount"], start, datetime.now(timezone.utc),
        cancellation_by=role, policy=load_refund_policy(),
    )
    status = CANCEL_STATUS[role]
    _close_appointment(appt, status, refund)
    logger.info("Appointment cancellation saved.", extra={"status": status})
    record_cancellation(role, refund, bool(appt.get("payment_id")))

    slot_closure_error = None
    try:
        slot = get_slot_by_id(slot_id_for_datetime(str(appt["consultation_type_id"]), start))
        if slot:
            if role == "doctor":
                cleanup_error = None
                try:
                    deactivate_slot_and_clear_waitlist(slot)
                except Exception as exc:
                    cleanup_error = exc
                    logger.exception("Could not fully deactivate and clean up doctor-cancelled slot.")
                    latest_slot = get_slot_by_id(str(slot["slot_id"]))
                    if not latest_slot or latest_slot.get("is_active") is not False:
                        raise
                release_slot_seat(slot)
                if cleanup_error:
                    raise cleanup_error
                logger.info("Doctor-cancelled slot deactivated and waitlist cleared.")
            else:
                hand_over_freed_seat(slot)
                logger.info("Cancelled appointment seat handed over.")
        else:
            logger.warning("Slot for cancelled appointment %s is missing.", appointment_id)
    except Exception as exc:
        slot_closure_error = exc
        logger.exception("Seat hand-over failed for appointment %s.", appointment_id)

    who = "You" if role == "patient" else "Your doctor"
    _notify(appt, f"APPOINTMENT_{status}",
            f"{who} cancelled the appointment. Refund ledger amount: INR {refund['refund_amount']:.2f}.")
    if role == "doctor" and slot_closure_error:
        return 500, {
            "message": (
                "The appointment was cancelled, but the slot could not be fully closed "
                "or its waitlist could not be cleared. Please retry closing the slot."
            )
        }
    logger.info("Appointment cancellation completed.", extra={"status": status})
    return 200, {
        "appointment_id": appointment_id,
        "status": status,
        "refund_amount": refund["refund_amount"],
        "refund_percent": refund["refund_percent"],
        "refund_tier": refund["tier"],
    }


def _closable_by_doctor(appointment_id: str, doctor_id: str) -> tuple[dict[str, Any] | None, tuple[int, dict] | None]:
    appt = _load_appointment(appointment_id, "doctor", doctor_id)
    if not appt:
        logger.warning("Appointment update rejected: appointment not found.")
        return None, (404, {"message": "Appointment not found."})
    if appt["appointment_status"] != "CONFIRMED":
        logger.warning(
            "Appointment update rejected: appointment is not confirmed.",
            extra={"status": appt["appointment_status"]},
        )
        return None, (409, {"message": "Only confirmed appointments can be closed."})
    if appt["appointment_datetime"] > datetime.now(timezone.utc):
        logger.warning("Appointment update rejected: appointment has not started.")
        return None, (409, {"message": "The appointment has not started yet."})
    return appt, None


def complete_appointment(appointment_id: str, doctor_id: str) -> tuple[int, dict[str, Any]]:
    appt, error = _closable_by_doctor(appointment_id, doctor_id)
    if error:
        return error
    # New bookings are paid when booked; this only settles payments from
    # bookings made before that change.
    _close_appointment(
        appt, "COMPLETED", None,
        "UPDATE payments SET payment_status = 'SUCCESS' "
        "WHERE appointment_id = %s AND payment_status = 'INITIATED'",
    )
    logger.info("Appointment marked as completed.")
    record("AppointmentsCompleted")
    _notify(appt, "APPOINTMENT_COMPLETED", "Your appointment has been marked as completed.")
    return 200, {"appointment_id": appointment_id, "status": "COMPLETED"}


def mark_no_show(appointment_id: str, doctor_id: str) -> tuple[int, dict[str, Any]]:
    appt, error = _closable_by_doctor(appointment_id, doctor_id)
    if error:
        return error
    refund = calculate_refund(
        appt["fee_amount"], appt["appointment_datetime"], datetime.now(timezone.utc),
        cancellation_by="no_show", policy=load_refund_policy(),
    )
    _close_appointment(appt, "NO_SHOW", refund)
    logger.info("Appointment marked as no-show.")
    record_cancellation("no_show", refund, bool(appt.get("payment_id")))
    record("NoShows")
    _notify(appt, "NO_SHOW", "Your appointment was marked as missed.")
    return 200, {"appointment_id": appointment_id, "status": "NO_SHOW",
                 "refund_amount": refund["refund_amount"]}


def _sfn_client() -> Any:
    global _sfn
    if _sfn is None:
        _sfn = boto3.client("stepfunctions", region_name=os.environ.get("AWS_REGION", "ap-south-1"))
    return _sfn


def _new_reschedule_name(appointment_id: str, next_count: int) -> str:
    return f"{appointment_id}-{next_count}-{uuid.uuid4().hex[:8]}"


def _valid_reschedule_name(name: str) -> bool:
    return bool(_RESCHEDULE_NAME_PATTERN.fullmatch(name))


def _start_reschedule_execution(
    client: Any, name: str, execution_input: str,
) -> tuple[int, dict[str, Any]]:
    try:
        client.start_execution(
            stateMachineArn=os.environ["RESCHEDULE_STATE_MACHINE_ARN"],
            name=name,
            input=execution_input,
        )
    except client.exceptions.ExecutionAlreadyExists:
        arn = os.environ["RESCHEDULE_STATE_MACHINE_ARN"].replace(
            ":stateMachine:", ":execution:"
        ) + f":{name}"
        execution = client.describe_execution(executionArn=arn)
        status = {"RUNNING": "PENDING"}.get(execution["status"], execution["status"])
        result = {"reschedule_id": name, "status": status,
                  "status_url": f"/patients/me/reschedules/{name}"}
        if status == "FAILED":
            result["message"] = (
                "The new slot could not be confirmed; your original appointment is unchanged."
            )
        logger.info("Existing reschedule execution found.", extra={"status": status})
        return 202, result
    logger.info("Reschedule execution started.")
    return 202, {
        "reschedule_id": name,
        "status": "PENDING",
        "status_url": f"/patients/me/reschedules/{name}",
    }


def start_reschedule(
    appointment_id: str,
    patient_id: str,
    body: dict[str, Any],
    idempotency_key: str,
) -> tuple[int, dict[str, Any]]:
    consultation_type_id = str(body.get("consultation_type_id") or "").strip()
    new_datetime = str(body.get("appointment_datetime") or "").strip()
    if not consultation_type_id or not new_datetime:
        logger.warning("Reschedule rejected: required appointment details are missing.")
        return 400, {"message": "consultation_type_id and appointment_datetime are required."}
    if not _IDEMPOTENCY_KEY_PATTERN.fullmatch(idempotency_key):
        logger.warning("Reschedule rejected: idempotency key is missing or invalid.")
        return 400, {"message": "A valid Idempotency-Key header is required."}
    try:
        normalized_datetime = _utc(new_datetime)
    except ValueError:
        logger.warning("Reschedule rejected: appointment datetime is invalid.")
        return 400, {"message": "appointment_datetime must be ISO-8601."}

    if not _idempotency_table:
        logger.error("Reschedule idempotency table is not configured.")
        return 503, {"message": "Rescheduling is temporarily unavailable."}

    canonical_request = json.dumps(
        {
            "appointment_id": appointment_id,
            "consultation_type_id": consultation_type_id,
            "appointment_datetime": normalized_datetime.isoformat(),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    request_hash = hashlib.sha256(canonical_request.encode("utf-8")).hexdigest()
    scope_key = hashlib.sha256(
        f"reschedule:{idempotency_key}".encode("utf-8")
    ).hexdigest()
    now = int(time.time())
    key = {"user_id": patient_id, "scope_key": scope_key}
    existing = _idempotency_table.get_item(
        Key=key,
        ConsistentRead=True,
    ).get("Item")

    if existing and int(existing.get("expires_at", 0)) > now:
        if existing.get("request_hash") != request_hash:
            logger.warning("Reschedule rejected: idempotency key was reused for another request.")
            return 409, {
                "message": "This idempotency key was already used for a different reschedule request."
            }
        name = str(existing.get("execution_name") or "")
        execution_input = str(existing.get("execution_input") or "")
        if not _valid_reschedule_name(name) or not execution_input:
            raise RuntimeError("The stored reschedule idempotency record is incomplete.")
        logger.info("Reschedule request matched an existing idempotency record.")
        return _start_reschedule_execution(_sfn_client(), name, execution_input)

    appt = _load_appointment(appointment_id, "patient", patient_id)
    if not appt:
        logger.warning("Reschedule rejected: appointment not found.")
        return 404, {"message": "Appointment not found."}
    if appt["appointment_status"] != "CONFIRMED":
        logger.warning(
            "Reschedule rejected: appointment is not confirmed.",
            extra={"status": appt["appointment_status"]},
        )
        return 409, {"message": "Only confirmed appointments can be rescheduled."}
    hours_left = (appt["appointment_datetime"] - datetime.now(timezone.utc)).total_seconds() / 3600
    if hours_left < RESCHEDULE_CUTOFF_HOURS:
        logger.warning("Reschedule rejected: appointment is inside the cutoff window.")
        return 409, {"message": f"Appointments can be rescheduled up to {RESCHEDULE_CUTOFF_HOURS} hours before they start."}
    count = int(appt.get("reschedule_count") or 0)
    if count >= MAX_RESCHEDULES:
        logger.warning("Reschedule rejected: maximum reschedule count reached.")
        return 409, {"message": f"An appointment can be rescheduled at most {MAX_RESCHEDULES} times."}

    saga_input = {
        "correlation_id": current_correlation_id(),
        "appointment_id": appointment_id,
        "patient_id": patient_id,
        "new_consultation_type_id": consultation_type_id,
        "new_datetime": new_datetime,
    }
    if body.get("fail_at"):
        saga_input["fail_at"] = str(body["fail_at"])  # honoured only when fault injection is on
    name = _new_reschedule_name(appointment_id, count + 1)
    execution_input = json.dumps(saga_input)
    idempotency_item = {
        **key,
        "request_hash": request_hash,
        "execution_name": name,
        "execution_input": execution_input,
        "expires_at": now + 30 * 86400,
        "updated_at": now,
    }
    try:
        _idempotency_table.put_item(
            Item=idempotency_item,
            ConditionExpression="attribute_not_exists(user_id) OR expires_at <= :now",
            ExpressionAttributeValues={":now": now},
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise
        existing = _idempotency_table.get_item(
            Key=key,
            ConsistentRead=True,
        ).get("Item")
        if not existing or int(existing.get("expires_at", 0)) <= now:
            raise RuntimeError("Could not read the existing reschedule idempotency record.")
        if existing.get("request_hash") != request_hash:
            logger.warning("Reschedule rejected: idempotency key was reused for another request.")
            return 409, {
                "message": "This idempotency key was already used for a different reschedule request."
            }
        name = str(existing.get("execution_name") or "")
        execution_input = str(existing.get("execution_input") or "")
        if not _valid_reschedule_name(name) or not execution_input:
            raise RuntimeError("The stored reschedule idempotency record is incomplete.")

    client = _sfn_client()
    return _start_reschedule_execution(client, name, execution_input)


def _request_header(event: dict[str, Any], name: str) -> str:
    headers = event.get("headers") or {}
    target = name.lower()
    return next(
        (str(value).strip() for key, value in headers.items() if str(key).lower() == target),
        "",
    )


def reschedule_status(name: str, patient_id: str) -> tuple[int, dict[str, Any]]:
    if not _valid_reschedule_name(name):
        return 400, {"message": "Invalid reschedule ID."}
    arn = os.environ["RESCHEDULE_STATE_MACHINE_ARN"].replace(":stateMachine:", ":execution:") + f":{name}"
    client = _sfn_client()
    try:
        execution = client.describe_execution(executionArn=arn)
    except client.exceptions.ExecutionDoesNotExist:
        return 404, {"message": "Reschedule not found."}
    if json.loads(execution.get("input") or "{}").get("patient_id") != patient_id:
        return 404, {"message": "Reschedule not found."}
    status = execution["status"]
    result = {"reschedule_id": name, "status": {"RUNNING": "PENDING"}.get(status, status)}
    if status == "FAILED":
        result["error"] = execution.get("error")
        result["message"] = (
            "The new slot could not be confirmed; your original appointment is unchanged."
        )
    return 200, result


def _route(event: dict[str, Any]) -> tuple[str, list[str]]:
    method = str(event.get("httpMethod") or "").upper()
    parts = [p for p in str(event.get("path") or "").lower().split("/") if p]
    if parts and parts[0] in {"dev", "test", "prod"}:
        parts = parts[1:]
    return method, parts


@instrument
def lambda_handler(event: dict[str, Any] | None, context: Any = None) -> dict[str, Any]:
    event = event if isinstance(event, dict) else {}
    method, parts = _route(event)
    authorizer = (event.get("requestContext") or {}).get("authorizer") or {}
    actor_id = str(authorizer.get("userId") or "").strip()
    role = str(authorizer.get("role") or "").lower()
    action = parts[-1] if parts else "unknown"
    logger.info(
        "Appointment request received.",
        extra={"method": method, "role": role or "unknown", "action": action},
    )
    if not actor_id or role not in OWNER_COLUMN:
        logger.warning("Appointment request rejected: authentication is missing or invalid.")
        return _response(401, {"message": "Authentication required."})
    if not parts or parts[0] != f"{role}s":
        logger.warning("Appointment request rejected: route is not available for this role.")
        return _response(403, {"message": "This route is not available for your role."})

    params = event.get("pathParameters") or {}
    try:
        if method == "GET" and parts[2:3] == ["reschedules"] and role == "patient":
            return _response(*reschedule_status(str(params.get("reschedule_name") or ""), actor_id))

        appointment_id = str(params.get("appointment_id") or "").strip()
        if method != "POST" or not appointment_id:
            logger.warning("Appointment request rejected: route or appointment ID is invalid.")
            return _response(404, {"message": "Route not found."})
        if action == "cancel":
            return _response(*cancel_appointment(appointment_id, role, actor_id))
        if action == "complete" and role == "doctor":
            return _response(*complete_appointment(appointment_id, actor_id))
        if action == "no-show" and role == "doctor":
            return _response(*mark_no_show(appointment_id, actor_id))
        if action == "reschedule" and role == "patient":
            try:
                body = json.loads(event.get("body") or "{}")
            except json.JSONDecodeError:
                return _response(400, {"message": "Request body must be valid JSON."})
            return _response(*start_reschedule(
                appointment_id,
                actor_id,
                body if isinstance(body, dict) else {},
                _request_header(event, "Idempotency-Key"),
            ))
        logger.warning("Appointment request rejected: action is not supported.")
        return _response(404, {"message": "Route not found."})
    except Conflict as exc:
        logger.warning("Appointment request conflict: %s", exc)
        return _response(409, {"message": str(exc)})
    except Exception:
        logger.exception("Appointment request failed.")
        return _response(500, {"message": "The request could not be completed. Please retry."})
