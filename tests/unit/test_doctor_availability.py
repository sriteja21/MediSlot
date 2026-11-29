"""Doctor weekly-hours edge cases that used to surface as 500 errors."""

import importlib.util
import json
from datetime import timedelta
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
