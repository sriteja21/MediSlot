"""
MediSlot Doctor Business Lambda Handler.

Responsibilities:
- Profile management (view, update, photo upload presigned URL)
- Consultation types (create, update, soft-delete)
- Availability patterns (list active, create, delete)
- Blackout dates (list with date range, add with duplicate check, delete)
- Doctor dashboard (aggregated profile, upcoming appointments, today's slots, patients served)

Security & Auth:
- Validates authorizer context from API Gateway (doctor_id = authorizer.userId)
- Role verification (doctor)
- Parameterized SQL for all database access
- Secrets are never logged
"""

import base64
import json
import logging
import os
import re
import uuid
from datetime import date, datetime, time as time_type, timedelta, timezone
from decimal import Decimal
from typing import Any
from urllib.parse import unquote
from zoneinfo import ZoneInfo

import boto3
import pymysql
from botocore.config import Config

from shared.database import database_transaction, execute_query, execute_write
from shared.notifications import publish_appointment_notification
from shared.photos import photo_url
from shared.slots import (
    get_slot_by_id,
    get_slots_table,
    local_day_utc_bounds,
    query_doctor_slots,
    release_slot_seat,
    slot_id_for_datetime,
)
from shared.waitlist import deactivate_slot_and_clear_waitlist
from shared.observability import instrument

# ============================================================
# LOGGING SETUP
# ============================================================

logger = logging.getLogger()
logger.setLevel(logging.INFO)

# ============================================================
# CONFIGURATION & CONSTANTS
# ============================================================

ENVIRONMENT = os.environ.get("ENVIRONMENT", "dev")
AWS_REGION = os.environ.get("AWS_REGION", "ap-south-1")

SLOT_MATERIALISER_FUNCTION_NAME = os.environ.get(
    "SLOT_MATERIALISER_FUNCTION_NAME",
    "",
)

PROFILE_PHOTO_BUCKET = (
    os.environ.get("PROFILE_PHOTO_BUCKET")
    or os.environ.get("PROFILE_PHOTOS_BUCKET")
)

ALLOWED_CONSULTATION_KINDS = {"QUICK", "STANDARD", "DETAILED", "HEALTH_CAMP"}

CORS_HEADERS = {
    "Content-Type": "application/json",
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Headers": "Content-Type,Authorization",
    "Access-Control-Allow-Methods": "GET,POST,PUT,PATCH,DELETE,OPTIONS",
}

ROUTE_METHODS = {
    "/doctors/me": {"GET", "PATCH"},
    "/doctors/me/photo-upload-url": {"GET"},
    "/doctors/me/consultation-types": {"POST"},
    "/doctors/me/consultation-types/{id}": {"PATCH", "DELETE"},
    "/doctors/me/availability": {"GET", "POST"},
    "/doctors/me/availability/{id}": {"PATCH", "DELETE"},
    "/doctors/me/blackouts": {"GET", "POST"},
    "/doctors/me/blackouts/{id}": {"DELETE"},
    "/doctors/me/dashboard": {"GET"},
    "/doctors/me/payments": {"GET"},
    "/doctors/me/refunds": {"GET"},
    "/doctors/me/appointments": {"GET"},
    "/doctors/me/slots/{id}": {"PATCH"},
}

# AWS resource singletons
_s3_client = None
_lambda_client = None


def get_s3_client():
    """Return cached boto3 S3 client."""
    global _s3_client
    if _s3_client is None:
        _s3_client = boto3.client("s3", region_name=AWS_REGION)
    return _s3_client


def trigger_slot_materialisation(doctor_id: str | None = None) -> None:
    global _lambda_client
    if not SLOT_MATERIALISER_FUNCTION_NAME:
        logger.warning("Slot materializer function name is not configured.")
        return

    if _lambda_client is None:
        _lambda_client = boto3.client(
            "lambda",
            region_name=AWS_REGION,
            config=Config(
                connect_timeout=3,
                read_timeout=5,
                retries={"mode": "standard", "total_max_attempts": 1},
            ),
        )

    try:
        _lambda_client.invoke(
            FunctionName=SLOT_MATERIALISER_FUNCTION_NAME,
            InvocationType="Event",
            Payload=json.dumps({"doctor_id": doctor_id}).encode() if doctor_id else b"{}",
        )
    except Exception:
        logger.exception("Could not trigger slot materialization.")


# ============================================================
# JSON SERIALIZATION HELPER
# ============================================================

class MediSlotJSONEncoder(json.JSONEncoder):
    """Custom JSON encoder handling Decimals, dates, and timedeltas."""

    def default(self, obj: Any) -> Any:
        if isinstance(obj, Decimal):
            return int(obj) if obj % 1 == 0 else float(obj)
        if isinstance(obj, (datetime, date)):
            return obj.isoformat()
        if isinstance(obj, timedelta):
            total_seconds = int(obj.total_seconds())
            hours, rem = divmod(total_seconds, 3600)
            minutes, seconds = divmod(rem, 60)
            return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
        if isinstance(obj, time_type):
            return obj.isoformat()
        if isinstance(obj, set):
            return list(obj)
        return super().default(obj)


def format_response(status_code: int, body: Any) -> dict[str, Any]:
    """Return a standard API Gateway response dictionary."""
    return {
        "statusCode": status_code,
        "headers": CORS_HEADERS,
        "body": json.dumps(body, cls=MediSlotJSONEncoder),
    }


# ============================================================
# REQUEST PARSING HELPERS
# ============================================================

def get_http_method(event: dict[str, Any] | None) -> str:
    """Extract and uppercase the HTTP method from API Gateway event."""
    if not isinstance(event, dict):
        return ""
    return (
        event.get("httpMethod")
        or (event.get("requestContext") or {}).get("http", {}).get("method")
        or ""
    ).upper()


def get_path(event: dict[str, Any] | None) -> str:
    """Extract the raw request path from API Gateway event."""
    if not isinstance(event, dict):
        return "/"
    return (
        event.get("path")
        or event.get("rawPath")
        or (event.get("requestContext") or {}).get("http", {}).get("path")
        or "/"
    )


def normalize_path(path: str) -> str:
    """Strip leading stage names and normalize trailing slashes."""
    if not path:
        return "/"
    path = path.strip()
    if not path.startswith("/"):
        path = "/" + path
    if path != "/":
        path = path.rstrip("/")

    # Strip stage prefix e.g. /dev/doctors/me -> /doctors/me
    parts = path.split("/")
    if len(parts) > 2 and parts[1].lower() in {"dev", "test", "prod", "v1", "v2"}:
        path = "/" + "/".join(parts[2:])

    return path


STATIC_ROUTES = {
    "photo-upload-url", "consultation-types", "availability", "blackouts",
    "dashboard", "payments", "refunds", "appointments",
}
RESOURCE_ROUTES = {"consultation-types", "availability", "blackouts", "slots"}


def parse_route(raw_path: str) -> tuple[str, str | None]:
    """Map a request path to its route pattern and optional resource ID."""
    path = normalize_path(raw_path)
    segments = [s for s in path.split("/") if s]
    if [part.lower() for part in segments[:2]] != ["doctors", "me"]:
        return (path, None)
    if len(segments) == 2:
        return ("/doctors/me", None)
    section = segments[2].lower()
    if len(segments) == 3 and section in STATIC_ROUTES:
        return (f"/doctors/me/{section}", None)
    if len(segments) == 4 and section in RESOURCE_ROUTES:
        return (f"/doctors/me/{section}/{{id}}", unquote(segments[3]))
    return (path, None)


def get_request_body(event: dict[str, Any] | None) -> dict[str, Any]:
    """Parse JSON request body from API Gateway event."""
    if not isinstance(event, dict):
        return {}

    body = event.get("body")
    if isinstance(body, dict):
        return body
    if not body:
        return {}

    if event.get("isBase64Encoded"):
        try:
            body = base64.b64decode(body).decode("utf-8")
        except Exception as exc:
            raise ValueError("Failed to decode base64 request body.") from exc

    try:
        parsed = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError, TypeError) as exc:
        raise ValueError("Request body must contain valid JSON.") from exc

    if not isinstance(parsed, dict):
        raise ValueError("Request body must be a JSON object.")

    return parsed


def get_doctor_specialisations(
    doctor_id: str,
    primary_id: int,
    primary_name: str | None,
) -> list[dict[str, Any]]:
    rows = execute_query(
        """
        SELECT s.specialization_id AS id, s.name
        FROM doctor_specializations ds
        JOIN specializations s ON s.specialization_id = ds.specialization_id
        WHERE ds.doctor_id = %s
        ORDER BY s.name ASC
        """,
        (doctor_id,),
    )
    if rows:
        return rows
    if primary_name:
        return [{"id": primary_id, "name": primary_name}]
    return []


# ============================================================
# ROUTE HANDLERS
# ============================================================

def get_doctor_profile(doctor_id: str) -> dict[str, Any]:
    """
    GET /doctors/me
    Retrieve the authenticated doctor's full profile including specialisation,
    hospital details, and spoken languages.
    """
    query = """
        SELECT
            d.doctor_id AS id,
            u.email,
            CONCAT_WS(' ', d.first_name, d.last_name) AS full_name,
            d.license_number AS licence_number,
            d.experience_years AS years_experience,
            d.qualification AS qualifications,
            d.phone_number AS phone,
            d.languages,
            d.is_verified,
            d.timezone,
            d.profile_image_key AS photo_s3_key,
            d.hospital_id,
            h.name AS hospital_name,
            h.address AS hospital_address,
            u.is_active,
            d.created_at,
            d.updated_at
        FROM doctors d
        JOIN users u ON u.user_id = d.user_id
        LEFT JOIN hospitals h ON d.hospital_id = h.hospital_id
        WHERE d.doctor_id = %s
    """
    rows = execute_query(query, (doctor_id,))
    if not rows:
        return format_response(404, {"error": "Doctor not found."})

    doctor = rows[0]
    doctor["specialisations"] = get_doctor_specialisations(doctor_id, 0, None)
    doctor["languages"] = [
        value.strip()
        for value in (doctor.get("languages") or "").split(",")
        if value.strip()
    ]

    doctor["is_active"] = bool(doctor["is_active"])
    doctor["years_experience"] = int(doctor["years_experience"] or 0)

    doctor["photo_url"] = photo_url(doctor.get("photo_s3_key"))

    return format_response(200, doctor)


def update_doctor_profile(doctor_id: str, body: dict[str, Any]) -> dict[str, Any]:
    """
    PATCH /doctors/me
    Update doctor profile fields: full_name, qualifications, years_experience,
    phone, languages list.
    """
    if not body:
        raise ValueError("Request body cannot be empty.")

    update_fields: list[str] = []
    update_values: list[Any] = []

    if "full_name" in body:
        full_name = body["full_name"]
        if not isinstance(full_name, str) or not full_name.strip():
            raise ValueError("Enter your full name.")
        name_parts = full_name.strip().split(maxsplit=1)
        update_fields.extend(["first_name = %s", "last_name = %s"])
        update_values.extend([name_parts[0][:100], name_parts[1][:100] if len(name_parts) > 1 else ""])

    if "qualifications" in body:
        qualifications = body["qualifications"]
        if qualifications is not None and not isinstance(qualifications, str):
            raise ValueError("qualifications must be a string or null.")
        update_fields.append("qualification = %s")
        update_values.append(qualifications.strip()[:500] if qualifications else None)

    if "years_experience" in body:
        years_exp = body["years_experience"]
        if isinstance(years_exp, bool) or not isinstance(years_exp, int) or not 0 <= years_exp <= 255:
            raise ValueError("Years of experience must be a whole number.")
        update_fields.append("experience_years = %s")
        update_values.append(years_exp)

    if "phone" in body:
        phone_val = body["phone"]
        if phone_val is not None and not isinstance(phone_val, str):
            raise ValueError("phone must be a string or null.")
        update_fields.append("phone_number = %s")
        update_values.append(phone_val.strip()[:20] if phone_val else None)

    languages_to_set = None
    if "languages" in body:
        languages_raw = body["languages"]
        if not isinstance(languages_raw, list):
            raise ValueError("Enter languages separated by commas.")
        languages_clean: list[str] = []
        for item in languages_raw:
            if not isinstance(item, str) or not item.strip():
                continue
            lang_str = item.strip()[:50]
            if lang_str not in languages_clean:
                languages_clean.append(lang_str)
        languages_to_set = languages_clean

    if not update_fields and languages_to_set is None:
        raise ValueError("No valid profile fields provided for update.")

    # Execute updates atomically in transaction
    with database_transaction() as conn:
        with conn.cursor() as cursor:
            if update_fields:
                sql = f"UPDATE doctors SET {', '.join(update_fields)} WHERE doctor_id = %s"
                cursor.execute(sql, (*update_values, doctor_id))

            if languages_to_set is not None:
                cursor.execute(
                    "UPDATE doctors SET languages = %s WHERE doctor_id = %s",
                    (", ".join(languages_to_set) or None, doctor_id),
                )

    # Return updated profile
    return get_doctor_profile(doctor_id)


def get_photo_upload_url(
    doctor_id: str,
    content_type: str,
) -> dict[str, Any]:
    """
    GET /doctors/me/photo-upload-url
    Generate a presigned S3 PUT URL for uploading doctor profile photo.
    """
    bucket = PROFILE_PHOTO_BUCKET
    if not bucket:
        raise RuntimeError("PROFILE_PHOTO_BUCKET environment variable is not configured.")

    extensions = {
        "image/jpeg": "jpg",
        "image/png": "png",
        "image/webp": "webp",
    }
    extension = extensions.get(content_type)
    if not extension:
        raise ValueError("Photo must be JPEG, PNG, or WebP.")

    s3_key = f"doctors/{doctor_id}/profile.{extension}"
    s3 = get_s3_client()

    upload_url = s3.generate_presigned_url(
        "put_object",
        Params={
            "Bucket": bucket,
            "Key": s3_key,
            "ContentType": content_type,
        },
        ExpiresIn=300,
    )

    execute_write(
        "UPDATE doctors SET profile_image_key = %s WHERE doctor_id = %s",
        (s3_key, doctor_id),
    )

    return format_response(
        200,
        {
            "upload_url": upload_url,
            "photo_key": s3_key,
            "expires_in": 300,
        },
    )


def create_consultation_type(doctor_id: str, body: dict[str, Any]) -> dict[str, Any]:
    """
    POST /doctors/me/consultation-types
    Add a fixed catalog consultation type to a doctor, with doctor-specific fee/capacity.
    """
    kind = body.get("kind")
    if not isinstance(kind, str) or kind.upper() not in ALLOWED_CONSULTATION_KINDS:
        raise ValueError(
            f"kind must be one of: {', '.join(sorted(ALLOWED_CONSULTATION_KINDS))}."
        )
    kind = kind.upper()

    catalog_rows = execute_query(
        """
        SELECT consultation_type_id, name, duration_minutes
        FROM consultation_catalog
        WHERE consultation_type_id = %s
        """,
        (kind,),
    )
    if not catalog_rows:
        raise ValueError("Selected consultation type is not in the fixed catalog.")
    catalog_type = catalog_rows[0]

    fee_amount = body.get("fee_amount")
    if fee_amount is None:
        raise ValueError("Enter a fee (use 0 for a free visit).")
    try:
        fee_decimal = Decimal(str(fee_amount))
        if fee_decimal < 0:
            raise ValueError()
    except Exception:
        raise ValueError("The fee must be 0 or more.")

    capacity = body.get("capacity")
    if kind == "HEALTH_CAMP":
        if capacity is None:
            capacity = 5
        elif (
            isinstance(capacity, bool)
            or not isinstance(capacity, int)
            or not 2 <= capacity <= 10
        ):
            raise ValueError("A health camp takes between 2 and 10 patients per slot.")
    else:
        if capacity is not None and capacity != 1:
            raise ValueError("This consultation type takes one patient per slot.")
        capacity = 1

    # Keep one consultation configuration per kind for each doctor.
    existing = execute_query(
        "SELECT consultation_type_id, is_active FROM consultation_types WHERE doctor_id = %s AND catalog_type_id = %s",
        (doctor_id, kind),
    )
    if existing and existing[0]["is_active"]:
        return format_response(
            409,
            {"error": f"You already offer {catalog_type['name']}. Edit its fee or seats instead of adding it again."},
        )
    if existing:
        execute_write(
            "UPDATE consultation_types SET fee = %s, capacity = %s, is_active = TRUE WHERE consultation_type_id = %s",
            (fee_decimal, capacity, existing[0]["consultation_type_id"]),
        )
        trigger_slot_materialisation(doctor_id)
        return format_response(200, {
            "id": existing[0]["consultation_type_id"],
            "doctor_id": doctor_id,
            "kind": catalog_type["name"],
            "catalog_type_id": kind,
            "duration_minutes": int(catalog_type["duration_minutes"]),
            "fee_amount": float(fee_decimal),
            "capacity": capacity,
            "is_active": True,
            "reactivated": True,
        })

    new_id = str(uuid.uuid4())
    execute_write(
        """
        INSERT INTO consultation_types (
            consultation_type_id, doctor_id, catalog_type_id, fee, capacity, is_active
        ) VALUES (%s, %s, %s, %s, %s, TRUE)
        """,
        (new_id, doctor_id, kind, fee_decimal, capacity),
    )
    trigger_slot_materialisation(doctor_id)

    created_record = {
        "id": new_id,
        "doctor_id": doctor_id,
        "kind": catalog_type["name"],
        "catalog_type_id": kind,
        "duration_minutes": int(catalog_type["duration_minutes"]),
        "fee_amount": float(fee_decimal),
        "capacity": capacity,
        "is_active": True,
    }
    return format_response(201, created_record)


def update_consultation_type(
    doctor_id: str,
    ct_id: str,
    body: dict[str, Any],
) -> dict[str, Any]:
    """
    PATCH /doctors/me/consultation-types/{id}
    Update doctor-specific fee, capacity, or active status. Duration is fixed in the catalog.
    """
    rows = execute_query(
        """
         SELECT ct.consultation_type_id, ct.doctor_id,
             catalog.name AS kind, catalog.duration_minutes,
             ct.fee AS fee_amount, ct.capacity, ct.is_active
         FROM consultation_types ct
         JOIN consultation_catalog catalog
           ON catalog.consultation_type_id = ct.catalog_type_id
         WHERE ct.consultation_type_id = %s AND ct.doctor_id = %s
        """,
        (ct_id, doctor_id),
    )
    if not rows:
        return format_response(404, {"error": "Consultation type not found."})

    existing = rows[0]
    kind = existing["kind"]
    update_clauses: list[str] = []
    params: list[Any] = []

    if "fee_amount" in body:
        try:
            fee_decimal = Decimal(str(body["fee_amount"]))
            if fee_decimal < 0:
                raise ValueError()
        except Exception:
            raise ValueError("The fee must be 0 or more.")
        update_clauses.append("fee = %s")
        params.append(fee_decimal)

    if "duration_minutes" in body:
        raise ValueError("The length of each consultation type is fixed and cannot be changed.")

    if "capacity" in body:
        cap = body["capacity"]
        if kind == "HEALTH_CAMP":
            if isinstance(cap, bool) or not isinstance(cap, int) or not 2 <= cap <= 10:
                raise ValueError("A health camp takes between 2 and 10 patients per slot.")
        else:
            if cap != 1:
                raise ValueError("This consultation type takes one patient per slot.")
        update_clauses.append("capacity = %s")
        params.append(cap)

    if "is_active" in body:
        is_act = body["is_active"]
        if not isinstance(is_act, bool):
            raise ValueError("is_active must be a boolean.")
        update_clauses.append("is_active = %s")
        params.append(is_act)

    if not update_clauses:
        raise ValueError("No valid fields provided for update.")

    sql = f"UPDATE consultation_types SET {', '.join(update_clauses)} WHERE consultation_type_id = %s AND doctor_id = %s"
    params.extend([ct_id, doctor_id])
    execute_write(sql, tuple(params))
    trigger_slot_materialisation(doctor_id)

    # Fetch updated record
    updated_rows = execute_query(
        """
         SELECT ct.consultation_type_id AS id, ct.doctor_id,
             catalog.name AS kind, catalog.consultation_type_id AS catalog_type_id,
             catalog.mode, catalog.duration_minutes,
             ct.fee AS fee_amount, ct.capacity, ct.is_active
         FROM consultation_types ct
         JOIN consultation_catalog catalog
           ON catalog.consultation_type_id = ct.catalog_type_id
         WHERE ct.consultation_type_id = %s AND ct.doctor_id = %s
        """,
        (ct_id, doctor_id),
    )
    record = updated_rows[0]
    record["fee_amount"] = float(record["fee_amount"])
    record["is_active"] = bool(record["is_active"])
    record["capacity"] = int(record["capacity"])
    record["duration_minutes"] = int(record["duration_minutes"])

    return format_response(200, record)


def delete_consultation_type(doctor_id: str, ct_id: str) -> dict[str, Any]:
    """
    DELETE /doctors/me/consultation-types/{id}
    Soft-delete consultation type by setting is_active=false.
    """
    rows = execute_query(
        "SELECT consultation_type_id AS id, is_active FROM consultation_types WHERE consultation_type_id = %s AND doctor_id = %s",
        (ct_id, doctor_id),
    )
    if not rows:
        return format_response(404, {"error": "Consultation type not found."})

    execute_write(
        "UPDATE consultation_types SET is_active = FALSE WHERE consultation_type_id = %s AND doctor_id = %s",
        (ct_id, doctor_id),
    )
    trigger_slot_materialisation(doctor_id)
    return format_response(
        200,
        {
            "message": "Consultation type deactivated successfully.",
            "id": ct_id,
            "is_active": False,
        },
    )


def list_availability(doctor_id: str) -> dict[str, Any]:
    """
    GET /doctors/me/availability
    List active recurring availability patterns for the doctor.
    """
    query = """
        SELECT
            ap.pattern_id AS id,
            ct.doctor_id,
            ap.day_of_week,
            ap.start_time AS start_local_time,
            ap.end_time AS end_local_time,
            ap.consultation_type_id,
            catalog.name AS consultation_type_name,
            catalog.duration_minutes,
            ct.fee AS fee_amount,
            ct.capacity,
            ap.is_active,
            ap.updated_at
        FROM availability_patterns ap
        JOIN consultation_types ct ON ap.consultation_type_id = ct.consultation_type_id
        JOIN consultation_catalog catalog ON catalog.consultation_type_id = ct.catalog_type_id
        WHERE ct.doctor_id = %s AND ap.is_active = TRUE
        ORDER BY ap.day_of_week ASC, ap.start_time ASC
    """
    rows = execute_query(query, (doctor_id,))
    for r in rows:
        r["is_active"] = bool(r["is_active"])
        if r["fee_amount"] is not None:
            r["fee_amount"] = float(r["fee_amount"])
        for time_key in ("start_local_time", "end_local_time"):
            r[time_key] = _time_text(r[time_key])

    return format_response(200, rows)


def _validate_time_str(time_str: Any, field_name: str) -> str:
    """Validate and normalize HH:MM or HH:MM:SS string."""
    if not isinstance(time_str, str) or not time_str.strip():
        raise ValueError("Enter a start and end time.")
    time_str = time_str.strip()

    pattern = r"^([01]\d|2[0-3]):[0-5]\d(:[0-5]\d)?$"
    if not re.fullmatch(pattern, time_str):
        raise ValueError("Times must be in 24-hour HH:MM format.")

    parts = time_str.split(":")
    h = int(parts[0])
    m = int(parts[1])
    s = int(parts[2]) if len(parts) == 3 else 0
    return f"{h:02d}:{m:02d}:{s:02d}"


DAY_NAMES = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]


def _time_text(value: Any) -> str:
    """Normalise a MySQL TIME value (PyMySQL returns timedelta) to HH:MM:SS."""
    if isinstance(value, timedelta):
        hours, remainder = divmod(int(value.total_seconds()), 3600)
        minutes, seconds = divmod(remainder, 60)
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
    if isinstance(value, time_type):
        return value.strftime("%H:%M:%S")
    return str(value)


def times_overlap(start_a: str, end_a: str, start_b: str, end_b: str) -> bool:
    """Return true when two HH:MM[:SS] windows overlap on the same day."""
    def to_minutes(value: str) -> int:
        parts = value.split(":")
        hours = int(parts[0])
        minutes = int(parts[1])
        seconds = int(parts[2]) if len(parts) > 2 else 0
        return hours * 60 * 60 + minutes * 60 + seconds

    return to_minutes(start_a) < to_minutes(end_b) and to_minutes(start_b) < to_minutes(end_a)


def find_overlapping_availability_pattern(
    doctor_id: str,
    day_of_week: int,
    start_local_time: str,
    end_local_time: str,
    ignore_pattern_id: str | None = None,
) -> dict[str, Any] | None:
    """Return an existing pattern on the same day that overlaps the window."""
    query = """
        SELECT ap.pattern_id AS id, ap.start_time AS start_local_time,
               ap.end_time AS end_local_time, catalog.name AS consultation_type_name
        FROM availability_patterns ap
        JOIN consultation_types ct ON ct.consultation_type_id = ap.consultation_type_id
        JOIN consultation_catalog catalog ON catalog.consultation_type_id = ct.catalog_type_id
        WHERE ct.doctor_id = %s AND ap.day_of_week = %s AND ap.is_active = TRUE
    """
    params: list[Any] = [doctor_id, day_of_week]
    if ignore_pattern_id:
        query += " AND ap.pattern_id != %s"
        params.append(ignore_pattern_id)
    query += " ORDER BY ap.start_time ASC"

    for row in execute_query(query, tuple(params)):
        row["start_local_time"] = _time_text(row["start_local_time"])
        row["end_local_time"] = _time_text(row["end_local_time"])
        if times_overlap(start_local_time, end_local_time, row["start_local_time"], row["end_local_time"]):
            return row
    return None


def overlap_message(day_of_week: int, overlap: dict[str, Any]) -> str:
    """Tell the doctor exactly which existing window is in the way."""
    return (
        f"These hours overlap your {DAY_NAMES[day_of_week]} "
        f"{overlap['start_local_time'][:5]}–{overlap['end_local_time'][:5]} "
        f"({overlap.get('consultation_type_name') or 'consultation'}) window. "
        "Pick times that do not overlap, or edit that window instead. "
        "You can have several windows on the same day."
    )


def _future_doctor_appointments(doctor_id: str) -> list[dict[str, Any]]:
    return execute_query(
        """
        SELECT a.appointment_datetime, a.consultation_type_id,
               catalog.duration_minutes
        FROM appointments a
        JOIN consultation_types ct
          ON ct.consultation_type_id = a.consultation_type_id
        JOIN consultation_catalog catalog
          ON catalog.consultation_type_id = ct.catalog_type_id
        WHERE a.doctor_id = %s
          AND a.appointment_datetime >= UTC_TIMESTAMP(3)
          AND a.appointment_status IN ('PENDING', 'CONFIRMED')
        ORDER BY a.appointment_datetime ASC
        """,
        (doctor_id,),
    )


def _time_from_database(value: Any) -> time_type:
    if isinstance(value, timedelta):
        total_seconds = int(value.total_seconds())
        hours, remainder = divmod(total_seconds, 3600)
        minutes, seconds = divmod(remainder, 60)
        return time_type(hours, minutes, seconds)
    if isinstance(value, time_type):
        return value
    return time_type.fromisoformat(str(value))


def _availability_conflicts(
    doctor_id: str,
    *,
    old_consultation_type_id: str,
    old_day_of_week: int,
    old_start_time: Any,
    old_end_time: Any,
    timezone_name: str,
    new_consultation_type_id: str | None = None,
    new_day_of_week: int | None = None,
    new_start_time: str | None = None,
    new_end_time: str | None = None,
) -> list[datetime]:
    doctor_timezone = ZoneInfo(timezone_name or "UTC")
    old_start = _time_from_database(old_start_time)
    old_end = _time_from_database(old_end_time)
    new_start = _time_from_database(new_start_time) if new_start_time else None
    new_end = _time_from_database(new_end_time) if new_end_time else None
    conflicts = []

    for appointment in _future_doctor_appointments(doctor_id):
        if str(appointment["consultation_type_id"]) != old_consultation_type_id:
            continue
        appointment_start = appointment["appointment_datetime"]
        if appointment_start.tzinfo is None:
            appointment_start = appointment_start.replace(tzinfo=timezone.utc)
        local_start = appointment_start.astimezone(doctor_timezone)
        if (local_start.weekday() + 1) % 7 != old_day_of_week:
            continue
        local_end = local_start + timedelta(
            minutes=int(appointment["duration_minutes"])
        )
        if local_start.time() >= old_end or local_end.time() <= old_start:
            continue

        remains_available = (
            new_consultation_type_id == old_consultation_type_id
            and new_day_of_week == old_day_of_week
            and new_start is not None
            and new_end is not None
            and local_start.time() >= new_start
            and local_end.date() == local_start.date()
            and local_end.time() <= new_end
        )
        if not remains_available:
            conflicts.append(local_start)
    return conflicts


def _blackout_appointment_conflicts(
    doctor_id: str,
    start_utc: datetime,
    end_utc: datetime,
    *,
    cursor: Any = None,
) -> list[dict[str, Any]]:
    query = """
        SELECT a.appointment_id, a.patient_id, a.appointment_datetime,
               a.consultation_type_id, p.payment_id, p.payment_status,
               p.amount AS payment_amount
        FROM appointments a
        JOIN consultation_types ct
          ON ct.consultation_type_id = a.consultation_type_id
        JOIN consultation_catalog catalog
          ON catalog.consultation_type_id = ct.catalog_type_id
        LEFT JOIN payments p ON p.appointment_id = a.appointment_id
        WHERE a.doctor_id = %s
          AND a.appointment_status IN ('PENDING', 'CONFIRMED')
          AND a.appointment_datetime < %s
          AND DATE_ADD(
              a.appointment_datetime,
              INTERVAL catalog.duration_minutes MINUTE
          ) > %s
        ORDER BY a.appointment_datetime ASC
    """
    parameters = (
        doctor_id,
        end_utc.replace(tzinfo=None),
        start_utc.replace(tzinfo=None),
    )
    if cursor is None:
        return execute_query(query, parameters)
    cursor.execute(query + " FOR UPDATE", parameters)
    return list(cursor.fetchall())


def create_availability(doctor_id: str, body: dict[str, Any]) -> dict[str, Any]:
    """
    POST /doctors/me/availability
    Create a recurring availability pattern: day_of_week (0-6, Sunday=0), start_local_time,
    end_local_time, consultation_type_id.
    """
    day_of_week = body.get("day_of_week")
    if (
        isinstance(day_of_week, bool)
        or not isinstance(day_of_week, int)
        or not 0 <= day_of_week <= 6
    ):
        raise ValueError("Choose a day of the week.")

    start_local_time = _validate_time_str(body.get("start_local_time"), "start_local_time")
    end_local_time = _validate_time_str(body.get("end_local_time"), "end_local_time")

    if end_local_time <= start_local_time:
        raise ValueError("The end time must be after the start time.")

    existing_overlap = find_overlapping_availability_pattern(
        doctor_id,
        day_of_week,
        start_local_time,
        end_local_time,
    )
    if existing_overlap:
        return format_response(409, {"error": overlap_message(day_of_week, existing_overlap)})

    ct_id = body.get("consultation_type_id")
    if not isinstance(ct_id, str) or not ct_id.strip():
        raise ValueError("Choose a consultation type.")
    ct_id = ct_id.strip()

    # Validate consultation type belongs to doctor and is active
    ct_rows = execute_query(
        "SELECT consultation_type_id FROM consultation_types WHERE consultation_type_id = %s AND doctor_id = %s AND is_active = TRUE",
        (ct_id, doctor_id),
    )
    if not ct_rows:
        return format_response(
            400,
            {"error": "That consultation type is turned off. Turn it on, or choose another type."},
        )

    pattern_id = str(uuid.uuid4())
    execute_write(
        """
        INSERT INTO availability_patterns (
            pattern_id, consultation_type_id, day_of_week, start_time, end_time, is_active
        ) VALUES (%s, %s, %s, %s, %s, TRUE)
        """,
        (pattern_id, ct_id, day_of_week, start_local_time, end_local_time),
    )
    trigger_slot_materialisation(doctor_id)

    created_pattern = {
        "id": pattern_id,
        "doctor_id": doctor_id,
        "day_of_week": day_of_week,
        "start_local_time": start_local_time,
        "end_local_time": end_local_time,
        "consultation_type_id": ct_id,
        "is_active": True,
    }
    return format_response(201, created_pattern)


def delete_availability(doctor_id: str, pattern_id: str) -> dict[str, Any]:
    """
    DELETE /doctors/me/availability/{id}
    Delete an availability pattern.
    """
    rows = execute_query(
        """
        SELECT ap.pattern_id, ap.consultation_type_id, ap.day_of_week,
               ap.start_time, ap.end_time, d.timezone
        FROM availability_patterns ap
        JOIN consultation_types ct ON ct.consultation_type_id = ap.consultation_type_id
        JOIN doctors d ON d.doctor_id = ct.doctor_id
        WHERE ap.pattern_id = %s AND ct.doctor_id = %s
        """,
        (pattern_id, doctor_id),
    )
    if not rows:
        return format_response(404, {"error": "Availability pattern not found."})

    pattern = rows[0]
    conflicts = _availability_conflicts(
        doctor_id,
        old_consultation_type_id=str(pattern["consultation_type_id"]),
        old_day_of_week=int(pattern["day_of_week"]),
        old_start_time=pattern["start_time"],
        old_end_time=pattern["end_time"],
        timezone_name=str(pattern.get("timezone") or "UTC"),
    )
    if conflicts:
        return format_response(
            409,
            {
                "error": (
                    f"These hours have {len(conflicts)} upcoming "
                    f"booking{'s' if len(conflicts) != 1 else ''}. "
                    "Cancel those appointments from Appointments first, then remove the hours."
                )
            },
        )

    execute_write(
        "DELETE FROM availability_patterns WHERE pattern_id = %s",
        (pattern_id,),
    )
    trigger_slot_materialisation(doctor_id)
    return format_response(
        200,
        {
            "message": "Availability pattern deleted successfully.",
            "id": pattern_id,
        },
    )


def update_availability(
    doctor_id: str,
    pattern_id: str,
    body: dict[str, Any],
) -> dict[str, Any]:
    if not body:
        raise ValueError("Request body cannot be empty.")

    existing_rows = execute_query(
        """
        SELECT ap.pattern_id, ap.consultation_type_id, ap.day_of_week,
               ap.start_time, ap.end_time, d.timezone
        FROM availability_patterns ap
        JOIN consultation_types ct ON ct.consultation_type_id = ap.consultation_type_id
        JOIN doctors d ON d.doctor_id = ct.doctor_id
        WHERE ap.pattern_id = %s AND ct.doctor_id = %s
        """,
        (pattern_id, doctor_id),
    )
    if not existing_rows:
        return format_response(404, {"error": "Availability pattern not found."})

    day_of_week = body.get("day_of_week")
    if (
        isinstance(day_of_week, bool)
        or not isinstance(day_of_week, int)
        or not 0 <= day_of_week <= 6
    ):
        raise ValueError("Choose a day of the week.")

    start_local_time = _validate_time_str(body.get("start_local_time"), "start_local_time")
    end_local_time = _validate_time_str(body.get("end_local_time"), "end_local_time")
    if end_local_time <= start_local_time:
        raise ValueError("The end time must be after the start time.")

    existing_overlap = find_overlapping_availability_pattern(
        doctor_id,
        day_of_week,
        start_local_time,
        end_local_time,
        pattern_id,
    )
    if existing_overlap:
        return format_response(409, {"error": overlap_message(day_of_week, existing_overlap)})

    consultation_type_id = body.get("consultation_type_id")
    if not isinstance(consultation_type_id, str) or not consultation_type_id.strip():
        raise ValueError("Choose a consultation type.")
    consultation_type_id = consultation_type_id.strip()

    consultation_rows = execute_query(
        """
        SELECT consultation_type_id FROM consultation_types
        WHERE consultation_type_id = %s AND doctor_id = %s AND is_active = TRUE
        """,
        (consultation_type_id, doctor_id),
    )
    if not consultation_rows:
        raise ValueError("That consultation type is turned off. Turn it on, or choose another type.")

    existing_pattern = existing_rows[0]
    conflicts = _availability_conflicts(
        doctor_id,
        old_consultation_type_id=str(existing_pattern["consultation_type_id"]),
        old_day_of_week=int(existing_pattern["day_of_week"]),
        old_start_time=existing_pattern["start_time"],
        old_end_time=existing_pattern["end_time"],
        timezone_name=str(existing_pattern.get("timezone") or "UTC"),
        new_consultation_type_id=consultation_type_id,
        new_day_of_week=day_of_week,
        new_start_time=start_local_time,
        new_end_time=end_local_time,
    )
    if conflicts:
        first_conflict = conflicts[0].strftime("%Y-%m-%d %H:%M")
        return format_response(
            409,
            {
                "error": (
                    f"Cannot edit this availability pattern: "
                    f"{len(conflicts)} future appointment(s) would fall outside "
                    f"the updated schedule (first: {first_conflict}). "
                    "Cancel those appointments first."
                )
            },
        )

    execute_write(
        """
        UPDATE availability_patterns
        SET day_of_week = %s,
            start_time = %s,
            end_time = %s,
            consultation_type_id = %s
        WHERE pattern_id = %s
        """,
        (
            day_of_week,
            start_local_time,
            end_local_time,
            consultation_type_id,
            pattern_id,
        ),
    )
    trigger_slot_materialisation(doctor_id)
    return format_response(
        200,
        {
            "id": pattern_id,
            "doctor_id": doctor_id,
            "day_of_week": day_of_week,
            "start_local_time": start_local_time,
            "end_local_time": end_local_time,
            "consultation_type_id": consultation_type_id,
        },
    )


def list_blackouts(doctor_id: str, query_params: dict[str, str]) -> dict[str, Any]:
    """
    GET /doctors/me/blackouts
    List blackout dates. Optional ?from=YYYY-MM-DD&to=YYYY-MM-DD filtering.
    """
    from_date = query_params.get("from")
    to_date = query_params.get("to")

    parsed_from = None
    parsed_to = None
    try:
        if from_date:
            parsed_from = datetime.strptime(from_date.strip(), "%Y-%m-%d").date()
        if to_date:
            parsed_to = datetime.strptime(to_date.strip(), "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError("Blackout date filters must use YYYY-MM-DD format.") from exc

    doctor_rows = execute_query(
        "SELECT timezone FROM doctors WHERE doctor_id = %s", (doctor_id,)
    )
    timezone_name = str(doctor_rows[0].get("timezone") or "UTC") if doctor_rows else "UTC"
    doctor_timezone = ZoneInfo(timezone_name)
    rows = execute_query(
        """
        SELECT blackout_id AS id, doctor_id, start_datetime, end_datetime, reason
        FROM blackout_dates
        WHERE doctor_id = %s
        ORDER BY start_datetime ASC
        """,
        (doctor_id,),
    )

    filtered_rows = []
    for row in rows:
        start_value = row["start_datetime"]
        end_value = row["end_datetime"]
        start_utc = start_value.replace(tzinfo=timezone.utc) if start_value.tzinfo is None else start_value
        end_utc = end_value.replace(tzinfo=timezone.utc) if end_value.tzinfo is None else end_value
        local_start = start_utc.astimezone(doctor_timezone)
        blackout_date = local_start.date()
        if parsed_from and blackout_date < parsed_from:
            continue
        if parsed_to and blackout_date > parsed_to:
            continue
        row["blackout_date"] = blackout_date.isoformat()
        row["start_datetime"] = start_utc.isoformat()
        row["end_datetime"] = end_utc.isoformat()
        filtered_rows.append(row)

    return format_response(200, filtered_rows)


def create_blackout(doctor_id: str, body: dict[str, Any]) -> dict[str, Any]:
    """
    POST /doctors/me/blackouts
    Add a blackout date, optionally cancelling overlapping bookings by consent.
    Cancellation, successful-payment refunds, and blackout creation share one
    database transaction; slot hand-over and notifications follow the commit.
    """
    blackout_date_raw = body.get("blackout_date")
    if not isinstance(blackout_date_raw, str) or not blackout_date_raw.strip():
        raise ValueError("Choose a date.")

    try:
        b_date = datetime.strptime(blackout_date_raw.strip(), "%Y-%m-%d").date()
    except ValueError:
        raise ValueError("That date is not valid.")

    reason = body.get("reason")
    if reason is not None and not isinstance(reason, str):
        raise ValueError("reason must be a string or null.")
    clean_reason = reason.strip()[:200] if reason else None

    doctor_rows = execute_query(
        "SELECT timezone FROM doctors WHERE doctor_id = %s", (doctor_id,)
    )
    if not doctor_rows:
        return format_response(404, {"error": "Doctor not found."})
    doctor_timezone = ZoneInfo(str(doctor_rows[0].get("timezone") or "UTC"))
    local_start = datetime.combine(b_date, time_type.min, tzinfo=doctor_timezone)
    local_end = datetime.combine(
        b_date + timedelta(days=1), time_type.min, tzinfo=doctor_timezone
    )
    start_utc = local_start.astimezone(timezone.utc).replace(tzinfo=None)
    end_utc = local_end.astimezone(timezone.utc).replace(tzinfo=None)

    blackout_id = str(uuid.uuid4())
    confirm_appointments = body.get("confirm_cancel_appointments") is True
    cancelled_appointments: list[dict[str, Any]] = []
    duplicate_blackout = False
    conflict_count = 0
    refund_total = Decimal("0.00")
    with database_transaction() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT blackout_id AS id
                FROM blackout_dates
                WHERE doctor_id = %s AND start_datetime < %s AND end_datetime > %s
                LIMIT 1 FOR UPDATE
                """,
                (doctor_id, end_utc, start_utc),
            )
            duplicate_blackout = bool(cursor.fetchall())
            if not duplicate_blackout:
                cancelled_appointments = _blackout_appointment_conflicts(
                    doctor_id,
                    start_utc,
                    end_utc,
                    cursor=cursor,
                )
                conflict_count = len(cancelled_appointments)

                if not conflict_count or confirm_appointments:
                    for appointment in cancelled_appointments:
                        cursor.execute(
                            """
                            UPDATE appointments
                            SET appointment_status = 'CANCELLED_BY_DOCTOR',
                                cancelled_at = UTC_TIMESTAMP(3)
                            WHERE appointment_id = %s
                              AND appointment_status IN ('PENDING', 'CONFIRMED')
                            """,
                            (appointment["appointment_id"],),
                        )
                        if cursor.rowcount != 1:
                            raise RuntimeError(
                                "An appointment changed while the blackout was being created."
                            )

                        if (
                            appointment.get("payment_id")
                            and appointment.get("payment_status") == "SUCCESS"
                        ):
                            amount = Decimal(str(appointment.get("payment_amount") or 0))
                            if amount > 0:
                                cursor.execute(
                                    """
                                    INSERT INTO refunds
                                        (refund_id, payment_id, refund_amount, refund_status)
                                    VALUES (%s, %s, %s, 'PENDING')
                                    """,
                                    (
                                        str(uuid.uuid4()),
                                        appointment["payment_id"],
                                        amount,
                                    ),
                                )
                                refund_total += amount

                    cursor.execute(
                        """
                        INSERT INTO blackout_dates
                            (blackout_id, doctor_id, start_datetime, end_datetime, reason)
                        VALUES (%s, %s, %s, %s, %s)
                        """,
                        (blackout_id, doctor_id, start_utc, end_utc, clean_reason),
                    )

    if duplicate_blackout:
        return format_response(
            409,
            {"error": f"{b_date.strftime('%a %d %b %Y')} is already a day off."},
        )
    if conflict_count and not confirm_appointments:
        return format_response(
            409,
            {
                "code": "appointments_require_confirmation",
                "appointment_count": conflict_count,
                "error": (
                    f"{conflict_count} appointment"
                    f"{'s' if conflict_count != 1 else ''} overlap "
                    f"{b_date.strftime('%a %d %b %Y')}."
                ),
            },
        )

    waitlist_cleanup_failures = 0
    blackout_slots: dict[str, dict[str, Any]] = {}
    try:
        blackout_slots = {
            str(slot["slot_id"]): slot
            for slot in query_doctor_slots(
                doctor_id,
                start_utc.replace(tzinfo=timezone.utc),
                end_utc.replace(tzinfo=timezone.utc),
            )
        }
    except Exception:
        logger.exception("Could not load slots to close for blackout %s.", blackout_id)
        waitlist_cleanup_failures += 1

    for slot in blackout_slots.values():
        try:
            deactivate_slot_and_clear_waitlist(
                slot,
                reason="BLACKOUT",
                manual=False,
            )
        except Exception:
            logger.exception("Could not close slot %s for blackout %s.", slot["slot_id"], blackout_id)
            waitlist_cleanup_failures += 1

    seat_release_failures = 0
    for appointment in cancelled_appointments:
        appointment_start = appointment["appointment_datetime"]
        if appointment_start.tzinfo is None:
            appointment_start = appointment_start.replace(tzinfo=timezone.utc)
        try:
            slot_id = slot_id_for_datetime(
                str(appointment["consultation_type_id"]),
                appointment_start,
            )
            slot = blackout_slots.get(slot_id) or get_slot_by_id(slot_id)
            if slot:
                release_slot_seat(slot)
            else:
                seat_release_failures += 1
                logger.warning(
                    "Slot for blackout-cancelled appointment %s is missing.",
                    appointment["appointment_id"],
                )
        except Exception:
            seat_release_failures += 1
            logger.exception(
                "Seat release failed for blackout-cancelled appointment %s.",
                appointment["appointment_id"],
            )
        try:
            publish_appointment_notification(
                appointment_id=str(appointment["appointment_id"]),
                event_type="APPOINTMENT_CANCELLED_BY_DOCTOR",
                patient_id=str(appointment["patient_id"]),
                consultation_type_id=str(appointment["consultation_type_id"]),
                appointment_datetime=appointment_start,
                message=(
                    "Your doctor cancelled this appointment because they are "
                    "unavailable on this date. A full refund has been initiated "
                    "for successful payments."
                ),
            )
        except Exception:
            logger.exception(
                "Cancellation notification failed for appointment %s.",
                appointment["appointment_id"],
            )

    trigger_slot_materialisation(doctor_id)

    created_blackout = {
        "id": blackout_id,
        "doctor_id": doctor_id,
        "blackout_date": b_date.isoformat(),
        "reason": clean_reason,
        "appointments_cancelled": len(cancelled_appointments),
        "refund_amount": refund_total,
        "seat_handover_failures": seat_release_failures,
        "waitlist_cleanup_failures": waitlist_cleanup_failures,
    }
    return format_response(201, created_blackout)


def _slot_interval_utc(slot: dict[str, Any]) -> tuple[datetime, datetime]:
    try:
        start = datetime.fromisoformat(str(slot["start_time"]).replace("Z", "+00:00"))
        end = datetime.fromisoformat(str(slot["end_time"]).replace("Z", "+00:00"))
    except (KeyError, ValueError) as exc:
        raise ValueError("This slot has invalid start or end times.") from exc
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    return start.astimezone(timezone.utc), end.astimezone(timezone.utc)


def _slot_matches_active_availability(
    doctor_id: str,
    slot: dict[str, Any],
    start_utc: datetime,
    end_utc: datetime,
) -> bool:
    rows = execute_query(
        """
        SELECT d.timezone, ap.day_of_week, ap.start_time, ap.end_time
        FROM consultation_types ct
        JOIN doctors d ON d.doctor_id = ct.doctor_id
        JOIN availability_patterns ap
          ON ap.consultation_type_id = ct.consultation_type_id
        WHERE ct.consultation_type_id = %s
          AND ct.doctor_id = %s
          AND ct.is_active = TRUE
          AND ap.is_active = TRUE
        """,
        (str(slot["consultation_type_id"]), doctor_id),
    )
    for pattern in rows:
        timezone_name = str(pattern.get("timezone") or "UTC")
        doctor_timezone = timezone.utc if timezone_name == "UTC" else ZoneInfo(timezone_name)
        local_start = start_utc.astimezone(doctor_timezone)
        local_end = end_utc.astimezone(doctor_timezone)
        if (
            (local_start.weekday() + 1) % 7 == int(pattern["day_of_week"])
            and local_start.time() >= _time_from_database(pattern["start_time"])
            and local_end.date() == local_start.date()
            and local_end.time() <= _time_from_database(pattern["end_time"])
        ):
            return True
    return False


def _slot_has_blackout(
    doctor_id: str,
    start_utc: datetime,
    end_utc: datetime,
) -> bool:
    rows = execute_query(
        """
        SELECT blackout_id
        FROM blackout_dates
        WHERE doctor_id = %s
          AND start_datetime < %s
          AND end_datetime > %s
        LIMIT 1
        """,
        (
            doctor_id,
            end_utc.replace(tzinfo=None),
            start_utc.replace(tzinfo=None),
        ),
    )
    return bool(rows)


def _slot_has_overlapping_appointments(
    doctor_id: str,
    slot: dict[str, Any],
    start_utc: datetime,
    end_utc: datetime,
) -> bool:
    rows = execute_query(
        """
        SELECT a.appointment_id
        FROM appointments a
        JOIN consultation_types ct
          ON ct.consultation_type_id = a.consultation_type_id
        JOIN consultation_catalog catalog
          ON catalog.consultation_type_id = ct.catalog_type_id
        WHERE a.doctor_id = %s
          AND a.appointment_status IN ('PENDING', 'CONFIRMED')
          AND a.appointment_datetime < %s
          AND DATE_ADD(
              a.appointment_datetime,
              INTERVAL catalog.duration_minutes MINUTE
          ) > %s
          AND NOT (
              a.consultation_type_id = %s
              AND a.appointment_datetime = %s
          )
        LIMIT 1
        """,
        (
            doctor_id,
            end_utc.replace(tzinfo=None),
            start_utc.replace(tzinfo=None),
            str(slot["consultation_type_id"]),
            start_utc.replace(tzinfo=None),
        ),
    )
    return bool(rows)


def update_doctor_slot(
    doctor_id: str,
    slot_id: str,
    body: dict[str, Any],
) -> dict[str, Any]:
    is_active = body.get("is_active")
    if not isinstance(is_active, bool):
        raise ValueError("is_active must be true or false.")
    slot = get_slot_by_id(slot_id)
    if not slot or str(slot.get("doctor_id")) != str(doctor_id):
        return format_response(404, {"error": "Slot not found."})

    start_utc, end_utc = _slot_interval_utc(slot)
    if start_utc <= datetime.now(timezone.utc):
        return format_response(409, {"error": "Past or started slots cannot be changed."})

    if not is_active:
        if int(slot.get("booked_count") or 0) > 0:
            return format_response(
                409,
                {"error": "Cancel the appointment first; a booked slot cannot be manually closed."},
            )
        entries_removed, offers_removed = deactivate_slot_and_clear_waitlist(slot)
        return format_response(200, {
            "message": "Slot closed to new bookings and its waitlist cleared.",
            "slot_id": slot_id,
            "waitlist_entries_removed": entries_removed,
            "offers_removed": offers_removed,
        })

    if not slot.get("doctor_inactive"):
        return format_response(
            409,
            {"error": "Only a slot previously closed by you can be reactivated."},
        )
    if not _slot_matches_active_availability(doctor_id, slot, start_utc, end_utc):
        return format_response(
            409,
            {"error": "This slot is outside your active availability or its consultation type is inactive."},
        )
    if _slot_has_blackout(doctor_id, start_utc, end_utc):
        return format_response(409, {"error": "This slot falls during a blackout."})
    if _slot_has_overlapping_appointments(doctor_id, slot, start_utc, end_utc):
        return format_response(409, {"error": "Another appointment overlaps this slot."})

    try:
        get_slots_table().update_item(
            Key={
                "doctor_id": str(slot["doctor_id"]),
                "slot_sk": str(slot["slot_sk"]),
            },
            UpdateExpression=(
                "SET is_active = :active, is_blocked = :unblocked, "
                "inactive_reason = :reason, doctor_inactive = :doctor_active"
            ),
            ConditionExpression=(
                "doctor_inactive = :doctor_inactive AND is_active = :inactive"
            ),
            ExpressionAttributeValues={
                ":active": True,
                ":inactive": False,
                ":unblocked": False,
                ":reason": "NONE",
                ":doctor_active": False,
                ":doctor_inactive": True,
            },
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return format_response(409, {"error": "This slot has changed; refresh the schedule and retry."})
        raise

    trigger_slot_materialisation(doctor_id)
    return format_response(200, {
        "message": "Slot reactivated for bookings. Its previous waitlist was not restored.",
        "slot_id": slot_id,
        "is_active": True,
    })


def delete_blackout(doctor_id: str, blackout_id: str) -> dict[str, Any]:
    """
    DELETE /doctors/me/blackouts/{id}
    Delete a blackout date.
    """
    rows = execute_query(
        "SELECT blackout_id AS id FROM blackout_dates WHERE blackout_id = %s AND doctor_id = %s",
        (blackout_id, doctor_id),
    )
    if not rows:
        return format_response(404, {"error": "Blackout date not found."})

    execute_write(
        "DELETE FROM blackout_dates WHERE blackout_id = %s AND doctor_id = %s",
        (blackout_id, doctor_id),
    )
    trigger_slot_materialisation(doctor_id)
    return format_response(
        200,
        {
            "message": "Blackout date deleted successfully.",
            "id": blackout_id,
        },
    )


def get_dashboard(doctor_id: str) -> dict[str, Any]:
    """
    GET /doctors/me/dashboard
    Aggregate dashboard: profile summary, upcoming appointments count,
    today's slots count, and total patients served.
    """
    # 1. Profile summary
    profile_query = """
        SELECT
            d.doctor_id AS id,
            u.email,
            CONCAT_WS(' ', d.first_name, d.last_name) AS full_name,
            d.license_number AS licence_number,
            d.experience_years AS years_experience,
            d.qualification AS qualifications,
            d.phone_number AS phone,
            d.languages,
            d.is_verified,
            d.profile_image_key AS photo_s3_key,
            d.hospital_id,
            h.name AS hospital_name,
            h.address AS hospital_address,
            d.timezone,
            u.is_active
        FROM doctors d
        JOIN users u ON u.user_id = d.user_id
        LEFT JOIN hospitals h ON d.hospital_id = h.hospital_id
        WHERE d.doctor_id = %s
    """
    profile_rows = execute_query(profile_query, (doctor_id,))
    if not profile_rows:
        return format_response(404, {"error": "Doctor not found."})

    profile = profile_rows[0]
    profile["specialisations"] = get_doctor_specialisations(doctor_id, 0, None)
    profile["is_active"] = bool(profile["is_active"])
    profile["years_experience"] = int(profile["years_experience"] or 0)
    profile["languages"] = [
        value.strip()
        for value in (profile.get("languages") or "").split(",")
        if value.strip()
    ]

    # 2. Upcoming appointments count (CONFIRMED in future)
    upcoming_query = """
        SELECT COUNT(*) AS cnt
                FROM appointments a
                WHERE a.doctor_id = %s
                    AND a.appointment_status = 'CONFIRMED'
                    AND a.appointment_datetime >= UTC_TIMESTAMP()
    """
    upcoming_rows = execute_query(upcoming_query, (doctor_id,))
    upcoming_appointments_count = int(upcoming_rows[0]["cnt"]) if upcoming_rows else 0

    # 3. Today's slots count from DynamoDB gsi_doctor_time
    today_slots_count = 0
    timezone_name = str(profile.get("timezone") or "UTC")
    local_today = datetime.now(ZoneInfo(timezone_name)).date()
    utc_start, utc_end = local_day_utc_bounds(local_today, timezone_name)

    today_appointments_rows = execute_query(
        """
        SELECT COUNT(*) AS cnt
                FROM appointments a
                WHERE a.doctor_id = %s
                    AND a.appointment_status = 'CONFIRMED'
                    AND a.appointment_datetime >= %s
                    AND a.appointment_datetime < %s
        """,
        (doctor_id, utc_start.replace(tzinfo=None), utc_end.replace(tzinfo=None)),
    )
    today_appointments_count = (
        int(today_appointments_rows[0]["cnt"])
        if today_appointments_rows
        else 0
    )

    try:
        today_slots_count = len(query_doctor_slots(doctor_id, utc_start, utc_end))
    except Exception as exc:
        logger.warning("Could not query DynamoDB for dashboard today's slots: %s", exc)
        rds_slots = execute_query(
            """
                        SELECT COUNT(DISTINCT CONCAT(a.consultation_type_id, '#',
                                             UNIX_TIMESTAMP(a.appointment_datetime))) AS cnt
                        FROM appointments a
                        WHERE a.doctor_id = %s
                            AND a.appointment_datetime >= %s
                            AND a.appointment_datetime < %s
            """,
            (doctor_id, utc_start.replace(tzinfo=None), utc_end.replace(tzinfo=None)),
        )
        today_slots_count = int(rds_slots[0]["cnt"]) if rds_slots else 0

    # 4. Total patients served (distinct patients with COMPLETED appointments)
    patients_query = """
                SELECT COUNT(DISTINCT a.patient_id) AS cnt
                FROM appointments a
                WHERE a.doctor_id = %s
                    AND a.appointment_status = 'COMPLETED'
    """
    patients_rows = execute_query(patients_query, (doctor_id,))
    total_patients_served = int(patients_rows[0]["cnt"]) if patients_rows else 0

    active_types_rows = execute_query(
        """
        SELECT COUNT(*) AS cnt
        FROM consultation_types
        WHERE doctor_id = %s AND is_active = TRUE
        """,
        (doctor_id,),
    )
    active_consultation_types = int(active_types_rows[0]["cnt"]) if active_types_rows else 0

    recent_appointments = execute_query(
        """
        SELECT
            a.appointment_id AS id,
            a.patient_id,
            CONCAT_WS(' ', p.first_name, p.last_name) AS patient_name,
            a.appointment_datetime AS slot_start_utc,
            a.appointment_status AS status,
            COALESCE(
                                latest_payment.amount,
                ct.fee
            ) AS fee_amount,
            catalog.name AS consultation_type_name
        FROM appointments a
        LEFT JOIN patients p ON p.patient_id = a.patient_id
        JOIN consultation_types ct ON ct.consultation_type_id = a.consultation_type_id
        JOIN consultation_catalog catalog ON catalog.consultation_type_id = ct.catalog_type_id
        LEFT JOIN (
            SELECT appointment_id, amount
            FROM (
                SELECT p.appointment_id, p.amount, p.payment_status,
                       ROW_NUMBER() OVER (
                           PARTITION BY p.appointment_id
                           ORDER BY p.created_at DESC, p.payment_id DESC
                       ) AS row_num
                FROM payments p
            ) ranked_payments
            WHERE row_num = 1 AND payment_status = 'SUCCESS'
        ) latest_payment ON latest_payment.appointment_id = a.appointment_id
        WHERE a.doctor_id = %s
        ORDER BY a.created_at DESC
        LIMIT 8
        """,
        (doctor_id,),
    )
    for appointment in recent_appointments:
        appointment["fee_amount"] = float(appointment["fee_amount"] or 0)

    dashboard_data = {
        "profile_summary": profile,
        "doctor_name": profile["full_name"],
        "today_appointments": today_appointments_count,
        "active_consultation_types": active_consultation_types,
        "recent_appointments": recent_appointments,
        "upcoming_appointments": upcoming_appointments_count,
        "total_patients_served": total_patients_served,
    }
    return format_response(200, dashboard_data)


def get_doctor_payments(doctor_id: str) -> dict[str, Any]:
    """Return payment ledger rows scoped to the authenticated doctor's appointments."""
    payments = execute_query(
        """
        SELECT
            pay.payment_id,
            pay.appointment_id,
            pay.amount,
            pay.payment_status,
            pay.payment_method,
            pay.created_at,
            a.appointment_datetime AS appointment_time,
            a.appointment_status,
            CONCAT_WS(' ', p.first_name, p.last_name) AS patient_name,
            catalog.name AS consultation_type_name
        FROM payments pay
        JOIN appointments a ON a.appointment_id = pay.appointment_id
        JOIN consultation_types ct ON ct.consultation_type_id = a.consultation_type_id
        JOIN consultation_catalog catalog ON catalog.consultation_type_id = ct.catalog_type_id
        LEFT JOIN patients p ON p.patient_id = a.patient_id
        WHERE a.doctor_id = %s
        ORDER BY pay.created_at DESC
        """,
        (doctor_id,),
    )
    return format_response(200, {"payments": payments})


def get_doctor_refunds(doctor_id: str) -> dict[str, Any]:
    """Return refund ledger rows scoped to the authenticated doctor's appointments."""
    refunds = execute_query(
        """
        SELECT
            r.refund_id,
            r.refund_amount,
            r.refund_status,
            r.created_at,
            pay.payment_id,
            pay.payment_method,
            pay.amount AS payment_amount,
            a.appointment_id,
            a.appointment_datetime AS appointment_time,
            a.appointment_status,
            CONCAT_WS(' ', p.first_name, p.last_name) AS patient_name,
            catalog.name AS consultation_type_name
        FROM refunds r
        JOIN payments pay ON pay.payment_id = r.payment_id
        JOIN appointments a ON a.appointment_id = pay.appointment_id
        JOIN consultation_types ct ON ct.consultation_type_id = a.consultation_type_id
        JOIN consultation_catalog catalog ON catalog.consultation_type_id = ct.catalog_type_id
        LEFT JOIN patients p ON p.patient_id = a.patient_id
        WHERE a.doctor_id = %s
        ORDER BY r.created_at DESC
        """,
        (doctor_id,),
    )
    return format_response(200, {"refunds": refunds})


APPOINTMENT_VIEWS = {
    # view: (WHERE clause on a.*, ORDER BY). Fixed strings, never user input.
    "upcoming": ("a.appointment_status = 'CONFIRMED' AND a.appointment_datetime >= UTC_TIMESTAMP(3)",
                 "a.appointment_datetime ASC"),
    "to_close": ("a.appointment_status = 'CONFIRMED' AND a.appointment_datetime < UTC_TIMESTAMP(3)",
                 "a.appointment_datetime DESC"),
    "past": ("a.appointment_status IN ('COMPLETED', 'NO_SHOW')",
             "a.appointment_datetime DESC"),
    "cancelled": ("a.appointment_status IN ('CANCELLED', 'CANCELLED_BY_PATIENT', 'CANCELLED_BY_DOCTOR')",
                  "a.appointment_datetime DESC"),
}


def list_doctor_appointments(doctor_id: str, query_params: dict[str, str]) -> dict[str, Any]:
    """
    GET /doctors/me/appointments?view=upcoming|to_close|past|cancelled
    One page of the doctor's appointments plus the count for every view.
    """
    view = str(query_params.get("view") or "upcoming").lower()
    if view not in APPOINTMENT_VIEWS:
        raise ValueError("Unknown appointment view.")
    where, order = APPOINTMENT_VIEWS[view]

    counts_row = execute_query(
        "SELECT " + ", ".join(
            f"SUM(CASE WHEN {clause} THEN 1 ELSE 0 END) AS `{name}`"
            for name, (clause, _) in APPOINTMENT_VIEWS.items()
        ) + " FROM appointments a WHERE a.doctor_id = %s",
        (doctor_id,),
    )
    counts = {name: int((counts_row[0] if counts_row else {}).get(name) or 0) for name in APPOINTMENT_VIEWS}

    rows = execute_query(
        f"""
        SELECT a.appointment_id AS id,
               a.appointment_datetime AS slot_start_utc,
               a.appointment_status AS status,
               a.reschedule_count,
               CONCAT_WS(' ', p.first_name, p.last_name) AS patient_name,
               p.phone_number AS patient_phone,
               catalog.name AS consultation_type_name,
               catalog.duration_minutes,
               pay.amount AS fee_amount,
               pay.payment_status,
               (SELECT SUM(r.refund_amount) FROM refunds r WHERE r.payment_id = pay.payment_id) AS refund_amount
        FROM appointments a
        JOIN consultation_types ct ON ct.consultation_type_id = a.consultation_type_id
        JOIN consultation_catalog catalog ON catalog.consultation_type_id = ct.catalog_type_id
        LEFT JOIN patients p ON p.patient_id = a.patient_id
        LEFT JOIN payments pay ON pay.appointment_id = a.appointment_id
        WHERE a.doctor_id = %s AND {where}
        ORDER BY {order}
        LIMIT 200
        """,
        (doctor_id,),
    )
    for row in rows:
        start = row["slot_start_utc"]
        if isinstance(start, datetime) and start.tzinfo is None:
            row["slot_start_utc"] = start.replace(tzinfo=timezone.utc).isoformat()
        row["fee_amount"] = float(row["fee_amount"] or 0)
        row["refund_amount"] = float(row["refund_amount"] or 0)
    return format_response(200, {"view": view, "counts": counts, "appointments": rows})


# ============================================================
# MAIN ENTRY POINT
# ============================================================

@instrument
def lambda_handler(event: dict[str, Any] | None, context: Any = None) -> dict[str, Any]:
    """
    MediSlot Doctor Business Lambda entry point.
    Dispatches API Gateway requests based on HTTP method and path.
    """
    if not isinstance(event, dict):
        event = {}

    method = get_http_method(event)
    raw_path = get_path(event)

    logger.info("Doctor Lambda invoked: method=%s, path=%s", method, raw_path)

    try:
        # Handle CORS OPTIONS preflight directly
        if method == "OPTIONS":
            return format_response(200, {"status": "ok"})

        # Authorizer verification
        authorizer = (event.get("requestContext") or {}).get("authorizer") or {}
        doctor_id = authorizer.get("userId")
        role = authorizer.get("role")

        if not doctor_id:
            logger.warning("Unauthorized request: missing authorizer userId.")
            return format_response(401, {"error": "Unauthorized: Missing authentication context."})

        if role and role.lower() != "doctor":
            logger.warning("Forbidden request: role '%s' is not doctor.", role)
            return format_response(403, {"error": "Forbidden: Doctor role required."})

        # Route matching
        route_pattern, resource_id = parse_route(raw_path)

        if route_pattern not in ROUTE_METHODS:
            logger.warning("Route not found: %s (raw: %s)", route_pattern, raw_path)
            return format_response(404, {"error": f"Route not found: {raw_path}"})

        if method not in ROUTE_METHODS[route_pattern]:
            logger.warning("Method not allowed: %s for %s", method, route_pattern)
            return format_response(
                405,
                {"error": f"Method {method} not allowed for {raw_path}"},
            )

        logger.info(
            "Doctor route accepted.",
            extra={"method": method, "route": route_pattern},
        )
        body = get_request_body(event)
        query_params = event.get("queryStringParameters") or {}

        # Route dispatch
        if route_pattern == "/doctors/me":
            if method == "GET":
                return get_doctor_profile(doctor_id)
            elif method == "PATCH":
                return update_doctor_profile(doctor_id, body)

        elif route_pattern == "/doctors/me/photo-upload-url":
            return get_photo_upload_url(
                doctor_id,
                str(query_params.get("content_type") or ""),
            )

        elif route_pattern == "/doctors/me/consultation-types":
            if method == "POST":
                return create_consultation_type(doctor_id, body)

        elif route_pattern == "/doctors/me/consultation-types/{id}":
            if not resource_id:
                return format_response(400, {"error": "Consultation type ID is required in URL path."})
            if method == "PATCH":
                return update_consultation_type(doctor_id, resource_id, body)
            elif method == "DELETE":
                return delete_consultation_type(doctor_id, resource_id)

        elif route_pattern == "/doctors/me/availability":
            if method == "GET":
                return list_availability(doctor_id)
            elif method == "POST":
                return create_availability(doctor_id, body)

        elif route_pattern == "/doctors/me/availability/{id}":
            if not resource_id:
                return format_response(400, {"error": "Availability pattern ID is required in URL path."})
            if method == "PATCH":
                return update_availability(doctor_id, resource_id, body)
            return delete_availability(doctor_id, resource_id)

        elif route_pattern == "/doctors/me/blackouts":
            if method == "GET":
                return list_blackouts(doctor_id, query_params)
            elif method == "POST":
                return create_blackout(doctor_id, body)

        elif route_pattern == "/doctors/me/blackouts/{id}":
            if not resource_id:
                return format_response(400, {"error": "Blackout date ID is required in URL path."})
            return delete_blackout(doctor_id, resource_id)

        elif route_pattern == "/doctors/me/slots/{id}":
            if not resource_id:
                return format_response(400, {"error": "Slot ID is required in URL path."})
            return update_doctor_slot(doctor_id, resource_id, body)

        elif route_pattern == "/doctors/me/dashboard":
            return get_dashboard(doctor_id)

        elif route_pattern == "/doctors/me/payments":
            return get_doctor_payments(doctor_id)

        elif route_pattern == "/doctors/me/refunds":
            return get_doctor_refunds(doctor_id)

        elif route_pattern == "/doctors/me/appointments":
            return list_doctor_appointments(doctor_id, query_params)

        return format_response(404, {"error": f"Route not found: {raw_path}"})

    except ValueError as exc:
        logger.info("Validation error: %s", exc)
        return format_response(400, {"error": str(exc)})

    except pymysql.err.IntegrityError as exc:
        logger.info("Integrity conflict: %s", exc)
        return format_response(409, {
            "error": "This clashes with something you already have (for example, hours for the same "
                     "consultation type starting at the same time). Change it and try again."
        })

    except Exception as exc:
        logger.exception("Internal error handling request: %s", exc)
        return format_response(500, {"error": "Something went wrong on our side. Please try again in a moment."})
