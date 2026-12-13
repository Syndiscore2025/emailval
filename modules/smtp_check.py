"""
SMTP Email Verification Module
Verifies mailbox existence via SMTP (optional, can be slow)
"""
from typing import Dict, Any, Optional
from .smtp_check_async import validate_smtp_single


def validate_smtp(email: str, timeout: int = 10, sender: Optional[str] = None) -> Dict[str, Any]:
    """
    Verify email mailbox existence via SMTP

    Args:
        email: Email address to validate
        timeout: SMTP connection timeout in seconds
        sender: Email address to use as sender in SMTP verification (uses env var SMTP_SENDER if not provided)

    Returns:
        Dictionary with validation results:
        {
            "valid": bool,
            "mailbox_exists": bool,
            "smtp_status": "verified" | "unverifiable" | "invalid",
            "smtp_response": str,
            "errors": list of error messages,
            "skipped": bool
        }
    """
    # Same check and reply handling as bulk validation: only a "no such
    # mailbox" reply makes an email invalid. Refusals, temporary failures and
    # connection problems leave it valid but unverified.
    return validate_smtp_single(email, timeout=timeout, sender=sender)


def is_valid_smtp(email: str, timeout: int = 10) -> bool:
    """
    Quick boolean check for SMTP mailbox validity
    
    Args:
        email: Email address to validate
        timeout: SMTP connection timeout in seconds
        
    Returns:
        True if mailbox exists, False otherwise
    """
    result = validate_smtp(email, timeout=timeout)
    return result["valid"]

