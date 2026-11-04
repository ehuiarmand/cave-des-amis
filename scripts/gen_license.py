#!/usr/bin/env python3
"""Générateur de licences Maquis Manager (côté Éditeur uniquement).

Usage :
  # 1) Créer un déploiement → secret à donner à l'intégrateur / serveur client
  set MAQUIS_LICENSE_MASTER_SECRET=...   # Windows
  export MAQUIS_LICENSE_MASTER_SECRET=...  # Linux
  python scripts/gen_license.py --new-deployment cave-client-x

  # 2) Émettre une licence pour ce déploiement
  python scripts/gen_license.py \\
    --deployment-id cave-client-x \\
    --customer "Nom du Client" \\
    --integrator "Votre société" \\
    --sites 5 \\
    --expires 2027-12-31 \\
    --out license.key
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import license as lic  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Générateur de licences Maquis Manager (éditeur).")
    parser.add_argument("--new-deployment", metavar="ID", help="Affiche le secret de vérification dérivé.")
    parser.add_argument("--deployment-id", help="Identifiant déploiement (doit matcher MAQUIS_DEPLOYMENT_ID).")
    parser.add_argument("--customer", help="Nom du client final.")
    parser.add_argument("--integrator", default="", help="Nom de l'intégrateur.")
    parser.add_argument("--sites", type=int, default=3, help="Nombre max de maquis (défaut 3).")
    parser.add_argument("--expires", default="", help="Date YYYY-MM-DD ou vide = perpétuelle.")
    parser.add_argument("--features", default="qr,whatsapp", help="Liste de features séparées par virgules.")
    parser.add_argument("--out", default="", help="Fichier de sortie (sinon stdout).")
    args = parser.parse_args()

    master = os.environ.get("MAQUIS_LICENSE_MASTER_SECRET", "").strip()
    if not master:
        print(
            "Erreur : définissez MAQUIS_LICENSE_MASTER_SECRET dans l'environnement "
            "(ne le passez jamais en argument CLI).",
            file=sys.stderr,
        )
        return 2

    if args.new_deployment:
        dep = str(args.new_deployment).strip()
        secret = lic.derive_verify_secret(master, dep)
        print(f"deployment_id={dep}")
        print(f"MAQUIS_DEPLOYMENT_ID={dep}")
        print(f"MAQUIS_LICENSE_SECRET={secret}")
        print("MAQUIS_LICENSE_REQUIRED=1")
        print("# Transmettre ces variables à l'intégrateur pour le serveur client.")
        return 0

    if not args.deployment_id or not args.customer:
        print("Erreur : --deployment-id et --customer sont requis pour émettre une licence.", file=sys.stderr)
        return 2

    secret = lic.derive_verify_secret(master, args.deployment_id)
    feats = [f.strip() for f in str(args.features or "").split(",") if f.strip()]
    from datetime import date

    payload = {
        "v": 1,
        "lid": lic.new_license_id(),
        "dep": args.deployment_id.strip(),
        "cust": args.customer.strip(),
        "intg": (args.integrator or "").strip(),
        "iat": date.today().isoformat(),
        "exp": (args.expires or "").strip(),
        "sites": int(args.sites),
        "feat": feats,
    }
    token = lic.sign_license(payload, secret)
    if args.out:
        Path(args.out).write_text(token + "\n", encoding="utf-8")
        print(f"Licence écrite dans {args.out}")
        print(f"lid={payload['lid']} cust={payload['cust']} sites={payload['sites']} exp={payload['exp'] or 'perpetuelle'}")
    else:
        print(token)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
