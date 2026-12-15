"""
MediSlot EC2 Flask Application

Provides the Doctor Web Portal interface and proxies authenticated requests
to the MediSlot API Gateway. Access and refresh tokens are stored in secure
HttpOnly cookies with automatic token refresh on 401 responses.
"""

import logging
import os
import re
import secrets
import uuid
from functools import wraps
from typing import Any
from urllib.parse import quote

import requests
from flask import (
    Flask,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.middleware.proxy_fix import ProxyFix

# ============================================================
# APP CONFIGURATION
# ============================================================

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("medislot_ec2_app")

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY")
if not app.secret_key:
    raise RuntimeError("SECRET_KEY must be configured for the Flask application.")
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "true").lower() in {"true", "1"}
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=COOKIE_SECURE,
)

API_BASE_URL = os.environ.get(
    "API_BASE_URL",
    "http://localhost:3000",
).rstrip("/")


# ============================================================
# COOKIE & API CALL HELPERS
# ============================================================

def api_call(
    method: str,
    path: str,
    json_body: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    """
    Proxy an HTTP call to the API Gateway using the Bearer token in cookies.

    If the API Gateway returns 401, attempts to refresh the access token using
    the refresh_token cookie, retries the request once upon success, and sets
    the new token in Flask's request context for subsequent cookie updating.
    """
    token = request.cookies.get("access_token")
    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "X-Correlation-Id": g.correlation_id,
    }
    headers.update(extra_headers or {})
    if token:
        headers["Authorization"] = f"Bearer {token}"

    url = f"{API_BASE_URL}{path}"

    try:
        resp = requests.request(
            method=method,
            url=url,
            headers=headers,
            json=json_body,
            params=params,
            timeout=15,
        )
        status_code = resp.status_code
        try:
            data = resp.json()
        except Exception:
            data = {"message": resp.text or f"HTTP {status_code}"}
    except requests.RequestException as exc:
        logger.warning("API connection failed. url=%s correlation_id=%s exc=%s", url, g.correlation_id, exc)
        return 503, {
            "message": "MediSlot is temporarily unreachable. Please try again shortly.",
        }

    # Handle 401 Unauthorized by attempting a token refresh
    if status_code == 401:
        refresh_token = request.cookies.get("refresh_token")
        if refresh_token:
            logger.info("Attempting access token refresh after 401 response")
            try:
                refresh_resp = requests.post(
                    f"{API_BASE_URL}/auth/refresh",
                    json={"refresh_token": refresh_token},
                    headers={"X-Correlation-Id": g.correlation_id},
                    timeout=10,
                )
                if refresh_resp.status_code == 200:
                    refresh_data = refresh_resp.json()
                    new_access_token = refresh_data.get("access_token")
                    if new_access_token:
                        # Store in g so @app.after_request writes the updated cookie
                        g.new_access_token = new_access_token
                        headers["Authorization"] = f"Bearer {new_access_token}"

                        # Retry the original request once
                        retry_resp = requests.request(
                            method=method,
                            url=url,
                            headers=headers,
                            json=json_body,
                            params=params,
                            timeout=15,
                        )
                        try:
                            retry_data = retry_resp.json()
                        except Exception:
                            retry_data = {"message": retry_resp.text or f"HTTP {retry_resp.status_code}"}
                        return retry_resp.status_code, retry_data
            except requests.RequestException as ref_exc:
                logger.warning("Refresh token attempt failed: %s", ref_exc)

    return status_code, data


CORRELATION_ID = re.compile(r"[A-Za-z0-9._:-]{8,64}")


@app.before_request
def assign_correlation_id():
    """One ID per browser request, sent to the API and echoed back for support."""
    incoming = request.headers.get("X-Correlation-Id", "").strip()
    g.correlation_id = incoming if CORRELATION_ID.fullmatch(incoming) else f"req-{uuid.uuid4()}"


@app.after_request
def echo_correlation_id(response):
    response.headers["X-Correlation-Id"] = getattr(g, "correlation_id", "")
    return response


@app.after_request
def update_cookies_after_refresh(response):
    """If a new access token was issued during a 401 refresh, update the cookie."""
    new_token = getattr(g, "new_access_token", None)
    if new_token:
        response.set_cookie(
            "access_token",
            new_token,
            httponly=True,
            samesite="Lax",
            secure=COOKIE_SECURE,
            max_age=15 * 60,
        )
    return response


def login_required(f):
    """Ensure a doctor session exists before serving a doctor page."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        access_token = request.cookies.get("access_token")
        refresh_token = request.cookies.get("refresh_token")
        if (not access_token and not refresh_token) or session.get("role") != "doctor":
            flash("Please sign in with a doctor account to continue.", "warning")
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return decorated_function


def patient_required(f):
    """Ensure a patient session exists before serving patient pages."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        access_token = request.cookies.get("access_token")
        refresh_token = request.cookies.get("refresh_token")
        if (not access_token and not refresh_token) or session.get("role") != "patient":
            flash("Please sign in with a patient account to continue.", "warning")
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return decorated_function


# ============================================================
# PUBLIC AUTHENTICATION ROUTES
# ============================================================

@app.route("/", methods=["GET"])
def index():
    """Send authenticated users to the dashboard for their role."""
    if session.get("role") == "doctor":
        return redirect(url_for("doctor_dashboard"))
    if session.get("role") == "patient":
        return redirect(url_for("patient_dashboard"))
    return redirect(url_for("login"))


@app.route("/healthz", methods=["GET"])
def health_check():
    return {"status": "ok"}, 200


@app.route("/login", methods=["GET", "POST"])
def login():
    """Render the role-selecting login form or authenticate the selected role."""
    if request.method == "GET":
        if session.get("role") in {"doctor", "patient"}:
            return redirect(url_for("index"))
        selected_role = request.args.get("role", "patient").lower()
        if selected_role not in {"doctor", "patient"}:
            selected_role = "patient"
        return render_template("login.html", selected_role=selected_role)

    email = request.form.get("email", "").strip()
    password = request.form.get("password", "")
    selected_role = request.form.get("role", "patient").strip().lower()

    if selected_role not in {"doctor", "patient"}:
        flash("Select whether you are signing in as a patient or doctor.", "danger")
        return redirect(url_for("login"))

    if not email or not password:
        flash("Email and password are required.", "danger")
        return redirect(url_for("login", role=selected_role))

    status, res = api_call(
        "POST",
        f"/auth/{selected_role}s/login",
        json_body={"email": email, "password": password},
    )

    if status == 200 and "access_token" in res:
        user = res.get("user") or {}
        role = user.get("role")
        if role not in {"doctor", "patient"}:
            flash("This account has an unsupported role.", "danger")
            return redirect(url_for("login"))

        access_token = res["access_token"]
        refresh_token = res.get("refresh_token")
        expires_in = int(res.get("expires_in", 900))
        refresh_expires_in = int(res.get("refresh_expires_in", 7 * 86400))

        session.clear()
        session["role"] = role
        session["user_id"] = user.get("user_id")
        resp = redirect(url_for("index"))
        resp.set_cookie(
            "access_token",
            access_token,
            httponly=True,
            samesite="Lax",
            secure=COOKIE_SECURE,
            max_age=expires_in,
        )
        if refresh_token:
            resp.set_cookie(
                "refresh_token",
                refresh_token,
                httponly=True,
                samesite="Lax",
                secure=COOKIE_SECURE,
                max_age=refresh_expires_in,
            )
        flash("Welcome back! You have successfully signed in.", "success")
        return resp

    error_msg = res.get("message") or "Invalid email or password. Please try again."
    flash(error_msg, "danger")
    return redirect(url_for("login", role=selected_role))


@app.route("/register", methods=["GET", "POST"])
def register():
    """Render the role-selecting registration form or create the selected account."""
    status, options = 200, {"specialisations": [], "hospitals": []}
    if request.method == "GET":
        status, options = api_call("GET", "/auth/registration-options")
        if status != 200:
            logger.warning("Could not load doctor registration options. status=%s", status)
            flash("Doctor registration options are temporarily unavailable.", "warning")

        selected_role = request.args.get("role", "patient").lower()
        if selected_role not in {"doctor", "patient"}:
            selected_role = "patient"

        return render_template(
            "register.html",
            specialisations=options.get("specialisations", []),
            hospitals=options.get("hospitals", []),
            selected_role=selected_role,
        )

    selected_role = request.form.get("role", "patient").strip().lower()
    if selected_role not in {"doctor", "patient"}:
        flash("Select whether you are registering as a patient or doctor.", "danger")
        return redirect(url_for("register"))

    full_name = request.form.get("full_name", "").strip()
    email = request.form.get("email", "").strip()
    password = request.form.get("password", "")

    payload = {"full_name": full_name, "email": email, "password": password}
    if selected_role == "patient":
        payload.update(
            {
                "date_of_birth": request.form.get("date_of_birth", "").strip(),
                "gender": request.form.get("gender", "").strip() or None,
                "phone": request.form.get("phone", "").strip() or None,
                "emergency_contact_name": request.form.get("emergency_contact_name", "").strip() or None,
                "emergency_contact_phone": request.form.get("emergency_contact_phone", "").strip() or None,
            }
        )
    else:
        specialisation_ids_raw = request.form.getlist("specialisation_ids")
        hospital_id = request.form.get("hospital_id", "").strip()
        years_experience_raw = request.form.get("years_experience", "0").strip()
        qualifications = request.form.get("qualifications", "").strip()
        timezone_name = request.form.get("timezone", "Asia/Kolkata").strip() or "Asia/Kolkata"

        try:
            specialisation_ids = [int(value) for value in specialisation_ids_raw]
            years_experience = int(years_experience_raw)
        except ValueError:
            flash("Select valid specialisations and enter a valid experience value.", "danger")
            return redirect(url_for("register", role=selected_role))

        if not specialisation_ids:
            flash("Select at least one specialisation.", "danger")
            return redirect(url_for("register", role=selected_role))

        payload.update(
            {
                "licence_number": request.form.get("licence_number", "").strip(),
                "specialisation_id": specialisation_ids[0],
                "specialisation_ids": specialisation_ids,
                "hospital_id": hospital_id,
                "years_experience": years_experience,
                "qualifications": qualifications or None,
                "timezone": timezone_name,
            }
        )

    status, res = api_call(
        "POST",
        f"/auth/{selected_role}s/register",
        json_body=payload,
    )

    if status in (200, 201):
        flash(f"Your {selected_role} account has been registered. Please sign in.", "success")
        return redirect(url_for("login", role=selected_role))

    error_msg = res.get("message") or "Registration failed. Please verify your details and try again."
    flash(error_msg, "danger")
    return redirect(url_for("register", role=selected_role))


@app.route("/logout", methods=["POST"])
def logout():
    """Revoke active tokens and clear cookies."""
    refresh_token = request.cookies.get("refresh_token")
    if refresh_token:
        try:
            api_call("POST", "/auth/logout", json_body={"refresh_token": refresh_token})
        except Exception as exc:
            logger.warning("Logout notification to API Gateway failed: %s", exc)

    resp = redirect(url_for("login"))
    session.clear()
    resp.delete_cookie("access_token")
    resp.delete_cookie("refresh_token")
    flash("You have been signed out successfully.", "info")
    return resp


# ============================================================
# DOCTOR DASHBOARD PAGES (HTML)
# ============================================================

@app.route("/doctor/dashboard", methods=["GET"])
@login_required
def doctor_dashboard():
    """Serve the doctor main dashboard overview."""
    return render_template("doctor/dashboard.html", active_page="dashboard")


def get_doctor_timezone() -> str:
    status, profile = api_call("GET", "/doctors/me")
    return profile.get("timezone", "UTC") if status == 200 else "UTC"


@app.route("/doctor/payments", methods=["GET"])
@login_required
def doctor_payments():
    return render_template(
        "doctor/payments.html",
        active_page="payments",
        doctor_timezone=get_doctor_timezone(),
    )


@app.route("/doctor/refunds", methods=["GET"])
@login_required
def doctor_refunds():
    return render_template(
        "doctor/refunds.html",
        active_page="refunds",
        doctor_timezone=get_doctor_timezone(),
    )


@app.route("/patient/dashboard", methods=["GET"])
@patient_required
def patient_dashboard():
    return render_template("patient/dashboard.html", active_page="dashboard")


@app.route("/patient/profile", methods=["GET"])
@patient_required
def patient_profile():
    return render_template("patient/profile.html", active_page="profile")


@app.route("/patient/doctors", methods=["GET"])
@patient_required
def patient_doctors():
    return render_template("patient/doctors.html", active_page="doctors")


@app.route("/patient/doctors/<doctor_id>", methods=["GET"])
@patient_required
def patient_doctor_profile(doctor_id: str):
    return render_template(
        "patient/doctor_profile.html",
        active_page="doctors",
        doctor_id=doctor_id,
    )


@app.route("/patient/appointments", methods=["GET"])
@patient_required
def patient_appointments():
    return render_template("patient/appointments.html", active_page="appointments")


@app.route("/patient/payments", methods=["GET"])
@patient_required
def patient_payments():
    return render_template("patient/payments.html", active_page="payments")


@app.route("/patient/waitlists", methods=["GET"])
@patient_required
def patient_waitlists():
    return render_template("patient/waitlists.html", active_page="waitlists")



@app.route("/doctor/appointments", methods=["GET"])
@login_required
def doctor_appointments():
    return render_template(
        "doctor/appointments.html",
        active_page="appointments",
        doctor_timezone=get_doctor_timezone(),
    )



@app.route("/doctor/profile", methods=["GET"])
@login_required
def doctor_profile():
    """Serve the doctor profile view & edit page."""
    return render_template("doctor/profile.html", active_page="profile")


@app.route("/doctor/consultation-types", methods=["GET"])
@login_required
def doctor_consultation_types():
    """Serve the consultation types management page."""
    return render_template("doctor/consultation_types.html", active_page="consultation_types")


@app.route("/doctor/availability", methods=["GET"])
@login_required
def doctor_availability():
    """Serve the weekly availability patterns configuration page."""
    return render_template("doctor/availability.html", active_page="availability")


@app.route("/doctor/blackouts", methods=["GET"])
@login_required
def doctor_blackouts():
    """Serve the blackout dates management page."""
    return render_template("doctor/blackouts.html", active_page="blackouts")


@app.route("/doctor/schedule", methods=["GET"])
@login_required
def doctor_schedule():
    """Serve the daily schedule timeline page."""
    return render_template(
        "doctor/schedule.html",
        active_page="schedule",
        doctor_timezone=get_doctor_timezone(),
    )


# ============================================================
# JSON PROXY ENDPOINTS (called by page JavaScript)
#
# One table maps each browser-facing URL to its API Gateway route. Every
# entry checks the signed-in role, so a patient session can never call a
# doctor route through the portal (the API authorizer enforces it too).
# ============================================================

def _number(value: Any, cast: type) -> Any:
    if value in (None, ""):
        return value
    try:
        return cast(value)
    except (TypeError, ValueError):
        return value  # the API returns a clear 400 for bad input


def _coerce(*fields: tuple[str, type]):
    def apply(data: dict[str, Any]) -> dict[str, Any]:
        for name, cast in fields:
            if name in data:
                data[name] = _number(data[name], cast)
        return data
    return apply


CONSULTATION_NUMBERS = _coerce(("duration_minutes", int), ("capacity", int), ("fee_amount", float))
AVAILABILITY_NUMBERS = _coerce(("day_of_week", int))

# (browser URL, allowed methods, role, upstream path or None to reuse the
#  request method, upstream method override, body transform)
PROXY_ROUTES: list[tuple[str, list[str], str, str, str | None, Any]] = [
    # Doctor configuration
    ("/doctor/profile/update", ["POST"], "doctor", "/doctors/me", "PATCH", None),
    ("/doctor/consultation-types/create", ["POST"], "doctor", "/doctors/me/consultation-types", None, CONSULTATION_NUMBERS),
    ("/doctor/consultation-types/<item_id>/update", ["POST"], "doctor", "/doctors/me/consultation-types/{item_id}", "PATCH", CONSULTATION_NUMBERS),
    ("/doctor/consultation-types/<item_id>/delete", ["POST"], "doctor", "/doctors/me/consultation-types/{item_id}", "DELETE", None),
    ("/doctor/availability/create", ["POST"], "doctor", "/doctors/me/availability", None, AVAILABILITY_NUMBERS),
    ("/doctor/availability/<item_id>/update", ["POST"], "doctor", "/doctors/me/availability/{item_id}", "PATCH", AVAILABILITY_NUMBERS),
    ("/doctor/availability/<item_id>/delete", ["POST"], "doctor", "/doctors/me/availability/{item_id}", "DELETE", None),
    ("/doctor/blackouts/create", ["POST"], "doctor", "/doctors/me/blackouts", None, None),
    ("/doctor/blackouts/<item_id>/delete", ["POST"], "doctor", "/doctors/me/blackouts/{item_id}", "DELETE", None),
    ("/doctor/photo-upload-url", ["GET"], "doctor", "/doctors/me/photo-upload-url", None, None),
    # Doctor data
    ("/api/doctor/profile", ["GET"], "doctor", "/doctors/me", None, None),
    ("/api/doctor/consultation-types", ["GET"], "doctor", "/doctors/me/consultation-types", None, None),
    ("/api/doctor/availability", ["GET"], "doctor", "/doctors/me/availability", None, None),
    ("/api/doctor/blackouts", ["GET"], "doctor", "/doctors/me/blackouts", None, None),
    ("/api/doctor/slots/<slot_id>", ["PATCH"], "doctor", "/doctors/me/slots/{slot_id}", "PATCH", None),
    ("/api/doctor/dashboard", ["GET"], "doctor", "/doctors/me/dashboard", None, None),
    ("/api/doctor/payments", ["GET"], "doctor", "/doctors/me/payments", None, None),
    ("/api/doctor/refunds", ["GET"], "doctor", "/doctors/me/refunds", None, None),
    ("/api/doctor/appointments", ["GET"], "doctor", "/doctors/me/appointments", None, None),
    ("/api/doctor/appointments/<appointment_id>/cancel", ["POST"], "doctor", "/doctors/me/appointments/{appointment_id}/cancel", None, None),
    ("/api/doctor/appointments/<appointment_id>/complete", ["POST"], "doctor", "/doctors/me/appointments/{appointment_id}/complete", None, None),
    ("/api/doctor/appointments/<appointment_id>/no-show", ["POST"], "doctor", "/doctors/me/appointments/{appointment_id}/no-show", None, None),
    # Patient
    ("/api/patient/dashboard", ["GET"], "patient", "/patients/me/dashboard", None, None),
    ("/api/patient/doctors", ["GET"], "patient", "/patients/doctors/search", None, None),
    ("/api/patient/doctors/search-options", ["GET"], "patient", "/patients/doctors/search-options", None, None),
    ("/api/patient/doctors/<doctor_id>", ["GET"], "patient", "/patients/doctors/{doctor_id}", None, None),
    ("/api/patient/booking-requests/<request_id>", ["GET"], "patient", "/patients/me/booking-requests/{request_id}", None, None),
    ("/api/patient/appointments/<appointment_id>/refund-preview", ["GET"], "patient", "/patients/me/appointments/{appointment_id}/refund-preview", None, None),
    ("/api/patient/appointments/<appointment_id>/cancel", ["POST"], "patient", "/patients/me/appointments/{appointment_id}/cancel", None, None),
    ("/api/patient/appointments/<appointment_id>/reschedule", ["POST"], "patient", "/patients/me/appointments/{appointment_id}/reschedule", None, None),
    ("/api/patient/reschedules/<reschedule_id>", ["GET"], "patient", "/patients/me/reschedules/{reschedule_id}", None, None),
    ("/api/patient/waitlists", ["GET", "POST", "DELETE"], "patient", "/patients/me/waitlists", None, None),
    ("/api/patient/waitlist-offers/<offer_id>/accept", ["POST"], "patient", "/patients/me/waitlist-offers/{offer_id}/accept", None, None),
    ("/api/patient/waitlist-offers/<offer_id>/decline", ["POST"], "patient", "/patients/me/waitlist-offers/{offer_id}/decline", None, None),
    # Account
    ("/api/doctor/password", ["POST"], "doctor", "/auth/change-password", None, None),
    ("/api/patient/password", ["POST"], "patient", "/auth/change-password", None, None),
]

SAFE_PATH_VALUE = re.compile(r"[A-Za-z0-9._:#-]{1,128}")


def _make_proxy(role: str, upstream: str, method_override: str | None, transform: Any):
    def proxy(**path_values: str):
        if session.get("role") != role:
            return jsonify({"message": f"{role.title()} sign-in required."}), 403
        if any(not SAFE_PATH_VALUE.fullmatch(value) for value in path_values.values()):
            return jsonify({"message": "Invalid identifier."}), 400
        method = method_override or request.method
        body = None
        if request.method in {"POST", "PATCH", "DELETE"}:
            body = request.get_json(silent=True) or request.form.to_dict() or {}
            if transform:
                body = transform(body)
        quoted = {key: quote(value, safe="") for key, value in path_values.items()}
        extra_headers = {}
        idempotency_key = request.headers.get("Idempotency-Key", "").strip()
        if idempotency_key:
            extra_headers["Idempotency-Key"] = idempotency_key
        status, res = api_call(
            method,
            upstream.format(**quoted),
            json_body=body,
            params=request.args if request.method == "GET" else None,
            extra_headers=extra_headers,
        )
        if status >= 500:
            # API Gateway's own 5xx bodies ("Internal server error", "Endpoint
            # request timed out") mean nothing to a patient or doctor.
            logger.warning("Upstream %s %s returned %s: %s", method, upstream, status, res)
            specific = res.get("error") if isinstance(res, dict) else None
            generic = {"Internal server error.", "Something went wrong on our side. Please try again in a moment."}
            if not specific or specific in generic:
                res = {"message": "MediSlot could not finish that just now. Nothing was changed. Please try again in a minute."}
        return jsonify(res), status
    return proxy


for _rule, _methods, _role, _upstream, _override, _transform in PROXY_ROUTES:
    app.add_url_rule(
        _rule,
        endpoint=f"proxy:{_rule}",
        view_func=_make_proxy(_role, _upstream, _override, _transform),
        methods=_methods,
    )


@app.route("/api/slots", methods=["GET"])
def api_slots():
    if session.get("role") not in {"doctor", "patient"}:
        return jsonify({"message": "Sign-in required."}), 403
    status, res = api_call("GET", "/slots", params=request.args)
    return jsonify(res), status


@app.route("/api/patient/profile", methods=["GET", "PATCH", "DELETE"])
def api_patient_profile():
    if session.get("role") != "patient":
        return jsonify({"message": "Patient sign-in required."}), 403
    payload = request.get_json(silent=True) if request.method == "PATCH" else None
    status, res = api_call(request.method, "/patients/me", json_body=payload)
    if request.method == "DELETE" and status < 400:
        session.clear()
    return jsonify(res), status


@app.route("/api/patient/book-appointment", methods=["POST"])
def api_patient_book_appointment():
    if session.get("role") != "patient":
        return jsonify({"message": "Patient sign-in required."}), 403
    data = request.get_json(silent=True) or request.form.to_dict()
    idempotency_key = request.headers.get("Idempotency-Key", "").strip()
    if not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", idempotency_key):
        # Without a stable key a double click could book twice; the browser
        # always sends one, so this only covers non-browser callers.
        idempotency_key = secrets.token_hex(16)
    status, res = api_call(
        "POST",
        "/patients/me/appointments",
        json_body=data,
        extra_headers={"Idempotency-Key": idempotency_key},
    )
    return jsonify(res), status


# ============================================================
# ENTRYPOINT
# ============================================================

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    debug_mode = os.environ.get("FLASK_DEBUG", "false").lower() in ("true", "1")
    app.run(host="0.0.0.0", port=port, debug=debug_mode)
