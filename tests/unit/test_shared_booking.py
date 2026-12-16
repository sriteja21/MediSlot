from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from shared.refunds import calculate_refund
from shared.slots import slot_sk_for

POLICY = {
    "tiers": [
        {"minimum_hours": 48, "refund_percent": 100, "inclusive": False, "name": "more_than_48_hours"},
        {"minimum_hours": 24, "refund_percent": 75, "inclusive": False, "name": "24_to_48_hours"},
        {"minimum_hours": 6, "refund_percent": 50, "inclusive": False, "name": "6_to_24_hours"},
        {"minimum_hours": 0, "refund_percent": 0, "inclusive": True, "name": "less_than_6_hours"},
    ],
    "doctor_refund_percent": 100,
    "no_show_refund_percent": 0,
}
START = datetime(2026, 12, 10, 10, tzinfo=timezone.utc)


@pytest.mark.parametrize(("hours_before", "percent"), [
    (72, 100), (48, 75), (30, 75), (24, 50), (7, 50), (6, 0), (1, 0),
])
def test_patient_tiers_use_strict_upper_cutoffs(hours_before, percent):
    result = calculate_refund(800, START, START - timedelta(hours=hours_before),
                              cancellation_by="patient", policy=POLICY)
    assert result["refund_percent"] == percent
    assert result["refund_amount"] == Decimal(800 * percent / 100).quantize(Decimal("0.01"))


def test_zero_percent_tier_returns_zero_amount():
    # Step 1a: callers must skip the refunds row when this is 0 (CHECK refund_amount > 0).
    result = calculate_refund(500, START, START - timedelta(hours=2), cancellation_by="patient", policy=POLICY)
    assert result["refund_amount"] == 0


def test_doctor_cancel_and_no_show():
    assert calculate_refund(500, START, START, cancellation_by="doctor", policy=POLICY)["refund_percent"] == 100
    assert calculate_refund(500, START, START, cancellation_by="no_show", policy=POLICY)["refund_amount"] == 0


def test_free_consultation_refund_is_zero():
    assert calculate_refund(0, START, START - timedelta(days=5), cancellation_by="patient", policy=POLICY)["refund_amount"] == 0


def test_slot_sk_derivation_is_timezone_safe():
    naive = datetime(2026, 12, 1, 10, 30)
    aware = naive.replace(tzinfo=timezone.utc)
    assert slot_sk_for("ct-1", naive) == slot_sk_for("ct-1", aware) == f"{int(aware.timestamp())}#ct-1"
