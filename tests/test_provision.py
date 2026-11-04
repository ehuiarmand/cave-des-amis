"""Tests provision SaaS (mock HTTP)."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from license_studio.provision import ProvisionError, provision_client_on_app  # noqa: E402


class TestProvision(unittest.TestCase):
    def test_provision_ok(self):
        class FakeResp:
            status = 200

            def read(self):
                return json.dumps(
                    {"ok": True, "data": {"username": "admin", "siteId": "maquis-x"}}
                ).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        with patch("urllib.request.urlopen", return_value=FakeResp()):
            data = provision_client_on_app(
                {"username": "admin", "password": "x", "site": {"id": "maquis-x", "nom": "X"}},
                provision_url="https://app.example.com",
                provision_secret="secret",
            )
        self.assertEqual(data["username"], "admin")

    def test_missing_config(self):
        with self.assertRaises(ProvisionError):
            provision_client_on_app({"username": "a", "password": "b"}, provision_url="", provision_secret="")


if __name__ == "__main__":
    unittest.main()
