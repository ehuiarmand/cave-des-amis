"""Tests bootstrap superadmin lié à la licence."""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from license_studio.online_api import build_pull_signature, pull_active_license  # noqa: E402
from license_studio.service import (  # noqa: E402
    claim_bootstrap_admin,
    issue_and_record,
    unlock_session,
)
import license as lic  # noqa: E402


class TestBootstrapAdmin(unittest.TestCase):
    MASTER = "boot-master-test"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        os.environ["MAQUIS_STUDIO_HOME"] = str(self.home)
        unlock_session(self.MASTER, self.home)

    def tearDown(self):
        self._tmp.cleanup()
        os.environ.pop("MAQUIS_STUDIO_HOME", None)

    def test_issue_creates_bootstrap_and_pull_then_claim(self):
        issued = issue_and_record(
            master_secret=self.MASTER,
            deployment_id="boot-client",
            customer="Boot SA",
            sites=2,
            expires="2028-01-01",
            admin_username="chef",
            admin_password="SecretBoot1!",
            home=self.home,
        )
        self.assertEqual(issued["bootstrapAdmin"]["username"], "chef")
        self.assertEqual(issued["bootstrapAdmin"]["password"], "SecretBoot1!")
        self.assertIn("site", issued["bootstrapAdmin"])
        self.assertEqual(issued["bootstrapAdmin"]["site"]["nom"], "Boot SA")
        self.assertGreaterEqual(len(issued["bootstrapAdmin"]["stock"]), 5)
        self.assertEqual(issued["bootstrapAdmin"]["deploymentId"], "boot-client")

        secret = lic.derive_verify_secret(self.MASTER, "boot-client")
        ts = int(time.time())
        nonce = "abcdef0123456789"
        sig = build_pull_signature(secret, "boot-client", ts, nonce)
        pulled = pull_active_license(
            deployment_id="boot-client",
            ts=ts,
            nonce=nonce,
            signature=sig,
            expected_secret=secret,
            home=self.home,
        )
        self.assertEqual(pulled["bootstrapAdmin"]["username"], "chef")
        self.assertEqual(pulled["bootstrapAdmin"]["password"], "SecretBoot1!")
        self.assertTrue(pulled["bootstrapAdmin"]["site"]["id"].startswith("maquis-"))
        self.assertGreaterEqual(len(pulled["bootstrapAdmin"]["stock"]), 5)

        claim_bootstrap_admin(deployment_id="boot-client", username="chef", home=self.home)
        ts2 = int(time.time())
        nonce2 = "fedcba9876543210"
        pulled2 = pull_active_license(
            deployment_id="boot-client",
            ts=ts2,
            nonce=nonce2,
            signature=build_pull_signature(secret, "boot-client", ts2, nonce2),
            expected_secret=secret,
            home=self.home,
        )
        self.assertNotIn("bootstrapAdmin", pulled2)


if __name__ == "__main__":
    unittest.main()
