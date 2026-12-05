"""Tests — merge_ventes_scoped ne doit jamais supprimer les ventes froides.

Regression : depuis l'arrivee du bootstrap « fenetre chaude » (public_state ne
renvoie que les ventes recentes), un PUT ventes en remplacement total (sans
_putDelta, ex. decalage des dates comptables) ne doit pas effacer les ventes
plus anciennes que la fenetre chaude, que le client ne possede pas.
"""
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


def _iso(days_ago: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime("%Y-%m-%d")


class TestMergeVentesHotCold(unittest.TestCase):
    def setUp(self):
        self.allowed = {"maquis-1"}
        self.site_ids = ["maquis-1"]
        self.hot = server.HISTORY_HOT_DAYS

    def test_cold_sales_preserved_on_full_replace(self):
        """Un remplacement total avec seulement la fenetre chaude conserve l'ancien."""
        cold = {"id": 1, "siteId": "maquis-1", "date": _iso(self.hot + 120), "prix": 10000}
        hot_old = {"id": 2, "siteId": "maquis-1", "date": _iso(3), "prix": 5000}
        current = [cold, hot_old]

        # Le client ne renvoie que la vente chaude (date decalee de +1 jour).
        hot_shifted = {"id": 2, "siteId": "maquis-1", "date": _iso(2), "prix": 5000}
        incoming = [hot_shifted]

        merged = server.merge_ventes_scoped(current, incoming, self.allowed, self.site_ids)
        by_id = {r["id"]: r for r in merged}

        self.assertIn(1, by_id, "La vente froide ne doit jamais etre supprimee.")
        self.assertEqual(by_id[1], cold)
        self.assertIn(2, by_id)
        self.assertEqual(by_id[2]["date"], hot_shifted["date"], "La vente chaude doit etre mise a jour.")
        self.assertEqual(len(merged), 2, "Pas de doublon.")

    def test_hot_sale_absent_is_still_deleted(self):
        """Une vente chaude absente du payload reste une suppression (correction facture)."""
        keep = {"id": 10, "siteId": "maquis-1", "date": _iso(5), "prix": 1000}
        to_delete = {"id": 11, "siteId": "maquis-1", "date": _iso(6), "prix": 2000}
        current = [keep, to_delete]

        merged = server.merge_ventes_scoped(current, [keep], self.allowed, self.site_ids)
        ids = {r["id"] for r in merged}
        self.assertEqual(ids, {10}, "La vente chaude absente doit bien etre supprimee.")

    def test_cold_sale_can_be_overwritten_when_present(self):
        """Si le payload fournit la vente froide (meme id), sa version gagne — pas de doublon."""
        cold = {"id": 20, "siteId": "maquis-1", "date": _iso(self.hot + 200), "prix": 7000}
        updated = {"id": 20, "siteId": "maquis-1", "date": _iso(self.hot + 200), "prix": 7777}
        merged = server.merge_ventes_scoped([cold], [updated], self.allowed, self.site_ids)
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["prix"], 7777)

    def test_out_of_scope_sales_untouched(self):
        """Les ventes hors perimetre ne sont jamais modifiees."""
        other = {"id": 30, "siteId": "maquis-2", "date": _iso(2), "prix": 999}
        mine = {"id": 31, "siteId": "maquis-1", "date": _iso(2), "prix": 100}
        merged = server.merge_ventes_scoped([other, mine], [mine], self.allowed, self.site_ids)
        ids = {r["id"] for r in merged}
        self.assertEqual(ids, {30, 31})


if __name__ == "__main__":
    unittest.main()
