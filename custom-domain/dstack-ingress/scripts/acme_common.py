#!/usr/bin/env python3
"""Shared ACME profile, certificate inspection, and error-classification helpers."""

import argparse
import contextlib
import email.utils
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional, Tuple

import requests
from cryptography import x509

# Unified exit codes across certman.py, legoman.py, dns01.sh, tlsalpn.sh, and certloop.py.
EXIT_CHANGED = 0
EXIT_TRANSIENT = 1
EXIT_UNCHANGED = 2
EXIT_RATE_LIMITED = 10
EXIT_CONFIG_ERROR = 11
EXIT_ACME_TRANSIENT = 12

SECRET_ENV_VARS = (
    "CLOUDFLARE_API_TOKEN",
    "LINODE_API_TOKEN",
    "NAMECHEAP_API_KEY",
    "AWS_SECRET_ACCESS_KEY",
    "DNS_WEBHOOK_TOKEN",
)

SHORTLIVED_THRESHOLD = timedelta(days=10)
PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")

_RATE_LIMIT_PATTERNS = (
    "ratelimited",
    "rate limited",
    "too many certificates",
    "too many failed authorizations",
    "too many new orders",
    "429 too many requests",
)

_CONFIG_ERROR_PATTERNS = (
    re.compile(r"invalidprofile"),
    re.compile(r"profile\s+.*\s+not\s+supported"),
    re.compile(r"profile\s+.*\s+not\s+found"),
    re.compile(r"unknown\s+profile"),
    re.compile(r"not\s+permitted\s+to\s+use\s+certificate\s+profile"),
    re.compile(r"unrecognized\s+profile"),
    re.compile(r"urn:ietf:params:acme:error:caa"),
    re.compile(r"caa\s+record\s+forbids"),
    re.compile(r"401\s+unauthorized"),
    re.compile(r"403\s+forbidden"),
    re.compile(r"invalid\s+api\s+token"),
    re.compile(r"authentication\s+failed"),
    re.compile(r"invalid\s+credentials"),
    re.compile(r"accessdenied"),
    re.compile(r"unrecognized\s+arguments"),
    re.compile(r"unable\s+to\s+determine\s+zone"),
    re.compile(r"zone\s+.*\s+not\s+found"),
    re.compile(r"rejectedidentifier"),
    re.compile(r"unsupportedidentifier"),
)

_BOULDER_RETRY_AFTER_RE = re.compile(
    r"retry\s+after\s+(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|\s*UTC)?)",
    re.IGNORECASE,
)
_HTTP_RETRY_AFTER_RE = re.compile(r"Retry-After:\s*([^\r\n;]+)", re.IGNORECASE)


def redact(text: str) -> str:
    """Mask configured secret environment variable values in text."""
    for name in SECRET_ENV_VARS:
        secret = os.environ.get(name, "").strip()
        if secret:
            text = text.replace(secret, "***")
    return text


def parse_acme_profile(raw: Optional[str] = None) -> Tuple[str, bool]:
    """Parse ACME_PROFILE into (profile_name, required).

    Empty -> ("", True).
    "preferred:<name>" -> (name, False).
    "<name>" -> (name, True).
    """
    value = (os.environ.get("ACME_PROFILE", "") if raw is None else raw).strip()
    if not value:
        return "", True
    if value.startswith("preferred:"):
        name = value[len("preferred:") :]
        required = False
    else:
        name = value
        required = True
    if not PROFILE_NAME_RE.fullmatch(name):
        raise ValueError(
            f"Invalid ACME_PROFILE {value!r}: expected <name> or preferred:<name> "
            f"matching [A-Za-z0-9][A-Za-z0-9_-]{{0,63}}"
        )
    return name, required


def directory_supports_profile(
    server_url: str, profile: str, timeout: int = 15
) -> Optional[bool]:
    """Check whether an ACME directory advertises `profile` in meta.profiles.

    Returns True/False on a valid 200 JSON response, or None if the check could
    not be completed.
    """
    try:
        resp = requests.get(server_url, timeout=timeout)
        if resp.status_code != 200:
            return None
        data = resp.json()
    except (requests.RequestException, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    meta = data.get("meta")
    if not isinstance(meta, dict):
        return False
    profiles = meta.get("profiles")
    if not isinstance(profiles, dict):
        return False
    return profile in profiles


def cert_metadata(
    cert_path: str, now: Optional[datetime] = None
) -> Optional[Dict[str, Any]]:
    """Return timing and serial metadata for the leaf certificate at cert_path."""
    try:
        with open(cert_path, "rb") as fh:
            cert = x509.load_pem_x509_certificate(fh.read())
    except (OSError, ValueError):
        return None
    ref = now or datetime.now(timezone.utc)
    not_before = cert.not_valid_before_utc
    not_after = cert.not_valid_after_utc
    return {
        "not_before": not_before,
        "not_after": not_after,
        "lifetime_hours": (not_after - not_before).total_seconds() / 3600.0,
        "expires_in_hours": (not_after - ref).total_seconds() / 3600.0,
        "serial": format(cert.serial_number, "x"),
    }


def safe_domain_key(domain: str) -> str:
    """Map a domain name (including wildcards) to a safe filename component."""
    if domain.startswith("*."):
        return f"_wildcard.{domain[2:]}"
    return domain


def _atomic_write_text(path: str, content: str, mode: int = 0o600) -> None:
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            os.fchmod(fd, mode)
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def needs_shortlived_replacement(
    cert_path: str,
    profile: str,
    required: bool,
    server_url: str,
    fallback_marker_path: Optional[str] = None,
) -> bool:
    """Whether an existing certificate should be replaced immediately for shortlived."""
    if profile != "shortlived":
        return False
    meta = cert_metadata(cert_path)
    if meta is None:
        return False
    if (meta["not_after"] - meta["not_before"]) <= SHORTLIVED_THRESHOLD:
        return False
    if fallback_marker_path and os.path.isfile(fallback_marker_path):
        expected = f"{'required' if required else 'preferred'}:{meta['serial']}"
        with contextlib.suppress(OSError):
            with open(fallback_marker_path, encoding="utf-8") as fh:
                recorded = fh.read().strip()
                if recorded == expected or (not required and recorded == meta["serial"]):
                    return False
    if not required and directory_supports_profile(server_url, "shortlived") is False:
        return False
    return True


def update_fallback_marker(
    cert_path: str,
    profile: str,
    required: bool,
    fallback_marker_path: str,
) -> None:
    """Record or clear the fallback marker to prevent infinite replacement loops."""
    if profile == "shortlived":
        meta = cert_metadata(cert_path)
        if meta is not None and (meta["not_after"] - meta["not_before"]) > SHORTLIVED_THRESHOLD:
            mode = "required" if required else "preferred"
            _atomic_write_text(fallback_marker_path, f"{mode}:{meta['serial']}\n")
            if required:
                print(
                    f"Warning: ACME_PROFILE=shortlived requested a short-lived certificate "
                    f"but CA issued a {meta['lifetime_hours']:.1f}h certificate "
                    f"(serial {meta['serial']}); recording serial to avoid repeated re-issuance",
                    file=sys.stderr,
                    flush=True,
                )
            return
    with contextlib.suppress(OSError):
        os.unlink(fallback_marker_path)


def parse_retry_after(text: str, now: Optional[datetime] = None) -> Optional[int]:
    """Extract a future Unix timestamp from CA rate-limit or Retry-After output."""
    ref = now or datetime.now(timezone.utc)
    ref_ts = ref.timestamp()

    match = _BOULDER_RETRY_AFTER_RE.search(text)
    if match:
        raw = match.group(1).strip()
        if raw.upper().endswith("UTC"):
            raw = raw[:-3].strip()
        if raw.endswith("Z"):
            raw = raw[:-1].strip()
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
            try:
                dt = datetime.strptime(raw.split(".", 1)[0], fmt).replace(tzinfo=timezone.utc)
                ts = int(dt.timestamp())
                return ts if ts > ref_ts else None
            except ValueError:
                continue

    http_match = _HTTP_RETRY_AFTER_RE.search(text)
    if http_match:
        val = http_match.group(1).strip()
        if val.isdigit():
            seconds = int(val)
            return int(ref_ts) + seconds if seconds > 0 else None
        with contextlib.suppress(TypeError, ValueError):
            dt = email.utils.parsedate_to_datetime(val)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            ts = int(dt.timestamp())
            return ts if ts > ref_ts else None

    return None


def _summarize_reason(text: str, max_len: int = 240) -> str:
    cleaned = redact(text)
    lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
    if not lines:
        return "unknown error"
    preferred = next(
        (
            line
            for line in lines
            if any(
                tok in line.lower()
                for tok in ("error", "detail", "urn:ietf:params:acme", "failed", "forbids", "rate")
            )
        ),
        lines[-1],
    )
    collapsed = " ".join(preferred.split())
    if len(collapsed) > max_len:
        return collapsed[: max_len - 3] + "..."
    return collapsed


def classify_acme_error(output: str) -> Tuple[int, str, Optional[int]]:
    """Classify ACME client failure output into (exit_code, reason, retry_after)."""
    redacted = redact(output or "")
    lowered = redacted.lower()
    reason = _summarize_reason(redacted)

    if any(pat in lowered for pat in _RATE_LIMIT_PATTERNS):
        return EXIT_RATE_LIMITED, reason, parse_retry_after(redacted)

    if any(pat.search(lowered) for pat in _CONFIG_ERROR_PATTERNS):
        return EXIT_CONFIG_ERROR, reason, None

    return EXIT_ACME_TRANSIENT, reason, None


def state_dir() -> str:
    """Directory holding per-domain failure metadata and loop schedule state."""
    return os.environ.get("DSTACK_CERT_STATE_DIR", "/tmp/dstack-cert-state")


def _failure_path(domain: str) -> str:
    return os.path.join(state_dir(), f"{safe_domain_key(domain)}.json")


def write_domain_failure(
    domain: str,
    exit_code: int,
    reason: str,
    retry_after: Optional[int] = None,
) -> None:
    """Persist redacted failure metadata for `domain`."""
    payload = {
        "exit_code": int(exit_code),
        "reason": _summarize_reason(reason),
        "retry_after": retry_after,
    }
    _atomic_write_text(_failure_path(domain), json.dumps(payload))


def read_domain_failure(domain: str) -> Optional[Dict[str, Any]]:
    """Read persisted failure metadata for `domain`, if present."""
    path = _failure_path(domain)
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def clear_domain_failure(domain: str) -> None:
    """Remove persisted failure metadata for `domain`."""
    with contextlib.suppress(OSError):
        os.unlink(_failure_path(domain))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    rec = sub.add_parser("record-error", help="Record a domain failure")
    rec.add_argument("--domain", required=True)
    rec.add_argument("--code", type=int, required=True)
    rec.add_argument("--reason", required=True)
    rec.add_argument("--retry-after", type=int, default=None)

    clr = sub.add_parser("clear-error", help="Clear a domain failure")
    clr.add_argument("--domain", required=True)

    args = parser.parse_args()
    if args.cmd == "record-error":
        write_domain_failure(args.domain, args.code, args.reason, args.retry_after)
        return 0
    if args.cmd == "clear-error":
        clear_domain_failure(args.domain)
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
