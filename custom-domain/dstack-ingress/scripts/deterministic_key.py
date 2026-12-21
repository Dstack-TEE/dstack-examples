"""Deterministic per-domain TLS keys derived from the dstack GetKey API.

The key depends only on the app's KMS-derived key and the domain, so every
instance and every restart of the app serves the same public key.
"""
import json
import os
import subprocess
import tempfile
import urllib.parse

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.x509.oid import NameOID

DSTACK_SOCKET = "/var/run/dstack.sock"
P256_ORDER = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
P384_ORDER = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFC7634D81F4372DDF581A0DB248B0A77AECEC196ACCC52973


def enabled() -> bool:
    return os.environ.get("DETERMINISTIC_TLS_KEY") == "true"


def tls_key_type() -> str:
    """P-256 (v1) when deterministic and unset, so upgrades keep a pinned SPKI.

    Random (non-deterministic) keys default to P-384. Explicit TLS_KEY_TYPE
    always wins.
    """
    raw = os.environ.get("TLS_KEY_TYPE", "").strip()
    if not raw:
        return "P-256" if enabled() else "P-384"
    key = raw.upper().replace("_", "-")
    if key in ("P-256", "P256", "EC256"):
        return "P-256"
    if key in ("P-384", "P384", "EC384"):
        return "P-384"
    raise ValueError(f"TLS_KEY_TYPE must be P-256 or P-384, not {raw!r}")


def derive_private_key(key: bytes, domain: str) -> ec.EllipticCurvePrivateKey:
    if tls_key_type() == "P-256":
        material = HKDF(
            algorithm=hashes.SHA256(),
            length=48,
            salt=b"dstack-ingress/tls-p256/v1",
            info=domain.encode(),
        ).derive(key)
        return ec.derive_private_key(
            int.from_bytes(material, "big") % P256_ORDER or 1, ec.SECP256R1()
        )
    material = HKDF(
        algorithm=hashes.SHA256(),
        length=72,
        salt=b"dstack-ingress/tls-p384/v2",
        info=domain.encode(),
    ).derive(key)
    return ec.derive_private_key(
        int.from_bytes(material, "big") % P384_ORDER or 1, ec.SECP384R1()
    )


def private_key(domain: str) -> ec.EllipticCurvePrivateKey:
    query = urllib.parse.urlencode({"path": f"tls/{domain}", "purpose": "tls", "algorithm": "secp256k1"})
    raw = subprocess.check_output(["curl", "--fail", "--silent", "--show-error",
                                   "--unix-socket", DSTACK_SOCKET, f"http://localhost/GetKey?{query}"])
    return derive_private_key(bytes.fromhex(json.loads(raw)["key"]), domain)


def key_pem(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


def csr_pem(key: ec.EllipticCurvePrivateKey, domain: str) -> bytes:
    digest = hashes.SHA384() if tls_key_type() == "P-384" else hashes.SHA256()
    return (x509.CertificateSigningRequestBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, domain)]))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(domain)]), critical=False)
            .sign(key, digest)
            .public_bytes(serialization.Encoding.PEM))


def write_file(path: str, data: bytes) -> None:
    """Atomically replace path with data, readable by root only."""
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def cert_matches(cert_path: str, key: ec.EllipticCurvePrivateKey) -> bool:
    """Whether the leaf certificate at cert_path carries key's public key."""
    try:
        with open(cert_path, "rb") as f:
            cert = x509.load_pem_x509_certificate(f.read())
    except (OSError, ValueError):
        return False
    spki = (serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return cert.public_key().public_bytes(*spki) == key.public_key().public_bytes(*spki)
