# Guide — Licences & e-mail synthèse (nouveaux clients)

## 1) License Studio — application complète (éditeur)

### Installer (recommandé)

Dans PowerShell, depuis le dépôt :

```powershell
cd "C:\COURS INPHB IC 2026\gestion cave"
powershell -ExecutionPolicy Bypass -File .\scripts\install_license_studio.ps1
```

Puis ouvrir **Maquis License Studio** depuis le Menu Démarrer.

Sans installation : double-clic sur `lancer_license_studio.bat`.

### Première utilisation

1. Choisir / coller votre **secret maître** (noté hors ligne — non récupérable)
2. **Déploiements** → créer un client (id + nom) → copier le `.env` serveur
3. **Émettre** → licence + téléchargement `license.key`
4. **Portefeuille** → renouveler / réexporter / révoquer
5. **Journal** → historique des actions

Données stockées dans `%LOCALAPPDATA%\MaquisLicenseStudio\` (empreinte du secret, déploiements, licences, exports).  
Le secret maître **n’est jamais écrit sur disque**.

### Portail en ligne + renouvellement auto

Pour gérer / renouveler **depuis Internet** (les clients tirent le nouveau `license.key`) : voir **`GUIDE_LICENCES_ONLINE.md`**.

Désinstallation : `scripts\uninstall_license_studio.ps1` (ajoutez `-PurgeData` pour effacer les données).

### Ligne de commande (alternative)

```powershell
cd "C:\COURS INPHB IC 2026\gestion cave"
$env:MAQUIS_LICENSE_MASTER_SECRET="choisissez-un-secret-tres-long"

python scripts/gen_license.py --new-deployment mon-client-prod
python scripts/gen_license.py `
  --deployment-id mon-client-prod `
  --customer "Nom du Client" `
  --integrator "Votre société" `
  --sites 5 `
  --expires 2027-12-31 `
  --out license.key
```

Puis chez le client : déposer `license.key` + variables  
`MAQUIS_LICENSE_REQUIRED=1`, `MAQUIS_DEPLOYMENT_ID`, `MAQUIS_LICENSE_SECRET`.

Cave des Amis reste sans licence obligatoire tant que `MAQUIS_LICENSE_REQUIRED` n’est pas activé.

---

## 2) Le client configure lui-même son e-mail

Dans l’app : **Paramètres → Profil → « E-mail — point des ventes »**

1. Cocher **Activer l’envoi**
2. Saisir les **adresses** (plusieurs, séparées par des virgules)
3. Choisir **quand envoyer** :
   - **À la clôture** — dès la clôture de la journée comptable
   - **À une heure précise** — ex. tous les jours à 10:00 (rapport de la veille)
   - **Dans une plage horaire** — ex. entre 09:00 et 11:00 (une fois par jour)
4. **Enregistrer**
5. Optionnel : **Envoyer un e-mail test**

Le serveur doit avoir SMTP configuré (`SMTP_HOST`, `SMTP_FROM`, …).
