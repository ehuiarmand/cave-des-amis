#!/bin/bash
set -euo pipefail

# Update env for subpath (keep existing secrets)
ENV=/etc/maquis-licenses/portal.env
if ! grep -q '^LICENSE_STUDIO_BASE_PATH=' "$ENV" 2>/dev/null; then
  echo 'LICENSE_STUDIO_BASE_PATH=/license-portal' >> "$ENV"
fi
# Ensure cookie secure stays on
grep -q '^LICENSE_STUDIO_COOKIE_SECURE=' "$ENV" || echo 'LICENSE_STUDIO_COOKIE_SECURE=1' >> "$ENV"

# Nginx location on existing HTTPS site
CONF=/etc/nginx/sites-enabled/cave-des-amis
if ! grep -q 'location /license-portal/' "$CONF"; then
  python3 - <<'PY'
from pathlib import Path
p = Path("/etc/nginx/sites-enabled/cave-des-amis")
t = p.read_text()
snippet = """
    location = /license-portal {
        return 302 /license-portal/;
    }
    location /license-portal/ {
        proxy_pass http://127.0.0.1:8765/;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
"""
needle = "    location / {"
# Insert before the main location / in the SSL server block only (second occurrence ideally)
# Safer: insert before the last "location / {"
idx = t.rfind(needle)
if idx < 0:
    raise SystemExit("location / not found")
t = t[:idx] + snippet + "\n" + t[idx:]
p.write_text(t)
print("nginx location inserted")
PY
fi

# Disable broken licenses subdomain site if present (no DNS)
rm -f /etc/nginx/sites-enabled/maquis-licenses

nginx -t
systemctl reload nginx
systemctl restart maquis-licenses
sleep 2
systemctl is-active maquis-licenses
curl -sS -o /dev/null -w "portal_root=%{http_code}\n" http://127.0.0.1:8765/
curl -sS -o /dev/null -w "via_nginx=%{http_code}\n" -k https://127.0.0.1/license-portal/ -H 'Host: app.cave-des-amis.com' || true
curl -sS -o /dev/null -w "public=%{http_code}\n" https://app.cave-des-amis.com/license-portal/ || true
echo "ADMIN_PASSWORD=$(grep '^LICENSE_STUDIO_ADMIN_PASSWORD=' $ENV | cut -d= -f2-)"
