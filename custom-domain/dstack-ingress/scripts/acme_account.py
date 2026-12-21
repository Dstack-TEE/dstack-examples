"""ACME account key derived from the dstack GetKey API.

Every instance of the same app gets the same account, so any replica can
renew with ARI `replaces`. GetKey only yields secp256k1/ed25519; this maps
the output to P-256 the same way deterministic_key.py does for TLS keys.

The derivation uses a dedicated GetKey `path`. `purpose` is not part of
dstack's key derivation and cannot separate keys.
"""

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import urllib.parse
from datetime import datetime, timezone
from typing import Dict, Optional, Tuple
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa, utils
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from deterministic_key import DSTACK_SOCKET, P256_ORDER, write_file

HKDF_SALT = b"dstack-ingress/acme-p256/v1"
GETKEY_PATH = "acme/account"


def enabled() -> bool:
    return os.environ.get("DETERMINISTIC_ACME_ACCOUNT", "false") == "true"


def derive_account_key(key: bytes) -> ec.EllipticCurvePrivateKey:
    material = HKDF(
        algorithm=hashes.SHA256(),
        length=48,
        salt=HKDF_SALT,
        info=b"account",
    ).derive(key)
    return ec.derive_private_key(
        int.from_bytes(material, "big") % P256_ORDER or 1, ec.SECP256R1()
    )


def account_key() -> ec.EllipticCurvePrivateKey:
    query = urllib.parse.urlencode(
        {"path": GETKEY_PATH, "algorithm": "secp256k1"}
    )
    raw = subprocess.check_output(
        [
            "curl",
            "--fail",
            "--silent",
            "--show-error",
            "--unix-socket",
            DSTACK_SOCKET,
            f"http://localhost/GetKey?{query}",
        ]
    )
    return derive_account_key(bytes.fromhex(json.loads(raw)["key"]))


def _b64url_uint(value: int, length: int = 32) -> str:
    return (
        base64.urlsafe_b64encode(value.to_bytes(length, "big"))
        .rstrip(b"=")
        .decode("ascii")
    )


def private_jwk(key: ec.EllipticCurvePrivateKey) -> Dict[str, str]:
    numbers = key.private_numbers()
    public = numbers.public_numbers
    return {
        "kty": "EC",
        "crv": "P-256",
        "x": _b64url_uint(public.x),
        "y": _b64url_uint(public.y),
        "d": _b64url_uint(numbers.private_value),
    }


def pem_from_jwk(jwk: dict) -> bytes:
    """Serialize a certbot account JWK as PKCS#8 PEM for lego recover."""
    kty = jwk.get("kty")
    if kty == "EC":
        d = int.from_bytes(_b64url_decode(jwk["d"]), "big")
        curve = {"P-256": ec.SECP256R1(), "P-384": ec.SECP384R1()}.get(jwk.get("crv"))
        if curve is None:
            raise ValueError(f"unsupported EC curve {jwk.get('crv')!r}")
        key = ec.derive_private_key(d, curve)
        return key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    if kty == "RSA":
        def n(field, length=None):
            raw = _b64url_decode(jwk[field])
            return int.from_bytes(raw, "big")

        public = rsa.RSAPublicNumbers(n("e"), n("n"))
        key = rsa.RSAPrivateNumbers(
            n("p"), n("q"), n("d"), n("dp"), n("dq"), n("qi"), public
        ).private_key()
        return key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    raise ValueError(f"unsupported JWK kty {kty!r}")


def certbot_account_id(key: ec.EllipticCurvePrivateKey) -> str:
    pem = key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return hashlib.md5(pem, usedforsecurity=False).hexdigest()


def _accounts_dir(root: str, server: str) -> str:
    parsed = urlparse(server)
    return os.path.join(root, "accounts", parsed.netloc + parsed.path)


def write_certbot_account(
    root: str, server: str, key: ec.EllipticCurvePrivateKey, uri: str
) -> str:
    """Write certbot's private_key.json / regr.json / meta.json for `key`."""
    path = os.path.join(_accounts_dir(root, server), certbot_account_id(key))
    os.makedirs(path, mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)
    write_file(
        os.path.join(path, "private_key.json"),
        json.dumps(private_jwk(key)).encode(),
    )
    write_file(
        os.path.join(path, "regr.json"),
        json.dumps({"body": {}, "uri": uri}).encode(),
    )
    write_file(
        os.path.join(path, "meta.json"),
        json.dumps(
            {
                "creation_dt": datetime.now(timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
                "creation_host": "dstack-ingress",
            }
        ).encode(),
    )
    return path


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


def public_jwk(key: ec.EllipticCurvePrivateKey) -> Dict[str, str]:
    jwk = private_jwk(key)
    return {k: jwk[k] for k in ("kty", "crv", "x", "y")}


def _http(
    method: str, url: str, data: Optional[bytes] = None, headers: Optional[dict] = None
) -> Tuple[int, dict, bytes]:
    request_headers = {"User-Agent": "dstack-ingress"}
    if headers:
        request_headers.update(headers)
    request = Request(url, data=data, method=method, headers=request_headers)
    try:
        with urlopen(request, timeout=30) as response:
            body = response.read()
            return response.status, dict(response.headers.items()), body
    except HTTPError as exc:
        return exc.code, dict(exc.headers.items() if exc.headers else []), exc.read()


def _header(headers: dict, name: str) -> str:
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return ""


def _nonce(directory: dict) -> str:
    status, headers, _ = _http("HEAD", directory["newNonce"])
    nonce = _header(headers, "Replay-Nonce")
    if status >= 400 or not nonce:
        status, headers, _ = _http("GET", directory["newNonce"])
        nonce = _header(headers, "Replay-Nonce")
    if not nonce:
        raise RuntimeError("ACME directory did not return a Replay-Nonce")
    return nonce


def _sign(key: ec.EllipticCurvePrivateKey, protected: dict, payload: dict) -> dict:
    protected_b64 = _b64url(json.dumps(protected, separators=(",", ":")).encode())
    payload_b64 = _b64url(json.dumps(payload, separators=(",", ":")).encode())
    signing_input = f"{protected_b64}.{payload_b64}".encode()
    der = key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    r, s = utils.decode_dss_signature(der)
    signature = _b64url(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
    return {"protected": protected_b64, "payload": payload_b64, "signature": signature}


def new_account(server: str, key: ec.EllipticCurvePrivateKey, email: str = "") -> str:
    """Register the derived key, or return the existing account for it.

    A 200 with Location is the same key already registered (another replica).
    badNonce is retried with a fresh nonce.
    """
    status, _, body = _http("GET", server)
    if status >= 400:
        raise RuntimeError(f"ACME directory {server} returned HTTP {status}")
    directory = json.loads(body)
    payload = {"termsOfServiceAgreed": True}
    if email:
        payload["contact"] = [f"mailto:{email}"]
    last_error = "ACME newAccount failed"
    for _ in range(3):
        protected = {
            "alg": "ES256",
            "nonce": _nonce(directory),
            "url": directory["newAccount"],
            "jwk": public_jwk(key),
        }
        request = json.dumps(_sign(key, protected, payload)).encode()
        status, headers, resp = _http(
            "POST",
            directory["newAccount"],
            data=request,
            headers={"Content-Type": "application/jose+json"},
        )
        location = _header(headers, "Location")
        if status in (200, 201) and location:
            return location
        last_error = f"ACME newAccount returned HTTP {status} without an account URL"
        if status == 400 and b"badNonce" in resp:
            continue
        raise RuntimeError(last_error)
    raise RuntimeError(last_error)


def certbot_account_uri(
    root: str, server: str, key: ec.EllipticCurvePrivateKey
) -> Optional[str]:
    path = os.path.join(
        _accounts_dir(root, server), certbot_account_id(key), "regr.json"
    )
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh).get("uri")
    except (OSError, ValueError):
        return None


def referenced_certbot_account_ids(renewal_dir: str) -> set:
    ids = set()
    if not renewal_dir or not os.path.isdir(renewal_dir):
        return ids
    for name in os.listdir(renewal_dir):
        if not name.endswith(".conf"):
            continue
        try:
            with open(os.path.join(renewal_dir, name), encoding="utf-8") as fh:
                for line in fh:
                    match = re.match(r"\s*account\s*=\s*(\S+)", line)
                    if match:
                        ids.add(match.group(1))
        except OSError:
            continue
    return ids


def prune_other_certbot_accounts(
    root: str,
    server: str,
    key: ec.EllipticCurvePrivateKey,
    keep_ids=None,
) -> None:
    keep = {certbot_account_id(key)}
    if keep_ids:
        keep |= set(keep_ids)
    base = _accounts_dir(root, server)
    if not os.path.isdir(base):
        return
    for name in os.listdir(base):
        if name in keep:
            continue
        path = os.path.join(base, name)
        if os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)


def ensure_certbot_account(
    root: str,
    server: str,
    key: ec.EllipticCurvePrivateKey,
    email: str = "",
    renewal_dir: Optional[str] = None,
) -> str:
    uri = certbot_account_uri(root, server, key)
    if not uri:
        uri = new_account(server, key, email)
        write_certbot_account(root, server, key, uri)
    prune_other_certbot_accounts(
        root, server, key, referenced_certbot_account_ids(renewal_dir or "")
    )
    return uri

