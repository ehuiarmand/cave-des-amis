"""Tests — perte de ventes lors du décalage des dates comptables (historique hot/cold).

Depuis l'archivage hot/cold, le client ne reçoit au login que la fenêtre chaude des
ventes (filter_hot_history_rows). Le décalage des dates comptables
(applySuperadminAccountingJournalDayShift) renvoie `state.ventes` : s'il est envoyé en
remplacement total de périmètre (merge_ventes_scoped), toutes les ventes hors fenêtre
disparaissent côté serveur. En mode delta (merge_scoped_rows), elles sont conservées.
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

os.environ.setdefault("MAQUIS_MANAGER_STORAGE", "memory")
os.environ.setdefault("MAQUIS_MANAGER_SKIP_AUTO_CLOTURE", "1")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import server  # noqa: E402


class TestVentesDeltaMerge(unittest.TestCase):
    def setUp(self) -> None:
        self.allowed = {"maquis-1"}
        self.sids = ["maquis-1"]
        # Vente ancienne (hors fenêtre chaude, absente de state.ventes côté client)
        # + vente récente (dans la fenêtre, dont la date est décalée).
        self.current = [
            {"id": 1, "siteId": "maquis-1", "date": "2026-01-01", "prix": 1000},
            {"id": 2, "siteId": "maquis-1", "date": "2026-11-20", "prix": 2000},
        ]
        # Ce que le client possède et renvoie : uniquement la fenêtre chaude, date décalée.
        self.incoming_hot_window = [
            {"id": 2, "siteId": "maquis-1", "date": "2026-11-21", "prix": 2000},
        ]

    def test_non_delta_replacement_drops_out_of_window_sales(self):
        """Documente le bug : un envoi non-delta efface les ventes hors fenêtre chaude."""
        result = server.merge_ventes_scoped(
            self.current, self.incoming_hot_window, self.allowed, self.sids
        )
        self.assertEqual(sorted(r["id"] for r in result), [2])

    def test_delta_merge_preserves_out_of_window_sales(self):
        """Le correctif : en mode delta, la vente ancienne est conservée et la récente décalée."""
        result = server.merge_scoped_rows(
            self.current, self.incoming_hot_window, self.allowed, self.sids
        )
        self.assertEqual(sorted(r["id"] for r in result), [1, 2])
        shifted = next(r for r in result if r["id"] == 2)
        self.assertEqual(shifted["date"], "2026-11-21")
        old = next(r for r in result if r["id"] == 1)
        self.assertEqual(old["date"], "2026-01-01")


if __name__ == "__main__":
    unittest.main()
