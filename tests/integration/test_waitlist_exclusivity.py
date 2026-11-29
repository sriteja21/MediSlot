"""Mandatory Test 4: one freed seat produces exactly one live waitlist offer."""

import json
import os
import time

import boto3
from boto3.dynamodb.conditions import Key

from conftest import ENVIRONMENT, REGION, book, free_slots, new_patient, slot_counts, wait_for


def _live_offers(offers_table, slot_id: str) -> list[dict]:
    items = offers_table.query(
        KeyConditionExpression=Key("slot_ref").eq(slot_id), ConsistentRead=True,
    )["Items"]
    return [o for o in items if o.get("status") == "OPEN" and o.get("live_shard")]


def _patient_id(api) -> str:
    _, body = api.call("GET", "/patients/me")
    return body["patient"]["id"]


def test_one_freed_seat_gives_one_live_offer(slots_table, offers_table):
    p0, p1, p2, p3, p4 = (new_patient() for _ in range(5))
    (slot,) = free_slots(p0, 1)
    slot_id = slot["slot_id"]

    # Arrange: P0 fills the capacity-1 slot; P1, P2, P3 join its waitlist in order.
    state, booking = book(p0, slot)
    assert state == "CONFIRMED", booking
    for patient in (p1, p2, p3):
        status, body = patient.call("POST", "/patients/me/waitlists", {"slot_id": slot_id})
        assert status == 201, body
        time.sleep(1)  # distinct joined_at ordering

    # Act: P0 cancels, freeing the seat.
    status, body = p0.call("POST", f"/patients/me/appointments/{booking['appointment_id']}/cancel", {})
    assert status == 200, body

    offers = wait_for(lambda: _live_offers(offers_table, slot_id))
    assert len(offers) == 1
    assert offers[0]["patient_id"] == _patient_id(p1)
    assert slot_counts(slots_table, slot) == (0, 1)
    _, p2_lists = p2.call("GET", "/patients/me/waitlists")
    assert any(w["slot_ref"] == slot_id for w in p2_lists["waitlists"])
    assert not p2_lists["offers"]

    # The held seat cannot be booked by anyone else.
    state, _ = book(p4, slot)
    assert state == "DECLINED"

    # Duplicate SlotSeatFreed events change nothing.
    events = boto3.client("events", region_name=REGION)
    for _ in range(2):
        events.put_events(Entries=[{
            "EventBusName": f"MediSlot-Events-{ENVIRONMENT}",
            "Source": "medislot.waitlist",
            "DetailType": "SlotSeatFreed",
            "Detail": json.dumps({"slot_id": slot_id, "seat_held": True}),
        }])
    time.sleep(20)
    assert len(_live_offers(offers_table, slot_id)) == 1
    assert slot_counts(slots_table, slot) == (0, 1)

    # Expiry passes the same held seat to P2.
    first = offers[0]
    offers_table.update_item(
        Key={"slot_ref": slot_id, "patient_id": first["patient_id"]},
        UpdateExpression="SET expires_at = :past",
        ExpressionAttributeValues={":past": int(time.time()) - 1},
    )
    boto3.client("lambda", region_name=REGION).invoke(
        FunctionName=f"MediSlot-WaitlistSweeper-{os.environ.get('ENVIRONMENT', 'dev')}",
    )
    p2_id = _patient_id(p2)
    second = wait_for(lambda: [o for o in _live_offers(offers_table, slot_id) if o["patient_id"] == p2_id])
    assert len(_live_offers(offers_table, slot_id)) == 1
    expired = offers_table.get_item(Key={"slot_ref": slot_id, "patient_id": first["patient_id"]})["Item"]
    assert expired["status"] == "EXPIRED"
    assert slot_counts(slots_table, slot) == (0, 1)

    # P2 accepts: the hold becomes a booking.
    status, body = p2.call("POST", f"/patients/me/waitlist-offers/{second[0]['offer_id']}/accept", {})
    assert status == 201, body
    assert slot_counts(slots_table, slot) == (1, 0)

    # Clean up so the slot is reusable next run.
    p3.call("DELETE", "/patients/me/waitlists", {"slot_id": slot_id})
    p2.call("POST", f"/patients/me/appointments/{body['appointment_id']}/cancel", {})
