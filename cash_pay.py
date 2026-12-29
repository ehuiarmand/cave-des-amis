"""Choix de paiement du client (Wave, espèces ou les deux) et espèces confirmées par le personnel.

Le client ne fait qu'ANNONCER des espèces : seul un membre du personnel connecté peut les confirmer.
Registre séparé de data.json, pour la même raison que wave_pay.py : les commandes sont remplacées
à chaque synchro staff. Une confirmation ne crée pas la vente : l'encaissement reste à faire.
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

METHODS = ("wave", "cash", "both")
MAX_RECORDS = 5000


class CashPaymentStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        self._data: dict[str, dict[str, Any]] = data if isinstance(data, dict) else {}

    def _save(self) -> None:
        if len(self._data) > MAX_RECORDS:
            oldest = sorted(self._data, key=lambda k: float(self._data[k].get("updatedAt") or 0))
            for key in oldest[: len(self._data) - MAX_RECORDS]:
                self._data.pop(key, None)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    def _record(self, site_id: str, order_id: int, order_key: str) -> dict[str, Any]:
        rec = self._data.get(f"{site_id}:{order_id}")
        # Même numéro mais autre date de création : numéro réutilisé, on repart de zéro.
        if rec and order_key and rec.get("orderKey") and rec["orderKey"] != order_key:
            rec = None
        return dict(rec) if rec else {"siteId": site_id, "orderId": order_id, "method": None, "wanted": 0, "confirmed": []}

    def _put(self, rec: dict[str, Any], order_key: str) -> None:
        rec["orderKey"] = order_key or rec.get("orderKey") or ""
        rec["updatedAt"] = time.time()
        self._data[f"{rec['siteId']}:{rec['orderId']}"] = rec
        self._save()

    @staticmethod
    def _view(rec: dict[str, Any], total: float, wave_paid: int) -> dict[str, Any]:
        confirmed = sum(int(c.get("amount") or 0) for c in rec["confirmed"])
        rest = max(0, int(round(float(total or 0))) - int(wave_paid) - confirmed)
        method = rec["method"]
        pending = rest if method == "cash" else min(int(rec["wanted"] or 0), rest) if method == "both" else 0
        return {"method": method, "cashPending": pending, "cashConfirmed": confirmed, "remaining": rest, "waveDue": rest - pending}

    def view(self, site_id: str, order_id: int, order_key: str, total: float, wave_paid: int) -> dict[str, Any]:
        with self._lock:
            return self._view(self._record(site_id, order_id, order_key), total, wave_paid)

    def choose(self, site_id: str, order_id: int, order_key: str, total: float, wave_paid: int, method: str, cash: int = 0) -> dict[str, Any]:
        """Choix du client. N'altère jamais les espèces déjà confirmées."""
        if method not in METHODS:
            raise ValueError("Mode de paiement invalide.")
        with self._lock:
            rec = self._record(site_id, order_id, order_key)
            rest = self._view(rec, total, wave_paid)["remaining"]
            if rest <= 0:
                raise ValueError("Cette commande est déjà payée.")
            if method == "both" and not 0 < cash < rest:
                raise ValueError(f"Le montant en espèces doit être compris entre 1 et {rest - 1} FCFA.")
            rec["method"] = method
            rec["wanted"] = cash if method == "both" else 0
            self._put(rec, order_key)
            return self._view(rec, total, wave_paid)

    def confirm(self, site_id: str, order_id: int, order_key: str, total: float, wave_paid: int, expected: int, by: str) -> dict[str, Any]:
        """Le personnel confirme exactement le montant affiché ; refuse s'il a changé entre-temps."""
        with self._lock:
            rec = self._record(site_id, order_id, order_key)
            pending = self._view(rec, total, wave_paid)["cashPending"]
            if pending <= 0 or pending != expected:
                raise ValueError("Le montant à encaisser a changé. Vérifiez puis recommencez.")
            rec["confirmed"] = [*rec["confirmed"], {"amount": pending, "by": by, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}]
            rec["wanted"] = 0
            rec["method"] = "wave" if rec["method"] == "both" else None
            self._put(rec, order_key)
            return self._view(rec, total, wave_paid)

    def cancel(self, site_id: str, order_id: int, order_key: str) -> int:
        """Annule les espèces confirmées par erreur ; renvoie le montant annulé."""
        with self._lock:
            rec = self._record(site_id, order_id, order_key)
            amount = sum(int(c.get("amount") or 0) for c in rec["confirmed"])
            rec.update(confirmed=[], method=None, wanted=0)
            self._put(rec, order_key)
            return amount

    def order_ids(self, site_id: str) -> list[int]:
        with self._lock:
            return [int(r["orderId"]) for r in self._data.values() if r.get("siteId") == site_id]
