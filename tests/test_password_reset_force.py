"""Reset MDP par un tiers force le renouvellement à la prochaine connexion."""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

os.environ.setdefault("MAQUIS_MANAGER_STORAGE", "memory")
os.environ.setdefault("MAQUIS_MANAGER_SKIP_AUTO_CLOTURE", "1")
os.environ["MAQUIS_MANAGER_REQUIRE_MONTHLY_PASSWORD"] = "1"

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from server import (  # noqa: E402
    PASSWORD_FORCE_CHANGE_AT,
    merge_auth_users_scoped,
    password_change_required_for_user,
)

SITE = "maquis-1"


class TestPasswordResetForce(unittest.TestCase):
    def test_manager_reset_serveuse_forces_change(self):
        session = {"username": "dago", "role": "manager", "allowedSiteIds": [SITE]}
        current = [
            {
                "username": "dago",
                "passwordHash": "hash-dago",
                "role": "manager",
                "allowedSiteIds": [SITE],
                "passwordChangedAt": "2026-10-01",
            },
            {
                "username": "carene",
                "passwordHash": "hash-old",
                "role": "serveuse",
                "allowedSiteIds": [SITE],
                "passwordChangedAt": "2026-10-01",
            },
        ]
        incoming = [
            {
                "username": "carene",
                "password": "Nouveau1",
                "role": "serveuse",
                "allowedSiteIds": [SITE],
                "mustChangePassword": True,
            }
        ]
        merged = merge_auth_users_scoped(session, current, incoming, [SITE])
        carene = next(u for u in merged if u["username"] == "carene")
        self.assertEqual(carene["passwordChangedAt"], PASSWORD_FORCE_CHANGE_AT)
        self.assertTrue(carene.get("mustChangePassword"))
        self.assertTrue(password_change_required_for_user(carene))
        self.assertNotEqual(carene["passwordHash"], "hash-old")


if __name__ == "__main__":
    unittest.main()
