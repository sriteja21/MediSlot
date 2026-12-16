import logging
import uuid
from datetime import datetime, timezone
from typing import Any

from shared.refunds import calculate_refund, load_refund_policy
from shared.database import database_transaction, execute_query, execute_write
from shared.notifications import publish_appointment_notification
from shared.observability import instrument, record

logger = logging.getLogger(__name__)
BATCH_SIZE = 200
NO_SHOW_GRACE_MINUTES = 30

WINDOWS = [
    ("REMINDER_24H", "reminder_24h_sent_at",
     "appointment_datetime <= UTC_TIMESTAMP(3) + INTERVAL 24 HOUR "
     "AND appointment_datetime > UTC_TIMESTAMP(3) + INTERVAL 2 HOUR "
     "AND created_at <= appointment_datetime - INTERVAL 24 HOUR"),
    ("REMINDER_2H", "reminder_2h_sent_at",
     "appointment_datetime <= UTC_TIMESTAMP(3) + INTERVAL 2 HOUR "
     "AND appointment_datetime > UTC_TIMESTAMP(3)"),
]


def _send_reminders(
    event_type: str,
    column: str,
    window_sql: str,
) -> tuple[int, list[str]]:
    rows = execute_query(
        f"""SELECT appointment_id, patient_id, consultation_type_id, appointment_datetime
            FROM appointments
            WHERE appointment_status = 'CONFIRMED'
              AND {column} IS NULL
              AND {window_sql}
            ORDER BY appointment_datetime LIMIT %s""",
        (BATCH_SIZE,),
    )
    logger.info("Reminder appointments loaded.", extra={"event_type": event_type, "row_count": len(rows)})
    sent = 0
    failures: list[str] = []
    for row in rows:
        try:
            start = row["appointment_datetime"]
            if getattr(start, "tzinfo", None) is None:
                start = start.replace(tzinfo=timezone.utc)
            publish_appointment_notification(
                appointment_id=row["appointment_id"],
                event_type=event_type,
                patient_id=row["patient_id"],
                consultation_type_id=row["consultation_type_id"],
                appointment_datetime=start,
                message="Reminder: you have an upcoming appointment.",
                patient_only=True,
            )
            execute_write(
                f"UPDATE appointments SET {column} = UTC_TIMESTAMP(3) "
                f"WHERE appointment_id = %s AND {column} IS NULL",
                (row["appointment_id"],),
            )
            sent += 1
        except Exception:
            failures.append(str(row.get("appointment_id", "unknown")))
            logger.exception("Reminder failed for %s.", row["appointment_id"])
    logger.info(
        "Reminder batch completed.",
        extra={"event_type": event_type, "sent_count": sent, "failed_count": len(failures)},
    )
    return sent, failures


def _mark_no_shows() -> tuple[int, list[str]]:
    """Close CONFIRMED appointments that ended without the doctor closing them."""
    rows = execute_query(
                """SELECT a.appointment_id, a.patient_id, a.consultation_type_id, a.appointment_datetime,
                  p.payment_id, COALESCE(p.amount, ct.fee) AS fee_amount
           FROM appointments a
           JOIN consultation_types ct ON ct.consultation_type_id = a.consultation_type_id
                     JOIN consultation_catalog catalog ON catalog.consultation_type_id = ct.catalog_type_id
           LEFT JOIN payments p ON p.appointment_id = a.appointment_id
           WHERE a.appointment_status = 'CONFIRMED'
                         AND DATE_ADD(a.appointment_datetime, INTERVAL catalog.duration_minutes MINUTE)
                                 < UTC_TIMESTAMP(3) - INTERVAL %s MINUTE
           ORDER BY a.appointment_datetime LIMIT %s""",
        (NO_SHOW_GRACE_MINUTES, BATCH_SIZE),
    )
    logger.info("No-show candidates loaded.", extra={"row_count": len(rows)})
    policy = load_refund_policy() if rows else None
    changed = 0
    failures: list[str] = []
    for row in rows:
        start = row["appointment_datetime"].replace(tzinfo=timezone.utc)
        try:
            refund = calculate_refund(row["fee_amount"], start, datetime.now(timezone.utc),
                                      cancellation_by="no_show", policy=policy)
            with database_transaction() as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "UPDATE appointments SET appointment_status = 'NO_SHOW' "
                        "WHERE appointment_id = %s AND appointment_status = 'CONFIRMED'",
                        (row["appointment_id"],),
                    )
                    if cursor.rowcount != 1:
                        continue  # closed by the doctor meanwhile
                    if row["payment_id"] and refund["refund_amount"] > 0:
                        cursor.execute(
                            "INSERT INTO refunds (refund_id, payment_id, refund_amount, refund_status) "
                            "VALUES (%s, %s, %s, 'PENDING')",
                            (str(uuid.uuid4()), row["payment_id"], refund["refund_amount"]),
                        )
            changed += 1
            tier = "FULL_REFUND" if refund["refund_percent"] >= 100 else "NO_REFUND" if refund["refund_percent"] <= 0 else "PARTIAL_REFUND"
            record("CancellationsByTier", Tier=tier, Initiator="no_show")
            record("NoShows")
            if row["payment_id"] and float(refund["refund_amount"]) > 0:
                record("RefundAmountTotal", float(refund["refund_amount"]), "None")
            publish_appointment_notification(
                appointment_id=row["appointment_id"],
                event_type="NO_SHOW",
                patient_id=row["patient_id"],
                consultation_type_id=row["consultation_type_id"],
                appointment_datetime=start,
                message="Your appointment was marked as missed.",
            )
        except Exception:
            failures.append(str(row.get("appointment_id", "unknown")))
            logger.exception("No-show update failed for %s.", row["appointment_id"])
    logger.info(
        "No-show batch completed.",
        extra={"marked_count": changed, "failed_count": len(failures)},
    )
    return changed, failures


@instrument
def lambda_handler(event: dict[str, Any] | None, context: Any = None) -> dict[str, Any]:
    logger.info("Reminder and no-show run started.")
    reminders = 0
    no_shows = 0
    failures: list[str] = []
    for event_type, column, window in WINDOWS:
        try:
            count, row_failures = _send_reminders(event_type, column, window)
            reminders += count
            failures.extend(f"{event_type}:{appointment_id}" for appointment_id in row_failures)
        except Exception as exc:
            logger.exception("Reminder phase %s failed.", event_type)
            failures.append(f"{event_type}:phase:{exc}")
    try:
        no_shows, row_failures = _mark_no_shows()
        failures.extend(f"NO_SHOW:{appointment_id}" for appointment_id in row_failures)
    except Exception as exc:
        logger.exception("No-show phase failed.")
        failures.append(f"NO_SHOW:phase:{exc}")
    if failures:
        logger.error(
            "Reminder and no-show run completed with failures.",
            extra={"reminder_count": reminders, "no_show_count": no_shows, "failure_count": len(failures)},
        )
        raise RuntimeError(
            f"Reminder/no-show run completed with {len(failures)} failure(s)."
        )
    logger.info(
        "Reminder and no-show run completed.",
        extra={"reminder_count": reminders, "no_show_count": no_shows},
    )
    return {"reminders_sent": reminders, "no_shows_marked": no_shows}
