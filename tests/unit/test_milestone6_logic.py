"""Unit tests for the Milestone 6 logic that runs without AWS."""

import importlib.util
import json
from pathlib import Path
from unittest import mock

import pytest

SRC = Path(__file__).resolve().parents[2] / "src"


def _load(name: str, relative: str):
    spec = importlib.util.spec_from_file_location(name, SRC / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


dispatcher = _load("dispatcher_handler", "notification_dispatcher/handler.py")
reschedule = _load("reschedule_handler", "reschedule/handler.py")
promoter = _load("promoter_handler", "waitlist_promoter/handler.py")
patient_waitlist = _load("patient_waitlist_actions", "patient/waitlist_actions.py")
import shared.waitlist as waitlist  # noqa: E402


def _record(detail_type: str, recipients: list[dict]) -> dict:
    return {"messageId": "m1", "body": json.dumps({
        "detail-type": detail_type,
        "detail": {"event_key": "appt-1", "message": "Hi", "doctor_name": "Dr A",
                   "appointment_datetime": "2026-12-01T10:00:00+00:00", "recipients": recipients},
    })}


def test_dispatcher_builds_one_notification_per_recipient():
    notes = dispatcher._notifications_from_record(_record("AppointmentBooked", [
        {"user_id": "p1", "email": "p@x", "role": "patient"},
        {"user_id": "d1", "email": "d@x", "role": "doctor"},
    ]))
    assert [n["notification_id"] for n in notes] == ["appt-1#AppointmentBooked#p1", "appt-1#AppointmentBooked#d1"]
    assert notes[0]["subject"] == "MediSlot | Appointment confirmed"
    assert notes[0]["message"].startswith("Hello there,\n\nHi")
    assert "APPOINTMENT DETAILS" in notes[0]["message"]
    assert not notes[0]["message"].startswith("{")


def test_dispatcher_skips_already_published_rows():
    with mock.patch.object(dispatcher, "_persist_pending", return_value={"status": "PUBLISHED"}), \
         mock.patch.object(dispatcher, "_publish_email") as publish:
        result = dispatcher.lambda_handler({"Records": [_record("AppointmentBooked", [
            {"user_id": "p1", "email": "p@x", "role": "patient"}])]}, None)
    publish.assert_not_called()
    assert result == {"batchItemFailures": []}


def test_dispatcher_publishes_to_sns_with_user_filter(monkeypatch):
    monkeypatch.setenv("SNS_NOTIFICATION_TOPIC_ARN", "arn:aws:sns:ap-south-1:123456789012:MediSlot")
    client = mock.Mock()
    with mock.patch.object(dispatcher, "_sns_client", return_value=client):
        dispatcher._publish_email({
            "recipient_user_id": "patient-1",
            "subject": "MediSlot | Appointment confirmed",
            "message": "Hello Alex,\n\nYour appointment is confirmed.",
        })
    client.publish.assert_called_once_with(
        TopicArn="arn:aws:sns:ap-south-1:123456789012:MediSlot",
        Subject="MediSlot | Appointment confirmed",
        Message="Hello Alex,\n\nYour appointment is confirmed.",
        MessageAttributes={
            "user_id": {"DataType": "String", "StringValue": "patient-1"},
        },
    )


def test_dispatcher_retries_sns_publish_failures():
    from botocore.exceptions import ClientError
    denied = ClientError({"Error": {"Code": "AuthorizationError"}}, "Publish")
    with mock.patch.object(dispatcher, "_persist_pending", return_value={"status": "PENDING"}), \
         mock.patch.object(dispatcher, "_publish_email", side_effect=denied), \
         mock.patch.object(dispatcher, "_set_status") as set_status:
        result = dispatcher.lambda_handler({"Records": [_record("AppointmentBooked", [
            {"user_id": "p1", "email": "p@x", "role": "patient"}])]}, None)
    assert set_status.call_args[0][1] == "FAILED"
    assert result == {"batchItemFailures": [{"itemIdentifier": "m1"}]}


def test_dispatcher_retries_temporary_failures():
    from botocore.exceptions import ClientError
    throttled = ClientError({"Error": {"Code": "Throttling"}}, "Publish")
    with mock.patch.object(dispatcher, "_persist_pending", return_value={"status": "PENDING"}), \
         mock.patch.object(dispatcher, "_publish_email", side_effect=throttled), \
         mock.patch.object(dispatcher, "_set_status"):
        result = dispatcher.lambda_handler({"Records": [_record("AppointmentBooked", [
            {"user_id": "p1", "email": "p@x", "role": "patient"}])]}, None)
    assert result == {"batchItemFailures": [{"itemIdentifier": "m1"}]}


def test_reschedule_steps_receive_validate_context():
    seen = {}
    with mock.patch.dict(reschedule.ACTIONS, {"claim_target": lambda ctx: seen.update(ctx) or {"ok": True}}):
        reschedule.lambda_handler({"action": "claim_target", "input": {
            "appointment_id": "a1", "ctxValidate": {"target_slot_id": "ct#1"}}}, None)
    assert seen["appointment_id"] == "a1" and seen["target_slot_id"] == "ct#1"


def test_fault_injection_only_when_enabled(monkeypatch):
    ctx = {"fail_at": "release_original", "original_consultation_type_id": "ct",
           "original_datetime": "2026-12-01T10:00:00+00:00"}
    monkeypatch.setenv("ENABLE_FAULT_INJECTION", "true")
    with pytest.raises(reschedule.TransientSeatError):
        reschedule.release_original(ctx)
    monkeypatch.setenv("ENABLE_FAULT_INJECTION", "false")
    with mock.patch.object(reschedule, "get_slot_by_id", return_value={"slot_id": "ct#1"}), \
         mock.patch.object(reschedule, "hand_over_freed_seat") as hand_over:
        assert reschedule.release_original(ctx) == {"original_released": True}
    hand_over.assert_called_once()


def test_duplicate_seat_freed_event_creates_no_second_offer():
    slot = {"slot_id": "ct#1", "held_count": 1}
    with mock.patch.object(promoter, "_live_offer_count", return_value=1), \
         mock.patch.object(promoter, "query_all_items") as queue:
        assert promoter.promote_waitlist(slot, seat_already_held=True) is None
    queue.assert_not_called()


def test_hand_over_releases_when_nobody_waits():
    with mock.patch.object(waitlist, "has_waiters", return_value=False), \
         mock.patch.object(waitlist, "release_slot_seat") as release, \
         mock.patch.object(waitlist, "convert_booked_seat_to_hold") as hold:
        waitlist.hand_over_freed_seat({"slot_id": "ct#1"})
    release.assert_called_once()
    hold.assert_not_called()


def test_hand_over_never_strands_a_hold_when_publish_fails():
    with mock.patch.object(waitlist, "has_waiters", return_value=True), \
         mock.patch.object(waitlist, "convert_booked_seat_to_hold"), \
         mock.patch.object(waitlist, "publish_domain_event", side_effect=RuntimeError("down")), \
         mock.patch.object(waitlist, "release_slot_seat") as release:
        waitlist.hand_over_freed_seat({"slot_id": "ct#1"})  # must not raise
    release.assert_called_once_with({"slot_id": "ct#1"}, held=True)


def test_patient_cannot_wait_for_a_slot_they_booked():
    full_slot = {"slot_id": "ct#1", "start_time": "2026-12-04T05:30:00Z", "consultation_type_id": "ct",
                 "capacity": 1, "booked_count": 1, "held_count": 0, "is_active": True}
    with mock.patch.object(patient_waitlist, "get_slot_by_id", return_value=full_slot), \
         mock.patch.object(patient_waitlist, "slot_availability_state", return_value="full"), \
         mock.patch.object(patient_waitlist, "patient_holds_slot", return_value=True), \
         mock.patch.object(patient_waitlist, "waitlist_table") as table:
        status, body = patient_waitlist.join_waitlist("p1", "ct#1")
    assert status == 409
    assert "already booked" in body["message"]
    table.assert_not_called()


def test_promoter_skips_a_waiter_who_already_holds_the_slot():
    slot = {"slot_id": "ct#1", "start_time": "2026-12-04T05:30:00Z", "consultation_type_id": "ct", "held_count": 1}
    queue = [{"patient_id": "p1", "expires_at": 9999999999}]
    with mock.patch.object(promoter, "_live_offer_count", return_value=0), \
         mock.patch.object(promoter, "query_all_items", return_value=queue), \
         mock.patch.object(promoter, "patient_contact", return_value={"user_id": "p1", "email": "a@b"}), \
         mock.patch.object(promoter, "patient_holds_slot", return_value=True), \
         mock.patch.object(promoter, "waitlist_table") as table, \
         mock.patch.object(promoter, "waitlist_offer_table") as offers, \
         mock.patch.object(promoter, "release_slot_seat") as release:
        assert promoter.promote_waitlist(slot, seat_already_held=True) is None
    offers.return_value.put_item.assert_not_called()
    table.return_value.delete_item.assert_called_once()
    release.assert_called_once_with(slot, held=True)


def test_revert_is_safe_to_retry_and_counts_once():
    ctx = {"appointment_id": "a1", "original_datetime": "2026-12-04T05:30:00+00:00",
           "original_consultation_type_id": "ct", "new_datetime": "2026-12-05T05:30:00+00:00",
           "new_consultation_type_id": "ct"}
    with mock.patch.object(reschedule, "_move", return_value=1), \
         mock.patch.object(reschedule, "record") as metric:
        assert reschedule.revert_appointment(ctx) == {"reverted": True}
    metric.assert_called_once_with("CompensationPathEntries")
    # Retry after the first attempt already committed: no error, no second count.
    with mock.patch.object(reschedule, "_move", return_value=0), \
         mock.patch.object(reschedule, "execute_query", return_value=[{"1": 1}]), \
         mock.patch.object(reschedule, "record") as metric:
        assert reschedule.revert_appointment(ctx)["already"] is True
    metric.assert_not_called()


def test_release_target_phase_metrics():
    with mock.patch.object(reschedule, "get_slot_by_id", return_value={"slot_id": "ct#1"}), \
         mock.patch.object(reschedule, "release_slot_seat"), \
         mock.patch.object(reschedule, "record") as metric:
        reschedule.release_target({"target_slot_id": "ct#1", "phase": "after_revert"})
        reschedule.release_target({"target_slot_id": "ct#1", "phase": "after_move_failure"})
        reschedule.release_target({"target_slot_id": "ct#1", "phase": None})
    assert [call.args[0] for call in metric.call_args_list] == ["ReschedulesCompensated", "CompensationPathEntries"]


def test_seat_handed_to_waitlist_counts_as_held():
    with mock.patch.object(waitlist, "has_waiters", return_value=True), \
         mock.patch.object(waitlist, "convert_booked_seat_to_hold"), \
         mock.patch.object(waitlist, "publish_domain_event"), \
         mock.patch.object(waitlist, "record") as metric:
        waitlist.hand_over_freed_seat({"slot_id": "ct#1"})
    metric.assert_called_once_with("SeatsHeld")


def test_released_seat_is_not_counted_as_held():
    with mock.patch.object(waitlist, "has_waiters", return_value=False), \
         mock.patch.object(waitlist, "release_slot_seat"), \
         mock.patch.object(waitlist, "record") as metric:
        waitlist.hand_over_freed_seat({"slot_id": "ct#1"})
    metric.assert_not_called()
