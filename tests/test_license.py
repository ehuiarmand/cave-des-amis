"""Tests — licences Maquis Manager (HMAC, dérivation par déploiement)."""
from __future__ import annotations

import os
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import license as lic  # noqa: E402


class TestLicense(unittest.TestCase):
    MASTER = "test-master-secret-do-not-use-in-prod"
    DEP_A = "client-alpha"
    DEP_B = "client-beta"

    def setUp(self):
        self.secret_a = lic.derive_verify_secret(self.MASTER, self.DEP_A)
        self.secret_b = lic.derive_verify_secret(self.MASTER, self.DEP_B)
        self.payload = {
            "v": 1,
            "lid": "LIC-TEST-001",
            "dep": self.DEP_A,
            "cust": "Client Alpha SARL",
            "intg": "ICGL",
            "iat": "2026-09-21",
            "exp": "2027-09-21",
            "sites": 4,
            "feat": ["qr", "whatsapp"],
        }

    def test_derive_secret_deterministic_and_distinct(self):
        self.assertEqual(self.secret_a, lic.derive_verify_secret(self.MASTER, self.DEP_A))
        self.assertNotEqual(self.secret_a, self.secret_b)
        self.assertEqual(len(self.secret_a), 64)

    def test_sign_verify_roundtrip(self):
        token = lic.sign_license(self.payload, self.secret_a)
        self.assertTrue(token.startswith("MMLIC1."))
        status = lic.verify_license(
            token, self.secret_a, self.DEP_A, today=date(2026, 10, 1), grace_days=7
        )
        self.assertEqual(status.state, "ok")
        self.assertEqual(status.payload["cust"], "Client Alpha SARL")
        self.assertEqual(status.payload["sites"], 4)

    def test_tampered_payload_invalid(self):
        token = lic.sign_license(self.payload, self.secret_a)
        parts = token.split(".")
        # Flip one char in payload segment
        raw = list(parts[1])
        raw[4] = "A" if raw[4] != "A" else "B"
        bad = ".".join([parts[0], "".join(raw), parts[2]])
        status = lic.verify_license(bad, self.secret_a, self.DEP_A, today=date(2026, 10, 1))
        self.assertEqual(status.state, "invalid")

    def test_wrong_secret_invalid(self):
        token = lic.sign_license(self.payload, self.secret_a)
        status = lic.verify_license(token, self.secret_b, self.DEP_A, today=date(2026, 10, 1))
        self.assertEqual(status.state, "invalid")

    def test_deployment_mismatch(self):
        token = lic.sign_license(self.payload, self.secret_a)
        status = lic.verify_license(token, self.secret_a, self.DEP_B, today=date(2026, 10, 1))
        self.assertEqual(status.state, "deployment_mismatch")

    def test_expired_in_grace(self):
        p = dict(self.payload)
        p["exp"] = "2026-09-01"
        token = lic.sign_license(p, self.secret_a)
        status = lic.verify_license(
            token, self.secret_a, self.DEP_A, today=date(2026, 9, 5), grace_days=7
        )
        self.assertEqual(status.state, "grace")

    def test_expired_past_grace(self):
        p = dict(self.payload)
        p["exp"] = "2026-09-01"
        token = lic.sign_license(p, self.secret_a)
        status = lic.verify_license(
            token, self.secret_a, self.DEP_A, today=date(2026, 9, 20), grace_days=7
        )
        self.assertEqual(status.state, "expired")

    def test_perpetual_empty_exp(self):
        p = dict(self.payload)
        p["exp"] = ""
        token = lic.sign_license(p, self.secret_a)
        status = lic.verify_license(
            token, self.secret_a, self.DEP_A, today=date(2030, 1, 1), grace_days=7
        )
        self.assertEqual(status.state, "ok")

    def test_malformed_token(self):
        status = lic.verify_license("not-a-token", self.secret_a, self.DEP_A, today=date.today())
        self.assertEqual(status.state, "invalid")

    def test_unknown_version_prefix(self):
        token = lic.sign_license(self.payload, self.secret_a)
        bad = "MMLIC9" + token[6:]
        status = lic.verify_license(bad, self.secret_a, self.DEP_A, today=date.today())
        self.assertEqual(status.state, "invalid")

    def test_missing_token(self):
        status = lic.verify_license("", self.secret_a, self.DEP_A, today=date.today())
        self.assertEqual(status.state, "missing")

    def test_license_status_disabled_when_not_required(self):
        st = lic.license_status(
            required=False,
            token="",
            secret="",
            deployment_id="",
            today=date.today(),
        )
        self.assertEqual(st.state, "disabled")


if __name__ == "__main__":
    unittest.main()
