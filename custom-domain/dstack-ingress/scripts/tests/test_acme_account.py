#!/usr/bin/env python3
"""The ACME account key is derived from the app key so every replica shares it.

Run: python3 scripts/tests/test_acme_account.py
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from urllib.parse import parse_qs, urlparse
from unittest import mock

from cryptography.hazmat.primitives import serialization

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import acme_account  # noqa: E402
import deterministic_key  # noqa: E402


class TestDeriveAccountKey(unittest.TestCase):
    def test_derivation_is_stable_and_not_the_tls_key(self):
        material = bytes(range(32))
        a = acme_account.derive_account_key(material)
        b = acme_account.derive_account_key(material)
        tls = deterministic_key.derive_private_key(material, "a.example")
        self.assertEqual(
            a.private_numbers().private_value, b.private_numbers().private_value
        )
        self.assertNotEqual(
            a.private_numbers().private_value, tls.private_numbers().private_value
        )
        self.assertEqual(a.curve.name, "secp256r1")

    def test_jwk_roundtrip_to_pem(self):
        key = acme_account.derive_account_key(bytes(range(32)))
        pem = acme_account.pem_from_jwk(acme_account.private_jwk(key))
        loaded = serialization.load_pem_private_key(pem, password=None)
        self.assertEqual(
            loaded.private_numbers().private_value,
            key.private_numbers().private_value,
        )

    def test_getkey_uses_a_dedicated_path(self):
        payload = json.dumps({"key": bytes(range(32)).hex()}).encode()
        with mock.patch(
            "acme_account.subprocess.check_output", return_value=payload
        ) as check:
            key = acme_account.account_key()
        argv = check.call_args[0][0]
        url = argv[-1]
        parsed = urlparse(url)
        query = parse_qs(parsed.query)
        self.assertEqual(query.get("path"), ["acme/account"])
        self.assertEqual(query.get("algorithm"), ["secp256k1"])
        self.assertNotIn("purpose", query)
        self.assertEqual(
            key.private_numbers().private_value,
            acme_account.derive_account_key(bytes(range(32))).private_numbers().private_value,
        )
        self.assertIn("--unix-socket", argv)


class TestCertbotAccountFiles(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.key = acme_account.derive_account_key(bytes(range(32))
        )
        self.uri = "https://acme-v02.api.letsencrypt.org/acme/acct/9"
        self.server = "https://acme-v02.api.letsencrypt.org/directory"

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_writes_jwk_and_registration_uri(self):
        path = acme_account.write_certbot_account(
            self.root, self.server, self.key, self.uri
        )
        with open(os.path.join(path, "private_key.json"), encoding="utf-8") as fh:
            jwk = json.load(fh)
        self.assertEqual(jwk["kty"], "EC")
        self.assertEqual(jwk["crv"], "P-256")
        self.assertIn("d", jwk)
        with open(os.path.join(path, "regr.json"), encoding="utf-8") as fh:
            regr = json.load(fh)
        self.assertEqual(regr["uri"], self.uri)
        with open(os.path.join(path, "meta.json"), encoding="utf-8") as fh:
            meta = json.load(fh)
        self.assertIn("creation_dt", meta)
        self.assertEqual(meta["creation_host"], "dstack-ingress")
        self.assertTrue(path.startswith(os.path.join(self.root, "accounts")))
        self.assertEqual(os.stat(os.path.join(path, "private_key.json")).st_mode & 0o077, 0)


class TestEnabled(unittest.TestCase):
    def setUp(self):
        self._saved = os.environ.get("DETERMINISTIC_ACME_ACCOUNT")

    def tearDown(self):
        if self._saved is None:
            os.environ.pop("DETERMINISTIC_ACME_ACCOUNT", None)
        else:
            os.environ["DETERMINISTIC_ACME_ACCOUNT"] = self._saved

    def test_off_by_default(self):
        os.environ.pop("DETERMINISTIC_ACME_ACCOUNT", None)
        self.assertFalse(acme_account.enabled())

    def test_on_when_set_true(self):
        os.environ["DETERMINISTIC_ACME_ACCOUNT"] = "true"
        self.assertTrue(acme_account.enabled())


class TestNewAccount(unittest.TestCase):
    def test_posts_newaccount_signed_with_the_derived_key(self):
        key = acme_account.derive_account_key(bytes(range(32)))
        posts = []

        def fake_http(method, url, data=None, headers=None):
            if url.endswith("/directory"):
                return 200, {}, json.dumps({
                    "newNonce": "https://acme.test/nonce",
                    "newAccount": "https://acme.test/new-acct",
                }).encode()
            if url.endswith("/nonce"):
                return 204, {"Replay-Nonce": "n1"}, b""
            if url.endswith("/new-acct"):
                posts.append(json.loads(data))
                return 201, {"Location": "https://acme.test/acct/1"}, b"{}"
            raise AssertionError(url)

        with mock.patch("acme_account._http", fake_http):
            uri = acme_account.new_account(
                "https://acme.test/directory", key, email=""
            )
        self.assertEqual(uri, "https://acme.test/acct/1")
        protected = json.loads(
            acme_account._b64url_decode(posts[0]["protected"])
        )
        self.assertEqual(protected["alg"], "ES256")
        self.assertEqual(protected["jwk"]["kty"], "EC")
        self.assertEqual(protected["jwk"]["crv"], "P-256")
        self.assertNotIn("d", protected["jwk"])
        payload = json.loads(acme_account._b64url_decode(posts[0]["payload"]))
        self.assertTrue(payload["termsOfServiceAgreed"])
        self.assertNotIn("contact", payload)

    def test_returns_existing_account_on_http_200(self):
        key = acme_account.derive_account_key(bytes(range(32)))

        def fake_http(method, url, data=None, headers=None):
            if url.endswith("/directory"):
                return 200, {}, json.dumps({
                    "newNonce": "https://acme.test/nonce",
                    "newAccount": "https://acme.test/new-acct",
                }).encode()
            if url.endswith("/nonce"):
                return 204, {"Replay-Nonce": "n1"}, b""
            if url.endswith("/new-acct"):
                return 200, {"Location": "https://acme.test/acct/already"}, b"{}"
            raise AssertionError(url)

        with mock.patch("acme_account._http", fake_http):
            uri = acme_account.new_account(
                "https://acme.test/directory", key, email=""
            )
        self.assertEqual(uri, "https://acme.test/acct/already")

    def test_retries_on_badnonce(self):
        key = acme_account.derive_account_key(bytes(range(32)))
        posts = []

        def fake_http(method, url, data=None, headers=None):
            if url.endswith("/directory"):
                return 200, {}, json.dumps({
                    "newNonce": "https://acme.test/nonce",
                    "newAccount": "https://acme.test/new-acct",
                }).encode()
            if url.endswith("/nonce"):
                return 204, {"Replay-Nonce": f"n{len(posts)+1}"}, b""
            if url.endswith("/new-acct"):
                posts.append(1)
                if len(posts) == 1:
                    return 400, {}, b'urn:ietf:params:acme:error:badNonce'
                return 201, {"Location": "https://acme.test/acct/1"}, b"{}"
            raise AssertionError(url)

        with mock.patch("acme_account._http", fake_http):
            uri = acme_account.new_account(
                "https://acme.test/directory", key, email=""
            )
        self.assertEqual(uri, "https://acme.test/acct/1")
        self.assertEqual(len(posts), 2)


class TestEnsureCertbotAccount(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.key = acme_account.derive_account_key(bytes(range(32)))
        self.server = "https://acme.test/directory"

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_skips_acme_when_the_derived_account_is_already_on_disk(self):
        acme_account.write_certbot_account(
            self.root, self.server, self.key, "https://acme.test/acct/1"
        )
        with mock.patch("acme_account.new_account") as new_account:
            uri = acme_account.ensure_certbot_account(
                self.root, self.server, self.key, email=""
            )
        new_account.assert_not_called()
        self.assertEqual(uri, "https://acme.test/acct/1")

    def test_removes_a_foreign_account_so_certbot_cannot_pick_it(self):
        other = os.path.join(
            self.root, "accounts", "acme.test", "directory", "deadbeef"
        )
        os.makedirs(other)
        with open(os.path.join(other, "regr.json"), "w", encoding="utf-8") as fh:
            fh.write("{}")
        acme_account.write_certbot_account(
            self.root, self.server, self.key, "https://acme.test/acct/1"
        )
        acme_account.ensure_certbot_account(
            self.root, self.server, self.key, email=""
        )
        self.assertFalse(os.path.isdir(other))
        self.assertTrue(
            os.path.isdir(
                os.path.join(
                    self.root,
                    "accounts",
                    "acme.test",
                    "directory",
                    acme_account.certbot_account_id(self.key),
                )
            )
        )

    def test_keeps_an_account_still_named_by_a_renewal_conf(self):
        other = os.path.join(
            self.root, "accounts", "acme.test", "directory", "oldaccount"
        )
        os.makedirs(other)
        with open(os.path.join(other, "regr.json"), "w", encoding="utf-8") as fh:
            fh.write("{}")
        renewal = os.path.join(self.root, "renewal")
        os.makedirs(renewal)
        with open(os.path.join(renewal, "example.com.conf"), "w", encoding="utf-8") as fh:
            fh.write("account = oldaccount\n")
        acme_account.write_certbot_account(
            self.root, self.server, self.key, "https://acme.test/acct/1"
        )
        acme_account.ensure_certbot_account(
            self.root, self.server, self.key, email="", renewal_dir=renewal
        )
        self.assertTrue(os.path.isdir(other))


if __name__ == "__main__":
    unittest.main()
