"""Le choix permanent / rotation est conservé sur le compte, sans changer le rôle."""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

os.environ.setdefault("MAQUIS_MANAGER_STORAGE", "memory")
os.environ.setdefault("MAQUIS_MANAGER_SKIP_AUTO_CLOTURE", "1")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from server import merge_auth_users_scoped, merge_work_shifts_scoped  # noqa: E402

SITE = "maquis-1"
SITES = [SITE]


def user(**kwargs):
    base = {
        "username": "nadia",
        "passwordHash": "hash",
        "role": "serveuse",
        "allowedSiteIds": [SITE],
        "twoFactorEnabled": False,
    }
    base.update(kwargs)
    return base


class TestPlanningPermanent(unittest.TestCase):
    def test_manager_can_mark_serveuse_permanent(self):
        session = {"username": "dago", "role": "manager", "allowedSiteIds": [SITE]}
        merged = merge_auth_users_scoped(
            session,
            [user(), user(username="dago", role="manager")],
            [user(passwordHash="", planningPermanent=True)],
            SITES,
        )
        nadia = next(u for u in merged if u["username"] == "nadia")
        self.assertTrue(nadia["planningPermanent"])
        self.assertEqual(nadia["role"], "serveuse")
        self.assertEqual(nadia["passwordHash"], "hash")

    def test_missing_flag_keeps_the_saved_choice(self):
        session = {"username": "dago", "role": "manager", "allowedSiteIds": [SITE]}
        merged = merge_auth_users_scoped(
            session,
            [user(planningPermanent=True), user(username="dago", role="manager")],
            [user(passwordHash="")],
            SITES,
        )
        nadia = next(u for u in merged if u["username"] == "nadia")
        self.assertTrue(nadia["planningPermanent"])

    def test_manager_can_mark_another_manager_without_changing_role(self):
        session = {"username": "dago", "role": "manager", "allowedSiteIds": [SITE]}
        merged = merge_auth_users_scoped(
            session,
            [
                user(username="dago", role="manager"),
                user(username="ama", role="manager", passwordHash="keep"),
            ],
            [{
                "username": "ama",
                "role": "superadmin",
                "allowedSiteIds": [SITE],
                "planningPermanent": True,
                "password": "pirate",
            }],
            SITES,
        )
        ama = next(u for u in merged if u["username"] == "ama")
        self.assertTrue(ama["planningPermanent"])
        self.assertEqual(ama["role"], "manager")
        self.assertEqual(ama["passwordHash"], "keep")

    def test_shift_of_removed_person_is_dropped(self):
        session = {"username": "dago", "role": "manager", "allowedSiteIds": ["maquis-3"]}
        rows = [
            {"id": 1, "siteId": "maquis-3", "username": "anais", "date": "2026-10-12", "startTime": "18:00", "endTime": "02:00"},
            {"id": 552, "siteId": "maquis-3", "username": "marthe", "date": "2026-05-23", "startTime": "09:00", "endTime": "11:00"},
        ]
        users = [{"username": "anais", "role": "serveuse", "allowedSiteIds": ["maquis-3"]}]
        merged = merge_work_shifts_scoped(
            rows, rows, session, {"maquis-3"}, ["maquis-3"], users, snapshot=True,
        )
        names = [row["username"] for row in merged]
        self.assertEqual(names, ["anais"])


if __name__ == "__main__":
    unittest.main()
