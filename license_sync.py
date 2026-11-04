"""Sync licence depuis le portail en ligne (côté installation client)."""
from __future__ import annotations

import json
import os
import secrets
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from license_studio.online_api import build_pull_signature


class LicenseSyncError(RuntimeError):
    pass


def _post_json(
    url: str,
    payload: dict[str, Any],
    *,
    timeout_sec: float = 15.0,
    opener: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    open_fn = opener or urllib.request.urlopen
    try:
        with open_fn(req, timeout=timeout_sec) as resp:
            raw = resp.read().decode("utf-8")
            status = getattr(resp, "status", 200)
    except urllib.error.HTTPError as exc:
        try:
            err_body = exc.read().decode("utf-8")
            data = json.loads(err_body)
            raise LicenseSyncError(str(data.get("error") or f"HTTP {exc.code}")) from exc
        except LicenseSyncError:
            raise
        except Exception as inner:
            raise LicenseSyncError(f"HTTP {exc.code}") from inner
    except Exception as exc:
        raise LicenseSyncError(f"Connexion portail impossible : {exc}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise LicenseSyncError("Réponse portail invalide.") from exc
    if status >= 400 or not data.get("ok"):
        raise LicenseSyncError(str(data.get("error") or "Requête refusée."))
    return data if isinstance(data, dict) else {}


def pull_license_from_server(
    *,
    server_url: str,
    deployment_id: str,
    license_secret: str,
    timeout_sec: float = 15.0,
    opener: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Appelle POST /api/v1/license/pull et retourne le payload data."""
    base = str(server_url or "").rstrip("/")
    if not base:
        raise LicenseSyncError("MAQUIS_LICENSE_SERVER_URL manquant.")
    dep = str(deployment_id or "").strip()
    secret = str(license_secret or "").strip()
    if not dep or not secret:
        raise LicenseSyncError("deployment_id / license_secret manquants.")

    ts = int(time.time())
    nonce = secrets.token_hex(16)
    sig = build_pull_signature(secret, dep, ts, nonce)
    payload = _post_json(
        f"{base}/api/v1/license/pull",
        {"deploymentId": dep, "ts": ts, "nonce": nonce, "sig": sig},
        timeout_sec=timeout_sec,
        opener=opener,
    )
    data = payload.get("data")
    if not isinstance(data, dict) or not str(data.get("token") or "").strip():
        raise LicenseSyncError("Jeton manquant dans la réponse.")
    return data


def claim_bootstrap_on_server(
    *,
    server_url: str,
    deployment_id: str,
    license_secret: str,
    username: str,
    timeout_sec: float = 15.0,
    opener: Callable[..., Any] | None = None,
) -> None:
    """Confirme au portail que le superadmin bootstrap a été créé localement."""
    base = str(server_url or "").rstrip("/")
    dep = str(deployment_id or "").strip()
    secret = str(license_secret or "").strip()
    ts = int(time.time())
    nonce = secrets.token_hex(16)
    sig = build_pull_signature(secret, dep, ts, nonce)
    _post_json(
        f"{base}/api/v1/license/bootstrap-claimed",
        {
            "deploymentId": dep,
            "ts": ts,
            "nonce": nonce,
            "sig": sig,
            "username": str(username or "").strip(),
        },
        timeout_sec=timeout_sec,
        opener=opener,
    )


def write_license_key(path: Path, token: str) -> bool:
    """Écrit license.key si le jeton a changé. Retourne True si écriture effectuée."""
    new_tok = str(token or "").strip()
    if not new_tok:
        return False
    old = ""
    try:
        if path.is_file():
            old = path.read_text(encoding="utf-8").strip().splitlines()[0].strip()
    except OSError:
        old = ""
    if old == new_tok:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".key.tmp")
    tmp.write_text(new_tok + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return True


def sync_license_once(
    *,
    server_url: str,
    deployment_id: str,
    license_secret: str,
    license_path: Path,
    opener: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Tire la licence active et met à jour license.key si besoin."""
    data = pull_license_from_server(
        server_url=server_url,
        deployment_id=deployment_id,
        license_secret=license_secret,
        opener=opener,
    )
    changed = write_license_key(license_path, str(data.get("token") or ""))
    boot = data.get("bootstrapAdmin") if isinstance(data.get("bootstrapAdmin"), dict) else None
    return {
        "changed": changed,
        "licenseId": data.get("licenseId"),
        "expires": data.get("expires") or "",
        "status": data.get("status"),
        "bootstrapAdmin": boot,
    }
