#!/bin/bash
set -euo pipefail

SECRET_FILE=/etc/maquis-licenses/provision.secret
if [ ! -f "$SECRET_FILE" ]; then
  python3 -c 'import secrets; print(secrets.token_urlsafe(32))' > "$SECRET_FILE"
  chmod 600 "$SECRET_FILE"
fi
SECRET=$(cat "$SECRET_FILE")

# Portal env
ENV=/etc/maquis-licenses/portal.env
grep -q '^MAQUIS_PROVISION_URL=' "$ENV" 2>/dev/null || echo 'MAQUIS_PROVISION_URL=http://127.0.0.1:8001' >> "$ENV"
grep -q '^MAQUIS_APP_PUBLIC_URL=' "$ENV" 2>/dev/null || echo 'MAQUIS_APP_PUBLIC_URL=https://app.cave-des-amis.com' >> "$ENV"
if grep -q '^MAQUIS_PROVISION_SECRET=' "$ENV"; then
  sed -i "s|^MAQUIS_PROVISION_SECRET=.*|MAQUIS_PROVISION_SECRET=${SECRET}|" "$ENV"
else
  echo "MAQUIS_PROVISION_SECRET=${SECRET}" >> "$ENV"
fi

# Cave-des-amis drop-in
mkdir -p /etc/systemd/system/cave-des-amis.service.d
cat > /etc/systemd/system/cave-des-amis.service.d/provision.conf <<EOF
[Service]
Environment=MAQUIS_PROVISION_SECRET=${SECRET}
EOF

systemctl daemon-reload
systemctl restart cave-des-amis maquis-licenses
sleep 3
systemctl is-active cave-des-amis maquis-licenses

# Smoke test provision (tmp user)
python3 - <<'PY'
import json, os, urllib.request
secret = open("/etc/maquis-licenses/provision.secret").read().strip()
payload = {
  "bootstrapAdmin": {
    "username": "demo_provision_tmp",
    "password": "TmpDemo123!",
    "role": "superadmin",
    "deploymentId": "demo-tmp",
    "licenseId": "LIC-DEMO-TMP",
    "site": {
      "id": "maquis-demo-tmp",
      "nom": "Demo Tmp",
      "ville": "Abidjan",
      "pays": "Côte d'Ivoire",
      "gerant": "demo_provision_tmp",
      "objectifCA": 100000,
      "seuilStock": 5,
      "prefixeFacture": "FAC",
      "dualZonePricing": True,
      "stockAlertInclusiveSeuil": False,
      "reapproTargetMultiplier": 2,
      "licenseDeploymentId": "demo-tmp",
    },
    "stock": [{
      "id": 1, "siteId": "maquis-demo-tmp", "article": "Castel Beer 65cl", "cat": "Bières",
      "caseSize": 24, "lotType": "casier", "packSize": 1, "init": 0, "entrees": 0, "sorties": 0,
      "frigo": 12, "reserve": 12, "seuilMin": 5, "prixAchat": 4650, "prixVenteInt": 500, "prixVenteExt": 600,
      "prixBouteille": 500, "prixKitInt": 0, "prixKitExt": 0,
      "formatsVente": [{"quantite": 1, "prixInterieur": 500, "prixExterieur": 600}],
    }],
  }
}
req = urllib.request.Request(
  "http://127.0.0.1:8001/api/internal/provision-client",
  data=json.dumps(payload).encode(),
  headers={"Content-Type": "application/json", "X-Provision-Secret": secret},
  method="POST",
)
with urllib.request.urlopen(req, timeout=20) as r:
  print(r.read().decode())
PY
