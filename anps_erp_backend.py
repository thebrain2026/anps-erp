#!/usr/bin/env python3
import base64
import gzip
import hashlib
import json
import hmac
import os
import re
import secrets
import sqlite3
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

from anps_bsfv_outbox import (
    IntegrationConfig,
    capture_state_changes,
    dispatcher_loop,
    initialize_outbox,
    pilot_metrics,
)
from anps_db import (
    connect,
    database_label,
    db_error_types,
    table_exists,
    table_has_column,
    using_postgres,
)

try:
    from google.auth.transport.requests import Request as GoogleAuthRequest
    from google.oauth2 import service_account
except Exception:  # pragma: no cover - optional dependency is installed in production image
    GoogleAuthRequest = None
    service_account = None


ROOT = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("ANPS_ERP_DATA_DIR", ROOT / "anps-erp-data")).resolve()
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = Path(os.environ.get("ANPS_ERP_DB", DATA_DIR / "anps_erp.db")).resolve()
BACKUP_DIR = Path(os.environ.get("ANPS_ERP_BACKUP_DIR", DATA_DIR / "backups")).resolve()
BACKUP_DIR.mkdir(parents=True, exist_ok=True)
UPLOAD_DIR = Path(os.environ.get("ANPS_ERP_UPLOAD_DIR", DATA_DIR / "uploads")).resolve()
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
HOST = os.environ.get("ANPS_ERP_HOST", "127.0.0.1")
PORT = int(os.environ.get("ANPS_ERP_PORT") or os.environ.get("PORT") or "4174")
API_TOKEN = os.environ.get("ANPS_ERP_API_TOKEN", "").strip()
WHATSAPP_ACCESS_TOKEN = os.environ.get("ANPS_WHATSAPP_ACCESS_TOKEN", "").strip()
WHATSAPP_PHONE_NUMBER_ID = os.environ.get("ANPS_WHATSAPP_PHONE_NUMBER_ID", "").strip()
WHATSAPP_API_VERSION = os.environ.get("ANPS_WHATSAPP_API_VERSION", "v23.0").strip() or "v23.0"
FCM_SERVER_KEY = os.environ.get("ANPS_FCM_SERVER_KEY", "").strip()
FCM_ENDPOINT = os.environ.get("ANPS_FCM_ENDPOINT", "https://fcm.googleapis.com/fcm/send").strip() or "https://fcm.googleapis.com/fcm/send"
FCM_SERVICE_ACCOUNT_JSON = os.environ.get("ANPS_FIREBASE_SERVICE_ACCOUNT_JSON", "").strip()
FCM_SERVICE_ACCOUNT_JSON_FALLBACKS = (
    "ANPS_FCM_SERVICE_ACCOUNT_JSON",
    "FIREBASE_SERVICE_ACCOUNT_JSON",
    "GOOGLE_APPLICATION_CREDENTIALS_JSON",
)
FCM_V1_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
ICICI_GATEWAY_ENABLED = os.environ.get("ANPS_ICICI_GATEWAY_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}
ICICI_MERCHANT_ID = os.environ.get("ANPS_ICICI_MERCHANT_ID", "").strip()
ICICI_TERMINAL_ID = os.environ.get("ANPS_ICICI_TERMINAL_ID", "").strip()
ICICI_ACCESS_CODE = os.environ.get("ANPS_ICICI_ACCESS_CODE", "").strip()
ICICI_SECRET_KEY = os.environ.get("ANPS_ICICI_SECRET_KEY", "").strip()
ICICI_ENCRYPTION_KEY = os.environ.get("ANPS_ICICI_ENCRYPTION_KEY", "").strip()
ICICI_PAYMENT_URL = os.environ.get("ANPS_ICICI_PAYMENT_URL", "").strip()
ICICI_RETURN_URL = os.environ.get("ANPS_ICICI_RETURN_URL", "").strip()
ICICI_WEBHOOK_SECRET = os.environ.get("ANPS_ICICI_WEBHOOK_SECRET", "").strip()
BIOMETRIC_BRIDGE_TOKEN = os.environ.get("ANPS_BIOMETRIC_BRIDGE_TOKEN", "").strip()
SMART_BUS_TRACKING_BASE_URL = os.environ.get("SMART_BUS_TRACKING_BASE_URL", "").strip().rstrip("/")
SMART_BUS_TRACKING_DASHBOARD_URL = os.environ.get("SMART_BUS_TRACKING_DASHBOARD_URL", "").strip()
SMART_BUS_ERP_TOKEN = os.environ.get("SMART_BUS_ERP_TOKEN", "").strip()
SMART_BUS_STUDENT_LINK_SECRET = os.environ.get("SMART_BUS_STUDENT_LINK_SECRET", "").strip()
ALLOWED_ORIGINS = [
    origin.strip().rstrip("/")
    for origin in os.environ.get("ANPS_ERP_ALLOWED_ORIGINS", "*").split(",")
    if origin.strip()
]
STATE_KEY = "anps_erp_state_v1"
MAX_BODY = 20 * 1024 * 1024
MAX_REQUEST_WORKERS = max(2, int(os.environ.get("ANPS_MAX_REQUEST_WORKERS", "4") or "4"))
DB_SCHEMA_VERSION = 5
BACKUP_RETENTION_DAYS = int(os.environ.get("ANPS_BACKUP_RETENTION_DAYS", "90") or "90")
DB_BACKUP_MINUTES = int(os.environ.get("ANPS_DB_BACKUP_MINUTES", "15") or "15")
DEFAULT_SCHOOL_ID = os.environ.get("ANPS_DEFAULT_SCHOOL_ID", "anps").strip() or "anps"
DEFAULT_SCHOOL_NAME = os.environ.get("ANPS_DEFAULT_SCHOOL_NAME", "Alfred Nobel Public School").strip() or "Alfred Nobel Public School"
SESSION_TTL_DAYS = 7
EMERGENCY_STAFF_RESTORE_ENABLED = os.environ.get("ANPS_EMERGENCY_STAFF_RESTORE_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}
AUTO_STAFF_BACKUP_RESTORE_ENABLED = os.environ.get("ANPS_AUTO_STAFF_BACKUP_RESTORE_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}
FEE_APPEND_API_ENABLED = True  # fee-save-1s
STATE_IO_LOCK = threading.RLock()
EMERGENCY_STAFF_RESTORE_SEED = []
TENANT_TABLES = {
    "students",
    "guardians",
    "admission_forms",
    "fee_receipts",
    "fee_payment_allocations",
    "classes",
    "sections",
    "sessions",
    "staff_members",
    "fee_master",
    "fee_groups",
    "transport_villages",
    "transport_routes",
    "transport_vehicles",
    "transport_vehicle_assignments",
    "transport_route_pickup_points",
    "user_accounts",
    "role_permissions",
    "notices",
    "complaints",
    "timetable_entries",
    "syllabus_entries",
    "holiday_reports",
}
SENSITIVE_STATIC_SUFFIXES = {
    ".db",
    ".db-shm",
    ".db-wal",
    ".sqlite",
    ".sqlite3",
    ".py",
}
SENSITIVE_STATIC_NAMES = {
    "anps-online-export-2026-06-09.json",
    "school_erp.db",
    "school_erp.db-shm",
    "school_erp.db-wal",
    "anps_erp.db",
    "anps_erp.db-shm",
    "anps_erp.db-wal",
    "backend.py",
    "render.yaml",
    "Procfile",
    "requirements.txt",
    "cleanup-test-admissions.html",
    "import-students.html",
}
ALLOWED_STATIC_FILES = {
    "/anps-erp.html",
    "/anps-mobile-app.html",
    "/anps-payment-policies.html",
    "/new-school-os.js",
    "/new-school-os.css",
    "/assets/anps-logo.png",
    "/assets/anps-icici-upi-qr.png",
    "/assets/anps-icici-upi-qr-compact.png",
    "/favicon.ico",
}
LEGACY_STATIC_PREFIXES = (
    "/anps-school-erp-v2-clean/",
    "/old-erp-archive/",
    "/fleet-erp-clean/",
    "/android-school-app/",
    "/android-layerx-mobile-app/",
)


def load_api_token():
    token = API_TOKEN
    if token:
        return token
    token_file = DATA_DIR / ".api_token"
    if token_file.exists():
        return token_file.read_text().strip()
    token = secrets.token_urlsafe(32)
    token_file.write_text(token)
    try:
        token_file.chmod(0o600)
    except OSError:
        pass
    return token


SERVER_TOKEN = load_api_token()
SESSION_TOKENS = {}


def create_session_token(user):
    token = secrets.token_urlsafe(32)
    user_data = ensure_user_school(dict(user or {}))
    expires_at = (datetime.utcnow() + timedelta(days=SESSION_TTL_DAYS)).isoformat(timespec="seconds") + "Z"
    SESSION_TOKENS[token] = {
        "user": user_data,
        "created_at": datetime.utcnow().isoformat(timespec="seconds") + "Z",
        "expires_at": expires_at,
    }
    try:
        with connect() as conn:
            conn.execute(
                """
                INSERT INTO auth_sessions (token, user_json, expires_at)
                VALUES (?, ?, ?)
                ON CONFLICT(token) DO UPDATE SET
                    user_json = excluded.user_json,
                    expires_at = excluded.expires_at
                """,
                (token, json.dumps(user_data, ensure_ascii=False, separators=(",", ":")), expires_at),
            )
    except Exception:
        pass
    return token


def default_school():
    return {
        "id": DEFAULT_SCHOOL_ID,
        "school_id": DEFAULT_SCHOOL_ID,
        "name": DEFAULT_SCHOOL_NAME,
        "status": "Active",
        "plan": "Single School",
        "created_at": datetime.utcnow().isoformat(timespec="seconds") + "Z",
    }


def normalize_school_id(value):
    clean = "".join(ch.lower() if ch.isalnum() else "-" for ch in str(value or "").strip())
    clean = "-".join(part for part in clean.split("-") if part)
    return clean or DEFAULT_SCHOOL_ID


def ensure_state_school(value):
    if not isinstance(value, dict):
        return value
    schools = value.get("schools")
    if not isinstance(schools, list):
        schools = []
    school_id = normalize_school_id(value.get("school_id") or value.get("schoolId") or DEFAULT_SCHOOL_ID)
    has_school = any(normalize_school_id(item.get("school_id") or item.get("id")) == school_id for item in schools if isinstance(item, dict))
    if not has_school:
        schools.insert(0, {**default_school(), "id": school_id, "school_id": school_id})
    value["schools"] = schools
    value["school_id"] = school_id
    value["schoolId"] = school_id
    for key in (
        "students",
        "admissionForms",
        "fees",
        "staffMembers",
        "staff",
        "classes",
        "sections",
        "sessions",
        "transportRoutes",
        "transportVehicles",
        "transportVehicleAssignments",
        "transportRoutePickupPoints",
        "userAccessAccounts",
        "studentUserAccounts",
        "notices",
        "complaintRecords",
        "classTimetableEntries",
        "syllabusEntries",
        "holidayReports",
        "homework",
        "attendance",
    ):
        items = value.get(key)
        if not isinstance(items, list):
            continue
        for item in items:
            if isinstance(item, dict):
                item.setdefault("school_id", school_id)
                item.setdefault("schoolId", school_id)
    for session_data in (value.get("financeSessions") or {}).values() if isinstance(value.get("financeSessions"), dict) else []:
        if not isinstance(session_data, dict):
            continue
        for key in ("feeMaster", "feeGroups"):
            for item in session_data.get(key, []) or []:
                if isinstance(item, dict):
                    item.setdefault("school_id", school_id)
                    item.setdefault("schoolId", school_id)
    return value


def ensure_user_school(user):
    if not isinstance(user, dict):
        user = {}
    school_id = normalize_school_id(user.get("school_id") or user.get("schoolId") or DEFAULT_SCHOOL_ID)
    user["school_id"] = school_id
    user["schoolId"] = school_id
    return user


def school_id_from_state(state=None):
    if isinstance(state, dict):
        return normalize_school_id(state.get("school_id") or state.get("schoolId") or DEFAULT_SCHOOL_ID)
    return DEFAULT_SCHOOL_ID


def get_session_user(token):
    if token in SESSION_TOKENS:
        session = SESSION_TOKENS[token]
        if session.get("expires_at", "") > datetime.utcnow().isoformat(timespec="seconds") + "Z":
            return session.get("user") or {}
        SESSION_TOKENS.pop(token, None)
    if token and hmac.compare_digest(token, SERVER_TOKEN):
        return ensure_user_school({"username": "system", "full_name": "System", "role_name": "Administrator"})
    if token:
        try:
            with connect() as conn:
                row = conn.execute("SELECT user_json, expires_at FROM auth_sessions WHERE token = ?", (token,)).fetchone()
                if not row:
                    return None
                if row["expires_at"] <= datetime.utcnow().isoformat(timespec="seconds") + "Z":
                    conn.execute("DELETE FROM auth_sessions WHERE token = ?", (token,))
                    return None
                user = ensure_user_school(json.loads(row["user_json"] or "{}"))
                SESSION_TOKENS[token] = {"user": user, "expires_at": row["expires_at"]}
                return user
        except Exception:
            return None
    return None


def remove_session_token(token):
    if token in SESSION_TOKENS:
        del SESSION_TOKENS[token]
    if token:
        try:
            with connect() as conn:
                conn.execute("DELETE FROM auth_sessions WHERE token = ?", (token,))
        except Exception:
            pass


def send_whatsapp_template(payload):
    if not WHATSAPP_ACCESS_TOKEN or not WHATSAPP_PHONE_NUMBER_ID:
        return {
            "ok": False,
            "configured": False,
            "error": "WhatsApp Cloud API is not configured. Set ANPS_WHATSAPP_ACCESS_TOKEN and ANPS_WHATSAPP_PHONE_NUMBER_ID on Render.",
        }
    to_number = "".join(ch for ch in str(payload.get("to") or "") if ch.isdigit())
    if len(to_number) == 10:
        to_number = f"91{to_number}"
    template_name = str(payload.get("template") or "").strip()
    language = str(payload.get("language") or "en_US").strip() or "en_US"
    variables = payload.get("variables") or []
    if isinstance(variables, str):
        variables = [part.strip() for part in variables.split(",") if part.strip()]
    if not to_number or not template_name:
        return {"ok": False, "configured": True, "error": "Recipient number and template name are required."}
    components = []
    if variables:
        components.append({
            "type": "body",
            "parameters": [{"type": "text", "text": str(value)} for value in variables],
        })
    message = {
        "messaging_product": "whatsapp",
        "to": to_number,
        "type": "template",
        "template": {
            "name": template_name,
            "language": {"code": language},
        },
    }
    if components:
        message["template"]["components"] = components
    url = f"https://graph.facebook.com/{WHATSAPP_API_VERSION}/{WHATSAPP_PHONE_NUMBER_ID}/messages"
    request = urllib.request.Request(
        url,
        data=json.dumps(message).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {WHATSAPP_ACCESS_TOKEN}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            result = json.loads(response.read().decode("utf-8") or "{}")
        return {"ok": True, "configured": True, "result": result}
    except urllib.error.HTTPError as exc:
        error_body = exc.read().decode("utf-8", errors="replace")
        return {"ok": False, "configured": True, "status": exc.code, "error": error_body}
    except Exception as exc:
        return {"ok": False, "configured": True, "error": str(exc)}


def selected_notice_classes(notice):
    values = notice.get("classes") if isinstance(notice, dict) else []
    if not isinstance(values, list):
        values = str(notice.get("noticeClass") or notice.get("className") or "").split(",")
    return {str(value or "").strip().lower() for value in values if str(value or "").strip()}


def selected_notice_sections(notice):
    values = notice.get("sections") if isinstance(notice, dict) else []
    if not isinstance(values, list):
        values = str(notice.get("section") or "").split(",")
    return {str(value or "").strip().lower() for value in values if str(value or "").strip()}


def token_matches_notice(token_record, notice):
    if not isinstance(token_record, dict) or not token_record.get("token"):
        return False
    if str(token_record.get("enabled", "true")).lower() in {"false", "0", "no", "disabled"}:
        return False
    audience = str(notice.get("audience") or notice.get("audienceType") or "All Students").lower()
    role = str(token_record.get("role") or "").lower()
    if "teacher" in audience and "student" not in audience:
        if role == "student":
            return False
    elif "teacher" not in audience:
        if role != "student":
            return False
    classes = selected_notice_classes(notice)
    if classes and str(token_record.get("className") or "").strip().lower() not in classes:
        return False
    sections = selected_notice_sections(notice)
    if sections and str(token_record.get("section") or "").strip().lower() not in sections:
        return False
    return True


def token_matches_class_payload(token_record, payload):
    if not isinstance(token_record, dict) or not token_record.get("token"):
        return False
    if str(token_record.get("enabled", "true")).lower() in {"false", "0", "no", "disabled"}:
        return False
    role = str(token_record.get("role") or "").strip().lower()
    if role != "student":
        return False
    class_name = str(payload.get("className") or payload.get("noticeClass") or "").strip().lower()
    section = str(payload.get("section") or payload.get("sectionName") or "").strip().lower()
    if class_name and str(token_record.get("className") or "").strip().lower() != class_name:
        return False
    if section and str(token_record.get("section") or "").strip().lower() != section:
        return False
    return True


def upsert_mobile_push_token(payload, user):
    token = str(payload.get("token") or "").strip()
    if not token:
        return {"ok": False, "error": "Push token required."}
    state = read_state() or fresh_state()
    state = ensure_state_school(state)
    school_id = normalize_school_id(user.get("school_id") or payload.get("school_id") or state.get("school_id") or DEFAULT_SCHOOL_ID)
    tokens = state.get("mobilePushTokens")
    if not isinstance(tokens, list):
        tokens = []
    user_id = str(payload.get("userId") or user.get("username") or "").strip()
    role = str(payload.get("role") or user.get("role_name") or "").strip()
    record = {
        "token": token,
        "userId": user_id,
        "role": role,
        "name": str(payload.get("name") or user.get("full_name") or "").strip(),
        "className": str(payload.get("className") or "").strip(),
        "section": str(payload.get("section") or "").strip(),
        "platform": str(payload.get("platform") or "android").strip(),
        "school_id": school_id,
        "schoolId": school_id,
        "enabled": True,
        "updatedAt": datetime.utcnow().isoformat(timespec="seconds") + "Z",
    }
    existing_index = next((index for index, item in enumerate(tokens) if isinstance(item, dict) and item.get("token") == token), -1)
    if existing_index >= 0:
        tokens[existing_index] = {**tokens[existing_index], **record}
    else:
        tokens.insert(0, record)
    state["mobilePushTokens"] = tokens[:5000]
    updated_at = write_state(state)
    return {"ok": True, "configured": fcm_is_configured(), "updated_at": updated_at}


def get_fcm_service_account_info():
    raw_values = [FCM_SERVICE_ACCOUNT_JSON.strip()]
    raw_values.extend(os.environ.get(key, "").strip() for key in FCM_SERVICE_ACCOUNT_JSON_FALLBACKS)
    if FCM_SERVER_KEY.startswith("{") or FCM_SERVER_KEY.startswith("/"):
        raw_values.append(FCM_SERVER_KEY)
    raw = next((value for value in raw_values if value), "")
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        possible_path = Path(raw).expanduser()
        if possible_path.exists():
            try:
                return json.loads(possible_path.read_text())
            except Exception:
                return None
    return None


def fcm_v1_is_configured():
    info = get_fcm_service_account_info()
    return bool(info and info.get("project_id") and info.get("client_email") and info.get("private_key"))


def legacy_fcm_server_key():
    key = FCM_SERVER_KEY.strip()
    lower_key = key.lower()
    if not key or key.startswith("{") or key.startswith("/"):
        return ""
    if "firebase" in lower_key or "server key" in lower_key or len(key) < 20:
        return ""
    return key


def fcm_is_configured():
    return fcm_v1_is_configured() or bool(legacy_fcm_server_key())


def string_data_payload(data):
    clean = {}
    for key, value in (data or {}).items():
        if value is None:
            clean[str(key)] = ""
        elif isinstance(value, (dict, list)):
            clean[str(key)] = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        else:
            clean[str(key)] = str(value)
    return clean


def send_fcm_v1_notifications(tokens, title, body, data=None):
    info = get_fcm_service_account_info()
    if not info:
        return {"ok": False, "configured": False, "sent": 0, "error": "Firebase service account JSON is missing."}
    if service_account is None or GoogleAuthRequest is None:
        return {
            "ok": False,
            "configured": False,
            "sent": 0,
            "error": "Firebase V1 dependencies are missing. Rebuild the Render service after the latest deploy.",
        }
    try:
        credentials = service_account.Credentials.from_service_account_info(info, scopes=[FCM_V1_SCOPE])
        credentials.refresh(GoogleAuthRequest())
    except Exception as exc:
        return {"ok": False, "configured": True, "sent": 0, "error": f"Firebase authentication failed: {exc}"}

    project_id = str(info.get("project_id") or "").strip()
    endpoint = f"https://fcm.googleapis.com/v1/projects/{project_id}/messages:send"
    sent = 0
    failed = 0
    errors = []
    clean_data = string_data_payload(data)
    for token in list(dict.fromkeys(tokens))[:1000]:
        payload = {
            "message": {
                "token": token,
                "notification": {"title": title, "body": body},
                "data": clean_data,
                "android": {
                    "priority": "high",
                    "notification": {"sound": "default"},
                },
            }
        }
        request = urllib.request.Request(
            endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {credentials.token}",
                "Content-Type": "application/json; charset=utf-8",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                response.read()
            sent += 1
        except urllib.error.HTTPError as exc:
            failed += 1
            if len(errors) < 5:
                errors.append(exc.read().decode("utf-8", errors="replace"))
        except Exception as exc:
            failed += 1
            if len(errors) < 5:
                errors.append(str(exc))
    return {"ok": failed == 0 or sent > 0, "configured": True, "sent": sent, "failed": failed, "errors": errors}


def send_fcm_notifications(tokens, title, body, data=None):
    if not tokens:
        return {"ok": True, "configured": fcm_is_configured(), "sent": 0, "message": "No target device tokens."}
    if fcm_v1_is_configured():
        return send_fcm_v1_notifications(tokens, title, body, data)
    server_key = legacy_fcm_server_key()
    if not server_key:
        return {
            "ok": False,
            "configured": False,
            "sent": 0,
            "error": "Firebase Cloud Messaging is not configured. Set ANPS_FIREBASE_SERVICE_ACCOUNT_JSON on Render.",
        }
    payload = {
        "registration_ids": tokens[:1000],
        "notification": {
            "title": title,
            "body": body,
            "sound": "default",
        },
        "data": data or {},
        "priority": "high",
    }
    request = urllib.request.Request(
        FCM_ENDPOINT,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"key={server_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            result = json.loads(response.read().decode("utf-8") or "{}")
        return {
            "ok": True,
            "configured": True,
            "sent": int(result.get("success") or 0),
            "failed": int(result.get("failure") or 0),
            "result": result,
        }
    except urllib.error.HTTPError as exc:
        error_body = exc.read().decode("utf-8", errors="replace")
        return {"ok": False, "configured": True, "status": exc.code, "error": error_body}
    except Exception as exc:
        return {"ok": False, "configured": True, "error": str(exc)}


def send_notice_push(payload):
    notice = payload.get("notice") if isinstance(payload.get("notice"), dict) else payload
    state = read_state() or {}
    matched_records = [
        item
        for item in state.get("mobilePushTokens", []) or []
        if token_matches_notice(item, notice)
    ]
    tokens = [item.get("token") for item in matched_records]
    title = str(notice.get("title") or "School Notice").strip()
    body = str(notice.get("message") or "New notice published.").strip()
    if len(body) > 160:
        body = body[:157].rstrip() + "..."
    result = send_fcm_notifications(
        list(dict.fromkeys(tokens)),
        title,
        body,
        {
            "type": "notice",
            "noticeId": str(notice.get("id") or ""),
            "noticeDate": str(notice.get("noticeDate") or notice.get("publishDate") or ""),
        },
    )
    result["targetDeviceCount"] = len(list(dict.fromkeys(tokens)))
    result["matchedUserCount"] = len(matched_records)
    return result


def send_homework_push(payload):
    homework = payload.get("homework") if isinstance(payload.get("homework"), dict) else payload
    state = read_state() or {}
    tokens = [
        item.get("token")
        for item in state.get("mobilePushTokens", []) or []
        if token_matches_class_payload(item, homework)
    ]
    subject = str(homework.get("subject") or "Homework").strip()
    class_name = str(homework.get("className") or "").strip()
    body = str(homework.get("text") or "New homework has been assigned.").strip()
    if len(body) > 160:
        body = body[:157].rstrip() + "..."
    title = f"New Homework: {subject}" if subject else "New Homework"
    if class_name:
        title = f"{title} | {class_name}"
    return send_fcm_notifications(
        list(dict.fromkeys(tokens)),
        title,
        body,
        {
            "type": "homework",
            "homeworkId": str(homework.get("id") or ""),
            "className": class_name,
            "subject": subject,
            "due": str(homework.get("due") or ""),
        },
    )


def shorten_push_body(text, fallback):
    body = str(text or fallback).strip()
    if len(body) > 160:
        body = body[:157].rstrip() + "..."
    return body


def _doubt_teacher_targets(state, doubt):
    doubt = doubt if isinstance(doubt, dict) else {}
    ids = {
        str(doubt.get("teacherId") or "").strip().lower(),
        str(doubt.get("teacherLoginId") or "").strip().lower(),
    } - {""}
    names = {str(doubt.get("teacherName") or "").strip().lower()} - {""}
    for account in (state or {}).get("userAccessAccounts") or []:
        if not isinstance(account, dict):
            continue
        account_staff = str(account.get("staffId") or "").strip().lower()
        account_login = str(account.get("loginId") or account.get("username") or "").strip().lower()
        account_name = str(account.get("staffName") or account.get("name") or "").strip().lower()
        if account_staff in ids or account_login in ids or (account_name and account_name in names):
            if account_staff:
                ids.add(account_staff)
            if account_login:
                ids.add(account_login)
            if account_name:
                names.add(account_name)
    return ids, names


def send_homework_doubt_push(payload):
    doubt = payload.get("doubt") if isinstance(payload.get("doubt"), dict) else payload
    state = read_state() or {}
    teacher_ids, teacher_names = _doubt_teacher_targets(state, doubt)
    matched_records = []
    tokens = []
    for item in state.get("mobilePushTokens", []) or []:
        if not isinstance(item, dict) or not item.get("token"):
            continue
        if str(item.get("enabled", "true")).lower() in {"false", "0", "no", "disabled"}:
            continue
        role = str(item.get("role") or "").strip().lower()
        user_id = str(item.get("userId") or "").strip().lower()
        name = str(item.get("name") or "").strip().lower()
        if role and role not in {"teacher", "staff", "admin", "master admin"}:
            continue
        if (user_id and user_id in teacher_ids) or (name and name in teacher_names):
            tokens.append(item.get("token"))
            matched_records.append(item)
    student_name = str(doubt.get("studentName") or "Student").strip()
    subject = str(doubt.get("subject") or "Homework").strip()
    result = send_fcm_notifications(
        list(dict.fromkeys(tokens)),
        f"Homework Doubt: {student_name}",
        shorten_push_body(doubt.get("message"), f"{student_name} asked a question about {subject}."),
        {
            "type": "homework_doubt",
            "doubtId": str(doubt.get("id") or ""),
            "studentAdmissionNo": str(doubt.get("studentAdmissionNo") or ""),
            "className": str(doubt.get("className") or ""),
            "subject": subject,
        },
    )
    result["targetDeviceCount"] = len(list(dict.fromkeys(tokens)))
    result["matchedUserCount"] = len(matched_records)
    return result


def send_homework_doubt_reply_push(payload):
    doubt = payload.get("doubt") if isinstance(payload.get("doubt"), dict) else payload
    state = read_state() or {}
    student_id = str(doubt.get("studentAdmissionNo") or doubt.get("studentId") or "").strip().lower()
    matched_records = []
    tokens = []
    for item in state.get("mobilePushTokens", []) or []:
        if not isinstance(item, dict) or not item.get("token"):
            continue
        if str(item.get("enabled", "true")).lower() in {"false", "0", "no", "disabled"}:
            continue
        role = str(item.get("role") or "").strip().lower()
        user_id = str(item.get("userId") or "").strip().lower()
        if role and role != "student":
            continue
        if student_id and user_id == student_id:
            tokens.append(item.get("token"))
            matched_records.append(item)
    replies = doubt.get("replies") if isinstance(doubt.get("replies"), list) else []
    last_reply = replies[-1] if replies else {}
    teacher_name = str(last_reply.get("teacherName") or doubt.get("teacherName") or "Teacher").strip()
    result = send_fcm_notifications(
        list(dict.fromkeys(tokens)),
        f"{teacher_name} replied",
        shorten_push_body(last_reply.get("message"), "Your homework doubt has a new reply."),
        {
            "type": "homework_doubt_reply",
            "doubtId": str(doubt.get("id") or ""),
            "homeworkId": str(doubt.get("homeworkId") or ""),
            "subject": str(doubt.get("subject") or "Homework"),
        },
    )
    result["targetDeviceCount"] = len(list(dict.fromkeys(tokens)))
    result["matchedUserCount"] = len(matched_records)
    return result


def send_birthday_push(payload, user):
    state = read_state() or {}
    user_id = str(payload.get("userId") or user.get("username") or "").strip()
    role = str(payload.get("role") or user.get("role_name") or "").strip().lower()
    name = str(payload.get("name") or user.get("full_name") or "Student").strip()
    tokens = []
    for item in state.get("mobilePushTokens", []) or []:
        if not isinstance(item, dict) or not item.get("token"):
            continue
        if str(item.get("enabled", "true")).lower() in {"false", "0", "no", "disabled"}:
            continue
        if user_id and str(item.get("userId") or "").strip().lower() != user_id.lower():
            continue
        if role and str(item.get("role") or "").strip().lower() != role:
            continue
        tokens.append(item.get("token"))
    return send_fcm_notifications(
        list(dict.fromkeys(tokens)),
        f"Happy Birthday, {name}!",
        "Alfred Nobel Public School wishes you a bright, joyful and successful year ahead.",
        {"type": "birthday", "userId": user_id, "role": role},
    )


def send_individual_fee_reminder_push(payload):
    reminder = payload.get("reminder") if isinstance(payload.get("reminder"), dict) else payload
    admission_no = str(reminder.get("admissionNo") or reminder.get("studentId") or "").strip()
    if not admission_no:
        return {"ok": False, "configured": fcm_is_configured(), "sent": 0, "error": "Student admission number is required."}
    state = read_state() or {}
    wanted = normalize_admission_no(admission_no)
    matched_records = []
    tokens = []
    for item in state.get("mobilePushTokens", []) or []:
        if not isinstance(item, dict) or not item.get("token"):
            continue
        if str(item.get("enabled", "true")).lower() in {"false", "0", "no", "disabled"}:
            continue
        if str(item.get("role") or "").strip().lower() != "student":
            continue
        if normalize_admission_no(item.get("userId") or "") != wanted:
            continue
        tokens.append(item.get("token"))
        matched_records.append(item)
    unique_tokens = list(dict.fromkeys(tokens))
    title = str(reminder.get("title") or "School Fee Reminder").strip()[:60]
    body = shorten_push_body(reminder.get("message"), "Your school fee is pending. Please open the Fees page for details.")
    result = send_fcm_notifications(
        unique_tokens,
        title,
        body,
        {
            "type": "fee_reminder",
            "reminderId": str(reminder.get("id") or ""),
            "admissionNo": admission_no,
            "dueAmount": str(reminder.get("dueAmount") or 0),
            "openView": "fees",
        },
    )
    result["targetDeviceCount"] = len(unique_tokens)
    result["matchedUserCount"] = len(matched_records)
    result["admissionNo"] = admission_no
    return result


def school_chat_push_candidates(state, admission_no):
    wanted = normalize_admission_no(admission_no)
    candidates = {wanted, str(admission_no or "").strip().lower()} - {""}
    for student in state.get("students") or []:
        if not isinstance(student, dict):
            continue
        if normalize_admission_no(student.get("admissionNo") or student.get("id") or "") != wanted:
            continue
        candidates.update(str(item or "").strip().lower() for item in student_login_candidates(student))
        break
    for account in state.get("studentUserAccounts") or []:
        if not isinstance(account, dict):
            continue
        if normalize_admission_no(account.get("admissionNo") or "") != wanted:
            continue
        login = str(account.get("loginId") or account.get("id") or "").strip().lower()
        if login:
            candidates.add(login)
            candidates.add(normalize_admission_no(login))
    return {item for item in candidates if item}


def send_school_chat_push(payload):
    message = payload.get("message") if isinstance(payload.get("message"), dict) else payload
    message = message if isinstance(message, dict) else {}
    admission_no = str(message.get("studentAdmissionNo") or message.get("admissionNo") or "").strip()
    if not admission_no:
        return {"ok": False, "configured": fcm_is_configured(), "sent": 0, "error": "Student admission number is required."}
    state = read_state() or {}
    candidates = school_chat_push_candidates(state, admission_no)
    matched_records = []
    tokens = []
    for item in state.get("mobilePushTokens") or []:
        if not isinstance(item, dict) or not item.get("token"):
            continue
        if str(item.get("enabled", "true")).lower() in {"false", "0", "no", "disabled"}:
            continue
        role = str(item.get("role") or "").strip().lower()
        if role and role != "student":
            continue
        user_id = str(item.get("userId") or "").strip().lower()
        user_norm = normalize_admission_no(user_id)
        if user_id in candidates or user_norm in candidates:
            tokens.append(item.get("token"))
            matched_records.append(item)
    unique_tokens = list(dict.fromkeys(tokens))
    result = send_fcm_notifications(
        unique_tokens,
        "School Chat",
        shorten_push_body(message.get("text"), "You have a new message from school."),
        {
            "type": "school_chat",
            "admissionNo": admission_no,
            "openView": "schoolChat",
        },
    )
    result["targetDeviceCount"] = len(unique_tokens)
    result["matchedUserCount"] = len(matched_records)
    result["admissionNo"] = admission_no
    return result


def new_school_chat_replies(previous_chats, next_chats):
    seen = set()
    for chat in previous_chats or []:
        if not isinstance(chat, dict):
            continue
        for message in chat.get("messages") or []:
            if isinstance(message, dict) and message.get("id"):
                seen.add(str(message.get("id")))
    replies = []
    for chat in next_chats or []:
        if not isinstance(chat, dict):
            continue
        admission_no = str(chat.get("studentAdmissionNo") or chat.get("studentId") or "").strip()
        for message in chat.get("messages") or []:
            if not isinstance(message, dict):
                continue
            if str(message.get("from") or "").strip().lower() != "school":
                continue
            message_id = str(message.get("id") or "")
            if not message_id or message_id in seen:
                continue
            replies.append({
                "studentAdmissionNo": admission_no,
                "text": message.get("text") or "",
                "id": message_id,
            })
    return replies


def notify_new_school_chat_replies(previous_chats, next_chats):
    replies = new_school_chat_replies(previous_chats, next_chats)
    if not replies:
        return
    reply = replies[-1]

    def _send():
        try:
            send_school_chat_push(reply)
        except Exception:
            pass

    threading.Thread(target=_send, daemon=True).start()


def send_teacher_advisory_push(payload):
    advisory = payload.get("advisory") if isinstance(payload.get("advisory"), dict) else payload
    state = read_state() or {}
    teacher_id = str(advisory.get("teacherId") or advisory.get("teacherLoginId") or "").strip().lower()
    teacher_name = str(advisory.get("teacherName") or "").strip().lower()
    tokens = []
    matched_records = []
    for item in state.get("mobilePushTokens", []) or []:
        if not isinstance(item, dict) or not item.get("token"):
            continue
        if str(item.get("enabled", "true")).lower() in {"false", "0", "no", "disabled"}:
            continue
        role = str(item.get("role") or "").strip().lower()
        user_id = str(item.get("userId") or "").strip().lower()
        name = str(item.get("name") or "").strip().lower()
        if role and role not in {"teacher", "staff", "admin", "master admin"}:
            continue
        if teacher_id and user_id == teacher_id:
            tokens.append(item.get("token"))
            matched_records.append(item)
            continue
        if teacher_name and name == teacher_name:
            tokens.append(item.get("token"))
            matched_records.append(item)
    subject = str(advisory.get("subject") or "Teacher Advisory").strip()
    body = str(advisory.get("message") or "A new advisory has been sent from the school ERP.").strip()
    if len(body) > 160:
        body = body[:157].rstrip() + "..."
    result = send_fcm_notifications(
        list(dict.fromkeys(tokens)),
        subject,
        body,
        {
            "type": "teacher_advisory",
            "advisoryId": str(advisory.get("id") or ""),
            "teacherId": str(advisory.get("teacherId") or ""),
            "priority": str(advisory.get("priority") or "Normal"),
        },
    )
    result["targetDeviceCount"] = len(list(dict.fromkeys(tokens)))
    result["matchedUserCount"] = len(matched_records)
    return result


def icici_gateway_missing_fields():
    required = {
        "ANPS_ICICI_MERCHANT_ID": ICICI_MERCHANT_ID,
        "ANPS_ICICI_PAYMENT_URL": ICICI_PAYMENT_URL,
        "ANPS_ICICI_RETURN_URL": ICICI_RETURN_URL,
    }
    return [key for key, value in required.items() if not value]


def create_icici_payment_order(payload, user):
    try:
        amount = float(payload.get("amount") or 0)
    except (TypeError, ValueError):
        amount = 0
    admission_no = str(payload.get("admissionNo") or payload.get("studentId") or "").strip()
    student_name = str(payload.get("studentName") or "").strip()
    if amount <= 0:
        return {"ok": False, "error": "Payment amount required."}
    if not admission_no:
        return {"ok": False, "error": "Admission no required."}
    missing = icici_gateway_missing_fields()
    if not ICICI_GATEWAY_ENABLED or missing:
        return {
            "ok": False,
            "configured": False,
            "error": "ICICI gateway credentials are not configured yet.",
            "missing": missing,
            "requiredEnv": [
                "ANPS_ICICI_GATEWAY_ENABLED=true",
                "ANPS_ICICI_MERCHANT_ID",
                "ANPS_ICICI_PAYMENT_URL",
                "ANPS_ICICI_RETURN_URL",
                "ANPS_ICICI_ACCESS_CODE / SECRET / ENCRYPTION KEY as per ICICI document",
            ],
        }
    order_id = f"ANPS-{admission_no}-{datetime.utcnow().strftime('%Y%m%d%H%M%S')}"
    return {
        "ok": True,
        "configured": True,
        "provider": "ICICI",
        "orderId": order_id,
        "merchantId": ICICI_MERCHANT_ID,
        "terminalId": ICICI_TERMINAL_ID,
        "paymentUrl": ICICI_PAYMENT_URL,
        "returnUrl": ICICI_RETURN_URL,
        "amount": amount,
        "admissionNo": admission_no,
        "studentName": student_name,
        "message": "ICICI gateway credentials found. Final request signing/encryption must follow the ICICI API document before live payment.",
    }


def smart_bus_config():
    base_url = smart_bus_base_url()
    dashboard_url = smart_bus_signed_office_dashboard_url()
    student_url = f"{base_url.rstrip('/')}/student-bus-location"
    token = smart_bus_erp_token(base_url)
    return {
        "baseUrl": base_url,
        "dashboardUrl": dashboard_url,
        "studentUrl": student_url,
        "configured": bool(base_url and token),
        "tokenConfigured": bool(token),
        "usingLocalDefault": False,
        "usingBuiltInDomain": bool(not SMART_BUS_TRACKING_BASE_URL),
    }


def smart_bus_base_url():
    return (SMART_BUS_TRACKING_BASE_URL or "https://anpsbus.thebrainerp.com").strip().rstrip("/")


def smart_bus_erp_token(base_url=None):
    if SMART_BUS_ERP_TOKEN:
        return SMART_BUS_ERP_TOKEN
    clean_base = (base_url or smart_bus_base_url()).strip().lower()
    if clean_base.startswith("http://127.0.0.1") or clean_base.startswith("http://localhost"):
        return "change-this-erp-sync-token"
    return ""


def smart_bus_student_link_secret():
    return SMART_BUS_STUDENT_LINK_SECRET or SMART_BUS_ERP_TOKEN or API_TOKEN


def smart_bus_signed_student_url(admission_no, student_name="", class_name=""):
    base_url = smart_bus_base_url()
    student_url = f"{base_url.rstrip('/')}/student-bus-location"
    issued_at = int(datetime.utcnow().timestamp())
    expires_at = issued_at + 15 * 60
    params = {
        "school_id": DEFAULT_SCHOOL_ID,
        "admission_no": str(admission_no or "").strip(),
        "student": str(student_name or "").strip(),
        "class": str(class_name or "").strip(),
        "source": "student-app",
        "iat": str(issued_at),
        "exp": str(expires_at),
    }
    canonical = "&".join(f"{key}={params[key]}" for key in sorted(params))
    digest = hmac.new(
        smart_bus_student_link_secret().encode("utf-8"),
        canonical.encode("utf-8"),
        hashlib.sha256,
    ).digest()
    params["sig"] = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return f"{student_url}?{urlencode(params)}"


def smart_bus_signed_office_dashboard_url():
    base_url = smart_bus_base_url()
    dashboard_url = SMART_BUS_TRACKING_DASHBOARD_URL or f"{base_url.rstrip('/')}/office-live-map"
    issued_at = int(datetime.utcnow().timestamp())
    expires_at = issued_at + 30 * 60
    params = {
        "school_id": DEFAULT_SCHOOL_ID,
        "source": "erp-office",
        "iat": str(issued_at),
        "exp": str(expires_at),
    }
    canonical = "&".join(f"{key}={params[key]}" for key in sorted(params))
    digest = hmac.new(
        smart_bus_erp_token(base_url).encode("utf-8"),
        canonical.encode("utf-8"),
        hashlib.sha256,
    ).digest()
    params["sig"] = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return f"{dashboard_url}?{urlencode(params)}"


def smart_bus_signed_driver_url(vehicle_id, vehicle_name="", vehicle_no=""):
    base_url = smart_bus_base_url()
    driver_url = f"{base_url.rstrip('/')}/driver-gps"
    token = smart_bus_erp_token(base_url)
    if not token:
        return ""
    issued_at = int(datetime.utcnow().timestamp())
    expires_at = issued_at + 12 * 60 * 60
    params = {
        "school_id": DEFAULT_SCHOOL_ID,
        "source": "erp-driver",
        "vehicle_id": str(vehicle_id or "").strip(),
        "vehicle": str(vehicle_name or "").strip(),
        "vehicle_no": str(vehicle_no or "").strip(),
        "iat": str(issued_at),
        "exp": str(expires_at),
    }
    canonical = "&".join(f"{key}={params[key]}" for key in sorted(params))
    digest = hmac.new(
        token.encode("utf-8"),
        canonical.encode("utf-8"),
        hashlib.sha256,
    ).digest()
    params["sig"] = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return f"{driver_url}?{urlencode(params)}"


def smart_bus_student_url_response(params):
    admission_no = params.get("admission_no", [""])[-1]
    student_name = params.get("student", [""])[-1]
    class_name = params.get("class", [""])[-1]
    if not admission_no:
        return {"ok": False, "error": "Admission number is required."}
    return {
        "ok": True,
        "url": smart_bus_signed_student_url(admission_no, student_name, class_name),
        "expiresInSeconds": 15 * 60,
    }


def smart_bus_driver_url_response(params):
    vehicle_id = params.get("vehicle_id", [""])[-1]
    vehicle_name = params.get("vehicle", [""])[-1]
    vehicle_no = params.get("vehicle_no", [""])[-1]
    if not vehicle_id:
        return {"ok": False, "error": "Vehicle ID is required."}
    url = smart_bus_signed_driver_url(vehicle_id, vehicle_name, vehicle_no)
    if not url:
        return {"ok": False, "error": "Smart Bus ERP token is not configured."}
    return {
        "ok": True,
        "url": url,
        "expiresInSeconds": 12 * 60 * 60,
    }


def normalize_lookup(value=""):
    return " ".join(str(value or "").strip().lower().split())


def smart_bus_student_takes_transport(student):
    services = student.get("otherServices") if isinstance(student.get("otherServices"), list) else []
    try:
        transport_fee = float(student.get("transportFee") or 0)
    except (TypeError, ValueError):
        transport_fee = 0
    return bool(
        student.get("transportRequired") or
        "Transport" in services or
        "Special/Custom" in services or
        transport_fee > 0
    )


def build_smart_bus_master_payload(state):
    school_id = str(state.get("school_id") or state.get("schoolId") or DEFAULT_SCHOOL_ID or "anps").strip() or "anps"
    routes = state.get("transportRoutes") if isinstance(state.get("transportRoutes"), list) else []
    vehicles = state.get("transportVehicles") if isinstance(state.get("transportVehicles"), list) else []
    assignments = state.get("transportVehicleAssignments") if isinstance(state.get("transportVehicleAssignments"), list) else []
    pickup_points = state.get("transportRoutePickupPoints") if isinstance(state.get("transportRoutePickupPoints"), list) else []
    students = state.get("students") if isinstance(state.get("students"), list) else []

    vehicle_by_no = {
        normalize_lookup(vehicle.get("vehicleNo")): vehicle
        for vehicle in vehicles
        if isinstance(vehicle, dict) and normalize_lookup(vehicle.get("vehicleNo"))
    }

    def pickup_for_village(village):
        clean = normalize_lookup(village)
        for point in pickup_points:
            if isinstance(point, dict) and normalize_lookup(point.get("villageName")) == clean and normalize_lookup(point.get("routeName")):
                return point
        return {}

    def assignment_for(route, shift):
        clean_route = normalize_lookup(route)
        clean_shift = normalize_lookup(shift)
        for item in assignments:
            if not isinstance(item, dict):
                continue
            if normalize_lookup(item.get("routeName")) == clean_route and normalize_lookup(item.get("shift")) == clean_shift:
                return item
        for item in assignments:
            if isinstance(item, dict) and normalize_lookup(item.get("routeName")) == clean_route:
                return item
        return {}

    assignment_by_vehicle_no = {
        normalize_lookup(item.get("vehicleNo")): item
        for item in assignments
        if isinstance(item, dict) and normalize_lookup(item.get("vehicleNo"))
    }

    synced_vehicles = []
    seen_vehicle_keys = set()

    def add_vehicle(vehicle=None, assignment=None):
        vehicle = vehicle if isinstance(vehicle, dict) else {}
        assignment = assignment if isinstance(assignment, dict) else {}
        vehicle_no = str(vehicle.get("vehicleNo") or assignment.get("vehicleNo") or "").strip()
        vehicle_name = str(vehicle.get("vehicleName") or assignment.get("vehicleName") or vehicle_no or "").strip()
        key = normalize_lookup(vehicle_no or vehicle_name)
        if not key or key in seen_vehicle_keys:
            return
        seen_vehicle_keys.add(key)
        driver_identity = str(vehicle.get("driverMobile") or assignment.get("driverMobile") or vehicle.get("driverName") or assignment.get("driverName") or vehicle_no or vehicle_name).strip()
        synced_vehicles.append({
            "vehicle_id": str(vehicle.get("id") or vehicle_no or vehicle_name).strip(),
            "vehicle_name": vehicle_name,
            "vehicle_no": vehicle_no,
            "route_id": str(assignment.get("routeName") or "").strip(),
            "route_name": str(assignment.get("routeName") or "").strip(),
            "trip_type": str(assignment.get("shift") or "").strip(),
            "driver_id": driver_identity,
            "driver_name": str(vehicle.get("driverName") or assignment.get("driverName") or "").strip(),
            "mobile": str(vehicle.get("driverMobile") or assignment.get("driverMobile") or "").strip(),
            "lat": None,
            "lng": None,
            "heading": 0,
            "speed_kmph": 0,
            "status": "no-gps",
            "estimated_arrival_min": 0,
            "location_updated_at": "",
        })

    for vehicle in vehicles:
        if not isinstance(vehicle, dict):
            continue
        add_vehicle(vehicle, assignment_by_vehicle_no.get(normalize_lookup(vehicle.get("vehicleNo"))))

    for assignment in assignments:
        if not isinstance(assignment, dict):
            continue
        vehicle = vehicle_by_no.get(normalize_lookup(assignment.get("vehicleNo"))) or {}
        add_vehicle(vehicle, assignment)

    synced_students = []
    seen_admissions = set()
    for student in students:
        if not isinstance(student, dict) or not smart_bus_student_takes_transport(student):
            continue
        admission_no = str(student.get("admissionNo") or student.get("admission_no") or "").strip()
        if not admission_no or admission_no.lower() in seen_admissions:
            continue
        seen_admissions.add(admission_no.lower())
        pickup = pickup_for_village(student.get("villageTown") or student.get("pickupPoint") or "")
        assignment = assignment_for(pickup.get("routeName"), pickup.get("shift"))
        vehicle = vehicle_by_no.get(normalize_lookup(assignment.get("vehicleNo"))) or {}
        route_name = str(pickup.get("routeName") or assignment.get("routeName") or "").strip()
        route = next((item for item in routes if isinstance(item, dict) and normalize_lookup(item.get("routeName")) == normalize_lookup(route_name)), {})
        synced_students.append({
            "admission_no": admission_no,
            "student_name": str(student.get("name") or student.get("studentName") or "").strip(),
            "class_name": str(student.get("klass") or student.get("className") or student.get("class") or "").strip(),
            "section": str(student.get("section") or "").strip(),
            "route": route_name,
            "route_note": str((route or {}).get("routeNote") or "").strip(),
            "pickup_point": str(pickup.get("villageName") or student.get("villageTown") or "").strip(),
            "trip": str(pickup.get("shift") or assignment.get("shift") or "").strip(),
            "vehicle": str(vehicle.get("vehicleName") or assignment.get("vehicleName") or "").strip(),
            "vehicle_no": str(vehicle.get("vehicleNo") or assignment.get("vehicleNo") or "").strip(),
            "driver": str(vehicle.get("driverName") or assignment.get("driverName") or "").strip(),
            "driver_mobile": str(vehicle.get("driverMobile") or assignment.get("driverMobile") or "").strip(),
        })

    synced_routes = [
        {
            "route_name": str(route.get("routeName") or "").strip(),
            "route_note": str(route.get("routeNote") or "").strip(),
        }
        for route in routes
        if isinstance(route, dict) and str(route.get("routeName") or "").strip()
    ]
    synced_pickup_points = [
        {
            "route_name": str(point.get("routeName") or "").strip(),
            "pickup_point": str(point.get("villageName") or "").strip(),
            "trip_type": str(point.get("shift") or "").strip(),
        }
        for point in pickup_points
        if isinstance(point, dict) and str(point.get("villageName") or "").strip()
    ]

    return {
        "school_id": school_id,
        "students": synced_students,
        "vehicles": synced_vehicles,
        "routes": synced_routes,
        "pickup_points": synced_pickup_points,
    }


def sync_smart_bus_master_data():
    config = smart_bus_config()
    base_url = smart_bus_base_url()
    token = smart_bus_erp_token(base_url)
    if not base_url or not token:
        return {
            "ok": False,
            "configured": False,
            "error": "Smart Bus Tracking URL or ERP token is not configured.",
            "requiredEnv": [
                "SMART_BUS_TRACKING_BASE_URL",
                "SMART_BUS_TRACKING_DASHBOARD_URL",
                "SMART_BUS_ERP_TOKEN",
            ],
            **config,
        }
    payload = build_smart_bus_master_payload(read_state() or {})
    endpoint = f"{base_url}/api/erp/sync-master-data"
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        endpoint,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "ANPS-ERP-Smart-Bus-Sync/1.0 (+https://anps.thebrainerp.com)",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            result = json.loads(response.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        details = exc.read().decode("utf-8", errors="replace")
        return {"ok": False, "error": f"Smart Bus sync failed {exc.code}", "details": details, **config}
    except Exception as exc:
        return {"ok": False, "error": str(exc), **config}
    return {
        "ok": bool(result.get("ok", True)),
        "synced": result.get("synced", len(payload["students"])),
        "message": result.get("message", "ERP master data synced"),
        "payloadCount": len(payload["students"]),
        **config,
    }


def ensure_tenant_columns(conn):
    for table in sorted(TENANT_TABLES):
        if not table_exists(conn, table):
            continue
        if not table_has_column(conn, table, "school_id"):
            conn.execute(f"ALTER TABLE {table} ADD COLUMN school_id TEXT DEFAULT '{DEFAULT_SCHOOL_ID}'")
        conn.execute(f"UPDATE {table} SET school_id = ? WHERE school_id IS NULL OR school_id = ''", (DEFAULT_SCHOOL_ID,))
        conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{table}_school_id ON {table} (school_id)")


def init_db():
    with connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS app_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS auth_sessions (
                token TEXT PRIMARY KEY,
                user_json TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute("DELETE FROM auth_sessions WHERE expires_at <= CURRENT_TIMESTAMP")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS schools (
                school_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                status TEXT DEFAULT 'Active',
                plan TEXT,
                raw_json TEXT NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS students (
                admission_no TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                class_name TEXT,
                section TEXT,
                roll_no TEXT,
                father_name TEXT,
                dob TEXT,
                gender TEXT,
                category TEXT,
                mobile TEXT,
                shift TEXT,
                city TEXT,
                session TEXT,
                status TEXT,
                raw_json TEXT NOT NULL,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_students_class_section
                ON students (class_name, section);
            CREATE INDEX IF NOT EXISTS idx_students_name
                ON students (name);

            CREATE TABLE IF NOT EXISTS admission_forms (
                admission_no TEXT PRIMARY KEY,
                form_no TEXT,
                student_name TEXT,
                class_name TEXT,
                section TEXT,
                session TEXT,
                stage TEXT,
                disabled INTEGER DEFAULT 0,
                total_fee INTEGER DEFAULT 0,
                raw_json TEXT NOT NULL,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_admission_session
                ON admission_forms (session, class_name, section);

            CREATE TABLE IF NOT EXISTS fee_receipts (
                receipt_no TEXT PRIMARY KEY,
                admission_no TEXT,
                student_name TEXT,
                class_name TEXT,
                section TEXT,
                fee_head TEXT,
                fee_month TEXT,
                payment_date TEXT,
                entry_date TEXT,
                cash_amount INTEGER DEFAULT 0,
                bank_amount INTEGER DEFAULT 0,
                discount INTEGER DEFAULT 0,
                fine INTEGER DEFAULT 0,
                net_paid INTEGER DEFAULT 0,
                status TEXT,
                raw_json TEXT NOT NULL,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_fee_receipts_student
                ON fee_receipts (admission_no, fee_head, fee_month);
            CREATE INDEX IF NOT EXISTS idx_fee_receipts_date
                ON fee_receipts (payment_date, entry_date);

            CREATE TABLE IF NOT EXISTS classes (
                name TEXT PRIMARY KEY,
                status TEXT,
                raw_json TEXT NOT NULL,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS sections (
                class_name TEXT NOT NULL,
                name TEXT NOT NULL,
                status TEXT,
                raw_json TEXT NOT NULL,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (class_name, name)
            );
            CREATE TABLE IF NOT EXISTS sessions (
                name TEXT PRIMARY KEY,
                status TEXT,
                raw_json TEXT NOT NULL,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS state_backups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                reason TEXT,
                value TEXT NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS guardians (
                admission_no TEXT PRIMARY KEY,
                father_name TEXT,
                father_mobile TEXT,
                mother_name TEXT,
                mother_mobile TEXT,
                local_guardian_name TEXT,
                local_guardian_mobile TEXT,
                emergency_mobile TEXT,
                raw_json TEXT NOT NULL,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_guardians_mobile
                ON guardians (father_mobile, mother_mobile, local_guardian_mobile);

            CREATE TABLE IF NOT EXISTS staff_members (
                staff_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                mobile TEXT,
                email TEXT,
                role_name TEXT,
                designation TEXT,
                department TEXT,
                subject TEXT,
                status TEXT,
                raw_json TEXT NOT NULL,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_staff_designation
                ON staff_members (designation, department, status);

            CREATE TABLE IF NOT EXISTS fee_master (
                id TEXT PRIMARY KEY,
                session TEXT,
                class_name TEXT,
                student_type TEXT,
                admission_fee INTEGER DEFAULT 0,
                annual_fee INTEGER DEFAULT 0,
                form_fee INTEGER DEFAULT 0,
                tuition_fee INTEGER DEFAULT 0,
                transport_fee INTEGER DEFAULT 0,
                day_boarding_fee INTEGER DEFAULT 0,
                tiffin_fee INTEGER DEFAULT 0,
                robotics_fee INTEGER DEFAULT 0,
                raw_json TEXT NOT NULL,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_fee_master_class_type
                ON fee_master (session, class_name, student_type);

            CREATE TABLE IF NOT EXISTS fee_groups (
                id TEXT PRIMARY KEY,
                session TEXT,
                group_name TEXT,
                category TEXT,
                description TEXT,
                raw_json TEXT NOT NULL,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_fee_groups_session
                ON fee_groups (session, category);

            CREATE TABLE IF NOT EXISTS fee_payment_allocations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                receipt_no TEXT NOT NULL,
                admission_no TEXT,
                fee_head TEXT,
                fee_month TEXT,
                amount INTEGER DEFAULT 0,
                is_fine INTEGER DEFAULT 0,
                raw_json TEXT NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_fee_allocations_receipt
                ON fee_payment_allocations (receipt_no);
            CREATE INDEX IF NOT EXISTS idx_fee_allocations_student_month
                ON fee_payment_allocations (admission_no, fee_head, fee_month);

            CREATE TABLE IF NOT EXISTS transport_villages (
                village_name TEXT PRIMARY KEY,
                distance_km TEXT,
                new_student_fee INTEGER DEFAULT 0,
                promoted_student_fee INTEGER DEFAULT 0,
                special_student_fee INTEGER DEFAULT 0,
                raw_json TEXT NOT NULL,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_transport_villages_name
                ON transport_villages (village_name);

            CREATE TABLE IF NOT EXISTS transport_routes (
                route_name TEXT PRIMARY KEY,
                description TEXT,
                raw_json TEXT NOT NULL,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS transport_vehicles (
                vehicle_no TEXT PRIMARY KEY,
                vehicle_name TEXT,
                driver_name TEXT,
                driver_mobile TEXT,
                raw_json TEXT NOT NULL,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_transport_vehicle_name
                ON transport_vehicles (vehicle_name);

            CREATE TABLE IF NOT EXISTS transport_vehicle_assignments (
                id TEXT PRIMARY KEY,
                route_name TEXT,
                vehicle_no TEXT,
                vehicle_name TEXT,
                trip_shift TEXT,
                driver_name TEXT,
                raw_json TEXT NOT NULL,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_transport_assignments_route_shift
                ON transport_vehicle_assignments (route_name, trip_shift);

            CREATE TABLE IF NOT EXISTS transport_route_pickup_points (
                id TEXT PRIMARY KEY,
                route_name TEXT,
                village_name TEXT,
                trip_shift TEXT,
                pickup_time TEXT,
                sequence_no INTEGER DEFAULT 0,
                raw_json TEXT NOT NULL,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_transport_pickups_route
                ON transport_route_pickup_points (route_name, village_name);

            CREATE TABLE IF NOT EXISTS user_accounts (
                login_id TEXT PRIMARY KEY,
                full_name TEXT,
                role_name TEXT,
                account_type TEXT,
                linked_id TEXT,
                status TEXT,
                raw_json TEXT NOT NULL,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_user_accounts_role
                ON user_accounts (role_name, account_type, status);

            CREATE TABLE IF NOT EXISTS role_permissions (
                role_name TEXT PRIMARY KEY,
                permissions TEXT NOT NULL,
                raw_json TEXT NOT NULL,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS notices (
                id TEXT PRIMARY KEY,
                title TEXT,
                audience TEXT,
                notice_date TEXT,
                status TEXT,
                raw_json TEXT NOT NULL,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS complaints (
                id TEXT PRIMARY KEY,
                complaint_date TEXT,
                for_type TEXT,
                person_name TEXT,
                category TEXT,
                priority TEXT,
                status TEXT,
                source TEXT,
                raw_json TEXT NOT NULL,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_complaints_status
                ON complaints (status, for_type, priority);

            CREATE TABLE IF NOT EXISTS timetable_entries (
                id TEXT PRIMARY KEY,
                class_name TEXT,
                section TEXT,
                day_name TEXT,
                subject TEXT,
                teacher_name TEXT,
                time_from TEXT,
                time_to TEXT,
                room_no TEXT,
                raw_json TEXT NOT NULL,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_timetable_class_day
                ON timetable_entries (class_name, section, day_name);
            CREATE INDEX IF NOT EXISTS idx_timetable_teacher
                ON timetable_entries (teacher_name, day_name);

            CREATE TABLE IF NOT EXISTS syllabus_entries (
                id TEXT PRIMARY KEY,
                class_name TEXT,
                section TEXT,
                subject TEXT,
                teacher_name TEXT,
                topic TEXT,
                status TEXT,
                raw_json TEXT NOT NULL,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS holiday_reports (
                id TEXT PRIMARY KEY,
                holiday_date TEXT,
                name TEXT,
                type TEXT,
                details TEXT,
                raw_json TEXT NOT NULL,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS audit_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                actor TEXT,
                action TEXT,
                entity_type TEXT,
                entity_id TEXT,
                details TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS schema_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        ensure_default_school_row(conn)
        ensure_tenant_columns(conn)
        # BSFV outbox DDL uses SQLite trigger scripts; Postgres port is a follow-up.
        if not using_postgres():
            initialize_outbox(conn)
        conn.execute(
            """
            INSERT INTO schema_meta (key, value, updated_at)
            VALUES ('schema_version', ?, CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = CURRENT_TIMESTAMP
            """,
            (str(DB_SCHEMA_VERSION),),
        )
        # Postgres DDL is transactional; commit before read_state opens a new connection.
        conn.commit()
        state = read_state()
        if state:
            sync_state_tables(conn, state)


def money(value):
    return int("".join(ch for ch in str(value or "") if ch.isdigit()) or "0")


def first_non_zero_money(*values):
    for value in values:
        amount = money(value)
        if amount:
            return amount
    return 0


def payment_merge_key(payment):
    if not isinstance(payment, dict):
        return ""
    payment_id = str(payment.get("id") or "").strip()
    if payment_id:
        return f"id:{payment_id}"
    receipt = str(payment.get("receipt") or "").strip().lower()
    if receipt:
        allocations = []
        for allocation in payment.get("allocations") or []:
            if not isinstance(allocation, dict):
                continue
            allocations.append(
                {
                    "head": str(allocation.get("head") or "").strip(),
                    "month": str(allocation.get("month") or "").strip(),
                    "amount": money(allocation.get("amount")),
                    "date": str(allocation.get("date") or "").strip(),
                    "paymentType": str(allocation.get("paymentType") or "").strip(),
                }
            )
        signature = json.dumps(
            {
                "date": str(payment.get("date") or "").strip(),
                "amount": money(payment.get("amount")),
                "bankAmount": money(payment.get("bankAmount")),
                "cashAmount": money(payment.get("cashAmount")),
                "discountAmount": money(payment.get("discountAmount")),
                "allocations": allocations,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).lower()
        return f"receipt:{receipt}:{signature}"
    return "|".join(
        str(payment.get(key) or "").strip().lower()
        for key in ("date", "head", "month", "amount", "bankAmount", "cashAmount")
    )


def allocation_merge_key(allocation):
    if not isinstance(allocation, dict):
        return ""
    return "|".join(
        [
            str(allocation.get("head") or "").strip().lower(),
            str(allocation.get("month") or "").strip().lower(),
            str(money(allocation.get("amount"))),
            str(allocation.get("date") or "").strip().lower(),
            str(allocation.get("paymentType") or "").strip().lower(),
        ]
    )


def dedupe_payment_allocations(allocations):
    rows = []
    seen = set()
    for allocation in allocations or []:
        if not isinstance(allocation, dict):
            continue
        key = allocation_merge_key(allocation)
        if key in seen:
            continue
        seen.add(key)
        rows.append(allocation)
    return rows


def normalize_payment_record(payment):
    if not isinstance(payment, dict):
        return payment
    normalized = dict(payment)
    normalized["allocations"] = dedupe_payment_allocations(payment.get("allocations") or [])
    return normalized


def merge_payment_lists(server_payments, incoming_payments):
    merged = []
    index_by_key = {}
    for payment in list(server_payments or []) + list(incoming_payments or []):
        if not isinstance(payment, dict):
            continue
        clean_payment = normalize_payment_record(payment)
        key = payment_merge_key(clean_payment)
        if key not in index_by_key:
            index_by_key[key] = len(merged)
            merged.append(clean_payment)
            continue
        merged[index_by_key[key]] = normalize_payment_record({**merged[index_by_key[key]], **clean_payment})
    return merged


def deleted_payment_receipt_map(*maps):
    merged = {}
    for map_value in maps:
        if not isinstance(map_value, dict):
            continue
        for session, session_rows in map_value.items():
            if not isinstance(session_rows, dict):
                continue
            merged.setdefault(str(session), {})
            for admission_no, receipts in session_rows.items():
                if not isinstance(receipts, dict):
                    continue
                normalized_admission_no = normalize_admission_no(admission_no)
                if not normalized_admission_no:
                    continue
                merged[str(session)].setdefault(normalized_admission_no, {})
                for receipt_no, deleted_at in receipts.items():
                    normalized_receipt = str(receipt_no or "").strip().lower()
                    if normalized_receipt:
                        merged[str(session)][normalized_admission_no][normalized_receipt] = deleted_at or datetime.now().isoformat(timespec="seconds")
    return merged


def normalize_admission_no(value):
    clean = re.sub(r"\s*/\s*", "/", str(value or "").strip())
    clean = re.sub(r"\s+", "", clean)
    match = re.match(r"^(anps-adm/[^/]+/)(.+)$", clean, re.IGNORECASE)
    if match:
        serial = match.group(2).strip()
        canonical_serial = str(int(serial)) if serial.isdigit() else serial.lower()
        return f"{match.group(1).lower()}{canonical_serial}"
    return clean.lower()


def is_deleted_payment_receipt(deleted_map, session, admission_no, receipt_no):
    normalized_admission_no = normalize_admission_no(admission_no)
    normalized_receipt = str(receipt_no or "").strip().lower()
    if not normalized_receipt or not isinstance(deleted_map, dict):
        return False
    session_deleted = deleted_map.get(str(session), {})
    if not isinstance(session_deleted, dict):
        return False
    if session_deleted.get(normalized_admission_no, {}).get(normalized_receipt):
        return True
    return any(
        isinstance(receipts, dict) and receipts.get(normalized_receipt)
        for receipts in session_deleted.values()
    )


def live_payment_list(payments, deleted_map, session, admission_no):
    return [
        payment
        for payment in (payments or [])
        if isinstance(payment, dict)
        and not is_deleted_payment_receipt(deleted_map, session, admission_no, payment.get("receipt"))
    ]


def payment_admission_norm(value):
    """Student identity for receipt owners. Matches the screen's normalizeAdmissionNo."""
    clean = re.sub(r"\s*/\s*", "/", str(value or "").strip())
    clean = re.sub(r"\s+", "", clean)
    match = re.match(r"^(anps-adm/[^/]+/)(.+)$", clean, re.IGNORECASE)
    if match:
        serial = match.group(2).strip()
        canonical_serial = str(int(serial)) if serial.isdigit() else serial.lower()
        return f"{match.group(1).lower()}{canonical_serial}"
    return clean.lower()


def payment_keep_identity(payment):
    if not isinstance(payment, dict):
        return ""
    payment_id = str(payment.get("id") or "").strip()
    if payment_id:
        return f"id:{payment_id}"
    receipt = str(payment.get("receipt") or "").strip().lower()
    return f"receipt:{receipt}" if receipt else ""


def preferred_payment_admission_key(keys, students=None):
    keys = [str(key) for key in (keys or []) if str(key or "").strip()]
    if not keys:
        return ""
    normalized = payment_admission_norm(keys[0])
    for student in students or []:
        if not isinstance(student, dict):
            continue
        admission = str(student.get("admissionNo") or student.get("id") or student.get("admission_no") or "").strip()
        if admission and payment_admission_norm(admission) == normalized:
            return admission
    for key in keys:
        if not re.search(r"\s", key) and payment_admission_norm(key) == normalized:
            return key
    stripped = re.sub(r"\s+", "", re.sub(r"\s*/\s*", "/", keys[0].strip()))
    return stripped or keys[0]


def collapse_collected_payment_keys(collected, students=None):
    """One owner key per student. Same payment id on another spacing of the admission stays put."""
    if not isinstance(collected, dict):
        return {} if collected is None else collected
    students = students if isinstance(students, list) else []
    for session_rows in collected.values():
        if not isinstance(session_rows, dict):
            continue
        groups = {}
        for key in list(session_rows.keys()):
            norm = payment_admission_norm(key) or str(key or "").strip()
            if norm:
                groups.setdefault(norm, []).append(key)
        for keys in groups.values():
            canonical = preferred_payment_admission_key(keys, students)
            if not canonical:
                continue
            if not isinstance(session_rows.get(canonical), list):
                session_rows[canonical] = []
            seen = set()
            for payment in session_rows[canonical]:
                identity = payment_keep_identity(payment)
                if identity:
                    seen.add(identity)
            for key in keys:
                if key == canonical:
                    continue
                for payment in session_rows.get(key) or []:
                    if not isinstance(payment, dict):
                        continue
                    identity = payment_keep_identity(payment)
                    if identity and identity in seen:
                        continue
                    if identity:
                        seen.add(identity)
                    session_rows[canonical].append(payment)
                session_rows.pop(key, None)
    return collected


def merge_collected_payments(server_collected, incoming_collected, deleted_map=None):
    if not isinstance(server_collected, dict):
        server_collected = {}
    if not isinstance(incoming_collected, dict):
        incoming_collected = {}
    deleted_map = deleted_map if isinstance(deleted_map, dict) else {}
    merged = {}
    for session in sorted(set(server_collected) | set(incoming_collected)):
        server_session = server_collected.get(session) if isinstance(server_collected.get(session), dict) else {}
        incoming_session = incoming_collected.get(session) if isinstance(incoming_collected.get(session), dict) else {}
        merged[session] = {}
        for admission_no in sorted(set(server_session) | set(incoming_session)):
            merged[session][admission_no] = merge_payment_lists(
                live_payment_list(server_session.get(admission_no) or [], deleted_map, session, admission_no),
                live_payment_list(incoming_session.get(admission_no) or [], deleted_map, session, admission_no),
            )
    return collapse_collected_payment_keys(merged)


def merge_primitive_lists(server_items, incoming_items):
    merged = []
    seen = set()
    for item in [*(server_items if isinstance(server_items, list) else []), *(incoming_items if isinstance(incoming_items, list) else [])]:
        text = str(item or "").strip()
        if not text:
            continue
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        merged.append(text)
    return merged


def merge_transport_village_fees(server_fees, incoming_fees):
    if not isinstance(server_fees, dict):
        server_fees = {}
    if not isinstance(incoming_fees, dict):
        incoming_fees = {}
    merged = {}
    for village in sorted(set(server_fees) | set(incoming_fees), key=lambda value: str(value).lower()):
        server_row = server_fees.get(village) if isinstance(server_fees.get(village), dict) else {}
        incoming_row = incoming_fees.get(village) if isinstance(incoming_fees.get(village), dict) else {}
        row = {**server_row, **incoming_row}
        for key in ("newStudentFee", "promotedStudentFee", "specialStudentFee"):
            if not money(row.get(key)):
                row[key] = money(incoming_row.get(key)) or money(server_row.get(key))
        merged[village] = row
    return merged


def merge_deleted_transport_records(*maps):
    merged = {"routes": {}, "vehicles": {}, "assignments": {}, "pickupPoints": {}, "villages": {}}
    for map_value in maps:
        if not isinstance(map_value, dict):
            continue
        for group in merged:
            rows = map_value.get(group)
            if not isinstance(rows, dict):
                continue
            for key, deleted_at in rows.items():
                normalized_key = str(key or "").strip().lower()
                if normalized_key:
                    merged[group][normalized_key] = deleted_at or datetime.now().isoformat(timespec="seconds")
    return merged


def deleted_staff_map(*maps):
    merged = {}
    for map_value in maps:
        if not isinstance(map_value, dict):
            continue
        for staff_id, deleted_at in map_value.items():
            key = str(staff_id or "").strip().lower()
            if key:
                merged[key] = deleted_at or datetime.now().isoformat(timespec="seconds")
    return merged


def filter_deleted_staff(staff_list, deleted_map):
    deleted_map = deleted_map if isinstance(deleted_map, dict) else {}
    return [
        staff for staff in (staff_list if isinstance(staff_list, list) else [])
        if isinstance(staff, dict)
        and not deleted_map.get(str(staff.get("staffId") or staff.get("id") or staff.get("staff_id") or "").strip().lower())
    ]


EDITABLE_OBJECT_MERGE_RULES = {
    "disabledStudents": ["admissionNo", "name"],
    "staffMembers": ["staffId", "email", "phone", "mobile", "name"],
    "departments": ["name"],
    "roles": ["name"],
    "designations": ["name"],
    "userAccessAccounts": ["loginId", "id", "username"],
    "studentUserAccounts": ["loginId", "admissionNo"],
    "studentAbsenceRequests": ["id", "studentId", "absenceDate"],
    "mobileAppActivity": ["loginId", "admissionNo"],
    "feeReminderHistory": ["id"],
    "bankAccounts": ["id", "bankName", "accountLast4"],
    "admissionEnquiries": ["id", "mobile", "studentName"],
    "complaintRecords": ["id", "complaintNo", "subject"],
    "staffAttendanceRecords": ["id", "staffId", "date"],
    "syllabusEntries": ["id"],
    "marksheetEntries": ["id", "studentAdmissionNo", "exam", "subject"],
    "externalExamFees": ["id", "admissionNo", "examName", "subject"],
    "holidayReports": ["id", "date", "holidayName"],
    "notices": ["id", "title"],
    "teacherNoticeRequests": ["id", "title", "teacherId"],
    "teacherLeaves": ["id", "teacherId", "from", "to", "type"],
    "teacherAdvisories": ["id", "teacherId", "subject"],
    "homeworkDoubts": ["id", "homeworkId", "studentAdmissionNo"],
    "classworkEntries": ["id"],
    "teacherRatings": ["id"],
}


# A mobile edit must survive a stale full-state save that still has the old copy.
_MOBILE_PATCH_NEWER_WINS = {
    "homeworkDoubts",
    "teacherAdvisories",
    "classworkEntries",
    "complaintRecords",
    "teacherRatings",
    "mobileAppActivity",
}


PRIMITIVE_SETUP_LIST_UPDATED_AT = {
    "customAdmissionClasses": "customAdmissionClassesUpdatedAt",
    "customAdmissionSections": "customAdmissionSectionsUpdatedAt",
    "customSubjects": "customSubjectsUpdatedAt",
}


def merge_primitive_setup_list(server_state, incoming_state, key):
    updated_key = PRIMITIVE_SETUP_LIST_UPDATED_AT.get(key)
    if updated_key:
        server_time = record_updated_time({"updatedAt": (server_state or {}).get(updated_key)})
        incoming_time = record_updated_time({"updatedAt": (incoming_state or {}).get(updated_key)})
        if server_time or incoming_time:
            return merge_primitive_lists(
                [],
                (incoming_state if incoming_time >= server_time else server_state).get(key) or [],
            )
    return merge_primitive_lists(
        (server_state or {}).get(key) or [],
        (incoming_state or {}).get(key) or [],
    )


def class_timetable_group_key(entry):
    if not isinstance(entry, dict):
        return ""
    class_section = str(
        entry.get("classSection")
        or " ".join(
            part
            for part in (
                str(entry.get("className") or "").strip(),
                str(entry.get("sectionName") or "").strip(),
            )
            if part
        )
    ).strip().lower()
    day = str(entry.get("day") or "").strip().lower()
    return f"{class_section}|{day}" if class_section or day else ""


def merge_class_timetable_entries(server_entries, incoming_entries):
    groups = {}
    for source, entries in (("server", server_entries or []), ("incoming", incoming_entries or [])):
        if not isinstance(entries, list):
            continue
        for entry in entries:
            key = class_timetable_group_key(entry)
            if not key:
                continue
            groups.setdefault(key, {"server": [], "incoming": []})[source].append(entry)
    merged = []
    for group in groups.values():
        server_time = max([record_updated_time(entry) for entry in group["server"]] or [0])
        incoming_time = max([record_updated_time(entry) for entry in group["incoming"]] or [0])
        if group["incoming"] and (not group["server"] or incoming_time >= server_time):
            merged.extend(group["incoming"])
        else:
            merged.extend(group["server"])
    return sorted(
        merged,
        key=lambda entry: (
            str(entry.get("classSection") or ""),
            str(entry.get("day") or ""),
            numeric_value(entry.get("period")),
        ),
    )


def merge_class_subject_assignments(server_state, incoming_state):
    server_assignments = server_state.get("classSubjectAssignments") if isinstance(server_state.get("classSubjectAssignments"), dict) else {}
    incoming_assignments = incoming_state.get("classSubjectAssignments") if isinstance(incoming_state.get("classSubjectAssignments"), dict) else {}
    server_time = record_updated_time({"updatedAt": server_state.get("classSubjectAssignmentsUpdatedAt")})
    incoming_time = record_updated_time({"updatedAt": incoming_state.get("classSubjectAssignmentsUpdatedAt")})
    if server_time or incoming_time:
        source = incoming_assignments if incoming_time >= server_time else server_assignments
        updated_at = incoming_state.get("classSubjectAssignmentsUpdatedAt") if incoming_time >= server_time else server_state.get("classSubjectAssignmentsUpdatedAt")
        return {
            str(class_name): list(dict.fromkeys(str(subject).strip() for subject in subjects if str(subject).strip()))
            for class_name, subjects in source.items()
            if isinstance(subjects, list)
        }, updated_at or ""
    merged = {}
    for source in (server_assignments, incoming_assignments):
        for class_name, subjects in source.items():
            if not isinstance(subjects, list):
                continue
            key = str(class_name)
            merged.setdefault(key, [])
            merged[key] = list(dict.fromkeys([*merged[key], *(str(subject).strip() for subject in subjects if str(subject).strip())]))
    return merged, ""


def transport_assignment_key(item):
    if not isinstance(item, dict):
        return ""
    return "|".join(
        [
            str(item.get("routeName") or "").strip().lower(),
            str(item.get("vehicleNo") or "").strip().lower(),
            str(item.get("shift") or item.get("tripShift") or "").strip().lower(),
        ]
    )


def transport_pickup_point_key(item):
    if not isinstance(item, dict):
        return ""
    return "|".join(
        [
            normalize_lookup(item.get("villageName") or item.get("pickupPoint") or ""),
            str(item.get("routeName") or "").strip().lower(),
            str(item.get("shift") or item.get("tripShift") or "").strip().lower(),
        ]
    )


def prefer_explicit_active_session(server_state, incoming_state, merged):
    """Keep the academic session from the latest explicit dropdown change.

    Ordinary saves, and browsers that do not send activeSessionTouchedAt, must
    not write activeSession. That field used to flip back to 2027-28 whenever
    another open screen saved fees or any other data.
    """
    if not isinstance(merged, dict):
        return merged
    server_state = server_state if isinstance(server_state, dict) else {}
    incoming_state = incoming_state if isinstance(incoming_state, dict) else {}
    server_session = str(server_state.get("activeSession") or "").strip()
    incoming_session = str(incoming_state.get("activeSession") or "").strip()
    server_touch = str(server_state.get("activeSessionTouchedAt") or "").strip()
    incoming_touch = str(incoming_state.get("activeSessionTouchedAt") or "").strip()
    if incoming_touch and incoming_touch >= server_touch and incoming_session:
        merged["activeSession"] = incoming_session
        merged["activeSessionTouchedAt"] = incoming_touch
        return merged
    if server_session:
        merged["activeSession"] = server_session
    if server_touch:
        merged["activeSessionTouchedAt"] = server_touch
    elif not incoming_touch:
        merged.pop("activeSessionTouchedAt", None)
    return merged


def merge_state_without_losing_receipts(server_state, incoming_state):
    if not isinstance(server_state, dict):
        server_state = {}
    if not isinstance(incoming_state, dict):
        incoming_state = {}
    merged = dict(incoming_state)
    merged["deletedStaff"] = deleted_staff_map(
        server_state.get("deletedStaff"),
        incoming_state.get("deletedStaff"),
    )
    merged["students"] = merge_student_lists(
        server_state.get("students") or [],
        incoming_state.get("students") or [],
    )
    merged["deletedPaymentReceipts"] = deleted_payment_receipt_map(
        server_state.get("deletedPaymentReceipts") or {},
        incoming_state.get("deletedPaymentReceipts") or {},
    )
    merged["collectedPayments"] = merge_collected_payments(
        server_state.get("collectedPayments") or {},
        incoming_state.get("collectedPayments") or {},
        merged["deletedPaymentReceipts"],
    )
    merged["mobileAppSettings"] = {
        **(server_state.get("mobileAppSettings") if isinstance(server_state.get("mobileAppSettings"), dict) else {}),
        **(incoming_state.get("mobileAppSettings") if isinstance(incoming_state.get("mobileAppSettings"), dict) else {}),
    }
    merged["staffBiometricDevice"] = {
        **(server_state.get("staffBiometricDevice") if isinstance(server_state.get("staffBiometricDevice"), dict) else {}),
        **(incoming_state.get("staffBiometricDevice") if isinstance(incoming_state.get("staffBiometricDevice"), dict) else {}),
    }
    merged["deletedTransportRecords"] = merge_deleted_transport_records(
        server_state.get("deletedTransportRecords"),
        incoming_state.get("deletedTransportRecords"),
    )
    for key, fields in EDITABLE_OBJECT_MERGE_RULES.items():
        server_items = server_state.get(key) or []
        incoming_items = incoming_state.get(key) or []
        if key in _MOBILE_PATCH_NEWER_WINS:
            merged[key] = merge_object_lists_keep_newer(server_items, incoming_items, fields)
        else:
            merged[key] = merge_object_lists(server_items, incoming_items, fields)
    merged["staffMembers"] = filter_deleted_staff(merged.get("staffMembers"), merged["deletedStaff"])
    if "schoolChats" in incoming_state:
        merged["schoolChats"] = merge_school_chats(server_state.get("schoolChats") or [], incoming_state.get("schoolChats") or [])
    else:
        merged["schoolChats"] = server_state.get("schoolChats") or []
    merged["rolePermissions"] = {
        **(server_state.get("rolePermissions") if isinstance(server_state.get("rolePermissions"), dict) else {}),
        **(incoming_state.get("rolePermissions") if isinstance(incoming_state.get("rolePermissions"), dict) else {}),
    }
    merged["rolePermissionAudit"] = {
        **(server_state.get("rolePermissionAudit") if isinstance(server_state.get("rolePermissionAudit"), dict) else {}),
        **(incoming_state.get("rolePermissionAudit") if isinstance(incoming_state.get("rolePermissionAudit"), dict) else {}),
    }
    merged["classTimetableEntries"] = merge_class_timetable_entries(
        server_state.get("classTimetableEntries") or [],
        incoming_state.get("classTimetableEntries") or [],
    )
    merged["classSubjectAssignments"], merged["classSubjectAssignmentsUpdatedAt"] = merge_class_subject_assignments(server_state, incoming_state)
    for key, updated_key in PRIMITIVE_SETUP_LIST_UPDATED_AT.items():
        server_time = record_updated_time({"updatedAt": server_state.get(updated_key)})
        incoming_time = record_updated_time({"updatedAt": incoming_state.get(updated_key)})
        merged[key] = merge_primitive_setup_list(server_state, incoming_state, key)
        if incoming_time >= server_time:
            merged[updated_key] = incoming_state.get(updated_key) or server_state.get(updated_key) or ""
        else:
            merged[updated_key] = server_state.get(updated_key) or incoming_state.get(updated_key) or ""
    merged["transportRoutes"] = merge_object_lists_by_composite_key(
        server_state.get("transportRoutes") or [],
        incoming_state.get("transportRoutes") or [],
        ["routeName"],
    )
    merged["transportRoutes"] = [
        route for route in merged["transportRoutes"]
        if not merged["deletedTransportRecords"]["routes"].get(str(route.get("routeName") or "").strip().lower())
    ]
    merged["transportVehicles"] = merge_object_lists_by_composite_key(
        server_state.get("transportVehicles") or [],
        incoming_state.get("transportVehicles") or [],
        ["vehicleNo"],
    )
    merged["transportVehicles"] = [
        vehicle for vehicle in merged["transportVehicles"]
        if not merged["deletedTransportRecords"]["vehicles"].get(str(vehicle.get("vehicleNo") or "").strip().lower())
    ]
    merged["transportVehicleAssignments"] = merge_object_lists_by_composite_key(
        server_state.get("transportVehicleAssignments") or [],
        incoming_state.get("transportVehicleAssignments") or [],
        ["routeName", "vehicleNo", "shift", "tripShift"],
    )
    merged["transportVehicleAssignments"] = [
        assignment for assignment in merged["transportVehicleAssignments"]
        if not merged["deletedTransportRecords"]["assignments"].get(transport_assignment_key(assignment))
        and not merged["deletedTransportRecords"]["routes"].get(str(assignment.get("routeName") or "").strip().lower())
        and not merged["deletedTransportRecords"]["vehicles"].get(str(assignment.get("vehicleNo") or "").strip().lower())
    ]
    merged["transportRoutePickupPoints"] = merge_object_lists_by_composite_key(
        server_state.get("transportRoutePickupPoints") or [],
        incoming_state.get("transportRoutePickupPoints") or [],
        ["villageName", "routeName", "shift", "tripShift"],
    )
    merged["transportRoutePickupPoints"] = [
        point for point in merged["transportRoutePickupPoints"]
        if not merged["deletedTransportRecords"]["pickupPoints"].get(transport_pickup_point_key(point))
        and not merged["deletedTransportRecords"]["routes"].get(str(point.get("routeName") or "").strip().lower())
        and not merged["deletedTransportRecords"]["villages"].get(normalize_lookup(point.get("villageName") or point.get("pickupPoint") or ""))
    ]
    merged["transportVillages"] = merge_primitive_lists(
        server_state.get("transportVillages") or [],
        incoming_state.get("transportVillages") or [],
    )
    merged["transportVillages"] = [
        village for village in merged["transportVillages"]
        if not merged["deletedTransportRecords"]["villages"].get(normalize_lookup(village))
    ]
    merged["customTransportVillages"] = merge_primitive_lists(
        server_state.get("customTransportVillages") or [],
        incoming_state.get("customTransportVillages") or [],
    )
    merged["transportVillageDistances"] = {
        **(server_state.get("transportVillageDistances") if isinstance(server_state.get("transportVillageDistances"), dict) else {}),
        **(incoming_state.get("transportVillageDistances") if isinstance(incoming_state.get("transportVillageDistances"), dict) else {}),
    }
    merged["transportVillageFees"] = merge_transport_village_fees(
        server_state.get("transportVillageFees") or {},
        incoming_state.get("transportVillageFees") or {},
    )
    push_tokens = {}
    for item in [*(server_state.get("mobilePushTokens") or []), *(incoming_state.get("mobilePushTokens") or [])]:
        if not isinstance(item, dict):
            continue
        token = str(item.get("token") or "").strip()
        if token:
            push_tokens[token] = {**push_tokens.get(token, {}), **item}
    merged["mobilePushTokens"] = list(push_tokens.values())[:5000]
    homework_items, deleted_homework_ids = merge_homework_entries(server_state, incoming_state)
    merged["homework"] = homework_items
    merged["deletedHomeworkIds"] = deleted_homework_ids
    prefer_explicit_active_session(server_state, incoming_state, merged)
    return merged


def receipt_serial(receipt_no="", receipt_year=""):
    match = re.match(r"^ANPS/(\d{4})-(\d+)$", str(receipt_no or "").strip(), re.IGNORECASE)
    if not match or (receipt_year and match.group(1) != str(receipt_year)):
        return 0
    return int(match.group(2) or 0)


def next_receipt_no_for_state(state, session, deleted_map=None):
    receipt_year = str(session or datetime.now().year).split("-")[0] or str(datetime.now().year)
    payments_by_student = ((state.get("collectedPayments") or {}).get(session) or {})
    deleted_map = deleted_map if isinstance(deleted_map, dict) else {}
    highest = 0
    used = set()
    if isinstance(payments_by_student, dict):
        for payments in payments_by_student.values():
            if not isinstance(payments, list):
                continue
            for payment in payments:
                receipt = str((payment or {}).get("receipt") or "").strip()
                if receipt:
                    used.add(receipt)
                    highest = max(highest, receipt_serial(receipt, receipt_year))
    for receipts in (deleted_map.get(str(session), {}) or {}).values():
        if not isinstance(receipts, dict):
            continue
        for receipt in receipts:
            clean_receipt = str(receipt or "").strip()
            if clean_receipt:
                used.add(clean_receipt)
                highest = max(highest, receipt_serial(clean_receipt, receipt_year))
    serial = highest + 1
    while True:
        candidate = f"ANPS/{receipt_year}-{serial:03d}"
        if candidate not in used:
            return candidate
        serial += 1


def find_student_by_admission(state, admission_no):
    wanted = normalize_admission_no(admission_no)
    for student in state.get("students", []) or []:
        current = student.get("admissionNo") or student.get("id") or student.get("admission_no") or ""
        if normalize_admission_no(current) == wanted:
            return student
    return {}


def payment_receipt_owner(state, session, receipt_no):
    receipt = str(receipt_no or "").strip().lower()
    if not receipt:
        return ""
    session_payments = ((state.get("collectedPayments") or {}).get(session) or {})
    if not isinstance(session_payments, dict):
        return ""
    for admission_no, payments in session_payments.items():
        if any(str((payment or {}).get("receipt") or "").strip().lower() == receipt for payment in payments or []):
            return admission_no
    return ""


def merge_object_lists(server_items, incoming_items, key_fields):
    merged = []
    index_by_key = {}

    def item_key(item):
        if not isinstance(item, dict):
            return ""
        for field in key_fields:
            value = str(item.get(field) or "").strip().lower()
            if value:
                return f"{field}:{value}"
        return ""

    for item in [*(server_items or []), *(incoming_items or [])]:
        if not isinstance(item, dict):
            continue
        key = item_key(item)
        if key and key in index_by_key:
            merged[index_by_key[key]] = {**merged[index_by_key[key]], **item}
            continue
        index_by_key[key or f"row:{len(merged)}"] = len(merged)
        merged.append(item)
    return merged


def _school_chat_key(item):
    if not isinstance(item, dict):
        return ""
    admission = str(item.get("studentAdmissionNo") or item.get("studentId") or "").strip().lower()
    if admission:
        return admission
    return str(item.get("id") or "").strip().lower()


def _merge_chat_messages(left, right):
    merged = []
    seen = set()
    for message in [*(left or []), *(right or [])]:
        if not isinstance(message, dict):
            continue
        message_id = str(message.get("id") or "").strip()
        if not message_id or message_id in seen:
            continue
        seen.add(message_id)
        merged.append(message)
    merged.sort(key=lambda item: str(item.get("at") or ""))
    return merged


def merge_school_chats(server_items, incoming_items):
    """Keep every student and school message. A later save must not drop the other side."""
    merged = {}
    order = []
    for item in [*(server_items or []), *(incoming_items or [])]:
        if not isinstance(item, dict):
            continue
        key = _school_chat_key(item)
        if not key:
            continue
        current = merged.get(key)
        if not current:
            merged[key] = {**item, "messages": _merge_chat_messages(item.get("messages"), [])}
            order.append(key)
            continue
        messages = _merge_chat_messages(current.get("messages"), item.get("messages"))
        newer = item if record_updated_time(item) >= record_updated_time(current) else current
        merged[key] = {
            **current,
            **item,
            "studentName": newer.get("studentName") or current.get("studentName") or "",
            "className": newer.get("className") or current.get("className") or "",
            "studentAdmissionNo": current.get("studentAdmissionNo") or item.get("studentAdmissionNo") or "",
            "messages": messages,
            "updatedAt": (messages[-1].get("at") if messages else "") or newer.get("updatedAt") or "",
        }
    chats = [merged[key] for key in order]
    chats.sort(key=lambda item: str(item.get("updatedAt") or ""), reverse=True)
    return chats


def merge_object_lists_keep_newer(server_items, incoming_items, key_fields):
    """Union by id. When both sides have the row, the newer updatedAt wins."""
    merged = []
    index_by_key = {}

    def item_key(item):
        if not isinstance(item, dict):
            return ""
        for field in key_fields:
            value = str(item.get(field) or "").strip().lower()
            if value:
                return f"{field}:{value}"
        return ""

    for item in [*(server_items or []), *(incoming_items or [])]:
        if not isinstance(item, dict):
            continue
        key = item_key(item)
        if key and key in index_by_key:
            current = merged[index_by_key[key]]
            if record_updated_time(item) >= record_updated_time(current):
                merged[index_by_key[key]] = {**current, **item}
            else:
                merged[index_by_key[key]] = {**item, **current}
            continue
        index_by_key[key or f"row:{len(merged)}"] = len(merged)
        merged.append(item)
    return merged


def merge_object_lists_by_composite_key(server_items, incoming_items, key_fields):
    merged = []
    index_by_key = {}

    def item_key(item):
        if not isinstance(item, dict):
            return ""
        parts = []
        for field in key_fields:
            value = str(item.get(field) or "").strip().lower()
            if value:
                parts.append(f"{field}:{value}")
        return "|".join(parts)

    for item in [*(server_items or []), *(incoming_items or [])]:
        if not isinstance(item, dict):
            continue
        key = item_key(item) or json.dumps(item, ensure_ascii=False, sort_keys=True)
        if key in index_by_key:
            merged[index_by_key[key]] = {**merged[index_by_key[key]], **item}
            continue
        index_by_key[key] = len(merged)
        merged.append(item)
    return merged


def normalize_admission_no(value):
    return "".join(ch.lower() for ch in str(value or "") if ch.isalnum())


def student_login_candidates(student):
    admission_no = str(student.get("admissionNo") or student.get("id") or student.get("admission_no") or "").strip()
    normalized = normalize_admission_no(admission_no)
    candidates = {admission_no.lower(), normalized}
    if normalized:
        candidates.add(f"anps{normalized[-3:]}")
        candidates.add(f"anps{normalized[-4:]}")
    return {item for item in candidates if item}


def student_password_candidates(student):
    return {
        str(student.get("mobile") or "").strip(),
        str(student.get("fatherMobile") or "").strip(),
        str(student.get("motherMobile") or "").strip(),
        str(student.get("guardianMobile") or "").strip(),
        str(student.get("emergencyContact") or student.get("emergencyMobile") or "").strip(),
    } - {""}


def staff_login_candidates(staff):
    staff_id = str(staff.get("staffId") or staff.get("id") or staff.get("staff_id") or "").strip()
    return {
        staff_id.lower(),
        str(staff.get("loginId") or staff.get("username") or "").strip().lower(),
        str(staff.get("email") or "").strip().lower(),
        str(staff.get("phone") or staff.get("mobile") or "").strip().lower(),
    } - {""}


def staff_password_candidates(staff):
    return {
        str(staff.get("password") or "").strip(),
        str(staff.get("phone") or staff.get("mobile") or "").strip(),
        str(staff.get("emergencyPhone") or "").strip(),
    } - {""}


def record_updated_time(item):
    raw = ""
    if isinstance(item, dict):
        raw = item.get("updatedAt") or item.get("modifiedAt") or item.get("savedAt") or item.get("createdAt") or ""
    if isinstance(raw, (int, float)):
        return float(raw)
    if not raw:
        return 0
    try:
        text = str(raw).replace("Z", "+00:00")
        return datetime.fromisoformat(text).timestamp()
    except Exception:
        return 0


def merge_student_services(primary, secondary):
    primary_services = primary.get("otherServices") if isinstance(primary.get("otherServices"), list) else []
    secondary_services = secondary.get("otherServices") if isinstance(secondary.get("otherServices"), list) else []
    services = list(dict.fromkeys([*primary_services, *secondary_services]))
    has_transport = (
        bool(primary.get("transportRequired"))
        or bool(secondary.get("transportRequired"))
        or "Transport" in services
    )
    has_special = "Special/Custom" in services
    if has_special:
        services = [service for service in services if service != "Transport"]
    elif has_transport and "Transport" not in services:
        services.append("Transport")
    return services


def merge_student_record(server_student, incoming_student):
    server_time = record_updated_time(server_student)
    incoming_time = record_updated_time(incoming_student)
    if server_time or incoming_time:
        if incoming_time >= server_time:
            return {**server_student, **incoming_student}
        return {**incoming_student, **server_student}
    merged = {**server_student, **incoming_student}
    merged["otherServices"] = merge_student_services(server_student, incoming_student)
    merged["transportRequired"] = "Transport" in merged["otherServices"] and "Special/Custom" not in merged["otherServices"]
    if not numeric_value(merged.get("transportFee")):
        merged["transportFee"] = incoming_student.get("transportFee") or server_student.get("transportFee") or 0
    return merged


def numeric_value(value):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0


def merge_student_lists(server_students, incoming_students):
    merged = []
    index_by_key = {}
    for student in [*(server_students if isinstance(server_students, list) else []), *(incoming_students if isinstance(incoming_students, list) else [])]:
        if not isinstance(student, dict):
            continue
        key = normalize_admission_no(student.get("admissionNo")) or str(student.get("name") or "").strip().lower()
        if not key:
            continue
        if key not in index_by_key:
            index_by_key[key] = len(merged)
            merged.append(student)
            continue
        index = index_by_key[key]
        merged[index] = merge_student_record(merged[index], student)
    return merged


def full_name(form):
    return " ".join(
        str(form.get(k) or "").strip()
        for k in ("firstName", "middleName", "lastName")
        if str(form.get(k) or "").strip()
    )


def upsert_json_row(conn, table, key_columns, data, values):
    if table in TENANT_TABLES and "school_id" not in values:
        values = {
            "school_id": normalize_school_id(
                (data or {}).get("school_id")
                or (data or {}).get("schoolId")
                or DEFAULT_SCHOOL_ID
            ),
            **values,
        }
    columns = list(values)
    placeholders = ", ".join("?" for _ in columns)
    updates = ", ".join(
        f"{col}=excluded.{col}" for col in columns if col not in key_columns
    )
    sql = f"""
        INSERT INTO {table} ({", ".join(columns)})
        VALUES ({placeholders})
        ON CONFLICT({", ".join(key_columns)}) DO UPDATE SET
            {updates},
            updated_at=CURRENT_TIMESTAMP
    """
    conn.execute(sql, [values[col] for col in columns])


def ensure_default_school_row(conn, state=None):
    state = ensure_state_school(state or fresh_state())
    schools = state.get("schools") if isinstance(state, dict) else []
    if not isinstance(schools, list) or not schools:
        schools = [default_school()]
    for school in schools:
        if not isinstance(school, dict):
            continue
        school_id = normalize_school_id(school.get("school_id") or school.get("schoolId") or school.get("id"))
        row = {
            **default_school(),
            **school,
            "id": school_id,
            "school_id": school_id,
        }
        upsert_json_row(
            conn,
            "schools",
            ["school_id"],
            row,
            {
                "school_id": school_id,
                "name": row.get("name") or DEFAULT_SCHOOL_NAME,
                "status": row.get("status") or "Active",
                "plan": row.get("plan") or "Single School",
                "raw_json": json.dumps(row, ensure_ascii=False),
            },
        )


def sync_state_tables(conn, state):
    state = ensure_state_school(state or {})
    school_id = school_id_from_state(state)
    deleted_receipts = deleted_payment_receipt_map(state.get("deletedPaymentReceipts") or {})
    ensure_default_school_row(conn, state)
    for table in (
        "students",
        "guardians",
        "admission_forms",
        "fee_receipts",
        "fee_payment_allocations",
        "classes",
        "sections",
        "sessions",
        "staff_members",
        "fee_master",
        "fee_groups",
        "transport_villages",
        "transport_routes",
        "transport_vehicles",
        "transport_vehicle_assignments",
        "transport_route_pickup_points",
        "user_accounts",
        "role_permissions",
        "notices",
        "complaints",
        "timetable_entries",
        "syllabus_entries",
        "holiday_reports",
    ):
        if table in TENANT_TABLES and table_has_column(conn, table, "school_id"):
            conn.execute(f"DELETE FROM {table} WHERE school_id = ?", (school_id,))
        else:
            conn.execute(f"DELETE FROM {table}")

    for student in state.get("students", []) or []:
        admission_no = student.get("id") or student.get("admissionNo")
        name = student.get("name") or "Student"
        if not admission_no:
            continue
        class_name = student.get("klass") or student.get("class") or student.get("className") or ""
        guardian_mobile = (
            student.get("guardianMobile")
            or student.get("fatherMobile")
            or student.get("motherMobile")
            or student.get("mobile")
            or ""
        )
        upsert_json_row(
            conn,
            "students",
            ["admission_no"],
            student,
            {
                "admission_no": str(admission_no),
                "name": str(name),
                "class_name": class_name,
                "section": student.get("section") or "",
                "roll_no": str(student.get("rollNo") or ""),
                "father_name": student.get("fatherName") or student.get("guardian") or "",
                "dob": student.get("dob") or "",
                "gender": student.get("gender") or "",
                "category": student.get("category") or "",
                "mobile": str(guardian_mobile),
                "shift": student.get("shift") or "",
                "city": student.get("city") or student.get("villageTown") or "",
                "session": student.get("session") or state.get("selectedSession") or state.get("settings", {}).get("academicYear") or "",
                "status": student.get("status") or ("Disabled" if student.get("disabled") else "Active"),
                "raw_json": json.dumps(student, ensure_ascii=False),
            },
        )
        upsert_json_row(
            conn,
            "guardians",
            ["admission_no"],
            student,
            {
                "admission_no": str(admission_no),
                "father_name": student.get("fatherName") or student.get("guardian") or "",
                "father_mobile": str(student.get("fatherMobile") or ""),
                "mother_name": student.get("motherName") or "",
                "mother_mobile": str(student.get("motherMobile") or ""),
                "local_guardian_name": student.get("localGuardianName") or student.get("guardian") or "",
                "local_guardian_mobile": str(student.get("guardianMobile") or ""),
                "emergency_mobile": str(student.get("emergencyContact") or student.get("emergencyMobile") or ""),
                "raw_json": json.dumps(student, ensure_ascii=False),
            },
        )

    for form in state.get("admissionForms", []) or []:
        admission_no = form.get("admissionNumber")
        if not admission_no:
            continue
        upsert_json_row(
            conn,
            "admission_forms",
            ["admission_no"],
            form,
            {
                "admission_no": str(admission_no),
                "form_no": form.get("formNumber") or "",
                "student_name": full_name(form) or "Admission Student",
                "class_name": form.get("classOfAdmission") or "",
                "section": form.get("section") or "",
                "session": form.get("session") or state.get("selectedSession") or "",
                "stage": form.get("stage") or "",
                "disabled": 1 if form.get("disabled") else 0,
                "total_fee": money(form.get("feeTotal")),
                "raw_json": json.dumps(form, ensure_ascii=False),
            },
        )

    selected_session = state.get("activeSession") or state.get("selectedSession") or state.get("settings", {}).get("academicYear") or "2026-27"

    for receipt in state.get("fees", []) or []:
        receipt_no = receipt.get("receipt")
        if not receipt_no:
            continue
        if is_deleted_payment_receipt(deleted_receipts, selected_session, receipt.get("admissionNo") or "", receipt_no):
            continue
        cash = money(receipt.get("cashAmount"))
        bank = money(receipt.get("upiAmount"))
        net = money(receipt.get("amount")) or cash + bank
        upsert_json_row(
            conn,
            "fee_receipts",
            ["receipt_no"],
            receipt,
            {
                "receipt_no": str(receipt_no),
                "admission_no": receipt.get("admissionNo") or "",
                "student_name": receipt.get("student") or "",
                "class_name": receipt.get("klass") or "",
                "section": receipt.get("section") or "",
                "fee_head": receipt.get("term") or "",
                "fee_month": receipt.get("month") or "",
                "payment_date": receipt.get("paymentDate") or receipt.get("date") or "",
                "entry_date": receipt.get("entryDate") or "",
                "cash_amount": cash,
                "bank_amount": bank,
                "discount": money(receipt.get("discount")),
                "fine": money(receipt.get("fine")),
                "net_paid": net,
                "status": receipt.get("status") or "",
                "raw_json": json.dumps(receipt, ensure_ascii=False),
            },
        )

    collected = state.get("collectedPayments", {}) or {}
    if isinstance(collected, dict):
        for session, student_payments in collected.items():
            if not isinstance(student_payments, dict):
                continue
            for admission_no, payments in student_payments.items():
                student = next(
                    (
                        item
                        for item in state.get("students", []) or []
                        if str(item.get("admissionNo") or item.get("id") or "") == str(admission_no)
                    ),
                    {},
                )
                for payment in payments or []:
                    receipt_no = payment.get("receipt")
                    if not receipt_no:
                        continue
                    if is_deleted_payment_receipt(deleted_receipts, session, admission_no, receipt_no):
                        continue
                    allocations = dedupe_payment_allocations(payment.get("allocations") or [])
                    fine_total = sum(
                        money(item.get("amount"))
                        for item in allocations
                        if "fine" in str(item.get("head") or "").lower()
                    )
                    net_paid = money(payment.get("amount")) or money(payment.get("bankAmount")) + money(payment.get("cashAmount"))
                    fee_heads = ", ".join(
                        sorted({str(item.get("head") or "") for item in allocations if str(item.get("head") or "").strip()})
                    )
                    fee_months = ", ".join(
                        sorted({str(item.get("month") or "") for item in allocations if str(item.get("month") or "").strip()})
                    )
                    upsert_json_row(
                        conn,
                        "fee_receipts",
                        ["receipt_no"],
                        payment,
                        {
                            "receipt_no": str(receipt_no),
                            "admission_no": str(admission_no),
                            "student_name": student.get("name") or "",
                            "class_name": student.get("klass") or student.get("class") or "",
                            "section": student.get("section") or "",
                            "fee_head": fee_heads,
                            "fee_month": fee_months,
                            "payment_date": payment.get("date") or "",
                            "entry_date": payment.get("date") or "",
                            "cash_amount": money(payment.get("cashAmount")),
                            "bank_amount": money(payment.get("bankAmount")),
                            "discount": money(payment.get("discountAmount")),
                            "fine": fine_total,
                            "net_paid": net_paid,
                            "status": "Paid",
                            "raw_json": json.dumps({**payment, "allocations": allocations, "session": session}, ensure_ascii=False),
                        },
                    )
                    for allocation in allocations:
                        head = str(allocation.get("head") or "")
                        conn.execute(
                            """
                            INSERT INTO fee_payment_allocations
                                (school_id, receipt_no, admission_no, fee_head, fee_month, amount, is_fine, raw_json)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                school_id,
                                str(receipt_no),
                                str(admission_no),
                                head,
                                allocation.get("month") or "",
                                money(allocation.get("amount")),
                                1 if "fine" in head.lower() else 0,
                                json.dumps({**allocation, "session": session, "school_id": school_id, "schoolId": school_id}, ensure_ascii=False),
                            ),
                        )

    finance_sessions = state.get("financeSessions", {}) or {}
    if isinstance(finance_sessions, dict):
        for session, session_data in finance_sessions.items():
            if not isinstance(session_data, dict):
                continue
            for index, item in enumerate(session_data.get("feeMaster", []) or []):
                row_id = f"{session}:{item.get('className') or item.get('class') or index}:{item.get('studentType') or ''}"
                upsert_json_row(
                    conn,
                    "fee_master",
                    ["id"],
                    item,
                    {
                        "id": row_id,
                        "session": session,
                        "class_name": item.get("className") or item.get("class") or "",
                        "student_type": item.get("studentType") or "",
                        "admission_fee": money(item.get("admissionFee")),
                        "annual_fee": money(item.get("annualFee")),
                        "form_fee": money(item.get("formFee")),
                        "tuition_fee": money(item.get("tuitionFee") or item.get("monthlyTuitionFee")),
                        "transport_fee": money(item.get("transportFee")),
                        "day_boarding_fee": money(item.get("dayBoardingFee")),
                        "tiffin_fee": money(item.get("tiffinFee") or item.get("tiffinLunchOtherFee")),
                        "robotics_fee": money(item.get("roboticsFee")),
                        "raw_json": json.dumps(item, ensure_ascii=False),
                    },
                )
            for index, item in enumerate(session_data.get("feeGroups", []) or []):
                row_id = f"{session}:{item.get('groupName') or index}"
                upsert_json_row(
                    conn,
                    "fee_groups",
                    ["id"],
                    item,
                    {
                        "id": row_id,
                        "session": session,
                        "group_name": item.get("groupName") or "",
                        "category": item.get("category") or "",
                        "description": item.get("description") or "",
                        "raw_json": json.dumps(item, ensure_ascii=False),
                    },
                )

    for item in state.get("classes", []) or []:
        name = item.get("name")
        if name:
            upsert_json_row(
                conn,
                "classes",
                ["name"],
                item,
                {"name": name, "status": item.get("status") or "Active", "raw_json": json.dumps(item, ensure_ascii=False)},
            )

    for class_name in state.get("customAdmissionClasses", []) or []:
        if class_name:
            upsert_json_row(
                conn,
                "classes",
                ["name"],
                {"name": class_name, "status": "Active"},
                {"name": str(class_name), "status": "Active", "raw_json": json.dumps({"name": class_name}, ensure_ascii=False)},
            )

    for section_name in state.get("customAdmissionSections", []) or []:
        if section_name:
            upsert_json_row(
                conn,
                "sections",
                ["class_name", "name"],
                {"class_name": "", "name": section_name, "status": "Active"},
                {"class_name": "", "name": str(section_name), "status": "Active", "raw_json": json.dumps({"name": section_name}, ensure_ascii=False)},
            )

    for item in state.get("sections", []) or []:
        klass = item.get("klass") or item.get("class") or ""
        name = item.get("name") or ""
        if klass and name:
            upsert_json_row(
                conn,
                "sections",
                ["class_name", "name"],
                item,
                {"class_name": klass, "name": name, "status": item.get("status") or "Active", "raw_json": json.dumps(item, ensure_ascii=False)},
            )

    for item in state.get("sessions", []) or []:
        name = item.get("name")
        if name:
            upsert_json_row(
                conn,
                "sessions",
                ["name"],
                item,
                {"name": name, "status": item.get("status") or "Active", "raw_json": json.dumps(item, ensure_ascii=False)},
            )

    if selected_session:
        upsert_json_row(
            conn,
            "sessions",
            ["name"],
            {"name": selected_session, "status": "Active"},
            {"name": str(selected_session), "status": "Active", "raw_json": json.dumps({"name": selected_session}, ensure_ascii=False)},
        )

    for item in state.get("staffMembers", []) or state.get("staff", []) or []:
        staff_id = item.get("staffId") or item.get("id") or item.get("staff_id")
        name = item.get("name") or item.get("staffName") or ""
        if not staff_id and name:
            staff_id = f"STAFF-{abs(hash(name)) % 100000}"
        if not staff_id:
            continue
        upsert_json_row(
            conn,
            "staff_members",
            ["staff_id"],
            item,
            {
                "staff_id": str(staff_id),
                "name": str(name or staff_id),
                "mobile": str(item.get("mobile") or item.get("phone") or ""),
                "email": item.get("email") or "",
                "role_name": item.get("role") or item.get("roleName") or "",
                "designation": item.get("designation") or "",
                "department": item.get("department") or "",
                "subject": item.get("teachingSubject") or item.get("subject") or "",
                "status": item.get("status") or ("Disabled" if item.get("disabled") else "Active"),
                "raw_json": json.dumps(item, ensure_ascii=False),
            },
        )

    village_distances = state.get("transportVillageDistances", {}) or {}
    village_fees = state.get("transportVillageFees", {}) or {}
    for village_name in state.get("transportVillages", []) or []:
        fees = village_fees.get(village_name, {}) if isinstance(village_fees, dict) else {}
        existing_village = conn.execute(
            "SELECT new_student_fee, promoted_student_fee, special_student_fee FROM transport_villages WHERE village_name = ?",
            (str(village_name),),
        ).fetchone()
        row = {"villageName": village_name, **(fees if isinstance(fees, dict) else {})}
        upsert_json_row(
            conn,
            "transport_villages",
            ["village_name"],
            row,
            {
                "village_name": str(village_name),
                "distance_km": str(village_distances.get(village_name) or "") if isinstance(village_distances, dict) else "",
                "new_student_fee": first_non_zero_money(
                    fees.get("newStudentFee"),
                    fees.get("new_student_fee"),
                    existing_village["new_student_fee"] if existing_village else 0,
                ),
                "promoted_student_fee": first_non_zero_money(
                    fees.get("promotedStudentFee"),
                    fees.get("promoted_student_fee"),
                    existing_village["promoted_student_fee"] if existing_village else 0,
                ),
                "special_student_fee": first_non_zero_money(
                    fees.get("specialStudentFee"),
                    fees.get("special_student_fee"),
                    existing_village["special_student_fee"] if existing_village else 0,
                ),
                "raw_json": json.dumps(row, ensure_ascii=False),
            },
        )

    for index, item in enumerate(state.get("transportRoutes", []) or []):
        route_name = item.get("routeName") or item.get("name") or ""
        if not route_name:
            continue
        upsert_json_row(
            conn,
            "transport_routes",
            ["route_name"],
            item,
            {
                "route_name": str(route_name),
                "description": item.get("description") or item.get("remarks") or "",
                "raw_json": json.dumps(item, ensure_ascii=False),
            },
        )

    for item in state.get("transportVehicles", []) or []:
        vehicle_no = item.get("vehicleNo") or item.get("vehicleNumber") or item.get("number")
        if not vehicle_no:
            continue
        upsert_json_row(
            conn,
            "transport_vehicles",
            ["vehicle_no"],
            item,
            {
                "vehicle_no": str(vehicle_no),
                "vehicle_name": item.get("vehicleName") or item.get("name") or "",
                "driver_name": item.get("driverName") or "",
                "driver_mobile": str(item.get("driverMobile") or item.get("driverNumber") or ""),
                "raw_json": json.dumps(item, ensure_ascii=False),
            },
        )

    for index, item in enumerate(state.get("transportVehicleAssignments", []) or []):
        row_id = str(item.get("id") or f"{item.get('routeName') or ''}:{item.get('vehicleNo') or ''}:{item.get('shift') or item.get('tripShift') or index}")
        upsert_json_row(
            conn,
            "transport_vehicle_assignments",
            ["id"],
            item,
            {
                "id": row_id,
                "route_name": item.get("routeName") or "",
                "vehicle_no": item.get("vehicleNo") or "",
                "vehicle_name": item.get("vehicleName") or "",
                "trip_shift": item.get("shift") or item.get("tripShift") or "",
                "driver_name": item.get("driverName") or "",
                "raw_json": json.dumps(item, ensure_ascii=False),
            },
        )

    for index, item in enumerate(state.get("transportRoutePickupPoints", []) or []):
        row_id = str(item.get("id") or f"{item.get('routeName') or ''}:{item.get('villageName') or ''}:{item.get('shift') or item.get('tripShift') or ''}:{index}")
        upsert_json_row(
            conn,
            "transport_route_pickup_points",
            ["id"],
            item,
            {
                "id": row_id,
                "route_name": item.get("routeName") or "",
                "village_name": item.get("villageName") or item.get("pickupPoint") or "",
                "trip_shift": item.get("shift") or item.get("tripShift") or "",
                "pickup_time": item.get("pickupTime") or item.get("time") or "",
                "sequence_no": money(item.get("sequence") or item.get("sequenceNo")),
                "raw_json": json.dumps(item, ensure_ascii=False),
            },
        )

    for item in state.get("userAccessAccounts", []) or state.get("authUsers", []) or []:
        login_id = item.get("loginId") or item.get("id") or item.get("username")
        if not login_id:
            continue
        upsert_json_row(
            conn,
            "user_accounts",
            ["login_id"],
            item,
            {
                "login_id": str(login_id),
                "full_name": item.get("staffName") or item.get("name") or item.get("fullName") or "",
                "role_name": item.get("role") or item.get("roleName") or "",
                "account_type": "staff",
                "linked_id": item.get("staffId") or "",
                "status": item.get("status") or "Active",
                "raw_json": json.dumps(item, ensure_ascii=False),
            },
        )

    for item in state.get("studentUserAccounts", []) or []:
        login_id = item.get("loginId") or item.get("id")
        if not login_id:
            continue
        upsert_json_row(
            conn,
            "user_accounts",
            ["login_id"],
            item,
            {
                "login_id": str(login_id),
                "full_name": item.get("studentName") or item.get("name") or "",
                "role_name": "Student",
                "account_type": "student",
                "linked_id": item.get("admissionNo") or "",
                "status": item.get("status") or "Active",
                "raw_json": json.dumps(item, ensure_ascii=False),
            },
        )

    permissions = state.get("rolePermissions", {}) or {}
    if isinstance(permissions, dict):
        for role_name, role_permission in permissions.items():
            upsert_json_row(
                conn,
                "role_permissions",
                ["role_name"],
                {"role": role_name, "permissions": role_permission},
                {
                    "role_name": str(role_name),
                    "permissions": json.dumps(role_permission, ensure_ascii=False),
                    "raw_json": json.dumps({"role": role_name, "permissions": role_permission}, ensure_ascii=False),
                },
            )

    for index, item in enumerate(state.get("notices", []) or []):
        row_id = str(item.get("id") or item.get("noticeId") or f"notice-{index}")
        upsert_json_row(
            conn,
            "notices",
            ["id"],
            item,
            {
                "id": row_id,
                "title": item.get("title") or "",
                "audience": item.get("audience") or "",
                "notice_date": item.get("date") or "",
                "status": item.get("status") or "",
                "raw_json": json.dumps(item, ensure_ascii=False),
            },
        )

    for index, item in enumerate(state.get("complaintRecords", []) or []):
        row_id = str(item.get("id") or f"complaint-{index}")
        upsert_json_row(
            conn,
            "complaints",
            ["id"],
            item,
            {
                "id": row_id,
                "complaint_date": item.get("date") or "",
                "for_type": item.get("forType") or item.get("type") or "",
                "person_name": item.get("personName") or "",
                "category": item.get("category") or "",
                "priority": item.get("priority") or "",
                "status": item.get("status") or "",
                "source": item.get("source") or "",
                "raw_json": json.dumps(item, ensure_ascii=False),
            },
        )

    for index, item in enumerate(state.get("classTimetableEntries", []) or []):
        row_id = str(item.get("id") or f"timetable-{index}")
        upsert_json_row(
            conn,
            "timetable_entries",
            ["id"],
            item,
            {
                "id": row_id,
                "class_name": item.get("className") or item.get("class") or "",
                "section": item.get("section") or "",
                "day_name": item.get("day") or item.get("dayName") or "",
                "subject": item.get("subject") or "",
                "teacher_name": item.get("teacher") or item.get("teacherName") or "",
                "time_from": item.get("timeFrom") or item.get("from") or "",
                "time_to": item.get("timeTo") or item.get("to") or "",
                "room_no": item.get("roomNo") or "",
                "raw_json": json.dumps(item, ensure_ascii=False),
            },
        )

    for index, item in enumerate(state.get("syllabusEntries", []) or []):
        row_id = str(item.get("id") or f"syllabus-{index}")
        upsert_json_row(
            conn,
            "syllabus_entries",
            ["id"],
            item,
            {
                "id": row_id,
                "class_name": item.get("className") or item.get("class") or "",
                "section": item.get("section") or "",
                "subject": item.get("subject") or "",
                "teacher_name": item.get("teacher") or item.get("teacherName") or "",
                "topic": item.get("topic") or item.get("title") or "",
                "status": item.get("status") or "",
                "raw_json": json.dumps(item, ensure_ascii=False),
            },
        )

    for index, item in enumerate(state.get("holidayReports", []) or []):
        row_id = str(item.get("id") or f"holiday-{index}")
        upsert_json_row(
            conn,
            "holiday_reports",
            ["id"],
            item,
            {
                "id": row_id,
                "holiday_date": item.get("date") or "",
                "name": item.get("name") or "",
                "type": item.get("type") or "",
                "details": item.get("details") or "",
                "raw_json": json.dumps(item, ensure_ascii=False),
            },
        )


def read_state():
    record = read_state_record()
    return record["state"] if record else None


def serialized_state_io(function):
    def wrapped(*args, **kwargs):
        with STATE_IO_LOCK:
            return function(*args, **kwargs)
    return wrapped


@serialized_state_io
def read_school_chats_feed(since=""):
    """Return School Chat threads only when the saved state has changed."""
    since = str(since or "").strip()
    with connect() as conn:
        row = conn.execute("SELECT updated_at FROM app_state WHERE key = ?", (STATE_KEY,)).fetchone()
        if not row:
            return {"ok": True, "changed": False, "updated_at": "", "schoolChats": []}
        updated_at = str(row["updated_at"] or "")
        if since and since == updated_at:
            return {"ok": True, "changed": False, "updated_at": updated_at}
        value_row = conn.execute("SELECT value FROM app_state WHERE key = ?", (STATE_KEY,)).fetchone()
    state = {}
    if value_row and value_row["value"]:
        try:
            parsed = json.loads(value_row["value"])
            if isinstance(parsed, dict):
                state = parsed
        except Exception:
            state = {}
    chats = state.get("schoolChats") if isinstance(state.get("schoolChats"), list) else []
    return {"ok": True, "changed": True, "updated_at": updated_at, "schoolChats": chats}


def read_state_record():
    with connect() as conn:
        row = conn.execute("SELECT value, updated_at FROM app_state WHERE key = ?", (STATE_KEY,)).fetchone()
    if not row:
        return None
    state = ensure_state_school(json.loads(row["value"]))
    with connect() as conn:
        state = hydrate_state_from_normalized_tables(conn, state)
    return {
        "state": state,
        "updated_at": row["updated_at"],
    }


def hydrate_state_from_normalized_tables(conn, state):
    if not isinstance(state, dict):
        state = {}
    deleted_staff = deleted_staff_map(state.get("deletedStaff"))
    if not state.get("staffMembers"):
        state["staffMembers"] = table_json_rows(
            conn,
            "staff_members",
            "name COLLATE NOCASE",
            lambda row, item: {
                **item,
                "staffId": item.get("staffId") or row["staff_id"],
                "name": item.get("name") or row["name"],
                "phone": item.get("phone") or row["mobile"] or "",
                "mobile": item.get("mobile") or row["mobile"] or "",
                "email": item.get("email") or row["email"] or "",
                "role": item.get("role") or row["role_name"] or "",
                "designation": item.get("designation") or row["designation"] or "",
                "department": item.get("department") or row["department"] or "",
                "teachingSubject": item.get("teachingSubject") or row["subject"] or "",
                "status": item.get("status") or row["status"] or "Active",
            },
        )
    state["staffMembers"] = filter_deleted_staff(state.get("staffMembers"), deleted_staff)
    if AUTO_STAFF_BACKUP_RESTORE_ENABLED:
        state = hydrate_staff_from_recent_state_backups(conn, state)
        state = hydrate_staff_from_disk_backups(conn, state)
    if not state.get("staffMembers") and EMERGENCY_STAFF_RESTORE_ENABLED and EMERGENCY_STAFF_RESTORE_SEED:
        state["staffMembers"] = [dict(item) for item in EMERGENCY_STAFF_RESTORE_SEED]
        state.setdefault("departments", [{"name": "Teaching", "status": "Active"}, {"name": "accounts office", "status": "Active"}])
        state.setdefault("roles", [{"name": "teacher", "status": "Active"}, {"name": "front office", "status": "Active"}])
        state.setdefault("designations", [{"name": "Teacher", "status": "Active"}, {"name": "Receptionist", "status": "Active"}])
        persist_restored_staff_members(conn, state["staffMembers"])
    if not state.get("studentUserAccounts"):
        state["studentUserAccounts"] = hydrate_student_user_accounts_from_user_table(conn)
    if not state.get("userAccessAccounts"):
        state["userAccessAccounts"] = hydrate_staff_user_accounts_from_user_table(conn)
    if not state.get("rolePermissions"):
        state["rolePermissions"] = hydrate_role_permissions_from_table(conn)
    state = hydrate_collected_payments_from_fee_tables(conn, state)
    return ensure_state_school(state)


def hydrate_collected_payments_from_fee_tables(conn, state):
    try:
        receipt_rows = conn.execute(
            """
            SELECT * FROM fee_receipts
            WHERE school_id = ?
            ORDER BY payment_date DESC, receipt_no DESC
            """,
            (school_id_from_state(state),),
        ).fetchall()
    except db_error_types():
        return state
    if not receipt_rows:
        return state
    deleted_receipts = deleted_payment_receipt_map(state.get("deletedPaymentReceipts") or {})
    allocation_rows = conn.execute(
        """
        SELECT receipt_no, admission_no, fee_head, fee_month, amount, is_fine, raw_json
        FROM fee_payment_allocations
        WHERE school_id = ?
        ORDER BY id
        """,
        (school_id_from_state(state),),
    ).fetchall()
    allocations_by_receipt = {}
    for allocation_row in allocation_rows:
        receipt_key = (
            str(allocation_row["receipt_no"] or "").strip(),
            str(allocation_row["admission_no"] or "").strip(),
        )
        allocations_by_receipt.setdefault(receipt_key, []).append(allocation_row)
    hydrated = {}
    for row in receipt_rows:
        receipt_no = str(row["receipt_no"] or "").strip()
        admission_no = str(row["admission_no"] or "").strip()
        if not receipt_no or not admission_no:
            continue
        try:
            raw_payment = json.loads(row["raw_json"] or "{}")
        except (TypeError, json.JSONDecodeError):
            raw_payment = {}
        if not isinstance(raw_payment, dict):
            raw_payment = {}
        session = str(raw_payment.get("session") or state.get("activeSession") or "2026-27")
        if is_deleted_payment_receipt(deleted_receipts, session, admission_no, receipt_no):
            continue
        allocation_rows = allocations_by_receipt.get((receipt_no, admission_no), [])
        allocations = []
        for allocation_row in allocation_rows:
            try:
                raw_allocation = json.loads(allocation_row["raw_json"] or "{}")
            except (TypeError, json.JSONDecodeError):
                raw_allocation = {}
            if not isinstance(raw_allocation, dict):
                raw_allocation = {}
            allocations.append(
                {
                    **raw_allocation,
                    "head": raw_allocation.get("head") or allocation_row["fee_head"] or "",
                    "month": raw_allocation.get("month") or allocation_row["fee_month"] or "",
                    "amount": money(raw_allocation.get("amount") or allocation_row["amount"]),
                }
            )
        if not allocations and raw_payment.get("allocations"):
            allocations = raw_payment.get("allocations") or []
        allocations = dedupe_payment_allocations(allocations)
        payment = {
            **raw_payment,
            "id": raw_payment.get("id") or f"receipt-{receipt_no}",
            "date": raw_payment.get("date") or row["payment_date"] or "",
            "receipt": receipt_no,
            "amount": money(raw_payment.get("amount") or row["net_paid"]),
            "bankAmount": money(raw_payment.get("bankAmount") or row["bank_amount"]),
            "cashAmount": money(raw_payment.get("cashAmount") or row["cash_amount"]),
            "discountAmount": money(raw_payment.get("discountAmount") or row["discount"]),
            "allocations": allocations,
        }
        hydrated.setdefault(session, {}).setdefault(admission_no, []).append(normalize_payment_record(payment))
    if hydrated:
        state["collectedPayments"] = merge_collected_payments(
            state.get("collectedPayments") or {},
            hydrated,
            deleted_receipts,
        )
    return state


def hydrate_student_user_accounts_from_user_table(conn):
    try:
        rows = conn.execute(
            """
            SELECT * FROM user_accounts
            WHERE account_type = 'student'
            ORDER BY full_name COLLATE NOCASE, login_id COLLATE NOCASE
            """
        ).fetchall()
    except db_error_types():
        return []
    accounts = []
    for row in rows:
        try:
            item = json.loads(row["raw_json"] or "{}")
        except (TypeError, json.JSONDecodeError):
            item = {}
        if not isinstance(item, dict):
            item = {}
        accounts.append({
            **item,
            "loginId": item.get("loginId") or row["login_id"],
            "studentName": item.get("studentName") or item.get("name") or row["full_name"] or "",
            "admissionNo": item.get("admissionNo") or row["linked_id"] or "",
            "status": item.get("status") or row["status"] or "Active",
        })
    return accounts


def hydrate_staff_user_accounts_from_user_table(conn):
    try:
        rows = conn.execute(
            """
            SELECT * FROM user_accounts
            WHERE account_type = 'staff'
            ORDER BY full_name COLLATE NOCASE, login_id COLLATE NOCASE
            """
        ).fetchall()
    except db_error_types():
        return []
    accounts = []
    for row in rows:
        try:
            item = json.loads(row["raw_json"] or "{}")
        except (TypeError, json.JSONDecodeError):
            item = {}
        if not isinstance(item, dict):
            item = {}
        accounts.append({
            **item,
            "loginId": item.get("loginId") or item.get("id") or item.get("username") or row["login_id"],
            "staffId": item.get("staffId") or row["linked_id"] or "",
            "staffName": item.get("staffName") or item.get("name") or row["full_name"] or "",
            "role": item.get("role") or item.get("roleName") or row["role_name"] or "",
            "status": item.get("status") or row["status"] or "Active",
        })
    return accounts


def hydrate_role_permissions_from_table(conn):
    try:
        rows = conn.execute(
            """
            SELECT role_name, permissions
            FROM role_permissions
            ORDER BY role_name COLLATE NOCASE
            """
        ).fetchall()
    except db_error_types():
        return {}
    hydrated = {}
    for row in rows:
        role_name = str(row["role_name"] or "").strip()
        if not role_name:
            continue
        try:
            permissions = json.loads(row["permissions"] or "{}")
        except (TypeError, json.JSONDecodeError):
            permissions = {}
        hydrated[role_name] = permissions if isinstance(permissions, dict) else {}
    return hydrated


def persist_restored_staff_members(conn, staff_list):
    for item in staff_list:
        staff_id = str(item.get("staffId") or "").strip()
        if not staff_id:
            continue
        school_id = normalize_school_id(item.get("school_id") or item.get("schoolId") or DEFAULT_SCHOOL_ID)
        upsert_json_row(
            conn,
            "staff_members",
            ["staff_id"],
            item,
            {
                "school_id": school_id,
                "staff_id": staff_id,
                "name": item.get("name") or "",
                "role_name": item.get("role") or "",
                "designation": item.get("designation") or "",
                "department": item.get("department") or "",
                "subject": item.get("teachingSubject") or "",
                "mobile": item.get("phone") or item.get("mobile") or "",
                "email": item.get("email") or "",
                "status": item.get("status") or "Active",
                "raw_json": json.dumps(item, ensure_ascii=False),
            },
        )


def apply_staff_restore_candidate(conn, state, candidate):
    if not candidate:
        return state
    staff = filter_deleted_staff(candidate.get("staffMembers"), deleted_staff_map(state.get("deletedStaff")))
    current_staff = state.get("staffMembers") if isinstance(state.get("staffMembers"), list) else []
    if not isinstance(staff, list) or len(staff) <= len(current_staff):
        return state
    state["staffMembers"] = staff
    for key in ("departments", "roles", "designations", "userAccessAccounts"):
        if isinstance(candidate.get(key), list):
            state[key] = candidate[key]
    persist_restored_staff_members(conn, staff)
    persist_restored_staff_state(conn, state, candidate.get("source") or "backup")
    return state


def persist_restored_staff_state(conn, state, source):
    state = ensure_state_school(state)
    raw = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
    conn.execute(
        """
        INSERT INTO app_state (key, value, updated_at)
        VALUES (?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(key) DO UPDATE SET
            value = excluded.value,
            updated_at = CURRENT_TIMESTAMP
        """,
        (STATE_KEY, raw),
    )
    conn.execute(
        """
        INSERT INTO audit_events (actor, action, entity_type, entity_id, details)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            "system",
            "Restore",
            "staff_members",
            "disk_backup",
            f"Restored {len(state.get('staffMembers') or [])} staff from {source}",
        ),
    )


def staff_restore_candidate_from_state(backup_state, source=""):
    if not isinstance(backup_state, dict):
        return None
    if isinstance(backup_state.get("state"), dict):
        backup_state = backup_state["state"]
    staff = backup_state.get("staffMembers")
    if not isinstance(staff, list) or not staff:
        return None
    candidate = {"staffMembers": staff, "source": source, "count": len(staff)}
    for key in ("departments", "roles", "designations", "userAccessAccounts"):
        if isinstance(backup_state.get(key), list):
            candidate[key] = backup_state[key]
    return candidate


def hydrate_staff_from_recent_state_backups(conn, state):
    rows = conn.execute(
        "SELECT value FROM state_backups ORDER BY id DESC LIMIT 50"
    ).fetchall()
    best_candidate = None
    for row in rows:
        try:
            backup_state = json.loads(row["value"] or "{}")
        except (TypeError, json.JSONDecodeError):
            continue
        candidate = staff_restore_candidate_from_state(backup_state, "state_backups")
        if candidate and (not best_candidate or candidate["count"] > best_candidate["count"]):
            best_candidate = candidate
    return apply_staff_restore_candidate(conn, state, best_candidate)


def hydrate_staff_from_disk_backups(conn, state):
    best_candidate = None
    for path in iter_staff_backup_paths():
        candidate = staff_restore_candidate_from_backup_file(path)
        if candidate and (not best_candidate or candidate["count"] > best_candidate["count"]):
            best_candidate = candidate
    return apply_staff_restore_candidate(conn, state, best_candidate)


def iter_staff_backup_paths():
    paths = []
    for root in (BACKUP_DIR, DATA_DIR):
        if not root.exists():
            continue
        for pattern in ("*.json", "*.db", "*.sqlite", "*.sqlite3"):
            paths.extend(root.rglob(pattern))
    unique_paths = []
    seen = set()
    current_db = DB_PATH.resolve()
    for path in paths:
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if resolved == current_db or resolved in seen:
            continue
        seen.add(resolved)
        unique_paths.append(resolved)
    unique_paths.sort(key=lambda item: item.stat().st_mtime if item.exists() else 0, reverse=True)
    return unique_paths[:120]


def staff_restore_candidate_from_backup_file(path):
    suffix = path.suffix.lower()
    if suffix == ".json":
        try:
            return staff_restore_candidate_from_state(json.loads(path.read_text()), str(path))
        except (OSError, TypeError, json.JSONDecodeError, UnicodeDecodeError):
            return None
    if suffix not in {".db", ".sqlite", ".sqlite3"}:
        return None
    return staff_restore_candidate_from_backup_db(path)


def staff_restore_candidate_from_backup_db(path):
    candidates = []
    try:
        backup_conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        backup_conn.row_factory = sqlite3.Row
    except db_error_types():
        return None
    with backup_conn:
        try:
            rows = backup_conn.execute("SELECT value FROM app_state WHERE key = ?", (STATE_KEY,)).fetchall()
        except db_error_types():
            rows = []
        for row in rows:
            try:
                candidates.append(staff_restore_candidate_from_state(json.loads(row["value"] or "{}"), str(path)))
            except (TypeError, json.JSONDecodeError):
                continue
        try:
            rows = backup_conn.execute("SELECT value FROM state_backups ORDER BY id DESC LIMIT 100").fetchall()
        except db_error_types():
            rows = []
        for row in rows:
            try:
                candidates.append(staff_restore_candidate_from_state(json.loads(row["value"] or "{}"), str(path)))
            except (TypeError, json.JSONDecodeError):
                continue
        try:
            staff = table_json_rows(
                backup_conn,
                "staff_members",
                "name COLLATE NOCASE",
                lambda row, item: {
                    **item,
                    "staffId": item.get("staffId") or row["staff_id"],
                    "name": item.get("name") or row["name"],
                    "phone": item.get("phone") or row["mobile"] or "",
                    "mobile": item.get("mobile") or row["mobile"] or "",
                    "email": item.get("email") or row["email"] or "",
                    "role": item.get("role") or row["role_name"] or "",
                    "designation": item.get("designation") or row["designation"] or "",
                    "department": item.get("department") or row["department"] or "",
                    "teachingSubject": item.get("teachingSubject") or row["subject"] or "",
                    "status": item.get("status") or row["status"] or "Active",
                },
            )
        except db_error_types():
            staff = []
        if staff:
            candidates.append({"staffMembers": staff, "source": str(path), "count": len(staff)})
    candidates = [candidate for candidate in candidates if candidate]
    if not candidates:
        return None
    return max(candidates, key=lambda candidate: candidate["count"])


def persist_emergency_staff_seed(conn, staff_list):
    persist_restored_staff_members(conn, staff_list)


def table_json_rows(conn, table_name, order_by, map_item):
    rows = conn.execute(f"SELECT * FROM {table_name} ORDER BY {order_by}").fetchall()
    items = []
    for row in rows:
        try:
            item = json.loads(row["raw_json"] or "{}")
        except (TypeError, json.JSONDecodeError):
            item = {}
        if not isinstance(item, dict):
            item = {}
        items.append(map_item(row, item))
    return items


def verify_login(username, password):
    state = read_state() or fresh_state()
    state = ensure_state_school(state)
    school_id = normalize_school_id(state.get("school_id") or DEFAULT_SCHOOL_ID)
    wanted = str(username or "").strip()
    wanted_lower = wanted.lower()
    supplied = str(password or "")
    for user in state.get("authUsers", []) or []:
        if str(user.get("id") or "").strip().lower() != wanted_lower:
            continue
        if wanted_lower == "admin" and hmac.compare_digest(str(user.get("password") or ""), "admin123"):
            return None
        if user.get("status") != "Active":
            return None
        if hmac.compare_digest(str(user.get("password") or ""), supplied):
            return {
                "username": user.get("id"),
                "full_name": user.get("name") or user.get("id"),
                "role_name": user.get("role") or "Administrator",
                "school_id": school_id,
                "school_name": DEFAULT_SCHOOL_NAME,
            }
    for user in state.get("userAccessAccounts", []) or []:
        login_id = str(user.get("loginId") or user.get("id") or user.get("username") or "").strip()
        if login_id.lower() != wanted_lower:
            continue
        if user.get("status") != "Active":
            return None
        if hmac.compare_digest(str(user.get("password") or ""), supplied):
            return {
                "username": login_id,
                "full_name": user.get("staffName") or user.get("name") or login_id,
                "role_name": user.get("role") or "Staff",
                "school_id": normalize_school_id(user.get("school_id") or user.get("schoolId") or school_id),
                "school_name": user.get("schoolName") or DEFAULT_SCHOOL_NAME,
            }
    for user in state.get("studentUserAccounts", []) or []:
        login_id = str(user.get("loginId") or user.get("id") or "").strip()
        if login_id.lower() != wanted_lower:
            continue
        if user.get("status") != "Active":
            return None
        if hmac.compare_digest(str(user.get("password") or ""), supplied):
            return {
                "username": login_id,
                "full_name": user.get("studentName") or user.get("name") or login_id,
                "role_name": "Student",
                "school_id": normalize_school_id(user.get("school_id") or user.get("schoolId") or school_id),
                "school_name": user.get("schoolName") or DEFAULT_SCHOOL_NAME,
            }
    for student in state.get("students", []) or []:
        if not isinstance(student, dict):
            continue
        status = str(student.get("status") or "").strip().lower()
        if status in {"disabled", "inactive"}:
            continue
        if wanted_lower not in student_login_candidates(student):
            continue
        if any(hmac.compare_digest(candidate, supplied) for candidate in student_password_candidates(student)):
            admission_no = str(student.get("admissionNo") or student.get("id") or wanted).strip()
            return {
                "username": wanted or admission_no,
                "full_name": student.get("name") or student.get("studentName") or admission_no,
                "role_name": "Student",
                "school_id": normalize_school_id(student.get("school_id") or student.get("schoolId") or school_id),
                "school_name": student.get("schoolName") or DEFAULT_SCHOOL_NAME,
            }
    for staff in [*(state.get("staffMembers") or []), *(state.get("staff") or [])]:
        if not isinstance(staff, dict):
            continue
        status = str(staff.get("status") or "").strip().lower()
        if status in {"disabled", "inactive"}:
            continue
        if wanted_lower not in staff_login_candidates(staff):
            continue
        if any(hmac.compare_digest(candidate, supplied) for candidate in staff_password_candidates(staff)):
            staff_id = str(staff.get("staffId") or staff.get("id") or wanted).strip()
            return {
                "username": staff_id or wanted,
                "full_name": staff.get("name") or staff.get("staffName") or staff_id or wanted,
                "role_name": staff.get("role") or "Staff",
                "school_id": normalize_school_id(staff.get("school_id") or staff.get("schoolId") or school_id),
                "school_name": staff.get("schoolName") or DEFAULT_SCHOOL_NAME,
            }
    return None


@serialized_state_io
def write_state(value):
    value = ensure_state_school(value)
    if isinstance(value, dict):
        value["collectedPayments"] = collapse_collected_payment_keys(
            value.get("collectedPayments") or {},
            value.get("students") or [],
        )
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    with connect() as conn:
        previous_row = conn.execute("SELECT value FROM app_state WHERE key = ?", (STATE_KEY,)).fetchone()
        previous_state = json.loads(previous_row["value"]) if previous_row else {}
        conn.execute(
            "INSERT INTO state_backups (reason, value) VALUES (?, ?)",
            (f"auto-save {datetime.now().isoformat(timespec='seconds')}", raw),
        )
        conn.execute(
            """
            DELETE FROM state_backups
            WHERE id NOT IN (
                SELECT id FROM state_backups
                ORDER BY id DESC
                LIMIT 50
            )
            """
        )
        conn.execute(
            """
            INSERT INTO app_state (key, value, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = CURRENT_TIMESTAMP
            """,
            (STATE_KEY, raw),
        )
        sync_state_tables(conn, value)
        capture_state_changes(conn, previous_state, value, IntegrationConfig.from_env())
        state_row = conn.execute("SELECT updated_at FROM app_state WHERE key = ?", (STATE_KEY,)).fetchone()
        conn.execute(
            """
            INSERT INTO audit_events (actor, action, entity_type, entity_id, details)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                value.get("role") or "system",
                "Save",
                "app_state",
                STATE_KEY,
                f"{len(raw)} bytes synced",
            ),
        )
    try:
        write_disk_backup_bundle(value, "auto-save")
    except Exception as exc:
        try:
            record_audit("Backup Warning", "state_backup", "disk", "system", str(exc))
        except Exception:
            pass
    return state_row["updated_at"] if state_row else None


def upsert_single_fee_payment_projection(conn, state, session, admission_no, payment):
    """Upsert one fee_receipt (+ replace its allocations). Does not wipe other tables."""
    state = ensure_state_school(state or {})
    school_id = school_id_from_state(state)
    payment = payment if isinstance(payment, dict) else {}
    receipt_no = str(payment.get("receipt") or "").strip()
    if not receipt_no:
        return
    student = find_student_by_admission(state, admission_no) or {}
    allocations = dedupe_payment_allocations(payment.get("allocations") or [])
    fine_total = sum(
        money(item.get("amount"))
        for item in allocations
        if "fine" in str(item.get("head") or "").lower()
    )
    net_paid = money(payment.get("amount")) or money(payment.get("bankAmount")) + money(payment.get("cashAmount"))
    fee_heads = ", ".join(
        sorted({str(item.get("head") or "") for item in allocations if str(item.get("head") or "").strip()})
    )
    fee_months = ", ".join(
        sorted({str(item.get("month") or "") for item in allocations if str(item.get("month") or "").strip()})
    )
    if table_has_column(conn, "fee_payment_allocations", "school_id"):
        conn.execute(
            "DELETE FROM fee_payment_allocations WHERE school_id = ? AND receipt_no = ?",
            (school_id, receipt_no),
        )
    else:
        conn.execute("DELETE FROM fee_payment_allocations WHERE receipt_no = ?", (receipt_no,))
    upsert_json_row(
        conn,
        "fee_receipts",
        ["receipt_no"],
        payment,
        {
            "receipt_no": receipt_no,
            "admission_no": str(admission_no),
            "student_name": student.get("name") or "",
            "class_name": student.get("klass") or student.get("class") or "",
            "section": student.get("section") or "",
            "fee_head": fee_heads,
            "fee_month": fee_months,
            "payment_date": payment.get("date") or "",
            "entry_date": payment.get("date") or "",
            "cash_amount": money(payment.get("cashAmount")),
            "bank_amount": money(payment.get("bankAmount")),
            "discount": money(payment.get("discountAmount")),
            "fine": fine_total,
            "net_paid": net_paid,
            "status": "Paid",
            "raw_json": json.dumps({**payment, "allocations": allocations, "session": session}, ensure_ascii=False),
        },
    )
    for allocation in allocations:
        head = str(allocation.get("head") or "")
        conn.execute(
            """
            INSERT INTO fee_payment_allocations
                (school_id, receipt_no, admission_no, fee_head, fee_month, amount, is_fine, raw_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                school_id,
                receipt_no,
                str(admission_no),
                head,
                allocation.get("month") or "",
                money(allocation.get("amount")),
                1 if "fine" in head.lower() else 0,
                json.dumps({**allocation, "session": session, "school_id": school_id, "schoolId": school_id}, ensure_ascii=False),
            ),
        )


@serialized_state_io
def append_office_fee_payment(admission_no, payment, session=None, replace_receipt="", replace_payment_id=""):
    """
    Append/replace one collected payment in app_state without sync_state_tables wipe.
    Idempotent on payment.id when the same receipt is retried.
    """
    if not FEE_APPEND_API_ENABLED:
        raise RuntimeError("fee_append_api_disabled")
    payment = dict(payment or {})
    payment_id = str(payment.get("id") or "").strip() or f"PAY-{int(datetime.now().timestamp() * 1000)}"
    payment["id"] = payment_id
    with connect() as conn:
        row = conn.execute("SELECT value, updated_at FROM app_state WHERE key = ?", (STATE_KEY,)).fetchone()
        previous_state = ensure_state_school(json.loads(row["value"])) if row else ensure_state_school(fresh_state())
        state = json.loads(json.dumps(previous_state))
        session_name = str(
            session
            or state.get("activeSession")
            or state.get("selectedSession")
            or (state.get("settings") or {}).get("academicYear")
            or "2026-27"
        ).strip()
        student = find_student_by_admission(state, admission_no)
        if not student:
            raise ValueError("Student not found in ERP data")
        canonical_admission = str(student.get("admissionNo") or student.get("id") or admission_no).strip()
        deleted_receipts = deleted_payment_receipt_map(state.get("deletedPaymentReceipts") or {})
        state["collectedPayments"] = collapse_collected_payment_keys(
            state.get("collectedPayments") if isinstance(state.get("collectedPayments"), dict) else {},
            state.get("students") or [],
        )
        state["collectedPayments"].setdefault(session_name, {})
        if not isinstance(state["collectedPayments"][session_name].get(canonical_admission), list):
            state["collectedPayments"][session_name][canonical_admission] = []
        existing_key = canonical_admission
        payments = live_payment_list(
            state["collectedPayments"][session_name].get(existing_key, []),
            deleted_receipts,
            session_name,
            existing_key,
        )
        replace_receipt = str(replace_receipt or "").strip()
        replace_payment_id = str(replace_payment_id or "").strip()
        if replace_receipt or replace_payment_id:
            payments = [
                row_payment
                for row_payment in payments
                if str((row_payment or {}).get("id") or "").strip() != replace_payment_id
                and str((row_payment or {}).get("receipt") or "").strip().lower() != replace_receipt.lower()
            ]
        receipt = str(payment.get("receipt") or "").strip()
        if receipt and is_deleted_payment_receipt(deleted_receipts, session_name, existing_key, receipt):
            raise ValueError("receipt_deleted")
        owner = payment_receipt_owner(state, session_name, receipt) if receipt else ""
        if not receipt or (owner and normalize_admission_no(owner) != normalize_admission_no(existing_key)):
            receipt = next_receipt_no_for_state(state, session_name, deleted_receipts)
            payment["receipt"] = receipt
        else:
            payment["receipt"] = receipt
        existing_by_id = next(
            (row_payment for row_payment in payments if str((row_payment or {}).get("id") or "").strip() == payment_id),
            None,
        )
        if existing_by_id and str(existing_by_id.get("receipt") or "").strip() == str(payment.get("receipt") or "").strip():
            updated_at = row["updated_at"] if row else None
            return {
                "ok": True,
                "idempotent": True,
                "updated_at": updated_at,
                "payment": existing_by_id,
                "session": session_name,
                "admission_no": existing_key,
                "state": state,
            }
        payments = [
            row_payment
            for row_payment in payments
            if str((row_payment or {}).get("id") or "").strip() != payment_id
            and str((row_payment or {}).get("receipt") or "").strip().lower() != str(payment.get("receipt") or "").strip().lower()
        ]
        payments.insert(0, payment)
        state["collectedPayments"][session_name][existing_key] = payments
        try:
            serial = int(state.get("receiptSerial") or 0)
        except (TypeError, ValueError):
            serial = 0
        receipt_year = str(session_name or datetime.now().year).split("-")[0] or str(datetime.now().year)
        receipt_serial_value = receipt_serial(payment.get("receipt") or "", receipt_year)
        if receipt_serial_value > serial:
            state["receiptSerial"] = receipt_serial_value
        state = ensure_state_school(state)
        raw = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
        conn.execute(
            """
            INSERT INTO app_state (key, value, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = CURRENT_TIMESTAMP
            """,
            (STATE_KEY, raw),
        )
        upsert_single_fee_payment_projection(conn, state, session_name, existing_key, payment)
        capture_state_changes(conn, previous_state, state, IntegrationConfig.from_env())
        conn.execute(
            """
            INSERT INTO audit_events (actor, action, entity_type, entity_id, details)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                payment.get("by") or "office",
                "FeeAppend",
                "fee_receipt",
                str(payment.get("receipt") or payment_id),
                f"append {payment_id} session={session_name} admission={existing_key}",
            ),
        )
        state_row = conn.execute("SELECT updated_at FROM app_state WHERE key = ?", (STATE_KEY,)).fetchone()
    return {
        "ok": True,
        "idempotent": False,
        "updated_at": state_row["updated_at"] if state_row else None,
        "payment": payment,
        "session": session_name,
        "admission_no": existing_key,
        "state": state,
    }


ACADEMIC_COMPLAINT_TOPICS = {
    "Teaching",
    "Homework",
    "Classwork",
    "Syllabus",
    "Exam",
    "Study Material",
}


def find_student_for_login(state, username):
    wanted = str(username or "").strip().lower()
    if not wanted:
        return {}
    direct = find_student_by_admission(state, wanted)
    if direct:
        return direct
    for student in state.get("students") or []:
        if isinstance(student, dict) and wanted in student_login_candidates(student):
            return student
    return {}


def student_class_label(student):
    klass = str(student.get("klass") or student.get("className") or student.get("class") or "").strip()
    section = str(student.get("sectionName") or student.get("section") or "").strip()
    return " ".join(part for part in (klass, section) if part) or "-"


@serialized_state_io
def append_student_academic_complaint(username, topic, note, teacher_id=""):
    """Append one student complaint. Does not rewrite students or receipts."""
    topic = str(topic or "").strip()
    note = str(note or "").strip()
    if topic not in ACADEMIC_COMPLAINT_TOPICS:
        raise ValueError("Choose an education topic")
    if not note:
        raise ValueError("Write the concern first")
    if len(note) > 2000:
        raise ValueError("Concern is too long")
    teacher_id = str(teacher_id or "").strip()[:80]
    with connect() as conn:
        row = conn.execute("SELECT value, updated_at FROM app_state WHERE key = ?", (STATE_KEY,)).fetchone()
        state = ensure_state_school(json.loads(row["value"])) if row else ensure_state_school(fresh_state())
        student = find_student_for_login(state, username)
        status = str((student or {}).get("status") or "").strip().lower()
        if not student or status in {"disabled", "inactive"}:
            raise ValueError("Student not found")
        admission = str(student.get("admissionNo") or student.get("id") or "").strip()
        name = str(student.get("name") or student.get("studentName") or "Student").strip()
        class_name = student_class_label(student)
        try:
            from zoneinfo import ZoneInfo
            now = datetime.now(ZoneInfo("Asia/Kolkata"))
        except Exception:
            now = datetime.now()
        complaint_id = f"complaintRecords-{int(now.timestamp() * 1000)}"
        complaint = {
            "id": complaint_id,
            "createdAt": now.isoformat(timespec="seconds"),
            "teacherId": teacher_id,
            "studentId": admission,
            "studentName": name,
            "className": class_name,
            "classSection": class_name,
            "type": topic,
            "note": note,
            "date": now.strftime("%Y-%m-%d"),
            "forType": "Student",
            "personName": name,
            "mobile": "",
            "category": topic,
            "priority": "Normal",
            "details": note,
            "receivedBy": "Student App",
            "source": "Student App",
            "scope": "education",
            "status": "Open",
        }
        records = state.get("complaintRecords")
        if not isinstance(records, list):
            records = []
        records = [item for item in records if str((item or {}).get("id") or "") != complaint_id]
        records.insert(0, complaint)
        state["complaintRecords"] = records
        state = ensure_state_school(state)
        raw = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
        conn.execute(
            """
            INSERT INTO app_state (key, value, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = CURRENT_TIMESTAMP
            """,
            (STATE_KEY, raw),
        )
        upsert_json_row(
            conn,
            "complaints",
            ["id"],
            complaint,
            {
                "id": complaint_id,
                "complaint_date": complaint["date"],
                "for_type": complaint["forType"],
                "person_name": complaint["personName"],
                "category": complaint["category"],
                "priority": complaint["priority"],
                "status": complaint["status"],
                "source": complaint["source"],
                "raw_json": json.dumps(complaint, ensure_ascii=False),
            },
        )
        conn.execute(
            """
            INSERT INTO audit_events (actor, action, entity_type, entity_id, details)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                admission or "student",
                "AcademicComplaint",
                "complaint",
                complaint_id,
                f"append {topic}",
            ),
        )
        state_row = conn.execute("SELECT updated_at FROM app_state WHERE key = ?", (STATE_KEY,)).fetchone()
    return {
        "ok": True,
        "updated_at": state_row["updated_at"] if state_row else None,
        "complaint": complaint,
    }


def deleted_homework_id_map(*states):
    merged = {}
    for state in states:
        raw = state.get("deletedHomeworkIds") if isinstance(state, dict) else None
        if not isinstance(raw, dict):
            continue
        for key, value in raw.items():
            text = str(key or "").strip()
            if text:
                merged[text] = str(value or "")
    return merged


def merge_homework_entries(server_state, incoming_state):
    """Keep a homework post that a stale full-state save does not yet have.

    Incoming order stays, so an office edit or delete is not rearranged.
    A post only the server has is placed first. A deleted id stays deleted.
    """
    deleted = deleted_homework_id_map(server_state, incoming_state)
    incoming_items = (incoming_state or {}).get("homework") if isinstance(incoming_state, dict) else []
    server_items = (server_state or {}).get("homework") if isinstance(server_state, dict) else []
    if not isinstance(incoming_items, list):
        incoming_items = []
    if not isinstance(server_items, list):
        server_items = []

    def item_id(item):
        return str((item or {}).get("id") or "").strip() if isinstance(item, dict) else ""

    server_by_id = {}
    for item in server_items:
        ident = item_id(item)
        if ident and ident not in server_by_id:
            server_by_id[ident] = item
    seen = set()
    kept = []
    for item in incoming_items:
        if not isinstance(item, dict):
            continue
        ident = item_id(item)
        if ident and ident in deleted:
            continue
        if ident and ident in seen:
            continue
        server_item = server_by_id.get(ident) if ident else None
        if server_item and record_updated_time(server_item) > record_updated_time(item):
            item = server_item
        if ident:
            seen.add(ident)
        kept.append(item)
    front = []
    for item in server_items:
        if not isinstance(item, dict):
            continue
        ident = item_id(item)
        if not ident or ident in seen or ident in deleted:
            continue
        seen.add(ident)
        front.append(item)
    return front + kept, deleted


def clean_mobile_homework_attachment(attachment):
    if not attachment:
        return None
    if not isinstance(attachment, dict):
        raise ValueError("Attachment could not be saved")
    name = str(attachment.get("name") or "").strip()
    url = str(attachment.get("url") or "")
    lower_name = name.lower()
    if not any(lower_name.endswith(ext) for ext in (".pdf", ".doc", ".docx")):
        raise ValueError("Only PDF, DOC or DOCX attachment allowed")
    try:
        size = int(attachment.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    if size < 0 or size > 10 * 1024 * 1024 or len(url) > 14 * 1024 * 1024:
        raise ValueError("Attachment 10 MB er moddhe rakhun.")
    if not url.startswith("data:"):
        raise ValueError("Attachment could not be saved")
    return {
        "name": name[:180],
        "type": str(attachment.get("type") or "application/octet-stream")[:120],
        "size": size,
        "url": url,
        "createdAt": str(attachment.get("createdAt") or "")[:40],
        "expiresAt": str(attachment.get("expiresAt") or "")[:40],
        "source": "teacher-app",
    }


@serialized_state_io
def append_mobile_homework(username, full_name, class_name, subject, text, due, attachment=None):
    """Append one homework entry. Does not rewrite students, receipts, or session."""
    class_name = str(class_name or "").strip()
    subject = str(subject or "").strip()
    text = str(text or "").strip()
    due = str(due or "").strip()
    if not class_name or not subject or not text or not due:
        raise ValueError("Class, subject, homework and due date required")
    if len(class_name) > 80 or len(subject) > 120 or len(text) > 4000:
        raise ValueError("Homework is too long")
    try:
        parsed_due = datetime.strptime(due, "%Y-%m-%d")
    except ValueError:
        raise ValueError("Due date is required") from None
    if parsed_due.strftime("%Y-%m-%d") != due:
        raise ValueError("Due date is required")
    clean_attachment = clean_mobile_homework_attachment(attachment)
    with connect() as conn:
        row = conn.execute("SELECT value, updated_at FROM app_state WHERE key = ?", (STATE_KEY,)).fetchone()
        state = json.loads(row["value"]) if row else {}
        if not isinstance(state, dict):
            state = {}
        try:
            from zoneinfo import ZoneInfo
            now = datetime.now(ZoneInfo("Asia/Kolkata"))
        except Exception:
            now = datetime.now()
        homework_id = f"homework-{int(now.timestamp() * 1000)}"
        school_id = str(state.get("school_id") or state.get("schoolId") or DEFAULT_SCHOOL_ID)
        entry = {
            "id": homework_id,
            "createdAt": now.isoformat(timespec="seconds"),
            "teacherId": str(username or "").strip(),
            "teacherName": str(full_name or username or "Teacher").strip() or "Teacher",
            "className": class_name,
            "subject": subject,
            "text": text,
            "due": due,
            "source": "Teacher App",
            "status": "Published",
            "school_id": school_id,
            "schoolId": school_id,
        }
        if clean_attachment:
            entry["attachment"] = clean_attachment
        records = state.get("homework")
        if not isinstance(records, list):
            records = []
        records = [item for item in records if str((item or {}).get("id") or "") != homework_id]
        records.insert(0, entry)
        state["homework"] = records
        raw = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
        conn.execute(
            """
            INSERT INTO app_state (key, value, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = CURRENT_TIMESTAMP
            """,
            (STATE_KEY, raw),
        )
        conn.execute(
            """
            INSERT INTO audit_events (actor, action, entity_type, entity_id, details)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                str(username or "teacher"),
                "HomeworkSend",
                "homework",
                homework_id,
                f"append {class_name} {subject}"[:180],
            ),
        )
        state_row = conn.execute("SELECT updated_at FROM app_state WHERE key = ?", (STATE_KEY,)).fetchone()
    return {
        "ok": True,
        "updated_at": state_row["updated_at"] if state_row else None,
        "homework": entry,
    }


_MOBILE_SECRET_KEYS = {"password", "passwordhash", "pass", "pin", "secret", "token", "apikey"}

# Lists the phone screens already read. The ledger and the other students stay out of a student refresh.
_MOBILE_WORKSPACE_KEYS = (
    "activeSession",
    "selectedSession",
    "mobileAppSettings",
    "tuitionFineSetup",
    "transportFineSetup",
    "notices",
    "holidayReports",
    "homework",
    "homeworkDoubts",
    "schoolChats",
    "classworkEntries",
    "syllabusEntries",
    "complaintRecords",
    "studentAbsenceRequests",
    "marksheetEntries",
    "resultEntries",
    "classTimetableEntries",
    "staffMembers",
    "staff",
    "classSubjectAssignments",
    "customSubjects",
    "teacherNoticeRequests",
    "teacherAdvisories",
    "teacherRatings",
    "teacherLeaves",
    "fees",
    "feeReceipts",
    "deletedHomeworkIds",
)


def _without_secrets(item):
    if not isinstance(item, dict):
        return item
    return {
        key: value
        for key, value in item.items()
        if str(key).replace("_", "").lower() not in _MOBILE_SECRET_KEYS
    }


def _public_records(items):
    return [
        _without_secrets(item)
        for item in (items or [])
        if isinstance(item, dict)
    ]


def _mobile_active_students(state):
    return [
        item
        for item in (state.get("students") or [])
        if isinstance(item, dict)
        and str(item.get("status") or "").strip().lower() not in {"disabled", "inactive"}
    ]


def mobile_student_for_user(state, username):
    """Same match the phone uses in findStudentByLogin."""
    wanted = str(username or "").strip()
    account = next(
        (
            item
            for item in (state.get("studentUserAccounts") or [])
            if isinstance(item, dict)
            and str(item.get("loginId") or item.get("id") or "").strip().lower() == wanted.lower()
        ),
        None,
    )
    admission = str((account or {}).get("admissionNo") or wanted).strip()
    students = _mobile_active_students(state)
    exact = next(
        (
            item
            for item in students
            if normalize_admission_no(item.get("admissionNo")) == normalize_admission_no(admission)
        ),
        None,
    )
    if exact:
        return exact
    tail = normalize_admission_no(wanted)[-4:]
    if len(tail) >= 4:
        return next(
            (
                item
                for item in students
                if normalize_admission_no(item.get("admissionNo")).endswith(tail)
            ),
            {},
        )
    return {}


def _student_payment_slice(state, student):
    books = state.get("collectedPayments") if isinstance(state.get("collectedPayments"), dict) else {}
    session = str(state.get("activeSession") or state.get("selectedSession") or "").strip() or next(iter(books), "")
    session_book = books.get(session) if session and isinstance(books.get(session), dict) else {}
    admission = normalize_admission_no((student or {}).get("admissionNo") or (student or {}).get("id"))
    kept = {}
    if admission:
        for key, payments in session_book.items():
            if normalize_admission_no(key) == admission:
                kept[key] = payments
    return {session: kept} if session else {}


def _matching_student_accounts(state, username, student):
    wanted = str(username or "").strip().lower()
    admission = normalize_admission_no((student or {}).get("admissionNo") or (student or {}).get("id"))
    matched = []
    for item in state.get("studentUserAccounts") or []:
        if not isinstance(item, dict):
            continue
        login = str(item.get("loginId") or item.get("id") or item.get("username") or "").strip().lower()
        item_admission = normalize_admission_no(item.get("admissionNo") or item.get("admission_no"))
        if (wanted and login == wanted) or (admission and item_admission == admission):
            matched.append(_without_secrets(item))
    return matched


def mobile_workspace_state(state, user):
    """Data one phone screen needs. A student refresh does not include every other ledger."""
    state = state if isinstance(state, dict) else {}
    user = user if isinstance(user, dict) else {}
    slim = {key: state[key] for key in _MOBILE_WORKSPACE_KEYS if key in state}
    if isinstance(slim.get("staffMembers"), list):
        slim["staffMembers"] = _public_records(slim["staffMembers"])
    if isinstance(slim.get("staff"), list):
        slim["staff"] = _public_records(slim["staff"])
    slim["userAccessAccounts"] = _public_records(state.get("userAccessAccounts") or [])
    role = str(user.get("role_name") or user.get("role") or "").strip().lower()
    if role == "student":
        student = mobile_student_for_user(state, user.get("username"))
        slim["students"] = [_without_secrets(student)] if student else []
        slim["studentUserAccounts"] = _matching_student_accounts(state, user.get("username"), student)
        slim["collectedPayments"] = _student_payment_slice(state, student)
        slim["teacherRatings"] = []
        admission_key = normalize_admission_no((student or {}).get("admissionNo") or (student or {}).get("id"))
        slim["schoolChats"] = [
            item
            for item in (state.get("schoolChats") or [])
            if isinstance(item, dict)
            and admission_key
            and normalize_admission_no(item.get("studentAdmissionNo") or item.get("studentId")) == admission_key
        ]
        return slim
    slim["students"] = state.get("students") if isinstance(state.get("students"), list) else []
    slim["schoolChats"] = []
    slim["collectedPayments"] = state.get("collectedPayments") if isinstance(state.get("collectedPayments"), dict) else {}
    slim["deletedPaymentReceipts"] = state.get("deletedPaymentReceipts") if isinstance(state.get("deletedPaymentReceipts"), dict) else {}
    slim["studentUserAccounts"] = []
    slim["teacherRatings"] = _phone_teacher_ratings(slim.get("teacherRatings"), user, state)
    return slim


def _phone_teacher_ratings(items, user, state):
    """Teacher phone sees only that teacher's ratings, without the student name."""
    identity = _teacher_identity(state, user)
    hidden = {"studentId", "studentName", "admissionNo", "studentAdmissionNo"}
    visible = []
    for item in items or []:
        if not isinstance(item, dict) or not _teacher_owns(item, identity):
            continue
        visible.append({key: value for key, value in item.items() if key not in hidden})
    return visible


_MOBILE_ENTRY_ROLES = {
    "studentAbsenceRequests": {"student"},
    "teacherRatings": {"student"},
    "mobileAppActivity": {"student"},
    "syllabusEntries": {"teacher"},
    "marksheetEntries": {"teacher"},
    "classworkEntries": {"teacher"},
    "teacherNoticeRequests": {"teacher"},
    "teacherLeaves": {"teacher"},
    "teacherAdvisories": {"teacher"},
    "homework": {"teacher"},
    "homeworkDoubts": {"student", "teacher"},
    "schoolChats": {"student"},
    "complaintRecords": {"student", "teacher"},
}


def _request_user_is_student(handler):
    token = str(handler.headers.get("Authorization", "")).replace("Bearer ", "", 1).strip()
    user = get_session_user(token) or {}
    role = str(user.get("role_name") or user.get("role") or "").strip().lower()
    return role == "student"


def _mobile_actor_role(user):
    role = str((user or {}).get("role_name") or (user or {}).get("role") or "").strip().lower()
    if role == "student":
        return "student"
    if role:
        return "teacher"
    return ""


def _clip_text(value, limit):
    return str(value or "").strip()[:limit]


def _mobile_now_iso():
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Asia/Kolkata")).isoformat(timespec="seconds")
    except Exception:
        return datetime.now().isoformat(timespec="seconds")


def _require_iso_date(value, label):
    text = str(value or "").strip()
    try:
        parsed = datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        raise ValueError(f"{label} is required") from None
    if parsed.strftime("%Y-%m-%d") != text:
        raise ValueError(f"{label} is required")
    return text


def _mobile_number(value, label, upper):
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{label} is required") from None
    if number < 0 or number > upper:
        raise ValueError(f"{label} is required")
    return number


def _entry_list(state, key):
    records = state.get(key)
    if not isinstance(records, list):
        records = []
        state[key] = records
    return records


def _find_entry(records, record_id, extra_field=""):
    wanted = str(record_id or "").strip()
    if not wanted:
        return -1
    for index, item in enumerate(records):
        if not isinstance(item, dict):
            continue
        if str(item.get("id") or "").strip() == wanted:
            return index
        if extra_field and str(item.get(extra_field) or "").strip() == wanted:
            return index
    return -1


def _teacher_identity(state, user):
    username = _clip_text(user.get("username"), 80)
    full_name = _clip_text(user.get("full_name") or username, 120)
    ids = {username.lower()} if username else set()
    names = {full_name.lower()} if full_name else set()
    staff_id = ""
    staff_name = full_name
    for account in state.get("userAccessAccounts") or []:
        if not isinstance(account, dict):
            continue
        login = str(account.get("loginId") or account.get("username") or account.get("id") or "").strip().lower()
        if not username or login != username.lower():
            continue
        staff_id = str(account.get("staffId") or "").strip()
        account_name = str(account.get("staffName") or account.get("name") or "").strip()
        if staff_id:
            ids.add(staff_id.lower())
        if account_name:
            names.add(account_name.lower())
            staff_name = account_name
        break
    if staff_id:
        for staff in state.get("staffMembers") or state.get("staff") or []:
            if not isinstance(staff, dict):
                continue
            current = str(staff.get("staffId") or staff.get("id") or "").strip().lower()
            if current != staff_id.lower():
                continue
            person = str(staff.get("name") or staff.get("staffName") or "").strip()
            if person:
                names.add(person.lower())
                staff_name = person
            break
    return {
        "id": staff_id or username,
        "loginId": username,
        "name": staff_name or "Teacher",
        "ids": ids,
        "names": names,
    }


def _teacher_owns(item, identity):
    if not isinstance(item, dict):
        return False
    teacher_id = str(item.get("teacherId") or "").strip().lower()
    login = str(item.get("teacherLoginId") or "").strip().lower()
    name = str(item.get("teacherName") or item.get("teacher") or item.get("createdBy") or "").strip().lower()
    if teacher_id and teacher_id in identity["ids"]:
        return True
    if login and login in identity["ids"]:
        return True
    if name and name in identity["names"]:
        return True
    return False


def _clean_leave_attachment(attachment):
    if not attachment:
        return None
    if not isinstance(attachment, dict):
        raise ValueError("Attachment could not be saved")
    name = str(attachment.get("name") or "").strip()
    url = str(attachment.get("url") or "")
    lower_name = name.lower()
    if not any(lower_name.endswith(ext) for ext in (".pdf", ".doc", ".docx", ".jpg", ".jpeg", ".png")):
        raise ValueError("Only PDF, DOC, DOCX, JPG, or PNG attachment allowed")
    try:
        size = int(attachment.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    if size < 0 or size > 10 * 1024 * 1024 or len(url) > 14 * 1024 * 1024:
        raise ValueError("Attachment must be within 10 MB")
    if not url.startswith("data:"):
        raise ValueError("Attachment could not be saved")
    return {
        "name": name[:180],
        "type": str(attachment.get("type") or "application/octet-stream")[:120],
        "size": size,
        "url": url,
        "createdAt": str(attachment.get("createdAt") or "")[:40],
        "source": "teacher-leave",
    }


def _class_labels_match(left, right):
    first = " ".join(str(left or "").split()).strip().lower()
    second = " ".join(str(right or "").split()).strip().lower()
    if not first or not second:
        return False
    if first == second:
        return True
    return (
        first.startswith(second + " ")
        or first.startswith(second + "-")
        or second.startswith(first + " ")
        or second.startswith(first + "-")
    )


def _staff_identity_values(staff):
    if not isinstance(staff, dict):
        return set()
    return {
        str(staff.get("staffId") or "").strip().lower(),
        str(staff.get("id") or "").strip().lower(),
        str(staff.get("email") or "").strip().lower(),
        str(staff.get("name") or staff.get("staffName") or "").strip().lower(),
    } - {""}


def _staff_login(state, staff):
    if not isinstance(staff, dict):
        return ""
    staff_id = str(staff.get("staffId") or staff.get("id") or "").strip().lower()
    name = str(staff.get("name") or staff.get("staffName") or "").strip().lower()
    for account in state.get("userAccessAccounts") or []:
        if not isinstance(account, dict):
            continue
        account_staff = str(account.get("staffId") or "").strip().lower()
        account_name = str(account.get("staffName") or account.get("name") or "").strip().lower()
        if (staff_id and account_staff == staff_id) or (name and account_name == name):
            return str(account.get("loginId") or account.get("username") or "").strip()
    return ""


def _find_staff_for_homework(state, homework):
    homework = homework if isinstance(homework, dict) else {}
    wanted = {
        str(homework.get("teacherId") or "").strip().lower(),
        str(homework.get("teacherLoginId") or "").strip().lower(),
        str(homework.get("teacherName") or "").strip().lower(),
    } - {""}
    staff_list = [
        item
        for item in (state.get("staffMembers") or state.get("staff") or [])
        if isinstance(item, dict)
    ]
    for staff in staff_list:
        if _staff_identity_values(staff) & wanted:
            return staff
    subject = str(homework.get("subject") or "").strip().lower()
    class_name = str(homework.get("className") or homework.get("class") or "").strip()
    if not subject or not class_name:
        return None
    for item in state.get("classTimetableEntries") or []:
        if not isinstance(item, dict):
            continue
        item_subject = str(item.get("subject") or "").strip().lower()
        item_class = str(item.get("className") or item.get("class") or "").strip()
        item_section = str(item.get("sectionName") or item.get("section") or "").strip()
        full_class = " ".join(part for part in (item_class, item_section) if part)
        if item_subject != subject or not (
            _class_labels_match(class_name, item_class) or _class_labels_match(class_name, full_class)
        ):
            continue
        teacher_text = str(item.get("teacher") or item.get("teacherName") or "").strip().lower()
        for staff in staff_list:
            values = _staff_identity_values(staff)
            if any(value and value in teacher_text for value in values):
                return staff
    return None


def _doubt_teacher(state, homework):
    staff = _find_staff_for_homework(state, homework)
    if not staff:
        return (
            str((homework or {}).get("teacherId") or "").strip(),
            str((homework or {}).get("teacherLoginId") or "").strip(),
            str((homework or {}).get("teacherName") or "").strip() or "Teacher",
        )
    staff_id = str(staff.get("staffId") or staff.get("id") or "").strip()
    name = str(staff.get("name") or staff.get("staffName") or "").strip() or "Teacher"
    return staff_id, _staff_login(state, staff), name


def _find_homework_for_doubt(state, payload):
    homework_id = _clip_text(payload.get("homeworkId"), 160)
    subject = _clip_text(payload.get("subject"), 120).lower()
    due = _clip_text(payload.get("homeworkDue") or payload.get("due"), 40)
    text = _clip_text(payload.get("homeworkText") or payload.get("text"), 400).lower()
    for item in state.get("homework") or []:
        if isinstance(item, dict) and homework_id and str(item.get("id") or "").strip() == homework_id:
            return item
    for item in state.get("homework") or []:
        if not isinstance(item, dict):
            continue
        same_subject = subject and str(item.get("subject") or "").strip().lower() == subject
        same_due = due and str(item.get("due") or "").strip() == due
        same_text = text and _clip_text(item.get("text"), 400).lower() == text
        if same_subject and same_due and same_text:
            return item
    return None


def _resolve_rating_teacher(state, teacher_id):
    wanted = str(teacher_id or "").strip().lower()
    if not wanted:
        raise ValueError("Choose a teacher")
    staff_list = [
        item
        for item in (state.get("staffMembers") or state.get("staff") or [])
        if isinstance(item, dict)
    ]
    staff = next(
        (
            item
            for item in staff_list
            if wanted in {
                str(item.get("staffId") or "").strip().lower(),
                str(item.get("id") or "").strip().lower(),
                str(item.get("email") or "").strip().lower(),
                str(item.get("name") or item.get("staffName") or "").strip().lower(),
            }
        ),
        None,
    )
    if not staff:
        raise ValueError("Choose a teacher")
    staff_id = str(staff.get("staffId") or staff.get("id") or "").strip()
    name = str(staff.get("name") or staff.get("staffName") or "Teacher").strip() or "Teacher"
    login = ""
    for account in state.get("userAccessAccounts") or []:
        if not isinstance(account, dict):
            continue
        account_staff = str(account.get("staffId") or "").strip().lower()
        account_name = str(account.get("staffName") or account.get("name") or "").strip().lower()
        if (staff_id and account_staff == staff_id.lower()) or (name and account_name == name.lower()):
            login = str(account.get("loginId") or account.get("username") or "").strip()
            if not staff_id:
                staff_id = str(account.get("staffId") or "").strip()
            break
    return staff_id or str(teacher_id).strip(), login, name


def apply_mobile_entry(state, user, collection, mode, payload):
    """Insert or update one mobile entry. Does not touch students or receipts."""
    state = state if isinstance(state, dict) else {}
    user = user if isinstance(user, dict) else {}
    payload = payload if isinstance(payload, dict) else {}
    collection = str(collection or "").strip()
    mode = str(mode or "").strip().lower()
    role = _mobile_actor_role(user)
    allowed = _MOBILE_ENTRY_ROLES.get(collection)
    if not role or not allowed or role not in allowed:
        raise ValueError("This entry cannot be saved")
    now = _mobile_now_iso()
    if role == "student":
        student = mobile_student_for_user(state, user.get("username"))
        if not student and collection != "mobileAppActivity":
            raise ValueError("Student not found")
    else:
        student = {}
    admission = str((student or {}).get("admissionNo") or (student or {}).get("id") or "").strip()
    student_name = str((student or {}).get("name") or (student or {}).get("studentName") or "Student").strip()
    class_name = student_class_label(student) if student else ""
    identity = _teacher_identity(state, user) if role == "teacher" else {}

    if collection == "studentAbsenceRequests" and mode == "create":
        entry = {
            "id": f"absence-{int(datetime.now().timestamp() * 1000)}",
            "createdAt": now,
            "updatedAt": now,
            "studentId": admission,
            "admissionNo": admission,
            "studentName": student_name,
            "className": class_name,
            "absenceDate": _require_iso_date(payload.get("absenceDate"), "Absence date"),
            "reason": _clip_text(payload.get("reason"), 120) or "Absent",
            "note": _clip_text(payload.get("note"), 2000),
            "source": "Student App",
            "status": "Intimated",
        }
        if not entry["note"]:
            raise ValueError("Write the note first")
        _entry_list(state, collection).insert(0, entry)
        return entry

    if collection == "teacherRatings" and mode == "create":
        teacher_id, teacher_login, teacher_name = _resolve_rating_teacher(state, payload.get("teacherId"))
        try:
            rating = int(payload.get("rating") or 0)
        except (TypeError, ValueError):
            rating = 0
        if rating < 1 or rating > 5:
            raise ValueError("Choose a rating")
        entry = {
            "id": f"rating-{int(datetime.now().timestamp() * 1000)}",
            "createdAt": now,
            "updatedAt": now,
            "teacherId": teacher_id,
            "teacherLoginId": teacher_login,
            "teacherName": teacher_name,
            "studentId": admission,
            "studentName": student_name,
            "rating": rating,
            "comment": _clip_text(payload.get("comment"), 1000),
            "date": now[:10],
            "anonymousKey": f"anon-{int(datetime.now().timestamp() * 1000)}",
            "source": "Student App",
        }
        _entry_list(state, collection).insert(0, entry)
        return entry

    if collection == "mobileAppActivity" and mode == "touch":
        try:
            additional = int(payload.get("additionalSeconds") or 0)
        except (TypeError, ValueError):
            additional = 0
        additional = max(0, min(additional, 7200))
        status = _clip_text(payload.get("status"), 20) or "Active"
        if status not in {"Active", "Closed", "Inactive"}:
            status = "Active"
        login = _clip_text(user.get("username"), 80).lower()
        records = _entry_list(state, collection)
        index = -1
        for item_index, item in enumerate(records):
            if not isinstance(item, dict):
                continue
            same_login = str(item.get("loginId") or "").strip().lower() == login
            same_admission = admission and normalize_admission_no(item.get("admissionNo")) == normalize_admission_no(admission)
            if same_login or same_admission:
                index = item_index
                break
        previous = records[index] if index >= 0 else {}
        new_session = bool(payload.get("newSession")) and status == "Active" and not previous.get("currentSessionStartedAt")
        started = _clip_text(payload.get("startedAt"), 40) or now
        entry = {
            "loginId": login,
            "admissionNo": admission or str(previous.get("admissionNo") or ""),
            "studentName": student_name if student else str(previous.get("studentName") or ""),
            "klass": class_name or str(previous.get("klass") or ""),
            "role": "Student",
            "firstOpenedAt": previous.get("firstOpenedAt") or now,
            "lastOpenedAt": now if new_session else (previous.get("lastOpenedAt") or now),
            "currentSessionStartedAt": started if status == "Active" else "",
            "lastSeenAt": now,
            "totalSeconds": max(0, int(previous.get("totalSeconds") or 0)) + additional,
            "sessionCount": max(0, int(previous.get("sessionCount") or 0)) + (1 if new_session else 0),
            "status": status,
            "updatedAt": now,
        }
        if index >= 0:
            records[index] = entry
        else:
            records.insert(0, entry)
        return entry

    if collection == "homeworkDoubts" and mode == "create" and role == "student":
        message = _clip_text(payload.get("message"), 2000)
        if not message:
            raise ValueError("Write your homework doubt first.")
        homework = _find_homework_for_doubt(state, payload)
        if not homework:
            raise ValueError("Homework record not found.")
        homework_key = str(homework.get("id") or payload.get("homeworkId") or "").strip()
        records = _entry_list(state, collection)
        index = -1
        for item_index, item in enumerate(records):
            if not isinstance(item, dict):
                continue
            same_homework = str(item.get("homeworkId") or "").strip() == homework_key
            same_student = normalize_admission_no(item.get("studentAdmissionNo") or item.get("studentId")) == normalize_admission_no(admission)
            if same_homework and same_student:
                index = item_index
                break
        previous = records[index] if index >= 0 else {}
        teacher_id, teacher_login, teacher_name = _doubt_teacher(state, homework)
        entry = {
            "id": previous.get("id") or f"HD-{int(datetime.now().timestamp() * 1000)}",
            "homeworkId": homework_key,
            "subject": _clip_text(homework.get("subject"), 120) or "Homework",
            "homeworkText": _clip_text(homework.get("text"), 4000),
            "homeworkDue": _clip_text(homework.get("due"), 40),
            "className": _clip_text(homework.get("className"), 80) or class_name,
            "section": _clip_text((student or {}).get("sectionName") or (student or {}).get("section"), 40),
            "studentId": admission,
            "studentAdmissionNo": admission,
            "studentName": student_name,
            "teacherId": _clip_text(teacher_id, 80),
            "teacherLoginId": _clip_text(teacher_login, 80),
            "teacherName": _clip_text(teacher_name, 120) or "Teacher",
            "message": message,
            "replies": previous.get("replies") if isinstance(previous.get("replies"), list) else [],
            "status": "Open",
            "createdAt": previous.get("createdAt") or now,
            "updatedAt": now,
            "source": "Student App",
        }
        if index >= 0:
            records[index] = entry
        else:
            records.insert(0, entry)
        return entry

    if collection == "homeworkDoubts" and mode == "reply" and role == "teacher":
        message = _clip_text(payload.get("message"), 2000)
        if not message:
            raise ValueError("Write a reply first.")
        records = _entry_list(state, collection)
        index = _find_entry(records, payload.get("id") or payload.get("doubtId"))
        if index < 0:
            raise ValueError("Homework doubt not found.")
        current = records[index]
        if not _teacher_owns(current, identity):
            raise ValueError("You can reply only to your own homework.")
        replies = list(current.get("replies") or []) if isinstance(current.get("replies"), list) else []
        replies.append({
            "id": f"HDR-{int(datetime.now().timestamp() * 1000)}",
            "teacherId": identity["id"],
            "teacherName": identity["name"],
            "message": message,
            "createdAt": now,
        })
        entry = {**current, "replies": replies, "status": "Replied", "updatedAt": now}
        records[index] = entry
        return entry

    if collection == "complaintRecords" and mode == "satisfy" and role == "student":
        records = _entry_list(state, collection)
        index = _find_entry(records, payload.get("id"), "complaintNo")
        if index < 0:
            raise ValueError("Complaint not found")
        current = records[index]
        owner = normalize_admission_no(current.get("studentId") or current.get("admissionNo"))
        if not admission or owner != normalize_admission_no(admission):
            raise ValueError("Complaint not found")
        entry = {
            **current,
            "status": "Closed",
            "reviewStatus": "Closed",
            "satisfactionStatus": "Satisfied",
            "guardianSatisfied": True,
            "satisfiedAt": now,
            "updatedAt": now,
        }
        records[index] = entry
        return entry

    if collection == "complaintRecords" and mode == "create" and role == "teacher":
        student_id = _clip_text(payload.get("studentId"), 80)
        note = _clip_text(payload.get("note") or payload.get("details"), 2000)
        topic = _clip_text(payload.get("type") or payload.get("category"), 120)
        if not student_id or not note or not topic:
            raise ValueError("Student, type and note are required")
        target = find_student_by_admission(state, student_id) or {}
        if not target:
            raise ValueError("Student not found")
        target_admission = str(target.get("admissionNo") or target.get("id") or student_id).strip()
        target_name = str(target.get("name") or payload.get("studentName") or "Student").strip()
        target_class = student_class_label(target)
        entry = {
            "id": f"complaintRecords-{int(datetime.now().timestamp() * 1000)}",
            "createdAt": now,
            "updatedAt": now,
            "teacherId": identity["id"],
            "teacherLoginId": identity["loginId"],
            "teacherName": identity["name"],
            "studentId": target_admission,
            "studentName": target_name,
            "className": target_class,
            "classSection": target_class,
            "type": topic,
            "note": note,
            "date": now[:10],
            "forType": "Student",
            "personName": target_name,
            "category": topic,
            "priority": "Normal",
            "details": note,
            "receivedBy": identity["name"],
            "source": "Teacher App",
            "status": "Open",
        }
        _entry_list(state, collection).insert(0, entry)
        return entry

    if collection == "syllabusEntries" and mode == "create":
        class_label = _clip_text(payload.get("className"), 80)
        subject = _clip_text(payload.get("subject"), 120)
        topic = _clip_text(payload.get("topic"), 500)
        if not class_label or not subject or not topic:
            raise ValueError("Class, subject and topic are required")
        entry = {
            "id": f"syllabusEntries-{int(datetime.now().timestamp() * 1000)}",
            "createdAt": now,
            "updatedAt": now,
            "teacherId": identity["id"],
            "teacherLoginId": identity["loginId"],
            "teacherName": identity["name"],
            "className": class_label,
            "subject": subject,
            "topic": topic,
            "progress": _clip_text(payload.get("progress"), 40),
            "source": "Teacher App",
        }
        _entry_list(state, collection).insert(0, entry)
        return entry

    if collection == "marksheetEntries" and mode == "create":
        student_id = _clip_text(payload.get("studentId") or payload.get("studentAdmissionNo"), 80)
        subject = _clip_text(payload.get("subject"), 120)
        exam = _clip_text(payload.get("exam"), 120)
        class_label = _clip_text(payload.get("className"), 80)
        if not student_id or not subject or not exam:
            raise ValueError("Student, exam and subject are required")
        total = _mobile_number(payload.get("total") if payload.get("total") is not None else payload.get("marks"), "Marks", 1000)
        max_total = _mobile_number(payload.get("maxTotal") if payload.get("maxTotal") is not None else payload.get("maxMarks"), "Maximum marks", 1000)
        if max_total <= 0:
            raise ValueError("Maximum marks are required")
        entry = {
            "id": f"marksheetEntries-{int(datetime.now().timestamp() * 1000)}",
            "createdAt": now,
            "updatedAt": now,
            "teacherId": identity["id"],
            "teacherLoginId": identity["loginId"],
            "teacherName": identity["name"],
            "studentId": student_id,
            "studentAdmissionNo": student_id,
            "studentName": _clip_text(payload.get("studentName"), 120),
            "className": class_label,
            "exam": exam,
            "subject": subject,
            "marks": total,
            "maxMarks": max_total,
            "total": total,
            "maxTotal": max_total,
            "percentage": _clip_text(payload.get("percentage"), 20),
            "grade": _clip_text(payload.get("grade"), 20),
            "status": "Review",
            "source": "Teacher App",
            "subjects": payload.get("subjects") if isinstance(payload.get("subjects"), list) else [],
        }
        entry["subjects"] = [
            {
                "subject": _clip_text(item.get("subject"), 120),
                "marks": _mobile_number(item.get("marks"), "Marks", 1000),
                "max": _mobile_number(item.get("max"), "Maximum marks", 1000),
                "grade": _clip_text(item.get("grade"), 20),
            }
            for item in entry["subjects"][:12]
            if isinstance(item, dict)
        ]
        _entry_list(state, collection).insert(0, entry)
        return entry

    if collection == "classworkEntries" and mode in {"create", "update"}:
        class_label = _clip_text(payload.get("className"), 80)
        subject = _clip_text(payload.get("subject"), 120)
        text = _clip_text(payload.get("text"), 4000)
        if not class_label or not subject or not text:
            raise ValueError("Class, subject and classwork are required")
        work_date = _require_iso_date(payload.get("date"), "Date") if payload.get("date") else now[:10]
        records = _entry_list(state, collection)
        if mode == "update":
            index = _find_entry(records, payload.get("id"))
            if index < 0:
                raise ValueError("Saved entry was not found.")
            current = records[index]
            if not _teacher_owns(current, identity):
                raise ValueError("You can edit only your own entry.")
            entry = {
                **current,
                "className": class_label,
                "subject": subject,
                "text": text,
                "date": work_date,
                "updatedAt": now,
            }
            records[index] = entry
            return entry
        entry = {
            "id": f"classworkEntries-{int(datetime.now().timestamp() * 1000)}",
            "createdAt": now,
            "updatedAt": now,
            "teacherId": identity["id"],
            "teacherLoginId": identity["loginId"],
            "teacherName": identity["name"],
            "className": class_label,
            "subject": subject,
            "text": text,
            "date": work_date,
            "source": "Teacher App",
        }
        records.insert(0, entry)
        return entry

    if collection == "homework" and mode == "update":
        records = _entry_list(state, collection)
        index = _find_entry(records, payload.get("id"))
        if index < 0:
            raise ValueError("Saved entry was not found.")
        current = records[index]
        if not _teacher_owns(current, identity):
            raise ValueError("You can edit only your own entry.")
        text = _clip_text(payload.get("text"), 4000)
        class_label = _clip_text(payload.get("className"), 80)
        subject = _clip_text(payload.get("subject"), 120)
        due = _require_iso_date(payload.get("due"), "Due date")
        if not class_label or not subject or not text:
            raise ValueError("Class, subject, homework and due date required")
        entry = {
            **current,
            "className": class_label,
            "subject": subject,
            "text": text,
            "due": due,
            "teacherId": current.get("teacherId") or identity["id"],
            "teacherLoginId": current.get("teacherLoginId") or identity["loginId"],
            "teacherName": current.get("teacherName") or identity["name"],
            "updatedAt": now,
        }
        if payload.get("attachment"):
            entry["attachment"] = clean_mobile_homework_attachment(payload.get("attachment"))
        records[index] = entry
        return entry

    if collection == "teacherNoticeRequests" and mode == "create":
        class_label = _clip_text(payload.get("className"), 80)
        title = _clip_text(payload.get("title"), 180)
        message = _clip_text(payload.get("message"), 4000)
        if not class_label or not title or not message:
            raise ValueError("Class, title and message are required")
        entry = {
            "id": f"teacherNoticeRequests-{int(datetime.now().timestamp() * 1000)}",
            "createdAt": now,
            "updatedAt": now,
            "teacherId": identity["id"],
            "teacherLoginId": identity["loginId"],
            "teacherName": identity["name"],
            "className": class_label,
            "title": title,
            "message": message,
            "priority": _clip_text(payload.get("priority"), 40) or "Normal",
            "status": "Pending",
            "createdDate": now[:10],
            "source": "Teacher App",
        }
        _entry_list(state, collection).insert(0, entry)
        return entry

    if collection == "teacherLeaves" and mode == "create":
        start = _require_iso_date(payload.get("from"), "From date")
        end = _require_iso_date(payload.get("to"), "To date")
        leave_type = _clip_text(payload.get("type"), 80)
        reason = _clip_text(payload.get("reason"), 2000)
        if not leave_type or not reason:
            raise ValueError("Leave type and reason are required")
        entry = {
            "id": f"teacherLeaves-{int(datetime.now().timestamp() * 1000)}",
            "createdAt": now,
            "updatedAt": now,
            "teacherId": identity["id"],
            "teacherLoginId": identity["loginId"],
            "teacherName": identity["name"],
            "from": start,
            "to": end,
            "type": leave_type,
            "reason": reason,
            "status": "Pending",
            "source": "Teacher App",
        }
        attachment = _clean_leave_attachment(payload.get("attachment"))
        if attachment:
            entry["attachment"] = attachment
        _entry_list(state, collection).insert(0, entry)
        return entry

    if collection == "teacherAdvisories" and mode == "explain":
        explanation = _clip_text(payload.get("explanation"), 4000)
        if not explanation:
            raise ValueError("Explanation is required.")
        records = _entry_list(state, collection)
        index = _find_entry(records, payload.get("id"))
        if index < 0:
            raise ValueError("Teacher advisory not found.")
        current = records[index]
        if not _teacher_owns(current, identity):
            raise ValueError("Teacher advisory not found.")
        entry = {
            **current,
            "explanation": explanation,
            "explainedAt": now,
            "status": "Explained",
            "updatedAt": now,
        }
        records[index] = entry
        return entry

    if collection == "schoolChats" and mode == "send" and role == "student":
        message = _clip_text(payload.get("message"), 2000)
        if not message:
            raise ValueError("Write your message first.")
        records = _entry_list(state, collection)
        wanted = normalize_admission_no(admission)
        index = -1
        for item_index, item in enumerate(records):
            if not isinstance(item, dict):
                continue
            if normalize_admission_no(item.get("studentAdmissionNo") or item.get("studentId")) == wanted:
                index = item_index
                break
        previous = records[index] if index >= 0 else {}
        messages = list(previous.get("messages") or []) if isinstance(previous.get("messages"), list) else []
        messages.append({
            "id": f"SCM-{int(datetime.now().timestamp() * 1000)}",
            "from": "student",
            "text": message,
            "at": now,
            "byName": student_name,
        })
        entry = {
            "id": previous.get("id") or f"SC-{wanted or admission}",
            "studentAdmissionNo": admission,
            "studentId": admission,
            "studentName": student_name,
            "className": class_name,
            "messages": messages[-400:],
            "createdAt": previous.get("createdAt") or now,
            "updatedAt": now,
            "source": "Student App",
        }
        if index >= 0:
            records[index] = entry
        else:
            records.insert(0, entry)
        return entry

    raise ValueError("This entry cannot be saved")


@serialized_state_io
def save_mobile_entry(user, collection, mode, entry):
    """Save one mobile entry into app state. Does not rewrite students or receipts."""
    with connect() as conn:
        row = conn.execute("SELECT value, updated_at FROM app_state WHERE key = ?", (STATE_KEY,)).fetchone()
        state = json.loads(row["value"]) if row else {}
        if not isinstance(state, dict):
            state = {}
        saved = apply_mobile_entry(state, user, collection, mode, entry)
        if str(collection or "") == "complaintRecords" and isinstance(saved, dict):
            upsert_json_row(
                conn,
                "complaints",
                ["id"],
                saved,
                {
                    "id": saved.get("id") or "",
                    "complaint_date": saved.get("date") or "",
                    "for_type": saved.get("forType") or "",
                    "person_name": saved.get("personName") or saved.get("studentName") or "",
                    "category": saved.get("category") or saved.get("type") or "",
                    "priority": saved.get("priority") or "Normal",
                    "status": saved.get("status") or "",
                    "source": saved.get("source") or "",
                    "raw_json": json.dumps(saved, ensure_ascii=False),
                },
            )
        raw = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
        conn.execute(
            """
            INSERT INTO app_state (key, value, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = CURRENT_TIMESTAMP
            """,
            (STATE_KEY, raw),
        )
        conn.execute(
            """
            INSERT INTO audit_events (actor, action, entity_type, entity_id, details)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                str(user.get("username") or "mobile"),
                "MobileEntry",
                str(collection or "")[:40],
                str((saved or {}).get("id") or (saved or {}).get("loginId") or "")[:80],
                f"{collection} {mode}"[:180],
            ),
        )
        state_row = conn.execute("SELECT updated_at FROM app_state WHERE key = ?", (STATE_KEY,)).fetchone()
    return {
        "ok": True,
        "updated_at": state_row["updated_at"] if state_row else None,
        "entry": saved,
    }


def table_rows(table, limit=500):
    allowed = {
        "schools",
        "students",
        "guardians",
        "admission_forms",
        "fee_receipts",
        "fee_payment_allocations",
        "classes",
        "sections",
        "sessions",
        "staff_members",
        "fee_master",
        "fee_groups",
        "transport_villages",
        "transport_routes",
        "transport_vehicles",
        "transport_vehicle_assignments",
        "transport_route_pickup_points",
        "user_accounts",
        "role_permissions",
        "notices",
        "complaints",
        "timetable_entries",
        "syllabus_entries",
        "holiday_reports",
        "audit_events",
    }
    if table not in allowed:
        raise ValueError("Unknown table")
    with connect() as conn:
        if table in TENANT_TABLES and table_has_column(conn, table, "school_id"):
            rows = conn.execute(f"SELECT * FROM {table} WHERE school_id = ? LIMIT ?", (DEFAULT_SCHOOL_ID, limit)).fetchall()
        else:
            rows = conn.execute(f"SELECT * FROM {table} LIMIT ?", (limit,)).fetchall()
    return [dict(row) for row in rows]


def query_params(path):
    return parse_qs(urlparse(path).query)


def first_query_value(params, name, default=""):
    value = params.get(name, [default])
    return str(value[0] if value else default).strip()


def bounded_int(value, default=100, minimum=0, maximum=500):
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    return max(minimum, min(maximum, number))


def paged_query(base_sql, params=None, count_sql=None, count_params=None, limit=100, offset=0):
    params = list(params or [])
    limit = bounded_int(limit, default=100, minimum=1, maximum=500)
    offset = bounded_int(offset, default=0, minimum=0, maximum=1000000)
    with connect() as conn:
        rows = conn.execute(f"{base_sql} LIMIT ? OFFSET ?", [*params, limit, offset]).fetchall()
        if count_sql:
            total = conn.execute(count_sql, count_params if count_params is not None else params).fetchone()[0]
        else:
            total = len(rows)
    return {
        "rows": [dict(row) for row in rows],
        "limit": limit,
        "offset": offset,
        "total": total,
        "has_more": offset + limit < total,
    }


def list_students(params):
    filters = ["s.school_id = ?"]
    values = [DEFAULT_SCHOOL_ID]
    search = first_query_value(params, "search")
    class_name = first_query_value(params, "class")
    section = first_query_value(params, "section")
    status = first_query_value(params, "status")
    if search:
        like = f"%{search.lower()}%"
        filters.append(
            """
            (
                lower(s.admission_no) LIKE ?
                OR lower(s.name) LIKE ?
                OR lower(s.city) LIKE ?
                OR lower(COALESCE(g.father_name, '')) LIKE ?
                OR lower(COALESCE(g.mother_name, '')) LIKE ?
                OR lower(COALESCE(g.local_guardian_name, '')) LIKE ?
            )
            """
        )
        values.extend([like, like, like, like, like, like])
    if class_name:
        filters.append("s.class_name = ?")
        values.append(class_name)
    if section:
        filters.append("s.section = ?")
        values.append(section)
    if status:
        filters.append("COALESCE(s.status, '') = ?")
        values.append(status)
    where = f"WHERE {' AND '.join(filters)}" if filters else ""
    sql = f"""
        SELECT
            s.admission_no,
            s.name,
            s.class_name,
            s.section,
            s.roll_no,
            s.gender,
            s.mobile,
            s.city AS village_town,
            s.status,
            g.father_name,
            g.father_mobile,
            g.mother_name,
            g.mother_mobile,
            g.local_guardian_name,
            g.local_guardian_mobile
        FROM students s
        LEFT JOIN guardians g ON g.admission_no = s.admission_no AND g.school_id = s.school_id
        {where}
        ORDER BY s.class_name COLLATE NOCASE, s.section COLLATE NOCASE, s.name COLLATE NOCASE
    """
    count_sql = f"SELECT COUNT(*) FROM students s LEFT JOIN guardians g ON g.admission_no = s.admission_no AND g.school_id = s.school_id {where}"
    return paged_query(sql, values, count_sql, values, first_query_value(params, "limit", "100"), first_query_value(params, "offset", "0"))


def list_fee_receipts(params):
    filters = ["school_id = ?"]
    values = [DEFAULT_SCHOOL_ID]
    search = first_query_value(params, "search")
    date_from = first_query_value(params, "from")
    date_to = first_query_value(params, "to")
    fee_head = first_query_value(params, "fee_head")
    fee_month = first_query_value(params, "month")
    if search:
        like = f"%{search.lower()}%"
        filters.append("(lower(receipt_no) LIKE ? OR lower(admission_no) LIKE ? OR lower(student_name) LIKE ?)")
        values.extend([like, like, like])
    if date_from:
        filters.append("payment_date >= ?")
        values.append(date_from)
    if date_to:
        filters.append("payment_date <= ?")
        values.append(date_to)
    if fee_head:
        filters.append("fee_head LIKE ?")
        values.append(f"%{fee_head}%")
    if fee_month:
        filters.append("fee_month LIKE ?")
        values.append(f"%{fee_month}%")
    where = f"WHERE {' AND '.join(filters)}" if filters else ""
    sql = f"""
        SELECT *
        FROM fee_receipts
        {where}
        ORDER BY updated_at DESC, receipt_no DESC
    """
    count_sql = f"SELECT COUNT(*) FROM fee_receipts {where}"
    return paged_query(sql, values, count_sql, values, first_query_value(params, "limit", "100"), first_query_value(params, "offset", "0"))


def list_transport_students(params):
    route_name = first_query_value(params, "route")
    village_name = first_query_value(params, "village")
    filters = ["s.school_id = ?", "COALESCE(s.status, '') NOT IN ('Disabled', 'Inactive')"]
    values = [DEFAULT_SCHOOL_ID]
    if village_name:
        filters.append("s.city = ?")
        values.append(village_name)
    if route_name:
        filters.append("rp.route_name = ?")
        values.append(route_name)
    where = f"WHERE {' AND '.join(filters)}"
    sql = f"""
        SELECT DISTINCT
            s.admission_no,
            s.name,
            s.class_name,
            s.section,
            s.city AS village_town,
            rp.route_name,
            rp.trip_shift,
            va.vehicle_name
        FROM students s
        LEFT JOIN transport_route_pickup_points rp ON rp.village_name = s.city AND rp.school_id = s.school_id
        LEFT JOIN transport_vehicle_assignments va ON va.route_name = rp.route_name AND va.trip_shift = rp.trip_shift AND va.school_id = s.school_id
        {where}
        ORDER BY rp.route_name COLLATE NOCASE, s.city COLLATE NOCASE, s.name COLLATE NOCASE
    """
    count_sql = f"""
        SELECT COUNT(DISTINCT s.admission_no)
        FROM students s
        LEFT JOIN transport_route_pickup_points rp ON rp.village_name = s.city AND rp.school_id = s.school_id
        LEFT JOIN transport_vehicle_assignments va ON va.route_name = rp.route_name AND va.trip_shift = rp.trip_shift AND va.school_id = s.school_id
        {where}
    """
    return paged_query(sql, values, count_sql, values, first_query_value(params, "limit", "100"), first_query_value(params, "offset", "0"))


def list_staff(params):
    filters = ["school_id = ?"]
    values = [DEFAULT_SCHOOL_ID]
    search = first_query_value(params, "search")
    designation = first_query_value(params, "designation")
    department = first_query_value(params, "department")
    status = first_query_value(params, "status")
    if search:
        like = f"%{search.lower()}%"
        filters.append("(lower(staff_id) LIKE ? OR lower(name) LIKE ? OR lower(mobile) LIKE ? OR lower(email) LIKE ?)")
        values.extend([like, like, like, like])
    if designation:
        filters.append("designation = ?")
        values.append(designation)
    if department:
        filters.append("department = ?")
        values.append(department)
    if status:
        filters.append("status = ?")
        values.append(status)
    where = f"WHERE {' AND '.join(filters)}" if filters else ""
    sql = f"SELECT * FROM staff_members {where} ORDER BY name COLLATE NOCASE"
    count_sql = f"SELECT COUNT(*) FROM staff_members {where}"
    return paged_query(sql, values, count_sql, values, first_query_value(params, "limit", "100"), first_query_value(params, "offset", "0"))


def module_report(params):
    month = first_query_value(params, "month")
    with connect() as conn:
        data = {
            "students": conn.execute("SELECT COUNT(*) FROM students WHERE school_id = ? AND COALESCE(status, '') NOT IN ('Disabled', 'Inactive')", (DEFAULT_SCHOOL_ID,)).fetchone()[0],
            "staff": conn.execute("SELECT COUNT(*) FROM staff_members WHERE school_id = ? AND COALESCE(status, '') NOT IN ('Disabled', 'Inactive')", (DEFAULT_SCHOOL_ID,)).fetchone()[0],
            "receipts": conn.execute("SELECT COUNT(*) FROM fee_receipts WHERE school_id = ?", (DEFAULT_SCHOOL_ID,)).fetchone()[0],
            "bank": conn.execute("SELECT COALESCE(SUM(bank_amount), 0) FROM fee_receipts WHERE school_id = ?", (DEFAULT_SCHOOL_ID,)).fetchone()[0],
            "cash": conn.execute("SELECT COALESCE(SUM(cash_amount), 0) FROM fee_receipts WHERE school_id = ?", (DEFAULT_SCHOOL_ID,)).fetchone()[0],
            "fine": conn.execute("SELECT COALESCE(SUM(fine), 0) FROM fee_receipts WHERE school_id = ?", (DEFAULT_SCHOOL_ID,)).fetchone()[0],
            "total": conn.execute("SELECT COALESCE(SUM(net_paid), 0) FROM fee_receipts WHERE school_id = ?", (DEFAULT_SCHOOL_ID,)).fetchone()[0],
        }
        if month:
            data["month"] = month
            data["month_total"] = conn.execute(
                "SELECT COALESCE(SUM(net_paid), 0) FROM fee_receipts WHERE school_id = ? AND fee_month LIKE ?",
                (DEFAULT_SCHOOL_ID, f"%{month}%"),
            ).fetchone()[0]
    return data


def effective_student_list_count(conn):
    form_names = {
        str(row["student_name"] or "").strip().lower()
        for row in conn.execute("SELECT student_name FROM admission_forms WHERE school_id = ? AND disabled = 0", (DEFAULT_SCHOOL_ID,)).fetchall()
        if str(row["student_name"] or "").strip()
    }
    active_forms = conn.execute("SELECT COUNT(*) FROM admission_forms WHERE school_id = ? AND disabled = 0", (DEFAULT_SCHOOL_ID,)).fetchone()[0]
    standalone_students = 0
    for row in conn.execute("SELECT name FROM students WHERE school_id = ?", (DEFAULT_SCHOOL_ID,)).fetchall():
        name = str(row["name"] or "").strip().lower()
        if name and name in form_names:
            continue
        standalone_students += 1
    return active_forms + standalone_students


def summary():
    with connect() as conn:
        tables = {}
        for table in (
            "schools",
            "students",
            "guardians",
            "admission_forms",
            "fee_receipts",
            "fee_payment_allocations",
            "classes",
            "sections",
            "sessions",
            "staff_members",
            "fee_master",
            "fee_groups",
            "transport_villages",
            "transport_routes",
            "transport_vehicles",
            "transport_vehicle_assignments",
            "transport_route_pickup_points",
            "user_accounts",
            "role_permissions",
            "notices",
            "complaints",
            "timetable_entries",
            "syllabus_entries",
            "holiday_reports",
            "audit_events",
        ):
            if table in TENANT_TABLES and table_has_column(conn, table, "school_id"):
                tables[table] = conn.execute(f"SELECT COUNT(*) FROM {table} WHERE school_id = ?", (DEFAULT_SCHOOL_ID,)).fetchone()[0]
            else:
                tables[table] = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        raw_tables = dict(tables)
        school_rows = conn.execute("SELECT school_id, name, status, plan FROM schools ORDER BY name COLLATE NOCASE").fetchall()
        effective_students = effective_student_list_count(conn)
        active_admissions = conn.execute(
            "SELECT COUNT(*) FROM admission_forms WHERE school_id = ? AND disabled = 0",
            (DEFAULT_SCHOOL_ID,),
        ).fetchone()[0]
        disabled_admissions = raw_tables["admission_forms"] - active_admissions
        fee_total = conn.execute(
            "SELECT COALESCE(SUM(net_paid), 0) FROM fee_receipts WHERE school_id = ?",
            (DEFAULT_SCHOOL_ID,),
        ).fetchone()[0]
        fine_total = conn.execute(
            "SELECT COALESCE(SUM(fine), 0) FROM fee_receipts WHERE school_id = ?",
            (DEFAULT_SCHOOL_ID,),
        ).fetchone()[0]
        bank_total = conn.execute(
            "SELECT COALESCE(SUM(bank_amount), 0) FROM fee_receipts WHERE school_id = ?",
            (DEFAULT_SCHOOL_ID,),
        ).fetchone()[0]
        cash_total = conn.execute(
            "SELECT COALESCE(SUM(cash_amount), 0) FROM fee_receipts WHERE school_id = ?",
            (DEFAULT_SCHOOL_ID,),
        ).fetchone()[0]
        schema_row = conn.execute(
            "SELECT value FROM schema_meta WHERE key = 'schema_version'"
        ).fetchone()
        tables["students"] = effective_students
        tables["admission_forms"] = active_admissions
        state = conn.execute("SELECT length(value) size, updated_at FROM app_state WHERE key = ?", (STATE_KEY,)).fetchone()
    return {
        "ok": True,
        "database": database_label(),
        "tenant": {
            "mode": "single-school-ready",
            "default_school_id": DEFAULT_SCHOOL_ID,
            "schools": [dict(row) for row in school_rows],
        },
        "tables": tables,
        "raw_tables": raw_tables,
        "dashboard": {
            "students": effective_students,
            "admissions": active_admissions,
            "disabled_admissions": disabled_admissions,
            "fee_receipts": raw_tables["fee_receipts"],
            "fees_collected": fee_total or 0,
            "bank_collected": bank_total or 0,
            "cash_collected": cash_total or 0,
            "fine_collected": fine_total or 0,
        },
        "schema": {
            "version": schema_row["value"] if schema_row else str(DB_SCHEMA_VERSION),
            "module_tables": len(tables),
        },
        "state_size": state["size"] if state else 0,
        "updated_at": state["updated_at"] if state else None,
        "fee_append_api": FEE_APPEND_API_ENABLED,
        "db_engine": "postgres" if using_postgres() else "sqlite",
    }


def schema_tables():
    return [
        "schools",
        "students",
        "guardians",
        "admission_forms",
        "fee_receipts",
        "fee_payment_allocations",
        "classes",
        "sections",
        "sessions",
        "staff_members",
        "fee_master",
        "fee_groups",
        "transport_villages",
        "transport_routes",
        "transport_vehicles",
        "transport_vehicle_assignments",
        "transport_route_pickup_points",
        "user_accounts",
        "role_permissions",
        "notices",
        "complaints",
        "timetable_entries",
        "syllabus_entries",
        "holiday_reports",
        "audit_events",
        "state_backups",
        "schema_meta",
    ]


def validate_database():
    issues = []
    with connect() as conn:
        table_rows_found = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        for table in schema_tables():
            if table not in table_rows_found:
                issues.append({"level": "error", "module": "schema", "message": f"Missing table: {table}"})

        duplicate_receipts = conn.execute(
            """
            SELECT school_id, receipt_no, COUNT(*) count
            FROM fee_receipts
            WHERE school_id = ?
            GROUP BY school_id, receipt_no
            HAVING COUNT(*) > 1
            """,
            (DEFAULT_SCHOOL_ID,),
        ).fetchall()
        for row in duplicate_receipts:
            issues.append({"level": "error", "module": "fees", "message": f"Duplicate receipt: {row['receipt_no']}"})

        orphan_allocations = conn.execute(
            """
            SELECT COUNT(*) count
            FROM fee_payment_allocations a
            LEFT JOIN fee_receipts r ON r.receipt_no = a.receipt_no AND r.school_id = a.school_id
            WHERE a.school_id = ? AND r.receipt_no IS NULL
            """,
            (DEFAULT_SCHOOL_ID,),
        ).fetchone()["count"]
        if orphan_allocations:
            issues.append({"level": "error", "module": "fees", "message": f"{orphan_allocations} receipt allocation rows have no receipt"})

        active_students = conn.execute(
            "SELECT COUNT(*) count FROM students WHERE school_id = ? AND COALESCE(status, '') NOT IN ('Disabled', 'Inactive')",
            (DEFAULT_SCHOOL_ID,),
        ).fetchone()["count"]
        staff_count = conn.execute("SELECT COUNT(*) count FROM staff_members WHERE school_id = ?", (DEFAULT_SCHOOL_ID,)).fetchone()["count"]
        fee_master_count = conn.execute("SELECT COUNT(*) count FROM fee_master WHERE school_id = ?", (DEFAULT_SCHOOL_ID,)).fetchone()["count"]
        user_count = conn.execute("SELECT COUNT(*) count FROM user_accounts WHERE school_id = ?", (DEFAULT_SCHOOL_ID,)).fetchone()["count"]
        backup_count = conn.execute("SELECT COUNT(*) count FROM state_backups").fetchone()["count"]
        village_count = conn.execute("SELECT COUNT(*) count FROM transport_villages WHERE school_id = ?", (DEFAULT_SCHOOL_ID,)).fetchone()["count"]
        school_count = conn.execute("SELECT COUNT(*) count FROM schools WHERE COALESCE(status, '') != 'Disabled'").fetchone()["count"]

    if active_students == 0:
        issues.append({"level": "warning", "module": "setup", "message": "No active student records yet"})
    if staff_count == 0:
        issues.append({"level": "warning", "module": "setup", "message": "No staff records yet"})
    if fee_master_count == 0:
        issues.append({"level": "warning", "module": "setup", "message": "No fee master structure yet"})
    if user_count == 0:
        issues.append({"level": "warning", "module": "security", "message": "No role-based user accounts synced yet"})
    if backup_count == 0:
        issues.append({"level": "warning", "module": "backup", "message": "No backup created yet"})
    if village_count == 0:
        issues.append({"level": "warning", "module": "transport", "message": "No pickup point villages synced yet"})
    if school_count == 0:
        issues.append({"level": "error", "module": "tenant", "message": "No active school tenant found"})

    totals = {
        "errors": sum(1 for issue in issues if issue["level"] == "error"),
        "warnings": sum(1 for issue in issues if issue["level"] == "warning"),
        "issues": len(issues),
    }
    return {"ok": totals["errors"] == 0, "totals": totals, "issues": issues}


def readiness_report():
    validation = validate_database()
    blockers = [issue for issue in validation["issues"] if issue["level"] == "error"]
    warnings = [issue for issue in validation["issues"] if issue["level"] == "warning"]
    return {
        "ready": not blockers,
        "blockers": blockers,
        "warnings": warnings,
        "database": database_label(),
        "schema_version": str(DB_SCHEMA_VERSION),
        "tenant": {
            "mode": "single-school-ready",
            "default_school_id": DEFAULT_SCHOOL_ID,
            "note": "Core tables still run as one ANPS school. Full school_id isolation is the next migration phase.",
        },
    }


def audit_log(limit=100):
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT *
            FROM audit_events
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return [dict(row) for row in rows]


def list_schools():
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT school_id, name, status, plan, created_at, updated_at
            FROM schools
            ORDER BY name COLLATE NOCASE
            """
        ).fetchall()
    return [dict(row) for row in rows]


def upsert_school(payload):
    school_id = normalize_school_id(payload.get("school_id") or payload.get("schoolId") or payload.get("id") or payload.get("name"))
    if not school_id:
        return {"ok": False, "error": "School ID is required"}
    row = {
        "id": school_id,
        "school_id": school_id,
        "name": str(payload.get("name") or payload.get("schoolName") or school_id).strip(),
        "status": str(payload.get("status") or "Active").strip() or "Active",
        "plan": str(payload.get("plan") or "School Tenant").strip() or "School Tenant",
        "created_at": payload.get("created_at") or payload.get("createdAt") or datetime.utcnow().isoformat(timespec="seconds") + "Z",
    }
    with connect() as conn:
        ensure_default_school_row(conn, {"schools": [row], "school_id": school_id})
        conn.execute(
            """
            INSERT INTO audit_events (actor, action, entity_type, entity_id, details)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                str(payload.get("actor") or "super-admin"),
                "School Upsert",
                "school",
                school_id,
                row["name"],
            ),
        )
    return {"ok": True, "school": row, "schools": list_schools()}


def record_audit(action, entity_type="", entity_id="", actor="", details=""):
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO audit_events (actor, action, entity_type, entity_id, details)
            VALUES (?, ?, ?, ?, ?)
            """,
            (actor, action, entity_type, entity_id, details),
        )


def backup_state(reason="manual"):
    state = read_state()
    if state is None:
        return {"ok": False, "error": "No state to backup"}
    raw = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
    with connect() as conn:
        cur = conn.execute("INSERT INTO state_backups (reason, value) VALUES (?, ?)", (reason, raw))
        backup_id = cur.lastrowid
        conn.execute(
            """
            INSERT INTO audit_events (actor, action, entity_type, entity_id, details)
            VALUES (?, ?, ?, ?, ?)
            """,
            ("system", "Backup", "state_backup", str(backup_id), reason),
        )
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = BACKUP_DIR / f"anps-state-{stamp}-{backup_id}.json"
    target.write_text(json.dumps({"state": state, "backup_id": backup_id, "reason": reason}, ensure_ascii=False, indent=2))
    write_disk_backup_bundle(state, reason, force_db=True)
    return {"ok": True, "backup_id": backup_id, "file": str(target), "created_at": datetime.now().isoformat(timespec="seconds")}


def atomic_write_text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(text, encoding="utf-8")
    tmp_path.replace(path)


def state_backup_payload(state, reason):
    state = ensure_state_school(state if isinstance(state, dict) else {})
    finance_sessions = state.get("financeSessions") if isinstance(state.get("financeSessions"), dict) else {}
    fee_master_count = sum(
        len(session.get("feeMaster") or [])
        for session in finance_sessions.values()
        if isinstance(session, dict)
    )
    fee_group_count = sum(
        len(session.get("feeGroups") or [])
        for session in finance_sessions.values()
        if isinstance(session, dict)
    )
    transport_village_fees = state.get("transportVillageFees") if isinstance(state.get("transportVillageFees"), dict) else {}
    transport_fee_row_count = 0
    for row in transport_village_fees.values():
        if not isinstance(row, dict):
            continue
        if any(money(row.get(key)) > 0 for key in ("newStudentFee", "promotedStudentFee", "specialStudentFee")):
            transport_fee_row_count += 1
    return {
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "reason": reason,
        "school_id": school_id_from_state(state),
        "counts": {
            "students": len(state.get("students") or []),
            "staffMembers": len(state.get("staffMembers") or []),
            "fees": len(state.get("fees") or []),
            "feeReceipts": len(state.get("feeReceipts") or state.get("fees") or []),
            "feeMaster": fee_master_count,
            "feeGroups": fee_group_count,
            "customAdmissionClasses": len(state.get("customAdmissionClasses") or []),
            "customAdmissionSections": len(state.get("customAdmissionSections") or []),
            "customSubjects": len(state.get("customSubjects") or []),
            "classSubjectAssignments": len(state.get("classSubjectAssignments") or {}),
            "transportVillages": len(state.get("transportVillages") or []),
            "transportVillageFees": transport_fee_row_count,
            "transportRoutes": len(state.get("transportRoutes") or []),
            "transportRoutePickupPoints": len(state.get("transportRoutePickupPoints") or []),
            "userAccessAccounts": len(state.get("userAccessAccounts") or []),
        },
        "state": state,
    }


def write_sqlite_db_snapshot(target):
    if using_postgres():
        # Postgres backups are handled by pg_dump / volume snapshots on the host.
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_suffix(target.suffix + ".tmp")
    try:
        if tmp_path.exists():
            tmp_path.unlink()
    except OSError:
        pass
    source = sqlite3.connect(DB_PATH, timeout=20)
    dest = sqlite3.connect(tmp_path)
    try:
        source.backup(dest)
    finally:
        dest.close()
        source.close()
    tmp_path.replace(target)
    return True


def file_is_recent(path, minutes):
    if not path.exists():
        return False
    age = datetime.now().timestamp() - path.stat().st_mtime
    return age < max(1, minutes) * 60


def prune_backup_files():
    cutoff = datetime.now().timestamp() - max(1, BACKUP_RETENTION_DAYS) * 24 * 60 * 60
    for root in (BACKUP_DIR / "daily", BACKUP_DIR / "critical", BACKUP_DIR / "latest"):
        if not root.exists():
            continue
        for path in root.rglob("*"):
            if path.is_file() and path.stat().st_mtime < cutoff:
                try:
                    path.unlink()
                except OSError:
                    pass


def write_disk_backup_bundle(state, reason="auto-save", force_db=False):
    if not isinstance(state, dict):
        return {"ok": False, "error": "State is empty"}
    stamp = datetime.now().strftime("%Y%m%d")
    payload = state_backup_payload(state, reason)
    raw = json.dumps(payload, ensure_ascii=False, indent=2)
    written = []
    for target in (
        BACKUP_DIR / "latest" / "anps-state-latest.json",
        BACKUP_DIR / "daily" / f"anps-state-{stamp}.json",
    ):
        atomic_write_text(target, raw)
        written.append(str(target))
    staff_payload = {
        "created_at": payload["created_at"],
        "reason": reason,
        "school_id": payload["school_id"],
        "staffMembers": state.get("staffMembers") or [],
        "staff": state.get("staff") or [],
        "roles": state.get("roles") or [],
        "departments": state.get("departments") or [],
        "designations": state.get("designations") or [],
        "userAccessAccounts": state.get("userAccessAccounts") or [],
    }
    staff_target = BACKUP_DIR / "critical" / f"staff-{stamp}.json"
    atomic_write_text(staff_target, json.dumps(staff_payload, ensure_ascii=False, indent=2))
    written.append(str(staff_target))
    db_target = BACKUP_DIR / "daily" / f"anps-db-{stamp}.db"
    if force_db or not file_is_recent(db_target, DB_BACKUP_MINUTES):
        write_sqlite_db_snapshot(db_target)
        written.append(str(db_target))
    prune_backup_files()
    return {"ok": True, "files": written}


def backup_file_staff_count(path):
    try:
        if path.suffix.lower() == ".json":
            data = json.loads(path.read_text(encoding="utf-8"))
            state = data.get("state") if isinstance(data, dict) and isinstance(data.get("state"), dict) else data
            return len(state.get("staffMembers") or []) if isinstance(state, dict) else 0
        if path.suffix.lower() in {".db", ".sqlite", ".sqlite3"}:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            try:
                row = conn.execute("SELECT COUNT(*) FROM staff_members").fetchone()
                return row[0] if row else 0
            finally:
                conn.close()
    except Exception:
        return 0
    return 0


def list_disk_backups():
    files = []
    for root in (BACKUP_DIR,):
        if not root.exists():
            continue
        for path in root.rglob("*"):
            if not path.is_file() or path.name.endswith(".tmp"):
                continue
            if path.suffix.lower() not in {".json", ".db", ".sqlite", ".sqlite3"}:
                continue
            stat = path.stat()
            files.append({
                "name": path.name,
                "path": str(path),
                "size": stat.st_size,
                "modified_at": datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="seconds"),
                "staff_count": backup_file_staff_count(path),
            })
    files.sort(key=lambda item: item["modified_at"], reverse=True)
    return {
        "backup_dir": str(BACKUP_DIR),
        "data_dir": str(DATA_DIR),
        "db_path": str(DB_PATH),
        "files": files[:200],
    }


def clear_state_backups():
    with connect() as conn:
        deleted_rows = conn.execute("SELECT COUNT(*) FROM state_backups").fetchone()[0]
        conn.execute("DELETE FROM state_backups")
    deleted_files = 0
    for path in BACKUP_DIR.glob("anps-state-*.json"):
        if path.is_file():
            path.unlink()
            deleted_files += 1
    return {"deleted_rows": deleted_rows, "deleted_files": deleted_files}


def fresh_state():
    return {
        "students": [],
        "schools": [default_school()],
        "school_id": DEFAULT_SCHOOL_ID,
        "schoolId": DEFAULT_SCHOOL_ID,
        "attendance": [],
        "fees": [],
        "pipeline": [],
        "messages": [],
        "staff": [],
        "periods": [],
        "routes": [],
        "exams": [],
        "books": [],
        "health": [],
        "events": [],
        "documents": [],
        "certificates": [],
        "hostel": [],
        "meals": [],
        "stock": [],
        "users": [],
        "permissions": [],
        "backups": [],
        "tickets": [],
        "alumni": [],
        "surveys": [],
        "scholarships": [],
        "behaviour": [],
        "assets": [],
        "lessons": [],
        "homework": [],
        "homeworkDoubts": [],
        "substitutions": [],
        "payroll": [],
        "vendors": [],
        "ledger": [],
        "meetings": [],
        "clubs": [],
        "trips": [],
        "alerts": [],
        "notifications": [],
        "compliance": [],
        "elibrary": [],
        "digitalContent": [],
        "devices": [],
        "learningProgress": [],
        "canteenMenu": [],
        "canteenOrders": [],
        "classes": [],
        "sections": [],
        "sessions": [],
        "admissionForms": [],
        "studentPromotions": [],
        "studentFeeStructures": [],
        "mobileAppSettings": {
            "duePopupEnabled": True,
            "dueLockEnabled": True,
            "dueLockDays": 75,
        },
        "feeStructures": [],
        "transportFees": [],
        "transportMonthlyFees": [],
        "teacherAttendance": [],
        "teacherLeaves": [],
        "teacherAdvisories": [],
        "studentComplaints": [],
        "audit": [],
        "role": "Admin",
        "selectedSession": "26-27",
        "settings": {
            "schoolName": "Alfred Nobel Public School",
            "portal": "Enabled",
            "sms": "Enabled",
            "payments": "Enabled",
            "academicYear": "2026-27",
            "language": "English",
        },
        "authUsers": [],
        "roles": [],
        "speedRefreshDone": True,
        "uploadedStudentListSeeded": True,
        "resetReason": "Fresh data entry requested by owner",
        "resetAt": datetime.now().isoformat(timespec="seconds"),
    }


def reset_live_data():
    state = fresh_state()
    raw = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
    with connect() as conn:
        conn.execute("DELETE FROM state_backups")
        conn.execute("DELETE FROM app_state")
        conn.execute(
            "INSERT INTO app_state (key, value, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP)",
            (STATE_KEY, raw),
        )
        sync_state_tables(conn, state)
        conn.execute(
            """
            INSERT INTO audit_events (actor, action, entity_type, entity_id, details)
            VALUES (?, ?, ?, ?, ?)
            """,
            ("system", "Reset", "app_state", STATE_KEY, "Fresh live data state created"),
        )
    deleted_files = 0
    for path in BACKUP_DIR.glob("anps-state-*.json"):
        if path.is_file():
            path.unlink()
            deleted_files += 1
    return {"ok": True, "state": "fresh", "deleted_backup_files": deleted_files}


def origin_allowed(origin):
    if origin == "null":
        return True
    if origin.startswith("http://127.0.0.1:") or origin.startswith("http://localhost:"):
        return True
    if not origin or "*" in ALLOWED_ORIGINS:
        return True
    return origin.rstrip("/") in ALLOWED_ORIGINS


def static_file_allowed(path):
    clean_path = urlparse(path).path or "/"
    if clean_path in ("", "/", "/index.html", "/app.html", "/clear-erp-state.html"):
        return True
    if any(clean_path.lower().startswith(prefix) for prefix in LEGACY_STATIC_PREFIXES):
        return False
    if clean_path not in ALLOWED_STATIC_FILES:
        return False
    requested = Path(clean_path.lstrip("/"))
    name = requested.name
    suffixes = "".join(requested.suffixes[-2:]) if len(requested.suffixes) >= 2 else requested.suffix
    if any(part.startswith(".") for part in requested.parts):
        return False
    if name in SENSITIVE_STATIC_NAMES:
        return False
    if requested.suffix in SENSITIVE_STATIC_SUFFIXES or suffixes in SENSITIVE_STATIC_SUFFIXES:
        return False
    if name.endswith(".json") and name != "school-manifest.webmanifest":
        return False
    return True


def parse_biometric_timestamp(value, fallback_date=""):
    clean = str(value or "").strip()
    if not clean:
        return "", "", None
    formats = (
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d %H:%M:%S",
        "%d-%m-%Y %H:%M:%S",
        "%d/%m/%Y %H:%M:%S",
        "%d.%m.%Y %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%d-%m-%Y %H:%M",
        "%d/%m/%Y %H:%M",
        "%d.%m.%Y %H:%M",
    )
    normalized = clean.replace("Z", "+0000")
    if re.search(r"[+-]\d\d:\d\d$", normalized):
        normalized = normalized[:-3] + normalized[-2:]
    for fmt in formats:
        try:
            dt = datetime.strptime(normalized, fmt)
            return dt.strftime("%d-%m-%Y"), dt.strftime("%H:%M"), dt
        except ValueError:
            continue
    time_match = re.search(r"(\d{1,2}:\d{2})(?::\d{2})?", clean)
    date = format_date_ddmmyyyy(fallback_date) if fallback_date else ""
    return date, time_match.group(1) if time_match else "", None


def format_date_ddmmyyyy(value):
    clean = str(value or "").strip()
    if not clean:
        return ""
    for fmt in ("%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y", "%Y-%m-%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(clean, fmt).strftime("%d-%m-%Y")
        except ValueError:
            continue
    return clean


def staff_lookup_maps(state):
    by_staff_id = {}
    by_biometric_id = {}
    by_name = {}
    for staff in state.get("staffMembers", []) or state.get("staff", []) or []:
        if not isinstance(staff, dict):
            continue
        staff_id = str(staff.get("staffId") or staff.get("id") or staff.get("staff_id") or "").strip().lower()
        biometric_id = str(staff.get("biometricId") or staff.get("biometricUserId") or "").strip().lower()
        name = str(staff.get("name") or staff.get("staffName") or "").strip().lower()
        if staff_id:
            by_staff_id[staff_id] = staff
        if biometric_id:
            by_biometric_id[biometric_id] = staff
        if name:
            by_name[name] = staff
    return by_staff_id, by_biometric_id, by_name


def find_staff_for_biometric_punch(state, punch):
    by_staff_id, by_biometric_id, by_name = staff_lookup_maps(state)
    staff_id = str(punch.get("staffId") or punch.get("staff_id") or "").strip().lower()
    biometric_id = str(
        punch.get("biometricId")
        or punch.get("biometricUserId")
        or punch.get("userId")
        or punch.get("userNo")
        or punch.get("enrollId")
        or ""
    ).strip().lower()
    name = str(punch.get("staffName") or punch.get("name") or "").strip().lower()
    return by_staff_id.get(staff_id) or by_biometric_id.get(biometric_id) or by_name.get(name) or {}


def merge_staff_biometric_punches(state, payload):
    if not isinstance(state, dict):
        state = {}
    punches = payload.get("punches") if isinstance(payload, dict) else []
    if isinstance(punches, dict):
        punches = [punches]
    if not isinstance(punches, list):
        raise ValueError("punches must be a list")
    device = payload.get("device") if isinstance(payload.get("device"), dict) else {}
    device_id = str(device.get("id") or device.get("deviceId") or device.get("ip") or payload.get("deviceId") or "").strip()
    device_model = str(device.get("model") or payload.get("deviceModel") or "").strip()
    if device:
        state["staffBiometricDevice"] = {
            **(state.get("staffBiometricDevice") if isinstance(state.get("staffBiometricDevice"), dict) else {}),
            "device": device.get("ip") or device_id,
            "port": str(device.get("port") or ""),
            "model": device_model,
            "note": device.get("note") or "TeamOffice biometric",
            "source": "Biometric Bridge",
            "lastSyncAt": datetime.now().isoformat(timespec="seconds"),
        }
    records = state.get("staffAttendanceRecords")
    if not isinstance(records, list):
        records = []
        state["staffAttendanceRecords"] = records
    by_key = {}
    for index, record in enumerate(records):
        if not isinstance(record, dict):
            continue
        key = (
            str(record.get("date") or "").strip(),
            str(record.get("staffId") or record.get("biometricId") or "").strip().lower(),
        )
        if key[0] and key[1]:
            by_key[key] = index
    imported = 0
    ignored = 0
    now = datetime.now().isoformat(timespec="seconds")
    for punch in punches:
        if not isinstance(punch, dict):
            ignored += 1
            continue
        raw_date = punch.get("date") or punch.get("attendanceDate") or ""
        raw_time = punch.get("time") or punch.get("punchTime") or punch.get("inTime") or punch.get("timestamp") or ""
        date, time_text, parsed_dt = parse_biometric_timestamp(raw_time, raw_date)
        date = date or format_date_ddmmyyyy(raw_date)
        if not time_text and punch.get("inTime"):
            time_text = str(punch.get("inTime") or "").strip()
        biometric_id = str(
            punch.get("biometricId")
            or punch.get("biometricUserId")
            or punch.get("userId")
            or punch.get("userNo")
            or punch.get("enrollId")
            or ""
        ).strip()
        staff = find_staff_for_biometric_punch(state, punch)
        staff_id = str(staff.get("staffId") or punch.get("staffId") or punch.get("staff_id") or biometric_id).strip()
        staff_name = str(staff.get("name") or punch.get("staffName") or punch.get("name") or "").strip()
        if not date or not (staff_id or staff_name or biometric_id):
            ignored += 1
            continue
        key = (date, str(staff_id or biometric_id).lower())
        base = {
            "id": f"bio-{date.replace('-', '')}-{re.sub(r'[^A-Za-z0-9]+', '', staff_id or biometric_id)}",
            "date": date,
            "staffId": staff.get("staffId") or staff_id,
            "biometricId": biometric_id,
            "staffName": staff_name,
            "department": staff.get("department") or punch.get("department") or "",
            "designation": staff.get("designation") or punch.get("designation") or "",
            "deviceId": device_id or str(punch.get("deviceId") or ""),
            "deviceModel": device_model,
            "source": "Biometric Bridge",
            "updatedAt": now,
            "rawPunch": punch,
        }
        index = by_key.get(key)
        if index is None:
            record = {**base, "inTime": time_text, "outTime": punch.get("outTime") or "", "status": punch.get("status") or ""}
            records.insert(0, record)
            by_key[key] = 0
            by_key = {item_key: item_index + 1 for item_key, item_index in by_key.items() if item_key != key}
            by_key[key] = 0
        else:
            record = records[index]
            record.update({key_name: value for key_name, value in base.items() if value not in ("", None)})
            current_in = str(record.get("inTime") or "").strip()
            current_out = str(record.get("outTime") or "").strip()
            if time_text:
                if not current_in or time_text < current_in:
                    record["inTime"] = time_text
                if not current_out or time_text > current_out:
                    record["outTime"] = time_text
            if punch.get("outTime"):
                record["outTime"] = str(punch.get("outTime") or "").strip()
            if punch.get("status"):
                record["status"] = punch.get("status")
        imported += 1
    return {"state": state, "imported": imported, "ignored": ignored}


def clear_staff_attendance_records(state, date_text=""):
    if not isinstance(state, dict):
        state = {}
    records = state.get("staffAttendanceRecords")
    if not isinstance(records, list):
        state["staffAttendanceRecords"] = []
        return {"state": state, "removed": 0, "remaining": 0}
    clean_date = format_date_ddmmyyyy(date_text) if date_text else ""
    if clean_date:
        remaining = [
            record for record in records
            if not isinstance(record, dict) or str(record.get("date") or "").strip() != clean_date
        ]
    else:
        remaining = []
    removed = len(records) - len(remaining)
    state["staffAttendanceRecords"] = remaining
    state["staffAttendanceClearedAt"] = datetime.now().isoformat(timespec="seconds")
    return {"state": state, "removed": removed, "remaining": len(remaining), "date": clean_date}


class BoundedThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, request_handler_class):
        self._request_slots = threading.BoundedSemaphore(MAX_REQUEST_WORKERS)
        super().__init__(server_address, request_handler_class)

    def process_request(self, request, client_address):
        self._request_slots.acquire()
        try:
            super().process_request(request, client_address)
        except Exception:
            self._request_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._request_slots.release()


class SchoolERPHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def end_headers(self):
        parsed = urlparse(self.path)
        request_path = parsed.path
        versioned_asset = request_path.endswith((".js", ".css")) and "v=" in (parsed.query or "")
        if versioned_asset:
            self.send_header("Cache-Control", "public, max-age=31536000, immutable")
        elif request_path.endswith((".png", ".jpg", ".jpeg", ".webp", ".svg", ".ico", ".gif", ".woff", ".woff2")):
            self.send_header("Cache-Control", "public, max-age=86400")
        elif request_path in ("", "/", "/index.html", "/clear-erp-state.html", "/school-service-worker.js") or request_path.endswith((".html", ".js", ".css")):
            self.send_header("Cache-Control", "public, max-age=60, stale-while-revalidate=86400")
        origin = self.headers.get("Origin", "")
        if origin and origin_allowed(origin):
            self.send_header("Access-Control-Allow-Origin", origin)
        elif "*" in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Biometric-Bridge-Token")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.send_header("Permissions-Policy", "camera=(), microphone=(self), geolocation=(), payment=()")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: blob:; "
            "connect-src 'self' http://127.0.0.1:* http://localhost:*; "
            "worker-src 'self'; manifest-src 'self'; base-uri 'self'; frame-ancestors 'self'",
        )
        super().end_headers()

    def do_OPTIONS(self):
        origin = self.headers.get("Origin", "")
        if origin and not origin_allowed(origin):
            self.send_response(403)
            self.end_headers()
            return
        self.send_response(204)
        self.end_headers()

    def authorized(self, write=False):
        origin = self.headers.get("Origin", "")
        if write and origin and not origin_allowed(origin):
            self.json_response({"ok": False, "error": "Origin not allowed"}, status=403)
            return False
        header = self.headers.get("Authorization", "")
        token = header.replace("Bearer ", "", 1).strip()
        if get_session_user(token):
            return True
        self.json_response({"ok": False, "error": "Unauthorized"}, status=401)
        return False

    def biometric_bridge_authorized(self):
        supplied = self.headers.get("X-Biometric-Bridge-Token", "").strip()
        if BIOMETRIC_BRIDGE_TOKEN and supplied and hmac.compare_digest(supplied, BIOMETRIC_BRIDGE_TOKEN):
            return True
        return self.authorized(write=True)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path in ("", "/", "/index.html", "/app.html"):
            self.send_response(302)
            self.send_header("Location", "/anps-erp.html#dashboard")
            self.end_headers()
            return
        if path == "/clear-erp-state.html":
            self.send_response(302)
            self.send_header("Location", "/anps-erp.html?resetLocal=1&v=fresh-server&open=dashboard")
            self.end_headers()
            return
        if path == "/api/health":
            return self.json_response(summary())
        if path == "/api/version":
            return self.json_response({"name": "ANPS School ERP", "version": "1.1.1"})
        if path == "/api/summary":
            return self.json_response(summary())
        if path == "/api/smart-bus/config":
            if not self.authorized():
                return
            return self.json_response({"ok": True, **smart_bus_config()})
        if path == "/api/smart-bus/student-url":
            if not self.authorized():
                return
            return self.json_response(smart_bus_student_url_response(parse_qs(parsed.query)))
        if path == "/api/smart-bus/driver-url":
            if not self.authorized():
                return
            return self.json_response(smart_bus_driver_url_response(parse_qs(parsed.query)))
        if path == "/api/payments/icici/callback":
            params = {key: values[-1] for key, values in parse_qs(parsed.query).items()}
            return self.json_response({
                "ok": True,
                "provider": "ICICI",
                "received": params,
                "message": "ICICI callback endpoint is reachable. Final success/failure mapping requires the ICICI response document.",
            })
        if path == "/api/schema":
            if not self.authorized():
                return
            return self.json_response({
                "ok": True,
                "schema_version": str(DB_SCHEMA_VERSION),
                "tables": schema_tables(),
                "tenant": {
                    "mode": "single-school-ready",
                    "default_school_id": DEFAULT_SCHOOL_ID,
                    "schools_table": "schools",
                },
            })
        if path == "/api/validate-state":
            if not self.authorized():
                return
            return self.json_response({"ok": True, "validation": validate_database()})
        if path == "/api/readiness":
            if not self.authorized():
                return
            return self.json_response({"ok": True, "readiness": readiness_report()})
        if path == "/api/integration/bsfv/monitor":
            if not self.authorized():
                return
            with connect() as conn:
                return self.json_response(
                    {"ok": True, "integration": pilot_metrics(conn)}
                )
        if path == "/api/audit-log":
            if not self.authorized():
                return
            return self.json_response({"ok": True, "logs": audit_log()})
        if path == "/api/session":
            if not self.authorized():
                return
            token = self.headers.get("Authorization", "").replace("Bearer ", "", 1).strip()
            return self.json_response({"ok": True, "user": get_session_user(token) or {}})
        if path == "/api/schools":
            if not self.authorized():
                return
            return self.json_response({"ok": True, "schools": list_schools(), "default_school_id": DEFAULT_SCHOOL_ID})
        if path == "/api/module/students":
            if not self.authorized():
                return
            return self.json_response({"ok": True, **list_students(query_params(self.path))})
        if path == "/api/module/fees":
            if not self.authorized():
                return
            return self.json_response({"ok": True, **list_fee_receipts(query_params(self.path))})
        if path == "/api/module/transport-students":
            if not self.authorized():
                return
            return self.json_response({"ok": True, **list_transport_students(query_params(self.path))})
        if path == "/api/module/staff":
            if not self.authorized():
                return
            return self.json_response({"ok": True, **list_staff(query_params(self.path))})
        if path == "/api/module/report-summary":
            if not self.authorized():
                return
            return self.json_response({"ok": True, "summary": module_report(query_params(self.path))})
        if path == "/api/mobile/workspace":
            if not self.authorized():
                return
            token = self.headers.get("Authorization", "").replace("Bearer ", "", 1).strip()
            user = get_session_user(token) or {}
            record = read_state_record()
            return self.json_response({
                "ok": True,
                "updated_at": record.get("updated_at") if record else None,
                "state": mobile_workspace_state(record.get("state") if record else {}, user),
            }, compress=True)
        if path == "/api/school-chats":
            if not self.authorized():
                return
            if _request_user_is_student(self):
                self.json_response({"ok": False, "error": "Students can open only their own chat."}, status=403)
                return
            since = str((parse_qs(parsed.query).get("since") or [""])[-1] or "")
            return self.json_response(read_school_chats_feed(since))
        if path == "/api/state":
            if not self.authorized():
                return
            if _request_user_is_student(self):
                self.json_response({"ok": False, "error": "Students can open only their own chat."}, status=403)
                return
            record = read_state_record()
            return self.json_response({
                "state": record["state"] if record else None,
                "updated_at": record["updated_at"] if record else None,
            }, compress=True)
        if path == "/api/students":
            if not self.authorized():
                return
            return self.json_response({"students": table_rows("students")})
        if path == "/api/admissions":
            if not self.authorized():
                return
            return self.json_response({"admissions": table_rows("admission_forms")})
        if path == "/api/fees":
            if not self.authorized():
                return
            return self.json_response({"fees": table_rows("fee_receipts")})
        if path == "/api/export-state":
            if not self.authorized():
                return
            state = read_state() or {}
            raw = json.dumps(state, ensure_ascii=False, indent=2).encode("utf-8")
            file_name = f"anps-state-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Disposition", f"attachment; filename={file_name}")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if path == "/api/backup-status":
            if not self.authorized():
                return
            return self.json_response({"ok": True, **list_disk_backups()})
        if path.startswith("/api/table/"):
            if not self.authorized():
                return
            table = path.rsplit("/", 1)[-1]
            return self.json_response({"rows": table_rows(table)})
        if not static_file_allowed(path):
            self.send_error(403, "Protected file")
            return
        return super().do_GET()

    def do_HEAD(self):
        path = urlparse(self.path).path
        if path in ("", "/", "/index.html", "/app.html", "/clear-erp-state.html"):
            self.send_response(302)
            self.send_header("Location", "/anps-erp.html#dashboard")
            self.end_headers()
            return
        if path.startswith("/api/"):
            self.send_error(405, "HEAD not supported for API")
            return
        if not static_file_allowed(path):
            self.send_error(403, "Protected file")
            return
        return super().do_HEAD()

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/api/login":
            return self.login_request()
        if path == "/api/payments/icici/callback":
            return self.icici_payment_callback_request()
        if path == "/api/staff-biometric/punches":
            return self.staff_biometric_punch_request()
        if not self.authorized(write=True):
            return
        if path == "/api/backup":
            return self.json_response(backup_state("manual"))
        if path == "/api/staff-attendance/clear":
            return self.clear_staff_attendance_request()
        if path == "/api/clear-backups":
            return self.json_response({"ok": True, **clear_state_backups()})
        if path == "/api/reset-data":
            return self.json_response(reset_live_data())
        if path == "/api/logout":
            token = self.headers.get("Authorization", "").replace("Bearer ", "", 1).strip()
            remove_session_token(token)
            return self.json_response({"ok": True})
        if path == "/api/schools":
            return self.school_upsert_request()
        if path == "/api/whatsapp/send":
            return self.whatsapp_send_request()
        if path == "/api/mobile/push-token":
            return self.mobile_push_token_request()
        if path == "/api/mobile/fee-payment":
            return self.mobile_fee_payment_request()
        if path == "/api/mobile/academic-complaint":
            return self.academic_complaint_request()
        if path == "/api/mobile/homework":
            return self.mobile_homework_request()
        if path == "/api/mobile/entry":
            return self.mobile_entry_request()
        if path == "/api/fees/collect":
            return self.office_fee_collect_request()
        if path == "/api/notifications/notice":
            return self.notice_push_request()
        if path == "/api/notifications/homework":
            return self.homework_push_request()
        if path == "/api/notifications/homework-doubt":
            return self.homework_doubt_push_request()
        if path == "/api/notifications/homework-doubt-reply":
            return self.homework_doubt_reply_push_request()
        if path == "/api/notifications/birthday":
            return self.birthday_push_request()
        if path == "/api/notifications/fee-reminder":
            return self.fee_reminder_push_request()
        if path == "/api/notifications/teacher-advisory":
            return self.teacher_advisory_push_request()
        if path == "/api/payments/icici/create":
            return self.icici_payment_create_request()
        if path == "/api/smart-bus/sync-master-data":
            return self.smart_bus_sync_request()
        self.save_state_request()

    def do_PUT(self):
        if not self.authorized(write=True):
            return
        self.save_state_request()

    def save_state_request(self):
        path = urlparse(self.path).path
        if path != "/api/state":
            self.send_error(404)
            return
        if _request_user_is_student(self):
            self.json_response({"ok": False, "error": "Students can open only their own chat."}, status=403)
            return
        length = int(self.headers.get("Content-Length") or "0")
        if length > MAX_BODY:
            self.send_error(413, "Request body too large")
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            state = payload.get("state", payload)
            if not isinstance(state, dict):
                raise ValueError("state must be an object")
            base_updated_at = payload.get("base_updated_at") or payload.get("baseUpdatedAt")
            current_record = read_state_record()
            if current_record and current_record.get("updated_at") and not _anps_same_updated_at(base_updated_at, current_record.get("updated_at")):
                state = merge_state_without_losing_receipts(current_record.get("state") or {}, state)
                return self.json_response({
                    "ok": False,
                    "error": "state_conflict",
                    "updated_at": current_record.get("updated_at"),
                    "state": state,
                }, status=409)
            previous_chats = []
            if current_record and isinstance(current_record.get("state"), dict):
                previous_chats = current_record["state"].get("schoolChats") or []
            if current_record and current_record.get("state"):
                state = merge_state_without_losing_receipts(current_record.get("state") or {}, state)
            updated_at = write_state(state)
            if current_record:
                notify_new_school_chat_replies(previous_chats, state.get("schoolChats") or [])
            self.json_response({"ok": True, "updated_at": updated_at, "state": state})
        except Exception as exc:
            self.json_response({"ok": False, "error": str(exc)}, status=400)

    def clear_staff_attendance_request(self):
        length = int(self.headers.get("Content-Length") or "0")
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}") if length else {}
            date_text = str(payload.get("date") or "").strip() if isinstance(payload, dict) else ""
            record = read_state_record() or {"state": {}}
            result = clear_staff_attendance_records(record.get("state") or {}, date_text)
            updated_at = write_state(result["state"])
            self.json_response({
                "ok": True,
                "updated_at": updated_at,
                "removed": result["removed"],
                "remaining": result["remaining"],
                "date": result.get("date") or "",
                "state": result["state"],
            })
        except Exception as exc:
            self.json_response({"ok": False, "error": str(exc)}, status=400)

    def staff_biometric_punch_request(self):
        if not self.biometric_bridge_authorized():
            return
        length = int(self.headers.get("Content-Length") or "0")
        if length > MAX_BODY:
            self.send_error(413, "Request body too large")
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            record = read_state_record() or {"state": {}}
            state = record.get("state") or {}
            result = merge_staff_biometric_punches(state, payload)
            updated_at = write_state(result["state"])
            return self.json_response({
                "ok": True,
                "imported": result["imported"],
                "ignored": result["ignored"],
                "updated_at": updated_at,
                "staffAttendanceRecords": len(result["state"].get("staffAttendanceRecords") or []),
            })
        except Exception as exc:
            self.json_response({"ok": False, "error": str(exc)}, status=400)

    def academic_complaint_request(self):
        length = int(self.headers.get("Content-Length") or "0")
        if length > 20000:
            self.send_error(413, "Request body too large")
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            token = self.headers.get("Authorization", "").replace("Bearer ", "", 1).strip()
            user = get_session_user(token) or {}
            if str(user.get("role_name") or "").strip().lower() != "student":
                raise ValueError("Student login required")
            result = append_student_academic_complaint(
                user.get("username") or "",
                payload.get("type") or payload.get("category") or "",
                payload.get("note") or payload.get("details") or "",
                payload.get("teacherId") or "",
            )
            self.json_response(result)
        except Exception as exc:
            self.json_response({"ok": False, "error": str(exc)}, status=400)

    def mobile_entry_request(self):
        length = int(self.headers.get("Content-Length") or "0")
        if length > MAX_BODY:
            self.send_error(413, "Request body too large")
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            if not isinstance(payload, dict):
                raise ValueError("Entry is required")
            token = self.headers.get("Authorization", "").replace("Bearer ", "", 1).strip()
            user = get_session_user(token) or {}
            if not user.get("username"):
                raise ValueError("Login required")
            result = save_mobile_entry(
                user,
                payload.get("collection") or "",
                payload.get("mode") or "",
                payload.get("entry") if isinstance(payload.get("entry"), dict) else {},
            )
            self.json_response(result)
        except Exception as exc:
            self.json_response({"ok": False, "error": str(exc)}, status=400)

    def mobile_homework_request(self):
        length = int(self.headers.get("Content-Length") or "0")
        if length > MAX_BODY:
            self.send_error(413, "Request body too large")
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            if not isinstance(payload, dict):
                raise ValueError("Homework is required")
            token = self.headers.get("Authorization", "").replace("Bearer ", "", 1).strip()
            user = get_session_user(token) or {}
            role = str(user.get("role_name") or "").strip().lower()
            if not user.get("username") or not role or role == "student":
                raise ValueError("Teacher login required")
            result = append_mobile_homework(
                user.get("username") or "",
                user.get("full_name") or "",
                payload.get("className") or "",
                payload.get("subject") or "",
                payload.get("text") or payload.get("homework") or "",
                payload.get("due") or "",
                payload.get("attachment"),
            )
            homework = result.get("homework") or {}
            self.json_response(result)
        except Exception as exc:
            self.json_response({"ok": False, "error": str(exc)}, status=400)
            return
        try:
            threading.Thread(
                target=send_homework_push,
                args=({"homework": homework},),
                daemon=True,
            ).start()
        except Exception:
            pass

    def mobile_fee_payment_request(self):
        length = int(self.headers.get("Content-Length") or "0")
        if length > MAX_BODY:
            self.send_error(413, "Request body too large")
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            admission_no = str(payload.get("admissionNo") or payload.get("admission_no") or "").strip()
            payment = payload.get("payment") or {}
            if not admission_no or not isinstance(payment, dict):
                raise ValueError("admissionNo and payment are required")
            record = read_state_record() or {"state": {}}
            state = record.get("state") or {}
            session = str(
                payload.get("session")
                or state.get("activeSession")
                or state.get("selectedSession")
                or state.get("settings", {}).get("academicYear")
                or "2026-27"
            )
            student = find_student_by_admission(state, admission_no)
            if not student:
                raise ValueError("Student not found in ERP data")
            canonical_admission = str(student.get("admissionNo") or student.get("id") or admission_no).strip()
            deleted_receipts = deleted_payment_receipt_map(state.get("deletedPaymentReceipts") or {})
            state["collectedPayments"] = state.get("collectedPayments") if isinstance(state.get("collectedPayments"), dict) else {}
            state["collectedPayments"].setdefault(session, {})
            existing_key = next(
                (
                    key
                    for key in state["collectedPayments"][session].keys()
                    if normalize_admission_no(key) == normalize_admission_no(canonical_admission)
                ),
                canonical_admission,
            )
            state["collectedPayments"][session].setdefault(existing_key, [])
            payment = dict(payment)
            payment["id"] = payment.get("id") or f"PAY-{int(datetime.now().timestamp() * 1000)}"
            receipt = str(payment.get("receipt") or "").strip()
            state["collectedPayments"][session][existing_key] = live_payment_list(
                state["collectedPayments"][session].get(existing_key, []),
                deleted_receipts,
                session,
                existing_key,
            )
            if receipt and is_deleted_payment_receipt(deleted_receipts, session, existing_key, receipt):
                updated_at = write_state(state)
                return self.json_response({
                    "ok": True,
                    "ignored": True,
                    "reason": "receipt_deleted",
                    "updated_at": updated_at,
                    "payment": payment,
                    "state": state,
                })
            owner = payment_receipt_owner(state, session, receipt)
            if not receipt or (owner and normalize_admission_no(owner) != normalize_admission_no(existing_key)):
                receipt = next_receipt_no_for_state(state, session, deleted_receipts)
                payment["receipt"] = receipt
            payments = [
                row
                for row in state["collectedPayments"][session].get(existing_key, [])
                if str((row or {}).get("id") or "") != str(payment["id"])
                and str((row or {}).get("receipt") or "").strip().lower() != receipt.lower()
            ]
            payments.insert(0, payment)
            state["collectedPayments"][session][existing_key] = payments
            updated_at = write_state(state)
            self.json_response({"ok": True, "updated_at": updated_at, "payment": payment, "state": state})
        except Exception as exc:
            self.json_response({"ok": False, "error": str(exc)}, status=400)

    def office_fee_collect_request(self):
        if not FEE_APPEND_API_ENABLED:
            return self.json_response(
                {"ok": False, "error": "fee_append_api_disabled", "fee_append_api": False},
                status=404,
            )
        length = int(self.headers.get("Content-Length") or "0")
        if length > MAX_BODY:
            self.send_error(413, "Request body too large")
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            admission_no = str(payload.get("admissionNo") or payload.get("admission_no") or "").strip()
            payment = payload.get("payment") or {}
            if not admission_no or not isinstance(payment, dict):
                raise ValueError("admissionNo and payment are required")
            result = append_office_fee_payment(
                admission_no,
                payment,
                session=payload.get("session") or "",
                replace_receipt=payload.get("replaceReceipt") or payload.get("replace_receipt") or "",
                replace_payment_id=payload.get("replacePaymentId") or payload.get("replace_payment_id") or "",
            )
            self.json_response(result)
        except RuntimeError as exc:
            self.json_response({"ok": False, "error": str(exc), "fee_append_api": FEE_APPEND_API_ENABLED}, status=404)
        except Exception as exc:
            self.json_response({"ok": False, "error": str(exc)}, status=400)

    def login_request(self):
        length = int(self.headers.get("Content-Length") or "0")
        if length > MAX_BODY:
            self.send_error(413, "Request body too large")
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            user = verify_login(payload.get("username"), payload.get("password"))
            if not user:
                return self.json_response({"ok": False, "error": "Invalid login"}, status=401)
            record_audit("Login", "user", user.get("username") or "", user.get("username") or "", user.get("role_name") or "")
            self.json_response({"ok": True, "token": create_session_token(user), "user": user})
        except Exception as exc:
            self.json_response({"ok": False, "error": str(exc)}, status=400)

    def whatsapp_send_request(self):
        length = int(self.headers.get("Content-Length") or "0")
        if length > MAX_BODY:
            self.send_error(413, "Request body too large")
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            result = send_whatsapp_template(payload)
            status = 200 if result.get("ok") else 400
            self.json_response(result, status=status)
        except Exception as exc:
            self.json_response({"ok": False, "error": str(exc)}, status=400)

    def mobile_push_token_request(self):
        length = int(self.headers.get("Content-Length") or "0")
        if length > MAX_BODY:
            self.send_error(413, "Request body too large")
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            token = self.headers.get("Authorization", "").replace("Bearer ", "", 1).strip()
            result = upsert_mobile_push_token(payload, get_session_user(token) or {})
            self.json_response(result, status=200 if result.get("ok") else 400)
        except Exception as exc:
            self.json_response({"ok": False, "error": str(exc)}, status=400)

    def notice_push_request(self):
        length = int(self.headers.get("Content-Length") or "0")
        if length > MAX_BODY:
            self.send_error(413, "Request body too large")
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            result = send_notice_push(payload)
            self.json_response(result, status=200 if result.get("ok") or not result.get("configured") else 400)
        except Exception as exc:
            self.json_response({"ok": False, "error": str(exc)}, status=400)

    def homework_push_request(self):
        length = int(self.headers.get("Content-Length") or "0")
        if length > MAX_BODY:
            self.send_error(413, "Request body too large")
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            result = send_homework_push(payload)
            self.json_response(result, status=200 if result.get("ok") or not result.get("configured") else 400)
        except Exception as exc:
            self.json_response({"ok": False, "error": str(exc)}, status=400)

    def homework_doubt_push_request(self):
        length = int(self.headers.get("Content-Length") or "0")
        if length > MAX_BODY:
            self.send_error(413, "Request body too large")
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            result = send_homework_doubt_push(payload)
            self.json_response(result, status=200 if result.get("ok") or not result.get("configured") else 400)
        except Exception as exc:
            self.json_response({"ok": False, "error": str(exc)}, status=400)

    def homework_doubt_reply_push_request(self):
        length = int(self.headers.get("Content-Length") or "0")
        if length > MAX_BODY:
            self.send_error(413, "Request body too large")
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            result = send_homework_doubt_reply_push(payload)
            self.json_response(result, status=200 if result.get("ok") or not result.get("configured") else 400)
        except Exception as exc:
            self.json_response({"ok": False, "error": str(exc)}, status=400)

    def birthday_push_request(self):
        length = int(self.headers.get("Content-Length") or "0")
        if length > MAX_BODY:
            self.send_error(413, "Request body too large")
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            token = self.headers.get("Authorization", "").replace("Bearer ", "", 1).strip()
            result = send_birthday_push(payload, get_session_user(token) or {})
            self.json_response(result, status=200 if result.get("ok") or not result.get("configured") else 400)
        except Exception as exc:
            self.json_response({"ok": False, "error": str(exc)}, status=400)

    def fee_reminder_push_request(self):
        length = int(self.headers.get("Content-Length") or "0")
        if length > MAX_BODY:
            self.send_error(413, "Request body too large")
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            result = send_individual_fee_reminder_push(payload)
            self.json_response(result, status=200 if result.get("ok") or not result.get("configured") else 400)
        except Exception as exc:
            self.json_response({"ok": False, "error": str(exc)}, status=400)

    def teacher_advisory_push_request(self):
        length = int(self.headers.get("Content-Length") or "0")
        if length > MAX_BODY:
            self.send_error(413, "Request body too large")
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            result = send_teacher_advisory_push(payload)
            self.json_response(result, status=200 if result.get("ok") or not result.get("configured") else 400)
        except Exception as exc:
            self.json_response({"ok": False, "error": str(exc)}, status=400)

    def icici_payment_create_request(self):
        length = int(self.headers.get("Content-Length") or "0")
        if length > MAX_BODY:
            self.send_error(413, "Request body too large")
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            token = self.headers.get("Authorization", "").replace("Bearer ", "", 1).strip()
            result = create_icici_payment_order(payload, get_session_user(token) or {})
            self.json_response(result, status=200 if result.get("ok") else 400)
        except Exception as exc:
            self.json_response({"ok": False, "error": str(exc)}, status=400)

    def icici_payment_callback_request(self):
        length = int(self.headers.get("Content-Length") or "0")
        if length > MAX_BODY:
            self.send_error(413, "Request body too large")
            return
        try:
            raw = self.rfile.read(length).decode("utf-8") if length else ""
            try:
                payload = json.loads(raw or "{}")
            except json.JSONDecodeError:
                payload = {key: values[-1] for key, values in parse_qs(raw).items()}
            self.json_response({
                "ok": True,
                "provider": "ICICI",
                "received": payload,
                "message": "ICICI callback received. Final receipt auto-posting requires the ICICI response document.",
            })
        except Exception as exc:
            self.json_response({"ok": False, "error": str(exc)}, status=400)

    def smart_bus_sync_request(self):
        result = sync_smart_bus_master_data()
        self.json_response(result, status=200 if result.get("ok") else 400)

    def school_upsert_request(self):
        length = int(self.headers.get("Content-Length") or "0")
        if length > MAX_BODY:
            self.send_error(413, "Request body too large")
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            result = upsert_school(payload)
            self.json_response(result, status=200 if result.get("ok") else 400)
        except Exception as exc:
            self.json_response({"ok": False, "error": str(exc)}, status=400)

    def json_response(self, payload, status=200, compress=False):
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        encoding = ""
        if compress and "gzip" in (self.headers.get("Accept-Encoding") or "").lower():
            raw = gzip.compress(raw, compresslevel=6)
            encoding = "gzip"
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        if encoding:
            self.send_header("Content-Encoding", encoding)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Vary", "Accept-Encoding")
        self.end_headers()
        self.wfile.write(raw)


def main():
    init_db()
    integration_config = IntegrationConfig.from_env()
    if integration_config.enabled:
        dispatcher_stop_event = threading.Event()
        threading.Thread(
            target=dispatcher_loop,
            args=(dispatcher_stop_event, connect),
            name="anps-bsfv-dispatcher",
            daemon=True,
        ).start()
    server = BoundedThreadingHTTPServer((HOST, PORT), SchoolERPHandler)
    print(f"School ERP backend running at http://{HOST}:{PORT}/")
    print(f"Database: {database_label()} (engine={'postgres' if using_postgres() else 'sqlite'})")
    server.serve_forever()


import anps_save_guard
anps_save_guard.install(globals())
if __name__ == "__main__":
    main()
