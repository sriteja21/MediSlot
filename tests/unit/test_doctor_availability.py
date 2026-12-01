"""Doctor weekly-hours edge cases that used to surface as 500 errors."""

import importlib.util
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest import mock

import pytest

SRC = Path(__file__).resolve().parents[2] / "src"
_spec = importlib.util.spec_from_file_location("doctor_handler", SRC / "doctor" / "handler.py")
doctor = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(doctor)

MONDAY = 1


def _existing(start_hours: int, end_hours: int) -> dict:
    # PyMySQL returns MySQL TIME columns as timedelta, not strings.
    return {
        "id": "p1",
        "start_local_time": timedelta(hours=start_hours),
        "end_local_time": timedelta(hours=end_hours),
        "consultation_type_name": "Standard",
    }


def test_second_window_on_same_day_is_allowed():
    with mock.patch.object(doctor, "execute_query", return_value=[_existing(9, 13)]):
        assert doctor.find_overlapping_availability_pattern("d1", MONDAY, "15:00:00", "17:00:00") is None


def test_overlapping_window_is_found_not_crashed():
    with mock.patch.object(doctor, "execute_query", return_value=[_existing(9, 13)]):
        overlap = doctor.find_overlapping_availability_pattern("d1", MONDAY, "12:00:00", "14:00:00")
    assert overlap["start_local_time"] == "09:00:00"
    message = doctor.overlap_message(MONDAY, overlap)
    assert "Monday 09:00–13:00 (Standard)" in message


def test_touching_windows_do_not_overlap():
    with mock.patch.object(doctor, "execute_query", return_value=[_existing(9, 13)]):
        assert doctor.find_overlapping_availability_pattern("d1", MONDAY, "13:00:00", "15:00:00") is None


def test_create_overlap_returns_409_with_specific_message():
    with mock.patch.object(doctor, "execute_query", return_value=[_existing(9, 13)]):
        response = doctor.create_availability("d1", {
            "day_of_week": MONDAY, "start_local_time": "10:00", "end_local_time": "11:00",
            "consultation_type_id": "ct1",
        })
    assert response["statusCode"] == 409
    assert "Monday 09:00–13:00" in json.loads(response["body"])["error"]


def test_end_before_start_is_plain_language():
    with pytest.raises(ValueError, match="end time must be after the start time"):
        doctor.create_availability("d1", {
            "day_of_week": MONDAY, "start_local_time": "11:00", "end_local_time": "10:00",
            "consultation_type_id": "ct1",
        })


def test_unknown_appointment_view_is_rejected():
    with pytest.raises(ValueError):
        doctor.list_doctor_appointments("d1", {"view": "everything"})


def test_appointments_route_is_registered():
    assert doctor.parse_route("/dev/doctors/me/appointments") == ("/doctors/me/appointments", None)


def _blackout_transaction(appointments):
    connection = mock.MagicMock()
    cursor = mock.MagicMock()
    cursor.fetchall.side_effect = [[], appointments]
    cursor.rowcount = 1
    connection.cursor.return_value.__enter__.return_value = cursor
    transaction = mock.MagicMock()
    transaction.__enter__.return_value = connection
    transaction.__exit__.return_value = False
    return transaction, cursor


def _blackout_body(**overrides):
    return {
        "blackout_date": "2026-12-10",
        "reason": "Unavailable",
        **overrides,
    }


def test_create_blackout_asks_confirmation_when_bookings_overlap():
    appointment = {
        "appointment_id": "a1",
        "patient_id": "p1",
        "appointment_datetime": datetime(2026, 12, 10, 10, tzinfo=timezone.utc),
        "consultation_type_id": "ct1",
        "payment_id": None,
        "payment_status": None,
        "payment_amount": None,
    }
    transaction, cursor = _blackout_transaction([appointment])
    with mock.patch.object(doctor, "execute_query", return_value=[{"timezone": "UTC"}]), \
         mock.patch.object(doctor, "ZoneInfo", return_value=timezone.utc), \
         mock.patch.object(doctor, "database_transaction", return_value=transaction):
        response = doctor.create_blackout("d1", _blackout_body())

    body = json.loads(response["body"])
    assert response["statusCode"] == 409
    assert body["code"] == "appointments_require_confirmation"
    assert body["appointment_count"] == 1
    assert not any("INSERT INTO blackout_dates" in call.args[0] for call in cursor.execute.call_args_list)


def test_confirmed_blackout_cancels_bookings_and_refunds_successful_payments():
    paid_appointment = {
        "appointment_id": "a1",
        "patient_id": "p1",
        "appointment_datetime": datetime(2026, 12, 10, 10, tzinfo=timezone.utc),
        "consultation_type_id": "ct1",
        "payment_id": "pay1",
        "payment_status": "SUCCESS",
        "payment_amount": Decimal("125.50"),
    }
    unpaid_appointment = {
        "appointment_id": "a2",
        "patient_id": "p2",
        "appointment_datetime": datetime(2026, 12, 10, 11, tzinfo=timezone.utc),
        "consultation_type_id": "ct1",
        "payment_id": "pay2",
        "payment_status": "INITIATED",
        "payment_amount": Decimal("80.00"),
    }
    transaction, cursor = _blackout_transaction([paid_appointment, unpaid_appointment])
    with mock.patch.object(doctor, "execute_query", return_value=[{"timezone": "UTC"}]), \
         mock.patch.object(doctor, "ZoneInfo", return_value=timezone.utc), \
         mock.patch.object(doctor, "database_transaction", return_value=transaction), \
         mock.patch.object(doctor, "get_slot_by_id", return_value={"slot_id": "ct1#1"}), \
         mock.patch.object(doctor, "hand_over_freed_seat") as hand_over, \
         mock.patch.object(doctor, "publish_appointment_notification") as notify, \
         mock.patch.object(doctor, "trigger_slot_materialisation"):
        response = doctor.create_blackout(
            "d1",
            _blackout_body(confirm_cancel_appointments=True),
        )

    body = json.loads(response["body"])
    assert response["statusCode"] == 201
    assert body["appointments_cancelled"] == 2
    assert body["refund_amount"] == 125.5
    assert body["seat_handover_failures"] == 0
    statements = [call.args[0] for call in cursor.execute.call_args_list]
    assert sum("UPDATE appointments" in statement for statement in statements) == 2
    assert sum("INSERT INTO refunds" in statement for statement in statements) == 1
    assert sum("INSERT INTO blackout_dates" in statement for statement in statements) == 1
    assert hand_over.call_count == 2
    assert notify.call_count == 2


def test_completed_and_no_show_visits_are_counted():
    appointment_spec = importlib.util.spec_from_file_location("appointment_handler", SRC / "appointment" / "handler.py")
    appointment = importlib.util.module_from_spec(appointment_spec)
    appointment_spec.loader.exec_module(appointment)
    from datetime import datetime, timezone
    past = {"appointment_id": "a1", "patient_id": "p1", "consultation_type_id": "ct", "payment_id": None,
            "fee_amount": 0, "appointment_status": "CONFIRMED",
            "appointment_datetime": datetime(2020, 1, 1, tzinfo=timezone.utc)}
    policy = {"tiers": [{"minimum_hours": 0, "refund_percent": 0, "inclusive": True}], "no_show_refund_percent": 0}
    with mock.patch.object(appointment, "_load_appointment", return_value=dict(past)), \
         mock.patch.object(appointment, "_close_appointment"), \
         mock.patch.object(appointment, "load_refund_policy", return_value=policy), \
         mock.patch.object(appointment, "_notify"), \
         mock.patch.object(appointment, "record") as metric:
        appointment.complete_appointment("a1", "d1")
        appointment.mark_no_show("a1", "d1")
    names = [call.args[0] for call in metric.call_args_list]
    assert names.count("AppointmentsCompleted") == 1
    assert names.count("NoShows") == 1
