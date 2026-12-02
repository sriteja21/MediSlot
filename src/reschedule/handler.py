"""Step Lambda for the reschedule saga (statemachine/reschedule.asl.json).

Each state passes {"action": ..., "input": <state>}. The Validate result is
stored at $.ctxValidate and merged into the input of every later step.
"""

import logging
import os
from datetime import datetime, timezone
from typing import Any

from botocore.exceptions import ClientError

from shared.slots import get_slot_by_key, release_slot_seat, reserve_slot_seat, slot_id_for_datetime
from shared.slots import slot_sk_for
from shared.database import database_transaction, execute_query
from shared.notifications import publish_appointment_notification
from shared.reschedule_rules import MAX_RESCHEDULES, RESCHEDULE_CUTOFF_HOURS
from shared.waitlist import hand_over_freed_seat
from shared.observability import instrument, record

logger = logging.getLogger(__name__)
class RescheduleRejected(Exception):
    pass


class SlotFull(Exception):
    pass


class TransientSeatError(Exception):
    pass


def _utc(value: Any) -> datetime:
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def _mysql(value: Any) -> str:
    return _utc(value).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def validate(data: dict[str, Any]) -> dict[str, Any]:
    rows = execute_query(
        """SELECT appointment_id, patient_id, doctor_id, consultation_type_id,
                  appointment_datetime, appointment_status, reschedule_count
           FROM appointments WHERE appointment_id = %s AND patient_id = %s LIMIT 1""",
        (str(data["appointment_id"]), str(data["patient_id"])),
    )
    if not rows:
        raise RescheduleRejected("Appointment not found")
    appt = rows[0]
    if appt["appointment_status"] != "CONFIRMED":
        raise RescheduleRejected("Only confirmed appointments can be rescheduled")
    if int(appt.get("reschedule_count") or 0) >= MAX_RESCHEDULES:
        raise RescheduleRejected("Reschedule limit reached")
    original = _utc(appt["appointment_datetime"])
    if (original - datetime.now(timezone.utc)).total_seconds() < RESCHEDULE_CUTOFF_HOURS * 3600:
        raise RescheduleRejected("Reschedule cutoff has passed")

    new_start = _utc(data["new_datetime"])
    new_type = str(data["new_consultation_type_id"])
    original_type = str(appt["consultation_type_id"])
    if new_type != original_type:
        raise RescheduleRejected("Consultation type cannot be changed while rescheduling")
    if new_start == original:
        raise RescheduleRejected("The new slot is the same as the current one")
    target_id = slot_id_for_datetime(new_type, new_start)
    target_sk = slot_sk_for(new_type, new_start)
    target = get_slot_by_key(str(appt["doctor_id"]), target_sk)
    if (
        not target
        or str(target.get("doctor_id")) != str(appt["doctor_id"])
        or str(target.get("consultation_type_id")) != original_type
        or not target.get("is_active")
    ):
        raise RescheduleRejected("Target slot is not available for the same doctor")
    if new_start <= datetime.now(timezone.utc):
        raise RescheduleRejected("Target slot is in the past")
    duplicate = execute_query(
        """SELECT 1 FROM appointments WHERE patient_id = %s AND appointment_datetime = %s
           AND appointment_status IN ('PENDING', 'CONFIRMED') LIMIT 1""",
        (str(data["patient_id"]), _mysql(new_start)),
    )
    if duplicate:
        raise RescheduleRejected("You already have an appointment at that time")

    return {
        "doctor_id": str(appt["doctor_id"]),
        "original_datetime": original.isoformat(),
        "original_consultation_type_id": original_type,
        "target_slot_id": target_id,
        "target_doctor_id": str(appt["doctor_id"]),
        "target_slot_sk": target_sk,
        "new_datetime": new_start.isoformat(),
        "new_consultation_type_id": new_type,
        "reschedule_count": int(appt.get("reschedule_count") or 0),
    }


def claim_target(ctx: dict[str, Any]) -> dict[str, Any]:
    target = get_slot_by_key(ctx["target_doctor_id"], ctx["target_slot_sk"])
    if not target:
        raise SlotFull("Target slot no longer exists")
    try:
        reserve_slot_seat(target, int(target["capacity"]))
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            raise SlotFull("Target slot is full") from exc
        raise
    return {"target_claimed": True}


def _move(ctx: dict[str, Any], *, forward: bool, strict: bool = True) -> int:
    to_time, to_type = (ctx["new_datetime"], ctx["new_consultation_type_id"]) if forward else (
        ctx["original_datetime"], ctx["original_consultation_type_id"])
    from_time, from_type = (ctx["original_datetime"], ctx["original_consultation_type_id"]) if forward else (
        ctx["new_datetime"], ctx["new_consultation_type_id"])
    step = "+ 1" if forward else "- 1"
    with database_transaction() as connection:
        with connection.cursor() as cursor:
            # Reminder stamps reset because the appointment time changed.
            cursor.execute(
                f"""UPDATE appointments
                    SET appointment_datetime = %s, consultation_type_id = %s,
                        reschedule_count = reschedule_count {step},
                        reminder_24h_sent_at = NULL, reminder_2h_sent_at = NULL
                    WHERE appointment_id = %s AND appointment_status = 'CONFIRMED'
                      AND appointment_datetime = %s AND consultation_type_id = %s""",
                (_mysql(to_time), to_type, ctx["appointment_id"], _mysql(from_time), from_type),
            )
            if strict and cursor.rowcount != 1:
                raise RescheduleRejected("Appointment changed while rescheduling")
            return cursor.rowcount


def move_appointment(ctx: dict[str, Any]) -> dict[str, Any]:
    _move(ctx, forward=True)
    return {"appointment_moved": True}


def release_original(ctx: dict[str, Any]) -> dict[str, Any]:
    if os.environ.get("ENABLE_FAULT_INJECTION", "false").lower() == "true" and ctx.get("fail_at") == "release_original":
        raise TransientSeatError("Injected release_original failure")
    original_slot_sk = slot_sk_for(ctx["original_consultation_type_id"], _utc(ctx["original_datetime"]))
    slot = get_slot_by_key(ctx["doctor_id"], original_slot_sk)
    if not slot:
        raise TransientSeatError("Original slot is missing")
    try:
        hand_over_freed_seat(slot)
    except Exception as exc:
        raise TransientSeatError(str(exc)) from exc
    return {"original_released": True}


def revert_appointment(ctx: dict[str, Any]) -> dict[str, Any]:
    """Move the row back. Safe to retry: an already-reverted row counts as done."""
    if _move(ctx, forward=False, strict=False) == 1:
        record("CompensationPathEntries")
        return {"reverted": True}
    rows = execute_query(
        """SELECT 1 FROM appointments WHERE appointment_id = %s
           AND appointment_datetime = %s AND consultation_type_id = %s LIMIT 1""",
        (ctx["appointment_id"], _mysql(ctx["original_datetime"]), ctx["original_consultation_type_id"]),
    )
    if not rows:
        raise RuntimeError("Appointment is neither at the new nor the original time; cannot revert.")
    return {"reverted": True, "already": True}


def release_target(ctx: dict[str, Any]) -> dict[str, Any]:
    target = get_slot_by_key(ctx["target_doctor_id"], ctx["target_slot_sk"])
    if target:
        release_slot_seat(target)
    phase = ctx.get("phase")
    if phase == "after_revert":
        record("ReschedulesCompensated")
    elif phase == "after_move_failure":
        # The seat was claimed but the row never moved: also a compensation path.
        record("CompensationPathEntries")
    return {"target_released": bool(target)}


def publish_rescheduled(ctx: dict[str, Any]) -> dict[str, Any]:
    record("ReschedulesSucceeded")
    count = int(ctx["reschedule_count"]) + 1
    try:
        publish_appointment_notification(
            appointment_id=ctx["appointment_id"],
            event_type="APPOINTMENT_RESCHEDULED",
            patient_id=ctx["patient_id"],
            consultation_type_id=ctx["new_consultation_type_id"],
            appointment_datetime=_utc(ctx["new_datetime"]),
            message="The appointment was rescheduled to a new time.",
            event_key=f"{ctx['appointment_id']}#{count}",
        )
    except Exception:
        # The reschedule itself succeeded; never fail the saga over email.
        logger.exception("Reschedule event failed for %s.", ctx["appointment_id"])
    else:
        logger.info("Reschedule notification event published.")
    return {"published": True}


ACTIONS = {
    "claim_target": claim_target,
    "move_appointment": move_appointment,
    "release_original": release_original,
    "revert_appointment": revert_appointment,
    "release_target": release_target,
    "publish_rescheduled": publish_rescheduled,
}


@instrument
def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    action = str(event.get("action") or "")
    data = event.get("input") or {}
    logger.info("Reschedule action received.", extra={"action": action or "validate"})
    if action == "validate":
        result = validate(data)
        logger.info("Reschedule validation completed.")
        return result
    if action not in ACTIONS:
        logger.error("Unknown reschedule action.", extra={"action": action})
        raise ValueError(f"Unknown reschedule action: {action}")
    ctx = {**data, **(data.get("ctxValidate") or {}), "phase": event.get("phase")}
    result = ACTIONS[action](ctx)
    logger.info("Reschedule action completed.", extra={"action": action})
    return result
