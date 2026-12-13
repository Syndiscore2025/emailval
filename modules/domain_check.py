"""
Email Domain Validation Module
Validates email domains using DNS MX and A record lookups
"""
import threading
import time
import dns.resolver
import dns.exception
from typing import Dict, Any, List, Tuple
from .utils import extract_domain

# Simple in-memory cache to avoid repeated DNS lookups for the same domain
# This dramatically speeds up large validations where many emails share
# the same domain (e.g., gmail.com) while keeping behavior identical.
_DOMAIN_CACHE: Dict[str, Dict[str, Any]] = {}

# Shared resolver with short timeouts so slow DNS servers cannot stall workers
_RESOLVER = dns.resolver.Resolver()
_RESOLVER.timeout = 2.0
_RESOLVER.lifetime = 3.0
_RESOLVER.cache = dns.resolver.LRUCache()

# Per-domain locks so parallel validation threads resolve each domain only once
_DOMAIN_LOCKS: Dict[str, threading.Lock] = {}
_DOMAIN_LOCKS_GUARD = threading.Lock()

_TRANSIENT_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_TRANSIENT_TTL_SECONDS = 60.0


def _get_domain_lock(domain: str) -> threading.Lock:
    with _DOMAIN_LOCKS_GUARD:
        lock = _DOMAIN_LOCKS.get(domain)
        if lock is None:
            lock = _DOMAIN_LOCKS[domain] = threading.Lock()
        return lock


def validate_domain(email: str) -> Dict[str, Any]:
    """Validate email domain by checking DNS MX and A records with caching."""
    errors = []
    domain = extract_domain(email)

    if not domain:
        errors.append("Could not extract domain from email")
        return {
            "valid": False,
            "has_mx": False,
            "has_a": False,
            "mx_records": [],
            "errors": errors,
        }

    # Return cached result if we've already validated this domain
    cached = _DOMAIN_CACHE.get(domain)
    if cached is not None:
        return cached

    with _get_domain_lock(domain):
        cached = _DOMAIN_CACHE.get(domain)
        if cached is not None:
            return cached

        transient_entry = _TRANSIENT_CACHE.get(domain)
        if transient_entry is not None and transient_entry[0] > time.monotonic():
            return transient_entry[1]

        result, transient = _lookup_domain(domain)
        # Transient DNS failures (timeouts, unreachable nameservers) are only
        # held briefly so a later lookup can still succeed.
        if result["valid"] or not transient:
            _DOMAIN_CACHE[domain] = result
            _TRANSIENT_CACHE.pop(domain, None)
        else:
            _TRANSIENT_CACHE[domain] = (time.monotonic() + _TRANSIENT_TTL_SECONDS, result)
        return result


def _lookup_domain(domain: str) -> Tuple[Dict[str, Any], bool]:
    """Resolve MX/A records for a domain. Returns (result, transient_failure)."""
    errors: List[str] = []
    transient = False
    has_mx = False
    has_a = False
    mx_records: List[str] = []

    # Check for MX records
    try:
        mx_answers = _RESOLVER.resolve(domain, 'MX')
        mx_records = [str(rdata.exchange) for rdata in mx_answers]
        if mx_records and all(record == "." for record in mx_records):
            # RFC 7505 "null MX": the domain declares that it accepts no email.
            return {
                "valid": False,
                "has_mx": False,
                "has_a": False,
                "mx_records": [],
                "errors": [f"Domain {domain} does not accept email (null MX)"],
            }, False
        has_mx = True
    except dns.resolver.NXDOMAIN:
        errors.append(f"Domain {domain} does not exist")
    except dns.resolver.NoAnswer:
        # No MX records, will check A records
        pass
    except dns.resolver.NoNameservers:
        transient = True
        errors.append(f"No nameservers available for domain {domain}")
    except dns.exception.Timeout:
        transient = True
        errors.append(f"DNS lookup timeout for domain {domain}")
    except Exception as e:
        transient = True
        errors.append(f"DNS MX lookup error: {str(e)}")

    # Check for A records (fallback if no MX)
    if not has_mx:
        try:
            _RESOLVER.resolve(domain, 'A')
            has_a = True
        except dns.resolver.NXDOMAIN:
            if "does not exist" not in str(errors):
                errors.append(f"Domain {domain} does not exist")
        except dns.resolver.NoAnswer:
            errors.append(f"Domain {domain} has no A records")
        except dns.resolver.NoNameservers:
            transient = True
            if "No nameservers" not in str(errors):
                errors.append(f"No nameservers available for domain {domain}")
        except dns.exception.Timeout:
            transient = True
            if "timeout" not in str(errors):
                errors.append(f"DNS lookup timeout for domain {domain}")
        except Exception as e:
            transient = True
            errors.append(f"DNS A lookup error: {str(e)}")

    # Domain is valid if it has either MX or A records
    valid = has_mx or has_a

    if not valid and not errors:
        errors.append(f"Domain {domain} has no valid MX or A records")

    result = {
        "valid": valid,
        "has_mx": has_mx,
        "has_a": has_a,
        "mx_records": mx_records,
        "errors": errors,
    }

    return result, transient


def is_valid_domain(email: str) -> bool:
    """
    Quick boolean check for domain validity
    
    Args:
        email: Email address to validate
        
    Returns:
        True if domain is valid, False otherwise
    """
    result = validate_domain(email)
    return result["valid"]

