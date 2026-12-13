"""Interpret mail-server replies to mailbox-verification probes.

A rejection can mean "this mailbox does not exist" or "I refuse to talk to
you" (blocklists, policy, rate limits). Only the first says anything about the
address, so the two must never be confused.
"""
import re

ACCEPTED = "accepted"
MAILBOX_NOT_FOUND = "mailbox_not_found"
BLOCKED = "blocked"
TEMPORARY = "temporary"
UNKNOWN = "unknown"
NO_ANSWER = "no_answer"

_ENHANCED_CODE = re.compile(r"\b[245]\.\d{1,3}\.\d{1,3}\b")

# RFC 3463 codes that describe the recipient mailbox itself.
_NOT_FOUND_ENHANCED = {"5.1.1", "5.1.3", "5.1.6", "5.1.10", "5.2.1"}

_BLOCKED_TEXT = re.compile(
    r"\b(blocked|block ?list(ed)?|black ?list(ed)?|spamhaus|dnsbl|rbl|denied|"
    r"reputation|banned|not allowed|not permitted|not authori[sz]ed|unauthori[sz]ed|"
    r"relay(ing)?|rcpthosts|spam|policy|sender|helo|ehlo|reverse dns|ptr|dynamic|"
    r"residential|client host|your ip|ip address|gr[ae]ylist(ed|ing)?|"
    r"rate limit(ed)?|too many|try again|authentication|spf)\b"
)

_MAILBOX_FULL_TEXT = re.compile(r"\b(quota|mailbox (is )?full|over ?quota|insufficient storage)\b")

_NOT_FOUND_TEXT = re.compile(
    r"(user unknown|unknown user|no such (user|recipient|mailbox|address|account)|"
    r"does not exist|doesn'?t exist|not exist|no mailbox|mailbox not found|"
    r"mailbox (is )?unavailable|unknown recipient|recipient unknown|"
    r"invalid (recipient|mailbox|address)|(recipient|user|account|address) not found|"
    r"not a valid (mailbox|recipient|user)|no longer (available|valid|exists)|"
    r"(account|mailbox|user) (is )?(disabled|inactive|deactivated|suspended)|"
    r"unrouteable address|undeliverable|unknown address|address unknown|"
    r"address rejected|not our customer|no valid recipient|"
    r"bad destination mailbox|user doesn'?t have)"
)


def classify_smtp_reply(code: int, message: str) -> str:
    """Classify the reply to an SMTP RCPT TO command.

    Returns one of ACCEPTED, MAILBOX_NOT_FOUND, BLOCKED, TEMPORARY, UNKNOWN.
    """
    text = (message or "").lower()

    if code in (250, 251):
        return ACCEPTED

    if 400 <= code < 500:
        return BLOCKED if _BLOCKED_TEXT.search(text) else TEMPORARY

    if 500 <= code < 600:
        enhanced = set(_ENHANCED_CODE.findall(text))
        if enhanced & _NOT_FOUND_ENHANCED:
            return MAILBOX_NOT_FOUND
        # Microsoft 365 rejects unknown recipients at the edge with this pair.
        if "5.4.1" in enhanced and "recipient address rejected" in text:
            return MAILBOX_NOT_FOUND
        if any(item.startswith("5.7.") for item in enhanced):
            return BLOCKED
        if "5.2.2" in enhanced or code == 552 or _MAILBOX_FULL_TEXT.search(text):
            return UNKNOWN  # mailbox exists but cannot receive right now
        if _BLOCKED_TEXT.search(text):
            return BLOCKED
        if _NOT_FOUND_TEXT.search(text):
            return MAILBOX_NOT_FOUND
        # RFC 5321: a bare 550 to RCPT means "mailbox unavailable".
        return MAILBOX_NOT_FOUND if code == 550 else UNKNOWN

    return UNKNOWN


def classify_sender_reply(code: int) -> str:
    """Classify a non-250 reply to MAIL FROM: the server refused us, not the recipient."""
    return TEMPORARY if 400 <= code < 500 else BLOCKED
