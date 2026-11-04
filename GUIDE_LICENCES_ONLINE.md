# Portail licences en ligne + renouvellement automatique

## Objectif

Gérer et **renouveler les licences depuis Internet**. Les serveurs clients tirent automatiquement le nouveau `license.key` depuis votre portail.

```
Vous (navigateur) → Portail Licence (VPS)
                         ↑
Clients Maquis ──────────┘  POST /api/v1/license/pull (toutes les 6 h)
```

## 1) Portail déjà en ligne (Cave des Amis / Hostinger)

URL : **https://app.cave-des-amis.com/license-portal/**

- Mot de passe admin : défini dans `/etc/maquis-licenses/portal.env` (`LICENSE_STUDIO_ADMIN_PASSWORD`)
- Secret maître : même fichier (`MAQUIS_LICENSE_MASTER_SECRET`) — ne jamais le mettre chez un client
- Service : `systemctl status maquis-licenses`
- Données : `/var/lib/maquis-licenses`

Connexion → Déploiements → Émettre / Renouveler.

Quand le DNS `licenses.cave-des-amis.com` pointera vers le VPS, on pourra basculer sur ce sous-domaine (certbot).

### Redéployer le code portail

Depuis le PC :

```powershell
cd "C:\COURS INPHB IC 2026\gestion cave"
scp -r license.py license_sync.py license_studio root@72.62.21.25:/var/www/maquis-licenses/
ssh root@72.62.21.25 "systemctl restart maquis-licenses"
```

## 1bis) Déployer ailleurs (rappel)

Exemple sous `/var/www/maquis-licenses` :

```bash
# Copier license.py, license_studio/, depuis le dépôt
mkdir -p /var/www/maquis-licenses
# ... scp des fichiers ...

export MAQUIS_STUDIO_HOME=/var/lib/maquis-licenses
mkdir -p "$MAQUIS_STUDIO_HOME"
```

Fichier systemd `/etc/systemd/system/maquis-licenses.service` :

```ini
[Unit]
Description=Maquis License Portal
After=network.target

[Service]
WorkingDirectory=/var/www/maquis-licenses
Environment=LICENSE_STUDIO_ONLINE=1
Environment=LICENSE_STUDIO_HOST=127.0.0.1
Environment=LICENSE_STUDIO_PORT=8765
Environment=MAQUIS_STUDIO_HOME=/var/lib/maquis-licenses
Environment=MAQUIS_LICENSE_MASTER_SECRET=CHANGEZ_MOI_SECRET_MAITRE
Environment=LICENSE_STUDIO_ADMIN_PASSWORD=CHANGEZ_MOI_MOT_DE_PASSE
Environment=LICENSE_STUDIO_COOKIE_SECURE=1
Environment=LICENSE_STUDIO_NO_BROWSER=1
ExecStart=/usr/bin/python3 -m license_studio.app
Restart=always

[Install]
WantedBy=multi-user.target
```

Nginx (sous-domaine `licenses.votredomaine.com`) → proxy vers `127.0.0.1:8765` en HTTPS.

Puis :

```bash
systemctl enable --now maquis-licenses
```

Connectez-vous sur `https://licenses.votredomaine.com` avec le **mot de passe admin**.  
Émettre / renouveler comme sur le Studio local.

## 2) Configurer chaque serveur client

En plus de `license.key` initial + :

```bash
MAQUIS_LICENSE_REQUIRED=1
MAQUIS_DEPLOYMENT_ID=cave-acme-prod
MAQUIS_LICENSE_SECRET=...   # du bloc .env
MAQUIS_LICENSE_SERVER_URL=https://licenses.votredomaine.com
# optionnel : MAQUIS_LICENSE_SYNC_HOURS=6
```

Déposer aussi `license_sync.py` à côté de `server.py` (même dépôt).

Au démarrage et toutes les N heures, le client appelle le portail et met à jour `license.key` si vous avez renouvelé.

## 3) Création client 100 % automatique (recommandé)

Sur **https://app.cave-des-amis.com/license-portal/** → **Émettre** :

1. Choisir le déploiement / nom client / maquis / superadmin
2. Cliquer **Créer le client**
3. Le système crée **immédiatement** sur l’app en ligne : maquis + stock boissons + compte
4. Vous ne donnez au client que :
   - URL : `https://app.cave-des-amis.com`
   - Identifiant
   - Mot de passe

Plus besoin de `.env` / `license.key` côté client pour ce mode SaaS.

### Technique (serveur)

- `MAQUIS_PROVISION_URL` + `MAQUIS_PROVISION_SECRET` (portail)
- `MAQUIS_PROVISION_SECRET` (app `cave-des-amis`)
- Endpoint : `POST /api/internal/provision-client`

## 4) Sécurité

- Secret maître **uniquement** sur le serveur portail (variable d’environnement)
- Clients s’authentifient avec HMAC (`MAQUIS_LICENSE_SECRET`), pas avec le secret maître
- Admin UI protégée par mot de passe + cookie HttpOnly
- Exposez le portail **uniquement en HTTPS**
