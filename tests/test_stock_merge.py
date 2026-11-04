"""Fusion des quantités stock : une vente et un réappro concurrents ne s'écrasent pas."""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

os.environ.setdefault("MAQUIS_MANAGER_STORAGE", "memory")
os.environ.setdefault("MAQUIS_MANAGER_SKIP_AUTO_CLOTURE", "1")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from server import (  # noqa: E402
    merge_stock_rows,
    merge_ventes_scoped,
    sync_stock_with_movements,
    _movement_bottle_map,
)

SITE = "maquis-1"
ALLOWED = {SITE}
SITES = [SITE]


def row(**kwargs):
    base = {
        "id": 223,
        "siteId": SITE,
        "article": "IVOIRE BLACK",
        "init": 0,
        "entrees": 573,
        "sorties": 569,
        "frigo": 0,
        "reserve": 7,
    }
    base.update(kwargs)
    return base


class TestMergeStockRows(unittest.TestCase):
    def test_reappro_after_sale_keeps_both_deltas(self):
        """Le chiffre du téléphone est ignoré, même avec une base de quantités."""
        current = [row(entrees=573, sorties=574, reserve=2)]
        incoming = [
            row(
                entrees=585,
                sorties=569,
                reserve=19,
                _stockBase={"init": 0, "entrees": 573, "sorties": 569, "frigo": 0, "reserve": 7},
            )
        ]
        merged = merge_stock_rows(current, incoming, ALLOWED, SITES)
        self.assertEqual(len(merged), 1)
        item = merged[0]
        self.assertEqual(item["reserve"], 2)
        self.assertEqual(item["sorties"], 574)
        self.assertEqual(item["entrees"], 573)
        self.assertNotIn("_stockBase", item)

    def test_sale_after_reappro_keeps_both_deltas(self):
        current = [row(entrees=585, sorties=569, reserve=19)]
        incoming = [
            row(
                entrees=573,
                sorties=574,
                reserve=2,
                _stockBase={"init": 0, "entrees": 573, "sorties": 569, "frigo": 0, "reserve": 7},
            )
        ]
        item = merge_stock_rows(current, incoming, ALLOWED, SITES)[0]
        self.assertEqual(item["reserve"], 19)
        self.assertEqual(item["sorties"], 569)
        self.assertEqual(item["entrees"], 585)

    def test_absolute_qty_replaces(self):
        current = [row(reserve=15, sorties=573)]
        incoming = [row(reserve=0, entrees=0, sorties=0, frigo=0, init=0, _stockQtyAbsolute=True)]
        item = merge_stock_rows(current, incoming, ALLOWED, SITES, allow_absolute=True)[0]
        self.assertEqual(item["reserve"], 0)
        self.assertEqual(item["sorties"], 0)
        self.assertNotIn("_stockQtyAbsolute", item)


    def test_absolute_qty_ignored_without_allow_absolute(self):
        """Serveuse / client non privilégié : _stockQtyAbsolute est ignoré."""
        current = [row(reserve=15, sorties=573)]
        incoming = [row(reserve=0, entrees=0, sorties=0, frigo=0, init=0, _stockQtyAbsolute=True)]
        item = merge_stock_rows(current, incoming, ALLOWED, SITES, allow_absolute=False)[0]
        self.assertEqual(item["reserve"], 15)
        self.assertEqual(item["sorties"], 573)

    def test_without_base_keeps_server_qty(self):
        """Un écran ancien, sans base, ne peut plus remplacer le stock (ex. Castel à 0)."""
        current = [row(reserve=33, sorties=2859, entrees=2742, frigo=0)]
        incoming = [row(reserve=0, sorties=2842, entrees=2718, frigo=0, lastSortieBy="carene")]
        item = merge_stock_rows(current, incoming, ALLOWED, SITES)[0]
        self.assertEqual(item["reserve"], 33)
        self.assertEqual(item["sorties"], 2859)
        self.assertEqual(item["entrees"], 2742)
        self.assertEqual(item["frigo"], 0)
        self.assertEqual(item["lastSortieBy"], "carene")
        self.assertNotIn("_stockBase", item)

    def test_new_row_without_base_is_inserted(self):
        item = merge_stock_rows([], [row(reserve=4)], ALLOWED, SITES)[0]
        self.assertEqual(item["reserve"], 4)

    def test_mass_zero_is_rejected(self):
        """Trois articles avec du stock ne peuvent pas passer à zéro dans le même enregistrement."""
        current = [
            row(id=1, article="CASTEL 50", reserve=33),
            row(id=2, article="VIN 100", reserve=8),
            row(id=3, article="DESPERADOS 33", reserve=24),
        ]
        base = {"init": 0, "entrees": 573, "sorties": 569, "frigo": 0, "reserve": 33}
        incoming = []
        for item in current:
            incoming.append(row(
                id=item["id"],
                article=item["article"],
                reserve=0,
                _stockBase={**base, "reserve": item["reserve"]},
            ))
        merged = {r["id"]: r for r in merge_stock_rows(current, incoming, ALLOWED, SITES)}
        self.assertEqual(merged[1]["reserve"], 33)
        self.assertEqual(merged[2]["reserve"], 8)
        self.assertEqual(merged[3]["reserve"], 24)

    def test_physical_drop_without_movement_is_rejected(self):
        """Un écran qui baisse le stock sans vente ni achat ne change rien."""
        current = [row(reserve=36, sorties=98, entrees=700)]
        incoming = [row(
            reserve=33,
            sorties=98,
            entrees=700,
            _stockBase={"init": 0, "entrees": 700, "sorties": 98, "frigo": 0, "reserve": 36},
        )]
        item = merge_stock_rows(current, incoming, ALLOWED, SITES)[0]
        self.assertEqual(item["reserve"], 36)
        self.assertEqual(item["sorties"], 98)

    def test_single_sellout_still_applies(self):
        """Même une vente « équilibrée » dans le stock envoyé ne change pas les quantités."""
        current = [row(reserve=6, sorties=10)]
        incoming = [row(
            reserve=0,
            sorties=16,
            _stockBase={"init": 0, "entrees": 573, "sorties": 10, "frigo": 0, "reserve": 6},
        )]
        item = merge_stock_rows(current, incoming, ALLOWED, SITES)[0]
        self.assertEqual(item["reserve"], 6)
        self.assertEqual(item["sorties"], 10)

    def test_fridge_split_keeps_the_same_total(self):
        current = [row(frigo=2, reserve=8)]
        incoming = [row(frigo=6, reserve=4)]
        item = merge_stock_rows(current, incoming, ALLOWED, SITES)[0]
        self.assertEqual(item["frigo"], 6)
        self.assertEqual(item["reserve"], 4)

    def test_new_sale_reduces_stock_once_and_replay_does_not(self):
        state = {
            "stock": [row(frigo=2, reserve=10, sorties=0, entrees=12)],
            "ventes": [],
            "stockEntrees": [],
            "stockLosses": [],
        }
        empty = {"ventes": {}, "stockEntrees": {}, "stockLosses": {}}
        state["ventes"] = [{
            "id": 9001,
            "siteId": SITE,
            "article": "Ivoire Black",
            "qty": 3,
            "packSize": 1,
        }]
        sync_stock_with_movements(state, empty)
        item = state["stock"][0]
        self.assertEqual(item["frigo"], 0)
        self.assertEqual(item["reserve"], 9)
        self.assertEqual(item["sorties"], 3)
        again = {
            "ventes": _movement_bottle_map(state["ventes"], "vente"),
            "stockEntrees": {},
            "stockLosses": {},
        }
        sync_stock_with_movements(state, again)
        self.assertEqual(item["reserve"], 9)
        self.assertEqual(item["sorties"], 3)

    def test_purchase_and_sale_both_apply_from_their_rows(self):
        state = {
            "stock": [row(frigo=0, reserve=2, sorties=574, entrees=573)],
            "ventes": [],
            "stockEntrees": [],
            "stockLosses": [],
        }
        before = {"ventes": {}, "stockEntrees": {}, "stockLosses": {}}
        state["stockEntrees"] = [{
            "id": 700,
            "siteId": SITE,
            "article": "IVOIRE BLACK",
            "qty": 12,
        }]
        state["ventes"] = [{
            "id": 9002,
            "siteId": SITE,
            "article": "IVOIRE BLACK",
            "qty": 5,
            "formatQuantite": 1,
        }]
        sync_stock_with_movements(state, before)
        item = state["stock"][0]
        self.assertEqual(item["entrees"], 585)
        self.assertEqual(item["sorties"], 579)
        self.assertEqual(item["reserve"], 9)

    def test_old_phone_cannot_delete_another_invoice(self):
        current = [
            {"id": 1, "siteId": SITE, "article": "VIN 100", "qty": 3},
            {"id": 2, "siteId": SITE, "article": "VIN 100", "qty": 1},
        ]
        kept = merge_ventes_scoped(current, [current[0]], ALLOWED, SITES)
        self.assertEqual(sorted(r["id"] for r in kept), [1, 2])


if __name__ == "__main__":
    unittest.main()
