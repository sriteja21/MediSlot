"""EventBridge -> SQS consumer that sends each email once.

The Notifications table is the dispatch log: a row is written before sending
and skipped on redelivery once it is SENT or UNDELIVERABLE.
"""

import json
import logging
import os
import time
from typing import Any

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from shared.metrics import emit_metric
from shared.observability import instrument


logger = logging.getLogger(__name__)
_dynamodb = None
_ses = None

SUBJECTS = {
    "AppointmentBooked": "Appointment confirmed",
    "AppointmentCancelledByPatient": "Appointment cancelled",
    "AppointmentCancelledByDoctor": "Appointment cancelled",
    "AppointmentRescheduled": "Appointment rescheduled",
    "WaitlistOfferIssued": "A seat is available for you",
    "AppointmentReminder24h": "Appointment tomorrow",
    "AppointmentReminder2h": "Appointment in 2 hours",
    "AppointmentNoShow": "Appointment marked as missed",
}


def _table() -> Any:
    global _dynamodb
    table_name = os.environ.get("NOTIFICATIONS_TABLE", "").strip()
    if not table_name:
        raise RuntimeError("NOTIFICATIONS_TABLE is not configured.")
    if _dynamodb is None:
        _dynamodb = boto3.resource(
            "dynamodb",
            region_name=os.environ.get("AWS_REGION", "ap-south-1"),
        )
    return _dynamodb.Table(table_name)


def _ses_client() -> Any:
    global _ses
    if _ses is None:
        _ses = boto3.client(
            "ses",
            region_name=os.environ.get("AWS_REGION", "ap-south-1"),
        )
    return _ses


def _notifications_from_record(record: dict[str, Any]) -> list[dict[str, Any]]:
    event = json.loads(record.get("body") or "")
    detail_type = str(event.get("detail-type") or "")
    detail = event.get("detail") or {}
    if detail_type not in SUBJECTS:
        raise ValueError(f"Unsupported notification event: {detail_type}")
    return [
        {
            "notification_id": f"{detail['event_key']}#{detail_type}#{recipient['user_id']}",
            "event_type": detail_type,
            "recipient_user_id": str(recipient["user_id"]),
            "recipient_email": str(recipient["email"]),
            "subject": f"MediSlot: {SUBJECTS[detail_type]}",
            "message": (
                f"{detail.get('message', '')}\n"
                f"Doctor: {detail.get('doctor_name') or '-'}\n"
                f"Appointment: {detail.get('appointment_datetime', '')}"
            ),
        }
        for recipient in detail.get("recipients", [])
    ]


def _persist_pending(notification: dict[str, Any], now: int) -> dict[str, Any]:
    """Write the dispatch-log row once; return the stored row on redelivery."""
    table = _table()
    item = {
        **notification,
        "status": "PENDING",
        "retry_count": 0,
        "created_at": now,
        "expires_at": now + 60 * 60 * 24 * 90,
    }
    try:
        table.put_item(Item=item, ConditionExpression="attribute_not_exists(recipient_user_id)")
        return item
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise
    existing = table.get_item(
        Key={"recipient_user_id": notification["recipient_user_id"],
             "notification_id": notification["notification_id"]},
        ConsistentRead=True,
    ).get("Item")
    if not existing:
        raise RuntimeError("Notification record disappeared after duplicate detection.")
    return existing


def _set_status(notification: dict[str, Any], status: str, now: int) -> None:
    updates = {"SENT": "sent_at", "UNDELIVERABLE": "failed_at", "FAILED": "failed_at"}
    expression = f"SET #status = :status, {updates[status]} = :now"
    if status == "FAILED":
        expression += ", retry_count = if_not_exists(retry_count, :zero) + :one"
    values: dict[str, Any] = {":status": status, ":now": now}
    if status == "FAILED":
        values.update({":zero": 0, ":one": 1})
    _table().update_item(
        Key={"recipient_user_id": notification["recipient_user_id"],
             "notification_id": notification["notification_id"]},
        UpdateExpression=expression,
        ExpressionAttributeNames={"#status": "status"},
        ExpressionAttributeValues=values,
    )


def _send_email(notification: dict[str, Any]) -> None:
    sender = os.environ.get("SES_FROM_EMAIL", "").strip()
    if not sender:
        raise RuntimeError("SES_FROM_EMAIL is not configured.")
    _ses_client().send_email(
        Source=sender,
        Destination={"ToAddresses": [notification["recipient_email"]]},
        Message={
            "Subject": {"Data": notification["subject"], "Charset": "UTF-8"},
            "Body": {"Text": {"Data": notification["message"], "Charset": "UTF-8"}},
        },
    )


def _dispatch_one(notification: dict[str, Any]) -> bool:
    """Send one notification; return False when the queue should retry it."""
    persisted = _persist_pending(notification, int(time.time()))
    if persisted.get("status") in {"SENT", "UNDELIVERABLE"}:
        return True
    try:
        _send_email(notification)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "MessageRejected":
            # SES sandbox: unverified recipient. Retrying can never succeed.
            _set_status(notification, "UNDELIVERABLE", int(time.time()))
            logger.warning("Recipient not verified in SES; marked undeliverable.")
            return True
        _set_status(notification, "FAILED", int(time.time()))
        logger.error("Notification delivery failed; queue retry will be used: %s", exc)
        return False
    except (BotoCoreError, RuntimeError) as exc:
        _set_status(notification, "FAILED", int(time.time()))
        logger.error("Notification delivery failed; queue retry will be used: %s", exc)
        return False
    _set_status(notification, "SENT", int(time.time()))
    emit_metric("NotificationsDispatched")
    return True


@instrument
def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, list[dict[str, str]]]:
    failures: list[dict[str, str]] = []
    for record in event.get("Records", []):
        message_id = str(record.get("messageId") or "")
        try:
            # Every recipient is attempted; on redelivery SENT rows are skipped,
            # so nobody receives a second copy.
            results = [_dispatch_one(n) for n in _notifications_from_record(record)]
            ok = all(results)
        except Exception:
            logger.exception("Notification dispatcher could not process a record.")
            ok = False
        if not ok and message_id:
            failures.append({"itemIdentifier": message_id})
    return {"batchItemFailures": failures}
