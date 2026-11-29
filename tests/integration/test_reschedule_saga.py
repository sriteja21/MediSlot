"""Mandatory Test 3: the reschedule saga compensates a failure during release."""

import os

import boto3

from conftest import REGION, book, free_slots, new_patient, slot_counts, wait_for


def test_forced_release_failure_restores_original_appointment(slots_table):
    patient = new_patient()
    slot_a, slot_b = free_slots(patient, 2)

    # Arrange: the patient holds slot A.
    state, booking = book(patient, slot_a)
    assert state == "CONFIRMED", booking
    appointment_id = booking["appointment_id"]

    # Act: reschedule A -> B with an injected failure while releasing A.
    status, body = patient.call(
        "POST", f"/patients/me/appointments/{appointment_id}/reschedule",
        {"consultation_type_id": slot_b["consultation_type_id"],
         "appointment_datetime": slot_b["start_time"], "fail_at": "release_original"},
    )
    assert status == 202, body
    name = body["reschedule_id"]

    result = wait_for(lambda: (
        lambda r: r if r[1].get("status") not in (None, "PENDING") else None
    )(patient.call("GET", f"/patients/me/reschedules/{name}")), timeout=120)
    assert result[1]["status"] == "FAILED", result
    assert result[1]["error"] == "RescheduleCompensated", result

    # The patient still holds exactly one appointment, at slot A's time.
    _, dashboard = patient.call("GET", "/patients/me/dashboard")
    active = [a for a in dashboard["appointments"] if a["status"] in ("PENDING", "CONFIRMED")]
    assert len(active) == 1
    assert active[0]["id"] == appointment_id
    assert active[0]["slot_start_utc"].startswith(slot_a["start_time"].rstrip("Z")[:19])

    # Seat ledger: A still booked, B untouched.
    assert slot_counts(slots_table, slot_a) == (1, 0)
    assert slot_counts(slots_table, slot_b) == (0, 0)

    # The execution history shows the compensation branch.
    sfn = boto3.client("stepfunctions", region_name=REGION)
    machine = next(
        m["stateMachineArn"] for m in sfn.list_state_machines()["stateMachines"]
        if m["name"] == f"MediSlot-Reschedule-{os.environ.get('ENVIRONMENT', 'dev')}"
    )
    arn = machine.replace(":stateMachine:", ":execution:") + f":{name}"
    entered = {
        event["stateEnteredEventDetails"]["name"]
        for event in sfn.get_execution_history(executionArn=arn, maxResults=200)["events"]
        if "stateEnteredEventDetails" in event
    }
    assert {"RevertAppointment", "ReleaseTargetAfterRevert", "Compensated"} <= entered

    # Leave the slot free for the next run.
    patient.call("POST", f"/patients/me/appointments/{appointment_id}/cancel", {})
