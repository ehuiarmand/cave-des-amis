"""Tests — merge_ventes_scoped : un remplacement complet ne doit pas effacer
l'historique antérieur à la fenêtre chaude (que le client ne reçoit jamais au login)."""
from __future__ import annotations

import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

os.environ.setdefault("MAQUIS_MANAGER_STORAGE", "memory")
os.environ.setdefault("MAQUIS_MANAGER_SKIP_AUTO_CLOTURE", "1")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import server  # noqa: E402


def _iso_days_ago(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")


class TestMergeVentesScoped(unittest.TestCase):
    SITE = "maquis-1"

    def _merge(self, current, incoming):
        return server.merge_ventes_scoped(current, incoming, {self.SITE}, [self.SITE])

    def test_cold_ventes_preserved_when_client_sends_only_hot_window(self):
        """Régression : le client (fenêtre chaude seule) renvoie un remplacement complet
        des ventes ; les ventes antérieures à HISTORY_HOT_DAYS ne doivent pas disparaître."""
        cold_date = _iso_days_ago(server.HISTORY_HOT_DAYS + 30)
        hot_date = _iso_days_ago(5)
        current = [
            {"id": 1, "siteId": self.SITE, "date": cold_date, "article": "ANCIENNE"},
            {"id": 2, "siteId": self.SITE, "date": hot_date, "article": "RECENTE"},
        ]
        # Le client ne possède que la vente chaude (id 2), et la renvoie en entier.
        incoming = [{"id": 2, "siteId": self.SITE, "date": hot_date, "article": "RECENTE-MAJ"}]
        merged = self._merge(current, incoming)
        by_id = {r["id"]: r for r in merged}
        self.assertIn(1, by_id, "la vente ancienne (hors fenêtre chaude) doit être conservée")
        self.assertEqual(by_id[1]["article"], "ANCIENNE")
        self.assertIn(2, by_id)
        self.assertEqual(by_id[2]["article"], "RECENTE-MAJ")

    def test_hot_vente_absent_from_payload_is_removed(self):
        """Comportement voulu conservé : une vente de la fenêtre chaude absente du
        payload est bien retirée (suppression de facture en correction)."""
        hot_a = _iso_days_ago(3)
        hot_b = _iso_days_ago(4)
        current = [
            {"id": 10, "siteId": self.SITE, "date": hot_a},
            {"id": 11, "siteId": self.SITE, "date": hot_b},
        ]
        incoming = [{"id": 10, "siteId": self.SITE, "date": hot_a}]
        merged = self._merge(current, incoming)
        ids = {r["id"] for r in merged}
        self.assertEqual(ids, {10}, "la vente chaude absente du payload doit être supprimée")

    def test_cold_vente_can_still_be_updated_when_resent(self):
        """Si le client renvoie explicitement une ligne ancienne, sa version prime (pas de doublon)."""
        cold_date = _iso_days_ago(server.HISTORY_HOT_DAYS + 10)
        current = [{"id": 5, "siteId": self.SITE, "date": cold_date, "article": "V1"}]
        incoming = [{"id": 5, "siteId": self.SITE, "date": cold_date, "article": "V2"}]
        merged = [r for r in self._merge(current, incoming) if r["id"] == 5]
        self.assertEqual(len(merged), 1, "pas de doublon pour une ligne ancienne renvoyée")
        self.assertEqual(merged[0]["article"], "V2")

    def test_out_of_scope_ventes_untouched(self):
        """Les ventes hors périmètre autorisé ne sont jamais modifiées."""
        other = [{"id": 99, "siteId": "maquis-2", "date": _iso_days_ago(2)}]
        merged = self._merge(other, [])
        self.assertEqual([r["id"] for r in merged], [99])


if __name__ == "__main__":
    unittest.main()
