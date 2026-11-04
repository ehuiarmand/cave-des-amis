#!/bin/bash
set -euo pipefail

ENV=/etc/maquis-licenses/portal.env
mkdir -p /var/www/maquis-licenses /var/lib/maquis-licenses /etc/maquis-licenses

if [ ! -f "$ENV" ]; then
  MASTER=$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')
  ADMIN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))')
  umask 077
  cat > "$ENV" <<EOF
LICENSE_STUDIO_ONLINE=1
LICENSE_STUDIO_HOST=127.0.0.1
LICENSE_STUDIO_PORT=8765
MAQUIS_STUDIO_HOME=/var/lib/maquis-licenses
MAQUIS_LICENSE_MASTER_SECRET=${MASTER}
LICENSE_STUDIO_ADMIN_PASSWORD=${ADMIN}
LICENSE_STUDIO_COOKIE_SECURE=1
LICENSE_STUDIO_NO_BROWSER=1
EOF
  chmod 600 "$ENV"
  echo "SECRETS_CREATED=1"
  echo "ADMIN_PASSWORD=${ADMIN}"
else
  echo "SECRETS_CREATED=0"
  # shellcheck disable=SC2002
  echo "ADMIN_PASSWORD=$(grep '^LICENSE_STUDIO_ADMIN_PASSWORD=' "$ENV" | cut -d= -f2-)"
fi

cat > /etc/systemd/system/maquis-licenses.service <<'EOF'
[Unit]
Description=Maquis License Portal
After=network.target

[Service]
Type=simple
WorkingDirectory=/var/www/maquis-licenses
EnvironmentFile=/etc/maquis-licenses/portal.env
ExecStart=/usr/bin/python3 -m license_studio.app
Restart=always
RestartSec=3
User=root

[Install]
WantedBy=multi-user.target
EOF

# Nginx site (HTTP first for certbot)
cat > /etc/nginx/sites-available/maquis-licenses <<'EOF'
server {
    listen 80;
    listen [::]:80;
    server_name licenses.cave-des-amis.com;

    location / {
        proxy_pass http://127.0.0.1:8765;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
EOF

ln -sfn /etc/nginx/sites-available/maquis-licenses /etc/nginx/sites-enabled/maquis-licenses
nginx -t
systemctl reload nginx

systemctl daemon-reload
systemctl enable maquis-licenses
systemctl restart maquis-licenses
sleep 2
systemctl is-active maquis-licenses
journalctl -u maquis-licenses -n 20 --no-pager

# TLS
if command -v certbot >/dev/null 2>&1; then
  certbot --nginx -d licenses.cave-des-amis.com --non-interactive --agree-tos --register-unsafely-without-email --redirect || true
fi

curl -sS -o /dev/null -w "HTTP_LOCAL=%{http_code}\n" http://127.0.0.1:8765/ || true
curl -sS -o /dev/null -w "HTTP_PUBLIC=%{http_code}\n" http://licenses.cave-des-amis.com/ || true
