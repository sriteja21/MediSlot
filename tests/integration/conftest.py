"""Shared helpers for the deployed-stack integration tests (Mandatory Tests 3 and 4).

Required environment (CI sets these from stack outputs and secrets):
  MEDISLOT_API_URL                 base URL including the stage, e.g. https://.../dev
  ENVIRONMENT                      dev or test (the stack must run with EnableFaultInjection=true)
  MEDISLOT_TEST_DOCTOR_ID          a verified doctor seeded for tests
  MEDISLOT_TEST_CONSULTATION_TYPE  that doctor's consultation type with capacity 1
                                   and availability more than 6 hours ahead
AWS credentials with read access to the Slots and WaitlistOffer tables, Step
Functions, and permission to invoke the waitlist sweeper.
"""

import json
import os
import time
import urllib.error
import urllib.request
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any

import boto3
import pytest

REQUIRED = ("MEDISLOT_API_URL", "MEDISLOT_TEST_DOCTOR_ID", "MEDISLOT_TEST_CONSULTATION_TYPE")
ENVIRONMENT = os.environ.get("ENVIRONMENT", "dev")
REGION = os.environ.get("AWS_REGION", "ap-south-1")


def pytest_collection_modifyitems(config, items):
    missing = [name for name in REQUIRED if not os.environ.get(name)]
    if missing:
        skip = pytest.mark.skip(reason=f"Deployed stack not configured: missing {', '.join(missing)}")
        for item in items:
            if "integration" in item.path.parts:
                item.add_marker(skip)


class Api:
    def __init__(self, token: str | None = None):
        self.base = os.environ["MEDISLOT_API_URL"].rstrip("/")
        self.token = token

    def call(self, method: str, path: str, body: Any = None, headers: dict | None = None) -> tuple[int, dict]:
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.base + path, data=data, method=method)
        request.add_header("Content-Type", "application/json")
        if self.token:
            request.add_header("Authorization", f"Bearer {self.token}")
        for key, value in (headers or {}).items():
            request.add_header(key, value)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.status, json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}")


def new_patient() -> Api:
    """Register a fresh patient (unverified email is fine: SES marks it UNDELIVERABLE)."""
    email = f"it-{uuid.uuid4().hex[:12]}@example.com"
    password = f"It-{uuid.uuid4().hex}!9a"
    status, body = Api().call("POST", "/auth/patients/register", {
        "email": email, "password": password, "full_name": "Integration Patient",
        "date_of_birth": "1990-01-01", "gender": "OTHER", "phone": "+919800000000",
        "emergency_contact_name": "Contact", "emergency_contact_phone": "+919800000001",
    })
    assert status in (200, 201), body
    status, body = Api().call("POST", "/auth/patients/login", {"email": email, "password": password})
    assert status == 200, body
    return Api(body["access_token"])


def free_slots(patient: Api, count: int, min_hours_ahead: int = 8) -> list[dict]:
    """Return `count` fully free capacity-1 slots of the test consultation type."""
    start = date.today()
    status, body = patient.call(
        "GET",
        f"/slots?doctor_id={os.environ['MEDISLOT_TEST_DOCTOR_ID']}"
        f"&consultation_type_id={os.environ['MEDISLOT_TEST_CONSULTATION_TYPE']}"
        f"&from={start}&to={start + timedelta(days=27)}",
    )
    assert status == 200, body
    earliest = datetime.now(timezone.utc) + timedelta(hours=min_hours_ahead)
    slots = [
        slot for slot in body.get("slots", [])
        if int(slot.get("capacity") or 0) == 1 and int(slot.get("free_seats") or 0) == 1
        and datetime.fromisoformat(slot["start_time"].replace("Z", "+00:00")) > earliest
    ]
    if len(slots) < count:
        pytest.skip(f"Need {count} free capacity-1 slots; found {len(slots)}.")
    return slots[:count]


def book(patient: Api, slot: dict) -> tuple[str, dict]:
    """Submit a booking and poll until it is CONFIRMED or DECLINED."""
    status, body = patient.call(
        "POST", "/patients/me/appointments",
        {"consultation_type_id": slot["consultation_type_id"], "appointment_datetime": slot["start_time"]},
        {"Idempotency-Key": uuid.uuid4().hex},
    )
    if status == 409 and body.get("status") == "DECLINED":
        return "DECLINED", body
    assert status in (200, 202), body
    request_id = body["request_id"]
    for _ in range(60):
        _, result = patient.call("GET", f"/patients/me/booking-requests/{request_id}")
        state = result.get("booking_request", {}).get("status")
        if state in ("CONFIRMED", "DECLINED"):
            return state, result["booking_request"]
        time.sleep(2)
    raise AssertionError("Booking request never finished.")


def wait_for(check, timeout: int = 90, interval: float = 3):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = check()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError("Condition was not met in time.")


def _table(export_name: str):
    exports = boto3.client("cloudformation", region_name=REGION).list_exports()["Exports"]
    name = next(e["Value"] for e in exports if e["Name"] == f"{export_name}-{ENVIRONMENT}")
    return boto3.resource("dynamodb", region_name=REGION).Table(name)


@pytest.fixture(scope="session")
def slots_table():
    return _table("MediSlot-SlotsV2TableName")


@pytest.fixture(scope="session")
def offers_table():
    return _table("MediSlot-WaitlistOfferTableName")


def slot_counts(slots_table, slot: dict) -> tuple[int, int]:
    item = slots_table.get_item(
        Key={"doctor_id": slot["doctor_id"], "slot_sk": slot["slot_sk"]}, ConsistentRead=True,
    )["Item"]
    return int(item.get("booked_count") or 0), int(item.get("held_count") or 0)
