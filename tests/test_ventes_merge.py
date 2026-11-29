"""Tests — fusion des ventes au PUT /api/state (delta vs remplacement total).

Depuis l'archivage hot/cold, l'etat renvoye au login ne contient que la fenetre
chaude (HISTORY_HOT_DAYS). Un PUT `ventes` SANS `_putDelta` passe par
merge_ventes_scoped, qui remplace TOUT le perimetre : les ventes plus anciennes
que la fenetre chaude (absentes du payload du client) seraient alors supprimees.
Le mode delta (merge_scoped_rows) doit, lui, preserver ces ventes anciennes.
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


class TestVentesMerge(unittest.TestCase):
    def setUp(self) -> None:
        # Etat serveur : 1 vente ancienne (hors fenetre chaude) + 1 vente recente.
        self.current = [
            {"id": 1, "siteId": "m1", "date": "2026-01-01", "article": "ancienne"},
            {"id": 2, "siteId": "m1", "date": "2026-11-20", "article": "recente"},
        ]
        # Ce que le client possede apres login : uniquement la fenetre chaude,
        # ici avec la date decalee de +1 jour (decalage des dates comptables).
        self.incoming_hot = [
            {"id": 2, "siteId": "m1", "date": "2026-11-21", "article": "recente"},
        ]

    def test_full_replace_loses_old_ventes(self):
        """merge_ventes_scoped (non-delta) supprime la vente ancienne absente du payload."""
        out = server.merge_ventes_scoped(self.current, self.incoming_hot, {"m1"}, ["m1"])
        self.assertEqual({r["id"] for r in out}, {2})

    def test_delta_preserves_old_and_updates_recent(self):
        """merge_scoped_rows (delta) conserve la vente ancienne et met a jour la recente."""
        out = server.merge_scoped_rows(self.current, self.incoming_hot, {"m1"}, ["m1"])
        by_id = {r["id"]: r for r in out}
        self.assertEqual(set(by_id), {1, 2})
        self.assertEqual(by_id[1]["date"], "2026-01-01")
        self.assertEqual(by_id[2]["date"], "2026-11-21")

    def test_delta_still_deletes_via_tombstone(self):
        """Le mode delta supprime une vente via un tombstone explicite (pas par omission)."""
        incoming = [{"id": 2, "siteId": "m1", "_deleted": True}]
        out = server.merge_scoped_rows(self.current, incoming, {"m1"}, ["m1"])
        self.assertEqual({r["id"] for r in out}, {1})


if __name__ == "__main__":
    unittest.main()
