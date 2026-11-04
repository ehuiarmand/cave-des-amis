"""Tests — pull / sync licence en ligne."""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from license_studio.online_api import build_pull_signature, pull_active_license  # noqa: E402
from license_studio.service import LicenseStudioError, issue_and_record, unlock_session  # noqa: E402
from license_studio import storage as st  # noqa: E402
import license as lic  # noqa: E402
from license_sync import sync_license_once, write_license_key  # noqa: E402


class TestOnlineLicensePull(unittest.TestCase):
    MASTER = "online-master-test"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        os.environ["MAQUIS_STUDIO_HOME"] = str(self.home)
        unlock_session(self.MASTER, self.home)
        issued = issue_and_record(
            master_secret=self.MASTER,
            deployment_id="online-client",
            customer="Online SA",
            sites=2,
            expires="2028-01-01",
            home=self.home,
        )
        self.token = issued["token"]
        self.secret = lic.derive_verify_secret(self.MASTER, "online-client")

    def tearDown(self):
        self._tmp.cleanup()
        os.environ.pop("MAQUIS_STUDIO_HOME", None)

    def test_pull_ok(self):
        ts = int(time.time())
        nonce = "abcdef0123456789"
        sig = build_pull_signature(self.secret, "online-client", ts, nonce)
        data = pull_active_license(
            deployment_id="online-client",
            ts=ts,
            nonce=nonce,
            signature=sig,
            expected_secret=self.secret,
            home=self.home,
        )
        self.assertEqual(data["token"], self.token)

    def test_pull_bad_sig(self):
        ts = int(time.time())
        with self.assertRaises(LicenseStudioError):
            pull_active_license(
                deployment_id="online-client",
                ts=ts,
                nonce="abcdef0123456789",
                signature="00" * 32,
                expected_secret=self.secret,
                home=self.home,
            )

    def test_sync_writes_key(self):
        key_path = self.home / "license.key"
        payload = {
            "ok": True,
            "data": {
                "token": self.token,
                "licenseId": "LIC-X",
                "expires": "2028-01-01",
                "status": "active",
            },
        }

        class FakeResp:
            status = 200

            def read(self):
                return json.dumps(payload).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_open(req, timeout=15):
            return FakeResp()

        result = sync_license_once(
            server_url="https://licenses.example.com",
            deployment_id="online-client",
            license_secret=self.secret,
            license_path=key_path,
            opener=fake_open,
        )
        self.assertTrue(result["changed"])
        self.assertEqual(key_path.read_text(encoding="utf-8").strip(), self.token)
        # second sync no change
        result2 = sync_license_once(
            server_url="https://licenses.example.com",
            deployment_id="online-client",
            license_secret=self.secret,
            license_path=key_path,
            opener=fake_open,
        )
        self.assertFalse(result2["changed"])


if __name__ == "__main__":
    unittest.main()
