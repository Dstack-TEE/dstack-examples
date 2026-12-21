#!/usr/bin/env python3
"""The ACME account key is derived from the app key so every replica shares it.

Run: python3 scripts/tests/test_acme_account.py
"""

import json
import os
import sys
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
                    return 400, {}, b"urn:ietf:params:acme:error:badNonce"
                return 201, {"Location": "https://acme.test/acct/1"}, b"{}"
            raise AssertionError(url)

        with mock.patch("acme_account._http", fake_http):
            uri = acme_account.new_account(
                "https://acme.test/directory", key, email=""
            )
        self.assertEqual(uri, "https://acme.test/acct/1")
        self.assertEqual(len(posts), 2)


if __name__ == "__main__":
    unittest.main()
