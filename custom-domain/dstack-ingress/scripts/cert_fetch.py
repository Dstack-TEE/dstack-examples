"""Fetch a peer's TLS leaf before ordering, for the single-issuer loop."""

import hashlib
import os
from typing import List, Optional

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtensionOID


def parse_endpoints(value: Optional[str] = None) -> List[str]:
    raw = value if value is not None else os.environ.get("CERT_FETCH_ENDPOINTS", "")
    return [h.strip() for h in raw.split(",") if h.strip()]


def issuance_budget_seconds() -> int:
    raw = os.environ.get("DELEGATION_PROPAGATION_SECONDS", "120")
    try:
        prop = max(int(raw), 0)
    except ValueError:
        prop = 120
    return max(prop, 120) + 180


def stagger_window_seconds() -> int:
    return max(issuance_budget_seconds(), 900)


def stagger_seconds(instance_id: str, domain: str, window: Optional[int] = None) -> int:
    window = stagger_window_seconds() if window is None else window
    digest = hashlib.sha256(f"{instance_id}\0{domain}".encode()).digest()
    return int.from_bytes(digest[:4], "big") % window


def _sans(cert: x509.Certificate) -> List[str]:
    try:
        ext = cert.extensions.get_extension_for_oid(ExtensionOID.SUBJECT_ALTERNATIVE_NAME)
    except x509.ExtensionNotFound:
        return []
    return list(ext.value.get_values_for_type(x509.DNSName))


def _covers(domain: str, sans: List[str]) -> bool:
    if domain in sans:
        return True
    labels = domain.split(".")
    if len(labels) >= 2 and "*." + ".".join(labels[1:]) in sans:
        return True
    return False


def leaf_acceptable(
    leaf: x509.Certificate,
    key: ec.EllipticCurvePrivateKey,
    domain: str,
    local: Optional[x509.Certificate] = None,
) -> bool:
    """Whether `leaf` may be installed next to `key` for `domain`."""
    spki = (
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    if leaf.public_key().public_bytes(*spki) != key.public_key().public_bytes(*spki):
        return False
    if not _covers(domain, _sans(leaf)):
        return False
    if local is not None and leaf.not_valid_after_utc <= local.not_valid_after_utc:
        return False
    return True
