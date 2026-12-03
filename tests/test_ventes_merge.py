"""Tests — fusion des ventes lors d'un PUT /api/state.

Regression : depuis le bootstrap « fenetre chaude » (slim), le client ne detient
plus tout l'historique des ventes. Un PUT de ventes (meme non delta) ne doit JAMAIS
remplacer tout le perimetre, sinon toutes les ventes hors fenetre chaude sont
effacees de data.json / SQLite (perte de donnees). La suppression d'une facture
doit rester possible via un tombstone explicite {"id": X, "_deleted": true}.
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("MAQUIS_MANAGER_STORAGE", "memory")
os.environ.setdefault("MAQUIS_MANAGER_SKIP_AUTO_CLOTURE", "1")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import server  # noqa: E402


SUPERADMIN_SESSION = {
    "username": "admin",
    "role": "superadmin",
    "allowedSiteIds": ["maquis-1"],
    "globalSuperadmin": True,
}


def _make_store_with_ventes(ventes):
    """DataStore en RAM, ecritures disque neutralisees, pre-rempli avec des ventes."""
    with tempfile.NamedTemporaryFile(suffix=".json", delete=True) as tmp:
        store = server.DataStore(Path(tmp.name))
    store._write = lambda *args, **kwargs: None  # pas d'I/O disque dans le test
    store._state["sites"] = [{"id": "maquis-1", "nom": "CAVE DES AMIS"}]
    store._state["activeSiteId"] = "maquis-1"
    store._state["ventes"] = [dict(v) for v in ventes]
    return store


class TestVentesMergePreservesHistory(unittest.TestCase):
    def test_non_delta_put_keeps_ventes_outside_hot_window(self):
        """Un PUT ventes non delta (comportement decalage dates) ne supprime pas l'historique."""
        store = _make_store_with_ventes([
            {"id": 1, "siteId": "maquis-1", "date": "2026-01-15", "prix": 10000, "qty": 1},
            {"id": 2, "siteId": "maquis-1", "date": "2026-09-10", "prix": 5000, "qty": 1},
        ])
        # Le client n'a que la fenetre chaude (vente id=2) et renvoie uniquement celle-ci.
        store.update_state(
            {"activeSiteId": "maquis-1", "ventes": [
                {"id": 2, "siteId": "maquis-1", "date": "2026-09-11", "prix": 5000, "qty": 1},
            ]},
            SUPERADMIN_SESSION,
        )
        ids = {v["id"] for v in store._state["ventes"]}
        self.assertIn(1, ids, "La vente hors fenetre chaude ne doit pas etre supprimee.")
        self.assertIn(2, ids)
        v2 = next(v for v in store._state["ventes"] if v["id"] == 2)
        self.assertEqual(v2["date"], "2026-09-11", "La vente de la fenetre chaude doit etre mise a jour.")

    def test_tombstone_still_deletes_facture(self):
        """La suppression d'une facture reste possible via un tombstone explicite."""
        store = _make_store_with_ventes([
            {"id": 1, "siteId": "maquis-1", "date": "2026-09-01", "prix": 10000, "qty": 1},
            {"id": 2, "siteId": "maquis-1", "date": "2026-09-10", "prix": 5000, "qty": 1},
        ])
        store.update_state(
            {
                "activeSiteId": "maquis-1",
                "_putDelta": {"ventes": True},
                "ventes": [{"id": 1, "siteId": "maquis-1", "_deleted": True}],
            },
            SUPERADMIN_SESSION,
        )
        ids = {v["id"] for v in store._state["ventes"]}
        self.assertNotIn(1, ids, "Le tombstone doit supprimer la vente ciblee.")
        self.assertIn(2, ids, "Les autres ventes restent intactes.")


if __name__ == "__main__":
    unittest.main()
