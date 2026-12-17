#!/usr/bin/env python3
"""Unit tests for certloop's per-domain backoff, state persistence, and structured logging.

Run: python3 scripts/tests/test_certloop.py
"""

import io
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import acme_common  # noqa: E402
import certloop  # noqa: E402


def _write_cert(path: str, domain: str, valid_hours: float = 160.0) -> None:
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime(2026, 12, 17, 10, 0, 0, tzinfo=timezone.utc)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, domain)])
    cert_pem = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(12345)
        .not_valid_before(now)
        .not_valid_after(now + timedelta(hours=valid_hours))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(domain)]), critical=False)
        .sign(key, hashes.SHA256())
        .public_bytes(serialization.Encoding.PEM)
    )
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(cert_pem)


class CertLoopTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self._saved_state_dir = os.environ.get("DSTACK_CERT_STATE_DIR")
        self._saved_profile = os.environ.get("ACME_PROFILE")
        self._saved_token = os.environ.get("CLOUDFLARE_API_TOKEN")
        os.environ["DSTACK_CERT_STATE_DIR"] = os.path.join(self.root, "state")
        os.environ["ACME_PROFILE"] = "shortlived"
        os.environ["CLOUDFLARE_API_TOKEN"] = "super-secret-cf-token"

    def tearDown(self):
        for name, val in (
            ("DSTACK_CERT_STATE_DIR", self._saved_state_dir),
            ("ACME_PROFILE", self._saved_profile),
            ("CLOUDFLARE_API_TOKEN", self._saved_token),
        ):
            if val is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = val

    def test_compute_backoff_for_all_classes(self):
        now = 1_700_000_000.0
        zero_jitter = lambda lo, hi: lo

        # Rate limit with Retry-After honors timestamp + 30s..120s jitter
        self.assertEqual(
            certloop.compute_backoff(
                acme_common.EXIT_RATE_LIMITED, 1, int(now + 5000), now, zero_jitter
            ),
            5030,
        )
        # Rate limit without Retry-After starts at 3600s, caps at 21600s
        self.assertEqual(
            certloop.compute_backoff(acme_common.EXIT_RATE_LIMITED, 1, None, now, zero_jitter),
            3600,
        )
        self.assertEqual(
            certloop.compute_backoff(acme_common.EXIT_RATE_LIMITED, 4, None, now, zero_jitter),
            21600,
        )
        # Config error: 900 -> 1800 -> 3600 -> 7200
        self.assertEqual(
            certloop.compute_backoff(acme_common.EXIT_CONFIG_ERROR, 1, None, now, zero_jitter),
            900,
        )
        self.assertEqual(
            certloop.compute_backoff(acme_common.EXIT_CONFIG_ERROR, 5, None, now, zero_jitter),
            7200,
        )
        # ACME transient: 300 -> 600 -> 1200 -> 2400 -> 3600
        self.assertEqual(
            certloop.compute_backoff(acme_common.EXIT_ACME_TRANSIENT, 1, None, now, zero_jitter),
            300,
        )
        self.assertEqual(
            certloop.compute_backoff(acme_common.EXIT_ACME_TRANSIENT, 5, None, now, zero_jitter),
            3600,
        )
        # Local/wait transient: 60 -> 120 -> ... -> 1800
        self.assertEqual(
            certloop.compute_backoff(acme_common.EXIT_TRANSIENT, 1, None, now, zero_jitter),
            60,
        )
        self.assertEqual(
            certloop.compute_backoff(acme_common.EXIT_TRANSIENT, 6, None, now, zero_jitter),
            1800,
        )

    def test_per_domain_isolation_and_recovery_logs(self):
        now = [datetime(2026, 12, 17, 10, 0, 0, tzinfo=timezone.utc).timestamp()]
        out = io.StringIO()
        err = io.StringIO()

        cert_a = os.path.join(self.root, "a.pem")
        cert_b = os.path.join(self.root, "b.pem")
        _write_cert(cert_a, "a.example.com", valid_hours=24.0)  # < 36h -> CRITICAL warning

        calls = []
        a_status = [acme_common.EXIT_ACME_TRANSIENT]

        def process(domain: str, first_pass: bool) -> int:
            calls.append((domain, first_pass))
            if domain == "a.example.com":
                if a_status[0] != acme_common.EXIT_CHANGED:
                    acme_common.write_domain_failure(
                        domain,
                        a_status[0],
                        "DNS problem with token super-secret-cf-token",
                    )
                    return a_status[0]
                _write_cert(cert_a, "a.example.com", valid_hours=160.0)
                return acme_common.EXIT_CHANGED
            _write_cert(cert_b, "b.example.com", valid_hours=160.0)
            return acme_common.EXIT_CHANGED

        loop = certloop.CertLoop(
            mode="dns-01",
            renew_interval=21600,
            clock=lambda: now[0],
            jitter_fn=lambda lo, hi: lo,
            domains_fn=lambda: ["a.example.com", "b.example.com"],
            process_fn=process,
            cert_path_fn=lambda d: cert_a if d == "a.example.com" else cert_b,
            collect_evidence_fn=lambda: True,
            reload_fn=lambda: True,
            stdout=out,
            stderr=err,
        )

        # Pass 1: a fails (acme_transient -> 300s), b succeeds (cert_ready -> 21600s)
        rc = loop.run_once()
        self.assertEqual(rc, 1)
        self.assertEqual(calls, [("a.example.com", True), ("b.example.com", True)])
        self.assertIn("event=cert_error domain=a.example.com class=acme_transient", err.getvalue())
        self.assertIn("event=cert_expiry_warning level=CRITICAL domain=a.example.com", err.getvalue())
        self.assertNotIn("super-secret-cf-token", err.getvalue())
        self.assertIn("event=cert_ready domain=b.example.com profile=shortlived", out.getvalue())

        # Advance 300s: only a.example.com is due, b.example.com is NOT re-run
        calls.clear()
        now[0] += 300
        a_status[0] = acme_common.EXIT_CHANGED
        rc = loop.run_once()
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [("a.example.com", False)])
        self.assertIn("event=cert_recovered domain=a.example.com previous_class=acme_transient attempts=1", out.getvalue())
        self.assertIn("event=cert_ready domain=a.example.com profile=shortlived", out.getvalue())

    def test_schedule_persistence_and_pending_apply_retry(self):
        now = [1_700_000_000.0]
        reload_ok = [False]
        cert_a = os.path.join(self.root, "a.pem")
        _write_cert(cert_a, "a.example.com", valid_hours=160.0)
        schedule_file = os.path.join(self.root, "state", "schedule.json")

        loop1 = certloop.CertLoop(
            mode="dns-01",
            renew_interval=21600,
            clock=lambda: now[0],
            jitter_fn=lambda lo, hi: lo,
            domains_fn=lambda: ["a.example.com"],
            process_fn=lambda d, fp: acme_common.EXIT_CHANGED,
            cert_path_fn=lambda d: cert_a,
            collect_evidence_fn=lambda: True,
            reload_fn=lambda: reload_ok[0],
            schedule_path=schedule_file,
        )
        self.assertEqual(loop1.run_once(), 3)
        self.assertTrue(loop1.reload_pending)

        # New instance loads schedule, skips due domain (next_at = now + 21600), retries reload after 60s
        loop2 = certloop.CertLoop(
            mode="dns-01",
            renew_interval=21600,
            clock=lambda: now[0],
            jitter_fn=lambda lo, hi: lo,
            domains_fn=lambda: ["a.example.com"],
            process_fn=lambda d, fp: (_ for _ in ()).throw(AssertionError("should not run domain")),
            cert_path_fn=lambda d: cert_a,
            collect_evidence_fn=lambda: True,
            reload_fn=lambda: reload_ok[0],
            schedule_path=schedule_file,
        )
        loop2.load_state()
        self.assertFalse(loop2.first_pass)
        self.assertTrue(loop2.reload_pending)

        now[0] += 60
        reload_ok[0] = True
        self.assertEqual(loop2.run_once(), 0)
        self.assertFalse(loop2.reload_pending)


if __name__ == "__main__":
    unittest.main(verbosity=2)
