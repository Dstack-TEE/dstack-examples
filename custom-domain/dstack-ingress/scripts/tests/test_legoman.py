#!/usr/bin/env python3
"""Unit tests for legoman's ACME profile, immediate replacement, and error classification.

Run: python3 scripts/tests/test_legoman.py
"""

import os
import shutil
import sys
import tempfile
import unittest
import unittest.mock
from datetime import datetime, timedelta, timezone

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import acme_common  # noqa: E402
import legoman  # noqa: E402


def _write_cert(path: str, key_path: str, domain: str, days: int = 90) -> None:
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(timezone.utc)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, domain)])
    cert_pem = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + timedelta(days=days))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(domain)]), critical=False)
        .sign(key, hashes.SHA256())
        .public_bytes(serialization.Encoding.PEM)
    )
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(cert_pem)
    with open(key_path, "wb") as fh:
        fh.write(key_pem)


class LegomanProfileTest(unittest.TestCase):
    VARS = (
        "ACME_PROFILE",
        "ACME_STAGING",
        "ACME_DIRECTORY_URL",
        "DETERMINISTIC_TLS_KEY",
        "DETERMINISTIC_ACME_ACCOUNT",
        "DSTACK_CERT_STATE_DIR",
        "CHALLENGE_TYPE",
        "DELEGATION_ZONE",
        "CLOUDFLARE_API_TOKEN",
        "LINODE_API_TOKEN",
        "NAMECHEAP_USERNAME",
        "CF_DNS_API_TOKEN",
        "LINODE_TOKEN",
        "NAMECHEAP_API_USER",
        "EXEC_MODE",
        "EXEC_PATH",
        "DNS_PROVIDER",
        "TLS_KEY_TYPE",
    )

    def setUp(self):
        self._saved = {v: os.environ.get(v) for v in self.VARS}
        for v in self.VARS:
            os.environ.pop(v, None)
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self._orig_lego_path = legoman.LEGO_PATH
        legoman.LEGO_PATH = os.path.join(self.root, "lego")
        os.environ["DSTACK_CERT_STATE_DIR"] = os.path.join(self.root, "state")

    def tearDown(self):
        legoman.LEGO_PATH = self._orig_lego_path
        for v, old in self._saved.items():
            if old is None:
                os.environ.pop(v, None)
            else:
                os.environ[v] = old

    def test_profile_flags_strict_and_preferred(self):
        os.environ["ACME_PROFILE"] = "shortlived"
        self.assertEqual(legoman._profile_flags(legoman.ACME_PROD), ["--profile", "shortlived"])

        os.environ["ACME_PROFILE"] = "preferred:shortlived"
        with unittest.mock.patch("legoman.directory_supports_profile", return_value=True):
            self.assertEqual(legoman._profile_flags(legoman.ACME_PROD), ["--profile", "shortlived"])
        with unittest.mock.patch("legoman.directory_supports_profile", return_value=False):
            self.assertEqual(legoman._profile_flags(legoman.ACME_PROD), [])

    def test_shortlived_forces_immediate_replacement_of_90d_cert(self):
        crt, key = legoman.cert_paths("app.example.com")
        _write_cert(crt, key, "app.example.com", days=90)
        os.environ["ACME_PROFILE"] = "shortlived"

        cmds = []

        def fake_run(cmd, timeout=legoman.RUN_TIMEOUT):
            cmds.append(cmd)
            return 0, ""

        with unittest.mock.patch("legoman._run", side_effect=fake_run):
            rc = legoman.run_cert("app.example.com", "")
        self.assertEqual(rc, legoman.EXIT_UNCHANGED)
        self.assertIn("--profile", cmds[0])
        self.assertEqual(cmds[0][cmds[0].index("--profile") + 1], "shortlived")
        self.assertIn("--renew-force", cmds[0])

    def test_preferred_shortlived_guards_against_fallback_loop(self):
        crt, key = legoman.cert_paths("app.example.com")
        _write_cert(crt, key, "app.example.com", days=90)
        os.environ["ACME_PROFILE"] = "preferred:shortlived"
        acme_common.update_fallback_marker(
            crt, "shortlived", False, legoman._fallback_marker_path("app.example.com")
        )

        cmds = []
        with unittest.mock.patch("legoman._run", side_effect=lambda cmd, **kw: cmds.append(cmd) or (0, "")):
            with unittest.mock.patch("legoman.directory_supports_profile", return_value=True):
                rc = legoman.run_cert("app.example.com", "")
        self.assertEqual(rc, legoman.EXIT_UNCHANGED)
        self.assertNotIn("--renew-force", cmds[0])

    def test_strict_shortlived_guards_against_reissuance_loop(self):
        crt, key = legoman.cert_paths("app.example.com")
        _write_cert(crt, key, "app.example.com", days=90)
        os.environ["ACME_PROFILE"] = "shortlived"
        acme_common.update_fallback_marker(
            crt, "shortlived", True, legoman._fallback_marker_path("app.example.com")
        )

        cmds = []
        with unittest.mock.patch("legoman._run", side_effect=lambda cmd, **kw: cmds.append(cmd) or (0, "")):
            rc = legoman.run_cert("app.example.com", "")
        self.assertEqual(rc, legoman.EXIT_UNCHANGED)
        self.assertNotIn("--renew-force", cmds[0])

    def test_error_classification_and_state_recording(self):
        os.environ["ACME_PROFILE"] = "shortlived"
        err_msg = "acme: error: 429 :: urn:ietf:params:acme:error:rateLimited :: too many certificates; retry after 2099-01-01 00:00:00 UTC"
        with unittest.mock.patch("legoman._run", return_value=(1, err_msg)):
            rc = legoman.run_cert("app.example.com", "")
        self.assertEqual(rc, acme_common.EXIT_RATE_LIMITED)
        failure = acme_common.read_domain_failure("app.example.com")
        self.assertIsNotNone(failure)
        self.assertEqual(failure["exit_code"], acme_common.EXIT_RATE_LIMITED)
        self.assertIsNotNone(failure["retry_after"])

    def test_register_without_the_flag_uses_lego_register(self):
        cmds = []

        def fake_run(cmd, **kw):
            cmds.append(cmd)
            os.makedirs(os.path.dirname(legoman.account_file("")), exist_ok=True)
            with open(legoman.account_file(""), "w", encoding="utf-8") as fh:
                fh.write("{}")
            return 0, ""

        with unittest.mock.patch("legoman._run", side_effect=fake_run):
            rc = legoman.register("")
        self.assertEqual(rc, legoman.EXIT_CHANGED)
        self.assertEqual(cmds[0][1:3], ["accounts", "register"])
        self.assertEqual(cmds[0][cmds[0].index("--key-type") + 1], "EC256")

    def test_register_recovers_the_derived_account_key(self):
        # lego v5.10.3 CreateRecoverFlags has no --accept-tos. recover still
        # prompts "Do you want to proceed?"; there is no --yes. stdin y is the
        # non-interactive path. ToS is only on register/run.
        os.environ["DETERMINISTIC_ACME_ACCOUNT"] = "true"
        key = ec.generate_private_key(ec.SECP256R1())
        cmds = []

        stdins = []

        def fake_run(cmd, **kw):
            cmds.append(cmd)
            stdins.append(kw.get("stdin"))
            os.makedirs(os.path.dirname(legoman.account_file("")), exist_ok=True)
            with open(legoman.account_file(""), "w", encoding="utf-8") as fh:
                fh.write("{}")
            return 0, ""

        with unittest.mock.patch("acme_account.account_key", return_value=key), \
             unittest.mock.patch("acme_account.new_account", return_value="https://acme.test/acct/1"), \
             unittest.mock.patch("legoman._run", side_effect=fake_run):
            rc = legoman.register("")
        self.assertEqual(rc, legoman.EXIT_CHANGED)
        self.assertEqual(cmds[0][1:3], ["accounts", "recover"])
        self.assertIn("--private-key", cmds[0])
        self.assertNotIn("--accept-tos", cmds[0])
        self.assertIn(legoman.NO_EMAIL_ACCOUNT, cmds[0])
        self.assertEqual(stdins, ["y\n"])
        self.assertIn("--key-type", cmds[0])
        self.assertEqual(cmds[0][cmds[0].index("--key-type") + 1], "EC256")

    def test_p256_selects_lego_ec256(self):
        os.environ["TLS_KEY_TYPE"] = "P-256"
        self.assertEqual(legoman.key_type(), "EC256")

    def test_deterministic_unset_stays_ec256(self):
        os.environ["DETERMINISTIC_TLS_KEY"] = "true"
        self.assertEqual(legoman.key_type(), "EC256")

    def test_dns01_delegation_uses_exec_raw(self):
        os.environ["CHALLENGE_TYPE"] = "dns-01"
        os.environ["DELEGATION_ZONE"] = "deleg.example.net"
        self.assertEqual(legoman._dns_flags(), ["--dns", "exec"])
        self.assertEqual(os.environ["EXEC_MODE"], "RAW")
        self.assertEqual(os.environ["EXEC_PATH"], "/scripts/acme-dns-alias-hook.sh")
        self.assertEqual(legoman._challenge_flags(), ["--dns", "exec"])

    def test_imports_certbot_wildcard_lineage(self):
        live = os.path.join(self.root, "live", "_wildcard.example.com")
        os.makedirs(live)
        with open(os.path.join(live, "fullchain.pem"), "w", encoding="utf-8") as fh:
            fh.write("CRT\n")
        with open(os.path.join(live, "privkey.pem"), "w", encoding="utf-8") as fh:
            fh.write("KEY\n")
        n = legoman.import_certbot_lineages(os.path.join(self.root, "live"))
        self.assertEqual(n, 1)
        crt, key = legoman.cert_paths("*.example.com")
        with open(crt, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "CRT\n")
        with open(key, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "KEY\n")
        self.assertEqual(legoman.import_certbot_lineages(os.path.join(self.root, "live")), 0)

    def test_maps_ingress_credentials_to_lego_names(self):
        os.environ["CLOUDFLARE_API_TOKEN"] = "cf-token"
        os.environ["LINODE_API_TOKEN"] = "linode-token"
        os.environ["NAMECHEAP_USERNAME"] = "user"
        legoman.apply_dns_credentials()
        self.assertEqual(os.environ["CF_DNS_API_TOKEN"], "cf-token")
        self.assertEqual(os.environ["LINODE_TOKEN"], "linode-token")
        self.assertEqual(os.environ["NAMECHEAP_API_USER"], "user")


if __name__ == "__main__":
    unittest.main(verbosity=2)
