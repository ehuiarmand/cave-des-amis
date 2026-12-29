"""Casiers physiques : règles appliquées par le serveur.

Un casier contient `quantiteActuelle` bouteilles pleines et `bouteillesVides`
bouteilles vides, sans jamais dépasser sa `capacite`. Une bouteille vendue
devient une vide DANS LE MÊME casier. Un casier ne disparaît que sur une action
humaine (retour fournisseur, échange à la réception, comptage, suppression).

Les téléphones n'envoient pas de quantités absolues : ils joignent
`_casierBase` (dernières quantités reçues du serveur) et seul l'écart est
appliqué. Un casier déjà supprimé ne peut donc plus être recréé par un
téléphone dont les données sont périmées.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Callable

_META = ("_casierBase", "_casierNew", "_deleted")
# Une dégustation laisse une bouteille vide ; une casse ou un vol, non.
_LOSS_KEEPS_EMPTY = {"degustation"}


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(round(float(value)))
    except (TypeError, ValueError, OverflowError):
        return default


def _cf(value: Any) -> str:
    return str(value or "").strip().casefold()


def full(row: dict[str, Any]) -> int:
    return max(0, _int(row.get("quantiteActuelle")))


def empties(row: dict[str, Any]) -> int:
    return max(0, _int(row.get("bouteillesVides")))


def capacity(row: dict[str, Any]) -> int:
    return max(1, _int(row.get("capacite"), 24) or 24)


def set_content(row: dict[str, Any], pleines: int, vides: int) -> None:
    """Écrit le contenu en respectant la capacité, puis recalcule le statut."""
    cap = capacity(row)
    q = max(0, min(int(pleines), cap))
    v = max(0, min(int(vides), cap - q))
    row["capacite"], row["quantiteActuelle"], row["bouteillesVides"] = cap, q, v
    if q >= cap:
        row["statut"] = "plein"
    elif q > 0:
        row["statut"] = "partiel"
    elif v > 0 or str(row.get("statut") or "").lower() != "retourne":
        row["statut"] = "vide"


def _free_code(used: set[str]) -> str:
    nums = [int(m.group(1)) for m in (re.fullmatch(r"CAS-(\d+)", c) for c in used) if m]
    return f"CAS-{(max(nums) if nums else 0) + 1:04d}"


def merge_casier_rows(
    current: list[Any] | None,
    incoming: list[Any] | None,
    site_of: Callable[[dict[str, Any]], str | None],
    allowed: set[str],
) -> list[dict[str, Any]]:
    """Fusionne les casiers envoyés par un client dans ceux du serveur."""
    rows = [r for r in (current or []) if isinstance(r, dict) and r.get("id") is not None]
    index = {str(r["id"]): i for i, r in enumerate(rows)}
    removed: set[str] = set()
    for inc in incoming or []:
        if not isinstance(inc, dict) or inc.get("id") is None:
            continue
        site = site_of(inc)
        if site is None or site not in allowed:
            continue
        rid = str(inc["id"])
        pos = index.get(rid)
        if pos is not None and site_of(rows[pos]) not in allowed:
            continue  # casier d'un autre maquis : intouchable
        if inc.get("_deleted"):
            removed.add(rid)
            continue
        base = inc.get("_casierBase")
        clean = {k: v for k, v in inc.items() if k not in _META}
        clean["siteId"] = site
        if pos is not None:
            prev = rows[pos]
            q, v = full(prev), empties(prev)
            if isinstance(base, dict):
                q += full(clean) - max(0, _int(base.get("q")))
                v += empties(clean) - max(0, _int(base.get("v")))
            set_content(clean, q, v)
            rows[pos] = clean
        elif inc.get("_casierNew"):
            used = {str(r.get("code") or "").upper() for r in rows if site_of(r) == site}
            if not clean.get("code") or str(clean["code"]).upper() in used:
                clean["code"] = _free_code(used)
            set_content(clean, full(clean), empties(clean))
            index[rid] = len(rows)
            rows.append(clean)
        # Sinon : casier déjà supprimé, ou ancien écran non rechargé → ignoré.
    return [r for r in rows if str(r["id"]) not in removed]


class _Crates:
    """Casiers d'un article dans un maquis."""

    def __init__(self, state: dict[str, Any], site: str, article_cf: str, user: str, role: str):
        self.state, self.site, self.user, self.role = state, site, user, role
        self.now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        item = next(
            (s for s in state.get("stock") or [] if isinstance(s, dict)
             and str(s.get("siteId") or "") == site and _cf(s.get("article")) == article_cf),
            {},
        )
        self.article = str(item.get("article") or article_cf)
        brasserie = _cf(item.get("brasserie"))
        case = _int(item.get("caseSize") or 24, 24)
        self.exact: list[dict[str, Any]] = []
        self.generic: list[dict[str, Any]] = []
        # Cartons et unités : pas de consigne, donc pas de casier.
        if _cf(item.get("lotType") or "casier") != "casier":
            return
        for c in state.get("casiers") or []:
            if not isinstance(c, dict) or str(c.get("siteId") or "") != site:
                continue
            name = _cf(c.get("article"))
            if name == article_cf:
                self.exact.append(c)
            elif brasserie and name == brasserie and capacity(c) == case:
                self.generic.append(c)

    def _log(self, crate: dict[str, Any], kind: str, qty: int, motif: str, ref: str) -> None:
        crate["lastMoveAt"], crate["lastMoveBy"] = self.now, self.user
        rows = self.state.setdefault("casierMouvements", [])
        next_id = self.state.setdefault("nextId", {})
        used = {r.get("id") for r in rows if isinstance(r, dict)}
        mid = max(1, _int(next_id.get("casierMouvement"), 1))
        while mid in used:
            mid += 1
        next_id["casierMouvement"] = mid + 1
        rows.insert(0, {
            "id": mid, "siteId": self.site, "casierId": crate.get("id"), "casierCode": crate.get("code"),
            "article": self.article, "type": kind, "quantite": qty, "source": "", "motif": motif,
            "commentaire": f"Facture {ref}" if ref else "", "factureNumber": ref,
            "user": self.user, "role": self.role, "date": self.now[:10], "createdAt": self.now,
        })

    def drain(self, bottles: int, *, keep_empty: bool, motif: str, ref: str = "", prefer: Any = None) -> int:
        """Retire des pleines, casier entamé d'abord. Renvoie ce qui n'a pas pu l'être."""
        for group in (self.exact, self.generic):
            for c in sorted(group, key=lambda x: (str(x.get("id")) != str(prefer), full(x))):
                take = min(full(c), bottles)
                if take <= 0:
                    continue
                set_content(c, full(c) - take, empties(c) + (take if keep_empty else 0))
                self._log(c, "sortie", take, motif, ref)
                bottles -= take
        return bottles

    def restore(self, bottles: int, *, from_empty: bool, motif: str, ref: str = "") -> int:
        """Remet des pleines : les vides redeviennent pleines, puis les places libres."""
        passes = ("vides", "libre") if from_empty else ("libre",)
        for what in passes:
            for group in (self.exact, self.generic):
                for c in sorted(group, key=lambda x: (bool(x.get("reservedByPoId")), -full(x))):
                    if str(c.get("statut") or "").lower() == "retourne":
                        continue
                    room = empties(c) if what == "vides" else capacity(c) - full(c) - empties(c)
                    put = min(room, bottles)
                    if put <= 0:
                        continue
                    set_content(c, full(c) + put, empties(c) - (put if what == "vides" else 0))
                    self._log(c, "entree", put, motif, ref)
                    bottles -= put
        return bottles


def apply_movements(
    state: dict[str, Any],
    *,
    sales: dict[tuple[str, str], int],
    losses: dict[tuple[str, str], int],
    purchases: dict[tuple[str, str], int],
    new_loss_rows: list[dict[str, Any]],
    sale_refs: dict[tuple[str, str], str],
    physical_before: dict[tuple[str, str], int],
    physical_after: dict[tuple[str, str], int],
    user: str = "system",
    role: str = "-",
) -> None:
    """Répercute sur les casiers ce qui vient de changer dans le stock.

    Les réceptions (`purchases`) sont exclues : elles créent ou échangent des
    casiers entiers, décrits explicitement par l'écran de réception.
    """
    def crates(key: tuple[str, str]) -> _Crates:
        return _Crates(state, key[0], key[1], user, role)

    for key, delta in sales.items():
        ref = sale_refs.get(key, "")
        if delta > 0:
            crates(key).drain(delta, keep_empty=True, motif="vente", ref=ref)
        elif delta < 0:
            crates(key).restore(-delta, from_empty=True, motif="annulation_vente", ref=ref)

    pending = dict(losses)
    for row in new_loss_rows:
        key = (str(row.get("siteId") or ""), _cf(row.get("article")))
        qty = max(0, _int(row.get("qty")))
        crates(key).drain(
            qty, keep_empty=_cf(row.get("motif")) in _LOSS_KEEPS_EMPTY, motif="perte", prefer=row.get("casierId"),
        )
        pending[key] = pending.get(key, 0) - qty
    for key, delta in pending.items():
        if delta > 0:
            crates(key).drain(delta, keep_empty=False, motif="perte")
        elif delta < 0:
            crates(key).restore(-delta, from_empty=False, motif="annulation_perte")

    # Inventaire ou correction de stock : le contenu des casiers suit.
    for key, after in physical_after.items():
        if key not in physical_before or key in sales or key in losses or key in purchases:
            continue
        gap = after - physical_before[key]
        if gap < 0:
            crates(key).drain(-gap, keep_empty=False, motif="inventaire")
        elif gap > 0:
            crates(key).restore(gap, from_empty=False, motif="inventaire")
