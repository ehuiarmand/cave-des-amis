"""Politique de renouvellement du mot de passe : 90 jours."""
from __future__ import annotations

import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

os.environ.setdefault("MAQUIS_MANAGER_STORAGE", "memory")
os.environ.setdefault("MAQUIS_MANAGER_SKIP_AUTO_CLOTURE", "1")
os.environ["MAQUIS_MANAGER_REQUIRE_MONTHLY_PASSWORD"] = "1"

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from server import (  # noqa: E402
    PASSWORD_FORCE_CHANGE_AT,
    PASSWORD_MAX_AGE_DAYS,
    grandfather_password_month_if_needed,
    password_change_required_for_user,
)


def _iso_days_ago(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")


class TestPasswordPolicy90Days(unittest.TestCase):
    def test_max_age_is_90(self):
        self.assertEqual(PASSWORD_MAX_AGE_DAYS, 90)

    def test_fresh_password_not_required(self):
        user = {"username": "a", "passwordChangedAt": _iso_days_ago(0)}
        self.assertFalse(password_change_required_for_user(user))

    def test_password_changed_89_days_ago_ok(self):
        user = {"username": "a", "passwordChangedAt": _iso_days_ago(89)}
        self.assertFalse(password_change_required_for_user(user))

    def test_password_changed_90_days_ago_required(self):
        user = {"username": "a", "passwordChangedAt": _iso_days_ago(90)}
        self.assertTrue(password_change_required_for_user(user))

    def test_password_changed_120_days_ago_required(self):
        user = {"username": "a", "passwordChangedAt": _iso_days_ago(120)}
        self.assertTrue(password_change_required_for_user(user))

    def test_policy_disabled(self):
        user = {"username": "a", "passwordChangedAt": _iso_days_ago(200)}
        with mock.patch.dict(os.environ, {"MAQUIS_MANAGER_REQUIRE_MONTHLY_PASSWORD": "0"}):
            # Re-import gate uses _env_first each call — monthly_password_change_required reads env live
            from server import monthly_password_change_required

            self.assertFalse(monthly_password_change_required())
            self.assertFalse(password_change_required_for_user(user))


    def test_unparseable_password_changed_at_requires_change(self):
        user = {"username": "a", "passwordChangedAt": "never"}
        self.assertTrue(password_change_required_for_user(user))

    def test_invalid_calendar_date_requires_change(self):
        user = {"username": "a", "passwordChangedAt": "2026-13-01"}
        self.assertTrue(password_change_required_for_user(user))

    def test_legacy_yyyy_mm_recent_ok(self):
        recent = datetime.now(timezone.utc).strftime("%Y-%m")
        user = {"username": "a", "passwordChangedAt": recent}
        self.assertFalse(password_change_required_for_user(user))


    def test_must_change_password_flag_forces(self):
        user = {"username": "a", "passwordChangedAt": _iso_days_ago(0), "mustChangePassword": True}
        self.assertTrue(password_change_required_for_user(user))

    def test_force_sentinel_requires_change(self):
        user = {"username": "a", "passwordChangedAt": PASSWORD_FORCE_CHANGE_AT}
        self.assertTrue(password_change_required_for_user(user))

    def test_grandfather_skips_when_must_change(self):
        user = {"username": "a", "mustChangePassword": True}
        self.assertFalse(grandfather_password_month_if_needed(user))
        self.assertNotIn("passwordChangedAt", user)

    def test_grandfather_sets_today_when_missing(self):
        user = {"username": "a"}
        self.assertTrue(grandfather_password_month_if_needed(user))
        self.assertEqual(user["passwordChangedAt"], datetime.now(timezone.utc).strftime("%Y-%m-%d"))
        self.assertFalse(password_change_required_for_user(user))


if __name__ == "__main__":
    unittest.main()
