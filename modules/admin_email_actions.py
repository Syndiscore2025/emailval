"""Admin actions for email records: soft-delete.

Used by the admin UI to move disposable emails into a deleted state
without losing history.
"""

from flask import Blueprint, request, jsonify

from modules.email_tracker import get_tracker


admin_email_actions_bp = Blueprint("admin_email_actions", __name__)


@admin_email_actions_bp.route("/admin/api/emails/delete", methods=["POST"])
def delete_emails():
    """Soft-delete disposable emails from the active pool but keep history.

    Request JSON: {"emails": ["foo@example.com", ...]}
    """
    try:
        data = request.get_json() or {}
        emails = data.get("emails") or []

        if not isinstance(emails, list) or not emails:
            return jsonify({"success": False, "error": "No emails provided"}), 400

        tracker = get_tracker()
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
    except Exception as exc:  # pragma: no cover - safety net
        return jsonify({"success": False, "error": str(exc)}), 500

