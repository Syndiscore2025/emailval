"""
Universal Email Validator Flask Application
Production-grade email validation API with file upload support
"""
from flask import Flask, request, jsonify, render_template, redirect, session, has_request_context
from flask_cors import CORS
from werkzeug.utils import secure_filename
import os
from typing import Dict, Any, List, Optional
import hmac
import hashlib
import json
import time
from urllib.parse import urlparse
import urllib.request
import urllib.error
from uuid import uuid4
from datetime import timedelta

# Optional: Flasgger for interactive API documentation
try:
    from flasgger import Swagger
    FLASGGER_AVAILABLE = True
except ImportError:  # pragma: no cover - optional dependency
    Swagger = None  # type: ignore
    FLASGGER_AVAILABLE = False

from modules.syntax_check import validate_syntax
from modules.domain_check import validate_domain
from modules.type_check import validate_type, is_high_risk_role
from modules.smtp_check import validate_smtp
from concurrent.futures import ThreadPoolExecutor
from modules.smtp_check_async import (
    validate_smtp_batch,
    validate_smtp_batch_with_progress,
    check_catchall_for_domains,
    smtp_port_reachable,
)
from modules.file_parser import parse_file
from modules.utils import normalize_email, create_validation_result, calculate_deliverability_score, get_deliverability_rating
from modules.email_tracker import get_tracker, classify_email_status
from modules.job_tracker import get_job_tracker, JobTracker
from modules.api_auth import require_api_key, get_key_manager, resolve_request_key
from modules.crm_adapter import (
    parse_crm_request,
    build_crm_response,
    build_segregated_crm_response,
    build_contract_metadata,
    segregate_validation_results,
    get_crm_event_type,
    validate_crm_vendor,
    INTEGRATION_CONTRACT_VERSION,
)
from modules.crm_config import get_crm_config_manager, has_configured_encryption_key
from modules.lead_manager import get_lead_manager
from modules.s3_delivery import S3Delivery, S3DeliveryError
from modules.reporting import generate_csv_report, generate_excel_report, generate_pdf_report
from modules.admin_auth import (
    ADMIN_CREDS_FILE,
    authenticate_admin,
    create_admin_session,
    destroy_admin_session,
    is_admin_logged_in,
    require_admin_login,
    require_admin_api,
    change_admin_password,
)
from modules.obvious_invalid import is_obviously_invalid
from modules.logger import init_logger, get_logger, PerformanceTimer
from modules.backup_manager import get_backup_manager
from modules.n8n_integration import n8n_bp
from modules.webhook_log_manager import get_webhook_log_manager
from modules.external_kpi import (
    build_external_kpi_payload,
    build_kpi_summary,
    external_kpi_configured,
    external_kpi_enabled,
    get_external_kpi_api_key,
    get_external_kpi_app_slug,
    get_external_kpi_auth_header,
    get_external_kpi_event_url,
    normalize_kpi_range,
)
from modules.outbound_delivery_worker import dispatch_outbound_delivery, get_outbound_delivery_worker
from modules.runtime_state_backend import get_runtime_state_backend, get_runtime_state_database_url
from modules.validation_worker import dispatch_validation_job, get_validation_worker

app = Flask(__name__)

# Register n8n integration blueprint
app.register_blueprint(n8n_bp)

# Initialize structured logging
logger = init_logger(app)
logger.info("Email Validator application starting", extra={
    'smtp_enabled': os.getenv("SMTP_ENABLED", "false").lower() == "true",
    'environment': os.getenv("ENVIRONMENT", "production")
})

# Global feature flag: controls whether SMTP verification is available anywhere in the app
SMTP_ENABLED = os.getenv("SMTP_ENABLED", "false").lower() == "true"
APP_VERSION = os.getenv("APP_VERSION", "1.0.0")
APP_START_TIME = time.time()
PROGRESS_UPDATE_INTERVAL = 1.0
SMTP_UNREACHABLE_NOTICE = (
    "SMTP mailbox and catch-all checks were skipped: this server cannot connect to "
    "mail servers (outbound port 25 is blocked by the hosting provider). Results are "
    "based on syntax, domain and email-type checks."
)
# A running job that reports no progress for this long has lost its worker.
JOB_STALL_SECONDS = max(30, int(os.getenv("JOB_STALL_SECONDS", "180")))
JOB_STALLED_ERROR = (
    "Validation was interrupted before it finished (the server restarted). "
    "Nothing from this run was saved. Please upload the file again."
)

DEFAULT_SECRET_KEY = 'dev-secret-key-change-in-production'
REQUEST_ID_HEADER = 'X-Request-ID'
_PLACEHOLDER_SHARED_SECRETS = {
    '',
    'replace-with-long-random-secret',
    'replace-with-existing-fernet-key-if-restoring-crm-configs',
}
_PLACEHOLDER_ADMIN_PASSWORDS = {
    '',
    'admin123',
    'replace-on-first-boot',
    'replace-with-strong-password',
}


def is_production_environment() -> bool:
    """Return whether the app is running with production-style settings."""
    environment = (os.getenv('ENVIRONMENT') or os.getenv('FLASK_ENV') or 'production').strip().lower()
    return environment == 'production'


def _bool_env(name: str, default: str = 'false') -> bool:
    return (os.getenv(name, default) or default).strip().lower() == 'true'


def _ensure_request_id() -> Optional[str]:
    """Create or reuse a request ID for the active request context."""
    if not has_request_context():
        return None

    request_id = getattr(request, 'request_id', None)
    if request_id:
        return request_id

    inbound_request_id = request.headers.get(REQUEST_ID_HEADER, '').strip()
    request.request_id = inbound_request_id or f'req_{uuid4().hex}'
    return request.request_id


def _result_bucket(result: Dict[str, Any]) -> str:
    """Return 'clean', 'role_based' (kept separately) or 'dispose' for a result."""
    type_checks = result.get("checks", {}).get("type", {})
    if not result.get("valid", False) or type_checks.get("is_disposable", False):
        return "dispose"
    if type_checks.get("is_role_based", False):
        if type_checks.get("is_high_risk_role") or is_high_risk_role(result.get("email", "")):
            return "dispose"
        return "role_based"
    return "clean"


def run_smtp_validation_background(job_id, emails_to_validate, tracker, include_smtp: bool = True,
                                   source_rows: Optional[Dict[str, Dict[str, Any]]] = None):
    """Run validation in background thread with real-time progress.

    When SMTP is disabled or include_smtp is False, only fast pre-checks
    (syntax/domain/type) are run and the progress bar maps directly 0–100%
    to those checks.

    source_rows maps each email to the other columns of its uploaded file row,
    so the clean-list export can include them.
    """
    job_tracker = get_job_tracker()
    job_tracker.start_job(job_id)
    validation_results = []

    # Honor global SMTP feature flag: if disabled, force pre-check-only mode.
    effective_include_smtp = include_smtp and SMTP_ENABLED

    # Treat validation as one or two phases depending on effective_include_smtp:
    #  - Phase 1: syntax / domain / type checks (always)
    #  - Phase 2: SMTP checks in parallel (optional)
    total_emails = len(emails_to_validate)
    if total_emails == 0:
        job_tracker.complete_job(job_id, success=True)
        return

    # Share of the progress bar given to each phase.
    if effective_include_smtp:
        PRECHECK_WEIGHT = 0.2
        SMTP_WEIGHT = 0.5
        CATCHALL_WEIGHT = 0.3
    else:
        PRECHECK_WEIGHT = 1.0
        SMTP_WEIGHT = 0.0
        CATCHALL_WEIGHT = 0.0

    start_time = time.time()

    try:
        logger.info("Background validation started", extra={
            'job_id': job_id,
            'email_count': total_emails,
            'include_smtp': effective_include_smtp
        })

        job = job_tracker.get_job(job_id) or {}
        job_session_info = job.get("session_info", {}) if isinstance(job, dict) else {}

        # --------------------
        # Phase 1: Fast checks
        # --------------------
        logger.info("Phase 1: Running syntax/domain/type checks", extra={'job_id': job_id})


        # Persist progress at most once per interval; each write is a DB/file transaction.
        last_update_time = time.time()
        valid = disposable = role_based = 0

        precheck_workers = max(1, int(os.getenv("PRECHECK_MAX_WORKERS", "32")))
        with ThreadPoolExecutor(max_workers=precheck_workers) as precheck_pool:
            precheck_iter = precheck_pool.map(
                lambda e: validate_email_complete(e, include_smtp=False),
                emails_to_validate,
            )
            for completed_precheck, result in enumerate(precheck_iter, start=1):
                validation_results.append(result)

                type_checks = result.get("checks", {}).get("type", {})
                bucket = _result_bucket(result)
                if bucket == "clean":
                    valid += 1
                elif bucket == "role_based":
                    role_based += 1
                if type_checks.get("is_disposable", False):
                    disposable += 1

                now = time.time()
                if now - last_update_time < PROGRESS_UPDATE_INTERVAL and completed_precheck != total_emails:
                    continue

                invalid = completed_precheck - valid - role_based
                personal = valid

                # Map phase 1 progress into the appropriate portion of the bar.
                # If include_smtp is False, PRECHECK_WEIGHT will be 1.0 so this covers 0-100%.
                if effective_include_smtp:
                    progress_fraction = PRECHECK_WEIGHT * (completed_precheck / total_emails)
                else:
                    progress_fraction = completed_precheck / total_emails

                # Without SMTP this is the actual count; with SMTP it is this
                # phase's share of the bar so later phases never move it backwards.
                job_tracker.update_progress(
                    job_id,
                    int(total_emails * progress_fraction) if effective_include_smtp else completed_precheck,
                    valid,
                    invalid,
                    disposable,
                    role_based,
                    personal,
                )

                logger.debug("Pre-check progress", extra={
                    'job_id': job_id,
                    'completed': completed_precheck,
                    'total': total_emails,
                    'progress_percent': round(progress_fraction * 100, 1)
                })

                last_update_time = now

        logger.info("Phase 1 complete: Pre-checks finished", extra={
            'job_id': job_id,
            'emails_validated': len(validation_results)
        })

        # Build a mapping of email -> domain info from phase 1 so the SMTP
        # phase can reuse DNS/MX results instead of repeating DNS lookups in
        # every worker thread. This reduces external DNS load and makes the
        # SMTP phase more predictable on Render.
        email_domain_map: Dict[str, Dict[str, Any]] = {}
        for result in validation_results:
            email = result.get("email")
            if not email:
                continue
            domain_checks = result.get("checks", {}).get("domain", {})
            email_domain_map[email] = {
                "valid": domain_checks.get("valid", False),
                "has_mx": domain_checks.get("has_mx", False),
                "has_a": domain_checks.get("has_a", False),
                "mx_records": domain_checks.get("mx_records", []),
                "errors": domain_checks.get("errors", []),
            }

        # If this server cannot reach mail servers at all (many hosts block
        # outbound port 25), every SMTP and catch-all check would only time
        # out. Skip those phases instead of waiting hours for no result.
        job_notice = None
        if effective_include_smtp and not smtp_port_reachable(email_domain_map):
            effective_include_smtp = False
            job_notice = SMTP_UNREACHABLE_NOTICE
            logger.warning("SMTP phase skipped: mail servers unreachable on port 25", extra={'job_id': job_id})

        # If SMTP is disabled for this job (or globally), we can finish after pre-checks.
        if not effective_include_smtp:
            final_valid = sum(1 for r in validation_results if _result_bucket(r) == "clean")
            final_role_based = sum(1 for r in validation_results if _result_bucket(r) == "role_based")
            final_invalid = total_emails - final_valid - final_role_based

            final_disposable = sum(
                1
                for r in validation_results
                if r.get("checks", {}).get("type", {}).get("is_disposable", False)
            )
            final_personal = final_valid

            # Catch-all is 0 for pre-check only (no SMTP = no catch-all detection)
            final_catchall = 0

            job_tracker.update_progress(
                job_id,
                total_emails,
                final_valid,
                final_invalid,
                final_disposable,
                final_role_based,
                final_personal,
                final_catchall,
            )

            duration_ms = int((time.time() - start_time) * 1000)

            session_info = {
                "job_id": job_id,
                "session_type": job_session_info.get("session_type", "bulk"),
                "files_processed": job_session_info.get("files_processed"),
                "filenames": job_session_info.get("filenames"),
                "include_smtp": effective_include_smtp,
                "duration_ms": duration_ms,
            }
            tracker.track_emails(emails_to_validate, validation_results, session_info, source_rows=source_rows)

            job_tracker.complete_job(job_id, success=True, notice=job_notice)
            logger.info("Pre-check-only validation complete", extra={
                'job_id': job_id,
                'duration_ms': duration_ms,
                'total_emails': total_emails
            })
            return

        # ----------------------------------------------
        # Phases 2 and 3: SMTP and catch-all, with progress
        # ----------------------------------------------
        phase_last_update = [0.0]

        def report_phase_progress(done, total, base, weight):
            """Map SMTP / catch-all progress onto the overall bar.

            Only the overall counter is updated; detailed stats stay as they
            were after the pre-checks until final results exist. The bar is
            held below 100% until the job's final update, so the UI never
            shows 100% while work is still running.
            """
            now = time.time()
            if now - phase_last_update[0] < PROGRESS_UPDATE_INTERVAL and done != total:
                return
            phase_last_update[0] = now

            fraction = base + weight * (done / max(total, 1))
            job_tracker.update_progress(
                job_id,
                max(0, min(total_emails - 1, int(total_emails * fraction))),
            )

        max_smtp_workers_env = os.getenv("SMTP_MAX_WORKERS")
        try:
            # Default to a conservative number of workers; we already do DNS in
            # phase 1, so extremely high SMTP concurrency mainly increases the
            # chance of remote throttling/timeouts on providers like Gmail.
            max_smtp_workers = int(max_smtp_workers_env) if max_smtp_workers_env else 20
        except (TypeError, ValueError):
            max_smtp_workers = 20

        if max_smtp_workers < 1:
            max_smtp_workers = 1

        logger.info("Phase 2: Starting SMTP validation", extra={
            'job_id': job_id,
            'max_workers': max_smtp_workers,
            'email_count': len(emails_to_validate)
        })
        smtp_results = validate_smtp_batch_with_progress(
            emails_to_validate,
            max_workers=max_smtp_workers,
            timeout=3,
            sender=None,
            progress_callback=lambda done, total: report_phase_progress(
                done, total, PRECHECK_WEIGHT, SMTP_WEIGHT),
            email_domain_map=email_domain_map,
        )
        logger.info("SMTP validation complete", extra={
            'job_id': job_id,
            'results_count': len(smtp_results)
        })

        # Check for catch-all domains (done once per domain, not per email)
        logger.info("Checking for catch-all domains", extra={'job_id': job_id})
        catchall_results = check_catchall_for_domains(
            email_domain_map,
            timeout=3,
            sender=None,
            progress_callback=lambda done, total: report_phase_progress(
                done, total, PRECHECK_WEIGHT + SMTP_WEIGHT, CATCHALL_WEIGHT),
        )
        logger.info("Catch-all check complete", extra={
            'job_id': job_id,
            'domains_checked': len(catchall_results)
        })

        # Merge SMTP results into validation results
        for i, result in enumerate(validation_results):
            email = result["email"]
            if email in smtp_results:
                smtp_data = smtp_results[email]
                result["checks"]["smtp"] = {
                    "valid": smtp_data.get("valid", False),
                    "mailbox_exists": smtp_data.get("mailbox_exists", False),
                    "smtp_status": smtp_data.get("smtp_status", "unverifiable"),
                    "smtp_response": smtp_data.get("smtp_response", ""),
                    "errors": smtp_data.get("errors", []),
                    "skipped": smtp_data.get("skipped", False),
                }
                # Update overall validity based on SMTP
                if not smtp_data.get("skipped", False):
                    result["valid"] = result["valid"] and smtp_data.get("valid", False)

            # Add catch-all information (domain-level, not email-level)
            from modules.utils import extract_domain
            domain = extract_domain(email)
            if domain and domain in catchall_results:
                catchall_data = catchall_results[domain]
                result["checks"]["catchall"] = {
                    "is_catchall": catchall_data.get("is_catchall", False),
                    "confidence": catchall_data.get("confidence", "low"),
                    "errors": catchall_data.get("errors", [])
                }

                # If domain is catch-all with high confidence, mark email validity as uncertain
                if catchall_data.get("is_catchall") and catchall_data.get("confidence") == "high":
                    # Don't mark as invalid, but add a warning
                    result.setdefault("warnings", []).append(
                        "Domain is catch-all - mailbox existence cannot be verified"
                    )

        # After merging SMTP results, compute final stats and push one last update
        final_valid = sum(1 for r in validation_results if _result_bucket(r) == "clean")
        final_role_based = sum(1 for r in validation_results if _result_bucket(r) == "role_based")
        final_invalid = total_emails - final_valid - final_role_based

        final_disposable = sum(
            1
            for r in validation_results
            if r.get("checks", {}).get("type", {}).get("is_disposable", False)
        )
        final_personal = final_valid

        # Count catch-all emails
        final_catchall = sum(
            1
            for r in validation_results
            if r.get("checks", {}).get("catchall", {}).get("is_catchall", False)
        )

        job_tracker.update_progress(
            job_id,
            total_emails,
            final_valid,
            final_invalid,
            final_disposable,
            final_role_based,
            final_personal,
            final_catchall,
        )

        # Save results to database
        duration_ms = int((time.time() - start_time) * 1000)
        session_info = {
            "job_id": job_id,
            "session_type": job_session_info.get("session_type", "bulk"),
            "files_processed": job_session_info.get("files_processed"),
            "filenames": job_session_info.get("filenames"),
            "include_smtp": effective_include_smtp,
            "duration_ms": duration_ms,
        }
        tracker.track_emails(emails_to_validate, validation_results, session_info, source_rows=source_rows)

        # Mark job as complete
        job_tracker.complete_job(job_id, success=True)
        logger.info("Background validation completed successfully", extra={
            'job_id': job_id,
            'duration_ms': duration_ms,
            'total_emails': total_emails,
            'valid_count': final_valid,
            'invalid_count': final_invalid
        })

    except Exception as smtp_error:
        logger.error("Background validation failed", extra={
            'job_id': job_id,
            'error': str(smtp_error)
        }, exc_info=True)
        job_tracker.complete_job(job_id, success=False, error=str(smtp_error))


# Flask app configuration
app.config['MAX_CONTENT_LENGTH'] = 100 * 1024 * 1024  # 100MB max file size (increased for large datasets)
app.config['SECRET_KEY'] = os.getenv('SECRET_KEY', DEFAULT_SECRET_KEY)
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(hours=24)
app.config['START_TIME'] = time.time()
app.config['UPLOAD_FOLDER'] = 'uploads'
app.config['ALLOWED_EXTENSIONS'] = {'csv', 'xls', 'xlsx', 'ods', 'pdf'}
app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 0 if os.getenv("ENVIRONMENT", "production").lower() != "production" else 3600
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_SECURE'] = is_production_environment()

# CORS: read allowed origins from env var CORS_ORIGINS (comma-separated).
# Defaults to "*" only when ENVIRONMENT != "production" so local dev still works.
# In production, set CORS_ORIGINS to your actual domain(s), e.g.:
#   CORS_ORIGINS=https://app.switchbox.com,https://switchbox.com
_cors_origins_env = os.getenv("CORS_ORIGINS", "").strip()
if _cors_origins_env:
    _cors_origins = [o.strip() for o in _cors_origins_env.split(",") if o.strip()]
elif os.getenv("ENVIRONMENT", "production").lower() != "production":
    _cors_origins = ["*"]
else:
    # Production with no CORS_ORIGINS set — restrict to same-origin only
    _cors_origins = []

CORS(app,
     supports_credentials=True,
     origins=_cors_origins,
     allow_headers=["Content-Type", "Authorization", "X-API-Key", "X-Admin-Token", REQUEST_ID_HEADER],
     expose_headers=["Content-Type", REQUEST_ID_HEADER],
     methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"]
)

# Create upload folder if it doesn't exist
os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)


def _build_runtime_configuration_checks() -> Dict[str, Dict[str, Any]]:
    """Build lightweight runtime configuration checks for startup and readiness."""
    checks: Dict[str, Dict[str, Any]] = {}

    configured_secret_key = str(app.config.get('SECRET_KEY') or '').strip()
    secret_key_safe = bool(configured_secret_key) and configured_secret_key not in {
        DEFAULT_SECRET_KEY,
        *_PLACEHOLDER_SHARED_SECRETS,
    }
    checks['secret_key'] = {
        'status': 'ok' if secret_key_safe else ('error' if is_production_environment() else 'warning'),
        'configured': bool(configured_secret_key),
        'using_default': configured_secret_key == DEFAULT_SECRET_KEY,
    }

    admin_password = (os.getenv('ADMIN_PASSWORD') or '').strip()
    admin_creds_file_exists = os.path.exists(ADMIN_CREDS_FILE)
    admin_password_safe = bool(admin_password) and admin_password not in _PLACEHOLDER_ADMIN_PASSWORDS
    admin_auth_ready = admin_creds_file_exists or admin_password_safe
    checks['admin_auth'] = {
        'status': 'ok' if admin_auth_ready else ('error' if is_production_environment() else 'warning'),
        'credentials_file_exists': admin_creds_file_exists,
        'env_password_configured': bool(admin_password),
        'env_password_safe': admin_password_safe,
    }

    webhook_signatures_required = _bool_env('REQUIRE_WEBHOOK_SIGNATURES')
    webhook_signing_secret = (os.getenv('WEBHOOK_SIGNING_SECRET') or '').strip()
    webhook_secret_safe = bool(webhook_signing_secret) and webhook_signing_secret not in _PLACEHOLDER_SHARED_SECRETS
    checks['webhook_signing'] = {
        'status': 'ok' if webhook_secret_safe else ('error' if webhook_signatures_required else 'warning'),
        'signatures_required': webhook_signatures_required,
        'secret_configured': webhook_secret_safe,
    }

    runtime_state_backend = get_runtime_state_backend()
    runtime_state_database_url = get_runtime_state_database_url()
    runtime_state_ready = runtime_state_backend != 'postgres' or bool(runtime_state_database_url)
    checks['runtime_state'] = {
        'status': 'ok' if runtime_state_ready else 'error',
        'backend': runtime_state_backend,
        'database_url_configured': bool(runtime_state_database_url),
    }

    checks['cors'] = {
        'status': 'ok' if _cors_origins or not is_production_environment() else 'warning',
        'allowed_origin_count': len(_cors_origins),
        'same_origin_only': is_production_environment() and not _cors_origins,
    }

    checks['session_security'] = {
        'status': 'ok',
        'secure_cookie': bool(app.config.get('SESSION_COOKIE_SECURE')),
        'httponly': bool(app.config.get('SESSION_COOKIE_HTTPONLY')),
        'samesite': app.config.get('SESSION_COOKIE_SAMESITE'),
    }

    return checks


def _log_startup_configuration_issues() -> None:
    """Emit startup warnings/errors for unsafe runtime configuration."""
    for check_name, details in _build_runtime_configuration_checks().items():
        status = details.get('status')
        if status == 'ok':
            continue
        log_method = logger.error if status in {'error', 'misconfigured'} else logger.warning
        log_method('Runtime configuration check flagged an issue', extra={
            'check_name': check_name,
            'check_status': status,
            **details,
        })


_log_startup_configuration_issues()


# ============================================================================
# GLOBAL ERROR HANDLERS
# ============================================================================

def build_error_response(error_code: str, message: str, status_code: int, details: dict = None):
    """Build standardized error response"""
    response = {
        "error": {
            "code": error_code,
            "message": message,
            "status": status_code
        },
        "success": False
    }
    if details:
        response["error"]["details"] = details
    request_id = _ensure_request_id()
    if request_id:
        response["request_id"] = request_id
    return response


@app.errorhandler(400)
def bad_request_error(error):
    """Handle 400 Bad Request errors"""
    logger.warning("Bad request", extra={
        'status_code': 400,
        'error': str(error),
        'path': request.path
    })
    return jsonify(build_error_response(
        "BAD_REQUEST",
        str(error.description) if hasattr(error, 'description') else "Bad request",
        400
    )), 400


@app.errorhandler(401)
def unauthorized_error(error):
    """Handle 401 Unauthorized errors"""
    logger.warning("Unauthorized access attempt", extra={
        'status_code': 401,
        'path': request.path,
        'remote_addr': request.remote_addr
    })
    return jsonify(build_error_response(
        "UNAUTHORIZED",
        "Authentication required",
        401
    )), 401


@app.errorhandler(403)
def forbidden_error(error):
    """Handle 403 Forbidden errors"""
    logger.warning("Forbidden access attempt", extra={
        'status_code': 403,
        'path': request.path,
        'remote_addr': request.remote_addr
    })
    return jsonify(build_error_response(
        "FORBIDDEN",
        "Access denied",
        403
    )), 403


@app.errorhandler(404)
def not_found_error(error):
    """Handle 404 Not Found errors"""
    # Don't log favicon requests as errors
    if request.path != '/favicon.ico':
        logger.info("Resource not found", extra={
            'status_code': 404,
            'path': request.path
        })
    return jsonify(build_error_response(
        "NOT_FOUND",
        f"Resource not found: {request.path}",
        404
    )), 404


@app.errorhandler(405)
def method_not_allowed_error(error):
    """Handle 405 Method Not Allowed errors"""
    logger.warning("Method not allowed", extra={
        'status_code': 405,
        'path': request.path,
        'method': request.method
    })
    return jsonify(build_error_response(
        "METHOD_NOT_ALLOWED",
        f"Method {request.method} not allowed for {request.path}",
        405
    )), 405


@app.errorhandler(413)
def request_entity_too_large(error):
    """Handle 413 Request Entity Too Large errors"""
    logger.warning("Request too large", extra={
        'status_code': 413,
        'path': request.path,
        'content_length': request.content_length
    })
    return jsonify(build_error_response(
        "REQUEST_TOO_LARGE",
        "Request payload exceeds maximum allowed size (100MB)",
        413
    )), 413


@app.errorhandler(429)
def rate_limit_error(error):
    """Handle 429 Rate Limit Exceeded errors"""
    logger.warning("Rate limit exceeded", extra={
        'status_code': 429,
        'path': request.path,
        'remote_addr': request.remote_addr
    })
    return jsonify(build_error_response(
        "RATE_LIMITED",
        "Too many requests. Please slow down.",
        429,
        {"retry_after": 60}
    )), 429


@app.errorhandler(500)
def internal_server_error(error):
    """Handle 500 Internal Server errors"""
    logger.error("Internal server error", extra={
        'status_code': 500,
        'path': request.path,
        'error': str(error)
    }, exc_info=True)
    return jsonify(build_error_response(
        "INTERNAL_ERROR",
        "An internal error occurred. Please try again later.",
        500
    )), 500


@app.errorhandler(Exception)
def handle_unexpected_error(error):
    """Catch-all handler for unexpected exceptions"""
    import traceback
    error_id = f"ERR-{int(time.time())}"

    logger.error("Unexpected error occurred", extra={
        'error_id': error_id,
        'error_type': type(error).__name__,
        'error_message': str(error),
        'path': request.path,
        'method': request.method,
        'traceback': traceback.format_exc()
    }, exc_info=True)

    # Capture in Sentry if available
    try:
        import sentry_sdk
        sentry_sdk.capture_exception(error)
    except:
        pass

    return jsonify(build_error_response(
        "UNEXPECTED_ERROR",
        "An unexpected error occurred",
        500,
        {"error_id": error_id}
    )), 500


# ============================================================================
# REQUEST LIFECYCLE HOOKS
# ============================================================================

@app.before_request
def log_request_start():
    """Log incoming requests for debugging"""
    _ensure_request_id()

    # Store request start time for duration calculation
    request.start_time = time.time()

    # Skip logging for static files and health/readiness probes
    if request.path.startswith('/static') or request.path in {'/health', '/ready'}:
        return


@app.after_request
def log_request_end(response):
    """Log completed requests with timing"""
    request_id = _ensure_request_id()
    if request_id:
        response.headers[REQUEST_ID_HEADER] = request_id

    # Skip logging for static files and health/readiness probes
    if request.path.startswith('/static') or request.path in {'/health', '/ready'}:
        return response

    # Calculate duration if start_time was set
    duration_ms = None
    if hasattr(request, 'start_time'):
        duration_ms = int((time.time() - request.start_time) * 1000)

    # Log non-200 responses or slow requests (>1s)
    if response.status_code >= 400 or (duration_ms and duration_ms > 1000):
        logger.info("Request completed", extra={
            'path': request.path,
            'method': request.method,
            'status_code': response.status_code,
            'duration_ms': duration_ms,
            'remote_addr': request.remote_addr
        })

    return response


# Initialize Swagger (if available)
if 'FLASGGER_AVAILABLE' in globals() and FLASGGER_AVAILABLE and Swagger is not None:
    swagger_template = {
        "info": {
            "title": "Universal Email Validator API",
            "description": (
                "Production-grade email validation API with file uploads and CRM "
                "webhook integration.\n\n"
                "Authentication: API key via X-API-Key header. Enable with "
                "API_AUTH_ENABLED=true. Admins manage keys via /api/keys endpoints.\n"
                "Rate limiting: simple per-API-key per-minute limits enforced by "
                "the key manager layer."
            ),
            "version": "1.0.0",
        },
        "basePath": "/",
        "schemes": ["https", "http"],
    }
    swagger = Swagger(app, template=swagger_template)
else:
    swagger = None

# Webhook / remote file configuration
WEBHOOK_SIGNATURE_HEADER = "X-Webhook-Signature"
WEBHOOK_SIGNATURE_V2_HEADER = "X-Webhook-Signature-V2"
WEBHOOK_TIMESTAMP_HEADER = "X-Webhook-Timestamp"
INTEGRATION_CONTRACT_HEADER = "X-Integration-Contract-Version"
IDEMPOTENCY_HEADER = "X-Idempotency-Key"
IDEMPOTENT_REPLAY_HEADER = "X-Idempotent-Replay"
MAX_REMOTE_FILE_SIZE = 16 * 1024 * 1024  # 16MB safety limit for remote files


def allowed_file(filename: str) -> bool:
    """Check if file extension is allowed"""
    return '.' in filename and \
           filename.rsplit('.', 1)[1].lower() in app.config['ALLOWED_EXTENSIONS']


def _env_flag(name: str, default: bool = False) -> bool:
    """Read a boolean flag from the environment."""
    value = os.getenv(name)
    if value is None:
        return default
    return value.lower() == 'true'


def is_production_environment() -> bool:
    """Return True only when production mode is explicitly configured."""
    environment = (os.getenv('FLASK_ENV') or os.getenv('ENVIRONMENT') or '').lower()
    return environment == 'production'


def require_webhook_signatures() -> bool:
    """Require inbound webhook signatures in explicit production by default."""
    configured = os.getenv('REQUIRE_WEBHOOK_SIGNATURES')
    if configured is not None:
        return configured.lower() == 'true'
    return is_production_environment()


def require_webhook_timestamps() -> bool:
    """Require timestamped v2 signatures only when explicitly enabled."""
    return _env_flag('REQUIRE_WEBHOOK_TIMESTAMP', default=False)


def get_webhook_max_signature_age() -> int:
    """Maximum accepted age for timestamped webhook signatures."""
    try:
        return int(os.getenv('WEBHOOK_MAX_SIGNATURE_AGE_SECONDS', '300'))
    except ValueError:
        return 300


def compute_webhook_signature(secret: str, body: bytes, timestamp: str = None) -> str:
    """Compute a webhook signature.

    Legacy mode signs the raw body only. Timestamped v2 mode signs the bytes of
    "<timestamp>.<body>".
    """
    message = body if timestamp is None else f"{timestamp}.".encode('utf-8') + body
    return hmac.new(secret.encode('utf-8'), message, hashlib.sha256).hexdigest()


def attach_contract_headers(response, contract: Dict[str, Any] = None):
    """Attach stable integration metadata as response headers."""
    contract = contract or {}
    response.headers[INTEGRATION_CONTRACT_HEADER] = contract.get('version', INTEGRATION_CONTRACT_VERSION)
    return response


def compute_request_hash(body: bytes) -> str:
    """Compute a stable hash for the raw request body."""
    return hashlib.sha256(body or b"").hexdigest()


def get_request_idempotency_key(data: Dict[str, Any] = None) -> Optional[str]:
    """Read an idempotency key from header first, then request body."""
    header_value = request.headers.get(IDEMPOTENCY_HEADER)
    if isinstance(header_value, str) and header_value.strip():
        return header_value.strip()

    if isinstance(data, dict):
        body_value = data.get('idempotency_key')
        if isinstance(body_value, str) and body_value.strip():
            return body_value.strip()

    return None


def build_contract_response(payload: Dict[str, Any], status_code: int):
    """Build a JSON response with stable contract headers."""
    response = attach_contract_headers(jsonify(payload), payload.get('contract'))
    return response, status_code


def store_idempotent_response(idempotency_key: Optional[str], request_hash: str,
                              payload: Dict[str, Any], status_code: int) -> None:
    """Persist a response for a future idempotent replay."""
    if not idempotency_key:
        return

    get_webhook_log_manager().store_idempotent_response(
        idempotency_key=idempotency_key,
        request_hash=request_hash,
        response_status=status_code,
        response_body=payload,
        response_headers={
            INTEGRATION_CONTRACT_HEADER: payload.get('contract', {}).get('version', INTEGRATION_CONTRACT_VERSION),
        },
    )


def deliver_external_kpi_event(event_record: Dict[str, Any]) -> bool:
    """Best-effort delivery of an operational event to an external KPI sink."""
    if not external_kpi_enabled() or not external_kpi_configured():
        return False

    event_id = event_record.get('event_id')
    if not event_id:
        return False

    destination_key = get_external_kpi_event_url()
    webhook_log_manager = get_webhook_log_manager()
    existing_delivery = webhook_log_manager.get_external_delivery(event_id, destination_key)
    if existing_delivery and existing_delivery.get('status') == 'delivered':
        return True

    payload = build_external_kpi_payload(event_record, app_slug=get_external_kpi_app_slug())
    request_body = json.dumps(payload).encode('utf-8')
    headers = {
        'Content-Type': 'application/json',
        get_external_kpi_auth_header(): get_external_kpi_api_key(),
    }

    try:
        req = urllib.request.Request(
            get_external_kpi_event_url(),
            data=request_body,
            headers=headers,
            method='POST',
        )
        with urllib.request.urlopen(req, timeout=5) as response:
            status = getattr(response, 'status', getattr(response, 'code', 200))

        if 200 <= status < 300:
            webhook_log_manager.store_external_delivery(
                event_id,
                destination_key,
                status='delivered',
                response_status=status,
            )
            logger.info('External KPI event delivered', extra={
                'event_id': event_id,
                'event_name': payload.get('event_name'),
                'status_code': status,
            })
            return True

        webhook_log_manager.store_external_delivery(
            event_id,
            destination_key,
            status='failed',
            response_status=status,
            error=f'Unexpected external KPI status code: {status}',
        )
        logger.warning('External KPI event failed', extra={
            'event_id': event_id,
            'status_code': status,
        })
        return False
    except Exception as exc:
        webhook_log_manager.store_external_delivery(
            event_id,
            destination_key,
            status='failed',
            error=str(exc),
        )
        logger.warning('External KPI delivery error', extra={
            'event_id': event_id,
            'error': str(exc),
        })
        return False


def start_external_kpi_delivery(event_record: Dict[str, Any]) -> None:
    """Dispatch KPI delivery without blocking the main request path."""
    if not external_kpi_enabled() or not external_kpi_configured():
        return
    dispatch_outbound_delivery(
        deliver_external_kpi_event,
        event_record,
        job_name='external_kpi_delivery',
    )


def record_operational_event(event_type: str, publish_external: bool = True, **details) -> Dict[str, Any]:
    """Persist an operational event and optionally publish it externally."""
    event_record = get_webhook_log_manager().record_event(event_type, **details)
    if publish_external:
        start_external_kpi_delivery(event_record)
    return event_record


def get_idempotent_response(idempotency_key: Optional[str], request_hash: str):
    """Return a stored response if an idempotency key has already been used."""
    if not idempotency_key:
        return None

    webhook_log_manager = get_webhook_log_manager()
    stored = webhook_log_manager.get_idempotent_response(idempotency_key)
    if not stored:
        return None

    if stored.get('request_hash') != request_hash:
        conflict_payload = {
            'error': 'Idempotency key has already been used for a different request payload',
            'idempotency_key': idempotency_key,
            'contract': build_contract_metadata('error'),
            'timestamp': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        }
        record_operational_event(
            'webhook_idempotency_conflict',
            status='rejected',
            idempotency_key=idempotency_key,
            request_hash=request_hash,
            original_request_hash=stored.get('request_hash'),
            response_status=409,
        )
        response = attach_contract_headers(jsonify(conflict_payload), conflict_payload.get('contract'))
        return response, 409

    payload = stored.get('response_body', {})
    response = attach_contract_headers(jsonify(payload), payload.get('contract'))
    for header_name, header_value in (stored.get('response_headers') or {}).items():
        response.headers[header_name] = header_value
    response.headers[IDEMPOTENT_REPLAY_HEADER] = 'true'

    record_operational_event(
        'webhook_idempotent_replay',
        status='replayed',
        idempotency_key=idempotency_key,
        request_hash=request_hash,
        response_status=stored.get('response_status', 200),
        event=payload.get('event'),
    )
    return response, stored.get('response_status', 200)


def verify_webhook_signature() -> (bool, str):
    """Verify HMAC signature for incoming webhook requests.

    Supports two inbound formats:
    - Legacy: X-Webhook-Signature over the raw request body
    - V2: X-Webhook-Signature-V2 over "<timestamp>.<body>"

    In explicit production, signatures are required by default. Timestamped v2
    signatures can be required via REQUIRE_WEBHOOK_TIMESTAMP=true.

    Returns:
        Tuple of (is_valid, error_message). If is_valid is True, error_message
        will be None.
    """
    secret = os.getenv('WEBHOOK_SIGNING_SECRET')
    signatures_required = require_webhook_signatures()
    timestamps_required = require_webhook_timestamps()

    if not secret:
        if signatures_required:
            return False, "Webhook signing is required but WEBHOOK_SIGNING_SECRET is not configured"
        return True, None

    signature = request.headers.get(WEBHOOK_SIGNATURE_HEADER)
    signature_v2 = request.headers.get(WEBHOOK_SIGNATURE_V2_HEADER)
    timestamp = request.headers.get(WEBHOOK_TIMESTAMP_HEADER)
    body = request.get_data(cache=True) or b""

    if signature_v2:
        if not timestamp:
            return False, "Missing webhook timestamp header"

        expected_v2 = compute_webhook_signature(secret, body, timestamp=timestamp)
        if not hmac.compare_digest(expected_v2, signature_v2):
            return False, "Invalid timestamped webhook signature"

        try:
            timestamp_age = abs(int(time.time()) - int(timestamp))
        except ValueError:
            return False, "Invalid webhook timestamp"

        if timestamp_age > get_webhook_max_signature_age():
            return False, "Webhook timestamp outside allowed window"

        return True, None

    if timestamps_required:
        return False, "Missing timestamped webhook signature headers"

    if not signature:
        return False, "Missing webhook signature header"

    expected = compute_webhook_signature(secret, body)

    if not hmac.compare_digest(expected, signature):
        return False, "Invalid webhook signature"

    return True, None


def download_remote_file(url: str, max_size: int = MAX_REMOTE_FILE_SIZE, timeout: int = 10):
    """Download a remote file and return its content and a safe filename.

    Args:
        url: HTTP(S) URL of the file to download
        max_size: Maximum number of bytes to read
        timeout: Network timeout in seconds

    Returns:
        Tuple (content_bytes, filename)
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Only http and https URLs are supported for file_url")

    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            chunks = []
            total = 0
            while True:
                chunk = response.read(8192)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_size:
                    raise ValueError("Remote file is too large")
                chunks.append(chunk)
    except urllib.error.URLError as e:
        raise ValueError(f"Failed to download remote file: {e}")

    content = b"".join(chunks)
    filename = os.path.basename(parsed.path) or "remote_file"
    filename = secure_filename(filename)
    return content, filename


def start_callback_delivery(callback_url: str, payload: Dict[str, Any], max_retries: int = 3, timeout: int = 10,
                            backoff_factor: float = 1.5, signature_secret: str = None,
                            delivery_context: Dict[str, Any] = None) -> None:
    """Kick off background delivery of webhook callback with retries."""

    delivery_context = delivery_context or {}
    record_operational_event(
        'callback_delivery',
        status='queued',
        callback_url=callback_url,
        max_retries=max_retries,
        source=delivery_context.get('source', 'webhook_validate'),
        job_id=delivery_context.get('job_id'),
        idempotency_key=delivery_context.get('idempotency_key'),
        event=payload.get('event'),
    )

    def _deliver():
        data_bytes = json.dumps(payload).encode('utf-8')
        for attempt in range(1, max_retries + 1):
            try:
                headers = {
                    'Content-Type': 'application/json',
                    INTEGRATION_CONTRACT_HEADER: INTEGRATION_CONTRACT_VERSION,
                }

                if signature_secret:
                    timestamp = str(int(time.time()))
                    headers[WEBHOOK_SIGNATURE_HEADER] = compute_webhook_signature(signature_secret, data_bytes)
                    headers[WEBHOOK_TIMESTAMP_HEADER] = timestamp
                    headers[WEBHOOK_SIGNATURE_V2_HEADER] = compute_webhook_signature(
                        signature_secret,
                        data_bytes,
                        timestamp=timestamp,
                    )

                req = urllib.request.Request(
                    callback_url,
                    data=data_bytes,
                    headers=headers,
                    method='POST'
                )
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    # Consider any 2xx code a success
                    status = getattr(resp, 'status', getattr(resp, 'code', 200))
                    if 200 <= status < 300:
                        record_operational_event(
                            'callback_delivery',
                            status='delivered',
                            callback_url=callback_url,
                            attempt=attempt,
                            status_code=status,
                            source=delivery_context.get('source', 'webhook_validate'),
                            job_id=delivery_context.get('job_id'),
                            idempotency_key=delivery_context.get('idempotency_key'),
                            event=payload.get('event'),
                        )
                        logger.info("Async callback delivered", extra={
                            'callback_url': callback_url,
                            'status_code': status,
                            'attempt': attempt,
                        })
                        return
            except Exception as e:
                if attempt == max_retries:
                    record_operational_event(
                        'callback_delivery',
                        status='failed',
                        callback_url=callback_url,
                        attempt=attempt,
                        error=str(e),
                        source=delivery_context.get('source', 'webhook_validate'),
                        job_id=delivery_context.get('job_id'),
                        idempotency_key=delivery_context.get('idempotency_key'),
                        event=payload.get('event'),
                    )
                    logger.error("Async callback delivery failed", extra={
                        'callback_url': callback_url,
                        'attempts': max_retries,
                        'error': str(e),
                    })
                else:
                    sleep_time = backoff_factor ** (attempt - 1)
                    record_operational_event(
                        'callback_delivery',
                        status='retrying',
                        callback_url=callback_url,
                        attempt=attempt,
                        sleep_seconds=sleep_time,
                        error=str(e),
                        source=delivery_context.get('source', 'webhook_validate'),
                        job_id=delivery_context.get('job_id'),
                        idempotency_key=delivery_context.get('idempotency_key'),
                        event=payload.get('event'),
                    )
                    logger.warning("Async callback delivery retry scheduled", extra={
                        'callback_url': callback_url,
                        'attempt': attempt,
                        'sleep_seconds': sleep_time,
                    })
                    time.sleep(sleep_time)

    dispatch_outbound_delivery(
        _deliver,
        job_name='webhook_callback_delivery',
    )


def validate_email_complete(email: str, include_smtp: bool = False) -> Dict[str, Any]:
    """
    Perform complete email validation with all checks

    Args:
        email: Email address to validate
        include_smtp: Whether to include SMTP verification (slower)

    Returns:
        Complete validation result dictionary
    """
    email = normalize_email(email)

    # Run all validation checks
    syntax_result = validate_syntax(email)
    domain_result = validate_domain(email)
    type_result = validate_type(email)

    # Collect all errors
    all_errors = []
    all_errors.extend(syntax_result.get("errors", []))
    all_errors.extend(domain_result.get("errors", []))
    all_errors.extend(type_result.get("warnings", []))

    # Determine overall validity
    # Email is valid if syntax and domain are valid
    is_valid = syntax_result["valid"] and domain_result["valid"]

    # Build checks dictionary
    checks = {
        "syntax": {
            "valid": syntax_result["valid"],
            "errors": syntax_result.get("errors", [])
        },
        "domain": {
            "valid": domain_result["valid"],
            "has_mx": domain_result.get("has_mx", False),
            "has_a": domain_result.get("has_a", False),
            "mx_records": domain_result.get("mx_records", []),
            "errors": domain_result.get("errors", [])
        },
        "type": {
            "is_disposable": type_result.get("is_disposable", False),
            "is_role_based": type_result.get("is_role_based", False),
            "is_high_risk_role": type_result.get("is_high_risk_role", False),
            "email_type": type_result.get("email_type", "unknown"),
            "warnings": type_result.get("warnings", [])
        }
    }

    # Optional SMTP check (only if globally enabled)
    if SMTP_ENABLED and include_smtp and is_valid:
        smtp_result = validate_smtp(email, timeout=10)
        checks["smtp"] = {
            "valid": smtp_result["valid"],
            "mailbox_exists": smtp_result.get("mailbox_exists", False),
            "smtp_status": smtp_result.get("smtp_status", "unverifiable"),
            "smtp_response": smtp_result.get("smtp_response", ""),
            "errors": smtp_result.get("errors", []),
            "skipped": smtp_result.get("skipped", False)
        }
        # "Assuming valid" notes on unverified mailboxes are not validation errors.
        if not smtp_result["valid"]:
            all_errors.extend(smtp_result.get("errors", []))

        # Update overall validity based on SMTP
        if not smtp_result.get("skipped", False):
            is_valid = is_valid and smtp_result["valid"]

    # Create validation result
    result = create_validation_result(email, is_valid, checks, all_errors)

    # Add deliverability scoring (Phase 6)
    deliverability_score = calculate_deliverability_score(result)
    result['deliverability'] = {
        'score': deliverability_score,
        'rating': get_deliverability_rating(deliverability_score)
    }

    return result


@app.route('/')
def index():
    """Render main page"""
    return render_template('index.html')


@app.route('/admin')
@require_admin_login
def admin_dashboard():
    """Render admin dashboard"""
    return render_template('admin/dashboard.html')


@app.route('/developer', methods=['GET'])
@require_api_key
def developer_options():
    """Developer & API options view"""
    # Use request.url_root so the endpoint shown in the UI matches the current host
    api_base_url = request.url_root
    return render_template('developer.html', api_base_url=api_base_url)


@app.route('/admin/login', methods=['GET', 'POST'])
def admin_login():
    """Admin login page and handler"""
    if request.method == 'GET':
        # If already logged in, redirect to dashboard
        if is_admin_logged_in():
            return redirect('/admin')
        return render_template('admin/login.html')

    # POST - handle login
    try:
        data = request.get_json()
        username = data.get('username', '')
        password = data.get('password', '')

        if authenticate_admin(username, password):
            create_admin_session(username)
            next_url = request.args.get('next', '/admin')
            return jsonify({"success": True, "redirect": next_url})
        else:
            return jsonify({"success": False, "error": "Invalid username or password"}), 401
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/admin/logout')
def admin_logout():
    """Admin logout"""
    destroy_admin_session()
    return redirect('/admin/login')


@app.route('/admin/api-keys')
@require_admin_login
def admin_api_keys():
    """Render API keys management page"""
    return render_template('admin/api_keys.html')


@app.route('/admin/api/keys', methods=['GET'])
@require_admin_api
def get_api_keys():
    """Get all API keys"""
    try:
        key_manager = get_key_manager()
        keys = key_manager.list_keys()
        return jsonify({"success": True, "keys": keys})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/admin/api/keys', methods=['POST'])
@require_admin_api
def create_api_key():
    """Create new API key"""
    try:
        data = request.get_json()
        name = data.get('name', '')
        rate_limit = data.get('rate_limit', 60)

        if not name:
            return jsonify({"success": False, "error": "Key name is required"}), 400

        key_manager = get_key_manager()
        result = key_manager.generate_key(name, rate_limit_per_minute=rate_limit)

        return jsonify({"success": True, "api_key": result["api_key"], "metadata": result["metadata"]})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/admin/api/keys/<api_key>', methods=['DELETE'])
@require_admin_api
def revoke_api_key(api_key):
    """Revoke an API key"""
    try:
        key_manager = get_key_manager()
        success = key_manager.revoke_key(api_key)

        if success:
            return jsonify({"success": True})
        else:
            return jsonify({"success": False, "error": "Key not found"}), 404
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/admin/emails')
@require_admin_login
def admin_emails():
    """Render email database explorer page"""
    return render_template('admin/emails.html')


@app.route('/admin/api/emails', methods=['GET'])
@require_admin_api
def get_emails():
    """Get all emails from database"""
    try:
        tracker = get_tracker()
        # Force reload from disk to get fresh data (fixes singleton caching issue)
        tracker.data = tracker._load_database()

        emails_data = []

        for email, data in tracker.data.get('emails', {}).items():
            status = data.get('status')

            # Do not return hard-deleted entries in the main explorer.
            # We still keep minimal history in the tracker file, but rows
            # with statuses like "deleted_manual" / "deleted_crm" should
            # disappear from this table once removed.
            if status and status.startswith('deleted_'):
                continue

            # Re-derive status so older "invalid" and role-based records
            # also land in the disposable bucket.
            if data.get('valid') is None:
                status = status or 'unknown'
            else:
                status, _ = classify_email_status(data, email)

            emails_data.append({
                'email': email,
                'status': status,
                'type': data.get('type', 'unknown'),
                'domain': email.split('@')[1] if '@' in email else '',
                'smtp_verified': data.get('smtp_verified', False),
                'is_catchall': data.get('is_catchall', False),
                'catchall_confidence': data.get('catchall_confidence', 'low'),
                'first_seen': data.get('first_seen', ''),
                'last_validated': data.get('last_validated', ''),
                'validation_count': data.get('validation_count', 0)
            })

        return jsonify({"success": True, "emails": emails_data})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/admin/api/emails/delete', methods=['POST'])
@require_admin_api
def admin_delete_emails():
    """Soft-delete disposable emails from the active pool but keep history.

    Request JSON: {"emails": ["foo@example.com", ...]}
    """
    try:
        data = request.get_json() or {}
        emails = data.get('emails') or []

        if not isinstance(emails, list) or not emails:
            return jsonify({"success": False, "error": "No emails provided"}), 400

        tracker = get_tracker()
        tracker.data = tracker._load_database()
        deleted = []

        for raw_email in emails:
            if not raw_email or not isinstance(raw_email, str):
                continue

            email = raw_email.strip().lower()
            record = tracker.data.get("emails", {}).get(email)
            if not record:
                continue

            record["status"] = "deleted_manual"
            record["delete_reason"] = "user_deleted"
            tracker.data["emails"][email] = record
            deleted.append(email)

        tracker._save_database()

        return jsonify({"success": True, "deleted": deleted})
    except Exception as exc:
        return jsonify({"success": False, "error": str(exc)}), 500

@app.route('/admin/settings')
@require_admin_login
def admin_settings():
    """Render settings page"""
    return render_template('admin/settings.html')


@app.route('/admin/api/change-password', methods=['POST'])
@require_admin_api
def change_password():
    """Change admin password"""
    try:
        data = request.get_json()
        old_password = data.get('old_password', '')
        new_password = data.get('new_password', '')

        if change_admin_password(old_password, new_password):
            return jsonify({"success": True})
        else:
            return jsonify({"success": False, "error": "Invalid current password"}), 401
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/admin/api/system-info', methods=['GET'])
@require_admin_api
def get_system_info():
    """Get system information"""
    import sys
    import flask
    try:
        uptime_seconds = time.time() - app.config.get('START_TIME', time.time())
        uptime_str = f"{int(uptime_seconds // 3600)}h {int((uptime_seconds % 3600) // 60)}m"

        return jsonify({
            "success": True,
            "python_version": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
            "flask_version": flask.__version__,
            "uptime": uptime_str
        })
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/admin/api/database-stats', methods=['GET'])
@require_admin_api
def get_database_stats():
    """Get database statistics"""
    try:
        tracker = get_tracker()
        # Force reload from disk to get fresh data
        tracker.data = tracker._load_database()
        stats = tracker.get_stats()

        # Calculate database size
        import os
        db_file = os.path.join(os.path.dirname(__file__), 'data', 'email_history.json')
        db_size = os.path.getsize(db_file) if os.path.exists(db_file) else 0
        db_size_str = f"{db_size / 1024:.2f} KB" if db_size < 1024*1024 else f"{db_size / (1024*1024):.2f} MB"

        return jsonify({
            "success": True,
            "total_emails": stats.get('total_unique_emails', 0),
            "total_sessions": stats.get('total_upload_sessions', 0),
            "database_size": db_size_str
        })
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/admin/api/config', methods=['POST'])
@require_admin_api
def save_config():
    """Save application configuration"""
    try:
        data = request.get_json()
        # In a real app, save to config file
        # For now, just return success
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/admin/api/export-database', methods=['GET'])
@require_admin_api
def export_database():
    """Export database as JSON"""
    try:
        tracker = get_tracker()
        tracker.data = tracker._load_database()
        return jsonify(tracker.data)
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/admin/api/clear-database', methods=['POST'])
@require_admin_api
def clear_database():
    """Clear all database data"""
    try:
        tracker = get_tracker()
        # Use the tracker's own method to ensure correct structure
        tracker.clear_database()

        # Force reload from disk to clear in-memory cache
        tracker.data = tracker._load_database()

        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/admin/api/backup/create', methods=['POST'])
@require_admin_api
def create_backup():
    """Create a manual backup of all database files"""
    try:
        data = request.get_json() or {}
        upload_to_s3 = data.get('upload_to_s3', None)

        backup_manager = get_backup_manager()
        result = backup_manager.create_backup(upload_to_s3=upload_to_s3)

        logger.info("Manual backup created", extra={
            'success': result.get('success'),
            'backup_name': result.get('backup_name'),
            'files_backed_up': result.get('files_backed_up')
        })

        return jsonify(result)
    except Exception as e:
        logger.error("Backup creation failed", extra={'error': str(e)}, exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/admin/api/backup/list', methods=['GET'])
@require_admin_api
def list_backups():
    """List all available backups"""
    try:
        limit = int(request.args.get('limit', 50))
        backup_manager = get_backup_manager()
        backups = backup_manager.list_backups(limit=limit)

        return jsonify({"success": True, "backups": backups, "count": len(backups)})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/admin/api/backup/config', methods=['GET'])
@require_admin_api
def get_backup_config():
    """Get backup configuration"""
    try:
        backup_manager = get_backup_manager()
        config = backup_manager.get_config()

        return jsonify({"success": True, "config": config})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/admin/api/backup/config', methods=['POST'])
@require_admin_api
def update_backup_config():
    """Update backup configuration"""
    try:
        data = request.get_json()

        if not data:
            return jsonify({"error": "Request body is required"}), 400

        backup_manager = get_backup_manager()
        backup_manager.update_config(data)

        logger.info("Backup configuration updated", extra={'updates': list(data.keys())})

        return jsonify({"success": True, "config": backup_manager.get_config()})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/admin/analytics')
@require_admin_login
def admin_analytics():
    """Render analytics page"""
    return render_template('admin/analytics.html')


@app.route('/admin/logs')
@require_admin_login
def admin_logs():
    """Render logs page"""
    return render_template('admin/logs.html')


@app.route('/admin/webhooks')
@require_admin_login
def admin_webhooks():
    """Render webhooks page"""
    return render_template('admin/webhooks.html')


@app.route('/admin/api/logs', methods=['GET'])
@require_admin_api
def get_logs():
    """Get validation logs"""
    try:
        # In a real app, load from log file or database
        # For now, return sample data from tracker sessions
        tracker = get_tracker()
        tracker.data = tracker._load_database()
        logs = []

        # Get sessions in reverse order (newest first)
        sessions = tracker.data.get('sessions', [])
        sessions_reversed = list(reversed(sessions))[:100]  # Last 100 sessions

        for session in sessions_reversed:
            # Get filenames from session
            filenames = session.get('filenames', [])
            filename_str = ', '.join(filenames) if filenames else 'N/A'

            emails_count = session.get('emails_count', 0)
            new_emails = session.get('new_emails', 0)
            duplicates = session.get('duplicates', 0)

            # Determine session type (bulk upload vs webhook/CRM)
            session_type = session.get('session_type', 'bulk')

            # Format duration if available
            duration_ms = session.get('duration_ms')
            if isinstance(duration_ms, (int, float)) and duration_ms >= 0:
                if duration_ms < 1000:
                    duration_str = f"{int(duration_ms)}ms"
                elif duration_ms < 60000:
                    duration_str = f"{duration_ms / 1000:.1f}s"
                else:
                    minutes = int(duration_ms // 60000)
                    seconds = int((duration_ms % 60000) // 1000)
                    duration_str = f"{minutes}m {seconds}s"
            else:
                duration_str = "-"

            logs.append({
                'timestamp': session.get('timestamp', ''),
                'type': session_type,
                'email': filename_str,
                'filename': filename_str,
                'status': 'success',
                'result': f"{emails_count} emails found ({new_emails} new, {duplicates} duplicates)",
                'duration': duration_str,
                'ip': 'N/A'
            })

        return jsonify({"success": True, "logs": logs})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/admin/api/webhook-logs', methods=['GET'])
@require_admin_api
def get_webhook_logs():
    """Get webhook logs"""
    try:
        limit = request.args.get('limit', '100')
        try:
            limit_int = max(1, min(int(limit), 500))
        except ValueError:
            limit_int = 100

        webhook_log_manager = get_webhook_log_manager()
        logs = webhook_log_manager.get_logs(limit=limit_int)
        summary = webhook_log_manager.get_summary()
        return jsonify({"success": True, "logs": logs, "summary": summary})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/api/integrations/kpi-summary', methods=['GET'])
@require_api_key
def get_external_kpi_summary():
    """Return a pollable KPI summary for external dashboards."""
    try:
        range_value = normalize_kpi_range(request.args.get('range', '7d'))
        try:
            activity_limit = max(1, min(int(request.args.get('limit', '20')), 100))
        except ValueError:
            activity_limit = 20

        summary = build_kpi_summary(
            get_webhook_log_manager().get_events(),
            range_value=range_value,
            activity_limit=activity_limit,
            app_slug=get_external_kpi_app_slug(),
        )
        return jsonify(summary), 200
    except Exception as exc:
        return jsonify({'error': str(exc)}), 500


def _build_health_checks() -> Dict[str, Dict[str, Any]]:
    """Collect lightweight runtime checks for health/readiness endpoints."""
    checks: Dict[str, Dict[str, Any]] = {}
    data_dir = os.path.join(app.root_path, 'data')

    def _get_store_count(manager, count_method_name: str, attr_name: str) -> int:
        count_method = getattr(manager, count_method_name, None)
        if callable(count_method):
            return int(count_method())
        return len(getattr(manager, attr_name, {}))

    exists = os.path.isdir(data_dir)
    readable = os.access(data_dir, os.R_OK) if exists else False
    writable = os.access(data_dir, os.W_OK) if exists else False
    checks['data_directory'] = {
        'status': 'ok' if exists and readable and writable else 'error',
        'path': data_dir,
        'exists': exists,
        'readable': readable,
        'writable': writable,
    }

    try:
        checks['api_key_store'] = {
            'status': 'ok',
            'total_keys': len(get_key_manager().list_keys()),
        }
    except Exception as exc:
        checks['api_key_store'] = {'status': 'error', 'error': str(exc)}

    try:
        job_tracker = get_job_tracker()
        checks['job_tracker_store'] = {
            'status': 'ok',
            'tracked_jobs': _get_store_count(job_tracker, 'count_jobs', 'jobs'),
        }
    except Exception as exc:
        checks['job_tracker_store'] = {'status': 'error', 'error': str(exc)}

    try:
        crm_config_manager = get_crm_config_manager()
        checks['crm_config_store'] = {
            'status': 'ok',
            'total_configs': _get_store_count(crm_config_manager, 'count_configs', 'configs'),
        }
    except Exception as exc:
        checks['crm_config_store'] = {'status': 'error', 'error': str(exc)}

    try:
        lead_manager = get_lead_manager()
        checks['crm_upload_store'] = {
            'status': 'ok',
            'total_uploads': _get_store_count(lead_manager, 'count_uploads', 'uploads'),
        }
    except Exception as exc:
        checks['crm_upload_store'] = {'status': 'error', 'error': str(exc)}

    try:
        summary = get_webhook_log_manager().get_summary()
        checks['webhook_log_store'] = {
            'status': 'ok',
            'total_events': summary.get('total_events', 0),
            'total_idempotency_keys': summary.get('total_idempotency_keys', 0),
        }
    except Exception as exc:
        checks['webhook_log_store'] = {'status': 'error', 'error': str(exc)}

    try:
        checks['outbound_delivery'] = {
            'status': 'ok',
            **get_outbound_delivery_worker().get_status(),
        }
    except Exception as exc:
        checks['outbound_delivery'] = {'status': 'error', 'error': str(exc)}

    try:
        checks['validation_worker'] = {
            'status': 'ok',
            **get_validation_worker().get_status(),
        }
    except Exception as exc:
        checks['validation_worker'] = {'status': 'error', 'error': str(exc)}

    external_enabled = external_kpi_enabled()
    external_configured = external_kpi_configured()
    checks['external_kpi'] = {
        'status': 'disabled' if not external_enabled else ('ok' if external_configured else 'misconfigured'),
        'enabled': external_enabled,
        'configured': external_configured,
        'app_slug': get_external_kpi_app_slug(),
        'auth_header': get_external_kpi_auth_header(),
    }

    crm_key_configured = has_configured_encryption_key()
    checks['crm_encryption'] = {
        'status': 'ok' if crm_key_configured else ('error' if is_production_environment() else 'warning'),
        'configured': crm_key_configured,
    }

    checks['smtp_validation'] = {
        'status': 'ok' if SMTP_ENABLED else 'disabled',
        'enabled': SMTP_ENABLED,
    }

    checks.update(_build_runtime_configuration_checks())

    return checks


def _build_health_payload() -> Dict[str, Any]:
    """Build a compatibility-safe health payload with readiness details."""
    checks = _build_health_checks()
    critical_failures = []
    warnings = []

    for name, check in checks.items():
        status = check.get('status')
        if status == 'error' or (name == 'external_kpi' and status == 'misconfigured'):
            critical_failures.append(name)
        elif status in {'warning', 'misconfigured'}:
            warnings.append(name)

    ready = not critical_failures
    overall_status = 'healthy'
    if critical_failures:
        overall_status = 'unhealthy'
    elif warnings:
        overall_status = 'degraded'

    return {
        'status': overall_status,
        'ready': ready,
        'service': 'email-validator',
        'version': APP_VERSION,
        'integration_contract_version': INTEGRATION_CONTRACT_VERSION,
        'uptime_seconds': max(0, int(time.time() - APP_START_TIME)),
        'timestamp': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        'checks': checks,
        'failures': critical_failures,
        'warnings': warnings,
    }


@app.route('/health', methods=['GET'])
def health():
    """Compatibility-safe health endpoint with additional runtime details."""
    return jsonify(_build_health_payload()), 200


@app.route('/ready', methods=['GET'])
def ready():
    """Readiness probe that returns 503 when critical runtime checks fail."""
    payload = _build_health_payload()
    return jsonify(payload), 200 if payload.get('ready') else 503


def _get_job_checked(job_tracker, job_id):
    """Fetch a job, failing it first if its worker died (e.g. server restart)."""
    job = job_tracker.get_job(job_id)
    if job and JobTracker.is_stalled(job, JOB_STALL_SECONDS):
        job = job_tracker.fail_if_stalled(job_id, JOB_STALL_SECONDS, JOB_STALLED_ERROR) or job
    return job


@app.route('/api/jobs/<job_id>', methods=['GET'])
@require_api_key
def get_job_status(job_id):
    """Get validation job status and progress"""
    job_tracker = get_job_tracker()
    job = _get_job_checked(job_tracker, job_id)

    if not job:
        return jsonify({"error": "Job not found"}), 404

    # Add calculated fields
    job["progress_percent"] = job_tracker.get_progress_percent(job_id)
    job["time_remaining_seconds"] = job_tracker.estimate_time_remaining(job_id)

    return jsonify(job), 200


def _good_emails_csv_response(good_emails: List[Dict[str, Any]], filename: str,
                              source_columns: Optional[List[str]] = None):
    """Build a CSV download of good emails (valid and kept role-based).

    Columns from the original uploaded file (company, revenue, ...) follow
    Email, Status and Type, in the order given by source_columns.
    """
    import io
    import csv
    from flask import make_response

    columns = list(source_columns or [])
    seen = set(columns)
    for item in good_emails:
        for column in item.get('source_row') or {}:
            if column not in seen:
                seen.add(column)
                columns.append(column)

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(['Email', 'Status', 'Type'] + columns)
    for item in good_emails:
        source_row = item.get('source_row') or {}
        writer.writerow([item['email'], item['status'], item['type']]
                        + [source_row.get(column, '') for column in columns])

    response = make_response(output.getvalue())
    response.headers['Content-Type'] = 'text/csv; charset=utf-8'
    response.headers['Content-Disposition'] = f'attachment; filename={filename}'
    response.headers['Cache-Control'] = 'no-cache'
    return response


@app.route('/api/jobs/<job_id>/export', methods=['GET'])
@require_api_key
def export_job_good_emails(job_id):
    """Return the good emails (valid and kept role-based) from one upload job.

    Query params:
    - format: "csv" (default, file download) or "json" (for on-page preview)
    - limit: max emails in the JSON response (default 100, max 1000)
    """
    job = get_job_tracker().get_job(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    good_emails = get_tracker().get_good_emails(job_id=job_id)

    if request.args.get('format', 'csv').lower() == 'json':
        try:
            limit = max(1, min(int(request.args.get('limit', 100)), 1000))
        except (TypeError, ValueError):
            limit = 100
        return jsonify({
            "job_id": job_id,
            "total": len(good_emails),
            "emails": [
                {"email": item["email"], "status": item["status"], "type": item["type"]}
                for item in good_emails[:limit]
            ],
        }), 200

    source_columns = (job.get("session_info") or {}).get("source_columns")
    return _good_emails_csv_response(
        good_emails, f'clean_emails_{secure_filename(job_id)}.csv', source_columns)


@app.route('/api/jobs/<job_id>/stream', methods=['GET'])
@require_api_key
def stream_job_progress(job_id):
    """Server-Sent Events stream for real-time job progress"""
    from flask import Response, stream_with_context
    import time

    job_tracker = get_job_tracker()
    job = job_tracker.get_job(job_id)

    if not job:
        return jsonify({"error": "Job not found"}), 404

    def generate():
        """Generate SSE events"""
        while True:
            job = _get_job_checked(job_tracker, job_id)
            if not job:
                yield f"data: {json.dumps({'error': 'Job not found'})}\n\n"
                break

            # Send progress update
            progress_data = {
                "job_id": job_id,
                "status": job["status"],
                "validated_count": job["validated_count"],
                "total_emails": job["total_emails"],
                "valid_count": job["valid_count"],
                "invalid_count": job["invalid_count"],
                "disposable_count": job.get("disposable_count", 0),
                "role_based_count": job.get("role_based_count", 0),
                "personal_count": job.get("personal_count", 0),
                "catchall_count": job.get("catchall_count", 0),
                "notice": job.get("notice"),
                "job_status": job["status"],
                "error": job.get("error"),
                "progress_percent": job_tracker.get_progress_percent(job_id),
                "time_remaining_seconds": job_tracker.estimate_time_remaining(job_id)
            }

            yield f"data: {json.dumps(progress_data)}\n\n"

            # If job is complete, send final update and close
            if job["status"] in ["completed", "failed"]:
                # Send final status with complete counts
                final_data = {
                    **progress_data,
                    "status": "done"
                }
                yield f"data: {json.dumps(final_data)}\n\n"
                break

            # Wait before next update
            time.sleep(1)

    return Response(
        stream_with_context(generate()),
        mimetype='text/event-stream',
        headers={
            'Cache-Control': 'no-cache',
            'X-Accel-Buffering': 'no'
        }
    )


@app.route('/validate', methods=['POST'])
@require_api_key
def validate_single():
    """Validate a single email address
    ---
    tags:
      - Email Validation
    security:
      - ApiKeyAuth: []
    parameters:
      - in: header
        name: X-API-Key
        schema:
          type: string
        required: false
        description: API key for authentication (required when API_AUTH_ENABLED=true)
    requestBody:
      required: true
      content:
        application/json:
          schema:
            type: object
            required:
              - email
            properties:
              email:
                type: string
                example: "user@example.com"
                description: Email address to validate
              include_smtp:
                type: boolean
                default: false
                description: Whether to include SMTP verification (slower)
    responses:
      200:
        description: Validation result
        content:
          application/json:
            schema:
              type: object
              properties:
                email:
                  type: string
                  example: "user@example.com"
                valid:
                  type: boolean
                  example: true
                checks:
                  type: object
                  properties:
                    syntax:
                      type: object
                    domain:
                      type: object
                    type:
                      type: object
                    smtp:
                      type: object
                errors:
                  type: array
                  items:
                    type: string
      400:
        description: Bad request
      401:
        description: Unauthorized (missing or invalid API key)
      429:
        description: Rate limit exceeded
      500:
        description: Server error
    """
    try:
        data = request.get_json()

        if not data or 'email' not in data:
            return jsonify({
                "error": "Missing 'email' field in request body"
            }), 400

        email = data['email']
        include_smtp = data.get('include_smtp', False)

        if not email or not isinstance(email, str):
            return jsonify({
                "error": "Invalid email format"
            }), 400

        result = validate_email_complete(email, include_smtp=include_smtp)

        return jsonify(result), 200

    except Exception as e:
        return jsonify({
            "error": f"Validation error: {str(e)}"
        }), 500


@app.route('/docs', methods=['GET'])
def api_docs():
    """API documentation entrypoint.

    - If Flasgger is installed, redirects to the interactive Swagger UI.
    - Otherwise, returns a JSON summary and setup instructions.
    """
    if swagger is not None:
        # Flasgger's default Swagger UI lives at /apidocs
        return redirect('/apidocs')

    return jsonify({
        "interactive_docs": False,
        "message": "Install 'flasgger' to enable interactive Swagger UI at /docs.",
        "install_command": "pip install flasgger",
        "integration_contract": {
            "version": INTEGRATION_CONTRACT_VERSION,
            "header": INTEGRATION_CONTRACT_HEADER,
            "change_policy": "additive",
        },
        "endpoints": [
            {"path": "/health", "method": "GET", "description": "Service health check"},
            {"path": "/validate", "method": "POST", "description": "Validate a single email"},
            {"path": "/upload", "method": "POST", "description": "Bulk file upload and validation"},
            {"path": "/api/webhook/validate", "method": "POST", "description": "CRM/webhook validation"},
            {"path": "/tracker/stats", "method": "GET", "description": "Email tracker statistics"},
            {"path": "/tracker/export", "method": "GET", "description": "Export tracked emails"},
            {"path": "/export", "method": "POST", "description": "Export validation results as CSV"},
            {"path": "/api/keys", "method": "GET/POST", "description": "Admin API key management"},
        ],
        "authentication": {
            "status": "configurable",
            "header": "X-API-Key",
            "query_param": "api_key",
            "query_param_enabled_when": "API_KEY_ALLOW_QUERY_PARAM=true (disabled by default in explicit production)",
            "enabled_when": "API_AUTH_ENABLED=true",
            "note": "When enabled, all core validation and tracker endpoints require a valid API key. Admins must set ADMIN_API_TOKEN to manage keys via /api/keys."
        },
        "webhook_security": {
            "legacy_signature_header": WEBHOOK_SIGNATURE_HEADER,
            "timestamp_header": WEBHOOK_TIMESTAMP_HEADER,
            "timestamped_signature_header": WEBHOOK_SIGNATURE_V2_HEADER,
            "required_when": "REQUIRE_WEBHOOK_SIGNATURES=true (defaults to true in explicit production)",
            "timestamp_required_when": "REQUIRE_WEBHOOK_TIMESTAMP=true",
        },
    }), 200


@app.route('/upload', methods=['POST'])
@require_api_key
def upload_file():
    """
    Upload and parse single or multiple files to extract and validate emails

    Form data:
    - files[]: One or more CSV, XLS, XLSX, ODS, or PDF files
    - validate: "true" to validate extracted emails (optional)
    - include_smtp: "true" to include SMTP checks (optional)
    - batch_size: Number of emails to process per batch (default: 1000)

    Response JSON:
    {
        "files_processed": 2,
        "total_emails_found": 5000,
        "file_results": [...],
        "all_emails": [...],
        "validation_results": [...],  // if validate=true
        "validation_summary": {...},
        "errors": []
    }
    """
    try:
        logger.info("File upload request received", extra={
            'endpoint': '/upload',
            'method': 'POST'
        })

        # Get all uploaded files
        files = request.files.getlist('files[]')

        # Fallback to single file upload for backward compatibility
        if not files:
            if 'file' in request.files:
                files = [request.files['file']]
            else:
                print("[UPLOAD] Error: No files provided")
                return jsonify({
                    "error": "No files provided"
                }), 400

        if not files or all(f.filename == '' for f in files):
            print("[UPLOAD] Error: No files selected")
            return jsonify({
                "error": "No files selected"
            }), 400

        print(f"[UPLOAD] Processing {len(files)} file(s)")

        # Configuration
        should_validate = request.form.get('validate', 'false').lower() == 'true'
        include_smtp = request.form.get('include_smtp', 'false').lower() == 'true'
        batch_size = int(request.form.get('batch_size', 1000))

        print(f"[UPLOAD] Config: validate={should_validate}, smtp={include_smtp}, batch_size={batch_size}")

        # Process all files
        all_emails = []
        file_results = []
        all_errors = []
        # Other columns of each email's original row, for the clean-list export
        source_columns: List[str] = []
        source_rows: Dict[str, Dict[str, Any]] = {}

        for idx, file in enumerate(files):
            if file.filename == '':
                continue

            if not allowed_file(file.filename):
                error_msg = f"File '{file.filename}' type not allowed"
                print(f"[UPLOAD] {error_msg}")
                all_errors.append(error_msg)
                continue

            try:
                # Read and parse file
                filename = secure_filename(file.filename)
                print(f"[UPLOAD] Processing file {idx+1}/{len(files)}: {filename}")

                file_content = file.read()
                file_size_mb = len(file_content) / (1024 * 1024)
                print(f"[UPLOAD] File size: {file_size_mb:.2f} MB")
                if file_size_mb > 10:
                    logger.warning("Large file upload", extra={"filename": filename, "size_mb": round(file_size_mb, 2)})

                parse_result = parse_file(file_content, filename)
                print(f"[UPLOAD] Parsed {filename}, found {len(parse_result.get('emails', []))} emails")

                # Extract file type from summary (new format) or fallback to old format
                summary = parse_result.get("summary", {})
                file_info_data = summary.get("file_info", {})
                extraction_stats = summary.get("extraction_stats", {})

                file_info = {
                    "filename": filename,
                    "file_type": file_info_data.get("file_type", parse_result.get("file_type", "unknown")),
                    "emails_found": extraction_stats.get("emails_extracted", len(parse_result.get("emails", []))),
                    "errors": parse_result.get("errors", []),
                    "summary": summary  # Include full summary for detailed info
                }

                file_results.append(file_info)

                # Extract email strings from new format (emails are now objects with metadata)
                emails_data = parse_result.get("emails", [])
                if emails_data and isinstance(emails_data[0], dict):
                    # New format: extract email strings
                    all_emails.extend([e["email"] for e in emails_data])
                    for column in parse_result.get("columns", []):
                        if column not in source_columns:
                            source_columns.append(column)
                    for e in emails_data:
                        if e.get("row"):
                            source_rows.setdefault(e["email"].lower().strip(), e["row"])
                else:
                    # Old format: emails are already strings
                    all_emails.extend(emails_data)

                if parse_result.get("errors"):
                    all_errors.extend([f"{filename}: {err}" for err in parse_result["errors"]])

            except Exception as e:
                all_errors.append(f"Error processing {file.filename}: {str(e)}")

        # Deduplicate emails across all files
        from modules.utils import deduplicate_emails
        all_emails = deduplicate_emails(all_emails)

        # Check for duplicates against historical database
        tracker = get_tracker()
        duplicate_check = tracker.check_duplicates(all_emails)

        # Separate new vs duplicate emails
        new_emails = duplicate_check["new_emails"]
        duplicate_emails = duplicate_check["duplicate_emails"]
        new_source_rows = {e: source_rows[e] for e in new_emails if e in source_rows}

        response = {
            "files_processed": len(file_results),
            "total_emails_found": len(all_emails),
            "new_emails_count": len(new_emails),
            "duplicate_emails_count": len(duplicate_emails),
            "file_results": file_results,
            "all_emails": all_emails[:100],  # Return first 100 for preview
            "new_emails": new_emails[:100],  # Preview of new emails
            "duplicate_emails": [d["email"] for d in duplicate_emails[:100]],  # Preview of duplicates
            "total_unique_emails": len(all_emails),
            "deduplication_info": {
                "emails_in_this_upload": len(all_emails),
                "new_emails_never_seen_before": len(new_emails),
                "duplicate_emails_already_in_database": len(duplicate_emails),
                "duplicate_details": duplicate_emails[:20]  # Show first 20 with details
            },
            "errors": all_errors
        }

        # Validate emails if requested (with batching for large datasets)
        # ONLY validate NEW emails to save time and resources
        if should_validate and new_emails:
            print(f"[UPLOAD] Starting validation of {len(new_emails)} new emails...")
            print(f"[UPLOAD] SMTP validation: {include_smtp}")

            # Validate ALL emails (no limits!)
            emails_to_validate = new_emails

            # Create job for progress tracking
            job_tracker = get_job_tracker()
            job_id = job_tracker.create_job(
                total_emails=len(emails_to_validate),
                session_info={
                    "files_processed": len(file_results),
                    "filenames": [f["filename"] for f in file_results],
                    "include_smtp": include_smtp,
                    "session_type": "bulk",
                    "source_columns": source_columns,
                },
            )
            response["job_id"] = job_id

            print(f"[UPLOAD] Created job {job_id} for {len(emails_to_validate)} emails (SMTP: {include_smtp})")

            # Initialize progress to 0 to show job has started
            job_tracker.update_progress(job_id, 0, 0, 0, 0, 0, 0)

            # Run validation in a background thread (with or without SMTP).
            print(
                f"[UPLOAD] Starting background validation for {len(emails_to_validate)} "
                f"emails (include_smtp={include_smtp})..."
            )
            print(f"[UPLOAD] Sample emails to validate: {emails_to_validate[:3]}")

            def thread_wrapper():
                try:
                    run_smtp_validation_background(
                        job_id,
                        emails_to_validate,
                        tracker,
                        include_smtp=include_smtp,
                        source_rows=new_source_rows,
                    )
                except Exception as e:
                    print(f"[UPLOAD] CRITICAL ERROR in background thread: {e}")
                    import traceback
                    traceback.print_exc()
                    job_tracker.complete_job(job_id, success=False, error=str(e))

            queued = dispatch_validation_job(thread_wrapper, job_name='upload_validation')
            print(f"[UPLOAD] Background validation dispatched for job {job_id}")
            print(f"[UPLOAD] Validation worker queued job: {queued}")

            # Return immediately with job_id - client will stream progress via SSE
            if include_smtp:
                response["message"] = "SMTP validation started in background"
            else:
                response["message"] = "Validation started in background (SMTP disabled)"

            response["validation_status"] = "in_progress"
            # total_emails_found already set in response dict above

            # Return early - validation happening in background
            return jsonify(response), 200
        elif should_validate and not new_emails:
            # All emails are duplicates
            response["validation_summary"] = {
                "message": "All emails are duplicates - no validation performed",
                "duplicates_skipped": len(duplicate_emails)
            }
        else:
            # Not validating, but still track the new emails
            if new_emails:
                session_info = {
                    "files_processed": len(file_results),
                    "filenames": [f["filename"] for f in file_results],
                    "validation_skipped": True,
                    "session_type": "bulk",
                }
                tracking_stats = tracker.track_emails(new_emails, None, session_info, source_rows=new_source_rows)
                response["tracking_stats"] = tracking_stats

        return jsonify(response), 200

    except Exception as e:
        import traceback
        error_details = traceback.format_exc()
        print(f"[UPLOAD] ERROR: {error_details}")
        return jsonify({
            "error": f"Upload processing error: {str(e)}"
        }), 500


@app.route('/api/webhook/validate', methods=['POST'])
@require_api_key
def webhook_validate():
    """CRM webhook endpoint for email validation with CRM integration support
    ---
    tags:
      - CRM Integration
    security:
      - ApiKeyAuth: []
    parameters:
      - in: header
        name: X-API-Key
        schema:
          type: string
        required: false
        description: API key for authentication
      - in: header
        name: X-Webhook-Signature
        schema:
          type: string
        required: false
        description: HMAC-SHA256 signature of request body (if WEBHOOK_SIGNING_SECRET is configured)
    requestBody:
      required: true
      content:
        application/json:
          schema:
            type: object
            properties:
              integration_mode:
                type: string
                enum: [single_use, crm]
                default: single_use
                description: Integration mode - use 'crm' for CRM integrations
              crm_vendor:
                type: string
                enum: [salesforce, hubspot, custom, other]
                default: other
                description: CRM vendor identifier
              crm_context:
                type: array
                description: CRM record metadata for mapping results back to CRM
                items:
                  type: object
                  properties:
                    record_id:
                      type: string
                      description: CRM record identifier
                    email:
                      type: string
                      description: Email address to validate
                    list_id:
                      type: string
                      description: Optional list/campaign identifier
              email:
                type: string
                description: Single email to validate
              emails:
                type: array
                items:
                  type: string
                description: Array of emails to validate
              file_url:
                type: string
                description: URL to remote file (CSV/XLS/XLSX/PDF) to download and process
              file_urls:
                type: array
                items:
                  type: string
                description: Array of remote file URLs
              include_smtp:
                type: boolean
                default: false
                description: Include SMTP verification
              response_format:
                type: string
                enum: [standard, segregated]
                default: standard
                description: Response format - 'segregated' returns separate lists (clean, catchall, invalid, etc.)
              include_catchall_in_clean:
                type: boolean
                default: false
                description: Include catch-all emails in clean list (only for segregated format)
              include_role_based_in_clean:
                type: boolean
                default: false
                description: Include role-based emails in clean list (only for segregated format)
              callback_url:
                type: string
                description: URL to receive async validation results
          examples:
            crm_integration:
              summary: CRM Integration Example
              value:
                integration_mode: crm
                crm_vendor: custom
                crm_context:
                  - record_id: "12345"
                    email: "user@example.com"
                    list_id: "prospects-2025-q1"
                callback_url: "https://your-crm.com/webhooks/email-validation"
                include_smtp: false
            simple_validation:
              summary: Simple Email Validation
              value:
                emails: ["user1@example.com", "user2@example.com"]
                include_smtp: false
    responses:
      200:
        description: Synchronous validation results (when no callback_url)
        content:
          application/json:
            schema:
              type: object
              properties:
                event:
                  type: string
                  example: "validation.completed"
                integration_mode:
                  type: string
                crm_vendor:
                  type: string
                summary:
                  type: object
                  properties:
                    total:
                      type: integer
                    valid:
                      type: integer
                    invalid:
                      type: integer
                records:
                  type: array
                  items:
                    type: object
                    properties:
                      email:
                        type: string
                      status:
                        type: string
                        enum: [valid, invalid]
                      crm_record_id:
                        type: string
                      checks:
                        type: object
                      errors:
                        type: array
      202:
        description: Accepted for async processing (when callback_url provided)
      400:
        description: Bad request
      401:
        description: Unauthorized
      429:
        description: Rate limit exceeded
    """
    data = None
    idempotency_key = None
    raw_body = request.get_data(cache=True) or b""
    request_hash = compute_request_hash(raw_body)

    try:
        # Optional webhook signature verification
        is_valid_sig, sig_error = verify_webhook_signature()
        if not is_valid_sig:
            return jsonify({
                "error": sig_error
            }), 401

        data = request.get_json()

        if not data:
            return jsonify({
                "error": "No JSON data provided"
            }), 400

        idempotency_key = get_request_idempotency_key(data)
        idempotent_response = get_idempotent_response(idempotency_key, request_hash)
        if idempotent_response is not None:
            return idempotent_response

        # Parse CRM request metadata
        crm_data = parse_crm_request(data)
        integration_mode = crm_data['integration_mode']
        crm_vendor = validate_crm_vendor(crm_data['crm_vendor'])
        crm_context = crm_data['crm_context']

        # Extract options
        include_smtp = data.get('include_smtp', False)
        callback_url = data.get('callback_url')
        callback_signature_secret = data.get('callback_signature_secret')

        # Extract emails from various possible formats
        emails = list(crm_data['emails'])  # Start with emails from crm_context
        file_results = []

        # Remote file URLs
        file_urls = []
        if data.get('file_url'):
            file_urls.append(data['file_url'])
        if isinstance(data.get('file_urls'), list):
            file_urls.extend([u for u in data['file_urls'] if u])

        for url in file_urls:
            try:
                file_content, filename = download_remote_file(url)
                parse_result = parse_file(file_content, filename)

                # Extract file type from summary (new format) or fallback to old format
                summary = parse_result.get("summary", {})
                file_info_data = summary.get("file_info", {})
                extraction_stats = summary.get("extraction_stats", {})

                file_results.append({
                    "source_url": url,
                    "filename": filename,
                    "file_type": file_info_data.get("file_type", parse_result.get("file_type", "unknown")),
                    "emails_found": extraction_stats.get("emails_extracted", len(parse_result.get("emails", []))),
                    "errors": parse_result.get("errors", []),
                })

                # Extract email strings from new format
                emails_data = parse_result.get("emails", [])
                if emails_data and isinstance(emails_data[0], dict):
                    # New format: extract email strings
                    emails.extend([e["email"] for e in emails_data])
                else:
                    # Old format: emails are already strings
                    emails.extend(emails_data)
            except Exception as e:
                file_results.append({
                    "source_url": url,
                    "error": f"Failed to download or parse remote file: {e}",
                    "emails_found": 0,
                })

        # Direct email field
        if 'email' in data:
            emails.append(data['email'])

        # Emails array
        if 'emails' in data and isinstance(data['emails'], list):
            emails.extend(data['emails'])

        # Nested contact object
        if 'contact' in data and isinstance(data['contact'], dict):
            if 'email' in data['contact']:
                emails.append(data['contact']['email'])

        # Data array (for bulk operations)
        if 'data' in data and isinstance(data['data'], list):
            for item in data['data']:
                if isinstance(item, dict) and 'email' in item:
                    emails.append(item['email'])
                elif isinstance(item, str):
                    emails.append(item)

        # Normalize and deduplicate emails
        from modules.utils import deduplicate_emails
        emails = deduplicate_emails(emails)

        if not emails:
            return jsonify({
                "error": "No email addresses found in request"
            }), 400

        # CRM flows never receive the same lead twice: drop emails already
        # seen in a previous upload/request before validating.
        duplicates_removed = 0
        if integration_mode == 'crm' or crm_context:
            duplicate_check = get_tracker().check_duplicates(emails)
            duplicates_removed = duplicate_check["duplicate_count"]
            emails = duplicate_check["new_emails"]

        record_operational_event(
            'webhook_received',
            status='received',
            idempotency_key=idempotency_key,
            request_hash=request_hash,
            integration_mode=integration_mode,
            crm_vendor=crm_vendor,
            callback_url=callback_url,
            email_count=len(emails),
        )

        # Validate all emails
        results = []
        from datetime import datetime
        tracker = get_tracker()

        results = []
        crm_session_start = datetime.now()

        for email in emails:
            if not email or not isinstance(email, str):
                continue

            # Fast path: obviously garbage -> disposable immediately
            is_obvious, reason = is_obviously_invalid(email)
            if is_obvious:
                checks = {
                    "syntax": {"valid": False, "errors": []},
                    "domain": {
                        "valid": False,
                        "has_mx": False,
                        "has_a": False,
                        "mx_records": [],
                        "errors": [],
                    },
                    "type": {
                        "is_disposable": True,
                        "is_role_based": False,
                        "email_type": "disposable",
                        "warnings": [],
                    },
                }
                errors = [
                    {
                        "code": reason or "obvious_invalid",
                        "message": "Obvious invalid pattern detected in CRM flow; marked disposable.",
                    }
                ]
                result = {
                    "email": email,
                    "valid": False,
                    "checks": checks,
                    "errors": errors,
                }
                results.append(result)
                continue

            # Normal validation with a second-pass retry if first pass is invalid
            result = validate_email_complete(email, include_smtp=include_smtp)
            if not result.get("valid"):
                second_result = validate_email_complete(email, include_smtp=include_smtp)
                if second_result.get("valid"):
                    # Rescued on second pass
                    meta = second_result.setdefault("meta", {})
                    meta["rescued_on_second_pass"] = True
                    result = second_result
                else:
                    # Still invalid after second attempt: treat as disposable
                    checks = result.setdefault("checks", {})
                    type_checks = checks.setdefault("type", {})
                    type_checks["is_disposable"] = True
                    if not type_checks.get("email_type"):
                        type_checks["email_type"] = "disposable"
                    errors = result.setdefault("errors", [])
                    errors.append(
                        {
                            "code": "failed_twice",
                            "message": "Invalid in CRM flow even after second validation; marked disposable.",
                        }
                    )

            results.append(result)

        # Run catch-all detection if SMTP was enabled
        if include_smtp:
            print(f"[CRM] Running catch-all detection for {len(emails)} emails...")

            # Build email-to-domain map for catch-all detection
            from modules.utils import extract_domain
            email_domain_map = {}
            for result in results:
                email = result.get("email")
                if not email:
                    continue
                domain = extract_domain(email)
                if domain and result.get("checks", {}).get("domain", {}).get("valid"):
                    mx_records = result.get("checks", {}).get("domain", {}).get("mx_records", [])
                    if mx_records:
                        email_domain_map[email] = {
                            "domain": domain,
                            "mx_records": mx_records
                        }

            # Check catch-all status for unique domains
            catchall_results = check_catchall_for_domains(
                email_domain_map,
                timeout=3,
                sender=None
            )
            print(f"[CRM] Catch-all check complete for {len(catchall_results)} domains")

            # Merge catch-all results into validation results
            for result in results:
                email = result.get("email")
                if not email:
                    continue
                domain = extract_domain(email)
                if domain and domain in catchall_results:
                    catchall_data = catchall_results[domain]
                    result.setdefault("checks", {})["catchall"] = {
                        "is_catchall": catchall_data.get("is_catchall", False),
                        "confidence": catchall_data.get("confidence", "low"),
                        "errors": catchall_data.get("errors", [])
                    }

                    if catchall_data.get("is_catchall") and catchall_data.get("confidence") == "high":
                        result.setdefault("warnings", []).append(
                            "Domain is catch-all - mailbox existence cannot be verified"
                        )

        # Track these emails so admin explorer stays in sync with CRM validations
        duration_ms = int((datetime.now() - crm_session_start).total_seconds() * 1000)
        tracker.track_emails(
            emails,
            results,
            {
                "session_type": "webhook",
                "integration_mode": integration_mode,
                "crm_vendor": crm_vendor,
                "duration_ms": duration_ms,
            },
        )

        # Build CRM-compatible response
        job_id = str(uuid4()) if callback_url else None
        event_type = get_crm_event_type(success=True, has_errors=False)

        # Check response format preference
        response_format = data.get('response_format', 'standard')

        if response_format == 'segregated':
            # Use new segregated response format
            include_catchall_in_clean = data.get('include_catchall_in_clean', False)
            include_role_based_in_clean = data.get('include_role_based_in_clean', False)

            response = build_segregated_crm_response(
                validation_results=results,
                crm_context=crm_context,
                integration_mode=integration_mode,
                crm_vendor=crm_vendor,
                job_id=job_id,
                include_catchall_in_clean=include_catchall_in_clean,
                include_role_based_in_clean=include_role_based_in_clean,
                event=event_type
            )
        else:
            # Use standard response format (backward compatible)
            response = build_crm_response(
                validation_results=results,
                crm_context=crm_context,
                integration_mode=integration_mode,
                crm_vendor=crm_vendor,
                job_id=job_id,
                event=event_type,
                include_role_based_in_clean=data.get('include_role_based_in_clean', False)
            )

        response["summary"]["duplicates_removed"] = duplicates_removed

        if file_results:
            response["files"] = file_results

        # If a callback_url is provided, send results asynchronously and
        # return an acknowledgment response with a job_id
        if callback_url:
            ack = {
                "status": "accepted",
                "job_id": job_id,
                "callback_url": callback_url,
                "contract": build_contract_metadata('async_ack'),
                "summary": response["summary"],
                "integration_mode": integration_mode,
                "crm_vendor": crm_vendor,
                "callback_security": {
                    "signed": bool(callback_signature_secret),
                    "legacy_signature_header": WEBHOOK_SIGNATURE_HEADER if callback_signature_secret else None,
                    "timestamp_header": WEBHOOK_TIMESTAMP_HEADER if callback_signature_secret else None,
                    "timestamped_signature_header": WEBHOOK_SIGNATURE_V2_HEADER if callback_signature_secret else None,
                },
            }
            store_idempotent_response(idempotency_key, request_hash, ack, 202)
            record_operational_event(
                'webhook_processed',
                status='accepted',
                idempotency_key=idempotency_key,
                request_hash=request_hash,
                integration_mode=integration_mode,
                crm_vendor=crm_vendor,
                callback_url=callback_url,
                email_count=len(emails),
                response_status=202,
                job_id=job_id,
                event=response.get('event'),
            )
            start_callback_delivery(
                callback_url,
                response,
                signature_secret=callback_signature_secret,
                delivery_context={
                    'source': 'webhook_validate',
                    'job_id': job_id,
                    'idempotency_key': idempotency_key,
                },
            )
            return build_contract_response(ack, 202)

        # Default: return results synchronously
        store_idempotent_response(idempotency_key, request_hash, response, 200)
        record_operational_event(
            'webhook_processed',
            status='completed',
            idempotency_key=idempotency_key,
            request_hash=request_hash,
            integration_mode=integration_mode,
            crm_vendor=crm_vendor,
            callback_url=callback_url,
            email_count=len(emails),
            response_status=200,
            job_id=job_id,
            event=response.get('event'),
        )
        return build_contract_response(response, 200)

    except Exception as e:
        # Build error response in CRM format
        error_event = get_crm_event_type(success=False, has_errors=True)
        error_response = {
            "event": error_event,
            "error": f"Webhook processing error: {str(e)}",
            "integration_mode": data.get('integration_mode', 'single_use') if data else 'single_use',
            "crm_vendor": data.get('crm_vendor', 'other') if data else 'other',
            "contract": build_contract_metadata('error'),
            "timestamp": time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        }
        store_idempotent_response(idempotency_key, request_hash, error_response, 500)
        record_operational_event(
            'webhook_processed',
            status='failed',
            idempotency_key=idempotency_key,
            request_hash=request_hash,
            integration_mode=data.get('integration_mode', 'single_use') if data else 'single_use',
            crm_vendor=data.get('crm_vendor', 'other') if data else 'other',
            callback_url=data.get('callback_url') if data else None,
            response_status=500,
            error=str(e),
            event=error_event,
        )

        # If callback_url was provided, try to notify about the failure
        if data and data.get('callback_url'):
            try:
                start_callback_delivery(
                    data['callback_url'],
                    error_response,
                    signature_secret=data.get('callback_signature_secret'),
                    delivery_context={
                        'source': 'webhook_validate',
                        'idempotency_key': idempotency_key,
                    },
                )
            except:
                pass  # Best effort

        return build_contract_response(error_response, 500)


# ============================================================================
# HELPER FUNCTIONS FOR CRM S3 DELIVERY
# ============================================================================

def upload_to_s3(upload_id: str, segregated_lists: Dict[str, List], s3_config: Dict[str, Any]) -> Dict[str, Any]:
    """Upload segregated lists to S3"""
    try:
        s3_delivery = S3Delivery(s3_config)
        upload_lists = s3_config.get('upload_lists', {})

        s3_results = {}

        # Upload each list type if enabled
        for list_type, records in segregated_lists.items():
            should_upload = upload_lists.get(list_type, False)

            # Clean list is always uploaded by default
            if list_type == 'clean':
                should_upload = True

            if should_upload and records:
                result = s3_delivery.upload_list(
                    upload_id=upload_id,
                    list_type=list_type,
                    records=records
                )
                s3_results[list_type] = result

        return s3_results

    except S3DeliveryError as e:
        raise Exception(f"S3 delivery error: {str(e)}")
    except Exception as e:
        raise Exception(f"Unexpected S3 error: {str(e)}")


def send_crm_callback(callback_url: str, response_data: Dict[str, Any], settings: Dict[str, Any],
                      max_retries: int = 3, backoff_factor: float = 1.5, timeout: int = 10):
    """Send callback to CRM webhook with retry-with-backoff and dead-letter logging."""
    payload = json.dumps(response_data).encode('utf-8')
    signature_secret = settings.get('callback_signature_secret')

    for attempt in range(1, max_retries + 1):
        try:
            headers = {
                'Content-Type': 'application/json',
                INTEGRATION_CONTRACT_HEADER: INTEGRATION_CONTRACT_VERSION,
            }
            if signature_secret:
                timestamp = str(int(time.time()))
                headers[WEBHOOK_SIGNATURE_HEADER] = compute_webhook_signature(signature_secret, payload)
                headers[WEBHOOK_TIMESTAMP_HEADER] = timestamp
                headers[WEBHOOK_SIGNATURE_V2_HEADER] = compute_webhook_signature(
                    signature_secret, payload, timestamp=timestamp,
                )

            req = urllib.request.Request(callback_url, data=payload, headers=headers, method='POST')
            with urllib.request.urlopen(req, timeout=timeout) as response:
                record_operational_event(
                    'callback_delivery',
                    status='delivered',
                    callback_url=callback_url,
                    attempt=attempt,
                    status_code=response.status,
                    source='crm_callback',
                    job_id=response_data.get('job_id'),
                    event=response_data.get('event'),
                )
                logger.info("CRM callback delivered", extra={
                    'callback_url': callback_url,
                    'status_code': response.status,
                    'attempt': attempt,
                })
                return  # success

        except Exception as e:
            if attempt == max_retries:
                record_operational_event(
                    'callback_delivery',
                    status='failed',
                    callback_url=callback_url,
                    attempt=attempt,
                    error=str(e),
                    source='crm_callback',
                    job_id=response_data.get('job_id'),
                    event=response_data.get('event'),
                )
                logger.error("CRM callback dead-lettered", extra={
                    'callback_url': callback_url,
                    'attempts': max_retries,
                    'error': str(e),
                    'dead_letter': True,
                })
            else:
                sleep_time = backoff_factor ** (attempt - 1)
                record_operational_event(
                    'callback_delivery',
                    status='retrying',
                    callback_url=callback_url,
                    attempt=attempt,
                    sleep_seconds=sleep_time,
                    error=str(e),
                    source='crm_callback',
                    job_id=response_data.get('job_id'),
                    event=response_data.get('event'),
                )
                logger.warning("CRM callback delivery retry scheduled", extra={
                    'callback_url': callback_url,
                    'attempt': attempt,
                    'sleep_seconds': sleep_time,
                })
                time.sleep(sleep_time)


def start_crm_callback_delivery(callback_url: str, response_data: Dict[str, Any], settings: Dict[str, Any]) -> None:
    """Queue CRM callback delivery so background validation is not blocked on I/O."""
    dispatch_outbound_delivery(
        send_crm_callback,
        callback_url,
        response_data,
        settings,
        job_name='crm_callback_delivery',
    )


# ============================================================================
# NEW CRM INTEGRATION ENDPOINTS (Manual & Auto Validation with S3 Delivery)
# ============================================================================

@app.route('/api/crm/leads/upload', methods=['POST'])
@require_api_key
def crm_upload_leads():
    """
    Upload leads for validation (Manual or Auto mode)

    Request body:
    {
        "crm_id": "salesforce_acme_corp",
        "crm_vendor": "salesforce",
        "validation_mode": "manual" or "auto",
        "emails": ["email1@example.com", "email2@example.com"],
        "crm_context": [
            {"record_id": "001", "email": "email1@example.com", "name": "John Doe"},
            {"record_id": "002", "email": "email2@example.com", "name": "Jane Smith"}
        ]
    }

    Returns:
        Upload record with upload_id and status
    """
    try:
        data = request.get_json()

        if not data:
            return jsonify({"error": "Request body is required"}), 400

        # Extract required fields
        crm_id = data.get('crm_id')
        crm_vendor = data.get('crm_vendor', 'other')
        validation_mode = data.get('validation_mode', 'manual')
        emails = list(data.get('emails', []))
        crm_context = data.get('crm_context', [])

        # Auto-derive emails from crm_context when not supplied explicitly.
        # Supports both the legacy single-email field and the new multi-email field:
        #   Legacy:  {"record_id": "001", "email": "a@x.com"}
        #   Multi:   {"record_id": "001", "emails": ["a@x.com", "b@x.com"]}
        if not emails and isinstance(crm_context, list):
            for record in crm_context:
                if not isinstance(record, dict):
                    continue
                if isinstance(record.get('emails'), list):
                    emails.extend([str(e).strip().lower() for e in record['emails'] if e])
                elif record.get('email'):
                    emails.append(str(record['email']).strip().lower())

        # Validate inputs
        if not crm_id:
            return jsonify({"error": "crm_id is required"}), 400

        if not emails:
            return jsonify({"error": "emails array is required (or supply crm_context with email/emails fields)"}), 400

        if validation_mode not in ['manual', 'auto']:
            return jsonify({"error": "validation_mode must be 'manual' or 'auto'"}), 400

        # Get CRM configuration
        config_manager = get_crm_config_manager()
        crm_config = config_manager.get_config(crm_id)

        if not crm_config:
            return jsonify({
                "error": f"CRM configuration not found for crm_id: {crm_id}",
                "hint": "Create CRM configuration first using /api/crm/config endpoint"
            }), 404

        # Check if auto-validation is allowed
        if validation_mode == 'auto':
            premium_features = crm_config.get('premium_features', {})
            if not premium_features.get('auto_validate', False):
                return jsonify({
                    "error": "Auto-validation is not enabled for this CRM",
                    "hint": "Enable auto_validate premium feature in CRM configuration"
                }), 403

        # Never send the same lead to the CRM twice: drop duplicates within
        # this upload and emails already seen in previous uploads.
        from modules.utils import deduplicate_emails
        duplicate_check = get_tracker().check_duplicates(deduplicate_emails(emails))
        duplicates_removed = len(emails) - duplicate_check["new_count"]
        emails = duplicate_check["new_emails"]

        if not emails:
            return jsonify({
                "success": True,
                "upload_id": None,
                "status": "no_new_leads",
                "validation_mode": validation_mode,
                "email_count": 0,
                "duplicates_removed": duplicates_removed,
                "message": "All emails in this upload were already received previously; nothing to validate."
            }), 200

        # Create upload record
        lead_manager = get_lead_manager()
        settings = crm_config.get('settings', {})

        upload = lead_manager.create_upload(
            crm_id=crm_id,
            crm_vendor=crm_vendor,
            emails=emails,
            crm_context=crm_context,
            validation_mode=validation_mode,
            settings=settings
        )

        # If auto-validation mode, trigger validation immediately
        if validation_mode == 'auto':
            # Create validation job
            job_tracker = get_job_tracker()
            job_id = f"job_{uuid4().hex[:12]}"

            job_tracker.create_job(
                job_id=job_id,
                total_emails=len(emails),
                session_info={
                    'upload_id': upload['upload_id'],
                    'crm_id': crm_id,
                    'validation_mode': 'auto'
                }
            )

            # Update upload with job_id
            lead_manager.start_validation(upload['upload_id'], job_id)

            # Start background validation
            include_smtp = settings.get('enable_smtp', True) and SMTP_ENABLED

            def run_auto_validation():
                """Run validation and S3 delivery in background"""
                try:
                    # Run validation
                    run_smtp_validation_background(
                        job_id=job_id,
                        emails_to_validate=emails,
                        tracker=get_tracker(),
                        include_smtp=include_smtp
                    )

                    # Get validation results
                    job = job_tracker.get_job(job_id)
                    if not job or not job.get('success'):
                        lead_manager.fail_validation(
                            upload['upload_id'],
                            error="Validation job failed"
                        )
                        return

                    # Get tracked results
                    tracker = get_tracker()
                    validation_results = []
                    for email in emails:
                        result = tracker.get_email(email)
                        if result:
                            validation_results.append(result)

                    # Segregate results
                    include_catchall_in_clean = settings.get('include_catchall_in_clean', False)
                    include_role_based_in_clean = settings.get('include_role_based_in_clean', False)

                    # Build segregated response
                    response = build_segregated_crm_response(
                        validation_results=validation_results,
                        crm_context=crm_context,
                        integration_mode='crm',
                        crm_vendor=crm_vendor,
                        upload_id=upload['upload_id'],
                        job_id=job_id,
                        include_catchall_in_clean=include_catchall_in_clean,
                        include_role_based_in_clean=include_role_based_in_clean
                    )

                    # S3 delivery if enabled
                    s3_delivery_info = None
                    s3_config = settings.get('s3_delivery', {})
                    if s3_config.get('enabled', False):
                        try:
                            s3_delivery_info = upload_to_s3(
                                upload_id=upload['upload_id'],
                                segregated_lists=response['lists'],
                                s3_config=s3_config
                            )
                        except Exception as e:
                            print(f"[ERROR] S3 delivery failed: {e}")

                    # Complete upload
                    lead_manager.complete_validation(
                        upload['upload_id'],
                        results=response,
                        s3_delivery=s3_delivery_info
                    )

                    # Send callback if configured
                    callback_url = settings.get('callback_url')
                    if callback_url:
                        start_crm_callback_delivery(callback_url, response, settings)

                except Exception as e:
                    print(f"[ERROR] Auto-validation failed: {e}")
                    lead_manager.fail_validation(upload['upload_id'], error=str(e))

            # Queue background validation
            dispatch_validation_job(run_auto_validation, job_name='crm_auto_validation')

            return jsonify({
                "success": True,
                "upload_id": upload['upload_id'],
                "job_id": job_id,
                "status": "validating",
                "validation_mode": "auto",
                "email_count": len(emails),
                "duplicates_removed": duplicates_removed,
                "message": "Auto-validation started. Check status at /api/crm/leads/{upload_id}/status"
            }), 202

        # Manual mode - return upload record
        return jsonify({
            "success": True,
            "upload_id": upload['upload_id'],
            "status": "pending_validation",
            "validation_mode": "manual",
            "email_count": len(emails),
            "duplicates_removed": duplicates_removed,
            "message": "Upload created. Trigger validation with POST /api/crm/leads/{upload_id}/validate"
        }), 201

    except Exception as e:
        print(f"[ERROR] Upload leads failed: {e}")
        return jsonify({"error": f"Upload failed: {str(e)}"}), 500


@app.route('/api/crm/leads/<upload_id>/validate', methods=['POST'])
@require_api_key
def crm_validate_leads(upload_id):
    """
    Trigger validation for uploaded leads (Manual mode only)

    Returns:
        Job information and status
    """
    try:
        lead_manager = get_lead_manager()
        upload = lead_manager.get_upload(upload_id)

        if not upload:
            return jsonify({"error": f"Upload not found: {upload_id}"}), 404

        # Check if already validating or completed
        status = upload.get('status')
        if status == 'validating':
            return jsonify({
                "error": "Validation already in progress",
                "upload_id": upload_id,
                "job_id": upload.get('job_id'),
                "status": status
            }), 409

        if status == 'completed':
            return jsonify({
                "error": "Validation already completed",
                "upload_id": upload_id,
                "status": status,
                "hint": "Get results at /api/crm/leads/{upload_id}/results"
            }), 409

        # Check if manual mode
        if upload.get('validation_mode') != 'manual':
            return jsonify({
                "error": "This upload is in auto-validation mode",
                "upload_id": upload_id,
                "validation_mode": upload.get('validation_mode')
            }), 400

        # Create validation job
        job_tracker = get_job_tracker()
        job_id = f"job_{uuid4().hex[:12]}"
        emails = upload.get('emails', [])

        job_tracker.create_job(
            job_id=job_id,
            total_emails=len(emails),
            session_info={
                'upload_id': upload_id,
                'crm_id': upload.get('crm_id'),
                'validation_mode': 'manual'
            }
        )

        # Update upload status
        lead_manager.start_validation(upload_id, job_id)

        # Get settings
        settings = upload.get('settings', {})
        include_smtp = settings.get('enable_smtp', True) and SMTP_ENABLED

        # Start background validation
        def run_manual_validation():
            """Run validation and S3 delivery in background"""
            try:
                # Run validation
                run_smtp_validation_background(
                    job_id=job_id,
                    emails_to_validate=emails,
                    tracker=get_tracker(),
                    include_smtp=include_smtp
                )

                # Get validation results
                job = job_tracker.get_job(job_id)
                if not job or not job.get('success'):
                    lead_manager.fail_validation(
                        upload_id,
                        error="Validation job failed"
                    )
                    return

                # Get tracked results
                tracker = get_tracker()
                validation_results = []
                for email in emails:
                    result = tracker.get_email(email)
                    if result:
                        validation_results.append(result)

                # Build segregated response
                include_catchall_in_clean = settings.get('include_catchall_in_clean', False)
                include_role_based_in_clean = settings.get('include_role_based_in_clean', False)

                response = build_segregated_crm_response(
                    validation_results=validation_results,
                    crm_context=upload.get('crm_context', []),
                    integration_mode='crm',
                    crm_vendor=upload.get('crm_vendor', 'other'),
                    upload_id=upload_id,
                    job_id=job_id,
                    include_catchall_in_clean=include_catchall_in_clean,
                    include_role_based_in_clean=include_role_based_in_clean
                )

                # S3 delivery if enabled
                s3_delivery_info = None
                s3_config = settings.get('s3_delivery', {})
                if s3_config.get('enabled', False):
                    try:
                        s3_delivery_info = upload_to_s3(
                            upload_id=upload_id,
                            segregated_lists=response['lists'],
                            s3_config=s3_config
                        )
                    except Exception as e:
                        print(f"[ERROR] S3 delivery failed: {e}")

                # Complete upload
                lead_manager.complete_validation(
                    upload_id,
                    results=response,
                    s3_delivery=s3_delivery_info
                )

                # Send callback if configured
                callback_url = settings.get('callback_url')
                if callback_url:
                    start_crm_callback_delivery(callback_url, response, settings)

            except Exception as e:
                print(f"[ERROR] Manual validation failed: {e}")
                lead_manager.fail_validation(upload_id, error=str(e))

        # Queue background validation
        dispatch_validation_job(run_manual_validation, job_name='crm_manual_validation')

        return jsonify({
            "success": True,
            "upload_id": upload_id,
            "job_id": job_id,
            "status": "validating",
            "email_count": len(emails),
            "message": "Validation started. Check status at /api/crm/leads/{upload_id}/status"
        }), 202

    except Exception as e:
        print(f"[ERROR] Validate leads failed: {e}")
        return jsonify({"error": f"Validation failed: {str(e)}"}), 500


@app.route('/api/crm/leads/<upload_id>/status', methods=['GET'])
@require_api_key
def crm_get_upload_status(upload_id):
    """Get upload and validation status"""
    try:
        lead_manager = get_lead_manager()
        upload = lead_manager.get_upload(upload_id)

        if not upload:
            return jsonify({"error": f"Upload not found: {upload_id}"}), 404

        # Build status response
        response = {
            "upload_id": upload_id,
            "status": upload.get('status'),
            "validation_mode": upload.get('validation_mode'),
            "email_count": upload.get('email_count'),
            "created_at": upload.get('created_at'),
            "updated_at": upload.get('updated_at')
        }

        # Add job progress if validating
        if upload.get('status') == 'validating' and upload.get('job_id'):
            job_tracker = get_job_tracker()
            job = job_tracker.get_job(upload['job_id'])
            if job:
                response['job'] = {
                    'job_id': upload['job_id'],
                    'progress': job.get('progress', 0),
                    'status': job.get('status'),
                    'completed': job.get('completed', 0),
                    'total': job.get('total', 0)
                }

        # Add summary if completed
        if upload.get('status') == 'completed' and upload.get('results'):
            results = upload['results']
            response['summary'] = results.get('summary', {})
            response['validated_at'] = upload.get('validated_at')

            # Add S3 delivery info if available
            if upload.get('s3_delivery'):
                response['s3_delivery'] = upload['s3_delivery']

        # Add error if failed
        if upload.get('status') == 'failed':
            response['error'] = upload.get('error')

        return jsonify(response), 200

    except Exception as e:
        print(f"[ERROR] Get upload status failed: {e}")
        return jsonify({"error": f"Status check failed: {str(e)}"}), 500


@app.route('/api/crm/leads/<upload_id>/results', methods=['GET'])
@require_api_key
def crm_get_upload_results(upload_id):
    """Get validation results for upload"""
    try:
        lead_manager = get_lead_manager()
        upload = lead_manager.get_upload(upload_id)

        if not upload:
            return jsonify({"error": f"Upload not found: {upload_id}"}), 404

        if upload.get('status') != 'completed':
            return jsonify({
                "error": "Validation not completed yet",
                "upload_id": upload_id,
                "status": upload.get('status'),
                "hint": "Check status at /api/crm/leads/{upload_id}/status"
            }), 409

        # Return full results
        results = upload.get('results', {})

        # Add S3 delivery info
        if upload.get('s3_delivery'):
            results['s3_delivery'] = upload['s3_delivery']

        return jsonify(results), 200

    except Exception as e:
        print(f"[ERROR] Get upload results failed: {e}")
        return jsonify({"error": f"Results retrieval failed: {str(e)}"}), 500


@app.route('/api/crm/config', methods=['POST'])
@require_api_key
def crm_create_config():
    """
    Create CRM configuration

    Request body:
    {
        "crm_id": "salesforce_acme_corp",
        "crm_vendor": "salesforce",
        "api_key": "sk_live_...",
        "settings": {
            "auto_validate": false,
            "enable_smtp": true,
            "enable_catchall": true,
            "include_catchall_in_clean": false,
            "include_role_based_in_clean": false,
            "callback_url": "https://crm.example.com/webhook",
            "s3_delivery": {
                "enabled": true,
                "bucket_name": "acme-validated-leads",
                "region": "us-east-1",
                "access_key_id": "AKIA...",
                "secret_access_key": "...",
                "upload_lists": {
                    "clean": true,
                    "catchall": false,
                    "invalid": false
                }
            }
        },
        "premium_features": {
            "auto_validate": false,
            "s3_delivery": true
        }
    }
    """
    try:
        data = request.get_json()

        if not data:
            return jsonify({"error": "Request body is required"}), 400

        crm_id = data.get('crm_id')
        if not crm_id:
            return jsonify({"error": "crm_id is required"}), 400

        # Create configuration
        config_manager = get_crm_config_manager()

        # Check if config already exists
        existing = config_manager.get_config(crm_id)
        if existing:
            return jsonify({
                "error": f"Configuration already exists for crm_id: {crm_id}",
                "hint": "Use PUT /api/crm/config/{crm_id} to update"
            }), 409

        # Test S3 connection if S3 delivery is enabled
        s3_config = data.get('settings', {}).get('s3_delivery', {})
        if s3_config.get('enabled', False):
            try:
                s3_delivery = S3Delivery(s3_config)
                test_result = s3_delivery.test_connection()
                if not test_result.get('success'):
                    return jsonify({
                        "error": "S3 connection test failed",
                        "details": test_result.get('error')
                    }), 400
            except S3DeliveryError as e:
                return jsonify({
                    "error": "Invalid S3 configuration",
                    "details": str(e)
                }), 400

        # Create config
        config = config_manager.create_config(crm_id, data)

        # Remove sensitive data from response
        if 's3_delivery' in config.get('settings', {}):
            s3_settings = config['settings']['s3_delivery']
            if 'secret_access_key' in s3_settings:
                del s3_settings['secret_access_key']
            if 'secret_access_key_encrypted' in s3_settings:
                s3_settings['secret_access_key_encrypted'] = '***ENCRYPTED***'

        return jsonify({
            "success": True,
            "config": config,
            "message": "CRM configuration created successfully"
        }), 201

    except Exception as e:
        print(f"[ERROR] Create CRM config failed: {e}")
        return jsonify({"error": f"Configuration creation failed: {str(e)}"}), 500


@app.route('/api/crm/config/<crm_id>', methods=['GET'])
@require_api_key
def crm_get_config(crm_id):
    """Get CRM configuration"""
    try:
        config_manager = get_crm_config_manager()
        config = config_manager.get_config(crm_id)

        if not config:
            return jsonify({"error": f"Configuration not found for crm_id: {crm_id}"}), 404

        # Remove sensitive data from response
        if 's3_delivery' in config.get('settings', {}):
            s3_settings = config['settings']['s3_delivery']
            if 'secret_access_key' in s3_settings:
                del s3_settings['secret_access_key']
            if 'secret_access_key_encrypted' in s3_settings:
                s3_settings['secret_access_key_encrypted'] = '***ENCRYPTED***'

        return jsonify(config), 200

    except Exception as e:
        print(f"[ERROR] Get CRM config failed: {e}")
        return jsonify({"error": f"Configuration retrieval failed: {str(e)}"}), 500


@app.route('/api/crm/config/<crm_id>', methods=['PUT'])
@require_api_key
def crm_update_config(crm_id):
    """Update CRM configuration"""
    try:
        data = request.get_json()

        if not data:
            return jsonify({"error": "Request body is required"}), 400

        config_manager = get_crm_config_manager()

        # Check if config exists
        existing = config_manager.get_config(crm_id)
        if not existing:
            return jsonify({
                "error": f"Configuration not found for crm_id: {crm_id}",
                "hint": "Use POST /api/crm/config to create"
            }), 404

        # Test S3 connection if S3 settings are being updated
        if 'settings' in data and 's3_delivery' in data['settings']:
            s3_config = data['settings']['s3_delivery']
            if s3_config.get('enabled', False):
                try:
                    s3_delivery = S3Delivery(s3_config)
                    test_result = s3_delivery.test_connection()
                    if not test_result.get('success'):
                        return jsonify({
                            "error": "S3 connection test failed",
                            "details": test_result.get('error')
                        }), 400
                except S3DeliveryError as e:
                    return jsonify({
                        "error": "Invalid S3 configuration",
                        "details": str(e)
                    }), 400

        # Update config
        config = config_manager.update_config(crm_id, data)

        # Remove sensitive data from response
        if 's3_delivery' in config.get('settings', {}):
            s3_settings = config['settings']['s3_delivery']
            if 'secret_access_key' in s3_settings:
                del s3_settings['secret_access_key']
            if 'secret_access_key_encrypted' in s3_settings:
                s3_settings['secret_access_key_encrypted'] = '***ENCRYPTED***'

        return jsonify({
            "success": True,
            "config": config,
            "message": "CRM configuration updated successfully"
        }), 200

    except Exception as e:
        print(f"[ERROR] Update CRM config failed: {e}")
        return jsonify({"error": f"Configuration update failed: {str(e)}"}), 500


@app.route('/tracker/stats', methods=['GET'])
@require_api_key
def get_tracker_stats():
    """
    Get email tracker statistics

    Returns:
        JSON with tracking statistics including catch-all and email type breakdowns
    """
    try:
        tracker = get_tracker()
        stats = tracker.get_stats()

        # Add detailed email type statistics
        emails_data = tracker.data.get("emails", {})
        stats["catchall_count"] = sum(1 for e in emails_data.values() if e.get('is_catchall') is True)
        stats["disposable_count"] = sum(1 for e in emails_data.values() if e.get('is_disposable') is True)
        stats["role_based_count"] = sum(1 for e in emails_data.values() if e.get('is_role_based') is True)
        stats["valid_count"] = sum(1 for e in emails_data.values() if e.get('valid') is True)
        stats["invalid_count"] = sum(1 for e in emails_data.values() if e.get('valid') is False)

        return jsonify({
            "success": True,
            "stats": stats
        }), 200

    except Exception as e:
        return jsonify({
            "error": f"Error getting tracker stats: {str(e)}"
        }), 500


@app.route('/tracker/export', methods=['GET'])
@require_api_key
def export_tracked_emails():
    """
    Export all tracked emails

    Query params:
    - valid_only: "true" to export only validated emails (json format)
    - format: "json" or "csv" (default: json). CSV contains only good
      emails (valid and kept role-based).

    Returns:
        List of tracked emails
    """
    try:
        tracker = get_tracker()
        valid_only = request.args.get('valid_only', 'false').lower() == 'true'
        export_format = request.args.get('format', 'json').lower()

        if export_format == 'csv':
            return _good_emails_csv_response(tracker.get_good_emails(), 'tracked_emails.csv')
        else:
            emails = tracker.export_emails(valid_only=valid_only)
            return jsonify({
                "success": True,
                "total_emails": len(emails),
                "emails": emails
            }), 200

    except Exception as e:
        return jsonify({
            "error": f"Error exporting emails: {str(e)}"
        }), 500


@app.route('/tracker/clear', methods=['POST'])
@require_api_key
def clear_tracker():
    """
    Clear all tracked emails (use with caution!)

    Requires confirmation in request body:
    {
        "confirm": "CLEAR_ALL_DATA"
    }
    """
    try:
        data = request.get_json()

        if not data or data.get('confirm') != 'CLEAR_ALL_DATA':
            return jsonify({
                "error": "Confirmation required. Send {\"confirm\": \"CLEAR_ALL_DATA\"} to proceed."
            }), 400

        tracker = get_tracker()
        tracker.clear_database()

        return jsonify({
            "success": True,
            "message": "All tracked emails have been cleared"
        }), 200

    except Exception as e:
        return jsonify({
            "error": f"Error clearing tracker: {str(e)}"
        }), 500


@app.route('/export', methods=['POST'])
@require_api_key
def export_results():
    """Export validation results as CSV.

    Request JSON:
        {
            "results": [...],  // Array of validation results
            "format": "csv"    // Export format (currently only CSV)
        }

    Returns CSV file download.
    """
    try:
        data = request.get_json()

        if not data or 'results' not in data:
            return jsonify({
                "error": "Missing 'results' in request body"
            }), 400

        results = data['results']
        export_format = data.get('format', 'csv').lower()

        if export_format != 'csv':
            return jsonify({
                "error": "Only CSV format is currently supported"
            }), 400

        # Generate CSV
        import io
        import csv

        output = io.StringIO()
        writer = csv.writer(output)

        # Write header
        writer.writerow([
            'Email', 'Valid', 'Syntax Valid', 'Domain Valid',
            'Email Type', 'Is Disposable', 'Is Role-Based', 'Errors'
        ])

        # Write data
        for result in results:
            email = result.get('email', '')
            valid = result.get('valid', False)
            checks = result.get('checks', {})

            syntax_valid = checks.get('syntax', {}).get('valid', False)
            domain_valid = checks.get('domain', {}).get('valid', False)

            type_info = checks.get('type', {})
            email_type = type_info.get('email_type', 'unknown')
            is_disposable = type_info.get('is_disposable', False)
            is_role_based = type_info.get('is_role_based', False)

            errors = '; '.join(result.get('errors', []))

            writer.writerow([
                email, valid, syntax_valid, domain_valid,
                email_type, is_disposable, is_role_based, errors
            ])

        # Prepare response
        output.seek(0)
        from flask import make_response

        response = make_response(output.getvalue())
        response.headers['Content-Type'] = 'text/csv'
        response.headers['Content-Disposition'] = 'attachment; filename=validation_results.csv'

        return response

    except Exception as e:
        return jsonify({
            "error": f"Export error: {str(e)}"
        }), 500


# ============================================================================
# SELF-SERVICE KEY ENDPOINTS  (authenticated caller manages their own key)
# ============================================================================

@app.route('/api/keys/self', methods=['GET'])
@require_api_key
def get_self_key_info():
    """Return metadata for the API key making this request.

    Switchbox (or any integrator) can use this to inspect their current
    rate limit, usage totals, and key status without contacting the admin.

    Authentication: X-API-Key header (same key used for all other endpoints)
    """
    resolved = resolve_request_key()
    if not resolved:
        return jsonify({"error": "Unable to resolve API key"}), 401

    key_id, _ = resolved
    manager = get_key_manager()
    usage = manager.get_usage(key_id)
    if not usage:
        return jsonify({"error": "Key not found"}), 404

    # Return everything except the key hash
    safe = {k: v for k, v in usage.items() if k != "key_hash"}
    safe["key_id"] = key_id
    return jsonify({"key": safe}), 200


@app.route('/api/keys/self/rate-limit', methods=['PATCH'])
@require_api_key
def update_self_rate_limit():
    """Update the rate limit for the API key making this request.

    Switchbox can call this to adjust their own throughput cap without
    needing to contact the platform admin.

    Body:
        { "rate_limit_per_minute": 200 }

    Authentication: X-API-Key header
    """
    resolved = resolve_request_key()
    if not resolved:
        return jsonify({"error": "Unable to resolve API key"}), 401

    key_id, _ = resolved

    body = request.get_json(silent=True) or {}
    new_limit_raw = body.get("rate_limit_per_minute")

    if new_limit_raw is None:
        return jsonify({"error": "Missing required field: rate_limit_per_minute"}), 400

    try:
        new_limit = int(new_limit_raw)
    except (TypeError, ValueError):
        return jsonify({"error": "rate_limit_per_minute must be an integer"}), 400

    if new_limit < 1:
        return jsonify({"error": "rate_limit_per_minute must be at least 1"}), 400

    manager = get_key_manager()
    if not manager.update_rate_limit(key_id, new_limit):
        return jsonify({"error": "Key not found"}), 404

    return jsonify({
        "success": True,
        "key_id": key_id,
        "rate_limit_per_minute": new_limit,
    }), 200


@app.route('/api/keys', methods=['POST'])
def create_api_key_legacy():
    """Create a new API key (admin-only) - Legacy endpoint.

    Requires the X-Admin-Token header to match ADMIN_API_TOKEN env var.
    """
    admin_token = os.getenv('ADMIN_API_TOKEN')
    if not admin_token or request.headers.get('X-Admin-Token') != admin_token:
        return jsonify({"error": "Unauthorized"}), 401

    data = request.get_json() or {}
    name = data.get('name', 'default')
    rate_raw = data.get('rate_limit_per_minute', 60)
    try:
        rate_limit = int(rate_raw)
    except (TypeError, ValueError):
        rate_limit = 60

    manager = get_key_manager()
    result = manager.generate_key(name=name, rate_limit_per_minute=rate_limit)
    return jsonify(result), 201


@app.route('/api/keys', methods=['GET'])
def list_api_keys_legacy():
    """List existing API keys (admin-only, secret not included) - Legacy endpoint."""
    admin_token = os.getenv('ADMIN_API_TOKEN')
    if not admin_token or request.headers.get('X-Admin-Token') != admin_token:
        return jsonify({"error": "Unauthorized"}), 401

    manager = get_key_manager()
    return jsonify({"keys": manager.list_keys()}), 200


@app.route('/api/keys/<key_id>', methods=['DELETE'])
def revoke_api_key_legacy(key_id):
    """Revoke (deactivate) an API key (admin-only) - Legacy endpoint."""
    admin_token = os.getenv('ADMIN_API_TOKEN')
    if not admin_token or request.headers.get('X-Admin-Token') != admin_token:
        return jsonify({"error": "Unauthorized"}), 401

    manager = get_key_manager()
    if not manager.revoke_key(key_id):
        return jsonify({"error": "API key not found"}), 404

    return jsonify({"success": True, "key_id": key_id}), 200


@app.route('/api/keys/<key_id>/usage', methods=['GET'])
def get_api_key_usage(key_id):
    """Get usage statistics for a specific API key (admin-only)."""
    admin_token = os.getenv('ADMIN_API_TOKEN')
    if not admin_token or request.headers.get('X-Admin-Token') != admin_token:
        return jsonify({"error": "Unauthorized"}), 401

    manager = get_key_manager()
    usage = manager.get_usage(key_id)
    if not usage:
        return jsonify({"error": "API key not found"}), 404

    return jsonify({"usage": usage}), 200


# ============================================================================
# ANALYTICS ENDPOINTS (Phase 6)
# ============================================================================

def calculate_email_type_distribution(tracker):
    """Calculate email type distribution from tracker data"""
    # This would require storing type info in tracker - for now return placeholder
    # In production, we'd enhance the tracker to store validation results
    return {
        "personal": {"count": 0, "percentage": 0},
        "role_based": {"count": 0, "percentage": 0},
        "disposable": {"count": 0, "percentage": 0},
        "invalid": {"count": 0, "percentage": 0}
    }


def calculate_validation_trends(tracker):
    """Calculate validation trends from session data"""
    from datetime import datetime, timedelta
    from collections import defaultdict

    sessions = tracker.data.get("sessions", [])

    # Group by date
    daily_stats = defaultdict(lambda: {"total": 0, "valid": 0, "invalid": 0})

    for session in sessions:
        timestamp = session.get("timestamp", "")
        if timestamp:
            try:
                date = datetime.fromisoformat(timestamp).strftime("%Y-%m-%d")
                emails_count = session.get("emails_count", 0)
                daily_stats[date]["total"] += emails_count
                # For now, assume all are valid - in production we'd track this
                daily_stats[date]["valid"] += emails_count
            except:
                pass

    # Convert to list and sort by date
    trends = []
    for date in sorted(daily_stats.keys(), reverse=True)[:30]:  # Last 30 days
        trends.append({
            "date": date,
            "total": daily_stats[date]["total"],
            "valid": daily_stats[date]["valid"],
            "invalid": daily_stats[date]["invalid"]
        })

    return {"daily": list(reversed(trends))}  # Oldest first


def calculate_top_domains(tracker):
    """Calculate top domains from tracked emails"""
    from collections import Counter

    emails = tracker.data.get("emails", {})
    domains = []

    for email in emails.keys():
        if '@' in email:
            domain = email.split('@')[1]
            domains.append(domain)

    # Count domains
    domain_counts = Counter(domains)

    # Get top 10
    top_domains = []
    for domain, count in domain_counts.most_common(10):
        top_domains.append({
            "domain": domain,
            "count": count,
            "valid_percentage": 100.0  # Placeholder - would need validation data
        })

    return top_domains


def calculate_domain_reputation(tracker):
    """Calculate domain reputation scores"""
    top_domains = calculate_top_domains(tracker)

    reputation = {}
    for domain_info in top_domains:
        domain = domain_info["domain"]
        reputation[domain] = {
            "score": int(domain_info["valid_percentage"]),
            "total_validated": domain_info["count"],
            "success_rate": domain_info["valid_percentage"]
        }

    return reputation


@app.route('/admin/analytics/data', methods=['GET'])
def get_analytics_data():
    """
    Get analytics data for admin dashboard.
    Returns KPIs, trends, and domain statistics from real data.
    """
    tracker = get_tracker()
    # Force reload from disk to get fresh data
    tracker.data = tracker._load_database()
    stats = tracker.get_stats()

    # Get email data
    emails_data = tracker.data.get("emails", {})
    total_emails = len(emails_data)

    # Calculate detailed email statistics
    valid_count = sum(1 for e in emails_data.values() if e.get('valid') is True)
    invalid_count = sum(1 for e in emails_data.values() if e.get('valid') is False)
    catchall_count = sum(1 for e in emails_data.values() if e.get('is_catchall') is True)
    disposable_count = sum(1 for e in emails_data.values() if e.get('is_disposable') is True)
    role_based_count = sum(1 for e in emails_data.values() if e.get('is_role_based') is True)

    # Calculate KPIs from real data
    kpis = {
        "total_emails": total_emails,
        "valid_emails": valid_count,
        "invalid_emails": invalid_count,
        "catchall_emails": catchall_count,
        "disposable_emails": disposable_count,
        "role_based_emails": role_based_count,
        "valid_percentage": (valid_count / total_emails * 100) if total_emails > 0 else 0,
        "catchall_percentage": (catchall_count / total_emails * 100) if total_emails > 0 else 0,
        "total_validations": stats.get("total_upload_sessions", 0),
        "duplicates_prevented": stats.get("total_duplicates_prevented", 0)
    }

    # Calculate email type distribution
    email_type_dist = calculate_email_type_distribution(tracker)

    # Calculate validation trends
    validation_trends = calculate_validation_trends(tracker)

    # Calculate top domains
    top_domains = calculate_top_domains(tracker)

    # Calculate domain reputation
    domain_reputation = calculate_domain_reputation(tracker)

    # Get API key stats
    try:
        manager = get_key_manager()
        all_keys = manager.list_keys()
        active_keys = sum(1 for k in all_keys if k.get("active", False))
    except:
        active_keys = 0

    # Add email types for analytics page
    email_types = {
        "personal": sum(1 for e in emails_data.values() if e.get('type') == 'personal'),
        "business": sum(1 for e in emails_data.values() if e.get('type') == 'business'),
        "role": role_based_count,
        "disposable": disposable_count,
        "catchall": catchall_count
    }

    # Add additional KPIs for analytics page
    kpis["total_validations"] = stats.get("total_upload_sessions", 0)
    kpis["api_requests"] = stats.get("total_upload_sessions", 0)
    kpis["avg_response_time"] = 150  # Placeholder

    return jsonify({
        "kpis": kpis,
        "email_type_distribution": email_type_dist,
        "email_types": email_types,
        "validation_trends": validation_trends,
        "top_domains": top_domains,
        "domain_reputation": domain_reputation,
        "active_keys": active_keys
    })


# ============================================================================
# EXPORT/REPORTING ENDPOINTS (Phase 6)
# ============================================================================

# Store validation results temporarily for export (in production, use Redis or database)
_validation_cache = {}


@app.route('/api/export/csv', methods=['POST'])
@require_api_key
def export_csv():
    """
    Export validation results as CSV.
    Expects JSON body with 'validation_results' array.
    """
    data = request.get_json()
    if not data or 'validation_results' not in data:
        return jsonify({"error": "Missing validation_results in request body"}), 400

    validation_results = data['validation_results']

    try:
        csv_content = generate_csv_report(validation_results)

        from flask import Response
        return Response(
            csv_content,
            mimetype='text/csv; charset=utf-8',
            headers={
                'Content-Disposition': f'attachment; filename=validation_report_{datetime.now().strftime("%Y%m%d_%H%M%S")}.csv',
                'Cache-Control': 'no-cache'
            }
        )
    except Exception as e:
        return jsonify({"error": f"Failed to generate CSV: {str(e)}"}), 500


@app.route('/api/export/excel', methods=['POST'])
@require_api_key
def export_excel():
    """
    Export validation results as Excel.
    Expects JSON body with 'validation_results' array.
    """
    data = request.get_json()
    if not data or 'validation_results' not in data:
        return jsonify({"error": "Missing validation_results in request body"}), 400

    validation_results = data['validation_results']

    try:
        excel_content = generate_excel_report(validation_results)

        from flask import Response
        return Response(
            excel_content,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            headers={'Content-Disposition': f'attachment; filename=validation_report_{datetime.now().strftime("%Y%m%d_%H%M%S")}.xlsx'}
        )
    except ImportError as e:
        return jsonify({"error": str(e)}), 500
    except Exception as e:
        return jsonify({"error": f"Failed to generate Excel: {str(e)}"}), 500


@app.route('/api/export/pdf', methods=['POST'])
@require_api_key
def export_pdf():
    """
    Export validation results as PDF.
    Expects JSON body with 'validation_results' array and optional 'summary_stats'.
    """
    data = request.get_json()
    if not data or 'validation_results' not in data:
        return jsonify({"error": "Missing validation_results in request body"}), 400

    validation_results = data['validation_results']
    summary_stats = data.get('summary_stats')

    try:
        pdf_content = generate_pdf_report(validation_results, summary_stats)

        from flask import Response
        return Response(
            pdf_content,
            mimetype='application/pdf',
            headers={'Content-Disposition': f'attachment; filename=validation_report_{datetime.now().strftime("%Y%m%d_%H%M%S")}.pdf'}
        )
    except ImportError as e:
        return jsonify({"error": str(e)}), 500
    except Exception as e:
        return jsonify({"error": f"Failed to generate PDF: {str(e)}"}), 500


if __name__ == '__main__':
    # Development server
    port = int(os.getenv('PORT', 5000))
    debug = os.getenv('FLASK_DEBUG', 'True').lower() == 'true'
    app.run(debug=debug, host='0.0.0.0', port=port)

