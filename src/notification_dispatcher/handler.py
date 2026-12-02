"""EventBridge -> SQS consumer that publishes each notification to SNS once.

The Notifications table is the dispatch log: a row is written before sending
and skipped on redelivery once SNS accepts the publish.
"""

import json
import logging
import os
import time
from datetime import datetime, timezone
from typing import Any

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from shared.observability import instrument, record as emit_metric


logger = logging.getLogger(__name__)
_dynamodb = None
_sns = None

SUBJECTS = {
    "AppointmentBooked": "Appointment confirmed",
    "AppointmentCancelledByPatient": "Appointment cancelled",
    "AppointmentCancelledByDoctor": "Appointment cancelled",
    "AppointmentRescheduled": "Appointment rescheduled",
    "AppointmentCompleted": "Appointment completed",
    "WaitlistOfferIssued": "A seat is available for you",
    "WaitlistOfferExpired": "Your waitlist offer expired",
    "WaitlistOfferAccepted": "Waitlist offer accepted",
    "WaitlistJoined": "You joined a waitlist",
    "WaitlistRemoved": "You left a waitlist",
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


def _sns_client() -> Any:
    global _sns
    if _sns is None:
        _sns = boto3.client(
            "sns",
            region_name=os.environ.get("AWS_REGION", "ap-south-1"),
        )
    return _sns


def _display_datetime(value: Any) -> str:
    if not value:
        return "Not specified"
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).strftime("%A, %B %d, %Y at %I:%M %p UTC")
    except (TypeError, ValueError):
        return str(value)


def _notifications_from_record(record: dict[str, Any]) -> list[dict[str, Any]]:
    event = json.loads(record.get("body") or "")
    detail_type = str(event.get("detail-type") or "")
    detail = event.get("detail") or {}
    if detail_type not in SUBJECTS:
        raise ValueError(f"Unsupported notification event: {detail_type}")
    notifications = []
    for recipient in detail.get("recipients", []):
        name = str(recipient.get("name") or "there").strip()
        doctor_name = str(detail.get("doctor_name") or "-").strip()
        appointment_time = _display_datetime(detail.get("appointment_datetime"))
        message = str(detail.get("message") or "There is an update to your MediSlot account.").strip()
        body = (
            f"Hello {name},\n\n"
            f"{message}\n\n"
            "APPOINTMENT DETAILS\n"
            f"Date and time: {appointment_time}\n"
            f"Doctor: {doctor_name}\n\n"
            "You can review your appointments in your MediSlot account.\n\n"
            "Regards,\n"
            "MediSlot Care Team\n\n"
            "This is an automated message. Please do not reply to this email."
        )
        notifications.append({
            "notification_id": f"{detail['event_key']}#{detail_type}#{recipient['user_id']}",
            "event_type": detail_type,
            "recipient_user_id": str(recipient["user_id"]),
            "recipient_email": str(recipient["email"]),
            "subject": f"MediSlot | {SUBJECTS[detail_type]}",
            "message": body,
        })
    return notifications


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
    updates = {"PUBLISHED": "published_at", "FAILED": "failed_at"}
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


def _publish_email(notification: dict[str, Any]) -> None:
    topic_arn = os.environ.get("SNS_NOTIFICATION_TOPIC_ARN", "").strip()
    if not topic_arn:
        raise RuntimeError("SNS_NOTIFICATION_TOPIC_ARN is not configured.")
    _sns_client().publish(
        TopicArn=topic_arn,
        Subject=notification["subject"][:100],
        Message=notification["message"],
        MessageAttributes={
            "user_id": {
                "DataType": "String",
                "StringValue": notification["recipient_user_id"],
            },
        },
    )


def _dispatch_one(notification: dict[str, Any]) -> bool:
    """Send one notification; return False when the queue should retry it."""
    persisted = _persist_pending(notification, int(time.time()))
    # SENT and UNDELIVERABLE are retained as terminal states for old SES-era rows.
    if persisted.get("status") in {"PUBLISHED", "SENT", "UNDELIVERABLE"}:
        return True
    try:
        _publish_email(notification)
    except (BotoCoreError, ClientError, RuntimeError) as exc:
        _set_status(notification, "FAILED", int(time.time()))
        logger.error(
            "Notification delivery failed; queue retry will be used.",
            extra={"error_type": type(exc).__name__},
        )
        return False
    _set_status(notification, "PUBLISHED", int(time.time()))
    emit_metric("NotificationsDispatched")
    return True


@instrument
def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, list[dict[str, str]]]:
    failures: list[dict[str, str]] = []
    records = event.get("Records", [])
    logger.info("Notification batch received.", extra={"record_count": len(records)})
    for record in records:
        message_id = str(record.get("messageId") or "")
        try:
            # Every recipient is attempted; on redelivery SENT rows are skipped,
            # so nobody receives a second copy.
            notifications = _notifications_from_record(record)
            results = [_dispatch_one(n) for n in notifications]
            ok = all(results)
            logger.info(
                "Notification record processed.",
                extra={
                    "event_type": notifications[0]["event_type"] if notifications else "empty",
                    "notification_count": len(notifications),
                    "failed_count": sum(not result for result in results),
                },
            )
        except Exception:
            logger.exception("Notification dispatcher could not process a record.")
            ok = False
        if not ok and message_id:
            failures.append({"itemIdentifier": message_id})
    logger.info(
        "Notification batch completed.",
        extra={"record_count": len(records), "failed_count": len(failures)},
    )
    return {"batchItemFailures": failures}
