#!/usr/bin/env python3
"""Challenge TXT records must add and delete only their own value.

Replicas of one app share `_acme-challenge.<domain>` (and the delegated
alias of that name). A write or cleanup that replaces the whole TXT set
deletes another replica's in-flight challenge, so validation fails.

Run: python3 scripts/tests/test_txt_records.py
"""

import base64
import hashlib
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from dns_providers.base import DNSProvider, DNSRecord, RecordType  # noqa: E402
from dns_providers.namecheap import NamecheapDNSProvider  # noqa: E402

SCRIPTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
HOOK = os.path.join(SCRIPTS_DIR, "acme-dns-alias-hook.sh")


class FakeProvider(DNSProvider):
    """In-memory provider: each create is a new record, delete is by id."""

    def __init__(self, records=None):
        super().__init__()
        self.records = list(records or [])
        self._next_id = 1

    def get_dns_records(self, name, record_type=None):
        wanted = name.rstrip(".").lower()
        out = []
        for record in self.records:
            if record.name.rstrip(".").lower() != wanted:
                continue
            if record_type is not None and record.type != record_type:
                continue
            out.append(record)
        return out

    def create_dns_record(self, record):
        created = DNSRecord(
            id=str(self._next_id),
            name=record.name,
            type=record.type,
            content=record.content,
            ttl=record.ttl,
        )
        self._next_id += 1
        self.records.append(created)
        return True

    def delete_dns_record(self, record_id, domain):
        before = len(self.records)
        self.records = [r for r in self.records if r.id != record_id]
        return len(self.records) < before

    def create_caa_record(self, caa_record):
        return True

    def values(self, name, record_type=RecordType.TXT):
        return [r.content for r in self.get_dns_records(name, record_type)]


CHALLENGE = "_acme-challenge.app.example.com.deleg.example.net"
OURS = "challenge-value-from-this-replica"
THEIRS = "challenge-value-from-other-replica"


class TestAdditiveChallengeTxt(unittest.TestCase):
    def test_add_does_not_delete_another_replicas_value(self):
        provider = FakeProvider(
            [DNSRecord(id="1", name=CHALLENGE, type=RecordType.TXT, content=THEIRS)]
        )
        provider._next_id = 2
        self.assertTrue(
            provider.set_txt_record(CHALLENGE, OURS, exclusive=False)
        )
        self.assertCountEqual(provider.values(CHALLENGE), [THEIRS, OURS])

    def test_cleanup_deletes_only_our_value(self):
        provider = FakeProvider(
            [
                DNSRecord(id="1", name=CHALLENGE, type=RecordType.TXT, content=THEIRS),
                DNSRecord(id="2", name=CHALLENGE, type=RecordType.TXT, content=OURS),
            ]
        )
        self.assertTrue(provider.unset_txt_record(CHALLENGE, content=OURS))
        self.assertEqual(provider.values(CHALLENGE), [THEIRS])

    def test_app_address_replace_still_leaves_one_value(self):
        name = "_dstack-app-address.app.example.com"
        provider = FakeProvider(
            [DNSRecord(id="1", name=name, type=RecordType.TXT, content="old-app:443")]
        )
        provider._next_id = 2
        self.assertTrue(provider.set_txt_record(name, "new-app:443"))
        self.assertEqual(provider.values(name), ["new-app:443"])

    def test_has_txt_sees_only_matching_content(self):
        provider = FakeProvider(
            [DNSRecord(id="1", name=CHALLENGE, type=RecordType.TXT, content=THEIRS)]
        )
        self.assertFalse(provider.has_txt_record(CHALLENGE, OURS))
        self.assertTrue(provider.has_txt_record(CHALLENGE, THEIRS))


def namecheap_provider(hosts):
    provider = NamecheapDNSProvider.__new__(NamecheapDNSProvider)
    zone = {"hosts": [dict(h) for h in hosts], "written": None}

    def get_hosts(sld, tld):
        return [dict(h) for h in zone["hosts"]], "FWD"

    def set_dns(sld, tld, records, email_type):
        zone["hosts"] = [dict(h) for h in records]
        zone["written"] = records
        return True

    provider._get_domain_info = lambda name: ("example", "com")
    provider._get_hosts = get_hosts
    provider._set_dns_records = set_dns
    return provider, zone


def _txt_addresses(records, name):
    return [
        h["Address"]
        for h in records
        if h.get("Type") == "TXT" and h.get("Name") == name
    ]


class TestNamecheapTxtOwnValue(unittest.TestCase):
    def test_create_txt_keeps_another_replicas_value(self):
        provider, zone = namecheap_provider(
            [
                {
                    "Name": "_acme-challenge",
                    "Type": "TXT",
                    "Address": THEIRS,
                    "TTL": "60",
                },
                {"Name": "@", "Type": "A", "Address": "1.2.3.4", "TTL": "60"},
            ]
        )
        record = DNSRecord(
            id=None,
            name="_acme-challenge.example.com",
            type=RecordType.TXT,
            content=OURS,
        )
        self.assertTrue(provider.create_dns_record(record))
        self.assertCountEqual(
            _txt_addresses(zone["written"], "_acme-challenge"), [THEIRS, OURS]
        )
        self.assertTrue(
            any(h.get("Type") == "A" and h.get("Name") == "@" for h in zone["written"])
        )

    def test_cleanup_deletes_only_our_value(self):
        provider, zone = namecheap_provider(
            [
                {
                    "Name": "_acme-challenge",
                    "Type": "TXT",
                    "Address": THEIRS,
                    "TTL": "60",
                },
                {
                    "Name": "_acme-challenge",
                    "Type": "TXT",
                    "Address": OURS,
                    "TTL": "60",
                },
                {"Name": "@", "Type": "A", "Address": "1.2.3.4", "TTL": "60"},
            ]
        )
        self.assertTrue(
            provider.unset_txt_record(
                "_acme-challenge.example.com", content=OURS
            )
        )
        self.assertEqual(
            _txt_addresses(zone["written"], "_acme-challenge"), [THEIRS]
        )
        self.assertTrue(
            any(h.get("Type") == "A" and h.get("Name") == "@" for h in zone["written"])
        )

    def test_app_address_replace_still_leaves_one_value(self):
        provider, zone = namecheap_provider(
            [
                {
                    "Name": "_dstack-app-address",
                    "Type": "TXT",
                    "Address": "old-app:443",
                    "TTL": "60",
                },
                {"Name": "@", "Type": "A", "Address": "1.2.3.4", "TTL": "60"},
            ]
        )
        self.assertTrue(
            provider.set_txt_record(
                "_dstack-app-address.example.com", "new-app:443"
            )
        )
        self.assertEqual(
            _txt_addresses(zone["written"], "_dstack-app-address"),
            ["new-app:443"],
        )
        self.assertTrue(
            any(h.get("Type") == "A" and h.get("Name") == "@" for h in zone["written"])
        )


KEY_AUTH = "token.thumbprint"
DNS01_TXT = (
    base64.urlsafe_b64encode(hashlib.sha256(KEY_AUTH.encode()).digest())
    .rstrip(b"=")
    .decode()
)


class TestAliasHook(unittest.TestCase):
    """The lego exec hook must add/delete only our dns-01 value."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.log = os.path.join(self.dir, "dnsman.log")
        stub = os.path.join(self.dir, "dnsman.py")
        with open(stub, "w", encoding="utf-8") as fh:
            fh.write(
                "#!/usr/bin/env python3\n"
                "import sys\n"
                f"open({self.log!r}, 'a').write(' '.join(sys.argv[1:]) + chr(10))\n"
            )
        os.chmod(stub, stat.S_IRWXU)
        self.env = {
            **os.environ,
            "PATH": self.dir + os.pathsep + os.environ.get("PATH", ""),
            "DELEGATION_ZONE": "deleg.example.net",
            "DELEGATION_PROPAGATION_SECONDS": "0",
            "DELEGATION_RECHECK_SECONDS": "0",
        }

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _run(self, action):
        return subprocess.run(
            [HOOK, action, "--", "app.example.com", "token", KEY_AUTH],
            env=self.env,
            check=True,
            capture_output=True,
            text=True,
        )

    def _logged(self):
        with open(self.log, encoding="utf-8") as fh:
            return fh.read()

    def test_present_adds_our_value_without_replacing_the_set(self):
        self._run("present")
        logged = self._logged()
        self.assertIn("set_txt", logged)
        self.assertIn("--add", logged)
        self.assertIn(DNS01_TXT, logged)
        self.assertIn(
            "_acme-challenge.app.example.com.deleg.example.net", logged
        )

    def test_cleanup_deletes_only_our_value(self):
        self._run("cleanup")
        logged = self._logged()
        self.assertTrue(logged.startswith("unset_txt "), logged)
        self.assertIn(DNS01_TXT, logged)
        self.assertIn("--content=", logged)

    def test_present_readds_if_the_value_is_missing_after_wait(self):
        stub = os.path.join(self.dir, "dnsman.py")
        state = os.path.join(self.dir, "has_txt.count")
        with open(stub, "w", encoding="utf-8") as fh:
            fh.write(
                "#!/usr/bin/env python3\n"
                "import os, sys\n"
                f"open({self.log!r}, 'a').write(' '.join(sys.argv[1:]) + chr(10))\n"
                "if sys.argv[1] == 'has_txt':\n"
                f"    n = int(open({state!r}).read()) if os.path.exists({state!r}) else 0\n"
                f"    open({state!r}, 'w').write(str(n + 1))\n"
                "    sys.exit(0 if n else 1)\n"
            )
        os.chmod(stub, stat.S_IRWXU)
        self._run("present")
        logged = self._logged()
        self.assertEqual(logged.count("set_txt "), 2, logged)
        self.assertEqual(logged.count("--add"), 2, logged)
        self.assertEqual(logged.count("has_txt "), 2, logged)

    def test_present_fails_if_value_still_missing_after_readd(self):
        stub = os.path.join(self.dir, "dnsman.py")
        with open(stub, "w", encoding="utf-8") as fh:
            fh.write(
                "#!/usr/bin/env python3\n"
                "import sys\n"
                f"open({self.log!r}, 'a').write(' '.join(sys.argv[1:]) + chr(10))\n"
                "sys.exit(1 if sys.argv[1] == 'has_txt' else 0)\n"
            )
        os.chmod(stub, stat.S_IRWXU)
        result = subprocess.run(
            [HOOK, "present", "--", "app.example.com", "token", KEY_AUTH],
            env=self.env,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(result.returncode, 0, result.stderr)
        logged = self._logged()
        self.assertEqual(logged.count("set_txt "), 2, logged)
        self.assertEqual(logged.count("has_txt "), 2, logged)

    def test_present_rejects_a_bad_recheck_wait(self):
        self.env["DELEGATION_RECHECK_SECONDS"] = "nope"
        stub = os.path.join(self.dir, "dnsman.py")
        with open(stub, "w", encoding="utf-8") as fh:
            fh.write(
                "#!/usr/bin/env python3\n"
                "import sys\n"
                f"open({self.log!r}, 'a').write(' '.join(sys.argv[1:]) + chr(10))\n"
                "sys.exit(1 if sys.argv[1] == 'has_txt' else 0)\n"
            )
        os.chmod(stub, stat.S_IRWXU)
        result = subprocess.run(
            [HOOK, "present", "--", "app.example.com", "token", KEY_AUTH],
            env=self.env,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertIn("DELEGATION_RECHECK_SECONDS", result.stderr)


if __name__ == "__main__":
    unittest.main()
