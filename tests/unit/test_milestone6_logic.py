"""Unit tests for the Milestone 6 logic that runs without AWS."""

import importlib.util
import json
from pathlib import Path
import sys
from datetime import datetime, timedelta, timezone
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
appointment = _load("appointment_handler", "appointment/handler.py")
reminder = _load("reminder_handler", "reminder/handler.py")
patient_waitlist = _load("patient_waitlist_actions", "patient/waitlist_actions.py")
slot_materialiser = _load("slot_materialiser_handler", "slot_materialiser/handler.py")
with mock.patch.dict(sys.modules, {"bcrypt": mock.MagicMock(), "jwt": mock.MagicMock()}):
    auth = _load("auth_handler", "auth/handler.py")
import shared.slots as slots  # noqa: E402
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


def test_auth_subscription_updates_filter_for_existing_subscription(monkeypatch):
    # An older subscription without a filter would receive every user's emails.
    monkeypatch.setenv("SNS_NOTIFICATION_TOPIC_ARN", "arn:aws:sns:ap-south-1:123456789012:MediSlot")
    sub = "arn:aws:sns:ap-south-1:123456789012:MediSlot:sub-1"
    client = mock.Mock()
    client.get_paginator.return_value.paginate.return_value = [{"Subscriptions": [
        {"Protocol": "email", "Endpoint": "Patient@example.com", "SubscriptionArn": sub},
        {"Protocol": "email", "Endpoint": "other@example.com", "SubscriptionArn": sub + "-other"},
    ]}]
    with mock.patch.object(auth.boto3, "client", return_value=client):
        auth._subscribe_email_notifications("patient-1", "patient@example.com")
    client.subscribe.assert_not_called()
    assert [call.kwargs for call in client.set_subscription_attributes.call_args_list] == [
        {"SubscriptionArn": sub, "AttributeName": "FilterPolicyScope", "AttributeValue": "MessageAttributes"},
        {"SubscriptionArn": sub, "AttributeName": "FilterPolicy",
         "AttributeValue": json.dumps({"user_id": ["patient-1"]})},
    ]


def test_auth_subscription_creates_filtered_subscription_for_new_email(monkeypatch):
    monkeypatch.setenv("SNS_NOTIFICATION_TOPIC_ARN", "arn:aws:sns:ap-south-1:123456789012:MediSlot")
    client = mock.Mock()
    client.get_paginator.return_value.paginate.return_value = [{"Subscriptions": []}]
    client.subscribe.return_value = {"SubscriptionArn": "pending confirmation"}
    with mock.patch.object(auth.boto3, "client", return_value=client):
        auth._subscribe_email_notifications("patient-1", "patient@example.com")
    assert client.subscribe.call_args.kwargs["Attributes"] == {
        "FilterPolicy": json.dumps({"user_id": ["patient-1"]}),
        "FilterPolicyScope": "MessageAttributes",
    }
    client.set_subscription_attributes.assert_not_called()


def test_successful_login_synchronizes_notification_filter():
    login_result = {"statusCode": 200, "body": {"user": {"user_id": "p1", "email": "p@example.com"}}}
    with mock.patch.object(auth, "_authenticate", return_value=login_result), \
         mock.patch.object(auth, "record"), \
         mock.patch.object(auth, "_subscribe_email_notifications") as subscribe:
        result = auth.login_user({"email": "p@example.com", "password": "pw"})
    assert result is login_result
    subscribe.assert_called_once_with("p1", "p@example.com")


def test_waitlist_limit_query_failure_removes_created_entry():
    full_slot = {
        "slot_id": "ct#1",
        "doctor_id": "d1",
        "slot_sk": "1#ct",
        "consultation_type_id": "ct",
        "start_time": "2026-12-01T10:00:00Z",
        "expires_at": 1,
    }
    table = mock.Mock()
    with mock.patch.object(patient_waitlist, "get_slot_by_id", return_value=full_slot), \
         mock.patch.object(patient_waitlist, "slot_availability_state", return_value="full"), \
         mock.patch.object(patient_waitlist, "patient_holds_slot", return_value=False), \
         mock.patch.object(patient_waitlist, "get_slot_by_key", return_value=full_slot), \
         mock.patch.object(patient_waitlist, "waitlist_table", return_value=table), \
         mock.patch.object(patient_waitlist, "query_all_items", side_effect=RuntimeError("query failed")), \
         mock.patch.object(patient_waitlist, "publish_waitlist_email"):
        with pytest.raises(RuntimeError, match="query failed"):
            patient_waitlist.join_waitlist("p1", "ct#1")
    table.put_item.assert_called_once()
    table.delete_item.assert_called_once()
    assert table.delete_item.call_args.kwargs["Key"] == {"slot_ref": "ct#1", "patient_id": "p1"}


def test_closing_slot_clears_waitlist_entries_and_offers():
    slot = {"slot_id": "ct#1", "doctor_id": "d1", "slot_sk": "1#ct"}
    entries_table = mock.Mock()
    entries_table.query.return_value = {"Items": [{"patient_id": "p1"}]}
    offers_table = mock.Mock()
    offers_table.query.return_value = {"Items": [{"patient_id": "p2"}]}
    slots_table = mock.Mock()
    with mock.patch.object(waitlist, "get_slots_table", return_value=slots_table), \
         mock.patch.object(waitlist, "waitlist_table", return_value=entries_table), \
         mock.patch.object(waitlist, "waitlist_offer_table", return_value=offers_table):
        counts = waitlist.deactivate_slot_and_clear_waitlist(slot)

    assert counts == (1, 1)
    slots_table.update_item.assert_called_once()
    assert slots_table.update_item.call_args.kwargs["ExpressionAttributeValues"][":doctor_inactive"] is True
    entries_table.delete_item.assert_called_once_with(
        Key={"slot_ref": "ct#1", "patient_id": "p1"}
    )
    offers_table.delete_item.assert_called_once_with(
        Key={"slot_ref": "ct#1", "patient_id": "p2"}
    )


def test_closed_slot_does_not_hand_cancelled_seat_to_waitlist():
    slot = {
        "slot_id": "ct#1",
        "doctor_id": "d1",
        "slot_sk": "1#ct",
        "is_active": True,
    }
    with mock.patch.object(
        waitlist,
        "get_slot_by_key",
        return_value={**slot, "is_active": False},
    ), mock.patch.object(waitlist, "release_slot_seat") as release, \
         mock.patch.object(waitlist, "has_waiters") as has_waiters:
        waitlist.hand_over_freed_seat(slot)
    release.assert_called_once_with({**slot, "is_active": False})
    has_waiters.assert_not_called()


def test_materialiser_persists_manual_slot_closure():
    with mock.patch.object(slot_materialiser, "slots_table") as slots_table:
        result = slot_materialiser.update_unbooked_slot(
            {"doctor_id": "d1", "slot_id": "ct#1", "slot_sk": "1#ct"},
            is_active=False,
            is_blocked=True,
            inactive_reason="DOCTOR_CLOSED",
            doctor_inactive=True,
        )
    assert result is True
    assert slots_table.update_item.call_args.kwargs["ExpressionAttributeValues"][":doctor_inactive"] is True


def test_reschedule_steps_receive_validate_context():
    seen = {}
    with mock.patch.dict(reschedule.ACTIONS, {"claim_target": lambda ctx: seen.update(ctx) or {"ok": True}}):
        reschedule.lambda_handler({"action": "claim_target", "input": {
            "appointment_id": "a1", "ctxValidate": {"target_slot_id": "ct#1"}}}, None)
    assert seen["appointment_id"] == "a1" and seen["target_slot_id"] == "ct#1"


def test_reschedule_rejects_consultation_type_change():
    original = {
        "appointment_id": "a1",
        "patient_id": "p1",
        "doctor_id": "d1",
        "consultation_type_id": "ct1",
        "appointment_datetime": reschedule.datetime.now(reschedule.timezone.utc)
        + timedelta(days=7),
        "appointment_status": "CONFIRMED",
        "reschedule_count": 0,
    }
    with mock.patch.object(reschedule, "execute_query", return_value=[original]), \
         mock.patch.object(reschedule, "get_slot_by_key") as get_slot:
        with pytest.raises(reschedule.RescheduleRejected, match="Consultation type cannot be changed"):
            reschedule.validate({
                "appointment_id": "a1",
                "patient_id": "p1",
                "new_datetime": (reschedule.datetime.now(reschedule.timezone.utc)
                                 + timedelta(days=3)).isoformat(),
                "new_consultation_type_id": "ct2",
            })
    get_slot.assert_not_called()


def test_reschedule_validation_uses_same_consultation_type():
    now = reschedule.datetime.now(reschedule.timezone.utc)
    original = {
        "appointment_id": "a1",
        "patient_id": "p1",
        "doctor_id": "d1",
        "consultation_type_id": "ct1",
        "appointment_datetime": now + timedelta(days=7),
        "appointment_status": "CONFIRMED",
        "reschedule_count": 0,
    }
    new_start = now + timedelta(days=3)
    target = {
        "doctor_id": "d1",
        "consultation_type_id": "ct1",
        "is_active": True,
    }
    with mock.patch.object(reschedule, "execute_query", side_effect=[[original], []]), \
         mock.patch.object(reschedule, "get_slot_by_key", return_value=target):
        context = reschedule.validate({
            "appointment_id": "a1",
            "patient_id": "p1",
            "new_datetime": new_start.isoformat(),
            "new_consultation_type_id": "ct1",
        })
    assert context["new_consultation_type_id"] == "ct1"
    assert context["original_consultation_type_id"] == "ct1"


def test_reschedule_names_are_unique_and_status_accepts_legacy_names():
    appointment_id = "12345678-1234-1234-1234-123456789abc"
    with mock.patch.object(appointment.uuid, "uuid4", return_value=mock.Mock(hex="deadbeef")):
        name = appointment._new_reschedule_name(appointment_id, 1)
    assert name == f"{appointment_id}-1-deadbeef"
    assert appointment._valid_reschedule_name(name)
    assert appointment._valid_reschedule_name(f"{appointment_id}-1")


def test_slot_primary_key_read_is_strongly_consistent():
    calls = {}
    table = mock.Mock()
    table.get_item.side_effect = lambda **kwargs: calls.update(kwargs) or {"Item": {"slot_sk": kwargs["Key"]["slot_sk"]}}
    slot = slots.get_slot_by_key("doctor-1", "1700000000#ct-1", table=table)
    assert slot == {"slot_sk": "1700000000#ct-1"}
    assert calls == {
        "Key": {"doctor_id": "doctor-1", "slot_sk": "1700000000#ct-1"},
        "ConsistentRead": True,
    }


def test_no_show_query_uses_catalog_duration_plus_grace():
    with mock.patch.object(reminder, "execute_query", return_value=[]) as query:
        assert reminder._mark_no_shows() == (0, [])
    sql = query.call_args.args[0]
    assert "JOIN consultation_catalog catalog" in sql
    assert "INTERVAL catalog.duration_minutes MINUTE" in sql
    assert "INTERVAL %s MINUTE" in sql


def test_reminder_handler_runs_all_phases_before_raising():
    completed_phases = []

    def send_reminders(event_type, column, window):
        completed_phases.append(event_type)
        if event_type == "REMINDER_24H":
            return 0, ["poison-row"]
        return 1, []

    with mock.patch.object(reminder, "_send_reminders", side_effect=send_reminders), \
         mock.patch.object(reminder, "_mark_no_shows", return_value=(1, [])) as mark_no_shows:
        with pytest.raises(RuntimeError, match="1 failure"):
            reminder.lambda_handler({}, None)

    assert completed_phases == ["REMINDER_24H", "REMINDER_2H"]
    mark_no_shows.assert_called_once_with()


def test_fault_injection_only_when_enabled(monkeypatch):
    ctx = {"fail_at": "release_original", "original_consultation_type_id": "ct",
           "original_datetime": "2026-12-01T10:00:00+00:00", "doctor_id": "d1"}
    monkeypatch.setenv("ENABLE_FAULT_INJECTION", "true")
    with pytest.raises(reschedule.TransientSeatError):
        reschedule.release_original(ctx)
    monkeypatch.setenv("ENABLE_FAULT_INJECTION", "false")
    with mock.patch.object(reschedule, "get_slot_by_key", return_value={"slot_id": "ct#1"}), \
         mock.patch.object(reschedule, "hand_over_freed_seat") as hand_over:
        assert reschedule.release_original(ctx) == {"original_released": True}
    hand_over.assert_called_once()


def test_duplicate_seat_freed_event_creates_no_second_offer():
    slot = {
        "slot_id": "ct#1",
        "held_count": 1,
        "start_time": "2099-12-04T10:00:00Z",
    }
    with mock.patch.object(promoter, "_live_offer_count", return_value=1), \
         mock.patch.object(promoter, "query_all_items") as queue:
        assert promoter.promote_waitlist(slot, seat_already_held=True) is None
    queue.assert_not_called()


def test_waitlist_offer_requires_more_than_one_hour_lead_time():
    now = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)
    assert waitlist.slot_allows_waitlist_offer(
        {"start_time": "2026-12-04T11:00:01Z"}, now=now
    )
    assert not waitlist.slot_allows_waitlist_offer(
        {"start_time": "2026-12-04T11:00:00Z"}, now=now
    )
    assert not waitlist.slot_allows_waitlist_offer(
        {"start_time": "2026-12-04T10:59:59Z"}, now=now
    )


def test_hand_over_releases_seat_without_waitlist_offer_within_one_hour():
    slot = {"slot_id": "ct#1", "start_time": "2026-12-04T10:59:59Z"}
    with mock.patch.object(waitlist, "slot_allows_waitlist_offer", return_value=False), \
         mock.patch.object(waitlist, "release_slot_seat") as release, \
         mock.patch.object(waitlist, "has_waiters") as has_waiters, \
         mock.patch.object(waitlist, "convert_booked_seat_to_hold") as hold:
        waitlist.hand_over_freed_seat(slot)
    release.assert_called_once_with(slot)
    has_waiters.assert_not_called()
    hold.assert_not_called()


def test_promoter_releases_held_seat_without_offer_within_one_hour():
    slot = {"slot_id": "ct#1", "held_count": 1, "start_time": "2026-12-04T10:59:59Z"}
    with mock.patch.object(promoter, "slot_allows_waitlist_offer", return_value=False), \
         mock.patch.object(promoter, "release_slot_seat") as release, \
         mock.patch.object(promoter, "_live_offer_count") as live_offer_count:
        assert promoter.promote_waitlist(slot, seat_already_held=True) is None
    release.assert_called_once_with(slot, held=True)
    live_offer_count.assert_not_called()


def test_hand_over_releases_when_nobody_waits():
    slot = {"slot_id": "ct#1", "start_time": "2099-12-04T10:00:00Z"}
    with mock.patch.object(waitlist, "has_waiters", return_value=False), \
         mock.patch.object(waitlist, "release_slot_seat") as release, \
         mock.patch.object(waitlist, "convert_booked_seat_to_hold") as hold:
        waitlist.hand_over_freed_seat(slot)
    release.assert_called_once()
    hold.assert_not_called()


def test_hand_over_never_strands_a_hold_when_publish_fails():
    slot = {
        "slot_id": "ct#1",
        "doctor_id": "d1",
        "slot_sk": "1#ct",
        "start_time": "2099-12-04T10:00:00Z",
    }
    with mock.patch.object(waitlist, "has_waiters", return_value=True), \
         mock.patch.object(waitlist, "get_slot_by_key", return_value={"is_active": True}), \
         mock.patch.object(waitlist, "convert_booked_seat_to_hold"), \
         mock.patch.object(waitlist, "publish_domain_event", side_effect=RuntimeError("down")), \
         mock.patch.object(waitlist, "release_slot_seat") as release:
        waitlist.hand_over_freed_seat(slot)
    release.assert_called_once_with(slot, held=True)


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


def _waitlist_acceptance_context(active_appointments):
    offer = {
        "slot_ref": "ct#1",
        "patient_id": "p1",
        "doctor_id": "d1",
        "slot_sk": "1#ct",
        "offer_id": "offer-1",
        "consultation_type_id": "ct",
    }
    slot = {
        "doctor_id": "d1",
        "slot_sk": "1#ct",
        "slot_id": "ct#1",
        "start_time": "2026-12-10T10:00:00Z",
    }
    cursor = mock.MagicMock()
    cursor.fetchone.side_effect = [
        {"patient_id": "p1"},
        {"active_count": active_appointments},
        {"fee": 100},
    ]
    connection = mock.MagicMock()
    connection.cursor.return_value.__enter__.return_value = cursor
    transaction = mock.MagicMock()
    transaction.__enter__.return_value = connection
    transaction.__exit__.return_value = False
    return offer, slot, cursor, transaction


def test_waitlist_offer_acceptance_enforces_three_active_appointments():
    offer, slot, cursor, transaction = _waitlist_acceptance_context(3)
    offer_table = mock.Mock()
    with mock.patch.object(patient_waitlist, "query_all_items", return_value=[offer]), \
         mock.patch.object(patient_waitlist, "waitlist_offer_table", return_value=offer_table), \
         mock.patch.object(patient_waitlist, "get_slot_by_key", return_value=slot), \
         mock.patch.object(patient_waitlist, "convert_held_seat_to_booked"), \
         mock.patch.object(patient_waitlist, "convert_booked_seat_to_hold") as restore_hold, \
         mock.patch.object(patient_waitlist, "database_transaction", return_value=transaction), \
         mock.patch.object(patient_waitlist, "_restore_offer") as restore_offer, \
         mock.patch.object(patient_waitlist, "publish_appointment_notification"):
        status, body = patient_waitlist.accept_waitlist_offer("p1", "offer-1")

    assert status == 409
    assert "at most three active appointments" in body["message"]
    assert "FROM patients" in cursor.execute.call_args_list[0].args[0]
    assert "FOR UPDATE" in cursor.execute.call_args_list[0].args[0]
    assert cursor.execute.call_args_list[0].args[1] == ("p1",)
    assert "SELECT COUNT(*) AS active_count" in cursor.execute.call_args_list[1].args[0]
    assert cursor.execute.call_args_list[1].args[1] == ("p1", "d1")
    restore_hold.assert_called_once_with(slot)
    restore_offer.assert_called_once_with(offer)
    assert cursor.execute.call_count == 2


def test_waitlist_offer_acceptance_allows_fewer_than_three_active_appointments():
    offer, slot, cursor, transaction = _waitlist_acceptance_context(2)
    offer_table = mock.Mock()
    with mock.patch.object(patient_waitlist, "query_all_items", return_value=[offer]), \
         mock.patch.object(patient_waitlist, "waitlist_offer_table", return_value=offer_table), \
         mock.patch.object(patient_waitlist, "get_slot_by_key", return_value=slot), \
         mock.patch.object(patient_waitlist, "convert_held_seat_to_booked"), \
         mock.patch.object(patient_waitlist, "convert_booked_seat_to_hold") as restore_hold, \
         mock.patch.object(patient_waitlist, "database_transaction", return_value=transaction), \
         mock.patch.object(patient_waitlist, "_restore_offer") as restore_offer, \
         mock.patch.object(patient_waitlist, "publish_appointment_notification"), \
         mock.patch.object(patient_waitlist, "record"):
        status, body = patient_waitlist.accept_waitlist_offer("p1", "offer-1")

    assert status == 201
    assert body["status"] == "CONFIRMED"
    assert cursor.execute.call_count == 5
    assert "FOR UPDATE" in cursor.execute.call_args_list[0].args[0]
    assert "SELECT COUNT(*) AS active_count" in cursor.execute.call_args_list[1].args[0]
    assert "SELECT fee FROM consultation_types" in cursor.execute.call_args_list[2].args[0]
    restore_hold.assert_not_called()
    restore_offer.assert_not_called()


def test_patient_decline_marks_offer_and_promotes_next_waiter():
    offer = {
        "slot_ref": "ct#1",
        "patient_id": "p1",
        "doctor_id": "d1",
        "slot_sk": "1#ct",
        "offer_id": "offer-1",
    }
    slot = {"slot_id": "ct#1", "doctor_id": "d1", "slot_sk": "1#ct", "is_active": True}
    offers_table = mock.Mock()
    with mock.patch.object(patient_waitlist, "query_all_items", return_value=[offer]), \
         mock.patch.object(patient_waitlist, "waitlist_offer_table", return_value=offers_table), \
         mock.patch.object(patient_waitlist, "get_slot_by_key", return_value=slot), \
         mock.patch.object(patient_waitlist, "publish_domain_event") as publish, \
         mock.patch.object(patient_waitlist, "record") as metric:
        status, body = patient_waitlist.decline_waitlist_offer("p1", "offer-1")

    assert status == 200
    assert body["offer_id"] == "offer-1"
    update = offers_table.update_item.call_args.kwargs
    assert update["UpdateExpression"] == "SET #status = :declined REMOVE live_shard"
    assert update["ConditionExpression"] == (
        "#status = :open AND offer_id = :offer AND expires_at > :now"
    )
    assert update["ExpressionAttributeValues"][":declined"] == "DECLINED"
    publish.assert_called_once_with(
        "SlotSeatFreed",
        {
            "slot_id": "ct#1",
            "doctor_id": "d1",
            "slot_sk": "1#ct",
            "seat_held": True,
        },
        source="medislot.waitlist",
    )
    metric.assert_called_once_with("WaitlistOffersDeclined")


def test_patient_decline_releases_hold_if_promotion_event_fails():
    offer = {
        "slot_ref": "ct#1",
        "patient_id": "p1",
        "doctor_id": "d1",
        "slot_sk": "1#ct",
        "offer_id": "offer-1",
    }
    slot = {"slot_id": "ct#1", "doctor_id": "d1", "slot_sk": "1#ct", "is_active": True}
    with mock.patch.object(patient_waitlist, "query_all_items", return_value=[offer]), \
         mock.patch.object(patient_waitlist, "waitlist_offer_table"), \
         mock.patch.object(patient_waitlist, "get_slot_by_key", return_value=slot), \
         mock.patch.object(patient_waitlist, "publish_domain_event", side_effect=RuntimeError), \
         mock.patch.object(patient_waitlist, "release_slot_seat") as release, \
         mock.patch.object(patient_waitlist, "record"):
        status, _ = patient_waitlist.decline_waitlist_offer("p1", "offer-1")

    assert status == 200
    release.assert_called_once_with(slot, held=True)


def test_promoter_skips_a_waiter_who_already_holds_the_slot():
    slot = {"slot_id": "ct#1", "start_time": "2099-12-04T10:00:00Z", "consultation_type_id": "ct", "held_count": 1}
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
    slot = {"slot_id": "ct#1", "doctor_id": "d1", "slot_sk": "1#ct"}
    ctx = {"target_slot_id": "ct#1", "target_doctor_id": "d1", "target_slot_sk": "1#ct"}
    with mock.patch.object(reschedule, "get_slot_by_key", return_value=slot), \
         mock.patch.object(reschedule, "release_slot_seat"), \
         mock.patch.object(reschedule, "record") as metric:
        reschedule.release_target({**ctx, "phase": "after_revert"})
        reschedule.release_target({**ctx, "phase": "after_move_failure"})
        reschedule.release_target({**ctx, "phase": None})
    assert [call.args[0] for call in metric.call_args_list] == [
        "ReschedulesCompensated", "CompensationPathEntries"
    ]


def test_reschedule_reuses_execution_for_same_idempotency_key():
    class IdempotencyTable:
        def __init__(self):
            self.item = None

        def get_item(self, **_kwargs):
            return {"Item": self.item} if self.item else {}

        def put_item(self, **kwargs):
            self.item = kwargs["Item"]

    table = IdempotencyTable()
    stepfunctions = mock.Mock()
    stepfunctions.exceptions.ExecutionAlreadyExists = type("ExecutionAlreadyExists", (Exception,), {})
    appointment_id = "123e4567-e89b-12d3-a456-426614174000"
    appointment_row = {
        "appointment_id": appointment_id,
        "patient_id": "patient-1",
        "consultation_type_id": "ct-1",
        "appointment_datetime": appointment.datetime.now(appointment.timezone.utc)
        + timedelta(days=10),
        "appointment_status": "CONFIRMED",
        "reschedule_count": 0,
    }
    request = {
        "consultation_type_id": "ct-1",
        "appointment_datetime": "2026-12-10T10:00:00Z",
    }
    with mock.patch.object(appointment, "_idempotency_table", table), \
         mock.patch.object(appointment, "_load_appointment", return_value=appointment_row) as load, \
         mock.patch.object(appointment, "_sfn_client", return_value=stepfunctions), \
         mock.patch.dict(appointment.os.environ, {"RESCHEDULE_STATE_MACHINE_ARN": "arn:aws:states:region:account:stateMachine:reschedule"}):
        first_status, first = appointment.start_reschedule(
            appointment_id, "patient-1", request, "retry-key"
        )
        load.reset_mock()
        second_status, second = appointment.start_reschedule(
            appointment_id, "patient-1", request, "retry-key"
        )

    assert first_status == second_status == 202
    assert first["reschedule_id"] == second["reschedule_id"]
    assert stepfunctions.start_execution.call_count == 2
    assert stepfunctions.start_execution.call_args_list[0].kwargs == \
        stepfunctions.start_execution.call_args_list[1].kwargs
    load.assert_not_called()


def test_reschedule_rejects_reusing_idempotency_key_for_different_request():
    table = mock.Mock()
    table.get_item.return_value = {"Item": {
        "expires_at": int(appointment.time.time()) + 3600,
        "request_hash": "different-request",
    }}
    stepfunctions = mock.Mock()
    with mock.patch.object(appointment, "_idempotency_table", table), \
         mock.patch.object(appointment, "_sfn_client", return_value=stepfunctions):
        status, body = appointment.start_reschedule(
            "appt-1",
            "patient-1",
            {
                "consultation_type_id": "ct-1",
                "appointment_datetime": "2026-12-10T10:00:00Z",
            },
            "retry-key",
        )

    assert status == 409
    assert "different reschedule request" in body["message"]
    stepfunctions.start_execution.assert_not_called()


def test_reschedule_requires_idempotency_key():
    with mock.patch.object(appointment, "_idempotency_table", mock.Mock()):
        status, body = appointment.start_reschedule(
            "appt-1",
            "patient-1",
            {
                "consultation_type_id": "ct-1",
                "appointment_datetime": "2026-12-10T10:00:00Z",
            },
            "",
        )

    assert status == 400
    assert "Idempotency-Key" in body["message"]


def test_seat_handed_to_waitlist_counts_as_held():
    slot = {
        "slot_id": "ct#1",
        "doctor_id": "d1",
        "slot_sk": "1#ct",
        "start_time": "2099-12-04T10:00:00Z",
    }
    with mock.patch.object(waitlist, "has_waiters", return_value=True), \
         mock.patch.object(waitlist, "get_slot_by_key", return_value={"is_active": True}), \
         mock.patch.object(waitlist, "convert_booked_seat_to_hold"), \
         mock.patch.object(waitlist, "publish_domain_event"), \
         mock.patch.object(waitlist, "record") as metric:
        waitlist.hand_over_freed_seat(slot)
    metric.assert_called_once_with("SeatsHeld")


def test_released_seat_is_not_counted_as_held():
    slot = {"slot_id": "ct#1", "start_time": "2099-12-04T10:00:00Z"}
    with mock.patch.object(waitlist, "has_waiters", return_value=False), \
         mock.patch.object(waitlist, "release_slot_seat"), \
         mock.patch.object(waitlist, "record") as metric:
        waitlist.hand_over_freed_seat(slot)
    metric.assert_not_called()


def _password_db(stored_hash):
    cursor = mock.MagicMock()
    cursor.fetchone.return_value = {"password_hash": stored_hash}
    connection = mock.MagicMock()
    connection.cursor.return_value.__enter__.return_value = cursor
    return connection, cursor


def test_change_password_checks_current_password_and_updates_hash():
    connection, cursor = _password_db("stored-hash")
    event = {"headers": {"Authorization": "Bearer token"}}
    with mock.patch.object(auth, "decode_access_token", return_value={"sub": "u1"}),          mock.patch.object(auth, "get_database_connection", return_value=connection),          mock.patch.object(auth, "verify_password", side_effect=lambda pw, h: pw == "OldPassword1"),          mock.patch.object(auth, "hash_password", return_value="new-hash"):
        wrong = auth.change_password(event, {"current_password": "Nope12345678", "new_password": "NewPassword2"})
        assert wrong["statusCode"] == 400 and "current password" in wrong["body"]["message"]
        connection.commit.assert_not_called()
        ok = auth.change_password(event, {"current_password": "OldPassword1", "new_password": "NewPassword2"})
    assert ok["statusCode"] == 200
    assert cursor.execute.call_args.args[1] == ("new-hash", "u1")
    connection.commit.assert_called_once()


def test_change_password_rejects_weak_or_same_password():
    with mock.patch.object(auth, "decode_access_token", return_value={"sub": "u1"}):
        event = {"headers": {"Authorization": "Bearer token"}}
        with pytest.raises(ValueError):
            auth.change_password(event, {"current_password": "OldPassword1", "new_password": "short"})
        with pytest.raises(ValueError):
            auth.change_password(event, {"current_password": "OldPassword1", "new_password": "OldPassword1"})
