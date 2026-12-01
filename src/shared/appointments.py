"""Shared RDS writes for confirmed appointments and their payment ledger rows."""

from typing import Any


def create_confirmed_appointment(
    cursor: Any,
    *,
    appointment_id: str,
    patient_id: str,
    doctor_id: str,
    consultation_type_id: str,
    appointment_datetime: str,
) -> None:
    cursor.execute(
        """INSERT INTO appointments
           (appointment_id, patient_id, doctor_id, consultation_type_id,
            appointment_datetime, appointment_status)
           VALUES (%s, %s, %s, %s, %s, 'CONFIRMED')""",
        (appointment_id, patient_id, doctor_id, consultation_type_id, appointment_datetime),
    )


def ensure_prepaid_payment(
    cursor: Any,
    *,
    payment_id: str,
    appointment_id: str,
    fee: Any,
) -> None:
    if fee <= 0:
        return
    cursor.execute(
        """INSERT INTO payments
           (payment_id, appointment_id, amount, payment_status, payment_method)
           VALUES (%s, %s, %s, 'SUCCESS', 'PREPAID')
           ON DUPLICATE KEY UPDATE payment_id = payment_id""",
        (payment_id, appointment_id, fee),
    )
