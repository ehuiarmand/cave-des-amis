"""Licences Maquis Manager — signature HMAC par déploiement (Éditeur → Intégrateur → Client).

Format jeton : MMLIC1.<payload_b64url>.<signature_b64url>

Le secret maître (éditeur) ne doit jamais être déployé chez le client.
Chez le client : MAQUIS_LICENSE_SECRET = dérivé HMAC(master, deployment_id).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple

LICENSE_PREFIX = "MMLIC1"
_DERIVE_LABEL = b"mmlic-verify:v1:"


class LicenseStatus(NamedTuple):
    state: str  # ok | grace | expired | invalid | missing | deployment_mismatch | disabled
    payload: dict[str, Any] | None
    message: str
    days_left: int | None


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def derive_verify_secret(master_secret: str, deployment_id: str) -> str:
    """Dérive le secret de vérification pour un déploiement (hex SHA-256)."""
    master = str(master_secret or "").encode("utf-8")
    dep = str(deployment_id or "").strip().encode("utf-8")
    if not master or not dep:
        raise ValueError("Secret maître et identifiant de déploiement requis.")
    digest = hmac.new(master, _DERIVE_LABEL + dep, hashlib.sha256).hexdigest()
    return digest


def _canonical_payload_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _normalize_payload(payload: dict[str, Any]) -> dict[str, Any]:
    required = ("v", "lid", "dep", "cust", "iat", "sites")
    missing = [k for k in required if k not in payload]
    if missing:
        raise ValueError(f"Champs licence manquants : {', '.join(missing)}")
    out = {
        "v": int(payload["v"]),
        "lid": str(payload["lid"]).strip(),
        "dep": str(payload["dep"]).strip(),
        "cust": str(payload["cust"]).strip(),
        "intg": str(payload.get("intg") or "").strip(),
        "iat": str(payload["iat"]).strip()[:10],
        "exp": str(payload.get("exp") or "").strip()[:10],
        "sites": max(1, int(payload["sites"])),
        "feat": [str(x).strip() for x in (payload.get("feat") or []) if str(x).strip()],
    }
    if out["v"] != 1:
        raise ValueError("Version de licence non supportée.")
    if not out["lid"] or not out["dep"] or not out["cust"]:
        raise ValueError("lid, dep et cust sont obligatoires.")
    return out


def sign_license(payload: dict[str, Any], verify_secret: str) -> str:
    """Signe un payload et retourne le jeton MMLIC1."""
    secret = str(verify_secret or "").encode("utf-8")
    if not secret:
        raise ValueError("Secret de vérification requis pour signer.")
    norm = _normalize_payload(payload)
    payload_b64 = _b64url_encode(_canonical_payload_bytes(norm))
    signing_input = f"{LICENSE_PREFIX}.{payload_b64}".encode("ascii")
    sig = hmac.new(secret, signing_input, hashlib.sha256).digest()
    return f"{LICENSE_PREFIX}.{payload_b64}.{_b64url_encode(sig)}"


def parse_license(token: str) -> tuple[dict[str, Any], str, bytes] | None:
    """Parse un jeton sans vérifier la signature. None si malformé."""
    raw = str(token or "").strip()
    if not raw:
        return None
    parts = raw.split(".")
    if len(parts) != 3:
        return None
    prefix, payload_b64, sig_b64 = parts
    if prefix != LICENSE_PREFIX:
        return None
    try:
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        sig = _b64url_decode(sig_b64)
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    return payload, payload_b64, sig


def verify_license(
    token: str,
    secret: str,
    deployment_id: str,
    *,
    today: date | None = None,
    grace_days: int = 7,
) -> LicenseStatus:
    """Vérifie signature, déploiement et expiration."""
    if not str(token or "").strip():
        return LicenseStatus("missing", None, "Aucune licence fournie.", None)

    parsed = parse_license(token)
    if parsed is None:
        return LicenseStatus("invalid", None, "Licence illisible ou format incorrect.", None)
    payload, payload_b64, sig = parsed

    secret_b = str(secret or "").encode("utf-8")
    if not secret_b:
        return LicenseStatus("invalid", None, "Secret de licence manquant sur le serveur.", None)

    signing_input = f"{LICENSE_PREFIX}.{payload_b64}".encode("ascii")
    expected = hmac.new(secret_b, signing_input, hashlib.sha256).digest()
    if not hmac.compare_digest(expected, sig):
        return LicenseStatus("invalid", None, "Signature de licence invalide.", None)

    try:
        norm = _normalize_payload(payload)
    except ValueError:
        return LicenseStatus("invalid", None, "Contenu de licence invalide.", None)

    if str(deployment_id or "").strip() != norm["dep"]:
        return LicenseStatus(
            "deployment_mismatch",
            None,
            "Cette licence n'est pas destinée à ce déploiement.",
            None,
        )

    today_d = today or date.today()
    exp_raw = norm.get("exp") or ""
    if not exp_raw:
        return LicenseStatus("ok", norm, "Licence perpétuelle valide.", None)

    try:
        exp_d = date.fromisoformat(exp_raw)
    except ValueError:
        return LicenseStatus("invalid", None, "Date d'expiration invalide.", None)

    if today_d <= exp_d:
        days_left = (exp_d - today_d).days
        return LicenseStatus("ok", norm, "Licence valide.", days_left)

    grace = max(0, int(grace_days))
    days_over = (today_d - exp_d).days
    if days_over <= grace:
        return LicenseStatus(
            "grace",
            norm,
            f"Licence expirée — période de grâce ({grace - days_over} j. restants).",
            -(days_over),
        )
    return LicenseStatus("expired", norm, "Licence expirée.", -days_over)


def license_status(
    *,
    required: bool,
    token: str,
    secret: str,
    deployment_id: str,
    today: date | None = None,
    grace_days: int = 7,
) -> LicenseStatus:
    """Statut global : disabled si la licence n'est pas requise."""
    if not required:
        return LicenseStatus("disabled", None, "Licence non requise (mode ouvert).", None)
    return verify_license(
        token,
        secret,
        deployment_id,
        today=today,
        grace_days=grace_days,
    )


def read_license_token(path: Path | None = None, env_value: str | None = None) -> str:
    """Lit le jeton depuis l'env MAQUIS_LICENSE ou le fichier license.key."""
    env_tok = str(env_value if env_value is not None else os.environ.get("MAQUIS_LICENSE", "")).strip()
    if env_tok:
        return env_tok
    file_path = path or Path(os.environ.get("MAQUIS_LICENSE_FILE", "") or "license.key")
    try:
        if file_path.is_file():
            return file_path.read_text(encoding="utf-8").strip().splitlines()[0].strip()
    except Exception:
        return ""
    return ""


def new_license_id() -> str:
    import secrets

    stamp = datetime.now().strftime("%Y%m%d")
    return f"LIC-{stamp}-{secrets.token_hex(3).upper()}"
