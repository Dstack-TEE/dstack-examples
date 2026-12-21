#!/usr/bin/env python3
"""Fetch-before-order helpers for the single-issuer loop.

Run: python3 scripts/tests/test_cert_fetch.py
"""

import os
import sys
import unittest
from datetime import datetime, timedelta, timezone

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import cert_fetch  # noqa: E402
import deterministic_key  # noqa: E402


def _key():
    os.environ["TLS_KEY_TYPE"] = "P-256"
    os.environ["DETERMINISTIC_TLS_KEY"] = "true"
    return deterministic_key.derive_private_key(bytes(range(32)), "app.example.com")


def _cert(key, domain="app.example.com", days=6, issuer=None, ca_key=None):
    now = datetime.now(timezone.utc)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, domain)])
    issuer_name = issuer or subject
    signer = ca_key or key
    return (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(hours=1))
        .not_valid_after(now + timedelta(days=days))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(domain)]), critical=False)
        .sign(signer, hashes.SHA256())
    )


class TestStagger(unittest.TestCase):
    def test_stagger_is_deterministic_and_in_window(self):
        a = cert_fetch.stagger_seconds("inst-a", "app.example.com", window=900)
        b = cert_fetch.stagger_seconds("inst-a", "app.example.com", window=900)
        c = cert_fetch.stagger_seconds("inst-b", "app.example.com", window=900)
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)
        self.assertGreaterEqual(a, 0)
        self.assertLess(a, 900)


class TestInstallChecks(unittest.TestCase):
    def tearDown(self):
        os.environ.pop("TLS_KEY_TYPE", None)
        os.environ.pop("DETERMINISTIC_TLS_KEY", None)

    def test_matching_newer_leaf_is_accepted(self):
        key = _key()
        old = _cert(key, days=1)
        new = _cert(key, days=6)
        self.assertTrue(cert_fetch.leaf_acceptable(new, key, "app.example.com", local=old))

    def test_wrong_spki_is_rejected(self):
        key = _key()
        other = ec.generate_private_key(ec.SECP256R1())
        leaf = _cert(other, days=6)
        self.assertFalse(cert_fetch.leaf_acceptable(leaf, key, "app.example.com"))

    def test_older_leaf_is_rejected(self):
        key = _key()
        local = _cert(key, days=6)
        older = _cert(key, days=1)
        self.assertFalse(cert_fetch.leaf_acceptable(older, key, "app.example.com", local=local))


class TestEndpoints(unittest.TestCase):
    def test_parses_comma_separated_hosts(self):
        self.assertEqual(
            cert_fetch.parse_endpoints(
                "gateway.a.example, gateway.b.example"
            ),
            ["gateway.a.example", "gateway.b.example"],
        )


if __name__ == "__main__":
    unittest.main()
