"""Casiers physiques : ventes, annulations, pertes, retours et téléphones périmés."""
from __future__ import annotations

import copy
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("MAQUIS_MANAGER_STORAGE", "memory")
os.environ.setdefault("MAQUIS_MANAGER_SKIP_AUTO_CLOTURE", "1")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server  # noqa: E402

SITE = "maquis-1"


def crate(cid, q, v=0, article="BOCK 65", cap=12, **extra):
    return {"id": cid, "siteId": SITE, "code": f"CAS-{cid:04d}", "article": article, "capacite": cap,
            "quantiteActuelle": q, "bouteillesVides": v, "statut": "plein", **extra}


class CasierSyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for name in ("BACKUP_DIR",):
            p = mock.patch.object(server, name, Path(self.tmp.name) / "b")
            p.start()
            self.addCleanup(p.stop)
        self.store = server.DataStore.__new__(server.DataStore)
        import threading
        self.store._lock = threading.RLock()
        state = server.build_default_state()
        state["sites"] = [{"id": SITE, "name": "A"}, {"id": "maquis-2", "name": "B"}]
        state["stock"] = [
            {"id": 1, "siteId": SITE, "article": "BOCK 65", "brasserie": "Solibra", "lotType": "casier", "caseSize": 12,
             "init": 24, "entrees": 0, "sorties": 0, "frigo": 4, "reserve": 20},
            {"id": 2, "siteId": SITE, "article": "CODY'S", "brasserie": "Solibra", "lotType": "carton", "caseSize": 12,
             "init": 12, "entrees": 0, "sorties": 0, "frigo": 0, "reserve": 12},
        ]
        state["casiers"] = [crate(1, 12), crate(2, 12), crate(9, 6, 0, siteId="maquis-2")]
        for k in ("ventes", "stockLosses", "stockEntrees", "casierMouvements"):
            state[k] = []
        self.store._state = state
        self.writes = []
        self.store._write = lambda cur, **kw: self.writes.append(copy.deepcopy(kw))
        self.store.public_state = lambda keys=None: {}
        self.store.public_state_for_session = lambda s, keys=None: {}
        self.session = {"username": "awa", "role": "serveuse", "allowedSiteIds": [SITE]}

    def put(self, session=None, **payload):
        payload.setdefault("activeSiteId", SITE)
        with mock.patch.object(server, "validate_serveuse_pdj_payload", lambda *a: None), \
             mock.patch.object(server, "_trigger_stock_alert_wa_notifications", lambda *a: None):
            self.store.update_state(payload, session or self.session)
        return payload

    def crates(self, site=SITE):
        return {c["id"]: (c["quantiteActuelle"], c["bouteillesVides"]) for c in self.store._state["casiers"] if c["siteId"] == site}

    def stock(self, i=0):
        s = self.store._state["stock"][i]
        return s["frigo"] + s["reserve"]

    def sale(self, vid=100, qty=5, article="BOCK 65"):
        return {"id": vid, "siteId": SITE, "article": article, "qty": qty, "packSize": 1, "date": "2026-12-29", "factureNumber": "F1"}

    def sell(self, **kw):
        return self.put(_putDelta={"ventes": True}, ventes=[self.sale(**kw)])

    def test_sale_leaves_empties_in_same_crate(self):
        p = self.sell()
        self.assertEqual(self.crates(), {1: (7, 5), 2: (12, 0)})
        self.assertEqual(self.stock(), 19)
        mv = self.store._state["casierMouvements"][0]
        self.assertEqual((mv["type"], mv["quantite"], mv["factureNumber"], mv["user"]), ("sortie", 5, "F1", "awa"))
        self.assertEqual([r["id"] for r in self.writes[-1]["delta_rows"]["casiers"]], [1])
        self.assertIn("casiers", self.writes[-1]["changed_keys"])
        self.assertEqual(p["_casiersDelta"][0]["bouteillesVides"], 5)

    def test_replay_does_not_drain_twice(self):
        self.sell(); self.sell()
        self.assertEqual(self.crates()[1], (7, 5))

    def test_crate_full_of_empties_stays(self):
        self.sell(qty=12)
        self.assertEqual(self.crates(), {1: (0, 12), 2: (12, 0)})

    def test_cancel_turns_empties_back_to_full(self):
        self.sell(qty=15)
        self.put(_putDelta={"ventes": True}, ventes=[{"id": 100, "siteId": SITE, "_deleted": True}])
        self.assertEqual(self.crates(), {1: (12, 0), 2: (12, 0)})
        self.assertEqual(self.stock(), 24)

    def test_correct_quantity(self):
        self.sell(qty=5); self.sell(qty=3)
        self.assertEqual(self.crates()[1], (9, 3))

    def test_breakage_from_chosen_crate_has_no_empty(self):
        boss = {"username": "g", "role": "manager", "allowedSiteIds": [SITE]}
        self.put(boss, _putDelta={"stockLosses": True}, stockLosses=[
            {"id": 5, "siteId": SITE, "article": "BOCK 65", "qty": 2, "motif": "Casse", "casierId": 2}])
        self.assertEqual(self.crates(), {1: (12, 0), 2: (10, 0)})
        self.assertEqual(self.stock(), 22)
        self.put(boss, _putDelta={"stockLosses": True}, stockLosses=[
            {"id": 6, "siteId": SITE, "article": "BOCK 65", "qty": 1, "motif": "Degustation"}])
        self.assertEqual(self.crates()[2], (9, 1))

    def test_carton_sale_ignores_crates(self):
        self.store._state["casiers"].append(crate(3, 12, article="Solibra"))
        self.sell(article="CODY'S")
        self.assertEqual(self.crates()[3], (12, 0))
        self.assertEqual(self.stock(1), 7)

    def test_stale_phone_only_applies_its_own_change(self):
        self.sell(qty=5)
        # Téléphone resté à 12/0 : il change juste l'emplacement.
        self.put(_putDelta={"casiers": True}, casiers=[{**crate(1, 12), "emplacement": "Bar", "_casierBase": {"q": 12, "v": 0}}])
        self.assertEqual(self.crates()[1], (7, 5))
        self.assertEqual(self.store._state["casiers"][0]["emplacement"], "Bar")
        self.assertNotIn("_casierBase", self.store._state["casiers"][0])

    def test_deleted_crate_is_not_resurrected(self):
        self.put(_putDelta={"casiers": True}, casiers=[{"id": 2, "siteId": SITE, "_deleted": True}])
        self.assertIn({"id": 2, "siteId": SITE, "_deleted": True}, self.writes[-1]["delta_rows"]["casiers"])
        self.put(casiers=[{**crate(2, 12), "_casierBase": {"q": 12, "v": 0}}, crate(77, 12)])
        self.assertEqual(set(self.crates()), {1})

    def test_new_crate_with_used_code_gets_a_free_one(self):
        self.put(_putDelta={"casiers": True}, casiers=[{**crate(50, 0), "code": "CAS-0001", "_casierNew": True}])
        self.assertEqual(self.store._state["casiers"][-1]["code"], "CAS-0003")

    def test_other_site_is_untouchable(self):
        self.put(_putDelta={"casiers": True}, casiers=[
            {"id": 9, "siteId": SITE, "_deleted": True},
            {**crate(9, 0), "_casierBase": {"q": 6, "v": 0}},
            {"id": 9, "siteId": "maquis-2", "_deleted": True}])
        self.assertEqual(self.crates("maquis-2"), {9: (6, 0)})

    def test_stock_written_to_database_is_the_merged_row(self):
        self.put(_putDelta={"ventes": True, "stock": True}, ventes=[self.sale()],
                 stock=[{**self.store._state["stock"][0], "frigo": 99, "_stockBase": {}}])
        row = self.writes[-1]["delta_rows"]["stock"][0]
        self.assertEqual(row["frigo"] + row["reserve"], 19)
        self.assertNotIn("_stockBase", row)

    def test_superadmin_path(self):
        boss = {"username": "admin", "role": "superadmin", "globalSuperadmin": True, "allowedSiteIds": [SITE, "maquis-2"]}
        self.put(boss, _putDelta={"ventes": True}, ventes=[self.sale(qty=2)])
        self.assertEqual(self.crates()[1], (10, 2))

    def test_random_sales_and_cancels_keep_crates_equal_to_stock(self):
        import random
        rnd = random.Random(3)
        live = []
        for i in range(300):
            if live and rnd.random() < 0.45:
                self.put(_putDelta={"ventes": True}, ventes=[{"id": live.pop(rnd.randrange(len(live))), "siteId": SITE, "_deleted": True}])
            elif self.stock() > 0:
                self.sell(vid=1000 + i, qty=rnd.randint(1, min(6, self.stock())))
                live.append(1000 + i)
            c = self.crates()
            self.assertEqual(sum(q for q, _ in c.values()), self.stock())
            self.assertEqual(sum(q + v for q, v in c.values()), 24)


if __name__ == "__main__":
    unittest.main()
