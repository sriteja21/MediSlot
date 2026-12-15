"""Scheduled RDS CSV export and S3-triggered, validated CSV imports."""

import csv
import json
import logging
import os
import shutil
import tempfile
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any
from urllib.parse import unquote_plus
from uuid import uuid4

import boto3

from shared.database import database_connection, database_transaction
from shared.observability import instrument, record

logger = logging.getLogger(__name__)

BUCKET_NAME = os.environ.get("DATA_TRANSFER_BUCKET", "").strip()
CSV_HEADER = ("table_name", "row_json")
PASSWORD_HASH_PLACEHOLDER = "!imported-account-needs-password-reset!"

# Parent tables precede their dependents so exported files can be imported in
# order while foreign-key checks remain enabled.
TABLE_COLUMNS: dict[str, tuple[str, ...]] = {
    "hospitals": (
        "hospital_id", "name", "address", "phone_number", "created_at", "updated_at",
    ),
    "users": (
        "user_id", "email", "role", "is_active", "last_login_at", "created_at", "updated_at",
    ),
    "patients": (
        "patient_id", "user_id", "first_name", "last_name", "phone_number",
        "date_of_birth", "gender", "emergency_contact_name", "emergency_contact_phone",
        "profile_image_key", "created_at", "updated_at",
    ),
    "doctors": (
        "doctor_id", "user_id", "hospital_id", "first_name", "last_name",
        "license_number", "experience_years", "phone_number", "qualification",
        "profile_image_key", "timezone", "languages", "is_verified", "created_at", "updated_at",
    ),
    "specializations": ("specialization_id", "name", "created_at"),
    "consultation_catalog": (
        "consultation_type_id", "name", "mode", "duration_minutes", "created_at", "updated_at",
    ),
    "doctor_specializations": ("doctor_id", "specialization_id", "created_at"),
    "consultation_types": (
        "consultation_type_id", "doctor_id", "catalog_type_id", "fee", "capacity",
        "is_active", "created_at", "updated_at",
    ),
    "availability_patterns": (
        "pattern_id", "consultation_type_id", "day_of_week", "start_time", "end_time",
        "is_active", "created_at", "updated_at",
    ),
    "blackout_dates": (
        "blackout_id", "doctor_id", "start_datetime", "end_datetime", "reason",
        "created_at", "updated_at",
    ),
    "appointments": (
        "appointment_id", "patient_id", "doctor_id", "consultation_type_id",
        "appointment_datetime", "cancelled_at", "reminder_24h_sent_at",
        "reminder_2h_sent_at", "reschedule_count", "appointment_status",
        "created_at", "updated_at",
    ),
    "payments": (
        "payment_id", "appointment_id", "amount", "payment_status", "payment_method",
        "transaction_id", "created_at", "updated_at",
    ),
    "refunds": (
        "refund_id", "payment_id", "refund_amount", "refund_status",
        "refund_transaction_id", "created_at", "updated_at",
    ),
}

PRIMARY_KEYS: dict[str, tuple[str, ...]] = {
    "hospitals": ("hospital_id",),
    "users": ("user_id",),
    "patients": ("patient_id",),
    "doctors": ("doctor_id",),
    "specializations": ("specialization_id",),
    "consultation_catalog": ("consultation_type_id",),
    "doctor_specializations": ("doctor_id", "specialization_id"),
    "consultation_types": ("consultation_type_id",),
    "availability_patterns": ("pattern_id",),
    "blackout_dates": ("blackout_id",),
    "appointments": ("appointment_id",),
    "payments": ("payment_id",),
    "refunds": ("refund_id",),
}

_s3 = None


def _s3_client() -> Any:
    global _s3
    if _s3 is None:
        _s3 = boto3.client("s3")
    return _s3


def _json_value(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    raise TypeError(f"Unsupported database value type: {type(value).__name__}")


def _validate_database_schema(cursor: Any) -> None:
    cursor.execute(
        """
        SELECT TABLE_NAME, COLUMN_NAME, EXTRA
        FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = DATABASE()
          AND TABLE_NAME IN ({})
        """.format(", ".join(["%s"] * len(TABLE_COLUMNS))),
        tuple(TABLE_COLUMNS),
    )
    actual: dict[str, set[str]] = {table: set() for table in TABLE_COLUMNS}
    for row in cursor.fetchall():
        table_name = str(row["TABLE_NAME"])
        column_name = str(row["COLUMN_NAME"])
        extra = str(row["EXTRA"] or "").lower()
        if column_name == "password_hash" or "generated" in extra:
            continue
        if table_name in actual:
            actual[table_name].add(column_name)

    mismatches = {
        table: {
            "missing": sorted(set(columns) - actual[table]),
            "unexpected": sorted(actual[table] - set(columns)),
        }
        for table, columns in TABLE_COLUMNS.items()
        if set(columns) != actual[table]
    }
    if mismatches:
        raise RuntimeError(f"RDS schema does not match the CSV transfer schema: {mismatches}")


def _export_database() -> str:
    if not BUCKET_NAME:
        raise RuntimeError("DATA_TRANSFER_BUCKET is not configured.")
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    key = f"exports/medislot-rds-{timestamp}-{uuid4().hex[:8]}.csv"
    temp_path = ""
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="", suffix=".csv", delete=False
        ) as output:
            temp_path = output.name
            writer = csv.writer(output)
            writer.writerow(CSV_HEADER)
            with database_connection() as connection:
                with connection.cursor() as cursor:
                    _validate_database_schema(cursor)
                    for table, columns in TABLE_COLUMNS.items():
                        sql_columns = ", ".join(f"`{column}`" for column in columns)
                        cursor.execute(f"SELECT {sql_columns} FROM `{table}`")
                        while rows := cursor.fetchmany(500):
                            for row in rows:
                                writer.writerow(
                                    (
                                        table,
                                        json.dumps(
                                            row,
                                            default=_json_value,
                                            ensure_ascii=False,
                                            separators=(",", ":"),
                                        ),
                                    )
                                )
            output.flush()
        with open(temp_path, "rb") as file_obj:
            _s3_client().upload_fileobj(
                file_obj,
                BUCKET_NAME,
                key,
                ExtraArgs={
                    "ContentType": "text/csv; charset=utf-8",
                    "ContentDisposition": f'attachment; filename="{key.rsplit("/", 1)[-1]}"',
                    "ServerSideEncryption": "AES256",
                },
            )
    except Exception:
        if temp_path and os.path.exists(temp_path):
            os.remove(temp_path)
        raise
    if temp_path and os.path.exists(temp_path):
        os.remove(temp_path)
    logger.info("RDS CSV export uploaded.", extra={"bucket": BUCKET_NAME, "key": key})
    record("RdsCsvExported")
    return key


def _validate_import_row(table: str, raw_json: str, line_number: int) -> dict[str, Any]:
    if table not in TABLE_COLUMNS:
        raise ValueError(f"line {line_number}: unsupported table name")
    try:
        row = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise ValueError(f"line {line_number}: row_json is not valid JSON") from exc
    if not isinstance(row, dict):
        raise ValueError(f"line {line_number}: row_json must contain a JSON object")
    expected = set(TABLE_COLUMNS[table])
    if set(row) != expected:
        raise ValueError(f"line {line_number}: row columns do not match table schema")
    if any(row.get(column) is None for column in PRIMARY_KEYS[table]):
        raise ValueError(f"line {line_number}: primary-key values are required")
    if table == "users" and "password_hash" in row:
        raise ValueError(f"line {line_number}: credential hashes are not accepted")
    return row


def _upsert_row(cursor: Any, table: str, row: dict[str, Any]) -> None:
    columns = list(TABLE_COLUMNS[table])
    values = dict(row)

    if table == "users":
        cursor.execute("SELECT user_id FROM `users` WHERE user_id = %s FOR UPDATE", (row["user_id"],))
        existing = cursor.fetchone()
        if existing:
            update_columns = [column for column in columns if column not in PRIMARY_KEYS[table]]
            assignments = ", ".join(f"`{column}` = %s" for column in update_columns)
            cursor.execute(
                f"UPDATE `users` SET {assignments} WHERE user_id = %s",
                tuple(values[column] for column in update_columns) + (row["user_id"],),
            )
        else:
            values["password_hash"] = PASSWORD_HASH_PLACEHOLDER
            values["is_active"] = False
            insert_columns = columns[:]
            insert_columns.insert(2, "password_hash")
            placeholders = ", ".join(["%s"] * len(insert_columns))
            names = ", ".join(f"`{column}`" for column in insert_columns)
            cursor.execute(
                f"INSERT INTO `users` ({names}) VALUES ({placeholders})",
                tuple(values.get(column) for column in insert_columns),
            )
        return

    key_columns = PRIMARY_KEYS[table]
    update_columns = [column for column in columns if column not in key_columns]
    names = ", ".join(f"`{column}`" for column in columns)
    placeholders = ", ".join(["%s"] * len(columns))
    key_match = " AND ".join(
        f"`{column}` <=> VALUES(`{column}`)" for column in key_columns
    )
    duplicate_updates = [
        f"`{column}` = IF({key_match}, VALUES(`{column}`), `{column}`)"
        for column in update_columns
    ]
    if not duplicate_updates:
        duplicate_updates.append(
            f"`{key_columns[0]}` = IF({key_match}, `{key_columns[0]}`, `{key_columns[0]}`)"
        )
    duplicate_clause = f" ON DUPLICATE KEY UPDATE {', '.join(duplicate_updates)}"
    cursor.execute(
        f"INSERT INTO `{table}` ({names}) VALUES ({placeholders}){duplicate_clause}",
        tuple(values[column] for column in columns),
    )
    key_predicate = " AND ".join(f"`{column}` = %s" for column in key_columns)
    cursor.execute(
        f"SELECT 1 FROM `{table}` WHERE {key_predicate}",
        tuple(values[column] for column in key_columns),
    )
    if cursor.fetchone() is None:
        raise ValueError("unique-key conflict does not match the row primary key")


def _preflight_csv(path: str) -> int:
    previous_table_index = -1
    row_count = 0
    with open(path, "r", encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if tuple(reader.fieldnames or ()) != CSV_HEADER:
            raise ValueError("CSV headers must be exactly: table_name,row_json")
        for line_number, csv_row in enumerate(reader, start=2):
            if None in csv_row:
                raise ValueError(f"line {line_number}: extra CSV fields are not allowed")
            table = str(csv_row.get("table_name") or "")
            _validate_import_row(table, str(csv_row.get("row_json") or ""), line_number)
            table_index = list(TABLE_COLUMNS).index(table)
            if table_index < previous_table_index:
                raise ValueError(
                    f"line {line_number}: tables must follow the export dependency order"
                )
            previous_table_index = table_index
            row_count += 1
    if row_count == 0:
        raise ValueError("CSV contains no data rows.")
    return row_count


def _import_csv(bucket: str, key: str) -> int:
    response = _s3_client().get_object(Bucket=bucket, Key=key)
    body = response["Body"]
    temp_path = ""
    try:
        with tempfile.NamedTemporaryFile(mode="wb", suffix=".csv", delete=False) as staged:
            temp_path = staged.name
            shutil.copyfileobj(body, staged, length=1024 * 1024)
        body.close()
        imported = _preflight_csv(temp_path)
        with database_connection() as connection:
            with connection.cursor() as cursor:
                _validate_database_schema(cursor)
        with database_transaction() as connection:
            with connection.cursor() as cursor:
                with open(temp_path, "r", encoding="utf-8-sig", newline="") as stream:
                    reader = csv.DictReader(stream)
                    for line_number, csv_row in enumerate(reader, start=2):
                        table = str(csv_row.get("table_name") or "")
                        row = _validate_import_row(
                            table, str(csv_row.get("row_json") or ""), line_number
                        )
                        try:
                            _upsert_row(cursor, table, row)
                        except Exception as exc:
                            raise ValueError(
                                f"line {line_number}: database write failed ({type(exc).__name__})"
                            ) from exc
        return imported
    finally:
        body.close()
        if temp_path and os.path.exists(temp_path):
            os.remove(temp_path)


def _archive_import(bucket: str, key: str, *, failed: bool, errors: list[str]) -> str:
    s3 = _s3_client()
    original_name = key.rsplit("/", 1)[-1]
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    prefix = "failed" if failed else "completed"
    archived_key = f"{prefix}/{timestamp}/{original_name}"
    s3.copy_object(
        Bucket=bucket,
        Key=archived_key,
        CopySource={"Bucket": bucket, "Key": key},
        ServerSideEncryption="AES256",
    )
    if failed:
        error_key = f"{prefix}/{timestamp}/{original_name}.errors.txt"
        s3.put_object(
            Bucket=bucket,
            Key=error_key,
            Body=("\n".join(errors) or "Import failed before row processing.").encode("utf-8"),
            ContentType="text/plain; charset=utf-8",
            ServerSideEncryption="AES256",
        )
    s3.delete_object(Bucket=bucket, Key=key)
    return archived_key


def _handle_import_event(event: dict[str, Any]) -> dict[str, Any]:
    detail = event.get("detail") or {}
    bucket = str((detail.get("bucket") or {}).get("name") or "")
    key = unquote_plus(str((detail.get("object") or {}).get("key") or ""))
    if not bucket or not key.startswith("imports/") or key.endswith("/"):
        raise ValueError("S3 import event must reference an object under imports/.")
    if bucket != BUCKET_NAME:
        raise ValueError("S3 import event came from an unexpected bucket.")

    failed = False
    errors: list[str] = []
    imported = 0
    try:
        imported = _import_csv(bucket, key)
        record("CsvImportRows", value=imported)
    except Exception as exc:
        failed = True
        safe_error = str(exc) if isinstance(exc, (ValueError, RuntimeError)) else type(exc).__name__
        errors.append(safe_error)
        logger.error(
            "CSV import failed.",
            extra={"bucket": bucket, "key": key, "error_type": type(exc).__name__},
        )
        record("CsvImportFailures")
    archived_key = _archive_import(bucket, key, failed=failed, errors=errors)
    logger.info(
        "CSV import file archived.",
        extra={
            "bucket": bucket,
            "key": archived_key,
            "row_count": imported,
            "status": "FAILED" if failed else "COMPLETED",
        },
    )
    return {
        "status": "FAILED" if failed else "COMPLETED",
        "bucket": bucket,
        "key": archived_key,
        "row_count": imported,
    }


@instrument
def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    if not BUCKET_NAME:
        raise RuntimeError("DATA_TRANSFER_BUCKET is not configured.")
    if event.get("source") == "aws.s3":
        return _handle_import_event(event)
    key = _export_database()
    return {"status": "COMPLETED", "bucket": BUCKET_NAME, "key": key}
