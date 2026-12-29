from __future__ import annotations

import base64
import copy
import gzip
import hashlib
import hmac
from html import escape as escape_html
import json
import os
import re
import smtplib
import sqlite3
import secrets
import socket
import struct
import threading
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlparse, urlencode
from urllib.request import Request, urlopen

import license as mm_license
import casier_sync
import cash_pay
import wave_pay

try:
    from fpdf import FPDF as _FPDF  # type: ignore[import-untyped]
    _FPDF_AVAILABLE = True
except ImportError:
    _FPDF_AVAILABLE = False

try:
    import psycopg2              # type: ignore[import-untyped]
    import psycopg2.extras       # type: ignore[import-untyped]
    _PSYCOPG2_OK = True
except ImportError:
    _PSYCOPG2_OK = False


BASE_DIR = Path(__file__).resolve().parent
DEBUG_LOG_FILE = BASE_DIR / "debug-dee456.log"
# Journal de debug désactivé par défaut (évite la croissance illimitée du fichier
# et la fuite de données de session en production). Activable via variable d'env.
DEBUG_SESSION_LOG_ENABLED = os.environ.get("MAQUIS_MANAGER_DEBUG_LOG", "") == "1"


def _dbg_session(msg: str, hypothesis_id: str, data: dict[str, Any]) -> None:
    """Log de debug désactivé par défaut (actif seulement si MAQUIS_MANAGER_DEBUG_LOG=1)."""
    # #region agent log
    if not DEBUG_SESSION_LOG_ENABLED:
        return
    try:
        line = json.dumps(
            {
                "sessionId": "dee456",
                "hypothesisId": hypothesis_id,
                "location": "server.py",
                "message": msg,
                "data": data,
                "timestamp": int(time.time() * 1000),
            },
            ensure_ascii=False,
        )
        with DEBUG_LOG_FILE.open("a", encoding="utf-8") as _df:
            _df.write(line + "\n")
    except OSError:
        pass
    # #endregion


DATA_FILE = BASE_DIR / "data.json"

# Sécurité — fichiers statiques servables publiquement.
# Liste blanche stricte d'extensions ; tout le reste (data.json, *.sqlite3, *.env,
# *.log, *.jsonl, *.py, *.sql, sauvegardes, exports) renvoie 404. Quelques fichiers
# .json publics légitimes (manifest) sont autorisés nommément.
ALLOWED_STATIC_SUFFIXES = {
    ".html", ".js", ".mjs", ".css", ".map",
    ".svg", ".png", ".ico", ".webp", ".jpg", ".jpeg", ".gif",
    ".woff", ".woff2", ".ttf", ".eot",
    ".webmanifest", ".txt",
}
ALLOWED_STATIC_NAMES = {"manifest.json", "site.webmanifest"}
PROTECTED_STATIC_DIRS = {"backups", ".git", "__pycache__", "app_securisee", "scripts"}

# Taille maximale d'un corps de requête JSON (anti-DoS mémoire). Large pour ne pas
# bloquer un PUT /api/state légitime, mais borné pour refuser les Content-Length absurdes.
MAX_BODY_BYTES = 64 * 1024 * 1024


def _is_servable_static(target: Path) -> bool:
    """Autorise uniquement les assets front (liste blanche), jamais les données/secrets/code."""
    try:
        rel_parts = target.relative_to(BASE_DIR).parts
    except ValueError:
        return False
    if any(part.lower() in PROTECTED_STATIC_DIRS for part in rel_parts[:-1]):
        return False
    name = target.name.lower()
    if name in ALLOWED_STATIC_NAMES:
        return True
    if name.startswith("data.json") or name.startswith("maquis_manager_"):
        return False
    return target.suffix.lower() in ALLOWED_STATIC_SUFFIXES
BACKUP_DIR = BASE_DIR / "backups"
AUDIT_LOG_FILE = BASE_DIR / "audit.log.jsonl"
SQLITE_FILE = BASE_DIR / "app.sqlite3"
SESSION_TTL_SECONDS = 60 * 60 * 8
SESSION_COOKIE = "maquis_manager_session"
PASSWORD_ALGO = "pbkdf2_sha256"
PASSWORD_ITERATIONS = 260_000
PORTAL_SSO_SECRET = os.environ.get("PORTAL_SSO_SECRET", "portail-sso-dev-secret-change-in-production")
# Le portail externe est optionnel : tant que PORTAIL_URL n'est pas explicitement
# configuree (deploiement du portail termine), l'app garde son propre ecran de
# connexion au lieu de rediriger vers une adresse de dev (localhost) inatteignable
# en production — sinon plus personne ne peut se connecter (incident du 25/07/2026).
PORTAIL_URL = os.environ.get("PORTAIL_URL", "http://localhost:9000")
PORTAIL_URL_CONFIGURED = bool(os.environ.get("PORTAIL_URL", "").strip())
_PORTAL_SSO_DEFAULT_SECRET = "portail-sso-dev-secret-change-in-production"


def portal_sso_enabled() -> bool:
    """Vrai seulement si le portail est configuré ET avec un secret SSO non par défaut (>= 32 car.)."""
    secret = os.environ.get("PORTAL_SSO_SECRET", "").strip()
    return PORTAIL_URL_CONFIGURED and len(secret) >= 32 and secret != _PORTAL_SSO_DEFAULT_SECRET


def _env_first(*names: str, default: str = "") -> str:
    """Premiere variable d'environnement non vide parmi `names` (ordre de priorite)."""
    for name in names:
        raw = os.environ.get(name)
        if raw is not None and str(raw).strip() != "":
            return str(raw).strip()
    return default


def _env_int_first(default: int, *names: str) -> int:
    """Première variable d'environnement entière non vide parmi `names`, sinon `default`."""
    for name in names:
        raw = os.environ.get(name)
        if raw is None or str(raw).strip() == "":
            continue
        try:
            return int(str(raw).strip())
        except ValueError:
            continue
    return default


# Stockage : MAQUIS_MANAGER_* en priorite, ancien nom TDB_BAR_* encore accepte.
STORAGE_MODE = (_env_first("MAQUIS_MANAGER_STORAGE", "TDB_BAR_STORAGE", default="json") or "json").strip().lower()
# DSN PostgreSQL : postgresql://user:pass@host:5432/dbname
PG_DSN = _env_first("PG_DSN", "DATABASE_URL")
# Nombre de fichiers data-*.json ou app-*.sqlite3 conserves dans backups/ (3–100).
try:
    BACKUP_KEEP_COUNT = max(3, min(100, _env_int_first(30, "MAQUIS_MANAGER_BACKUP_KEEP", "TDB_BAR_BACKUP_KEEP")))
except ValueError:
    BACKUP_KEEP_COUNT = 30
# Intervalle minimum (secondes) entre deux écritures du backup JSON complet sur
# disque + purge du dossier backups/ + miroir data.json. La persistance "réelle"
# (Postgres/SQLite/JSON principal) a lieu à chaque écriture, sans throttle ;
# seul ce filet de sécurité secondaire est espacé pour éviter de re-sérialiser
# tout l'historique sur chaque transaction.
try:
    BACKUP_MIN_INTERVAL_SECONDS = max(0, _env_int_first(120, "MAQUIS_MANAGER_BACKUP_INTERVAL_SECONDS", "TDB_BAR_BACKUP_INTERVAL_SECONDS"))
except ValueError:
    BACKUP_MIN_INTERVAL_SECONDS = 120

SESSION_ABSOLUTE_SECONDS = _env_int_first(
    SESSION_TTL_SECONDS,
    "MAQUIS_MANAGER_SESSION_ABSOLUTE_SECONDS",
    "MAQUIS_MANAGER_SESSION_TTL",
    "TDB_BAR_SESSION_TTL_SECONDS",
)
SESSION_IDLE_SECONDS = _env_int_first(
    30 * 60,
    "MAQUIS_MANAGER_SESSION_IDLE_SECONDS",
    "TDB_BAR_SESSION_IDLE_SECONDS",
)
REQUIRE_2FA_FOR_PRIVILEGED = _env_first(
    "MAQUIS_MANAGER_REQUIRE_2FA_ADMINS",
    default="0",
).lower() in ("1", "true", "yes", "on")
STATE_PUT_LIST_KEYS = (
    "ventes", "stock", "commandes", "stockChecks", "stockEntrees", "stockLosses",
    "dayBooks", "purchaseOrders", "supplierPrices", "casiers", "casierMouvements",
    "creditRecoveries", "clientAvoirs", "loyaltyClients", "serviceRelay", "consignes", "charges", "staffAuditLog", "workShifts",
    "restaurantMenu", "ingredientStock",
)
# Mapping clé JSON → (table PostgreSQL, type d'id)
# type : "int" = item.id entier, "text" = item.id texte, "date_site" = clé date+siteId
_PG_TABLES: dict[str, tuple[str, str]] = {
    "ventes":           ("ventes",           "int"),
    "stock":            ("stock",            "int"),
    "commandes":        ("commandes",        "int"),
    "stockChecks":      ("stock_checks",     "date_site"),
    "stockEntrees":     ("stock_entrees",    "int"),
    "stockLosses":      ("stock_losses",     "int"),
    "dayBooks":         ("day_books",        "date_site"),
    "purchaseOrders":   ("purchase_orders",  "int"),
    "supplierPrices":   ("supplier_prices",  "text"),
    "casiers":          ("casiers",          "int"),
    "casierMouvements": ("casier_mouvements","int"),
    "creditRecoveries": ("credit_recoveries","int"),
    "loyaltyClients":   ("loyalty_clients",  "int"),
    "serviceRelay":     ("service_relay",    "int"),
    "consignes":        ("consignes",        "int"),
    "charges":          ("charges",          "int"),
    "staffAuditLog":    ("staff_audit_log",  "text"),
    "workShifts":       ("work_shifts",      "text"),
    "restaurantMenu":   ("restaurant_menu",  "int"),
    "ingredientStock":  ("ingredient_stock", "int"),
}
# Colonnes clés + types SQL pour la contrainte unique par table (cf. _pg_ensure_unique_constraints).
# Permet à _pg_write de faire un UPSERT ciblé au lieu d'un DELETE+INSERT complet de la table.
_PG_KEY_COLUMNS: dict[str, tuple[tuple[str, str], tuple[str, str]]] = {}
for _key, (_table, _id_type) in _PG_TABLES.items():
    if _id_type == "int":
        _PG_KEY_COLUMNS[_table] = (("item_id", "site_id"), ("BIGINT", "TEXT"))
    elif _id_type == "text":
        _PG_KEY_COLUMNS[_table] = (("item_id", "site_id"), ("TEXT", "TEXT"))
    elif _id_type == "date_site":
        _PG_KEY_COLUMNS[_table] = (("site_id", "date_col"), ("TEXT", "TEXT"))
del _key, _table, _id_type
_PG_SKIP_SETTINGS = set(STATE_PUT_LIST_KEYS) | {"auth", "sites", "categories", "_meta"}
# Plafond par collection. Relevé pour ne pas bloquer la sauvegarde après plusieurs années
# d'activité (le vrai correctif long terme = archivage + sauvegardes incrémentales, cf. audit).
# Le corps de requête reste borné par MAX_BODY_BYTES (anti-DoS).
MAX_STATE_LIST_ROWS = 150_000
# Plafond mouvements casiers en RAM / miroir (historique au-delà → API paginée / archive).
CASIER_MOUVEMENTS_MAX = 3000
# Fenêtre chaude renvoyée au login (jours) pour ventes / mouvements.
HISTORY_HOT_DAYS = 90


def _row_history_date(row: dict[str, Any]) -> str:
    """Date ISO YYYY-MM-DD d'une ligne historique (vente, mouvement, audit…)."""
    for key in ("date", "createdAt", "soldAt", "updatedAt"):
        raw = str(row.get(key) or "").strip()
        if len(raw) >= 10 and raw[4] == "-" and raw[7] == "-":
            return raw[:10]
    return ""


def filter_hot_history_rows(rows: list[Any] | None, *, days: int = HISTORY_HOT_DAYS) -> list[Any]:
    """Garde les lignes dans la fenêtre chaude (et celles sans date exploitable)."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=max(1, int(days)))).strftime("%Y-%m-%d")
    out: list[Any] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        d = _row_history_date(row)
        if not d or d >= cutoff:
            out.append(row)
    return out


def validate_state_put_payload(payload: Any) -> None:
    """Rejette les payloads PUT /api/state trop volumineux et corrige les valeurs numériques négatives."""
    if not isinstance(payload, dict):
        raise ValueError("Payload invalide.")
    for key in STATE_PUT_LIST_KEYS:
        rows = payload.get(key)
        if isinstance(rows, list) and len(rows) > MAX_STATE_LIST_ROWS:
            raise ValueError(f"Trop de lignes dans « {key} » (max {MAX_STATE_LIST_ROWS}).")

    # Sanitisation silencieuse des bornes numériques.
    # On clamp (pas de rejet) pour ne jamais bloquer un save avec des données existantes.
    for v in (payload.get("ventes") or []):
        if not isinstance(v, dict):
            continue
        qty = v.get("qty")
        if qty is not None:
            try:
                clamped = max(0, float(qty))
                if clamped != qty:
                    audit_log("data_anomaly", {"type": "vente_qty_negative", "id": v.get("id"), "val": qty})
                    v["qty"] = clamped
            except (TypeError, ValueError):
                v["qty"] = 0
        prix = v.get("prix")
        if prix is not None:
            try:
                clamped = max(0, float(prix))
                if clamped != prix:
                    audit_log("data_anomaly", {"type": "vente_prix_negative", "id": v.get("id"), "val": prix})
                    v["prix"] = clamped
            except (TypeError, ValueError):
                v["prix"] = 0

    for c in (payload.get("charges") or []):
        if not isinstance(c, dict):
            continue
        montant = c.get("montant")
        if montant is not None:
            try:
                clamped = max(0, float(montant))
                if clamped != montant:
                    audit_log("data_anomaly", {"type": "charge_montant_negative", "id": c.get("id"), "val": montant})
                    c["montant"] = clamped
            except (TypeError, ValueError):
                c["montant"] = 0

    for s in (payload.get("stock") or []):
        if not isinstance(s, dict):
            continue
        for field in ("init", "entrees", "sorties", "frigo", "reserve"):
            val = s.get(field)
            if val is not None:
                try:
                    clamped = max(0, float(val))
                    if clamped != val:
                        audit_log("data_anomaly", {"type": f"stock_{field}_negative", "article": s.get("article"), "val": val})
                        s[field] = clamped
                except (TypeError, ValueError):
                    s[field] = 0

# Libellé « émetteur » dans les applis OTP (QR 2FA) : indépendant du nom du maquis dans les paramètres.
TOTP_APP_LABEL = (
    _env_first(
        "MAQUIS_MANAGER_TOTP_LABEL",
        "MAQUIS_MANAGER_APP_NAME",
        "TDB_BAR_TOTP_LABEL",
        default="Maquis Manager",
    ).strip()
    or "Maquis Manager"
)


def privileged_role_requires_2fa_policy(role: str) -> bool:
    """Vrai si le rôle donné est soumis à l'obligation de double authentification."""
    r = str(role or "").strip().lower()
    return r in ("superadmin", "admin", "manager")


def session_missing_required_2fa(session: dict[str, Any], auth_users: list[dict[str, Any]]) -> bool:
    """Vrai si la session a un rôle privilégié nécessitant la 2FA mais ne l'a pas activée."""
    if not REQUIRE_2FA_FOR_PRIVILEGED:
        return False
    if not privileged_role_requires_2fa_policy(str(session.get("role", ""))):
        return False
    u = next((x for x in auth_users if x.get("username") == session.get("username")), None)
    if not u:
        return False
    return not (bool(u.get("twoFactorEnabled")) and bool(u.get("twoFactorSecret")))


# Durée max d'un mot de passe avant renouvellement obligatoire (jours).
PASSWORD_MAX_AGE_DAYS = 90


def monthly_password_change_required() -> bool:
    """Indique si la politique de renouvellement du mot de passe est active (nom d'env historique)."""
    return _env_first("MAQUIS_MANAGER_REQUIRE_MONTHLY_PASSWORD", default="1").lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def current_password_month_ym() -> str:
    """Retourne le mois courant (UTC) au format yyyy-mm (compat API client)."""
    return datetime.now(timezone.utc).strftime("%Y-%m")


def _parse_password_changed_at(raw: str) -> datetime | None:
    """Parse passwordChangedAt (yyyy-mm-dd ou yyyy-mm) en datetime UTC minuit."""
    value = str(raw or "").strip()
    if len(value) >= 10:
        try:
            return datetime.strptime(value[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    if len(value) >= 7:
        try:
            return datetime.strptime(value[:7] + "-01", "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


# Date sentinelle : force un changement de MDP à la prochaine connexion (reset admin / bootstrap).
PASSWORD_FORCE_CHANGE_AT = "1970-01-01"


def password_change_required_for_user(user: dict[str, Any] | None) -> bool:
    """Renouvellement exigé si flag forcé, date sentinelle, ou âge >= PASSWORD_MAX_AGE_DAYS."""
    if not user or not monthly_password_change_required():
        return False
    if bool(user.get("mustChangePassword")):
        return True
    raw = str(user.get("passwordChangedAt") or "").strip()
    if not raw:
        return False  # grandfather posera la date au prochain login
    if raw[:10] == PASSWORD_FORCE_CHANGE_AT:
        return True
    changed_at = _parse_password_changed_at(raw)
    if changed_at is None:
        return True  # valeur illisible = fail-closed (exiger un renouvellement)
    age_days = (datetime.now(timezone.utc) - changed_at).days
    return age_days >= PASSWORD_MAX_AGE_DAYS


def grandfather_password_month_if_needed(user: dict[str, Any] | None) -> bool:
    """Compte sans date : horodate aujourd'hui pour démarrer le cycle de 90 jours sans bloquer."""
    if not user or not monthly_password_change_required():
        return False
    if bool(user.get("mustChangePassword")):
        return False
    raw = str(user.get("passwordChangedAt") or "").strip()
    if raw:
        if raw[:10] == PASSWORD_FORCE_CHANGE_AT:
            return False
        return False
    user["passwordChangedAt"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return True


def auth_user_row_by_username(username: str, auth_users: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Recherche l'utilisateur correspondant au nom d'utilisateur donné."""
    un = str(username or "").strip()
    if not un:
        return None
    return next((u for u in auth_users if u.get("username") == un), None)


def password_policy_fields(user: dict[str, Any] | None) -> dict[str, Any]:
    """Construit les champs de politique de mot de passe à exposer au client."""
    return {
        "mustChangePassword": password_change_required_for_user(user),
        "passwordMonth": current_password_month_ym(),
        "passwordMaxAgeDays": PASSWORD_MAX_AGE_DAYS,
    }


def session_password_change_required(session: dict[str, Any], auth_users: list[dict[str, Any]]) -> bool:
    """Vrai si l'utilisateur de la session doit changer son mot de passe (cycle 90 jours)."""
    u = next((x for x in auth_users if x.get("username") == session.get("username")), None)
    return password_change_required_for_user(u)


def _today_iso_local() -> str:
    """Retourne la date du jour (heure locale du serveur) au format ISO yyyy-mm-dd."""
    return time.strftime("%Y-%m-%d", time.localtime())


def _sanitize_pdj_work_date_map(raw: Any, valid_site_ids: list[str]) -> dict[str, str]:
    """Dates comptables forcées par maquis (yyyy-mm-dd, <= aujourd'hui, sites connus)."""
    if not isinstance(raw, dict):
        return {}
    allowed = {str(s).strip() for s in valid_site_ids if s}
    tmax = _today_iso_local()
    out: dict[str, str] = {}
    for k, v in raw.items():
        sid = str(k).strip()
        if sid not in allowed:
            continue
        if v is None:
            continue
        s = str(v).strip()[:10]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", s) or s > tmax:
            continue
        out[sid] = s
    return out


def _merge_pdj_work_date_map_session(
    current_map: Any,
    incoming: Any,
    allowed_site_ids: set[str],
    all_site_ids: list[str],
) -> dict[str, str]:
    """Met a jour pdjWorkDateBySite. Pour les maquis AUTORISES, la map entrante fait autorite :
    une cle presente fixe la date, une cle ABSENTE la supprime (date comptable = aujourd'hui).
    Les maquis non autorises conservent la valeur serveur.

    Sans cette autorite sur l'absence, une cloture par un gerant (session scopee) ne pourrait
    jamais faire revenir la journee a aujourd'hui : la suppression de cle cote client (omission)
    etait ignoree, et l'ancienne date restait figee jusqu'a intervention d'un superadmin."""
    cur = _sanitize_pdj_work_date_map(
        current_map if isinstance(current_map, dict) else {},
        list(all_site_ids),
    )
    if not isinstance(incoming, dict):
        return cur
    allowed = {str(s).strip() for s in allowed_site_ids}
    # 1) Retirer les dates des maquis autorises : la map entrante (complete cote client) les redefinit.
    for sid in [s for s in list(cur.keys()) if s in allowed]:
        cur.pop(sid, None)
    # 2) Reappliquer depuis l'entrant (maquis autorises uniquement, dates valides <= aujourd'hui).
    tmax = _today_iso_local()
    for sid_raw, v in incoming.items():
        sid = str(sid_raw).strip()
        if sid not in allowed:
            continue
        if v is None or (isinstance(v, str) and not str(v).strip()):
            continue  # suppression explicite (deja retiree a l'etape 1)
        s = str(v).strip()[:10]
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s) and s <= tmax:
            cur[sid] = s
    return cur


def session_timing_fields(sess: dict[str, Any]) -> dict[str, Any]:
    """Extrait les champs de durée/expiration de session à renvoyer au client."""
    out: dict[str, Any] = {}
    for key in (
        "sessionCreatedAt",
        "sessionDeadlineUnix",
        "sessionAbsoluteSeconds",
        "sessionIdleSeconds",
        "csrfToken",
    ):
        if key in sess:
            out[key] = sess[key]
    return out


def cookie_secure_flag() -> bool:
    """Indique si le cookie de session doit être marqué Secure (HTTPS)."""
    return _env_first("MAQUIS_MANAGER_COOKIE_SECURE", "TDB_BAR_COOKIE_SECURE", default="").lower() in (
        "1",
        "true",
        "yes",
    )


# ---------------------------------------------------------------------------
# Rate limiting endpoint public
# ---------------------------------------------------------------------------
_public_order_rl: dict[str, list[float]] = {}
_public_order_rl_lock = threading.Lock()
_PUBLIC_ORDER_MAX = 30   # requêtes max
_PUBLIC_ORDER_WINDOW = 60  # par fenêtre de 60 secondes


def public_order_rate_limit_check(ip: str) -> bool:
    """Retourne True si la requête est autorisée, False sinon."""
    now = time.time()
    with _public_order_rl_lock:
        hits = _public_order_rl.get(ip, [])
        hits = [t for t in hits if now - t < _PUBLIC_ORDER_WINDOW]
        if len(hits) >= _PUBLIC_ORDER_MAX:
            return False
        hits.append(now)
        _public_order_rl[ip] = hits
    return True


# ---------------------------------------------------------------------------
# TOTP (RFC 6238) — sans dépendance tierce, uniquement la stdlib Python
# ---------------------------------------------------------------------------

def generate_totp_secret() -> str:
    """Retourne un secret aléatoire de 20 octets encodé en base32 (sans padding)."""
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _totp_at(secret_b32: str, counter: int) -> str:
    """Calcule le code TOTP à 6 chiffres pour un secret et un compteur de temps donnés."""
    padded = secret_b32.upper()
    pad = (8 - len(padded) % 8) % 8
    key = base64.b32decode(padded + "=" * pad)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(code % 1_000_000).zfill(6)


def verify_totp(secret_b32: str, user_code: str) -> bool:
    """Accepte ±1 pas de temps (30 s chacun) pour tolérer une dérive d'horloge."""
    t = int(time.time()) // 30
    return any(_totp_at(secret_b32, t + delta) == user_code.strip() for delta in (-1, 0, 1))


# ---------------------------------------------------------------------------
# Jetons pré-authentification (TTL 5 minutes, consommés une seule fois)
# ---------------------------------------------------------------------------

_pre_auth_tokens: dict[str, dict[str, Any]] = {}
_pre_auth_lock = threading.Lock()

# ---------------------------------------------------------------------------
# WhatsApp OTP store (15-minute TTL, consommé une seule fois)
# ---------------------------------------------------------------------------

_wa_otp_store: dict[str, dict[str, Any]] = {}  # username → {hash, expires, attempts}
_wa_otp_lock = threading.Lock()
_WA_OTP_MAX_ATTEMPTS = 5  # anti-brute-force : au-delà, le code est invalidé


def _wa_otp_generate(username: str) -> str:
    """Génère un OTP 6 chiffres, le stocke hashé, retourne le code en clair."""
    otp = str(secrets.randbelow(900000) + 100000)  # 100000–999999
    hashed = hashlib.sha256(otp.encode()).hexdigest()
    with _wa_otp_lock:
        _wa_otp_store[username] = {"hash": hashed, "expires": time.time() + 900, "attempts": 0}  # TTL 15 min
    return otp


def _wa_otp_verify(username: str, otp: str) -> bool:
    """Vérifie le code OTP. Invalide l'entrée après trop d'essais (anti-brute-force)."""
    with _wa_otp_lock:
        entry = _wa_otp_store.get(username)
        if not entry:
            return False
        if time.time() > entry["expires"]:
            del _wa_otp_store[username]
            return False
        if entry.get("attempts", 0) >= _WA_OTP_MAX_ATTEMPTS:
            # Trop de tentatives : on brûle le code, l'utilisateur doit en redemander un.
            del _wa_otp_store[username]
            return False
        ok = secrets.compare_digest(entry["hash"], hashlib.sha256(otp.encode()).hexdigest())
        if ok:
            del _wa_otp_store[username]
        else:
            entry["attempts"] = entry.get("attempts", 0) + 1
        return ok


def create_pre_auth_token(username: str) -> str:
    """Crée un jeton temporaire (5 min) attestant la 1ère étape de connexion (avant 2FA)."""
    token = secrets.token_urlsafe(32)
    with _pre_auth_lock:
        _pre_auth_tokens[token] = {"username": username, "expiresAt": int(time.time()) + 300}
    return token


def consume_pre_auth_token(token: str) -> str | None:
    """Récupère et invalide le jeton de pré-authentification, retourne l'utilisateur associé."""
    with _pre_auth_lock:
        data = _pre_auth_tokens.pop(token, None)
    if data and data["expiresAt"] > time.time():
        return data["username"]
    return None


# ---------------------------------------------------------------------------
# Dédup des PUT /api/state — anti-double-soumission (ex : retry réseau)
# Clé : X-Op-Id fourni par le client (UUID), TTL 5 minutes.
# ---------------------------------------------------------------------------

_state_put_dedup: dict[str, int] = {}   # opId → timestamp Unix
_state_put_dedup_lock = threading.Lock()


def _state_put_check_dedup(op_id: str) -> bool:
    """Retourne True si l'opId a déjà été traité dans la fenêtre de 5 min."""
    if not op_id:
        return False
    now = int(time.time())
    with _state_put_dedup_lock:
        expired = [k for k, t in _state_put_dedup.items() if now - t >= 300]
        for k in expired:
            del _state_put_dedup[k]
        if op_id in _state_put_dedup:
            return True
        _state_put_dedup[op_id] = now
        return False


# ---------------------------------------------------------------------------
# Reauth tokens — protège les opérations destructrices (reset, purge)
# TTL 3 minutes, lié à la session courante, consommé une seule fois.
# ---------------------------------------------------------------------------

_reauth_tokens: dict[str, dict[str, Any]] = {}
_reauth_lock = threading.Lock()


def create_reauth_token(username: str, session_token: str) -> str:
    """Crée un jeton de réauthentification à usage unique pour les opérations destructrices."""
    tok = secrets.token_urlsafe(32)
    with _reauth_lock:
        _reauth_tokens[tok] = {
            "username": username,
            "sessionToken": session_token,
            "expiresAt": int(time.time()) + 180,  # 3 minutes
        }
    return tok


def consume_reauth_token(token: str, session_token: str) -> bool:
    """Valide et consomme un jeton de réauthentification lié à la session courante."""
    with _reauth_lock:
        data = _reauth_tokens.pop(token, None)
    if not data:
        return False
    if data["expiresAt"] < time.time():
        return False
    try:
        return hmac.compare_digest(data["sessionToken"], session_token)
    except (TypeError, ValueError):
        return data["sessionToken"] == session_token


_audit_lock = threading.Lock()


def audit_log(event: str, details: dict[str, Any]) -> None:
    """Ajoute une ligne JSON au fichier de journal d'audit."""
    try:
        row = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "event": event,
            "details": details,
        }
        with _audit_lock:
            # L'ouverture en mode "a" crée le fichier s'il n'existe pas.
            with AUDIT_LOG_FILE.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        return


# Limiteur de débit simple en mémoire pour /api/login (par IP + nom d'utilisateur)
_login_attempts: dict[str, dict[str, Any]] = {}
_login_attempts_lock = threading.Lock()


def _rl_key(ip: str, username: str) -> str:
    """Construit la clé de limitation de débit à partir de l'IP et du nom d'utilisateur."""
    return f"{ip}::{username}".lower()


def login_rate_limit_check(ip: str, username: str) -> tuple[bool, int]:
    """Retourne (autorisé, secondes_avant_nouvelle_tentative)."""
    now = time.time()
    key = _rl_key(ip, username)
    with _login_attempts_lock:
        entry = _login_attempts.get(key) or {"fails": 0, "blocked_until": 0}
        if entry["blocked_until"] > now:
            return False, int(entry["blocked_until"] - now) + 1
        return True, 0


def login_rate_limit_fail(ip: str, username: str) -> None:
    """Incrémente le compteur d'échecs et applique un backoff exponentiel si besoin."""
    now = time.time()
    key = _rl_key(ip, username)
    with _login_attempts_lock:
        entry = _login_attempts.get(key) or {"fails": 0, "blocked_until": 0}
        entry["fails"] = int(entry.get("fails") or 0) + 1
        # Backoff exponentiel plafonné (environ : 0,0,2,4,8,16,...)
        if entry["fails"] >= 3:
            backoff = min(300, 2 ** min(8, entry["fails"] - 2))
            entry["blocked_until"] = now + backoff
        _login_attempts[key] = entry


def login_rate_limit_success(ip: str, username: str) -> None:
    """Réinitialise le compteur d'échecs après une connexion réussie."""
    key = _rl_key(ip, username)
    with _login_attempts_lock:
        _login_attempts.pop(key, None)


DEFAULT_STATE: dict[str, Any] = {
    "auth": {
        "username": "admin",
        "passwordHash": "",
    },
    "params": {
        "nom": "Mon Bar Chez Moi",
        "ville": "Abidjan",
        "pays": "Cote d'Ivoire",
        "gerant": "",
        "objectifCA": 500000,
        "seuilStock": 5,
    },
    "ventes": [
        {"id": 1, "date": "2026-04-21", "article": "Castel Beer 65cl", "cat": "Bières", "prix": 700, "qty": 10, "remise": 0, "paiement": "Espèces"},
        {"id": 2, "date": "2026-04-22", "article": "Coca-Cola 33cl", "cat": "Sodas & Jus", "prix": 350, "qty": 8, "remise": 0, "paiement": "Orange Money"},
        {"id": 3, "date": "2026-04-22", "article": "Eau Minérale 1.5L", "cat": "Eaux", "prix": 200, "qty": 5, "remise": 200, "paiement": "Espèces"},
        {"id": 4, "date": "2026-04-23", "article": "Heineken 33cl", "cat": "Bières", "prix": 600, "qty": 15, "remise": 0, "paiement": "MTN MoMo"},
        {"id": 5, "date": "2026-04-23", "article": "Jus d'Ananas 50cl", "cat": "Sodas & Jus", "prix": 300, "qty": 6, "remise": 0, "paiement": "Wave"},
        {"id": 6, "date": "2026-04-24", "article": "Whisky J&B 5cl", "cat": "Vins & Spiritueux", "prix": 1500, "qty": 3, "remise": 0, "paiement": "Espèces"},
        {"id": 7, "date": "2026-04-24", "article": "Cacahuètes sachet", "cat": "Snacks", "prix": 150, "qty": 12, "remise": 300, "paiement": "Espèces"},
        {"id": 8, "date": "2026-04-25", "article": "Fanta Orange 33cl", "cat": "Sodas & Jus", "prix": 300, "qty": 9, "remise": 0, "paiement": "Wave"},
        {"id": 9, "date": "2026-04-26", "article": "Vin Rouge 15cl", "cat": "Vins & Spiritueux", "prix": 800, "qty": 2, "remise": 0, "paiement": "Espèces"},
        {"id": 10, "date": "2026-04-26", "article": "33 Export", "cat": "Bières", "prix": 600, "qty": 8, "remise": 0, "paiement": "MTN MoMo"},
    ],
    "stock": [
        {"id": 1, "article": "Castel Beer 65cl", "cat": "Bières", "init": 100, "entrees": 50, "seuilMin": 5, "prixAchat": 700, "prixVente": 800},
        {"id": 2, "article": "Heineken 33cl", "cat": "Bières", "init": 60, "entrees": 20, "seuilMin": 5, "prixAchat": 600, "prixVente": 700},
        {"id": 3, "article": "Coca-Cola 33cl", "cat": "Sodas & Jus", "init": 80, "entrees": 30, "seuilMin": 5, "prixAchat": 200, "prixVente": 350},
        {"id": 4, "article": "Fanta Orange 33cl", "cat": "Sodas & Jus", "init": 60, "entrees": 20, "seuilMin": 5, "prixAchat": 180, "prixVente": 300},
        {"id": 5, "article": "Eau Minérale 1.5L", "cat": "Eaux", "init": 120, "entrees": 48, "seuilMin": 5, "prixAchat": 150, "prixVente": 200},
        {"id": 6, "article": "Whisky J&B 70cl", "cat": "Vins & Spiritueux", "init": 12, "entrees": 0, "seuilMin": 3, "prixAchat": 8000, "prixVente": 9500},
        {"id": 7, "article": "Vin Rouge 75cl", "cat": "Vins & Spiritueux", "init": 24, "entrees": 6, "seuilMin": 3, "prixAchat": 3500, "prixVente": 4500},
        {"id": 8, "article": "Cacahuètes sachet", "cat": "Snacks", "init": 200, "entrees": 100, "seuilMin": 10, "prixAchat": 80, "prixVente": 150},
    ],
    "commandes": [],
    "stockChecks": [],
    "restaurantMenu": [],
    "ingredientStock": [],
    "dayBooks": [],
    "purchaseOrders": [],
    "supplierPrices": [],
    "casiers": [],
    "casierMouvements": [],
    "creditRecoveries": [],
    "clientAvoirs": [],
    "loyaltyClients": [],
    "serviceRelay": [],
    "consignes": [],
    "categories": ["Bières", "Sodas & Jus", "Eaux", "Vins & Spiritueux", "Cocktails", "Snacks", "Autres"],
    "charges": [
        {"id": 1, "date": "2026-04-21", "lib": "Loyer mensuel", "cat": "Loyer", "montant": 150000, "paiement": "Espèces"},
        {"id": 2, "date": "2026-04-21", "lib": "Salaire barman", "cat": "Salaires", "montant": 80000, "paiement": "Orange Money"},
        {"id": 3, "date": "2026-04-22", "lib": "Facture ENEO/SENELEC", "cat": "Électricité", "montant": 35000, "paiement": "Orange Money"},
        {"id": 4, "date": "2026-04-23", "lib": "Achat boissons", "cat": "Achats boissons", "montant": 52500, "paiement": "Espèces"},
        {"id": 5, "date": "2026-04-25", "lib": "Entretien & nettoyage", "cat": "Entretien", "montant": 8000, "paiement": "Wave"},
    ],
    "nextId": {
        "vente": 100,
        "stock": 100,
        "commande": 100,
        "ligneCommande": 1000,
        "charge": 100,
        "creditRecovery": 100,
        "stockEntree": 100,
        "stockLoss": 100,
        "auditEntry": 0,
        "casier": 1,
        "casierMouvement": 1,
        "consigne": 0,
        "loyaltyClient": 1,
        "serviceRelay": 1,
    },
}


def hash_password(password: str) -> str:
    """Hache un mot de passe avec PBKDF2-SHA256 et un sel aléatoire."""
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("ascii"), PASSWORD_ITERATIONS)
    return f"{PASSWORD_ALGO}${PASSWORD_ITERATIONS}${salt}${digest.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Vérifie un mot de passe contre son hash stocké (nouveau format ou legacy SHA-256)."""
    parts = str(stored_hash or "").split("$")
    if len(parts) == 4 and parts[0] == PASSWORD_ALGO:
        _, raw_iterations, salt, digest = parts
        try:
            iterations = int(raw_iterations)
        except ValueError:
            return False
        candidate = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("ascii"), iterations).hex()
        return hmac.compare_digest(candidate, digest)
    legacy_sha256 = hashlib.sha256(password.encode("utf-8")).hexdigest()
    return hmac.compare_digest(legacy_sha256, str(stored_hash or ""))


def password_needs_upgrade(stored_hash: str) -> bool:
    """Vrai si le hash stocké utilise un algorithme/nombre d'itérations obsolète."""
    return not str(stored_hash or "").startswith(f"{PASSWORD_ALGO}${PASSWORD_ITERATIONS}$")


def _verify_portal_sso_token(token: str) -> dict[str, Any] | None:
    """Vérifie et décode un token SSO émis par le portail (HMAC-SHA256)."""
    try:
        dot = token.rfind(".")
        if dot == -1:
            return None
        raw, sig = token[:dot], token[dot + 1:]
        expected = hmac.new(PORTAL_SSO_SECRET.encode(), raw.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, sig):
            return None
        padding = (4 - len(raw) % 4) % 4
        payload: dict[str, Any] = json.loads(base64.urlsafe_b64decode(raw + "=" * padding))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        if str(payload.get("app", "")) != "cave":
            return None
        return payload
    except Exception:
        return None


def make_site(
    site_id: str,
    nom: str,
    ville: str,
    pays: str,
    gerant: str,
    objectif_ca: int,
    seuil_stock: int,
    prefixe_facture: str = "FAC",
    dual_zone_pricing: bool = True,
) -> dict[str, Any]:
    """Construit le dictionnaire représentant un maquis avec ses paramètres par défaut."""
    return {
        "id": site_id,
        "nom": nom,
        "ville": ville,
        "pays": pays,
        "gerant": gerant,
        "objectifCA": objectif_ca,
        "seuilStock": seuil_stock,
        "prefixeFacture": prefixe_facture,
        "dualZonePricing": dual_zone_pricing,
        "stockAlertInclusiveSeuil": False,
        "reapproTargetMultiplier": 2,
    }


def site_uses_dual_zone_pricing(site: dict[str, Any] | None) -> bool:
    """False = tarif unique (prix catalogue intérieur partout). Defaut historique True."""
    if not site:
        return True
    return site.get("dualZonePricing") is not False


def _qr_order_total_fcfa(order: dict[str, Any]) -> float:
    """Calcule le montant total en FCFA des lignes d'une commande QR."""
    return sum(float(line.get("prix") or 0) * float(line.get("qty") or 0) for line in order.get("lignes") or [])


def _qr_order_alert_message(site: dict[str, Any], order: dict[str, Any]) -> str:
    """Compose le texte d'alerte SMS/WhatsApp pour une nouvelle commande QR."""
    nom = str(site.get("nom") or "Maquis")
    tid = order.get("id")
    tbl = str(order.get("table") or "")
    cli = str(order.get("client") or "")
    nlines = len(order.get("lignes") or [])
    total_int = int(round(_qr_order_total_fcfa(order)))
    total_txt = f"{total_int:,}".replace(",", " ")
    return f"[QR] {nom} — Cmd #{tid} Table {tbl} Client {cli} — {nlines} ligne(s), {total_txt} FCFA"


def _normalize_international_phone(raw: str) -> str:
    """Nettoie et met en forme un numéro de téléphone au format international +XXX."""
    s = "".join(str(raw).split())
    if not s:
        return ""
    if s.startswith("+") or not s.replace("+", "").isdigit():
        return s if s.startswith("+") else ""
    digits = "+" + s.replace("+", "")
    return digits


def _alert_phone_for_qr_orders(site: dict[str, Any]) -> str:
    """Retourne le numéro d'alerte SMS pour les commandes QR (site ou variable d'env en repli)."""
    a = _normalize_international_phone(str(site.get("smsQrAlert") or "").strip())
    b = _normalize_international_phone(os.environ.get("GESTION_CAVE_QR_ALERT_SMS_TO", "").strip())
    return a or b


def _post_qr_alert_webhook(url: str, site: dict[str, Any], order: dict[str, Any], body: str, alert_phone: str) -> None:
    """Notifie un webhook externe d'une nouvelle commande QR."""
    payload = {
        "event": "qr_order",
        "siteId": site.get("id"),
        "siteName": site.get("nom"),
        "orderId": order.get("id"),
        "table": order.get("table"),
        "client": order.get("client"),
        "message": body,
        "alertPhone": alert_phone or None,
        "totalFcfa": _qr_order_total_fcfa(order),
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = Request(url, data=data, method="POST", headers={"Content-Type": "application/json; charset=utf-8"})
    urlopen(req, timeout=18)  # nosec - URL from operator-controlled env


def _twilio_send_sms(to_e164: str, body: str) -> None:
    """Envoie un SMS via l'API Twilio si les identifiants sont configurés."""
    sid = os.environ.get("TWILIO_ACCOUNT_SID", "").strip()
    token = os.environ.get("TWILIO_AUTH_TOKEN", "").strip()
    frm = os.environ.get("TWILIO_FROM_NUMBER", "").strip()
    if not (sid and token and frm):
        return
    to_clean = _normalize_international_phone(to_e164.strip())
    if not to_clean:
        raise ValueError("Numero destinataire SMS invalide (utilisez le format international +225…).")
    auth_b64 = base64.b64encode(f"{sid}:{token}".encode("utf-8")).decode("ascii")
    encoded = urlencode({"To": to_clean, "From": frm, "Body": body[:1500]}).encode("utf-8")
    req = Request(
        f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json",
        data=encoded,
        method="POST",
        headers={
            "Authorization": f"Basic {auth_b64}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )
    urlopen(req, timeout=18)  # nosec — Twilio HTTPS


# --- WhatsApp Cloud API (Meta) ---

def _whatsapp_send(to_e164: str, body: str, *, force_text: bool = False) -> None:
    """Envoie un message WhatsApp via l'API Cloud Meta (template ou texte libre)."""
    phone_id = os.environ.get("WHATSAPP_PHONE_NUMBER_ID", "").strip()
    token = os.environ.get("WHATSAPP_ACCESS_TOKEN", "").strip()
    if not phone_id:
        print("[WA] SKIPPED: WHATSAPP_PHONE_NUMBER_ID not defined", flush=True)
        audit_log("wa_not_configured", {"reason": "no_phone_id"})
        return False
    if not token:
        print("[WA] SKIPPED: WHATSAPP_ACCESS_TOKEN not defined", flush=True)
        audit_log("wa_not_configured", {"reason": "no_access_token"})
        return False
    to_clean = _normalize_international_phone(to_e164.strip())
    if not to_clean:
        raise ValueError("Numéro WhatsApp invalide (format international +225…).")
    template_name = os.environ.get("WHATSAPP_TEMPLATE_NAME", "").strip()
    if template_name and not force_text:
        lang = os.environ.get("WHATSAPP_TEMPLATE_LANG", "fr").strip() or "fr"
        wa_payload: dict[str, Any] = {
            "messaging_product": "whatsapp",
            "to": to_clean,
            "type": "template",
            "template": {
                "name": template_name,
                "language": {"code": lang},
                "components": [{"type": "body", "parameters": [{"type": "text", "text": body[:1024]}]}],
            },
        }
    else:
        wa_payload = {
            "messaging_product": "whatsapp",
            "to": to_clean,
            "type": "text",
            "text": {"body": body[:4096]},
        }
    data = json.dumps(wa_payload, ensure_ascii=False).encode("utf-8")
    req = Request(
        f"https://graph.facebook.com/v17.0/{phone_id}/messages",
        data=data,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
        },
    )
    try:
        resp = urlopen(req, timeout=18)  # nosec — Meta HTTPS
        status = getattr(resp, 'status', None) or getattr(resp, 'getcode', lambda: None)()
        print(f"[WA] OK envoye a {to_clean} (HTTP {status})", flush=True)
        audit_log("wa_sent", {"to": to_clean, "http_status": status})
        return True
    except HTTPError as e:
        body_err = e.read().decode("utf-8", errors="replace")
        print(f"[WA] ERREUR HTTP {e.code} pour {to_clean}: {body_err}", flush=True)
        audit_log("wa_send_error", {"to": to_clean, "http_code": e.code, "body": body_err})
        return False
    except URLError as e:
        print(f"[WA] ERREUR RESEAU pour {to_clean}: {e}", flush=True)
        audit_log("wa_send_error", {"to": to_clean, "error": str(e)})
        return False
    except OSError as e:
        print(f"[WA] ERREUR systeme pour {to_clean}: {e}", flush=True)
        audit_log("wa_send_error", {"to": to_clean, "error": str(e)})
        return False


def _wa_phones_for_site(site: dict[str, Any], event: str) -> list[str]:
    """Retourne les numéros WhatsApp du maquis abonnés à cet événement."""
    events_enabled = site.get("waEvents") or []
    if isinstance(events_enabled, list) and event not in events_enabled:
        return []
    raw = str(site.get("waNotifyPhones") or "").strip()
    if not raw:
        return []
    phones: list[str] = []
    for part in raw.replace(";", ",").split(","):
        p = _normalize_international_phone(part.strip())
        if p:
            phones.append(p)
    return phones


def _whatsapp_notify_event_async(site: dict[str, Any], event: str, message: str) -> None:
    """Déclenche l'envoi WhatsApp d'un événement maquis dans un thread séparé."""
    phones = _wa_phones_for_site(site, event)
    if not phones:
        return
    site_id = site.get("id", "?")

    def run() -> None:
        """Envoie le message à tous les numéros en arrière-plan, sans bloquer la requête."""
        for phone in phones:
            try:
                _whatsapp_send(phone, message)
            except (OSError, HTTPError, URLError, ValueError) as ex:
                audit_log("wa_notify_failed", {"error": str(ex), "siteId": site_id, "event": event, "to": phone})

    threading.Thread(target=run, daemon=True).start()


def _wa_stock_check_message(site: dict[str, Any], check: dict[str, Any], event: str) -> str:
    """Compose le texte du message WhatsApp pour un événement de pointage de caisse."""
    nom = str(site.get("nom") or site.get("name") or site.get("id") or "Maquis")
    date_str = str(check.get("date") or "")[:10]
    by = str(check.get("managerConfirmedBy") or check.get("closedBy") or "")
    ca = int(check.get("caEncaisse") or 0)
    nb = int(check.get("nbVentes") or 0)
    ca_str = f"{ca:,}".replace(",", " ")
    if event == "fin_service":
        return f"[PDJ] {nom} — Fin de service {date_str} (par {by})\nCA encaissé : {ca_str} FCFA · {nb} vente(s)"
    if event == "cloture_journee":
        return f"[PDJ] {nom} — Clôture du {date_str} (par {by})\nCA encaissé : {ca_str} FCFA · {nb} vente(s)"
    return f"[PDJ] {nom} — Événement {event} le {date_str}"


def _wa_phone_for_user(username: str, auth_users: list[dict[str, Any]]) -> str:
    """Retourne le numéro WhatsApp normalisé de l'utilisateur donné."""
    un = str(username or "").strip().lower()
    for u in auth_users:
        if not isinstance(u, dict):
            continue
        if str(u.get("username", "")).strip().lower() == un:
            return _normalize_international_phone(str(u.get("waPhone") or "").strip())
    return ""


def _wa_phones_for_shift_serveuses(
    site_id: str, date_iso: str, auth_users: list[dict[str, Any]], work_shifts: list[dict[str, Any]]
) -> list[str]:
    """Numéros WhatsApp des utilisateurs planifiés sur ce maquis ce jour."""
    d = str(date_iso or "")[:10]
    phones: list[str] = []
    seen: set[str] = set()
    for shift in work_shifts:
        if not isinstance(shift, dict):
            continue
        if str(shift.get("siteId", "")).strip() != site_id:
            continue
        if str(shift.get("date", ""))[:10] != d:
            continue
        un = str(shift.get("username", "")).strip().lower()
        if not un or un in seen:
            continue
        seen.add(un)
        p = _wa_phone_for_user(un, auth_users)
        if p:
            phones.append(p)
    return phones


def _wa_phones_for_managers_of_site(site_id: str, auth_users: list[dict[str, Any]]) -> list[str]:
    """Numéros WhatsApp des gérants/admins ayant accès à ce maquis."""
    phones: list[str] = []
    for u in auth_users:
        if not isinstance(u, dict):
            continue
        if str(u.get("role", "")).strip().lower() not in ("manager", "admin", "superadmin"):
            continue
        if site_id not in (u.get("allowedSiteIds") or []):
            continue
        p = _normalize_international_phone(str(u.get("waPhone") or "").strip())
        if p:
            phones.append(p)
    return phones


def _wa_user_phones_for_event(
    event: str,
    site_id: str,
    auth_users: list[dict[str, Any]],
    work_shifts: list[dict[str, Any]],
    date_iso: str = "",
    submitted_by: str = "",
) -> list[str]:
    """
    Retourne les numéros WhatsApp des utilisateurs concernés par l'événement.
    - commande_qr  : serveuses en service + gérants du maquis
    - fin_service  : gérants du maquis
    - cloture_journee : gérants + serveuse qui a soumis (si submitted_by renseigné)
    - alerte_stock : gérants du maquis
    """
    phones: list[str] = []
    seen: set[str] = set()

    def add(p: str) -> None:
        """Ajoute un numéro à la liste de résultats en évitant les doublons."""
        if p and p not in seen:
            seen.add(p)
            phones.append(p)

    if event == "commande_qr":
        d = date_iso or time.strftime("%Y-%m-%d", time.gmtime())
        for p in _wa_phones_for_shift_serveuses(site_id, d, auth_users, work_shifts):
            add(p)
        for p in _wa_phones_for_managers_of_site(site_id, auth_users):
            add(p)
    elif event in ("fin_service", "alerte_stock"):
        for p in _wa_phones_for_managers_of_site(site_id, auth_users):
            add(p)
    elif event == "cloture_journee":
        for p in _wa_phones_for_managers_of_site(site_id, auth_users):
            add(p)
        if submitted_by:
            add(_wa_phone_for_user(submitted_by, auth_users))

    return phones


def _wa_upload_media(pdf_bytes: bytes, filename: str) -> str:
    """Upload un PDF vers l'API media WhatsApp Cloud. Retourne le media_id."""
    phone_id = os.environ.get("WHATSAPP_PHONE_NUMBER_ID", "").strip()
    token = os.environ.get("WHATSAPP_ACCESS_TOKEN", "").strip()
    if not (phone_id and token):
        raise ValueError("WHATSAPP_PHONE_NUMBER_ID ou WHATSAPP_ACCESS_TOKEN non configures.")
    boundary = f"----WaBoundary{secrets.token_hex(12)}"
    parts: list[bytes] = [
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"messaging_product\"\r\n\r\nwhatsapp".encode(),
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"type\"\r\n\r\napplication/pdf".encode(),
        (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{filename}\"\r\n"
            f"Content-Type: application/pdf\r\n\r\n"
        ).encode() + pdf_bytes,
        f"--{boundary}--".encode(),
    ]
    body = b"\r\n".join(parts)
    req = Request(
        f"https://graph.facebook.com/v17.0/{phone_id}/media",
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
    )
    with urlopen(req, timeout=60) as resp:  # nosec — Meta HTTPS
        result = json.loads(resp.read().decode("utf-8"))
    return str(result["id"])


def _wa_send_document(to_e164: str, media_id: str, caption: str, filename: str) -> None:
    """Envoie un document déjà uploadé (media_id) via l'API WhatsApp Business."""
    phone_id = os.environ.get("WHATSAPP_PHONE_NUMBER_ID", "").strip()
    token = os.environ.get("WHATSAPP_ACCESS_TOKEN", "").strip()
    if not (phone_id and token):
        return
    to_clean = _normalize_international_phone(to_e164.strip())
    if not to_clean:
        return
    data = json.dumps({
        "messaging_product": "whatsapp",
        "to": to_clean,
        "type": "document",
        "document": {"id": media_id, "caption": caption[:1024], "filename": filename},
    }, ensure_ascii=False).encode("utf-8")
    req = Request(
        f"https://graph.facebook.com/v17.0/{phone_id}/messages",
        data=data,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
        },
    )
    urlopen(req, timeout=18)  # nosec — Meta HTTPS


def _safe_pdf_str(text: str, maxlen: int = 80) -> str:
    """Retourne une chaine compatible cp1252 (police PDF core) tronquee a maxlen."""
    out = text[:maxlen]
    return out.encode("cp1252", errors="replace").decode("cp1252")


def _generate_cloture_pdf(
    site: dict[str, Any],
    check: dict[str, Any],
    ventes: list[dict[str, Any]],
    stock_rows: list[dict[str, Any]],
) -> bytes:
    """Génère le PDF du rapport de clôture journalière (ventes, caisse, alertes stock) pour un maquis."""
    if not _FPDF_AVAILABLE:
        raise RuntimeError("fpdf2 non installe (pip install fpdf2).")

    site_id = str(site.get("id", ""))
    nom = _safe_pdf_str(str(site.get("nom") or site.get("name") or site_id))
    date_str = str(check.get("date") or "")[:10]
    try:
        y_p, m_p, d_p = date_str.split("-")
        date_fmt = f"{d_p}/{m_p}/{y_p}"
    except ValueError:
        date_fmt = date_str

    closed_by = _safe_pdf_str(str(check.get("managerConfirmedBy") or check.get("closedBy") or ""))
    role_raw = str(check.get("closedByRole") or "").lower()
    role_labels = {"serveuse": "Serveuse", "manager": "Gérant", "admin": "Admin", "superadmin": "Super Admin"}
    closed_by_role = role_labels.get(role_raw, role_raw)
    created_at = str(check.get("managerConfirmedAt") or check.get("createdAt") or "")
    heure = created_at[11:16] if len(created_at) > 15 else ""

    nb_ventes = int(check.get("nbVentes") or 0)
    ca_encaisse = int(check.get("caEncaisse") or 0)
    ca_creances = int(check.get("caCreances") or 0)
    totaux_jour: dict[str, Any] = check.get("totauxJour") or {}
    opening_cash = int(check.get("openingCashFcfa") or 0)
    closing_cash = int(check.get("closingCashFcfa") or 0)
    ecart_cash = int(check.get("cashEcartEspeces") or 0)
    no_sales_reason = _safe_pdf_str(str(check.get("noSalesReason") or ""))

    # Détail articles vendus ce jour
    site_ventes = [v for v in ventes if str(v.get("siteId", "")) == site_id and str(v.get("date", ""))[:10] == date_str]
    article_totals: dict[str, dict[str, int]] = {}
    for v in site_ventes:
        article = _safe_pdf_str(str(v.get("article") or "—"), 50)
        qty = max(1, int(v.get("qty") or 1))
        prix = int(v.get("prix") or 0)
        remise = int(v.get("remise") or 0)
        net = prix * qty - remise
        if article not in article_totals:
            article_totals[article] = {"qty": 0, "total": 0}
        article_totals[article]["qty"] += qty
        article_totals[article]["total"] += net

    # Alertes stock
    site_stock = [s for s in stock_rows if str(s.get("siteId", "")) == site_id]
    low_items: list[dict[str, Any]] = []
    for item in site_stock:
        total = stock_total(item)
        seuil = max(0, int(item.get("seuilMin") or 0))
        if total == 0 or (seuil > 0 and total <= seuil):
            low_items.append({
                "article": _safe_pdf_str(str(item.get("article") or ""), 45),
                "total": total,
                "seuil": seuil,
                "status": "Rupture" if total == 0 else "Bas",
            })

    def fmt_f(n: int) -> str:
        """Formate un montant entier en groupes de 3 chiffres pour l'affichage PDF (style FCFA)."""
        s = str(abs(n))
        groups: list[str] = []
        while len(s) > 3:
            groups.append(s[-3:])
            s = s[:-3]
        groups.append(s)
        formatted = " ".join(reversed(groups))
        return ("-" if n < 0 else "") + formatted + " FCFA"

    pdf = _FPDF()
    pdf.add_page()
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.set_margins(15, 15, 15)

    # En-tête
    pdf.set_font("Helvetica", "B", 16)
    pdf.cell(0, 10, "Rapport de Cloture de Journee", new_x="LMARGIN", new_y="NEXT", align="C")
    pdf.set_font("Helvetica", "", 11)
    pdf.cell(0, 7, f"Maquis : {nom}", new_x="LMARGIN", new_y="NEXT", align="C")
    pdf.cell(0, 7, f"Date : {date_fmt}   Heure : {heure}", new_x="LMARGIN", new_y="NEXT", align="C")
    pdf.cell(0, 7, f"Cloture par : {closed_by} ({closed_by_role})", new_x="LMARGIN", new_y="NEXT", align="C")
    pdf.ln(4)
    pdf.set_draw_color(180, 180, 180)
    pdf.line(15, pdf.get_y(), 195, pdf.get_y())
    pdf.ln(5)

    # Résumé des ventes
    pdf.set_font("Helvetica", "B", 13)
    pdf.cell(0, 9, "Resume des ventes", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 11)
    if nb_ventes == 0 and no_sales_reason:
        pdf.set_text_color(200, 100, 0)
        pdf.multi_cell(0, 7, f"Journee sans vente - Cause : {no_sales_reason}")
        pdf.set_text_color(0, 0, 0)
    else:
        pdf.cell(100, 7, "Nombre de ventes :", border=0)
        pdf.cell(0, 7, str(nb_ventes), new_x="LMARGIN", new_y="NEXT")
        pdf.cell(100, 7, "CA total encaisse :", border=0)
        pdf.set_font("Helvetica", "B", 11)
        pdf.cell(0, 7, fmt_f(ca_encaisse), new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("Helvetica", "", 11)
        if ca_creances:
            pdf.cell(100, 7, "Creances clients en cours :", border=0)
            pdf.cell(0, 7, fmt_f(ca_creances), new_x="LMARGIN", new_y="NEXT")
        if totaux_jour:
            pdf.ln(2)
            pdf.set_font("Helvetica", "B", 11)
            pdf.cell(0, 7, "Modes de paiement :", new_x="LMARGIN", new_y="NEXT")
            pdf.set_font("Helvetica", "", 11)
            for method, amount in totaux_jour.items():
                if amount:
                    m_label = _safe_pdf_str(str(method), 40)
                    pdf.cell(100, 6, f"  {m_label} :", border=0)
                    pdf.cell(0, 6, fmt_f(int(amount)), new_x="LMARGIN", new_y="NEXT")
    pdf.ln(4)

    # Caisse
    pdf.set_font("Helvetica", "B", 13)
    pdf.cell(0, 9, "Caisse", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 11)
    pdf.cell(100, 7, "Caisse ouverture :", border=0)
    pdf.cell(0, 7, fmt_f(opening_cash), new_x="LMARGIN", new_y="NEXT")
    pdf.cell(100, 7, "Caisse comptee a la cloture :", border=0)
    pdf.cell(0, 7, fmt_f(closing_cash), new_x="LMARGIN", new_y="NEXT")
    pdf.cell(100, 7, "Ecart de caisse :", border=0)
    if ecart_cash < 0:
        pdf.set_text_color(200, 0, 0)
    elif ecart_cash > 0:
        pdf.set_text_color(0, 150, 0)
    pdf.cell(0, 7, fmt_f(ecart_cash), new_x="LMARGIN", new_y="NEXT")
    pdf.set_text_color(0, 0, 0)

    # Détail par article
    if article_totals:
        pdf.ln(4)
        pdf.set_font("Helvetica", "B", 13)
        pdf.cell(0, 9, "Detail par article", new_x="LMARGIN", new_y="NEXT")
        pdf.set_fill_color(220, 220, 220)
        pdf.set_font("Helvetica", "B", 10)
        pdf.cell(95, 7, "Article", border=1, fill=True)
        pdf.cell(30, 7, "Qte", border=1, fill=True, align="C")
        pdf.cell(55, 7, "Total FCFA", border=1, fill=True, align="R")
        pdf.ln()
        pdf.set_font("Helvetica", "", 10)
        for article, data in sorted(article_totals.items()):
            pdf.cell(95, 6, article, border=1)
            pdf.cell(30, 6, str(data["qty"]), border=1, align="C")
            pdf.cell(55, 6, fmt_f(data["total"]).replace(" FCFA", ""), border=1, align="R")
            pdf.ln()

    # Alertes stock
    if low_items:
        pdf.ln(4)
        pdf.set_font("Helvetica", "B", 13)
        pdf.set_text_color(180, 0, 0)
        pdf.cell(0, 9, "Alertes stock", new_x="LMARGIN", new_y="NEXT")
        pdf.set_text_color(0, 0, 0)
        pdf.set_fill_color(255, 220, 220)
        pdf.set_font("Helvetica", "B", 10)
        pdf.cell(95, 7, "Article", border=1, fill=True)
        pdf.cell(30, 7, "Stock", border=1, fill=True, align="C")
        pdf.cell(30, 7, "Seuil", border=1, fill=True, align="C")
        pdf.cell(25, 7, "Statut", border=1, fill=True, align="C")
        pdf.ln()
        pdf.set_font("Helvetica", "", 10)
        for s in low_items:
            pdf.cell(95, 6, s["article"], border=1)
            pdf.cell(30, 6, str(s["total"]), border=1, align="C")
            pdf.cell(30, 6, str(s["seuil"]) if s["seuil"] else "—", border=1, align="C")
            pdf.cell(25, 6, s["status"], border=1, align="C")
            pdf.ln()

    # Pied de page
    pdf.ln(8)
    pdf.set_font("Helvetica", "I", 9)
    pdf.set_text_color(150, 150, 150)
    now_str = time.strftime("%d/%m/%Y a %H:%M", time.gmtime()) + " UTC"
    pdf.cell(0, 5, f"Document genere automatiquement le {now_str}", new_x="LMARGIN", new_y="NEXT", align="C")

    return bytes(pdf.output())


def _format_cloture_text(site: dict[str, Any], check: dict[str, Any], ventes: list[dict[str, Any]], stock_rows: list[dict[str, Any]]) -> str:
    """Formate le rapport de clôture en texte pour WhatsApp."""
    nom = str(site.get("nom") or site.get("id") or "Maquis")
    date_str = str(check.get("date") or "")[:10]
    try:
        y_r, m_r, d_r = date_str.split("-")
        date_label = f"{d_r}/{m_r}/{y_r}"
    except ValueError:
        date_label = date_str
    closed_by = str(check.get("managerConfirmedBy") or check.get("closedBy") or "")
    ca = int(check.get("caEncaisse") or 0)
    nb_ventes = int(check.get("nbVentes") or 0)
    opening = int(check.get("openingCashFcfa") or 0)
    closing = int(check.get("closingCashFcfa") or 0)
    ecart = int(check.get("cashEcartEspeces") or 0)
    site_id = str(site.get("id", ""))
    ventes_jour = [v for v in ventes if isinstance(v, dict) and str(v.get("siteId", "")) == site_id and str(v.get("date", ""))[:10] == date_str]
    totaux: dict[str, int] = {}
    for v in ventes_jour:
        m = str(v.get("paiement") or "Autre")
        prix = int(v.get("prix") or 0)
        remise = int(v.get("remise") or 0)
        totaux[m] = totaux.get(m, 0) + max(0, prix - remise)
    paiements_lines = " | ".join(f"{m}: {t:,} FCFA".replace(",", " ") for m, t in sorted(totaux.items()))
    stock_alerts: list[str] = []
    for item in stock_rows:
        if not isinstance(item, dict) or str(item.get("siteId", "")) != site_id:
            continue
        seuil = int(item.get("seuilMin") or 0)
        total = int(item.get("init") or 0) + int(item.get("entrees") or 0) - int(item.get("sorties") or 0)
        if seuil > 0 and total <= seuil:
            stock_alerts.append(f"  - {item.get('article', '?')}: {total} (seuil {seuil})")
    lines = [
        f"*Rapport de cloture — {nom}*",
        f"Date : {date_label}",
        f"Clos par : {closed_by}",
        "",
        f"CA encaisse : *{ca:,} FCFA*".replace(",", " "),
        f"Nb ventes : {nb_ventes}",
    ]
    if paiements_lines:
        lines.append(f"Paiements : {paiements_lines}")
    lines += [
        "",
        f"Caisse ouverture : {opening:,} FCFA".replace(",", " "),
        f"Caisse denombree : {closing:,} FCFA".replace(",", " "),
        f"Ecart especes : {'+' if ecart >= 0 else ''}{ecart:,} FCFA".replace(",", " "),
    ]
    if stock_alerts:
        lines.append("")
        lines.append(f"Alertes stock ({len(stock_alerts)}) :")
        lines += stock_alerts[:5]
    return "\n".join(lines)


def _send_cloture_report_wa_async(
    site: dict[str, Any],
    check: dict[str, Any],
    auth_users: list[dict[str, Any]],
    ventes: list[dict[str, Any]],
    stock_rows: list[dict[str, Any]],
) -> None:
    """Envoie le rapport de clôture via WhatsApp (message texte, thread daemon)."""
    phone_id = os.environ.get("WHATSAPP_PHONE_NUMBER_ID", "").strip()
    token = os.environ.get("WHATSAPP_ACCESS_TOKEN", "").strip()
    if not phone_id:
        print("[WA RAPPORT] ERREUR : WHATSAPP_PHONE_NUMBER_ID non defini.", flush=True)
        return
    if not token:
        print("[WA RAPPORT] ERREUR : WHATSAPP_ACCESS_TOKEN non defini.", flush=True)
        return

    site_id = str(site.get("id", ""))
    submitted_by = str(check.get("closedBy") or "")
    phones: list[str] = []
    seen: set[str] = set()

    def add_p(p: str) -> None:
        """Ajoute un numéro à la liste des destinataires sans doublon."""
        if p and p not in seen:
            seen.add(p)
            phones.append(p)

    for p in _wa_phones_for_site(site, "cloture_journee"):
        add_p(p)
    for p in _wa_user_phones_for_event("cloture_journee", site_id, auth_users, [], submitted_by=submitted_by):
        add_p(p)

    if not phones:
        return

    _ventes = list(ventes)
    _stock = list(stock_rows)
    _site = dict(site)
    _check = dict(check)

    def run() -> None:
        """Formate et envoie en arrière-plan le rapport de clôture texte à chaque destinataire."""
        print(f"[WA RAPPORT] Envoi rapport texte site={site_id} destinataires={phones}", flush=True)
        try:
            msg = _format_cloture_text(_site, _check, _ventes, _stock)
        except Exception as ex:
            print(f"[WA RAPPORT] ERREUR formatage: {ex}", flush=True)
            audit_log("wa_cloture_format_failed", {"error": str(ex), "siteId": site_id})
            return
        for phone in phones:
            try:
                _whatsapp_send(phone, msg)
                print(f"[WA RAPPORT] Rapport envoye a {phone}", flush=True)
            except (OSError, HTTPError, URLError, ValueError) as ex:
                print(f"[WA RAPPORT] ERREUR envoi a {phone}: {ex}", flush=True)
                audit_log("wa_cloture_rapport_failed", {"error": str(ex), "siteId": site_id, "to": phone})

    threading.Thread(target=run, daemon=True).start()


def _trigger_stockcheck_wa_notifications(
    new_checks: list[dict[str, Any]],
    old_snap: dict[str, dict[str, Any]],
    sites_by_id: dict[str, dict[str, Any]],
    auth_users: list[dict[str, Any]] | None = None,
    ventes: list[dict[str, Any]] | None = None,
    stock_rows: list[dict[str, Any]] | None = None,
) -> None:
    """Détecte fin de service / clôture journée sur les stockChecks modifiés et déclenche les notifications WhatsApp."""
    _auth = auth_users or []
    _ventes = ventes or []
    _stock = stock_rows or []
    print(f"[WA TRIGGER] Verification {len(new_checks)} stockChecks, snap={len(old_snap)} entrees", flush=True)
    for check in new_checks:
        if not isinstance(check, dict):
            continue
        cid = str(check.get("id", ""))
        if not cid:
            continue
        site_id = str(check.get("siteId", ""))
        site = sites_by_id.get(site_id)
        if not site:
            print(f"[WA TRIGGER] check {cid}: site '{site_id}' introuvable dans sites_by_id={list(sites_by_id.keys())}", flush=True)
            continue
        old = old_snap.get(cid)
        role = str(check.get("closedByRole") or "").strip().lower()
        msg_event = ""
        submitted_by = ""
        if old is None:
            if role == "serveuse":
                msg_event = "fin_service"
                submitted_by = str(check.get("closedBy") or "")
            elif role in ("manager", "admin", "superadmin", "gerant"):
                msg_event = "cloture_journee"
            else:
                print(f"[WA TRIGGER] check {cid} NOUVEAU mais role='{role}' non reconnu → pas de notif", flush=True)
        else:
            # Gérant confirme la fin de service de la serveuse
            if not old.get("managerConfirmedAt") and check.get("managerConfirmedAt"):
                msg_event = "cloture_journee"
                submitted_by = str(check.get("closedBy") or "")
            else:
                print(f"[WA TRIGGER] check {cid} EXISTANT role={role} managerConfirmedAt={bool(check.get('managerConfirmedAt'))} → pas de changement detecte", flush=True)
        if not msg_event:
            continue
        print(f"[WA TRIGGER] check {cid} → event={msg_event} site={site_id}", flush=True)
        msg = _wa_stock_check_message(site, check, msg_event)
        # Site-level broadcast (message texte)
        _whatsapp_notify_event_async(site, msg_event, msg)
        # Par utilisateur (gérants + serveuse concernée selon l'événement)
        if _auth:
            user_phones = _wa_user_phones_for_event(msg_event, site_id, _auth, [], submitted_by=submitted_by)
            site_phones = set(_wa_phones_for_site(site, msg_event))
            for p in user_phones:
                if p not in site_phones:
                    try:
                        threading.Thread(target=_whatsapp_send, args=(p, msg), daemon=True).start()
                    except Exception:
                        pass
        # Rapport PDF WhatsApp + synthèse e-mail à la clôture
        if msg_event == "cloture_journee":
            _send_cloture_report_wa_async(site, check, _auth, _ventes, _stock)
            report_date = str(check.get("date") or "")[:10]
            if report_date:
                _send_point_ventes_email_on_cloture(site, report_date)


def _trigger_stock_alert_wa_notifications(
    new_stock: list[dict[str, Any]],
    old_snap: dict[tuple[str, str], int],
    sites_by_id: dict[str, dict[str, Any]],
    auth_users: list[dict[str, Any]] | None = None,
) -> None:
    """Compare l'ancien et le nouveau stock et notifie par WhatsApp les passages sous seuil ou en rupture."""
    by_site: dict[str, list[str]] = {}
    for item in new_stock:
        if not isinstance(item, dict):
            continue
        site_id = str(item.get("siteId", ""))
        article = str(item.get("article") or "").strip()
        if not site_id or not article:
            continue
        key = (site_id, article.lower())
        new_total = stock_total(item)
        old_total = old_snap.get(key)
        seuil = max(0, int(item.get("seuilMin") or 0))
        was_ok = old_total is None or old_total > max(seuil, 0)
        now_low = seuil > 0 and new_total <= seuil
        was_not_zero = old_total is None or old_total > 0
        now_zero = new_total == 0
        if (now_low and was_ok) or (now_zero and was_not_zero):
            if site_id not in by_site:
                by_site[site_id] = []
            status = "rupture" if now_zero else f"bas (seuil : {seuil})"
            by_site[site_id].append(f"{article} — stock {new_total}, {status}")
    _auth = auth_users or []
    for site_id, alerts in by_site.items():
        site = sites_by_id.get(site_id)
        if not site:
            continue
        nom = str(site.get("nom") or site.get("name") or site_id)
        msg = f"[Stock] {nom} — Alerte niveau bas :\n" + "\n".join(f"• {a}" for a in alerts)
        _whatsapp_notify_event_async(site, "alerte_stock", msg)
        if _auth:
            site_phones = set(_wa_phones_for_site(site, "alerte_stock"))
            for p in _wa_user_phones_for_event("alerte_stock", site_id, _auth, []):
                if p not in site_phones:
                    try:
                        threading.Thread(target=_whatsapp_send, args=(p, msg), daemon=True).start()
                    except Exception:
                        pass


def notify_qr_order_created_async(
    site: dict[str, Any],
    order: dict[str, Any],
    auth_users: list[dict[str, Any]] | None = None,
    work_shifts: list[dict[str, Any]] | None = None,
) -> None:
    """Alertes SMS / webhook / WhatsApp après commande cliente (QR). Ne bloque pas l'HTTP : thread daemon."""
    _auth_users = auth_users or []
    _work_shifts = work_shifts or []

    def run() -> None:
        """Envoie en arrière-plan les alertes webhook/SMS/WhatsApp pour une commande QR créée."""
        site_id = str(site.get("id", ""))
        alert_phone = _alert_phone_for_qr_orders(site)
        msg = _qr_order_alert_message(site, order)
        webhook_url = os.environ.get("GESTION_CAVE_QR_ALERT_WEBHOOK", "").strip()
        if webhook_url:
            try:
                _post_qr_alert_webhook(webhook_url, site, order, msg, alert_phone)
            except (OSError, HTTPError, URLError, ValueError) as ex:
                audit_log("qr_order_webhook_alert_failed", {"error": str(ex), "siteId": site_id, "orderId": order.get("id")})

        twilio_sid = os.environ.get("TWILIO_ACCOUNT_SID", "").strip()
        if twilio_sid and alert_phone:
            try:
                _twilio_send_sms(alert_phone, msg)
            except (OSError, HTTPError, URLError, ValueError) as ex:
                audit_log("qr_order_twilio_sms_failed", {"error": str(ex), "siteId": site_id, "orderId": order.get("id")})

        # WhatsApp — combine numéros site-level (waNotifyPhones) + par utilisateur (serveuses en service + gérants)
        _wa_seen: set[str] = set()
        _wa_targets: list[str] = []
        for p in _wa_phones_for_site(site, "commande_qr"):
            if p not in _wa_seen:
                _wa_seen.add(p)
                _wa_targets.append(p)
        for p in _wa_user_phones_for_event("commande_qr", site_id, _auth_users, _work_shifts):
            if p not in _wa_seen:
                _wa_seen.add(p)
                _wa_targets.append(p)
        for _wa_phone in _wa_targets:
            try:
                _whatsapp_send(_wa_phone, msg)
            except (OSError, HTTPError, URLError, ValueError) as ex:
                audit_log("wa_qr_order_failed", {"error": str(ex), "siteId": site_id, "orderId": order.get("id"), "to": _wa_phone})

    threading.Thread(target=run, daemon=True).start()



def _is_builtin_demo_state(payload: dict[str, Any]) -> bool:
    """Etat d'installation vierge (Mon Bar Chez Moi / Maquis Plateau)."""
    sites = payload.get("sites") if isinstance(payload, dict) else None
    if not isinstance(sites, list) or len(sites) != 2:
        return False
    rows = [s for s in sites if isinstance(s, dict)]
    if len(rows) != 2:
        return False
    ids = sorted(str(s.get("id", "")) for s in rows)
    names = {str(s.get("nom", "")) for s in rows}
    return ids == ["maquis-1", "maquis-2"] and {"Mon Bar Chez Moi", "Maquis Plateau"}.issubset(names)


def build_default_state() -> dict[str, Any]:
    """Construit l'état initial multi-site avec comptes par défaut (installation vierge)."""
    legacy = json.loads(json.dumps(DEFAULT_STATE))
    return {
        "auth": {
            "users": [
                {"username": "admin", "passwordHash": hash_password("admin123"), "role": "superadmin", "allowedSiteIds": ["maquis-1", "maquis-2"]},
                {"username": "tanoh", "passwordHash": hash_password("tanoh123"), "role": "superadmin", "allowedSiteIds": ["maquis-1", "maquis-2"]},
                {"username": "manager", "passwordHash": hash_password("manager123"), "role": "manager", "allowedSiteIds": ["maquis-1", "maquis-2"]},
                {"username": "serveuse", "passwordHash": hash_password("serveuse123"), "role": "serveuse", "allowedSiteIds": ["maquis-1"]},
            ],
        },
        "sites": [
            make_site("maquis-1", "Mon Bar Chez Moi", "Douala", "Cameroun", "", 500000, 5, "MBCM"),
            make_site("maquis-2", "Maquis Plateau", "Abidjan", "Côte d'Ivoire", "", 650000, 6, "MPLT"),
        ],
        "activeSiteId": "maquis-1",
        "ventes": [
            {**item, "siteId": item.get("siteId", "maquis-1")} for item in legacy["ventes"]
        ],
        "stock": [
            {**item, "siteId": item.get("siteId", "maquis-1")} for item in legacy["stock"]
        ],
        "commandes": [],
        "stockChecks": [],
        "dayBooks": [],
        "pdjWorkDateBySite": {},
        "purchaseOrders": [],
        "supplierPrices": [],
        "casiers": [],
        "casierMouvements": [],
        "creditRecoveries": [],
        "clientAvoirs": [],
        "loyaltyClients": [],
        "consignes": [],
        "categories": legacy.get("categories", DEFAULT_STATE["categories"]),
        "charges": [
            {**item, "siteId": item.get("siteId", "maquis-1")} for item in legacy["charges"]
        ],
        "staffAuditLog": [],
        "workShifts": [],
        "stockEntrees": [],
        "stockLosses": [],
        "qrVerifySecret": secrets.token_hex(32),
        "nextId": {
            **legacy["nextId"],
            "site": 3,
            "invoice": 1,
            "purchaseOrder": legacy.get("nextId", {}).get("purchaseOrder", 100),
            "stockEntree": legacy.get("nextId", {}).get("stockEntree", 100),
            "stockLoss": legacy.get("nextId", {}).get("stockLoss", 100),
            "auditEntry": legacy.get("nextId", {}).get("auditEntry", 0),
            "casier": legacy.get("nextId", {}).get("casier", 1),
            "casierMouvement": legacy.get("nextId", {}).get("casierMouvement", 1),
            "consigne": legacy.get("nextId", {}).get("consigne", 0),
            "workShift": legacy.get("nextId", {}).get("workShift", 100),
        },
    }


def migrate_state(payload: dict[str, Any]) -> dict[str, Any]:
    """Fait évoluer un état persisté vers le schéma courant (versions successives, multi-site, etc.)."""
    default = build_default_state()
    if not payload.get("qrVerifySecret"):
        payload["qrVerifySecret"] = secrets.token_hex(32)
    meta = payload.setdefault("_meta", {})
    schema_version = int(meta.get("schemaVersion") or 1)
    if schema_version < 2:
        for user in payload.get("auth", {}).get("users", []):
            if str(user.get("role", "")) == "admin":
                user["role"] = "superadmin"
        if not any(str(u.get("role", "")) == "superadmin" for u in payload.get("auth", {}).get("users", [])):
            all_ids = [s["id"] for s in payload.get("sites", []) if s.get("id")]
            for user in payload.get("auth", {}).get("users", []):
                if str(user.get("role", "")) == "manager":
                    user["role"] = "superadmin"
                    if all_ids:
                        user["allowedSiteIds"] = list(all_ids)
                    break
        meta["schemaVersion"] = 2

    # Étape 1 — migration de l'ancien format mono-site vers le multi-site
    if "sites" not in payload or "activeSiteId" not in payload:
        params = payload.get("params", DEFAULT_STATE.get("params", {}))
        site_id = "maquis-1"
        old_auth = payload.get("auth", {})
        users = [
            {"username": old_auth.get("username", "manager"), "passwordHash": old_auth.get("passwordHash", hash_password("manager123")), "role": "manager", "allowedSiteIds": [site_id]},
            {"username": "serveuse", "passwordHash": hash_password("serveuse123"), "role": "serveuse", "allowedSiteIds": [site_id]},
        ]
        return {
            "auth": {"users": users},
            "sites": [make_site(site_id, params.get("nom", "Mon Bar Chez Moi"), params.get("ville", "Douala"), params.get("pays", "Cameroun"), params.get("gerant", ""), params.get("objectifCA", 500000), params.get("seuilStock", 5), "MBCM")],
            "activeSiteId": site_id,
            "ventes": [{**item, "siteId": item.get("siteId", site_id)} for item in payload.get("ventes", default["ventes"])],
            "stock": [{**item, "siteId": item.get("siteId", site_id)} for item in payload.get("stock", default["stock"])],
            "commandes": [{**item, "siteId": item.get("siteId", site_id)} for item in payload.get("commandes", [])],
            "stockChecks": [{**item, "siteId": item.get("siteId", site_id)} for item in payload.get("stockChecks", [])],
            "creditRecoveries": [{**item, "siteId": item.get("siteId", site_id)} for item in payload.get("creditRecoveries", [])],
            "clientAvoirs": [{**item, "siteId": item.get("siteId", site_id)} for item in payload.get("clientAvoirs", [])],
            "loyaltyClients": [{**item, "siteId": item.get("siteId", site_id)} for item in payload.get("loyaltyClients", [])],
            "serviceRelay": [{**item, "siteId": item.get("siteId", site_id)} for item in payload.get("serviceRelay", [])],
            "consignes": [{**item, "siteId": item.get("siteId", site_id)} for item in payload.get("consignes", [])],
            "categories": payload.get("categories", default["categories"]),
            "charges": [{**item, "siteId": item.get("siteId", site_id)} for item in payload.get("charges", default["charges"])],
            "dayBooks": [{**item, "siteId": item.get("siteId", site_id)} for item in payload.get("dayBooks", [])],
            "purchaseOrders": [{**item, "siteId": item.get("siteId", site_id)} for item in payload.get("purchaseOrders", [])],
            "supplierPrices": [{**item, "siteId": item.get("siteId", site_id)} for item in payload.get("supplierPrices", [])],
            "casiers": [{**item, "siteId": item.get("siteId", site_id)} for item in payload.get("casiers", [])],
            "casierMouvements": [{**item, "siteId": item.get("siteId", site_id)} for item in payload.get("casierMouvements", [])],
            "staffAuditLog": payload.get("staffAuditLog", []),
            "stockEntrees": [{**item, "siteId": item.get("siteId", site_id)} for item in payload.get("stockEntrees", [])],
            "stockLosses": [{**item, "siteId": item.get("siteId", site_id)} for item in payload.get("stockLosses", [])],
            "nextId": {**default["nextId"], **payload.get("nextId", {})},
        }

    # Étape 2 — migration de l'ancien format auth managerUsername/serveuseUsername vers la liste users
    auth = payload.get("auth", {})
    if "users" not in auth:
        all_site_ids = [s["id"] for s in payload.get("sites", [])]
        serveuse_site_ids = auth.get("serveuseSiteIds", all_site_ids[:1])
        users = [
            {"username": auth.get("managerUsername", "manager"), "passwordHash": auth.get("managerPasswordHash", hash_password("manager123")), "role": "manager", "allowedSiteIds": all_site_ids},
            {"username": auth.get("serveuseUsername", "serveuse"), "passwordHash": auth.get("serveusePasswordHash", hash_password("serveuse123")), "role": "serveuse", "allowedSiteIds": serveuse_site_ids},
        ]
        payload["auth"] = {"users": users}

    if not isinstance(payload.get("workShifts"), list):
        payload["workShifts"] = []
    nxt = payload.setdefault("nextId", {})
    if nxt.get("workShift") is None:
        nxt["workShift"] = 100

    return payload


VALID_USER_ROLES = ("superadmin", "admin", "manager", "serveuse")
# Champs licence SaaS (portail) — propriété serveur, jamais acceptés du client
LICENSE_USER_FIELDS = (
    "licenseId",
    "licenseDeploymentId",
    "licenseExpires",
    "licenseSitesMax",
    "licenseCustomer",
    "licenseToken",
    "licenseBootstrap",
)


def _user_planning_permanent(incoming: dict[str, Any] | None, existing: dict[str, Any] | None = None) -> bool:
    """Choix planning : permanent (tous les jours) ou en rotation. Absent = valeur déjà en base."""
    if isinstance(incoming, dict) and "planningPermanent" in incoming:
        return bool(incoming.get("planningPermanent"))
    if isinstance(existing, dict):
        return bool(existing.get("planningPermanent"))
    return False


def _preserve_user_license_fields(existing: dict[str, Any], entry: dict[str, Any]) -> dict[str, Any]:
    """Recopie les champs licence depuis le compte existant (ignore le payload client)."""
    out = dict(entry)
    for key in LICENSE_USER_FIELDS:
        if key in existing and existing.get(key) is not None:
            out[key] = existing.get(key)
    return out

# Listes filtrees par maquis (siteId). Les lignes sans siteId ne sont pas supprimees lors d'une purge (donnees ambiguës anciennes migrations).
_SITE_SCOPED_ROW_KEYS: tuple[str, ...] = (
    "ventes",
    "stock",
    "commandes",
    "stockChecks",
    "stockEntrees",
    "stockLosses",
    "dayBooks",
    "purchaseOrders",
    "supplierPrices",
    "casiers",
    "casierMouvements",
    "creditRecoveries",
    "clientAvoirs",
    "loyaltyClients",
    "consignes",
    "charges",
    "staffAuditLog",
    "workShifts",
    "serviceRelay",
)


def _valid_work_date(s: str) -> bool:
    """Vrai si la chaîne respecte le format date AAAA-MM-JJ."""
    return bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(s or "").strip()))


def _valid_work_time(s: str) -> bool:
    """Vrai si la chaîne respecte le format heure HH:MM."""
    return bool(re.fullmatch(r"\d{2}:\d{2}", str(s or "").strip()))


def filter_work_shifts_for_session(
    rows: list[Any],
    session: dict[str, Any],
    site_ids: list[str],
    allowed: set[str],
) -> list[Any]:
    """Serveuse : uniquement ses créneaux. Gérant / admin : équipe des maquis autorisés."""
    role = str(session.get("role", "")).strip().lower()
    un_key = str(session.get("username", "")).strip().casefold()
    out: list[Any] = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        es = row_effective_site_id(r, site_ids, allowed)
        if es is None or es not in allowed:
            continue
        if role == "serveuse":
            if str(r.get("username", "")).strip().casefold() != un_key:
                continue
        out.append(r)
    return json.loads(json.dumps(out))


def session_can_manage_team_schedule(session: dict[str, Any] | None) -> bool:
    """Vrai si la session a le droit de modifier le planning d'équipe."""
    if not session:
        return False
    role = str(session.get("role", "")).strip().lower()
    if role in ("superadmin", "admin", "manager"):
        return True
    return str(session.get("username", "")).strip().lower() in ("admin", "tanoh")


def validate_work_shift_row(
    row: dict[str, Any],
    session: dict[str, Any],
    auth_users: list[dict[str, Any]],
    site_ids: list[str],
    allowed: set[str],
) -> None:
    """Valide un créneau de planning (maquis, utilisateur, rôle, affectation, date/heures) ou lève ValueError."""
    sid = str(row.get("siteId", "")).strip()
    if sid not in allowed or sid not in site_ids:
        raise ValueError(f"Maquis non autorise pour ce creneau (siteId={sid or '?'}).")
    un = str(row.get("username", "")).strip()
    if not un:
        raise ValueError("Utilisateur obligatoire pour le creneau.")
    user = next(
        (u for u in auth_users if str(u.get("username", "")).strip().casefold() == un.casefold()),
        None,
    )
    if not user:
        raise ValueError(f"Utilisateur inconnu pour le planning : « {un} ».")
    u_role = str(user.get("role", "")).strip().lower()
    if u_role not in ("serveuse", "manager"):
        raise ValueError(f"Seules les serveuses et gerantes peuvent etre planifiees (compte « {un} » : {u_role}).")
    u_sites = {str(x) for x in (user.get("allowedSiteIds") or []) if str(x) in site_ids}
    if sid not in u_sites:
        raise ValueError(f"« {un} » n'est pas affecté au maquis {sid}. Cochez ce maquis dans Paramètres → Accès.")
    sess_role = str(session.get("role", "")).strip().lower()
    if sess_role == "manager" and u_role not in ("serveuse", "manager"):
        raise ValueError("Modification non autorisee.")
    if not _valid_work_date(str(row.get("date", ""))):
        raise ValueError("Date invalide (AAAA-MM-JJ).")
    if not _valid_work_time(str(row.get("startTime", ""))) or not _valid_work_time(str(row.get("endTime", ""))):
        raise ValueError("Heures invalides (HH:MM).")


def _work_shift_username_is_staff(row: dict[str, Any], auth_users: list[dict[str, Any]]) -> bool:
    """Vrai si le créneau vise une serveuse ou une gérante encore affectée à ce maquis."""
    if not isinstance(row, dict):
        return False
    username = str(row.get("username") or "").strip().lower()
    site_id = str(row.get("siteId") or "").strip()
    if not username or not site_id:
        return False
    for user in auth_users or []:
        if not isinstance(user, dict):
            continue
        if str(user.get("username") or "").strip().lower() != username:
            continue
        role = str(user.get("role") or "").strip().lower()
        if role not in ("serveuse", "manager"):
            return False
        return site_id in {str(x) for x in (user.get("allowedSiteIds") or [])}
    return False


def merge_work_shifts_scoped(
    current: list[Any],
    incoming: list[Any],
    session: dict[str, Any],
    allowed: set[str],
    site_ids: list[str],
    auth_users: list[dict[str, Any]],
    *,
    snapshot: bool = False,
) -> list[Any]:
    """Valide les nouveaux créneaux puis fusionne le planning dans le périmètre autorisé de la session."""
    if not session_can_manage_team_schedule(session):
        raise ValueError("Modification du planning non autorisee.")
    if not isinstance(incoming, list):
        raise ValueError("Liste de creneaux invalide.")
    # Identifie les IDs deja presents dans le perimetre courant (re-envoi sans modification).
    def _in_scope(r: Any) -> bool:
        """Vrai si le site effectif de la ligne fait partie des maquis autorisés."""
        if not isinstance(r, dict):
            return False
        es = row_effective_site_id(r, site_ids, allowed)
        return es is not None and es in allowed
    existing_ids = {str(r.get("id")) for r in (current or []) if isinstance(r, dict) and r.get("id") is not None and _in_scope(r)}
    for row in incoming:
        if isinstance(row, dict):
            row_id = str(row.get("id", ""))
            if row_id not in existing_ids:
                validate_work_shift_row(row, session, auth_users, site_ids, allowed)
            else:
                sid = str(row.get("siteId", "")).strip()
                if sid not in allowed or sid not in {str(x) for x in site_ids}:
                    raise ValueError("Maquis non autorise pour ce creneau.")
                if not str(row.get("username", "")).strip():
                    raise ValueError("Utilisateur obligatoire pour le creneau.")
    merged = merge_work_shifts_rows(current, incoming, allowed, site_ids, snapshot=snapshot)
    # Une personne retirée des accès ne doit pas rester dans le planning.
    return [row for row in merged if not _in_scope(row) or _work_shift_username_is_staff(row, auth_users)]


def merge_work_shifts_rows(
    current: list[Any],
    incoming: list[Any],
    allowed: set[str],
    site_ids: list[str],
    *,
    snapshot: bool = False,
) -> list[dict[str, Any]]:
    """Fusion planning : upsert par defaut ; snapshot = remplacement dans le perimetre autorise."""
    if snapshot:
        current_list = [r for r in (current or []) if isinstance(r, dict) and r.get("id") is not None]
        incoming_list = [r for r in (incoming or []) if isinstance(r, dict) and r.get("id") is not None]

        def in_allowed_scope(row: dict[str, Any]) -> bool:
            """Vrai si le site effectif de la ligne fait partie des maquis autorisés."""
            es = row_effective_site_id(row, site_ids, allowed)
            return es is not None and es in allowed

        incoming_for_scope = [r for r in incoming_list if in_allowed_scope(r)]
        kept = [r for r in current_list if not in_allowed_scope(r)]
        kept.extend(incoming_for_scope)
        return kept
    by_id: dict[str, dict[str, Any]] = {}
    for r in current or []:
        if isinstance(r, dict) and r.get("id") is not None:
            by_id[str(r["id"])] = r
    for row in incoming or []:
        if isinstance(row, dict) and row.get("id") is not None:
            by_id[str(row["id"])] = row
    return list(by_id.values())


def _zero_stock_row_quantities(row: dict[str, Any]) -> None:
    """Conserve ligne catalogue stock ; positions et historique mouvemente a zero."""
    row["init"] = 0
    row["entrees"] = 0
    row["sorties"] = 0
    row["frigo"] = 0
    row["reserve"] = 0
    row.pop("lastReapproAt", None)
    row.pop("lastReapproBy", None)


def _safe_backup_filename(name_raw: str) -> str:
    """Valide et nettoie un nom de fichier de sauvegarde contre la traversée de répertoire."""
    name = Path(name_raw).name.strip()
    if not name or "/" in name or "\\" in name or ".." in name:
        raise ValueError("Nom de fichier invalide.")
    resolved_dir = BACKUP_DIR.resolve()
    target = (BACKUP_DIR / name).resolve()
    if target.parent != resolved_dir:
        raise ValueError("Chemin refuse.")
    return name


def load_backup_state_payload(backup_filename: str) -> dict[str, Any]:
    """Charge et migre un etat complet depuis backups/ (snapshot JSON ou copie SQLite)."""
    name = _safe_backup_filename(backup_filename)
    path = BACKUP_DIR / name
    if not path.is_file():
        raise ValueError("Fichier de sauvegarde introuvable.")
    if re.fullmatch(r"data-\d{8}-\d{6}(-manuel)?\.json", name) or name.endswith(".json"):
        return migrate_state(json.loads(path.read_text(encoding="utf-8")))
    if re.fullmatch(r"app-\d{8}-\d{6}(-manuel)?\.sqlite3", name):
        conn = sqlite3.connect(str(path))
        try:
            row = conn.execute("SELECT v FROM kv WHERE k = ?", ("state",)).fetchone()
        finally:
            conn.close()
        if not row or not row[0]:
            raise ValueError("Sauvegarde SQLite sans etat.")
        return migrate_state(json.loads(row[0]))
    raise ValueError("Formats acceptes : fichier .json ou app-AAAAMMJJ-HHMMSS.sqlite3 (ou -manuel).")


def compute_global_superadmin(
    username: str,
    role: str,
    allowed_site_ids: list[str] | None,
    all_site_ids: list[str] | None,
) -> bool:
    """Compte « racine » : admin / tanoh, ou superadmin couvrant tous les maquis connus."""
    un = str(username or "").strip().lower()
    if un in ("admin", "tanoh"):
        return True
    if str(role or "") != "superadmin":
        return False
    if not all_site_ids:
        return True
    a_set = {str(x) for x in all_site_ids if x is not None and str(x)}
    if not a_set:
        return True
    u_set = {str(x) for x in (allowed_site_ids or []) if str(x) in a_set}
    return a_set.issubset(u_set)


def session_is_superadmin(session: dict[str, Any] | None, *, all_site_ids: list[str] | None = None) -> bool:
    """Superadmin global : acces multi-maquis complet (sauvegardes, liste des sites, PUT etat non scope)."""
    if session is None:
        return True
    if session.get("globalSuperadmin") is True:
        return True
    if session.get("globalSuperadmin") is False:
        return False
    if all_site_ids is not None:
        return compute_global_superadmin(
            str(session.get("username", "")),
            str(session.get("role", "")),
            list(session.get("allowedSiteIds") or []),
            all_site_ids,
        )
    un = str(session.get("username", "")).strip().lower()
    if un in ("admin", "tanoh"):
        return True
    return str(session.get("role", "")) == "superadmin"


def session_allowed_sites(session: dict[str, Any], site_ids: list[str]) -> set[str]:
    """Intersecte les maquis déclarés sur la session avec les maquis réellement connus."""
    sid_set = set(site_ids)
    return {str(s) for s in (session.get("allowedSiteIds") or []) if str(s) in sid_set}


def session_can_manage_maquis_backups(
    session: dict[str, Any] | None,
    *,
    all_site_ids: list[str] | None = None,
) -> bool:
    """Superadmin global ou admin / superadmin scopé sur au moins un maquis."""
    if not session:
        return False
    un = str(session.get("username", "")).strip().lower()
    if un in ("admin", "tanoh"):
        return True
    if session_is_superadmin(session, all_site_ids=all_site_ids):
        return True
    role = str(session.get("role", "")).strip().lower()
    if role not in ("superadmin", "admin", "manager"):
        return False
    if all_site_ids is not None:
        return bool(session_allowed_sites(session, all_site_ids))
    return bool(session.get("allowedSiteIds"))


def resolve_backup_session(session: dict[str, Any], store: "StateStore") -> dict[str, Any]:
    """Réaligne rôle et maquis autorisés depuis auth.users (cookie de session parfois obsolète)."""
    out = dict(session)
    un = str(session.get("username", "")).strip()
    if not un:
        return out
    with store._lock:
        all_ids = [str(s["id"]) for s in store._state.get("sites", []) if s.get("id")]
        un_key = un.casefold()
        user = next(
            (
                u
                for u in store._state.get("auth", {}).get("users", [])
                if str(u.get("username", "")).strip().casefold() == un_key
            ),
            None,
        )
    if not user:
        return out
    role = str(user.get("role", out.get("role", "")))
    if un.lower() in ("admin", "tanoh"):
        role = "superadmin"
        allowed = list(all_ids)
    elif role == "superadmin":
        allowed = [
            str(sid)
            for sid in user.get("allowedSiteIds", all_ids)
            if str(sid) in all_ids
        ] or (all_ids[:1] if all_ids else [])
    else:
        allowed = [
            str(sid)
            for sid in user.get("allowedSiteIds", all_ids)
            if str(sid) in all_ids
        ] or (all_ids[:1] if all_ids else [])
    out["role"] = role
    out["allowedSiteIds"] = allowed
    out["globalSuperadmin"] = compute_global_superadmin(un, role, allowed, all_ids)
    return out


def session_site_id_allowed_for_backup(
    session: dict[str, Any],
    site_id: str,
    all_site_ids: list[str],
) -> bool:
    """Vrai si la session peut accéder à la sauvegarde de ce maquis précis."""
    sid = str(site_id or "").strip()
    if not sid or sid not in {str(x) for x in all_site_ids if x}:
        return False
    un = str(session.get("username", "")).strip().lower()
    if un in ("admin", "tanoh"):
        return True
    if session_is_superadmin(session, all_site_ids=all_site_ids):
        return True
    return sid in session_allowed_sites(session, all_site_ids)


def site_backup_filename_matches_site(filename: str, site_id: str) -> bool:
    """True si le fichier site-…-{id}-….json correspond au maquis donné."""
    name = str(filename or "").lower()
    if not name.startswith("site-"):
        return False
    safe_sid = re.sub(r"[^a-zA-Z0-9_-]", "_", str(site_id or "").strip())
    if not safe_sid:
        return False
    return f"-{safe_sid}-" in name


def row_effective_site_id(row: dict[str, Any], site_ids: list[str], allowed: set[str]) -> str | None:
    """Détermine le siteId effectif d'une ligne, en déduisant le site unique autorisé si absent."""
    site_set = {str(x) for x in site_ids}
    raw = row.get("siteId")
    sid_s = str(raw) if raw is not None and raw != "" else ""
    if sid_s in site_set:
        return sid_s
    if (raw is None or raw == "") and len(allowed) == 1:
        return next(iter(allowed))
    return None


def _order_status_finalized(status: Any) -> bool:
    """Vrai si le statut de commande est terminal (payée ou annulée)."""
    s = str(status or "").strip().lower()
    return s in ("paye", "payé", "annule", "annulé")


def _order_payment_fingerprint(order: dict[str, Any]) -> str:
    """Empreinte de contenu (jour+client+table+lignes) pour détecter les doublons de commande."""
    client = str(order.get("client") or "").strip().lower()
    table = str(order.get("table") or order.get("client") or "").strip().lower()
    day = str(order.get("date") or "")[:10]
    lines = sorted(
        f"{str(l.get('article', '')).strip()}|{int(l.get('qty') or 0)}|{float(l.get('prix') or 0)}"
        for l in (order.get("lignes") or [])
        if isinstance(l, dict)
    )
    return f"{day}|{client}|{table}|{';'.join(lines)}"


def _order_create_fingerprint(order: dict[str, Any]) -> str:
    """Empreinte de déduplication à la création (clientRequestId en priorité, sinon contenu+mode+serveur)."""
    crid = str(order.get("clientRequestId") or "").strip()
    if crid:
        return f"crid|{crid}"
    mode = str(order.get("saisieMode") or order.get("source") or "").strip().lower()
    srv = str(order.get("server") or order.get("serveur") or "").strip().lower()
    return f"{_order_payment_fingerprint(order)}|{mode}|{srv}"


def _stock_check_manager_confirmed(check: dict[str, Any]) -> bool:
    """Vrai si la clôture stock n'a pas besoin (ou a déjà reçu) la confirmation du gérant."""
    if check.get("managerConfirmedAt"):
        return True
    role = str(check.get("closedByRole") or "").strip().lower()
    if not role:
        return True
    return role != "serveuse"


def sanitize_stock_checks_for_session(
    incoming: list[Any],
    session: dict[str, Any],
) -> list[Any]:
    """Serveuse : clôture sans validation gérante ; pas de confirmation usurpée."""
    role = str(session.get("role", "")).strip().lower()
    un = str(session.get("username", "")).strip()
    out: list[Any] = []
    for row in incoming or []:
        if not isinstance(row, dict):
            continue
        sc = json.loads(json.dumps(row))
        if role == "serveuse":
            sc["closedBy"] = un
            sc["closedByRole"] = "serveuse"
            sc.pop("managerConfirmedAt", None)
            sc.pop("managerConfirmedBy", None)
        elif role in ("manager", "admin", "superadmin") and sc.get("date"):
            if not sc.get("managerConfirmedAt") and _stock_check_manager_confirmed(sc):
                sc["managerConfirmedAt"] = sc.get("createdAt") or time.strftime(
                    "%Y-%m-%dT%H:%M:%SZ", time.gmtime()
                )
                sc["managerConfirmedBy"] = sc.get("managerConfirmedBy") or un
        out.append(sc)
    return out


def validate_serveuse_pdj_payload(session: dict[str, Any], payload: dict[str, Any]) -> None:
    """Filtre côté serveuse les champs PDJ/caisse réservés au gérant (mutation en place du payload)."""
    role = str(session.get("role", "")).strip().lower()
    if role != "serveuse":
        return
    if "pdjWorkDateBySite" in payload:
        payload.pop("pdjWorkDateBySite", None)  # ignorer silencieusement pour les serveuses
    if "dayBooks" in payload:
        # Retirer silencieusement les dayBooks avec openingCashRecorded pour les serveuses
        # (le gérant a déjà enregistré l'ouverture ; la serveuse ne peut pas la modifier)
        filtered = [b for b in (payload.get("dayBooks") or []) if not (isinstance(b, dict) and b.get("openingCashRecorded") is True)]
        if filtered:
            payload["dayBooks"] = filtered
        else:
            payload.pop("dayBooks", None)


def dedupe_commandes_list(
    commandes: list[Any],
    ventes: list[Any] | None = None,
) -> list[dict[str, Any]]:
    """Supprime doublons id ou empreinte sur commandes actives (reseau / double PUT)."""
    rows = [r for r in (commandes or []) if isinstance(r, dict) and r.get("id") is not None]
    if not rows:
        return []

    finalized_ids: set[int] = set()
    for v in ventes or []:
        if not isinstance(v, dict):
            continue
        sid = v.get("sourceOrderId")
        if sid is None or sid == "":
            continue
        try:
            finalized_ids.add(int(sid))
        except (TypeError, ValueError):
            continue

    by_id: dict[int, dict[str, Any]] = {}
    for o in rows:
        try:
            oid = int(o["id"])
        except (TypeError, ValueError):
            continue
        prev = by_id.get(oid)
        if not prev or str(o.get("createdAt") or o.get("date") or "") >= str(
            prev.get("createdAt") or prev.get("date") or ""
        ):
            by_id[oid] = o
    list_unique = list(by_id.values())

    def is_active(o: dict[str, Any]) -> bool:
        """Vrai si la commande n'est ni encaissée/finalisée ni déjà soldée par une vente."""
        try:
            oid = int(o.get("id"))
        except (TypeError, ValueError):
            return False
        if oid in finalized_ids:
            return False
        if _order_status_finalized(o.get("status")):
            return False
        return True

    fp_seen: dict[str, int] = {}
    drop: set[int] = set()
    for o in sorted(
        list_unique,
        key=lambda x: str(x.get("createdAt") or x.get("date") or ""),
        reverse=True,
    ):
        if not is_active(o):
            continue
        fp = _order_create_fingerprint(o)
        try:
            oid = int(o["id"])
        except (TypeError, ValueError):
            continue
        if fp in fp_seen:
            drop.add(oid)
        else:
            fp_seen[fp] = oid

    return [o for o in list_unique if int(o["id"]) not in drop]


def merge_ventes_scoped(
    current: list[Any],
    incoming: list[Any],
    allowed: set[str],
    site_ids: list[str],
) -> list[dict[str, Any]]:
    """Fusionne les ventes par id. Une facture absente du payload reste en base.

    Un téléphone ancien, qui envoie sa liste sans les ventes des autres, ne peut
    plus les effacer. La suppression passe par un tombstone ``_deleted``.
    """
    return merge_scoped_rows(current, incoming, allowed, site_ids)


def merge_commandes_scoped(
    current: list[Any],
    incoming: list[Any],
    allowed: set[str],
    site_ids: list[str],
    ventes: list[Any] | None = None,
) -> list[dict[str, Any]]:
    """Remplace les commandes du perimetre autorise : absentes du payload = retirees (encaissement)."""
    current_list = [r for r in (current or []) if isinstance(r, dict) and r.get("id") is not None]
    incoming_list = [r for r in (incoming or []) if isinstance(r, dict) and r.get("id") is not None]

    def in_allowed_scope(row: dict[str, Any]) -> bool:
        """Vrai si le site effectif de la ligne fait partie des maquis autorisés."""
        es = row_effective_site_id(row, site_ids, allowed)
        return es is not None and es in allowed

    incoming_for_scope = [r for r in incoming_list if in_allowed_scope(r)]
    kept = [r for r in current_list if not in_allowed_scope(r)]
    kept.extend(incoming_for_scope)
    return dedupe_commandes_list(kept, ventes)



def merge_service_relay_serveuse(
    current: list[Any],
    incoming: list[Any],
    session: dict[str, Any],
    allowed: set[str],
    site_ids: list[str],
) -> list[Any]:
    """Serveuse : ajouter uniquement sa propre demande en attente (status=pending)."""
    canon = str(session.get("username", "")).strip()
    key = canon.casefold()
    kept = [copy.deepcopy(r) for r in (current or []) if isinstance(r, dict)]

    def in_scope(row: dict[str, Any]) -> bool:
        """Vrai si le site effectif de la ligne fait partie des maquis autorisés."""
        es = row_effective_site_id(row, site_ids, allowed)
        return es is not None and es in allowed

    for row in incoming or []:
        if not isinstance(row, dict) or not in_scope(row):
            continue
        if str(row.get("username", "")).strip().casefold() != key:
            continue
        st = str(row.get("status") or "pending").strip().lower()
        if st != "pending":
            continue
        site_id = str(row.get("siteId") or "")
        day = str(row.get("date") or "")[:10]
        kept = [
            r for r in kept
            if not (
                isinstance(r, dict)
                and str(r.get("username", "")).strip().casefold() == key
                and str(r.get("siteId") or "") == site_id
                and str(r.get("date") or "")[:10] == day
                and str(r.get("status") or "approved").strip().lower() == "pending"
            )
        ]
        kept.append({
            **row,
            "username": canon,
            "status": "pending",
            "requestedAt": row.get("requestedAt") or row.get("takenAt") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        })
    return kept

def merge_scoped_rows(
    current: list[dict[str, Any]],
    incoming: list[Any],
    allowed: set[str],
    site_ids: list[str],
) -> list[dict[str, Any]]:
    """Upsert partiel et sûr : une ligne de `current` absente de `incoming` est
    conservée (permet d'envoyer un delta sans perdre le reste). Pour supprimer
    réellement une ligne, le client doit envoyer un tombstone explicite
    {"id": X, "siteId": ..., "_deleted": true} — sinon la ligne réapparaît à
    la prochaine synchronisation (bug constaté avec la suppression de
    commandes fournisseur : un tableau juste « réduit » ne supprime rien)."""
    current_list = [r for r in (current or []) if isinstance(r, dict) and r.get("id") is not None]
    incoming_list = [r for r in (incoming or []) if isinstance(r, dict) and r.get("id") is not None]

    def row_id_norm(row: dict[str, Any]) -> str:
        """Normalise l'id de ligne en chaîne pour comparaison stable."""
        return str(row.get("id"))

    def in_allowed_scope(row: dict[str, Any]) -> bool:
        """Vrai si le site effectif de la ligne fait partie des maquis autorisés."""
        es = row_effective_site_id(row, site_ids, allowed)
        return es is not None and es in allowed

    incoming_for_scope = [r for r in incoming_list if in_allowed_scope(r)]
    deleted_ids = {row_id_norm(r) for r in incoming_for_scope if r.get("_deleted")}
    upsert_for_scope = [r for r in incoming_for_scope if not r.get("_deleted")]
    incoming_ids = {row_id_norm(r) for r in upsert_for_scope} | deleted_ids
    kept: list[dict[str, Any]] = []
    for r in current_list:
        if not in_allowed_scope(r):
            kept.append(r)
            continue
        if row_id_norm(r) in incoming_ids:
            continue
        kept.append(r)
    kept.extend(upsert_for_scope)
    return kept


STOCK_QTY_FIELDS = ("init", "entrees", "sorties", "frigo", "reserve")


def _stock_qty(row: dict[str, Any], key: str) -> int:
    """Quantité entière >= 0 d'un champ de stock."""
    try:
        return max(0, int(round(float(row.get(key) or 0))))
    except (TypeError, ValueError):
        return 0


def _stock_physical(row: dict[str, Any] | None) -> int:
    """Bouteilles au frigo et en réserve."""
    if not row:
        return 0
    return _stock_qty(row, "frigo") + _stock_qty(row, "reserve")


def _qty_change_is_balanced(prev: dict[str, Any], merged: dict[str, Any]) -> bool:
    """Une vente, un achat ou un écart compté conservent le stock. Un chiffre isolé, non."""
    d_phys = _stock_physical(merged) - _stock_physical(prev)
    d_sorties = _stock_qty(merged, "sorties") - _stock_qty(prev, "sorties")
    d_entrees = _stock_qty(merged, "entrees") - _stock_qty(prev, "entrees")
    d_init = _stock_qty(merged, "init") - _stock_qty(prev, "init")
    imbalance = d_phys + d_sorties - d_entrees - d_init
    if imbalance == 0:
        return True
    # Vente plus grosse que le stock restant : le physique est bloqué à zéro.
    prev_phys = _stock_physical(prev)
    return (
        _stock_physical(merged) == 0
        and d_entrees == 0
        and d_init == 0
        and d_sorties > prev_phys
        and imbalance == d_sorties - prev_phys
    )


def _restore_stock_qty(prev: dict[str, Any], merged: dict[str, Any]) -> dict[str, Any]:
    """Garde les quantités serveur et le reste de la ligne fusionnée."""
    restored = dict(merged)
    for key in STOCK_QTY_FIELDS:
        restored[key] = prev.get(key, 0)
    return restored


def _merge_stock_row(existing: dict[str, Any] | None, incoming: dict[str, Any]) -> dict[str, Any]:
    """Fusionne une ligne stock.

    Les quantités déjà en base ne viennent pas du téléphone.
    Seuls une nouvelle vente, un achat ou une perte les font bouger, côté serveur.
    `_stockQtyAbsolute` force les quantités du client (purge, import, saisie catalogue).
    """
    cleaned = {
        k: v
        for k, v in incoming.items()
        if k not in ("_stockBase", "_stockQtyAbsolute", "_deleted")
    }
    if existing is None or incoming.get("_stockQtyAbsolute"):
        return cleaned
    merged = dict(existing)
    merged.pop("_stockBase", None)
    merged.pop("_stockQtyAbsolute", None)
    for key, value in cleaned.items():
        if key not in STOCK_QTY_FIELDS:
            merged[key] = value
    # Les quantités viennent des ventes et des achats, pas du chiffre envoyé
    # par le téléphone (rechargé ou non). On accepte seulement un déplacement
    # frigo ↔ réserve qui ne change pas le total.
    if "frigo" in cleaned and "reserve" in cleaned:
        client_phys = _stock_qty(cleaned, "frigo") + _stock_qty(cleaned, "reserve")
        server_phys = _stock_physical(existing)
        if client_phys == server_phys:
            merged["frigo"] = _stock_qty(cleaned, "frigo")
            merged["reserve"] = _stock_qty(cleaned, "reserve")
    return merged


def session_may_set_stock_qty_absolute(session: dict[str, Any] | None) -> bool:
    """Seuls gérant / admin / superadmin peuvent forcer des quantités stock absolues."""
    role = str((session or {}).get("role", "")).strip().lower()
    return role in ("manager", "admin", "superadmin")


def merge_stock_rows(
    current: list[dict[str, Any]],
    incoming: list[Any],
    allowed: set[str],
    site_ids: list[str],
    *,
    allow_absolute: bool = False,
) -> list[dict[str, Any]]:
    """Comme merge_scoped_rows, mais les quantités stock sont fusionnées par delta."""
    current_list = [r for r in (current or []) if isinstance(r, dict) and r.get("id") is not None]
    incoming_list = [r for r in (incoming or []) if isinstance(r, dict) and r.get("id") is not None]

    def row_id_norm(row: dict[str, Any]) -> str:
        return str(row.get("id"))

    def in_allowed_scope(row: dict[str, Any]) -> bool:
        es = row_effective_site_id(row, site_ids, allowed)
        return es is not None and es in allowed

    incoming_for_scope = [r for r in incoming_list if in_allowed_scope(r)]
    deleted_ids = {row_id_norm(r) for r in incoming_for_scope if r.get("_deleted")}
    upsert_for_scope = [r for r in incoming_for_scope if not r.get("_deleted")]
    incoming_ids = {row_id_norm(r) for r in upsert_for_scope} | deleted_ids
    existing_by_id = {row_id_norm(r): r for r in current_list}
    incoming_by_id = {row_id_norm(r): r for r in upsert_for_scope}
    kept: list[dict[str, Any]] = []
    for r in current_list:
        if not in_allowed_scope(r):
            kept.append(r)
            continue
        if row_id_norm(r) in incoming_ids:
            continue
        kept.append(r)
    merged_rows: list[dict[str, Any]] = []
    for row in upsert_for_scope:
        prev = existing_by_id.get(row_id_norm(row))
        row_eff = row
        if not allow_absolute and row.get("_stockQtyAbsolute"):
            row_eff = {k: v for k, v in row.items() if k != "_stockQtyAbsolute"}
        merged = _merge_stock_row(prev, row_eff)
        if (
            prev is not None
            and not row_eff.get("_stockQtyAbsolute")
            and not _qty_change_is_balanced(prev, merged)
        ):
            merged = _restore_stock_qty(prev, merged)
        merged_rows.append(merged)
    # Une clôture ou un écran périmé ne doit pas remettre plusieurs stocks à zéro d'un coup.
    wiped = []
    for row in merged_rows:
        rid = row_id_norm(row)
        prev = existing_by_id.get(rid)
        incoming_row = incoming_by_id.get(rid) or {}
        abs_ok = allow_absolute and bool(incoming_row.get("_stockQtyAbsolute"))
        if abs_ok or prev is None:
            continue
        before = _stock_qty(prev, "frigo") + _stock_qty(prev, "reserve")
        after = _stock_qty(row, "frigo") + _stock_qty(row, "reserve")
        if before >= 5 and after == 0:
            wiped.append(rid)
    if len(wiped) >= 3:
        wiped_ids = set(wiped)
        restored: list[dict[str, Any]] = []
        for row in merged_rows:
            rid = row_id_norm(row)
            prev = existing_by_id.get(rid)
            if rid not in wiped_ids or prev is None:
                restored.append(row)
                continue
            kept_qty = dict(row)
            for key in STOCK_QTY_FIELDS:
                kept_qty[key] = prev.get(key, 0)
            restored.append(kept_qty)
        merged_rows = restored
    kept.extend(merged_rows)
    return kept


def _movement_bottles(row: dict[str, Any], kind: str) -> int:
    """Bouteilles d'une vente, d'une entrée ou d'une perte."""
    if row.get("_deleted"):
        return 0
    if kind == "vente" and row.get("noStock"):
        return 0
    qty = _stock_qty(row, "qty")
    if kind != "vente":
        return qty
    packs = []
    for key in ("formatQuantite", "packSize"):
        try:
            packs.append(int(round(float(row.get(key) or 0))))
        except (TypeError, ValueError):
            continue
    pack = max(packs) if packs else 1
    if pack < 1:
        pack = 1
    return qty * pack


def _movement_bottle_map(rows: list[Any] | None, kind: str) -> dict[str, tuple[str, str, int]]:
    """Id de ligne → (site, article, bouteilles), copié avant toute mutation."""
    out: dict[str, tuple[str, str, int]] = {}
    for row in rows or []:
        if not isinstance(row, dict) or row.get("id") is None:
            continue
        out[str(row.get("id"))] = (
            str(row.get("siteId") or ""),
            str(row.get("article") or "").strip().casefold(),
            _movement_bottles(row, kind),
        )
    return out


def _movement_deltas(
    before: dict[str, tuple[str, str, int]],
    after: dict[str, tuple[str, str, int]],
) -> dict[tuple[str, str], int]:
    """Écart de bouteilles par article. Positif = plus de mouvement qu'avant."""
    deltas: dict[tuple[str, str], int] = {}
    for row_id in set(before) | set(after):
        old = before.get(row_id)
        new = after.get(row_id)
        if old and new and (old[0], old[1]) == (new[0], new[1]):
            delta = new[2] - old[2]
            if delta:
                key = (new[0], new[1])
                deltas[key] = deltas.get(key, 0) + delta
            continue
        if old and old[2]:
            key = (old[0], old[1])
            deltas[key] = deltas.get(key, 0) - old[2]
        if new and new[2]:
            key = (new[0], new[1])
            deltas[key] = deltas.get(key, 0) + new[2]
    return deltas


def _find_stock_item(stock: list[Any], site_id: str, article_cf: str) -> dict[str, Any] | None:
    for item in stock or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("siteId") or "") != site_id:
            continue
        if str(item.get("article") or "").strip().casefold() == article_cf:
            return item
    return None


def _consume_stock_bottles(item: dict[str, Any], bottles: int) -> None:
    """Retire des bouteilles du frigo, puis de la réserve."""
    remaining = max(0, int(bottles))
    frigo = _stock_qty(item, "frigo")
    take = min(frigo, remaining)
    item["frigo"] = frigo - take
    remaining -= take
    if remaining > 0:
        item["reserve"] = max(0, _stock_qty(item, "reserve") - remaining)


def apply_stock_movement_deltas(
    stock: list[Any],
    deltas: dict[tuple[str, str], int],
    kind: str,
) -> None:
    """Applique l'écart de ventes, d'achats ou de pertes sur les lignes stock."""
    for (site_id, article_cf), delta in deltas.items():
        if not delta or not article_cf:
            continue
        item = _find_stock_item(stock, site_id, article_cf)
        if item is None:
            continue
        if kind == "entree":
            if delta > 0:
                item["entrees"] = _stock_qty(item, "entrees") + delta
                item["reserve"] = _stock_qty(item, "reserve") + delta
            else:
                removed = -delta
                item["entrees"] = max(0, _stock_qty(item, "entrees") - removed)
                item["reserve"] = max(0, _stock_qty(item, "reserve") - removed)
            continue
        if delta > 0:
            item["sorties"] = _stock_qty(item, "sorties") + delta
            _consume_stock_bottles(item, delta)
        else:
            restored = -delta
            item["sorties"] = max(0, _stock_qty(item, "sorties") - restored)
            item["reserve"] = _stock_qty(item, "reserve") + restored


def sync_stock_with_movements(state: dict[str, Any], before: dict[str, dict[str, tuple[str, str, int]]]) -> None:
    """Recalcule le stock à partir des ventes, achats et pertes ajoutés ou retirés."""
    stock = state.get("stock") or []
    if not isinstance(stock, list):
        return
    kinds = (
        ("stockEntrees", "entree"),
        ("ventes", "vente"),
        ("stockLosses", "perte"),
    )
    for key, kind in kinds:
        after = _movement_bottle_map(state.get(key), kind)
        deltas = _movement_deltas(before.get(key) or {}, after)
        apply_stock_movement_deltas(stock, deltas, kind)


def _physical_by_article(stock: list[Any] | None) -> dict[tuple[str, str], int]:
    """(site, article) → bouteilles réellement en stock."""
    return {
        (str(r.get("siteId") or ""), str(r.get("article") or "").strip().casefold()): _stock_physical(r)
        for r in stock or [] if isinstance(r, dict)
    }


def snapshot_before_put(state: dict[str, Any]) -> dict[str, Any]:
    """Photo du stock et des casiers avant fusion d'un PUT."""
    return {
        "physical": _physical_by_article(state.get("stock")),
        "loss_ids": {str(r.get("id")) for r in state.get("stockLosses") or [] if isinstance(r, dict)},
        "rows": {
            key: {str(r.get("id")): copy.deepcopy(r) for r in state.get(key) or [] if isinstance(r, dict)}
            for key in ("stock", "casiers", "casierMouvements")
        },
    }


def sync_casiers_after_put(
    state: dict[str, Any],
    before: dict[str, Any],
    mov_before: dict[str, dict[str, tuple[str, str, int]]],
    session: dict[str, Any],
    payload: dict[str, Any],
    put_delta: dict[str, bool],
    delta_rows: dict[str, list],
) -> None:
    """Répercute ventes, pertes et inventaires sur les casiers, puis prépare l'écriture.

    En mode delta, PostgreSQL doit recevoir les lignes FUSIONNÉES : les lignes
    brutes du téléphone remettraient d'anciennes quantités au redémarrage.
    """
    after_sales = _movement_bottle_map(state.get("ventes"), "vente")
    sales = _movement_deltas(mov_before["ventes"], after_sales)
    refs: dict[tuple[str, str], str] = {}
    for row in state.get("ventes") or []:
        if isinstance(row, dict) and str(row.get("id")) not in mov_before["ventes"]:
            key = (str(row.get("siteId") or ""), str(row.get("article") or "").strip().casefold())
            refs.setdefault(key, str(row.get("factureNumber") or ""))
    casier_sync.apply_movements(
        state,
        sales=sales,
        losses=_movement_deltas(mov_before["stockLosses"], _movement_bottle_map(state.get("stockLosses"), "perte")),
        purchases=_movement_deltas(mov_before["stockEntrees"], _movement_bottle_map(state.get("stockEntrees"), "entree")),
        new_loss_rows=[
            r for r in state.get("stockLosses") or []
            if isinstance(r, dict) and str(r.get("id")) not in before["loss_ids"]
        ],
        sale_refs=refs,
        physical_before=before["physical"],
        physical_after=_physical_by_article(state.get("stock")),
        user=str(session.get("username") or "system"),
        role=str(session.get("role") or "-"),
    )
    had_delta = bool(put_delta)
    for key, old in before["rows"].items():
        now = {str(r.get("id")): r for r in state.get(key) or [] if isinstance(r, dict)}
        sent = {str(r.get("id")) for r in (payload.get(key) or []) if isinstance(r, dict)}
        touched = [r for rid, r in now.items() if rid in sent or old.get(rid) != r]
        gone = [{"id": r.get("id"), "siteId": r.get("siteId"), "_deleted": True} for rid, r in old.items() if rid not in now]
        if key not in payload:
            if not touched and not gone:
                continue
            payload[key] = []  # clé à écrire et à renvoyer au client
            if had_delta:
                put_delta[key] = True
        if put_delta.get(key):
            delta_rows[key] = touched + gone
            if key == "casiers":
                payload["_casiersDelta"] = copy.deepcopy(delta_rows[key])


def merge_next_id_dict(current: dict[str, Any], incoming: dict[str, Any] | None) -> dict[str, Any]:
    """Fusionne deux dicts de compteurs d'ids en gardant le maximum par clé."""
    out = dict(current or {})
    for key, raw in (incoming or {}).items():
        try:
            out[key] = max(int(out.get(key) or 0), int(raw or 0))
        except (TypeError, ValueError):
            if raw is not None:
                out[key] = raw
    return out


def user_visible_in_public_state(u: dict[str, Any], session: dict[str, Any], all_site_ids: list[str]) -> bool:
    """Vrai si l'utilisateur `u` doit apparaître dans l'état public renvoyé à cette session."""
    if session_is_superadmin(session, all_site_ids=all_site_ids):
        return True
    if str(u.get("username", "")) == str(session.get("username", "")):
        return True
    all_set = {str(x) for x in all_site_ids}
    if str(u.get("role", "")) == "superadmin":
        u_sites = {str(s) for s in (u.get("allowedSiteIds") or []) if str(s) in all_set}
        if all_set and u_sites >= all_set:
            return session_is_superadmin(session, all_site_ids=all_site_ids)
        sess_sites = {str(s) for s in (session.get("allowedSiteIds") or []) if str(s) in all_set}
        return bool(u_sites & sess_sites)
    user_sites = {str(s) for s in (u.get("allowedSiteIds") or [])}
    sess_sites = {str(s) for s in (session.get("allowedSiteIds") or [])}
    return bool(user_sites & sess_sites)


def merge_auth_users_scoped(
    session: dict[str, Any],
    current_users: list[dict[str, Any]],
    payload_users: list[Any],
    site_ids: list[str],
) -> list[dict[str, Any]]:
    """Fusionne les utilisateurs envoyés par le client dans la liste actuelle, en respectant le périmètre de la session."""
    site_set = set(site_ids)
    allowed = session_allowed_sites(session, site_ids)
    if not allowed:
        raise ValueError("Aucun maquis autorise pour cette session.")
    s_user = str(session.get("username", ""))
    s_role = str(session.get("role", ""))

    payload_by: dict[str, dict[str, Any]] = {}
    for raw in payload_users or []:
        if not isinstance(raw, dict):
            continue
        un = str(raw.get("username", "")).strip()
        if un:
            payload_by[un] = raw

    merged: dict[str, dict[str, Any]] = {u["username"]: json.loads(json.dumps(u)) for u in current_users}

    def clamp_sites(raw: Any) -> list[str]:
        """Filtre les ids de sites invalides et retombe sur un site autorisé par défaut si la liste est vide."""
        xs = [str(x) for x in (raw or []) if str(x) in site_set]
        return xs if xs else sorted(allowed)[:1]

    def may_manage_target(exist: dict[str, Any]) -> bool:
        """Vrai si la session courante a le droit de modifier ce compte utilisateur cible."""
        if str(exist.get("username", "")) == s_user:
            return True
        t_role = str(exist.get("role", ""))
        t_sites = {str(x) for x in (exist.get("allowedSiteIds") or []) if str(x) in site_set}
        if s_role == "admin":
            # L'admin de maquis ne peut gérer que les gérants et serveuses de ses maquis
            if t_role in ("admin", "superadmin"):
                return False
            return bool(t_sites) and t_sites <= allowed
        if s_role == "manager":
            return t_role == "serveuse" and bool(t_sites & allowed)
        if s_role == "superadmin":
            tun = str(exist.get("username", "")).strip().lower()
            if tun in ("admin", "tanoh"):
                return False
            return bool(t_sites & allowed) if t_sites else bool(allowed)
        return False

    for un, pu in payload_by.items():
        exist = merged.get(un)
        new_role = str(pu.get("role", exist.get("role", "serveuse") if exist else "serveuse"))
        if un.strip().lower() == "admin":
            new_role = "superadmin"
        if new_role not in VALID_USER_ROLES:
            continue

        if exist is None:
            if s_role == "admin":
                # Un administrateur de maquis ne peut créer que des gérants et serveuses
                if new_role not in ("manager", "serveuse"):
                    continue
            elif s_role == "manager":
                if new_role != "serveuse":
                    continue
            elif s_role == "superadmin":
                if new_role not in ("superadmin", "admin", "manager", "serveuse"):
                    continue
            else:
                continue
            nu_allowed = clamp_sites(pu.get("allowedSiteIds"))
            if set(nu_allowed) - allowed:
                continue
            pwd = str(pu.get("password", "")).strip()
            nhash = hash_password(pwd) if pwd else hash_password("serveuse123")
            dn_new = str(pu.get("displayName", "") or "").strip()[:120]
            wa_new = _normalize_international_phone(str(pu.get("waPhone") or "").strip())
            new_entry: dict[str, Any] = {
                "username": un,
                "passwordHash": nhash,
                "role": new_role,
                "allowedSiteIds": nu_allowed,
                "twoFactorEnabled": False,
                "wa2faEnabled": bool(pu.get("wa2faEnabled", False)),
                "displayName": dn_new,
            }
            if wa_new:
                new_entry["waPhone"] = wa_new
            new_entry["planningPermanent"] = _user_planning_permanent(pu, None)
            merged[un] = new_entry
            continue

        target_sites = {str(x) for x in (exist.get("allowedSiteIds") or []) if str(x) in site_set}
        if (
            s_role == "manager"
            and str(exist.get("role", "")) == "manager"
            and "planningPermanent" in pu
            and bool(target_sites & allowed)
            and str(exist.get("username", "")) != s_user
        ):
            flagged = dict(exist)
            flagged["planningPermanent"] = bool(pu.get("planningPermanent"))
            merged[un] = flagged
            continue

        if not may_manage_target(exist):
            continue

        if str(exist.get("username", "")) == s_user:
            if new_role == "superadmin" and str(exist.get("role", "")) != "superadmin" and s_role != "superadmin":
                new_role = str(exist.get("role", ""))
            if s_role != "superadmin" and new_role == "superadmin":
                new_role = str(exist.get("role", ""))
            if s_role == "admin" and new_role not in ("admin", "manager", "serveuse"):
                new_role = str(exist.get("role", ""))
            if s_role == "manager" and new_role not in ("manager", "serveuse"):
                new_role = str(exist.get("role", ""))

        if s_role == "admin" and str(exist.get("username", "")) != s_user:
            # Un admin de maquis ne peut gérer que des gérants et serveuses (pas créer/promouvoir superadmin)
            if new_role not in ("manager", "serveuse"):
                new_role = str(exist.get("role", ""))

        scoped_super = s_role == "superadmin" and not session_is_superadmin(session, all_site_ids=site_ids)
        if scoped_super and str(exist.get("username", "")) != s_user:
            if new_role not in ("superadmin", "admin", "manager", "serveuse"):
                new_role = str(exist.get("role", ""))

        nu_allowed = clamp_sites(pu.get("allowedSiteIds", exist.get("allowedSiteIds")))
        nu_allowed = [x for x in nu_allowed if str(x) in allowed] or sorted(allowed)[:1]

        if s_role == "serveuse":
            new_role = str(exist.get("role", "serveuse"))
            nu_allowed = [str(x) for x in (exist.get("allowedSiteIds") or []) if str(x) in site_set]
            if not nu_allowed:
                nu_allowed = sorted(allowed)[:1]

        pwd = str(pu.get("password", "")).strip()
        password_hash = hash_password(pwd) if pwd else exist["passwordHash"]
        dn = str(pu.get("displayName", exist.get("displayName", "")) or "").strip()[:120]
        wa_upd = _normalize_international_phone(str(pu.get("waPhone", exist.get("waPhone", "")) or "").strip())
        entry: dict[str, Any] = {
            "username": un,
            "passwordHash": password_hash,
            "role": new_role,
            "allowedSiteIds": nu_allowed,
            "twoFactorEnabled": bool(exist.get("twoFactorEnabled", False)),
            "wa2faEnabled": bool(pu.get("wa2faEnabled", exist.get("wa2faEnabled", False))),
            "displayName": dn,
        }
        if pwd:
            if str(exist.get("username", "")) == s_user:
                entry["passwordChangedAt"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                entry["mustChangePassword"] = False
            else:
                # Reset par un tiers : forcer le renouvellement à la prochaine connexion.
                entry["passwordChangedAt"] = PASSWORD_FORCE_CHANGE_AT
                entry["mustChangePassword"] = True
        else:
            if exist.get("passwordChangedAt"):
                entry["passwordChangedAt"] = exist.get("passwordChangedAt")
            if "mustChangePassword" in exist:
                entry["mustChangePassword"] = bool(exist.get("mustChangePassword"))
        if wa_upd:
            entry["waPhone"] = wa_upd
        entry["planningPermanent"] = _user_planning_permanent(pu, exist)
        if exist.get("twoFactorSecret"):
            entry["twoFactorSecret"] = exist["twoFactorSecret"]
        if exist.get("twoFactorSecretPending"):
            entry["twoFactorSecretPending"] = exist["twoFactorSecretPending"]
        merged[un] = _preserve_user_license_fields(exist, entry)

    result = list(merged.values())
    if not any(str(u.get("role", "")) in ("superadmin", "admin", "manager") for u in result):
        raise ValueError("Au moins un super administrateur, administrateur de maquis ou gerant est obligatoire.")
    return result


def session_state_etag(base_etag: str, session: dict[str, Any], *, all_site_ids: list[str] | None = None) -> str:
    """Dérive un ETag spécifique à la session pour les superadmins scopés (évite de partager le cache)."""
    if session_is_superadmin(session, all_site_ids=all_site_ids):
        return base_etag
    raw = f"{session.get('username', '')}|{session.get('role', '')}|{','.join(sorted(str(x) for x in (session.get('allowedSiteIds') or [])))}"
    return f"{base_etag}:{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:14]}"


def session_may_configure_2fa_for_other(
    session: dict[str, Any],
    target_username: str,
    auth_users: list[dict[str, Any]],
    *,
    all_site_ids: list[str] | None = None,
) -> bool:
    """Vrai si la session peut configurer la 2FA d'un autre utilisateur (soi-même ou superadmin)."""
    if session_is_superadmin(session, all_site_ids=all_site_ids):
        return True
    if str(session.get("username", "")) == str(target_username):
        return True
    tu = next((u for u in auth_users if u.get("username") == target_username), None)
    if session.get("role") == "manager":
        if not tu:
            return False
        tr = str(tu.get("role", "")).strip().lower()
        if tr not in ("serveuse", "serveur"):
            return False
        ts = {str(x) for x in (tu.get("allowedSiteIds") or [])}
        ss = {str(x) for x in (session.get("allowedSiteIds") or [])}
        return bool(ts and ss and ts <= ss)
    if not tu:
        return False
    ts = {str(x) for x in (tu.get("allowedSiteIds") or [])}
    ss = {str(x) for x in (session.get("allowedSiteIds") or [])}
    if not ts or not ss:
        return False
    if str(tu.get("role", "")) == "admin":
        return False
    if str(tu.get("role", "")) == "superadmin":
        tun = str(tu.get("username", "")).strip().lower()
        if tun in ("admin", "tanoh"):
            return False
        return ts <= ss
    if str(session.get("role", "")) == "admin":
        return ts <= ss
    if str(session.get("role", "")) == "superadmin":
        tun = str(tu.get("username", "")).strip().lower()
        if tun in ("admin", "tanoh"):
            return False
        return ts <= ss
    return False


def normalize_auth_users(payload: dict[str, Any]) -> None:
    """Force admin/tanoh en superadmin global, sans recréer tanoh s'il a été supprimé."""
    sites = payload.get("sites", [])
    site_ids = [site.get("id") for site in sites if site.get("id")]
    auth = payload.setdefault("auth", {})
    users = auth.setdefault("users", [])
    for user in users:
        if str(user.get("username", "")).strip().lower() == "admin":
            user["role"] = "superadmin"
            if site_ids:
                user["allowedSiteIds"] = list(site_ids)
    by_lower = {str(u.get("username", "")).strip().lower(): u for u in users}
    # Sécurité : on ne recrée PLUS automatiquement « tanoh » avec un mot de passe trivial
    # (backdoor). Le compte n'est maintenu en superadmin que s'il existe déjà.
    if "tanoh" in by_lower:
        tu = by_lower["tanoh"]
        tu["role"] = "superadmin"
        if site_ids:
            tu["allowedSiteIds"] = list(site_ids)


def sale_formats(item: dict[str, Any]) -> list[dict[str, int]]:
    """Normalise et trie les formats de vente d'un article (multi-formats ou legacy)."""
    formats: list[dict[str, int]] = []
    for raw in item.get("formatsVente") or []:
        qty = int(raw.get("quantite") or raw.get("qty") or raw.get("packSize") or 1)
        prix_int = int(raw.get("prixInterieur") or raw.get("prixInt") or raw.get("prixVenteInt") or 0)
        prix_ext = int(raw.get("prixExterieur") or raw.get("prixExt") or raw.get("prixVenteExt") or prix_int)
        if qty > 0 and prix_int > 0:
            formats.append({"quantite": qty, "prixInterieur": prix_int, "prixExterieur": prix_ext or prix_int})
    if not formats:
        qty = int(item.get("packSize") or 1)
        prix_int = int(item.get("prixVenteInt") or item.get("prixKitInt") or item.get("prixBouteille") or item.get("prixVente") or item.get("prixAchat") or 0)
        prix_ext = int(item.get("prixVenteExt") or item.get("prixKitExt") or item.get("prixBouteille") or item.get("prixVente") or prix_int)
        if prix_int > 0:
            formats.append({"quantite": max(1, qty), "prixInterieur": prix_int, "prixExterieur": prix_ext or prix_int})
    return sorted(formats, key=lambda value: value["quantite"])


def price_for_format(format_data: dict[str, int], location: str) -> int:
    """Sélectionne le prix (intérieur/extérieur) d'un format de vente selon la zone."""
    if str(location).startswith("Ext"):
        return int(format_data.get("prixExterieur") or 0)
    return int(format_data.get("prixInterieur") or 0)


def stock_legacy_total(item: dict[str, Any]) -> int:
    """Calcule le stock selon l'ancien modèle : initial + entrées - sorties."""
    return max(0, int(item.get("init") or 0) + int(item.get("entrees") or 0) - int(item.get("sorties") or 0))


def stock_frigo(item: dict[str, Any]) -> int:
    """Quantité en stock au frigo, avec repli sur le calcul legacy si champ absent."""
    return max(0, int(item.get("frigo") if item.get("frigo") is not None else stock_legacy_total(item)))


def stock_reserve(item: dict[str, Any]) -> int:
    """Quantité en stock de réserve (hors frigo), avec repli sur le calcul legacy."""
    return max(0, int(item.get("reserve") if item.get("reserve") is not None else stock_legacy_total(item) - stock_frigo(item)))


def stock_total(item: dict[str, Any]) -> int:
    """Stock physique total : frigo + réserve si renseignés, sinon calcul legacy (init+entrées-sorties)."""
    # Stock actuel = frigo + réserve quand ces champs existent (stock physique réel)
    if "frigo" in item or "reserve" in item:
        return max(0, stock_frigo(item) + stock_reserve(item))
    return stock_legacy_total(item)


def stock_available(item: dict[str, Any]) -> int:
    """Stock disponible pour la vente (alias du stock total physique)."""
    return stock_total(item)


def reserved_bottles_for_site(site_id: str, commandes: list[dict[str, Any]]) -> dict[str, int]:
    """Cumule les bouteilles réservées par article via les commandes ouvertes d'un maquis."""
    reserved: dict[str, int] = {}
    for order in commandes or []:
        if order.get("siteId") != site_id:
            continue
        status = str(order.get("status") or "")
        if status in ("Paye", "PayÃ©", "Payé", "Annule", "AnnulÃ©", "Annulé"):
            continue
        for line in order.get("lignes", []) or []:
            key = str(line.get("article", "")).strip().lower()
            if not key:
                continue
            pack_size = int(line.get("formatQuantite") or line.get("packSize") or 1)
            qty = int(line.get("qty") or 0)
            if qty <= 0:
                continue
            reserved[key] = reserved.get(key, 0) + (qty * max(1, pack_size))
    return reserved


def reserved_bottles_for_site_excluding_order(site_id: str, commandes: list[dict[str, Any]], exclude_order_id: int | None) -> dict[str, int]:
    """Cumule les bouteilles réservées par article pour un maquis, en excluant une commande donnée (fusion)."""
    reserved: dict[str, int] = {}
    for order in commandes or []:
        if exclude_order_id is not None and order.get("id") == exclude_order_id:
            continue
        if order.get("siteId") != site_id:
            continue
        status = str(order.get("status") or "")
        if status in ("Paye", "PayÃ©", "Payé", "Annule", "AnnulÃ©", "Annulé"):
            continue
        for line in order.get("lignes", []) or []:
            key = str(line.get("article", "")).strip().lower()
            if not key:
                continue
            pack_size = int(line.get("formatQuantite") or line.get("packSize") or 1)
            qty = int(line.get("qty") or 0)
            if qty <= 0:
                continue
            reserved[key] = reserved.get(key, 0) + (qty * max(1, pack_size))
    return reserved


def stock_total_by_article(site_id: str, stock_rows: list[dict[str, Any]]) -> dict[str, int]:
    """Cumule le stock disponible par article pour un maquis donné."""
    totals: dict[str, int] = {}
    for item in stock_rows:
        if item.get("siteId") != site_id:
            continue
        article_key = str(item.get("article", "")).strip().lower()
        if not article_key:
            continue
        totals[article_key] = totals.get(article_key, 0) + stock_available(item)
    return totals


def _normalize_payment_method_key(method: Any) -> str:
    """Normalise une methode de paiement (minuscule, sans accent, espaces compactes) pour comparaison."""
    s = unicodedata.normalize("NFD", str(method or "").lower())
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", s).strip()


def _is_credit_client_method(method: Any) -> bool:
    n = _normalize_payment_method_key(method)
    return n == "credit client" or ("credit" in n and "client" in n)


def _is_a_regler_paiement(paiement: Any) -> bool:
    n = _normalize_payment_method_key(paiement).replace(" ", "")
    return n == "aregler" or paiement == "A regler"


def _calc_net(item: dict[str, Any]) -> float:
    return (float(item.get("prix") or 0) * float(item.get("qty") or 0)) - float(item.get("remise") or 0)


def _debtor_display_key(name: Any) -> str:
    raw = str(name or "").strip()
    return raw.upper() if raw else "CLIENT INCONNU"


def credit_outstanding_for_debtor(state: dict[str, Any], site_id: str, debtor_key: str) -> float:
    """Solde du dû par un debiteur sur un maquis : credit emis sur les ventes moins les recouvrements.
    Reflet cote serveur de creditOutstandingMap() (app-orders.js), pour la verification QR des factures."""
    total = 0.0
    for v in state.get("ventes", []) or []:
        if str(v.get("siteId", "")) != site_id:
            continue
        if _debtor_display_key(v.get("debiteur") or v.get("client") or "Client inconnu") != debtor_key:
            continue
        net = _calc_net(v)
        details = v.get("paiementDetails") or [{"method": v.get("paiement") or "", "amount": net}]
        credit_amount = sum(float(d.get("amount") or 0) for d in details if _is_credit_client_method(d.get("method")))
        if not credit_amount and _is_a_regler_paiement(v.get("paiement")):
            credit_amount = net
        total += credit_amount
    for p in state.get("creditRecoveries", []) or []:
        if str(p.get("siteId", "")) != site_id:
            continue
        if _debtor_display_key(p.get("debiteur") or "Client inconnu") != debtor_key:
            continue
        total -= float(p.get("montant") or 0)
    return total if total > 0.001 else 0.0


def order_verify_status(state: dict[str, Any], site_id: str, order_id: int) -> dict[str, Any] | None:
    """Statut courant d'une commande pour la verification QR du ticket :
    - reliee a une vente (sourceOrderId) → payee (facture emise), avec le detail des articles.
      Verifie en premier : une commande peut rester dans `commandes` (ex. statut "Servi")
      meme apres avoir ete facturee, et la facturation prime toujours sur le statut de service.
    - sinon encore presente dans `commandes` → son statut (En attente / Servi / ...), non payee,
      avec le detail des lignes en cours (peut evoluer tant que la commande n'est pas facturee).
    - sinon introuvable → probablement annulee/supprimee"""
    items: list[dict[str, Any]] = []
    facture_number = None
    total = 0.0
    date = None
    for v in state.get("ventes", []) or []:
        if str(v.get("siteId", "")) != site_id:
            continue
        if v.get("sourceOrderId") is not None and int(v.get("sourceOrderId")) == order_id:
            facture_number = v.get("factureNumber")
            date = date or v.get("date")
            qty = float(v.get("qty") or 0)
            prix = float(v.get("prix") or 0)
            montant = qty * prix - float(v.get("remise") or 0)
            items.append({"article": str(v.get("article") or ""), "qty": qty, "prix": prix, "montant": montant})
            total += montant
    if items:
        return {"paid": True, "status": "Payé", "factureNumber": facture_number, "date": date, "items": items, "total": total}
    for o in state.get("commandes", []) or []:
        if str(o.get("siteId", "")) == site_id and int(o.get("id") or -1) == order_id:
            pending_items: list[dict[str, Any]] = []
            pending_total = 0.0
            for l in o.get("lignes", []) or []:
                qty = float(l.get("qty") or 0)
                prix = float(l.get("prix") or 0)
                montant = qty * prix - float(l.get("remise") or 0)
                pending_items.append({"article": str(l.get("article") or ""), "qty": qty, "prix": prix, "montant": montant})
                pending_total += montant
            return {
                "paid": False,
                "status": str(o.get("status") or "En attente"),
                "factureNumber": None,
                "date": o.get("date"),
                "items": pending_items,
                "total": pending_total,
            }
    return {"paid": False, "status": "Introuvable (annulée ou supprimée)", "factureNumber": None, "items": []}


# Fenetre de rattachement des ventes deja encaissees a la table (au-dela, on considere
# que ce n'est plus la meme visite — evite d'exhumer un vieil historique sur une table reutilisee).
TABLE_VERIFY_RECENT_SECONDS = 20 * 60 * 60


def table_verify_entries(state: dict[str, Any], site_id: str, table: str) -> list[dict[str, Any]]:
    """Liste des commandes (ouvertes ou recemment facturees) rattachees a une table, pour la
    page de verification QR de table : chaque client present sur la table retrouve la sienne
    sans voir le detail de celles des autres (juste nom/heure/statut, cf. _verify_table_html)."""
    table_key = str(table or "").strip().lower()
    if not table_key:
        return []
    entries: list[dict[str, Any]] = []
    seen_order_ids: set[int] = set()
    for o in state.get("commandes", []) or []:
        if str(o.get("siteId", "")) != site_id:
            continue
        if str(o.get("table") or o.get("client") or "").strip().lower() != table_key:
            continue
        oid = int(o.get("id") or -1)
        if oid < 0 or oid in seen_order_ids:
            continue
        seen_order_ids.add(oid)
        entries.append({
            "orderId": oid,
            "client": str(o.get("client") or ""),
            "time": str(o.get("createdAt") or ""),
            "status": str(o.get("status") or "En attente"),
            "paid": False,
        })
    cutoff = time.time() - TABLE_VERIFY_RECENT_SECONDS
    by_order: dict[int, dict[str, Any]] = {}
    for v in state.get("ventes", []) or []:
        if str(v.get("siteId", "")) != site_id:
            continue
        if str(v.get("table") or v.get("client") or "").strip().lower() != table_key:
            continue
        oid_raw = v.get("sourceOrderId")
        if oid_raw is None:
            continue
        oid = int(oid_raw)
        if oid in seen_order_ids:
            continue
        sold_at = str(v.get("soldAt") or "")
        try:
            ts = datetime.fromisoformat(sold_at.replace("Z", "+00:00")).timestamp() if sold_at else 0.0
        except ValueError:
            ts = 0.0
        if ts < cutoff:
            continue
        row = by_order.get(oid)
        if row is None:
            by_order[oid] = {
                "orderId": oid,
                "client": str(v.get("client") or ""),
                "time": sold_at,
                "status": "Payé",
                "paid": True,
            }
    entries.extend(by_order.values())
    entries.sort(key=lambda e: str(e.get("time") or ""), reverse=True)
    return entries


def qr_verify_token(secret: str, site_id: str, debtor_key: str) -> str:
    """Jeton signe (HMAC) protegeant le lien public de verification de solde — empeche de
    deviner/enumerer des debiteurs sans avoir d'abord obtenu le lien via une session authentifiee."""
    msg = f"{site_id}:{debtor_key}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()[:24]


def _verify_solde_html(site_name: str | None, debtor_key: str, outstanding: float | None) -> str:
    """Page HTML mobile-friendly affichee au scan du QR de verification de solde d'une facture."""
    if outstanding is None:
        return (
            "<!DOCTYPE html><html lang=\"fr\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<title>Verification</title><style>body{font-family:Arial,sans-serif;padding:32px;"
            "text-align:center;color:#111}.box{max-width:360px;margin:0 auto;border:2px solid #c54f41;"
            "border-radius:14px;padding:24px}</style></head><body><div class=\"box\">"
            "<h1>Lien invalide</h1><p>Ce lien de verification est invalide ou a expire.</p>"
            "</div></body></html>"
        )
    settled = outstanding <= 0.001
    status_label = "SOLDÉ" if settled else "NON SOLDÉ"
    status_color = "#2e7d32" if settled else "#c54f41"
    detail = "" if settled else f"<p class=\"amount\">Reste à payer : {outstanding:,.0f} FCFA</p>".replace(",", " ")
    return (
        "<!DOCTYPE html><html lang=\"fr\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<title>Verification — {escape_html(debtor_key)}</title>"
        "<style>body{font-family:Arial,sans-serif;padding:32px;text-align:center;color:#111}"
        ".box{max-width:360px;margin:0 auto;border:2px solid #ddd;border-radius:14px;padding:24px}"
        f".status{{display:inline-block;padding:8px 22px;border-radius:24px;font-weight:800;"
        f"font-size:18px;color:#fff;background:{status_color};margin:12px 0}}"
        ".amount{font-size:16px;font-weight:700;color:#c54f41}"
        ".meta{color:#666;font-size:13px;margin-top:16px}</style></head><body><div class=\"box\">"
        f"<h1>{escape_html(site_name or '')}</h1>"
        f"<p>Débiteur : <strong>{escape_html(debtor_key)}</strong></p>"
        f"<div class=\"status\">{status_label}</div>{detail}"
        "<p class=\"meta\">Solde calculé en temps réel à l'instant du scan.</p>"
        "</div></body></html>"
    )


def _wave_message_html(title: str, message: str) -> str:
    """Page d'erreur simple (message générique) pour le parcours de paiement Wave."""
    return (
        "<!DOCTYPE html><html lang=\"fr\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<title>{escape_html(title)}</title><style>body{{font-family:Arial,sans-serif;padding:32px;"
        "text-align:center;color:#111}.box{max-width:360px;margin:0 auto;border:2px solid #c54f41;"
        "border-radius:14px;padding:24px}</style></head><body><div class=\"box\">"
        f"<h1>{escape_html(title)}</h1><p>{escape_html(message)}</p>"
        "<p><a href=\"javascript:history.back()\">Retour</a></p></div></body></html>"
    )


def _verify_commande_wave_html(
    site_id: str, order_id: int, token: str, info: dict[str, Any], wave_paid: int, wave_flag: str,
    payment: dict[str, Any], pay_error: str = "",
) -> str:
    """Bloc paiement de la page ticket : choix Wave / espèces / les deux, montants déjà reçus."""
    def fmt_amount(n: Any) -> str:
        return f"{float(n or 0):,.0f}".replace(",", " ")

    hidden = (
        f"<input type=\"hidden\" name=\"site\" value=\"{escape_html(site_id)}\">"
        f"<input type=\"hidden\" name=\"order\" value=\"{order_id}\">"
        f"<input type=\"hidden\" name=\"t\" value=\"{escape_html(token)}\">"
    )
    parts: list[str] = []
    if pay_error:
        parts.append(f"<p class=\"wave-note wave-err\">{escape_html(pay_error)}</p>")
    if wave_flag == "ok" and wave_paid <= 0:
        parts.append("<p class=\"wave-note\">Paiement Wave en cours de confirmation. Actualisez dans quelques secondes.</p>")
    elif wave_flag == "err":
        parts.append("<p class=\"wave-note wave-err\">Le paiement Wave n'a pas abouti. Vous pouvez réessayer.</p>")
    if wave_paid > 0:
        parts.append(f"<p class=\"wave-paid\">Payé via Wave : {fmt_amount(wave_paid)} FCFA</p>")
    if not info.get("paid"):
        method = payment["method"]
        pending, wave_due, remaining = payment["cashPending"], payment["waveDue"], payment["remaining"]
        if payment["cashConfirmed"] > 0:
            parts.append(f"<p class=\"wave-paid\">Espèces reçues : {fmt_amount(payment['cashConfirmed'])} FCFA</p>")
        if pending > 0:
            parts.append(
                f"<p class=\"wave-note\">Espèces à remettre au serveur : <strong>{fmt_amount(pending)} FCFA</strong>"
                "<br>En attente de sa confirmation.</p>"
            )
        mode = wave_pay.public_info(site_id).get("mode")
        if mode and method in ("wave", "both") and wave_due > 0:
            if mode == "checkout":
                parts.append(
                    f"<form method=\"post\" action=\"/wave/pay\">{hidden}"
                    f"<button type=\"submit\" class=\"pay-wave\">Payer {fmt_amount(wave_due)} FCFA avec Wave</button></form>"
                )
            else:
                parts.append(
                    f"<a href=\"{escape_html(wave_pay.merchant_url(site_id))}\" rel=\"noopener\" class=\"pay-wave\">Payer avec Wave</a>"
                    f"<p class=\"wave-note\">Montant à saisir : <strong>{fmt_amount(wave_due)} FCFA</strong>. "
                    "Montrez la confirmation Wave au serveur.</p>"
                )
        if remaining > 0:
            choice = f"<form method=\"post\" action=\"/ticket/payment-choice\" class=\"pay-form\">{hidden}"
            parts.append(f"<p class=\"wave-note\"><strong>{'Changer de mode' if method else 'Comment souhaitez-vous payer ?'}</strong></p>")
            if mode:
                parts.append(f"{choice}<button name=\"method\" value=\"wave\">Wave</button></form>")
            parts.append(f"{choice}<button name=\"method\" value=\"cash\">Espèces</button></form>")
            if mode and remaining > 1:
                parts.append(
                    f"{choice}<label>Les deux — part en espèces (FCFA)<br>"
                    f"<input type=\"number\" name=\"cash\" min=\"1\" max=\"{remaining - 1}\" inputmode=\"numeric\" required></label> "
                    "<button name=\"method\" value=\"both\">Valider</button></form>"
                )
    if not parts:
        return ""
    return (
        "<div style=\"margin-top:14px;padding-top:12px;border-top:1px dashed #ccc\">"
        "<style>.wave-note{font-size:13px;color:#555}.wave-err{color:#c54f41}"
        ".wave-paid{font-weight:800;color:#1976d2}"
        ".pay-wave{display:inline-block;margin-top:12px;padding:12px 22px;border:none;border-radius:24px;"
        "background:#1dc8ff;color:#fff;font-weight:800;font-size:16px;text-decoration:none;cursor:pointer}"
        ".pay-form{margin:8px 0;font-size:13px}.pay-form button{padding:11px 20px;border:1px solid #999;border-radius:24px;"
        "background:#fff;font-weight:700;font-size:15px;cursor:pointer}"
        ".pay-form input[type=number]{width:120px;padding:10px;font-size:16px;margin:6px 0}</style>" + "".join(parts) + "</div>"
    )


def _ticket_preview_meta(site_name: str, order_id: int, info: dict[str, Any], page_url: str) -> str:
    """Balises d'aperçu de lien : WhatsApp affiche le QR code du ticket sous le message."""
    amount = f"{float(info.get('total') or 0):,.0f}".replace(",", " ")
    facture = info.get("factureNumber")
    title = f"{site_name} — " + (f"Facture {facture}" if facture else f"Commande n° {order_id}")
    tags = {
        "og:type": "website",
        "og:title": title,
        "og:description": f"{'Total' if info.get('paid') else 'Total à régler'} : {amount} FCFA",
        "og:image": "https://quickchart.io/qr?" + urlencode({"size": 600, "margin": 2, "text": page_url}),
        "og:image:type": "image/png",
        "og:image:width": "600",
        "og:image:height": "600",
    }
    return "".join(f'<meta property="{k}" content="{escape_html(v)}">' for k, v in tags.items())


def _verify_commande_html(site_name: str | None, order_id: int, info: dict[str, Any] | None, extra_html: str = "", head_html: str = "") -> str:
    """Page HTML mobile-friendly affichee au scan du QR de verification d'un ticket de commande."""
    if info is None:
        return (
            "<!DOCTYPE html><html lang=\"fr\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<title>Verification</title><style>body{font-family:Arial,sans-serif;padding:32px;"
            "text-align:center;color:#111}.box{max-width:360px;margin:0 auto;border:2px solid #c54f41;"
            "border-radius:14px;padding:24px}</style></head><body><div class=\"box\">"
            "<h1>Lien invalide</h1><p>Ce lien de verification est invalide ou a expire.</p>"
            "</div></body></html>"
        )
    paid = bool(info.get("paid"))
    status_label = "PAYÉ" if paid else str(info.get("status") or "EN ATTENTE").upper()
    status_color = "#2e7d32" if paid else "#c54f41"
    facture = info.get("factureNumber")
    detail = f"<p class=\"amount\">Facture : {escape_html(str(facture))}</p>" if paid and facture else ""

    def fmt_amount(n: Any) -> str:
        return f"{float(n or 0):,.0f}".replace(",", " ")

    def fmt_qty(n: Any) -> str:
        n = float(n or 0)
        return f"{n:.0f}" if n == int(n) else f"{n:g}"

    def fmt_date(raw: Any) -> str:
        s = str(raw or "").strip()[:10]
        parts = s.split("-")
        if len(parts) == 3 and all(p.isdigit() for p in parts):
            y, m, d = parts
            return f"{d}-{m}-{y}"
        return s

    date_html = f"<p>Date : <strong>{escape_html(fmt_date(info.get('date')))}</strong></p>" if info.get("date") else ""

    items_html = ""
    items = info.get("items") or []
    if items:
        rows = "".join(
            "<tr>"
            f"<td class=\"art\">{escape_html(str(it.get('article') or ''))}</td>"
            f"<td class=\"qty\">{fmt_qty(it.get('qty'))}</td>"
            f"<td class=\"pu\">{fmt_amount(it.get('prix'))}</td>"
            f"<td class=\"amt\">{fmt_amount(it.get('montant'))}</td>"
            "</tr>"
            for it in items
        )
        total_label = "Total" if paid else "Total (en cours)"
        items_html = (
            "<table class=\"items\"><thead><tr>"
            "<th class=\"art\">Article</th><th class=\"qty\">Qté</th>"
            "<th class=\"pu\">Prix unit.</th><th class=\"amt\">Total</th>"
            "</tr></thead><tbody>" + rows + "</tbody></table>"
            f"<p class=\"total\">{total_label} : {fmt_amount(info.get('total'))} FCFA</p>"
        )
    return (
        "<!DOCTYPE html><html lang=\"fr\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<title>Verification — Commande #{order_id}</title>{head_html}"
        "<style>body{font-family:Arial,sans-serif;padding:32px;text-align:center;color:#111}"
        ".box{max-width:360px;margin:0 auto;border:2px solid #ddd;border-radius:14px;padding:24px}"
        f".status{{display:inline-block;padding:8px 22px;border-radius:24px;font-weight:800;"
        f"font-size:18px;color:#fff;background:{status_color};margin:12px 0}}"
        ".amount{font-size:14px;font-weight:700;color:#555}"
        ".items{width:100%;border-collapse:collapse;margin-top:16px;text-align:left;font-size:12px}"
        ".items th{padding:4px 2px;border-bottom:2px solid #ccc;font-size:11px;color:#666;text-transform:uppercase}"
        ".items td{padding:6px 2px;border-bottom:1px solid #eee}"
        ".items td.qty,.items th.qty,.items td.pu,.items th.pu,.items td.amt,.items th.amt{text-align:right;white-space:nowrap}"
        ".items td.amt{font-weight:600}"
        ".total{text-align:right;font-weight:800;margin-top:8px;font-size:14px}"
        ".meta{color:#666;font-size:13px;margin-top:16px}</style></head><body><div class=\"box\">"
        f"<h1>{escape_html(site_name or '')}</h1>"
        f"<p>Commande : <strong>#{order_id}</strong></p>"
        f"{date_html}"
        f"<div class=\"status\">{escape_html(status_label)}</div>{detail}"
        f"{items_html}"
        f"{extra_html}"
        "<p class=\"meta\">Statut calculé en temps réel à l'instant du scan.</p>"
        "</div></body></html>"
    )


def _verify_table_html(site_name: str | None, table: str, entries: list[dict[str, Any]] | None) -> str:
    """Page HTML mobile-friendly affichee au scan du QR d'une table : liste les commandes en
    cours/recemment facturees sur cette table (nom, heure, statut — pas de montant) pour que
    chaque client retrouve la sienne sans voir le detail de celles des autres."""
    if entries is None:
        return (
            "<!DOCTYPE html><html lang=\"fr\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<title>Verification</title><style>body{font-family:Arial,sans-serif;padding:32px;"
            "text-align:center;color:#111}.box{max-width:360px;margin:0 auto;border:2px solid #c54f41;"
            "border-radius:14px;padding:24px}</style></head><body><div class=\"box\">"
            "<h1>Lien invalide</h1><p>Ce lien de verification est invalide ou a expire.</p>"
            "</div></body></html>"
        )

    def fmt_time(raw: Any) -> str:
        s = str(raw or "")
        return s[11:16] if len(s) >= 16 and "T" in s else ""

    if entries:
        rows = "".join(
            f"<a class=\"row\" href=\"/verify-commande?site={quote(str(e.get('_siteId') or ''))}"
            f"&order={e.get('orderId')}&t={quote(str(e.get('_token') or ''))}\">"
            f"<span class=\"name\">{escape_html(str(e.get('client') or 'Client'))}</span>"
            f"<span class=\"time\">{escape_html(fmt_time(e.get('time')))}</span>"
            f"<span class=\"badge {'paid' if e.get('paid') else 'pending'}\">"
            f"{escape_html('PAYÉ' if e.get('paid') else str(e.get('status') or '').upper())}</span>"
            "</a>"
            for e in entries
        )
        list_html = f"<div class=\"rows\">{rows}</div>"
    else:
        list_html = "<p class=\"meta\">Aucune commande en cours sur cette table pour le moment.</p>"

    return (
        "<!DOCTYPE html><html lang=\"fr\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<title>Verification — {escape_html(table)}</title>"
        "<style>body{font-family:Arial,sans-serif;padding:32px;text-align:center;color:#111}"
        ".box{max-width:360px;margin:0 auto;border:2px solid #ddd;border-radius:14px;padding:24px}"
        ".rows{margin-top:16px;text-align:left}"
        ".row{display:flex;align-items:center;gap:8px;padding:12px 10px;border:1px solid #eee;"
        "border-radius:12px;margin-bottom:8px;text-decoration:none;color:#111}"
        ".row .name{flex:1;font-weight:700;font-size:14px}"
        ".row .time{color:#888;font-size:12px}"
        ".badge{display:inline-block;padding:3px 10px;border-radius:14px;font-weight:800;"
        "font-size:11px;color:#fff;white-space:nowrap}"
        ".badge.paid{background:#2e7d32}.badge.pending{background:#c54f41}"
        ".meta{color:#666;font-size:13px;margin-top:16px}</style></head><body><div class=\"box\">"
        f"<h1>{escape_html(site_name or '')}</h1>"
        f"<p>Table : <strong>{escape_html(table)}</strong></p>"
        f"{list_html}"
        "<p class=\"meta\">Touchez votre nom pour voir le detail de votre facture. Mise a jour en temps réel.</p>"
        "</div></body></html>"
    )


class SessionManager:
    """Sessions avec limite absolue et fenetre d'inactivite (idle)."""

    def __init__(self, *, absolute_seconds: int, idle_seconds: int) -> None:
        """Initialise le gestionnaire de sessions avec ses durées de vie absolue et d'inactivité."""
        self.absolute_seconds = max(300, int(absolute_seconds or SESSION_TTL_SECONDS))
        self.idle_seconds = max(0, int(idle_seconds or 0))
        self._sessions: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    def create(
        self,
        username: str,
        role: str,
        allowed_site_ids: list[str],
        *,
        global_superadmin: bool = False,
        all_site_ids: list[str] | None = None,
    ) -> str:
        """Crée une nouvelle session authentifiée et retourne son token."""
        token = secrets.token_urlsafe(32)
        now = int(time.time())
        gs = bool(global_superadmin)
        if not gs and all_site_ids is not None:
            gs = compute_global_superadmin(username, role, list(allowed_site_ids or []), all_site_ids)
        with self._lock:
            self._sessions[token] = {
                "username": username,
                "role": role,
                "allowedSiteIds": list(allowed_site_ids or []),
                "globalSuperadmin": gs,
                "createdAt": now,
                "lastActivityAt": now,
                "csrfToken": secrets.token_urlsafe(24),
            }
        return token

    def _session_public_view(self, sess: dict[str, Any]) -> dict[str, Any]:
        """Projette la session interne vers la vue exposable au client (sans secrets internes)."""
        now = int(time.time())
        created = int(sess.get("createdAt") or now)
        last = int(sess.get("lastActivityAt") or now)
        abs_end = created + self.absolute_seconds
        if self.idle_seconds:
            idle_end = last + self.idle_seconds
            deadline = min(abs_end, idle_end)
        else:
            deadline = abs_end
        return {
            "username": sess["username"],
            "role": sess["role"],
            "allowedSiteIds": list(sess.get("allowedSiteIds") or []),
            "globalSuperadmin": bool(sess.get("globalSuperadmin")),
            "csrfToken": str(sess.get("csrfToken") or ""),
            "sessionCreatedAt": created,
            "sessionDeadlineUnix": deadline,
            "sessionAbsoluteSeconds": self.absolute_seconds,
            "sessionIdleSeconds": self.idle_seconds,
        }

    def sync_from_auth_user(self, token: str | None, store: "DataStore") -> None:
        """Réaligne le cookie de session sur auth.users (rôle / maquis autorisés)."""
        if not token:
            return
        with self._lock:
            raw = self._sessions.get(token)
        if not raw:
            return
        bs = resolve_backup_session(raw, store)
        with self._lock:
            raw = self._sessions.get(token)
            if not raw:
                return
            raw["role"] = bs.get("role", raw.get("role"))
            raw["allowedSiteIds"] = list(bs.get("allowedSiteIds") or [])
            raw["globalSuperadmin"] = bool(bs.get("globalSuperadmin"))

    def get(self, token: str | None) -> dict[str, Any] | None:
        """Récupère la session si valide (non expirée, absolue ou idle), sinon la purge et renvoie None."""
        if not token:
            return None
        now = int(time.time())
        with self._lock:
            session = self._sessions.get(token)
            if not session:
                return None
            created = int(session.get("createdAt") or now)
            last = int(session.get("lastActivityAt") or now)
            if now >= created + self.absolute_seconds:
                self._sessions.pop(token, None)
                audit_log("session_expired_absolute", {"username": str(session.get("username", ""))})
                return None
            if self.idle_seconds and now - last >= self.idle_seconds:
                self._sessions.pop(token, None)
                audit_log("session_expired_idle", {"username": str(session.get("username", ""))})
                return None
            session["lastActivityAt"] = now
            if not str(session.get("csrfToken") or "").strip():
                session["csrfToken"] = secrets.token_urlsafe(24)
            return self._session_public_view(session)

    def clear(self, token: str | None) -> None:
        """Supprime la session associée au token (déconnexion)."""
        if not token:
            return
        with self._lock:
            self._sessions.pop(token, None)

    def invalidate_all_for_username(self, username: str) -> None:
        """Révoque toutes les sessions actives d'un utilisateur (changement de rôle, sécurité)."""
        un = str(username or "").strip().lower()
        if not un:
            return
        with self._lock:
            for tok in list(self._sessions.keys()):
                sess = self._sessions.get(tok)
                if not sess:
                    continue
                if str(sess.get("username", "")).strip().lower() == un:
                    self._sessions.pop(tok, None)
            audit_log("sessions_invalidated", {"username": un, "reason": "explicit"})


class DataStore:
    def __init__(self, path: Path) -> None:
        """Initialise le magasin d'état : charge les données et calcule l'ETag/révision de départ."""
        self.path = path
        self._lock = threading.RLock()
        # Valeurs meta par défaut (doivent exister avant tout _write() pendant _load()).
        self._rev = 0
        self._updated_at = ""
        self._sqlite_path = SQLITE_FILE
        self._sqlite_enabled = STORAGE_MODE == "sqlite"
        self._pg_enabled = STORAGE_MODE == "postgres"
        # True si PostgreSQL était inaccessible au démarrage → bloque toute écriture
        self._pg_startup_failed = False
        self._last_backup_ts = 0.0
        self._state = self._load()
        self._last_etag = self._compute_etag()
        self._rev = int(self._state.get("_meta", {}).get("rev") or self._rev or 1)
        self._updated_at = str(self._state.get("_meta", {}).get("updatedAt") or self._updated_at or "")
        # Archivage opportuniste au démarrage (réduit la RAM / les saves).
        try:
            _arch = self.archive_old_history(days=HISTORY_HOT_DAYS)
            if (_arch.get("archivedVentes") or 0) > 0 or (_arch.get("archivedCasierMouvements") or 0) > 0:
                print(f"[archive] demarrage: {_arch}", flush=True)
                self._last_etag = self._compute_etag()
        except Exception as _arch_exc:
            print(f"[archive] demarrage ignore: {_arch_exc}", flush=True)
    def all_site_ids(self) -> list[str]:
        """Liste les identifiants de tous les maquis connus de l'état."""
        with self._lock:
            return [str(s.get("id")) for s in self._state.get("sites", []) if s.get("id")]

    def _sqlite_connect(self) -> sqlite3.Connection:
        """Ouvre une connexion SQLite (mode WAL) et garantit l'existence de la table kv."""
        conn = sqlite3.connect(str(self._sqlite_path))
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA temp_store=MEMORY;")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL)"
        )
        return conn

    def _sqlite_get(self, key: str) -> str | None:
        """Lit la valeur associée à une clé dans la table SQLite kv."""
        conn = self._sqlite_connect()
        try:
            row = conn.execute("SELECT v FROM kv WHERE k = ?", (key,)).fetchone()
            return row[0] if row else None
        finally:
            conn.close()

    def _sqlite_set(self, key: str, value: str) -> None:
        """Enregistre (upsert) une valeur clé-valeur dans la table SQLite kv."""
        conn = self._sqlite_connect()
        try:
            conn.execute("INSERT INTO kv(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (key, value))
            conn.commit()
        finally:
            conn.close()

    # ── PostgreSQL ────────────────────────────────────────────────────────────

    def _pg_connect(self):  # type: ignore[return]
        """Ouvre une connexion PostgreSQL via psycopg2, en validant la disponibilité du driver et du DSN."""
        if not _PSYCOPG2_OK:
            raise RuntimeError("psycopg2 non installé. Exécutez : pip install psycopg2-binary")
        if not PG_DSN:
            raise RuntimeError("Variable PG_DSN ou DATABASE_URL requise pour le mode postgres.")
        return psycopg2.connect(PG_DSN)

    def _pg_ensure_tables(self, conn: Any) -> None:
        """Crée les tables PostgreSQL si absentes, depuis schema.sql ou un schéma minimal inline."""
        schema_file = BASE_DIR / "schema.sql"
        if schema_file.exists():
            sql = schema_file.read_text(encoding="utf-8")
        else:
            # Schéma minimal inline si schema.sql absent
            sql = """
CREATE TABLE IF NOT EXISTS app_settings (key TEXT PRIMARY KEY, value JSONB NOT NULL);
CREATE TABLE IF NOT EXISTS sites (id TEXT PRIMARY KEY, data JSONB NOT NULL);
CREATE TABLE IF NOT EXISTS users (username TEXT PRIMARY KEY, data JSONB NOT NULL);
CREATE TABLE IF NOT EXISTS ventes (row_id BIGSERIAL PRIMARY KEY, item_id INTEGER, site_id TEXT, data JSONB NOT NULL);
CREATE TABLE IF NOT EXISTS stock (row_id BIGSERIAL PRIMARY KEY, item_id INTEGER, site_id TEXT, data JSONB NOT NULL);
CREATE TABLE IF NOT EXISTS commandes (row_id BIGSERIAL PRIMARY KEY, item_id INTEGER, site_id TEXT, data JSONB NOT NULL);
CREATE TABLE IF NOT EXISTS stock_checks (row_id BIGSERIAL PRIMARY KEY, site_id TEXT, date_col TEXT, data JSONB NOT NULL);
CREATE TABLE IF NOT EXISTS stock_entrees (row_id BIGSERIAL PRIMARY KEY, item_id INTEGER, site_id TEXT, data JSONB NOT NULL);
CREATE TABLE IF NOT EXISTS stock_losses (row_id BIGSERIAL PRIMARY KEY, item_id INTEGER, site_id TEXT, data JSONB NOT NULL);
CREATE TABLE IF NOT EXISTS day_books (row_id BIGSERIAL PRIMARY KEY, site_id TEXT, date_col TEXT, data JSONB NOT NULL);
CREATE TABLE IF NOT EXISTS purchase_orders (row_id BIGSERIAL PRIMARY KEY, item_id INTEGER, site_id TEXT, data JSONB NOT NULL);
CREATE TABLE IF NOT EXISTS supplier_prices (row_id BIGSERIAL PRIMARY KEY, item_id INTEGER, site_id TEXT, data JSONB NOT NULL);
CREATE TABLE IF NOT EXISTS casiers (row_id BIGSERIAL PRIMARY KEY, item_id INTEGER, site_id TEXT, data JSONB NOT NULL);
CREATE TABLE IF NOT EXISTS casier_mouvements (row_id BIGSERIAL PRIMARY KEY, item_id INTEGER, site_id TEXT, data JSONB NOT NULL);
CREATE TABLE IF NOT EXISTS credit_recoveries (row_id BIGSERIAL PRIMARY KEY, item_id INTEGER, site_id TEXT, data JSONB NOT NULL);
CREATE TABLE IF NOT EXISTS consignes (row_id BIGSERIAL PRIMARY KEY, item_id INTEGER, site_id TEXT, data JSONB NOT NULL);
CREATE TABLE IF NOT EXISTS charges (row_id BIGSERIAL PRIMARY KEY, item_id INTEGER, site_id TEXT, data JSONB NOT NULL);
CREATE TABLE IF NOT EXISTS staff_audit_log (row_id BIGSERIAL PRIMARY KEY, item_id TEXT, site_id TEXT, data JSONB NOT NULL);
CREATE TABLE IF NOT EXISTS work_shifts (row_id BIGSERIAL PRIMARY KEY, item_id TEXT, site_id TEXT, data JSONB NOT NULL);
CREATE TABLE IF NOT EXISTS restaurant_menu (row_id BIGSERIAL PRIMARY KEY, item_id INTEGER, site_id TEXT, data JSONB NOT NULL);
CREATE TABLE IF NOT EXISTS ingredient_stock (row_id BIGSERIAL PRIMARY KEY, item_id INTEGER, site_id TEXT, data JSONB NOT NULL);
CREATE TABLE IF NOT EXISTS ventes_archive (row_id BIGSERIAL PRIMARY KEY, item_id INTEGER, site_id TEXT, data JSONB NOT NULL);
CREATE TABLE IF NOT EXISTS casier_mouvements_archive (row_id BIGSERIAL PRIMARY KEY, item_id INTEGER, site_id TEXT, data JSONB NOT NULL);
"""
        with conn.cursor() as cur:
            cur.execute(sql)
            # Tables archive même si schema.sql externe est utilisé (idempotent).
            cur.execute(
                "CREATE TABLE IF NOT EXISTS ventes_archive ("
                "row_id BIGSERIAL PRIMARY KEY, item_id INTEGER, site_id TEXT, data JSONB NOT NULL)"
            )
            cur.execute(
                "CREATE TABLE IF NOT EXISTS casier_mouvements_archive ("
                "row_id BIGSERIAL PRIMARY KEY, item_id INTEGER, site_id TEXT, data JSONB NOT NULL)"
            )
        conn.commit()
        self._pg_ensure_unique_constraints(conn)

    def _pg_ensure_unique_constraints(self, conn: Any) -> None:
        """Pose une contrainte unique (clé métier) sur chaque table de liste, en
        dédupliquant d'abord les éventuels doublons hérités (le code d'écriture
        les ignorait silencieusement avant l'ajout de cette contrainte). Idempotent
        et peu coûteux une fois la contrainte posée (simple lookup catalogue) —
        nécessaire pour permettre l'UPSERT ciblé de _pg_write (cf. _pg_upsert_and_prune)
        au lieu d'un DELETE+INSERT complet de la table à chaque sauvegarde."""
        for table, (cols, _types) in _PG_KEY_COLUMNS.items():
            col_a, col_b = cols
            constraint_name = f"uq_{table}_{col_a}_{col_b}"
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1 FROM pg_constraint WHERE conname = %s", (constraint_name,))
                    if cur.fetchone():
                        continue
                    cur.execute(
                        f"DELETE FROM {table} a USING {table} b "
                        f"WHERE a.{col_a} = b.{col_a} AND a.{col_b} = b.{col_b} "
                        f"AND a.{col_a} IS NOT NULL AND a.{col_b} IS NOT NULL "
                        f"AND a.row_id < b.row_id"
                    )
                    cur.execute(
                        f"ALTER TABLE {table} ADD CONSTRAINT {constraint_name} UNIQUE ({col_a}, {col_b})"
                    )
                conn.commit()
            except Exception as exc:
                conn.rollback()
                print(f"[postgres] contrainte unique {constraint_name} non posée : {exc}", flush=True)

    def _pg_upsert_and_prune(
        self,
        cur: Any,
        table: str,
        rows: list[tuple[Any, Any, str]],
    ) -> None:
        """UPSERT ciblé : insère/met à jour uniquement les lignes fournies (no-op si
        la donnée est inchangée) puis supprime uniquement les lignes absentes de
        `rows` — remplace l'ancien DELETE FROM {table} + ré-INSERT intégral, qui
        réécrivait toute la table à chaque sauvegarde même pour 1 ligne modifiée."""
        col_a, col_b = _PG_KEY_COLUMNS[table][0]
        type_a, type_b = _PG_KEY_COLUMNS[table][1]
        if not rows:
            # Ne jamais vider une table sur un payload vide (souvent un patch partiel
            # ou un client scoped) — risque de perte de données multi-maquis.
            print(f"[postgres] prune ignore: table {table} vide dans le payload — aucune suppression", flush=True)
            return
        psycopg2.extras.execute_values(
            cur,
            f"INSERT INTO {table}({col_a}, {col_b}, data) VALUES %s "
            f"ON CONFLICT ({col_a}, {col_b}) DO UPDATE SET data = EXCLUDED.data "
            f"WHERE {table}.data IS DISTINCT FROM EXCLUDED.data",
            rows,
        )
        temp_name = f"_sync_keys_{table}"
        cur.execute(f"CREATE TEMP TABLE {temp_name} ({col_a} {type_a}, {col_b} {type_b}) ON COMMIT DROP")
        psycopg2.extras.execute_values(cur, f"INSERT INTO {temp_name} VALUES %s", [(r[0], r[1]) for r in rows])
        cur.execute(
            f"DELETE FROM {table} t WHERE NOT EXISTS "
            f"(SELECT 1 FROM {temp_name} k WHERE k.{col_a} = t.{col_a} AND k.{col_b} = t.{col_b})"
        )

    def _pg_upsert_delta_only(
        self,
        cur: Any,
        table: str,
        rows: list[tuple[Any, Any, str]],
        deleted: list[tuple[Any, Any]],
    ) -> None:
        """UPSERT uniquement les lignes du delta + DELETE des tombstones — sans prune full-table."""
        col_a, col_b = _PG_KEY_COLUMNS[table][0]
        if rows:
            psycopg2.extras.execute_values(
                cur,
                f"INSERT INTO {table}({col_a}, {col_b}, data) VALUES %s "
                f"ON CONFLICT ({col_a}, {col_b}) DO UPDATE SET data = EXCLUDED.data "
                f"WHERE {table}.data IS DISTINCT FROM EXCLUDED.data",
                rows,
            )
        for key_a, key_b in deleted:
            cur.execute(
                f"DELETE FROM {table} WHERE {col_a} = %s AND {col_b} = %s",
                (key_a, key_b),
            )

    def _pg_load(self) -> dict[str, Any]:
        """Recharge l'état complet depuis PostgreSQL (settings, sites, users, tables listées)."""
        conn = self._pg_connect()
        try:
            self._pg_ensure_tables(conn)
            state: dict[str, Any] = {}
            with conn.cursor() as cur:
                # Paramètres scalaires
                cur.execute("SELECT key, value FROM app_settings")
                for key, value in cur.fetchall():
                    state[key] = value  # psycopg2 désérialise JSONB automatiquement

                # Sites
                cur.execute("SELECT data FROM sites ORDER BY id")
                state["sites"] = [row[0] for row in cur.fetchall()]

                # Utilisateurs
                cur.execute("SELECT data FROM users ORDER BY username")
                state["auth"] = {"users": [row[0] for row in cur.fetchall()]}

                # Listes
                for key, (table, _) in _PG_TABLES.items():
                    cur.execute(f"SELECT data FROM {table} ORDER BY row_id")
                    state[key] = [row[0] for row in cur.fetchall()]

            return state
        finally:
            conn.close()

    def _pg_write(
        self,
        payload: dict[str, Any],
        changed_keys: set | None = None,
        put_delta: dict[str, bool] | None = None,
        delta_rows: dict[str, list] | None = None,
    ) -> None:
        """Persiste l'état dans PostgreSQL via upsert ciblé par table (et tombstones de suppression).

        Si `put_delta[key]` est vrai : n'upsert que les lignes de `delta_rows[key]` (tombstones
        `_deleted` → DELETE) — pas de prune « supprimer tout ce qui n'est pas dans la liste ».
        """
        if self._pg_startup_failed:
            raise RuntimeError(
                "[postgres] ÉCRITURE BLOQUÉE : PostgreSQL était inaccessible au démarrage. "
                "Redémarrez le service une fois PostgreSQL disponible pour éviter toute perte de données."
            )
        put_delta = put_delta or {}
        delta_rows = delta_rows or {}
        conn = self._pg_connect()
        try:
            self._pg_ensure_tables(conn)
            with conn:  # transaction automatique
                with conn.cursor() as cur:
                    # --- Paramètres scalaires ---
                    for k, v in payload.items():
                        if k not in _PG_SKIP_SETTINGS:
                            cur.execute(
                                "INSERT INTO app_settings(key, value) VALUES(%s, %s) "
                                "ON CONFLICT(key) DO UPDATE SET value = EXCLUDED.value",
                                (k, json.dumps(v, ensure_ascii=False)),
                            )

                    # --- Sites ---
                    cur.execute("SELECT id FROM sites")
                    existing_site_ids = {row[0] for row in cur.fetchall()}
                    new_site_ids: set[str] = set()
                    for site in payload.get("sites", []):
                        sid = str(site.get("id", "")).strip()
                        if not sid:
                            continue
                        new_site_ids.add(sid)
                        cur.execute(
                            "INSERT INTO sites(id, data) VALUES(%s, %s) "
                            "ON CONFLICT(id) DO UPDATE SET data = EXCLUDED.data",
                            (sid, json.dumps(site, ensure_ascii=False)),
                        )
                    for sid in existing_site_ids - new_site_ids:
                        cur.execute("DELETE FROM sites WHERE id = %s", (sid,))

                    # --- Utilisateurs ---
                    cur.execute("SELECT username FROM users")
                    existing_users = {row[0] for row in cur.fetchall()}
                    new_users: set[str] = set()
                    for user in payload.get("auth", {}).get("users", []):
                        uname = str(user.get("username", "")).strip()
                        if not uname:
                            continue
                        new_users.add(uname)
                        cur.execute(
                            "INSERT INTO users(username, data) VALUES(%s, %s) "
                            "ON CONFLICT(username) DO UPDATE SET data = EXCLUDED.data",
                            (uname, json.dumps(user, ensure_ascii=False)),
                        )
                    for uname in existing_users - new_users:
                        cur.execute("DELETE FROM users WHERE username = %s", (uname,))

                    # --- Listes : UPSERT ciblé (+ prune full OU delta-only) ---
                    for key, (table, id_type) in _PG_TABLES.items():
                        if changed_keys is not None and key not in changed_keys:
                            continue
                        use_delta = bool(put_delta.get(key))
                        items = list(delta_rows.get(key) if use_delta else payload.get(key, []))
                        if key == "casierMouvements" and not use_delta and len(items) > CASIER_MOUVEMENTS_MAX:
                            items = items[:CASIER_MOUVEMENTS_MAX]
                            payload["casierMouvements"] = items
                        deleted_keys: list[tuple[Any, Any]] = []
                        if id_type == "int":
                            seen_int: set = set()
                            rows = []
                            for item in items:
                                if not isinstance(item, dict):
                                    continue
                                if item.get("_deleted"):
                                    deleted_keys.append((item.get("id"), item.get("siteId")))
                                    continue
                                k = (item.get("id"), item.get("siteId"))
                                if k in seen_int:
                                    print(f"[postgres] doublon {table} ignoré: id={k[0]} siteId={k[1]}", flush=True)
                                    continue
                                seen_int.add(k)
                                rows.append((item.get("id"), item.get("siteId"), json.dumps(item, ensure_ascii=False)))
                        elif id_type == "text":
                            seen_txt: set = set()
                            rows = []
                            for item in items:
                                if not isinstance(item, dict):
                                    continue
                                if item.get("_deleted"):
                                    deleted_keys.append((str(item.get("id", "")), item.get("siteId")))
                                    continue
                                k = (str(item.get("id", "")), item.get("siteId"))
                                if k in seen_txt:
                                    print(f"[postgres] doublon {table} ignoré: id={k[0]} siteId={k[1]}", flush=True)
                                    continue
                                seen_txt.add(k)
                                rows.append((str(item.get("id", "")), item.get("siteId"), json.dumps(item, ensure_ascii=False)))
                        elif id_type == "date_site":
                            seen_ds: set = set()
                            rows = []
                            for item in items:
                                if not isinstance(item, dict):
                                    continue
                                if item.get("_deleted"):
                                    deleted_keys.append((item.get("siteId"), str(item.get("date", ""))[:10]))
                                    continue
                                k = (item.get("siteId"), str(item.get("date", ""))[:10])
                                if k in seen_ds:
                                    print(f"[postgres] doublon {table} ignoré: siteId={k[0]} date={k[1]}", flush=True)
                                    continue
                                seen_ds.add(k)
                                rows.append((
                                    item.get("siteId"),
                                    str(item.get("date", ""))[:10],
                                    json.dumps(item, ensure_ascii=False),
                                ))
                        else:
                            continue
                        if use_delta:
                            self._pg_upsert_delta_only(cur, table, rows, deleted_keys)
                        else:
                            self._pg_upsert_and_prune(cur, table, rows)
        finally:
            conn.close()

    def _compute_etag(self) -> str:
        """Calcule l'ETag de l'état : révision logique en base, mtime/taille pour data.json."""
        if self._sqlite_enabled or self._pg_enabled:
            # Basé sur la révision logique.
            return f'W/"rev-{int(self._rev or 0)}"'
        try:
            stat = self.path.stat()
            # Un ETag faible suffit pour la revalidation cache, peu coûteux à calculer.
            return f'W/"{int(stat.st_mtime)}-{stat.st_size}"'
        except OSError:
            return 'W/"0-0"'

    @staticmethod
    def _merge_payload(payload: dict) -> dict:
        """Fusionne un payload chargé avec l'état par défaut pour garantir toutes les clés attendues."""
        merged = build_default_state()
        merged.update({k: v for k, v in payload.items() if k in merged})
        merged["auth"]["users"] = payload.get("auth", {}).get("users", merged["auth"]["users"])
        merged["nextId"].update(payload.get("nextId", {}))
        merged["sites"] = payload.get("sites", merged["sites"])
        merged["activeSiteId"] = payload.get("activeSiteId", merged["activeSiteId"])
        merged["ventes"] = payload.get("ventes", merged["ventes"])
        merged["stock"] = payload.get("stock", merged["stock"])
        merged["commandes"] = payload.get("commandes", merged.get("commandes", []))
        merged["stockChecks"] = payload.get("stockChecks", merged.get("stockChecks", []))
        merged["categories"] = payload.get("categories", merged.get("categories", DEFAULT_STATE["categories"]))
        merged["charges"] = payload.get("charges", merged["charges"])
        merged["dayBooks"] = payload.get("dayBooks", merged.get("dayBooks", []))
        merged["purchaseOrders"] = payload.get("purchaseOrders", merged.get("purchaseOrders", []))
        merged["supplierPrices"] = payload.get("supplierPrices", merged.get("supplierPrices", []))
        merged["casiers"] = payload.get("casiers", merged.get("casiers", []))
        merged["casierMouvements"] = payload.get("casierMouvements", merged.get("casierMouvements", []))
        merged["creditRecoveries"] = payload.get("creditRecoveries", merged.get("creditRecoveries", []))
        merged["clientAvoirs"] = payload.get("clientAvoirs", merged.get("clientAvoirs", []))
        merged["loyaltyClients"] = payload.get("loyaltyClients", merged.get("loyaltyClients", []))
        merged["serviceRelay"] = payload.get("serviceRelay", merged.get("serviceRelay", []))
        merged["consignes"] = payload.get("consignes", merged.get("consignes", []))
        merged["staffAuditLog"] = payload.get("staffAuditLog", merged.get("staffAuditLog", []))
        merged["workShifts"] = payload.get("workShifts", merged.get("workShifts", []))
        merged["stockEntrees"] = payload.get("stockEntrees", merged.get("stockEntrees", []))
        merged["stockLosses"] = payload.get("stockLosses", merged.get("stockLosses", []))
        merged["pdjWorkDateBySite"] = payload.get("pdjWorkDateBySite", merged.get("pdjWorkDateBySite", {}))
        for index, site in enumerate(merged["sites"], start=1):
            site.setdefault("prefixeFacture", f"SITE{index}")
            site.setdefault("dualZonePricing", True)
        normalize_auth_users(merged)
        merged["_meta"] = payload.get("_meta") or {"rev": 1, "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        return merged

    def _load_disk_state_fallback(self, *, skip_demo: bool = True) -> dict[str, Any] | None:
        """PostgreSQL/SQLite vide : reprendre data.json ou sauvegarde (ignore la demo si possible)."""
        candidates: list[Path] = []
        if self.path.exists():
            candidates.append(self.path)
        for bp in sorted(BACKUP_DIR.glob("data-*.json"), key=lambda p: p.name, reverse=True)[: max(10, BACKUP_KEEP_COUNT)]:
            if bp not in candidates:
                candidates.append(bp)
        demo_fallback: dict[str, Any] | None = None
        for fp in candidates:
            try:
                payload = json.loads(fp.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(payload, dict) or not payload.get("sites"):
                continue
            if skip_demo and _is_builtin_demo_state(payload):
                if demo_fallback is None:
                    demo_fallback = payload
                continue
            print(f"[startup] Reprise depuis {fp.name}", flush=True)
            return payload
        if demo_fallback is not None:
            print("[startup] Avertissement : seule la copie demo a ete trouvee sur disque.", flush=True)
            return demo_fallback
        return None

    def _load(self) -> dict[str, Any]:
        """Charge l'état initial depuis Postgres, SQLite ou data.json, avec migration et secours."""
        if self._pg_enabled:
            pg_load_ok = True
            # PostgreSQL peut ne pas encore accepter de connexions juste apres un
            # redemarrage simultane (systemd demarre les services dans l'ordre mais
            # n'attend pas que Postgres soit reellement pret). On retente quelques
            # fois avant d'abandonner et de bloquer les ecritures, pour eviter de
            # figer le serveur en mode degrade a cause d'un simple decalage de
            # quelques secondes au demarrage (cf. incident du 24/07/2026).
            attempts = 5
            delay_seconds = 3
            payload: dict[str, Any] = {}
            last_exc: Exception | None = None
            for attempt in range(1, attempts + 1):
                try:
                    payload = self._pg_load()
                    last_exc = None
                    break
                except Exception as exc:
                    last_exc = exc
                    if attempt < attempts:
                        print(
                            f"[postgres] Tentative {attempt}/{attempts} echouee ({exc}), "
                            f"nouvel essai dans {delay_seconds}s...",
                            flush=True,
                        )
                        time.sleep(delay_seconds)
            if last_exc is not None:
                print(f"[postgres] Échec du chargement après {attempts} tentatives ({last_exc}), état par défaut.", flush=True)
                print("[postgres] PROTECTION : aucune écriture ne sera faite sur PostgreSQL jusqu'au redémarrage.", flush=True)
                payload = {}
                pg_load_ok = False
                self._pg_startup_failed = True
            if payload.get("sites"):
                _payload_before = json.dumps(payload, sort_keys=True, default=str)
                payload = migrate_state(payload)
                _was_migrated = json.dumps(payload, sort_keys=True, default=str) != _payload_before
                merged = self._merge_payload(payload)
                if _was_migrated:
                    print("[startup] Migration détectée → écriture PostgreSQL.", flush=True)
                    self._write(merged)
                return merged
            else:
                fallback = self._load_disk_state_fallback()
                if fallback:
                    payload = migrate_state(fallback)
                    merged = self._merge_payload(payload)
                    if pg_load_ok:
                        print("[startup] PostgreSQL vide → état restauré depuis fichier local.", flush=True)
                        self._write(merged)
                    return merged
                print(
                    "[startup] ALERTE : PostgreSQL vide et aucune sauvegarde exploitable — etat demo charge EN MEMOIRE UNIQUEMENT.",
                    flush=True,
                )
                initial = build_default_state()
                # Ne jamais ecraser PostgreSQL avec la demo si des backups existent mais illisibles.
                if pg_load_ok and not list(BACKUP_DIR.glob("data-*.json")):
                    self._write(initial)
                return initial

        if self._sqlite_enabled:
            raw = self._sqlite_get("state")
            if raw:
                try:
                    payload = json.loads(raw)
                except json.JSONDecodeError:
                    payload = build_default_state()
            else:
                payload = build_default_state()
                # Persiste l'état initial (définira _meta)
                self._write(payload)
                return payload

            payload = migrate_state(payload)
            merged = self._merge_payload(payload)
            self._write(merged)
            return merged

        if not self.path.exists():
            initial = build_default_state()
            self._write(initial)
            return initial
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            payload = build_default_state()
            self._write(payload)
            return payload

        payload = migrate_state(payload)
        merged = self._merge_payload(payload)
        self._write(merged)
        return merged

    def _mirror_json_file(self, body: str) -> None:
        """Copie miroir data.json (recuperation si PostgreSQL est vide au prochain demarrage)."""
        tmp_path = self.path.with_suffix(self.path.suffix + ".tmp")
        with open(tmp_path, "w", encoding="utf-8") as _f:
            _f.write(body)
            _f.flush()
            try:
                os.fsync(_f.fileno())
            except OSError:
                pass
        try:
            tmp_path.replace(self.path)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    def _backup_due(self) -> bool:
        """True au plus une fois par BACKUP_MIN_INTERVAL_SECONDS (filet de sécurité
        secondaire ; la persistance primaire n'est jamais throttlée)."""
        now = time.time()
        if now - self._last_backup_ts < BACKUP_MIN_INTERVAL_SECONDS:
            return False
        self._last_backup_ts = now
        return True

    def _write(
        self,
        payload: dict[str, Any],
        changed_keys: set | None = None,
        put_delta: dict[str, bool] | None = None,
        delta_rows: dict[str, list] | None = None,
    ) -> None:
        """Persiste l'état (Postgres, SQLite ou data.json) et déclenche les sauvegardes glissantes."""
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        # Met à jour les métadonnées
        self._rev = int(self._rev or 0) + 1
        self._updated_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        payload["_meta"] = {"rev": self._rev, "updatedAt": self._updated_at}

        if self._pg_enabled:
            try:
                self._pg_write(
                    payload,
                    changed_keys=changed_keys,
                    put_delta=put_delta,
                    delta_rows=delta_rows,
                )
            except Exception as _pg_exc:
                import traceback as _tb
                print(f"[postgres] ERREUR ECRITURE: {type(_pg_exc).__name__}: {_pg_exc}", flush=True)
                _tb.print_exc()
                raise
            # Sauvegarde JSON automatique (rollback possible) — throttlee, la
            # persistance reelle (Postgres) ci-dessus n'est jamais throttlee.
            # Le json.dumps (coûteux sur un état volumineux) n'est calculé que si une
            # sauvegarde est effectivement due, pour ne pas payer ce coût à chaque écriture.
            _HOT_PATCH_KEYS = frozenset({
                "ventes", "stock", "commandes", "casiers", "casierMouvements",
                "clientAvoirs", "nextId", "activeSiteId", "pdjWorkDateBySite",
                "staffAuditLog", "charges", "creditRecoveries", "stockEntrees", "stockLosses",
            })
            if self._backup_due():
                _hot_patch = (
                    changed_keys is not None
                    and changed_keys
                    and changed_keys <= _HOT_PATCH_KEYS
                ) or bool(put_delta)
                if _hot_patch:
                    print("[backup] patch chaud → sauvegarde JSON différée (Postgres OK)", flush=True)
                else:
                    body = json.dumps(payload, ensure_ascii=False)
                    try:
                        stamp = time.strftime("%Y%m%d-%H%M%S")
                        backup_path = BACKUP_DIR / f"data-{stamp}.json"
                        backup_path.write_text(body, encoding="utf-8")
                        backups = sorted(BACKUP_DIR.glob("data-*.json"), key=lambda p: p.name, reverse=True)
                        for old in backups[BACKUP_KEEP_COUNT:]:
                            try:
                                old.unlink()
                            except OSError:
                                pass
                    except OSError:
                        pass
                    try:
                        self._mirror_json_file(body)
                    except OSError as _mirror_exc:
                        print(f"[startup] Miroir data.json ignore : {_mirror_exc}", flush=True)
            self._last_etag = self._compute_etag()
            return

        body = json.dumps(payload, ensure_ascii=False, indent=2)

        if self._sqlite_enabled:
            self._sqlite_set("state", body)
            # Sauvegardes glissantes légères (copie du fichier DB) — throttlées.
            if self._backup_due():
                try:
                    stamp = time.strftime("%Y%m%d-%H%M%S") + f"-{int((time.time() % 1) * 1000):03d}"
                    backup_path = BACKUP_DIR / f"app-{stamp}.sqlite3"
                    if self._sqlite_path.exists():
                        backup_path.write_bytes(self._sqlite_path.read_bytes())
                    backups = sorted(BACKUP_DIR.glob("app-*.sqlite3"), key=lambda p: p.name, reverse=True)
                    for old in backups[BACKUP_KEEP_COUNT:]:
                        try:
                            old.unlink()
                        except OSError:
                            pass
                except OSError:
                    pass
            self._last_etag = self._compute_etag()
            return

        tmp_path = self.path.with_suffix(self.path.suffix + ".tmp")
        # Écriture durable : écrire le tmp, forcer fsync (données réellement sur disque),
        # puis remplacer atomiquement. Évite un data.json tronqué/vide après coupure de courant.
        with open(tmp_path, "w", encoding="utf-8") as _f:
            _f.write(body)
            _f.flush()
            try:
                os.fsync(_f.fileno())
            except OSError:
                pass
        try:
            tmp_path.replace(self.path)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

        # Lightweight rolling backups (keep last N snapshots) — throttlees.
        if self._backup_due():
            try:
                stamp = time.strftime("%Y%m%d-%H%M%S") + f"-{int((time.time() % 1) * 1000):03d}"
                backup_path = BACKUP_DIR / f"data-{stamp}.json"
                backup_path.write_text(body, encoding="utf-8")
                backups = sorted(BACKUP_DIR.glob("data-*.json"), key=lambda p: p.name, reverse=True)
                for old in backups[BACKUP_KEEP_COUNT:]:
                    try:
                        old.unlink()
                    except OSError:
                        pass
            except OSError:
                pass

        self._last_etag = self._compute_etag()

    def etag(self) -> str:
        """Retourne l'ETag courant de l'état, calculé à la dernière écriture."""
        with self._lock:
            return self._last_etag

    def meta(self) -> dict[str, Any]:
        """Retourne la révision courante et la date de dernière mise à jour de l'état."""
        with self._lock:
            return {"rev": int(self._rev or 0), "updatedAt": self._updated_at}

    # Clés "lourdes" (collections potentiellement volumineuses) : quand `keys`
    # est fourni, seules celles présentes y sont calculées/copiées. Sert à
    # éviter un deepcopy + filtrage de tout l'historique sur chaque écriture
    # (update_state) alors que la route HTTP ne renvoie au client que les clés
    # qu'il a lui-même envoyées.
    _HEAVY_STATE_KEYS = (
        "ventes", "stock", "commandes", "stockChecks", "stockEntrees",
        "stockLosses", "dayBooks", "purchaseOrders", "supplierPrices",
        "casiers", "casierMouvements", "creditRecoveries", "clientAvoirs",
        "loyaltyClients", "serviceRelay", "consignes", "charges",
        "staffAuditLog", "workShifts", "restaurantMenu", "ingredientStock",
    )

    def public_state(self, keys: set[str] | None = None) -> dict[str, Any]:
        """Expose l'état complet en deepcopy, sans filtrage par périmètre maquis."""
        with self._lock:
            s = self._state

            def inc(k: str) -> bool:
                """Vrai si la clé doit être incluse dans l'état public complet."""
                return keys is None or k in keys

            out: dict[str, Any] = {
                "meta": {
                    **self.meta(),
                    "historyHotDays": HISTORY_HOT_DAYS,
                    "casierMouvementsMax": CASIER_MOUVEMENTS_MAX,
                },
                "sites": copy.deepcopy(s["sites"]),
                "activeSiteId": s["activeSiteId"],
                "pdjWorkDateBySite": copy.deepcopy(s.get("pdjWorkDateBySite", {})),
                "categories": copy.deepcopy(s.get("categories", DEFAULT_STATE["categories"])),
                "nextId": copy.deepcopy(s["nextId"]),
                "auth": {
                    "users": [
                        {
                            "username": u["username"],
                            "role": u["role"],
                            "allowedSiteIds": u.get("allowedSiteIds", []),
                            "twoFactorEnabled": bool(u.get("twoFactorEnabled", False)),
                            "displayName": str(u.get("displayName", "") or "").strip()[:120],
                            "waPhone": str(u.get("waPhone") or "").strip(),
                            "wa2faEnabled": bool(u.get("wa2faEnabled", False)),
                            "planningPermanent": bool(u.get("planningPermanent", False)),
                        }
                        for u in s["auth"]["users"]
                    ],
                },
            }
            # Bootstrap complet (keys=None) : fenêtre chaude seulement pour l'historique volumineux.
            # Réponses PUT partielles (keys set) : renvoyer tel quel (souvent déjà un delta).
            slim_bootstrap = keys is None
            for k in self._HEAVY_STATE_KEYS:
                if not inc(k):
                    continue
                rows = s.get(k, [])
                if slim_bootstrap and k == "ventes":
                    rows = filter_hot_history_rows(rows, days=HISTORY_HOT_DAYS)
                elif slim_bootstrap and k == "casierMouvements":
                    rows = filter_hot_history_rows(rows, days=HISTORY_HOT_DAYS)
                    if len(rows) > CASIER_MOUVEMENTS_MAX:
                        rows = rows[:CASIER_MOUVEMENTS_MAX]
                elif slim_bootstrap and k == "staffAuditLog" and len(rows) > 800:
                    rows = rows[:800]
                out[k] = copy.deepcopy(rows)
            return out

    def public_state_for_session(
        self, session: dict[str, Any], keys: set[str] | None = None
    ) -> dict[str, Any]:
        """Construit l'état public filtré selon le périmètre maquis (allowedSiteIds) de la session."""
        with self._lock:
            full = self.public_state(keys=keys)
            site_ids = [str(s["id"]) for s in self._state["sites"] if s.get("id")]
            if session_is_superadmin(session, all_site_ids=site_ids):
                payload = dict(full)
                payload["adminBackups"] = json.loads(json.dumps(self.list_backups()))
                return payload
            allowed = session_allowed_sites(session, site_ids)
            if not allowed and site_ids:
                allowed = {site_ids[0]}
            sites = [s for s in self._state["sites"] if str(s.get("id", "")) in allowed]

            def filter_site_rows(rows: list[Any]) -> list[Any]:
                """Ne garde que les lignes dont le maquis effectif est dans le périmètre autorisé."""
                out = []
                for r in rows or []:
                    if not isinstance(r, dict):
                        continue
                    es = row_effective_site_id(r, site_ids, allowed)
                    if es is not None and es in allowed:
                        out.append(r)
                return json.loads(json.dumps(out))

            aid = str(self._state.get("activeSiteId") or "")
            if aid not in allowed and sites:
                aid = str(sites[0].get("id", ""))
            users_out = [
                {
                    "username": u["username"],
                    "role": u["role"],
                    "allowedSiteIds": u.get("allowedSiteIds", []),
                    "twoFactorEnabled": bool(u.get("twoFactorEnabled", False)),
                    "displayName": str(u.get("displayName", "") or "").strip()[:120],
                    "waPhone": str(u.get("waPhone") or "").strip(),
                    "wa2faEnabled": bool(u.get("wa2faEnabled", False)),
                    "planningPermanent": bool(u.get("planningPermanent", False)),
                }
                for u in self._state["auth"]["users"]
                if user_visible_in_public_state(u, session, site_ids)
            ]
            allowed_set = set(allowed)
            pdj_full = self._state.get("pdjWorkDateBySite", {}) or {}
            pdj_filtered = {k: v for k, v in pdj_full.items() if str(k) in allowed_set}

            def inc(k: str) -> bool:
                """Vrai si la clé doit être incluse dans le payload filtré par session."""
                return keys is None or k in keys

            payload: dict[str, Any] = {
                "meta": full["meta"],
                "sites": json.loads(json.dumps(sites)),
                "activeSiteId": aid,
                "pdjWorkDateBySite": json.loads(json.dumps(pdj_filtered)),
                "categories": full["categories"],
                "nextId": full["nextId"],
                "auth": {"users": users_out},
            }
            for k in (
                "ventes", "stock", "commandes", "stockChecks", "stockEntrees",
                "stockLosses", "dayBooks", "purchaseOrders", "supplierPrices",
                "casiers", "casierMouvements", "creditRecoveries", "clientAvoirs",
                "loyaltyClients", "serviceRelay", "consignes", "charges",
                "staffAuditLog", "restaurantMenu", "ingredientStock",
            ):
                if inc(k):
                    payload[k] = filter_site_rows(self._state.get(k, []))
            if inc("workShifts"):
                payload["workShifts"] = filter_work_shifts_for_session(
                    self._state.get("workShifts", []),
                    session,
                    site_ids,
                    allowed,
                )
            bs = resolve_backup_session(session, self)
            if session_can_manage_maquis_backups(bs, all_site_ids=site_ids):
                if session_is_superadmin(bs, all_site_ids=site_ids):
                    payload["adminBackups"] = json.loads(json.dumps(self.list_backups()))
                else:
                    payload["adminBackups"] = json.loads(json.dumps(self.list_backups_for_session(bs)))
            return payload

    def changes(
        self,
        *,
        since: str,
        site_id: str | None = None,
        session: dict[str, Any] | None = None,
        limit: int = 500,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Return incremental changes since an ISO timestamp (UTC)."""
        limit = max(1, min(int(limit), 2000))
        offset = max(0, int(offset))
        with self._lock:
            since_raw = str(since or "").strip()
            if not since_raw:
                since_raw = "1970-01-01T00:00:00Z"
            site_ids_all = [str(s["id"]) for s in self._state.get("sites", []) if s.get("id")]
            allowed_sites: set[str] | None = None
            if session is not None and not session_is_superadmin(session, all_site_ids=site_ids_all):
                allowed_sites = session_allowed_sites(session, site_ids_all)
                if not allowed_sites and site_ids_all:
                    allowed_sites = {site_ids_all[0]}
            commandes_all = []
            for order in self._state.get("commandes", []) or []:
                osid = str(order.get("siteId") or "")
                if allowed_sites is not None and osid not in allowed_sites:
                    continue
                if site_id and osid != site_id:
                    continue
                # Se concentre sur les commandes via QR (changements les plus fréquents).
                if order.get("source") != "qr":
                    continue
                updated = str(order.get("updatedAt") or order.get("createdAt") or "")
                if updated and updated > since_raw:
                    commandes_all.append(order)
            total = len(commandes_all)
            commandes = commandes_all[offset: offset + limit]
            pdj_out: dict[str, str] = {}
            if session is not None:
                site_ids = [str(s["id"]) for s in self._state.get("sites", []) if s.get("id")]
                pdj_full = self._state.get("pdjWorkDateBySite", {}) or {}
                if session_is_superadmin(session, all_site_ids=site_ids):
                    pdj_out = json.loads(json.dumps(_sanitize_pdj_work_date_map(pdj_full, site_ids)))
                else:
                    allowed = session_allowed_sites(session, site_ids)
                    if not allowed and site_ids:
                        allowed = {site_ids[0]}
                    allowed_set = set(allowed)
                    raw_sub = {str(k): v for k, v in pdj_full.items() if str(k) in allowed_set}
                    pdj_out = json.loads(json.dumps(_sanitize_pdj_work_date_map(raw_sub, list(allowed_set))))
            # #region agent log
            if session is not None:
                _dbg_session(
                    "changes_pdj",
                    "A",
                    {
                        "username": str(session.get("username", "")),
                        "role": str(session.get("role", "")),
                        "siteId_param": site_id,
                        "pdj_out": pdj_out,
                        "pdj_full_raw": dict(pdj_full) if session is not None else {},
                    },
                )
            # #endregion
            return {
                "meta": self.meta(),
                "since": since_raw,
                "pdjWorkDateBySite": json.loads(json.dumps(pdj_out)),
                "pagination": {"total": total, "limit": limit, "offset": offset},
                "changes": {
                    "commandes": json.loads(json.dumps(commandes)),
                },
            }

    def list_ventes_page(
        self,
        *,
        session: dict[str, Any],
        site_id: str | None = None,
        date_from: str = "",
        date_to: str = "",
        limit: int = 200,
        offset: int = 0,
        include_archive: bool = True,
    ) -> dict[str, Any]:
        """Historique ventes paginé (fenêtre + archive Postgres si dispo)."""
        limit = max(1, min(int(limit), 1000))
        offset = max(0, int(offset))
        date_from = str(date_from or "").strip()[:10]
        date_to = str(date_to or "").strip()[:10]
        with self._lock:
            site_ids_all = [str(s["id"]) for s in self._state.get("sites", []) if s.get("id")]
            if session_is_superadmin(session, all_site_ids=site_ids_all):
                allowed: set[str] | None = None
            else:
                allowed = session_allowed_sites(session, site_ids_all)
                if not allowed and site_ids_all:
                    allowed = {site_ids_all[0]}
            rows: list[dict[str, Any]] = []
            for v in self._state.get("ventes") or []:
                if not isinstance(v, dict):
                    continue
                osid = str(v.get("siteId") or "")
                if allowed is not None and osid not in allowed:
                    continue
                if site_id and osid != str(site_id):
                    continue
                d = _row_history_date(v)
                if date_from and d and d < date_from:
                    continue
                if date_to and d and d > date_to:
                    continue
                rows.append(v)
            # Archive Postgres (lignes hors RAM)
            if include_archive and self._pg_enabled and not self._pg_startup_failed:
                try:
                    conn = self._pg_connect()
                    try:
                        with conn.cursor() as cur:
                            cur.execute(
                                "SELECT data FROM ventes_archive ORDER BY row_id DESC LIMIT %s",
                                (max(limit + offset, 5000),),
                            )
                            for (data,) in cur.fetchall():
                                v = data if isinstance(data, dict) else json.loads(data)
                                if not isinstance(v, dict):
                                    continue
                                osid = str(v.get("siteId") or "")
                                if allowed is not None and osid not in allowed:
                                    continue
                                if site_id and osid != str(site_id):
                                    continue
                                d = _row_history_date(v)
                                if date_from and d and d < date_from:
                                    continue
                                if date_to and d and d > date_to:
                                    continue
                                rows.append(v)
                    finally:
                        conn.close()
                except Exception as exc:
                    print(f"[archive] lecture ventes_archive ignorée: {exc}", flush=True)
            # Dédup par id+site
            seen: set[tuple[Any, Any]] = set()
            deduped: list[dict[str, Any]] = []
            for v in rows:
                k = (v.get("id"), v.get("siteId"))
                if k in seen:
                    continue
                seen.add(k)
                deduped.append(v)
            deduped.sort(key=lambda r: (_row_history_date(r), str(r.get("id") or "")), reverse=True)
            total = len(deduped)
            page = deduped[offset: offset + limit]
            return {
                "meta": self.meta(),
                "pagination": {"total": total, "limit": limit, "offset": offset},
                "ventes": json.loads(json.dumps(page)),
            }

    def archive_old_history(self, *, days: int = HISTORY_HOT_DAYS) -> dict[str, int]:
        """Déplace ventes / casierMouvements hors fenêtre chaude vers tables archive + purge RAM.

        Sans Postgres : ne purge pas les ventes (pas d'archive durable) ; plafonne seulement
        casierMouvements en mémoire.
        """
        cutoff = (datetime.now(timezone.utc) - timedelta(days=max(1, int(days)))).strftime("%Y-%m-%d")
        moved_ventes = 0
        moved_mvt = 0
        with self._lock:
            hot_ventes: list[Any] = []
            cold_ventes: list[dict[str, Any]] = []
            for v in self._state.get("ventes") or []:
                if not isinstance(v, dict):
                    continue
                d = _row_history_date(v)
                if d and d < cutoff:
                    cold_ventes.append(v)
                else:
                    hot_ventes.append(v)
            hot_mvt: list[Any] = []
            cold_mvt: list[dict[str, Any]] = []
            for m in self._state.get("casierMouvements") or []:
                if not isinstance(m, dict):
                    continue
                d = _row_history_date(m)
                if d and d < cutoff:
                    cold_mvt.append(m)
                else:
                    hot_mvt.append(m)
            if len(hot_mvt) > CASIER_MOUVEMENTS_MAX:
                # Les plus anciens au-delà du plafond partent aussi en archive.
                overflow = hot_mvt[CASIER_MOUVEMENTS_MAX:]
                hot_mvt = hot_mvt[:CASIER_MOUVEMENTS_MAX]
                cold_mvt.extend(overflow)

            if not self._pg_enabled or self._pg_startup_failed:
                # Mode JSON : pas d'archive durable — ne jeter aucune vente.
                if len(self._state.get("casierMouvements") or []) > CASIER_MOUVEMENTS_MAX:
                    self._state["casierMouvements"] = list(self._state["casierMouvements"])[
                        :CASIER_MOUVEMENTS_MAX
                    ]
                    self._write(self._state, changed_keys={"casierMouvements"})
                return {"ventes": 0, "casierMouvements": 0, "cutoff": cutoff}

            if cold_ventes or cold_mvt:
                conn = self._pg_connect()
                try:
                    self._pg_ensure_tables(conn)
                    with conn:
                        with conn.cursor() as cur:
                            if cold_ventes:
                                rows = [
                                    (v.get("id"), v.get("siteId"), json.dumps(v, ensure_ascii=False))
                                    for v in cold_ventes
                                ]
                                psycopg2.extras.execute_values(
                                    cur,
                                    "INSERT INTO ventes_archive(item_id, site_id, data) VALUES %s",
                                    rows,
                                )
                                for v in cold_ventes:
                                    cur.execute(
                                        "DELETE FROM ventes WHERE item_id = %s AND site_id = %s",
                                        (v.get("id"), v.get("siteId")),
                                    )
                                moved_ventes = len(cold_ventes)
                            if cold_mvt:
                                rows = [
                                    (m.get("id"), m.get("siteId"), json.dumps(m, ensure_ascii=False))
                                    for m in cold_mvt
                                ]
                                psycopg2.extras.execute_values(
                                    cur,
                                    "INSERT INTO casier_mouvements_archive(item_id, site_id, data) VALUES %s",
                                    rows,
                                )
                                for m in cold_mvt:
                                    cur.execute(
                                        "DELETE FROM casier_mouvements WHERE item_id = %s AND site_id = %s",
                                        (m.get("id"), m.get("siteId")),
                                    )
                                moved_mvt = len(cold_mvt)
                finally:
                    conn.close()

                self._state["ventes"] = hot_ventes
                self._state["casierMouvements"] = hot_mvt
                # PG déjà à jour (INSERT archive + DELETE) — pas de prune full-table.
                self._rev = int(self._rev or 0) + 1
                self._updated_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                self._state["_meta"] = {"rev": self._rev, "updatedAt": self._updated_at}
                self._last_etag = self._compute_etag()
                print(
                    f"[archive] cutoff={cutoff} ventes={moved_ventes} mouvements={moved_mvt}",
                    flush=True,
                )
            return {"archivedVentes": moved_ventes, "archivedCasierMouvements": moved_mvt, "cutoff": cutoff}

    def _apply_recovery_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Fusionne un snapshot complet (data.json ou backups/data-*.json) dans le stockage actif."""
        payload = migrate_state(payload)
        merged = build_default_state()
        merged.update({k: v for k, v in payload.items() if k in merged})
        merged["auth"]["users"] = payload.get("auth", {}).get("users", merged["auth"]["users"])
        merged["nextId"].update(payload.get("nextId", {}))
        merged["sites"] = payload.get("sites", merged["sites"])
        merged["activeSiteId"] = payload.get("activeSiteId", merged["activeSiteId"])
        merged["ventes"] = payload.get("ventes", merged["ventes"])
        merged["stock"] = payload.get("stock", merged["stock"])
        merged["commandes"] = payload.get("commandes", merged.get("commandes", []))
        merged["stockChecks"] = payload.get("stockChecks", merged.get("stockChecks", []))
        merged["dayBooks"] = payload.get("dayBooks", merged.get("dayBooks", []))
        merged["purchaseOrders"] = payload.get("purchaseOrders", merged.get("purchaseOrders", []))
        merged["supplierPrices"] = payload.get("supplierPrices", merged.get("supplierPrices", []))
        merged["casiers"] = payload.get("casiers", merged.get("casiers", []))
        merged["casierMouvements"] = payload.get("casierMouvements", merged.get("casierMouvements", []))
        merged["creditRecoveries"] = payload.get("creditRecoveries", merged.get("creditRecoveries", []))
        merged["clientAvoirs"] = payload.get("clientAvoirs", merged.get("clientAvoirs", []))
        merged["loyaltyClients"] = payload.get("loyaltyClients", merged.get("loyaltyClients", []))
        merged["serviceRelay"] = payload.get("serviceRelay", merged.get("serviceRelay", []))
        merged["consignes"] = payload.get("consignes", merged.get("consignes", []))
        merged["staffAuditLog"] = payload.get("staffAuditLog", merged.get("staffAuditLog", []))
        merged["stockEntrees"] = payload.get("stockEntrees", merged.get("stockEntrees", []))
        merged["stockLosses"] = payload.get("stockLosses", merged.get("stockLosses", []))
        merged["workShifts"] = payload.get("workShifts", merged.get("workShifts", []))
        merged["pdjWorkDateBySite"] = payload.get("pdjWorkDateBySite", merged.get("pdjWorkDateBySite", {}))
        merged["categories"] = payload.get("categories", merged.get("categories", DEFAULT_STATE["categories"]))
        merged["charges"] = payload.get("charges", merged["charges"])
        for index, site in enumerate(merged["sites"], start=1):
            site.setdefault("prefixeFacture", f"SITE{index}")
            site.setdefault("dualZonePricing", True)
        normalize_auth_users(merged)
        self._state = merged
        self._write(self._state)
        return self.public_state()

    def restore_from_json_file(self) -> dict[str, Any]:
        """Admin recovery: load DATA_FILE and overwrite current storage."""
        with self._lock:
            try:
                payload = json.loads(DATA_FILE.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                raise ValueError("Impossible de lire data.json.")
            return self._apply_recovery_payload(payload)

    def restore_from_backup_file(self, backup_filename: str) -> dict[str, Any]:
        """Admin recovery: restauration complete depuis backups/data-*.json (ou copie SQLite)."""
        with self._lock:
            payload = load_backup_state_payload(backup_filename)
            if not payload.get("sites"):
                raise ValueError("Cette sauvegarde ne contient aucun maquis.")
            return self._apply_recovery_payload(payload)

    def qr_verify_secret(self) -> str:
        """Secret serveur (jamais expose au client) signant les liens de verification QR de solde."""
        with self._lock:
            return str(self._state.get("qrVerifySecret") or "")

    def credit_verify_info(self, site_id: str, debtor_key: str) -> dict[str, Any] | None:
        """Lecture seule : solde du dû actuel d'un debiteur sur un maquis, pour la page de
        verification publique scannee depuis le QR code d'une facture (cf. credit_outstanding_for_debtor)."""
        with self._lock:
            site = next((s for s in self._state.get("sites", []) if str(s.get("id")) == site_id), None)
            if site is None:
                return None
            outstanding = credit_outstanding_for_debtor(self._state, site_id, debtor_key)
            return {"siteName": str(site.get("nom") or ""), "outstanding": outstanding}

    def order_verify_info(self, site_id: str, order_id: int) -> dict[str, Any] | None:
        """Lecture seule : statut de paiement courant d'une commande, pour la page de
        verification publique scannee depuis le QR code du ticket (cf. order_verify_status)."""
        with self._lock:
            site = next((s for s in self._state.get("sites", []) if str(s.get("id")) == site_id), None)
            if site is None:
                return None
            info = order_verify_status(self._state, site_id, order_id)
            return {"siteName": str(site.get("nom") or ""), **(info or {})}

    def wave_order_context(
        self, site_id: str, order_id: int, *, table: str | None = None, client: str | None = None
    ) -> dict[str, Any] | None:
        """Montant à payer par Wave, recalculé depuis les lignes de la commande (jamais depuis le client).

        Avec table/client (page commande QR) : la commande doit appartenir à ce client sur
        cette table, même règle que public_orders (anti-IDOR)."""
        with self._lock:
            site = next((s for s in self._state.get("sites", []) if str(s.get("id")) == site_id), None)
            if site is None:
                return None
            if table is not None:
                label = table.strip() or "Comptoir"
                client_label = str(client or "").strip()
                order = next((
                    o for o in self._state.get("commandes", []) or []
                    if str(o.get("siteId", "")) == site_id and int(o.get("id") or -1) == order_id
                ), None)
                if not client_label or order is None or order.get("table") != label or order.get("client") != client_label:
                    return None
            info = order_verify_status(self._state, site_id, order_id) or {}
            row = next((
                o for o in self._state.get("commandes", []) or []
                if str(o.get("siteId", "")) == site_id and int(o.get("id") or -1) == order_id
            ), None) or {}
            return {
                "siteName": str(site.get("nom") or ""),
                "orderKey": str(row.get("createdAt") or ""),
                "paid": bool(info.get("paid")),
                "total": float(info.get("total") or 0),
                "status": str(info.get("status") or ""),
            }

    def table_verify_info(self, site_id: str, table: str) -> dict[str, Any] | None:
        """Lecture seule : commandes en cours/recemment facturees sur une table, pour la page
        de verification QR de table (cf. table_verify_entries)."""
        with self._lock:
            site = next((s for s in self._state.get("sites", []) if str(s.get("id")) == site_id), None)
            if site is None:
                return None
            entries = table_verify_entries(self._state, site_id, table)
            return {"siteName": str(site.get("nom") or ""), "entries": entries}

    def public_menu(self, site_id: str, location: str = "Intérieur") -> dict[str, Any] | None:
        """Construit le menu public (articles en stock, prix selon zone) consultable via QR code."""
        with self._lock:
            site = next((item for item in self._state["sites"] if item.get("id") == site_id), None)
            if not site:
                return None
            eff_location = location if site_uses_dual_zone_pricing(site) else "Intérieur"
            reserved = reserved_bottles_for_site(site_id, self._state.get("commandes", []) or [])
            stock_by_article = stock_total_by_article(site_id, self._state.get("stock", []) or [])
            available_by_article = {
                k: max(0, stock_by_article.get(k, 0) - reserved.get(k, 0))
                for k in stock_by_article.keys()
            }

            # Déduplique les articles du menu par clé (article::packSize). Évite les doublons
            # quand le stock contient le même article plusieurs fois.
            by_key: dict[str, dict[str, Any]] = {}
            for item in self._state["stock"]:
                if item.get("siteId") != site_id:
                    continue
                article_key = str(item.get("article", "")).strip().lower()
                if not article_key:
                    continue
                for format_data in sale_formats(item):
                    prix = price_for_format(format_data, eff_location)
                    if prix <= 0:
                        continue
                    pack_size = max(1, int(format_data["quantite"]))
                    # N'affiche que les articles servables maintenant (au moins une unité/lot disponible).
                    if available_by_article.get(article_key, 0) < pack_size:
                        continue
                    key = f"{item.get('article', '')}::{pack_size}"
                    candidate = {
                        "key": key,
                        "article": item.get("article", ""),
                        "cat": item.get("cat", "Autres"),
                        "prix": prix,
                        "packSize": pack_size,
                        "formatQuantite": pack_size,
                        # Bottles disponibles pour cet article (apres reservations commandes ouvertes).
                        "availableBottles": int(available_by_article.get(article_key, 0)),
                    }
                    existing = by_key.get(key)
                    # En cas de doublons, garde le prix le plus élevé (plus sûr que de sous-facturer).
                    if existing is None or float(candidate.get("prix") or 0) > float(existing.get("prix") or 0):
                        by_key[key] = candidate

            menu = list(by_key.values())
            menu.sort(key=lambda item: (item["cat"], item["article"], int(item.get("packSize") or 1)))
            return {"site": json.loads(json.dumps(site)), "menu": menu, "location": eff_location}

    def create_public_order(
        self,
        *,
        site_id: str,
        client: str,
        table_label: str,
        note: str,
        location: str = "Intérieur",
        items: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Crée ou fusionne une commande client via QR code, avec vérification de stock disponible."""
        # Bornes anti-abus : entrée publique non authentifiée (limiter le nombre de lignes
        # et la longueur des champs texte pour éviter charges/stockage abusifs).
        items = items[:50] if isinstance(items, list) else []
        client = str(client or "")[:80]
        table_label = str(table_label or "")[:80]
        note = str(note or "")[:500]
        location = str(location or "Intérieur")[:40]
        with self._lock:
            site = next((item for item in self._state["sites"] if item.get("id") == site_id), None)
            if not site:
                raise ValueError("Maquis introuvable.")

            stock_rows = [item for item in self._state.get("stock", []) if item.get("siteId") == site_id]
            stock_items = {
                str(item.get("article", "")).strip().lower(): item
                for item in stock_rows
                if str(item.get("article", "")).strip()
            }
            stock_totals = stock_total_by_article(site_id, stock_rows)
            reserved_totals = reserved_bottles_for_site(site_id, self._state.get("commandes", []) or [])
            lignes = []
            requested: dict[str, int] = {}
            for raw_item in items:
                article = str(raw_item.get("article", "")).strip()
                qty = int(raw_item.get("qty") or 0)
                requested_format = int(raw_item.get("formatQuantite") or raw_item.get("packSize") or 0)
                if not article or qty <= 0:
                    continue
                stock_item = stock_items.get(article.lower())
                if not stock_item:
                    continue
                formats = sale_formats(stock_item)
                selected_format = next((fmt for fmt in formats if fmt["quantite"] == requested_format), None) or (formats[0] if formats else None)
                if not selected_format:
                    continue
                bottles = qty * int(selected_format["quantite"])
                key = article.lower()
                total_stock = stock_totals.get(key, 0)
                available = max(0, total_stock - reserved_totals.get(key, 0) - requested.get(key, 0))
                if available < bottles:
                    raise ValueError(f"Stock insuffisant pour {stock_item.get('article', article)}. Disponible: {available}.")
                requested[key] = requested.get(key, 0) + bottles
                eff_location = location if site_uses_dual_zone_pricing(site) else "Intérieur"
                prix = price_for_format(selected_format, eff_location)
                if prix <= 0:
                    continue
                lignes.append({
                    "id": self._state["nextId"]["ligneCommande"],
                    "date": time.strftime("%Y-%m-%d"),
                    "article": stock_item.get("article", article),
                    "cat": stock_item.get("cat", "Autres"),
                    "location": eff_location,
                    "formatQuantite": int(selected_format["quantite"]),
                    "prix": prix,
                    "qty": qty,
                    "remise": 0,
                    "paiement": "A regler",
                    "note": note.strip(),
                })
                self._state["nextId"]["ligneCommande"] += 1

            if not lignes:
                raise ValueError("Aucun article valide dans la commande.")

            label = table_label.strip() or "Comptoir"
            client_label = client.strip() or label
            existing_order = next((
                item for item in self._state.get("commandes", [])
                if item.get("siteId") == site_id
                and item.get("source") == "qr"
                and item.get("table") == label
                and item.get("client") == client_label
                and item.get("status") not in ("Paye", "Payé", "Annule", "Annulé")
            ), None)
            if existing_order:
                # Réserve hors cette commande : sinon on soustrait deux fois les lignes déjà présentes.
                reserved_other = reserved_bottles_for_site_excluding_order(
                    site_id,
                    self._state.get("commandes", []) or [],
                    int(existing_order.get("id") or 0) or None,
                )
                # Garantit que les commandes fusionnées ne dépassent pas le stock physique, même avec des lignes en double / quantités cumulées.
                merge_requested = dict(requested)
                for line in existing_order.get("lignes", []) or []:
                    k = str(line.get("article", "")).strip().lower()
                    if not k:
                        continue
                    pack_size = int(line.get("formatQuantite") or line.get("packSize") or 1)
                    merge_requested[k] = merge_requested.get(k, 0) + (int(line.get("qty") or 0) * max(1, pack_size))
                for k, bottles in merge_requested.items():
                    total_stock = stock_totals.get(k, 0)
                    available_merge = max(0, total_stock - reserved_other.get(k, 0))
                    if bottles > available_merge:
                        article_label = (stock_items.get(k) or {}).get("article") or k
                        raise ValueError(f"Stock insuffisant pour {article_label}. Disponible: {available_merge}.")
                existing_order.setdefault("lignes", []).extend(lignes)
                existing_order["date"] = time.strftime("%Y-%m-%d")
                existing_order["updatedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                if note.strip():
                    existing_order["note"] = f"{existing_order.get('note', '')} | {note.strip()}".strip(" |")
                self._write(self._state)
                merged_snap = json.loads(json.dumps(existing_order))
                notify_qr_order_created_async(site, merged_snap, self._state.get("auth", {}).get("users", []), self._state.get("workShifts", []))
                return merged_snap

            order_id = self._state["nextId"]["commande"]
            self._state["nextId"]["commande"] += 1
            order = {
                "id": order_id,
                "siteId": site_id,
                "client": client_label,
                "date": time.strftime("%Y-%m-%d"),
                "createdAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "status": "En attente",
                "type": "sur-place",
                "server": "Client QR",
                "note": f"QR {label}" + (f" · {note.strip()}" if note.strip() else ""),
                "source": "qr",
                "table": label,
                "lignes": lignes,
            }
            self._state["commandes"].insert(0, order)
            self._write(self._state)
            new_snap = json.loads(json.dumps(order))
            notify_qr_order_created_async(site, new_snap, self._state.get("auth", {}).get("users", []), self._state.get("workShifts", []))
            return new_snap

    def public_orders(self, site_id: str, table_label: str, client: str = "") -> dict[str, Any]:
        """Liste les commandes en cours et factures réglées d'un client identifié sur une table."""
        with self._lock:
            label = table_label.strip() or "Comptoir"
            client_label = client.strip()
            # Le client doit être identifié pour voir ses commandes
            if not client_label:
                return {"orders": [], "totalDue": 0, "totalPaid": 0}

            open_orders = []
            for order in self._state.get("commandes", []):
                if order.get("siteId") != site_id:
                    continue
                if order.get("table") != label:
                    continue
                # Correspondance client stricte uniquement — ne jamais montrer les commandes d'un autre client
                if order.get("client") != client_label:
                    continue
                total = sum((float(line.get("prix") or 0) * float(line.get("qty") or 0) - float(line.get("remise") or 0)) for line in order.get("lignes", []))
                open_orders.append({
                    "id": order.get("id"),
                    "client": order.get("client", client_label),
                    "table": label,
                    "date": order.get("date", ""),
                    "status": order.get("status", "En attente"),
                    "paid": False,
                    "total": total,
                    "items": len(order.get("lignes", [])),
                    "lignes": [
                        {
                            "article": line.get("article", ""),
                            "cat": line.get("cat", ""),
                            "qty": line.get("qty", 0),
                            "prix": line.get("prix", 0),
                            "remise": line.get("remise", 0),
                            "formatQuantite": line.get("formatQuantite") or line.get("packSize") or 1,
                        }
                        for line in order.get("lignes", [])
                    ],
                })

            invoices: dict[str, dict[str, Any]] = {}
            for sale in self._state.get("ventes", []):
                if sale.get("siteId") != site_id:
                    continue
                sale_client = str(sale.get("client", ""))
                sale_table = str(sale.get("table", ""))
                # Correspondance stricte : la table ET le client doivent correspondre
                if sale_table != label or sale_client != client_label:
                    continue
                key = sale.get("factureNumber") or f"VENTE-{sale.get('id')}"
                invoice = invoices.setdefault(key, {
                    "id": key,
                    "client": sale_client,
                    "table": label,
                    "date": sale.get("date", ""),
                    "status": "Reglee",
                    "paid": True,
                    "total": 0,
                    "items": 0,
                    "lignes": [],
                })
                invoice["total"] += float(sale.get("prix") or 0) * float(sale.get("qty") or 0) - float(sale.get("remise") or 0)
                invoice["items"] += 1
                invoice["lignes"].append({
                    "article": sale.get("article", ""),
                    "cat": sale.get("cat", ""),
                    "qty": sale.get("qty", 0),
                    "prix": sale.get("prix", 0),
                    "remise": sale.get("remise", 0),
                    "formatQuantite": sale.get("formatQuantite") or sale.get("packSize") or 1,
                })

            orders = open_orders + list(invoices.values())
            total_due = sum(item["total"] for item in open_orders)
            total_paid = sum(item["total"] for item in invoices.values())
            return {"orders": json.loads(json.dumps(orders)), "totalDue": total_due, "totalPaid": total_paid}

    def verify_credentials(self, username: str, password: str) -> dict[str, Any] | None:
        """Authentifie un utilisateur (mot de passe, promotion superadmin global) et renvoie son profil d'accès."""
        un_in = str(username or "").strip()
        key_in = un_in.casefold()
        with self._lock:
            all_site_ids = [site["id"] for site in self._state["sites"]]
            for user in self._state["auth"]["users"]:
                stored = str(user.get("username", "")).strip()
                if not stored:
                    continue
                key_stored = stored.casefold()
                try:
                    user_match = hmac.compare_digest(key_stored, key_in)
                except (TypeError, ValueError):
                    user_match = key_stored == key_in
                if not user_match:
                    continue
                if not verify_password(password, user.get("passwordHash", "")):
                    continue
                if password_needs_upgrade(user.get("passwordHash", "")):
                    user["passwordHash"] = hash_password(password)
                    self._write(self._state)
                allowed = [sid for sid in user.get("allowedSiteIds", all_site_ids) if sid in all_site_ids] or all_site_ids[:1]
                role = str(user.get("role", ""))
                if str(user.get("username", "")).strip().lower() in ("admin", "tanoh"):
                    role = "superadmin"
                    allowed = list(all_site_ids)
                    prev_sites = [str(x) for x in (user.get("allowedSiteIds") or [])]
                    if user.get("role") != "superadmin" or prev_sites != [str(x) for x in all_site_ids]:
                        user["role"] = "superadmin"
                        user["allowedSiteIds"] = list(all_site_ids)
                        self._write(self._state)
                elif role == "superadmin":
                    allowed = [sid for sid in user.get("allowedSiteIds", all_site_ids) if sid in all_site_ids] or all_site_ids[:1]
                elif role == "admin":
                    allowed = [
                        str(sid)
                        for sid in user.get("allowedSiteIds", all_site_ids)
                        if str(sid) in all_site_ids
                    ] or (all_site_ids[:1] if all_site_ids else [])
                gs = compute_global_superadmin(str(user.get("username", "")), role, allowed, all_site_ids)
                return {
                    "username": user["username"],
                    "role": role,
                    "allowedSiteIds": allowed,
                    "globalSuperadmin": gs,
                }
        return None

    def update_state(self, payload: dict[str, Any], session: dict[str, Any]) -> dict[str, Any]:
        """Applique une mise à jour partielle de l'état, filtrée selon le périmètre maquis de la session."""
        with self._lock:
            put_delta: dict[str, bool] = {}
            payload.pop("_casiersDelta", None)
            raw_delta = payload.pop("_putDelta", None)
            if isinstance(raw_delta, dict):
                put_delta = {str(k): bool(v) for k, v in raw_delta.items()}
            # Conserver les lignes delta AVANT merge (pour écriture PG row-only).
            delta_rows: dict[str, list] = {}
            for _dk, _on in put_delta.items():
                if _on and _dk in payload and isinstance(payload.get(_dk), list):
                    delta_rows[_dk] = list(payload[_dk])
            current = self._state
            site_ids = [site.get("id") for site in current["sites"] if site.get("id")]
            sid_list = [str(s) for s in site_ids]
            is_super = session_is_superadmin(session, all_site_ids=sid_list)

            if is_super:
                if "sites" in payload:
                    current["sites"] = payload["sites"]
                site_ids = [site.get("id") for site in current["sites"] if site.get("id")]
                req_aid = payload.get("activeSiteId", current.get("activeSiteId"))
                if req_aid in site_ids:
                    current["activeSiteId"] = req_aid
                elif current.get("activeSiteId") in site_ids:
                    current["activeSiteId"] = current["activeSiteId"]
                else:
                    current["activeSiteId"] = site_ids[0] if site_ids else None
                if payload.get("activeSiteId") is not None and req_aid not in site_ids and site_ids:
                    audit_log(
                        "active_site_rejected",
                        {"requested": str(req_aid), "username": str(session.get("username", ""))},
                    )
                # Patch partiel : ne remplacer une collection que si elle est dans le payload
                # (évite d'écraser ventes/charges/etc. avec [] quand le client n'envoie que le stock).
                if "workShifts" in payload:
                    if str(session.get("role", "")).strip().lower() == "serveuse":
                        payload.pop("workShifts", None)  # ignorer silencieusement pour les serveuses
                    auth_users_sa = list(current.get("auth", {}).get("users", []))
                    allowed_sa = set(sid_list)
                    ws_snapshot = bool(payload.get("workShiftsScopedSnapshot"))
                    current["workShifts"] = merge_work_shifts_scoped(
                        current.get("workShifts", []),
                        payload["workShifts"],
                        session,
                        allowed_sa,
                        sid_list,
                        auth_users_sa,
                        snapshot=ws_snapshot,
                    )
                    audit_log(
                        "work_shifts_put",
                        {
                            "username": str(session.get("username", "")),
                            "incoming": len(payload.get("workShifts") or []),
                            "stored": len(current.get("workShifts") or []),
                            "snapshot": ws_snapshot,
                        },
                    )
                _GLOBAL_PATCH_KEYS = [
                    "ventes", "stock", "commandes", "stockChecks", "dayBooks",
                    "purchaseOrders", "supplierPrices", "casiers", "casierMouvements",
                    "creditRecoveries", "clientAvoirs", "loyaltyClients", "consignes", "charges", "staffAuditLog",
                    "stockEntrees", "stockLosses", "restaurantMenu", "ingredientStock", "serviceRelay",
                ]
                _old_sc_snap_g: dict[str, dict[str, Any]] = (
                    {str(r.get("id", "")): copy.deepcopy(r) for r in (current.get("stockChecks") or []) if isinstance(r, dict) and r.get("id")}
                    if "stockChecks" in payload else {}
                )
                _old_stock_snap_g: dict[tuple[str, str], int] = (
                    {(str(r.get("siteId", "")), str(r.get("article", "")).lower()): stock_total(r) for r in (current.get("stock") or []) if isinstance(r, dict)}
                )
                _before_put_g = snapshot_before_put(current)
                _mov_before_g = {
                    "ventes": _movement_bottle_map(current.get("ventes"), "vente"),
                    "stockEntrees": _movement_bottle_map(current.get("stockEntrees"), "entree"),
                    "stockLosses": _movement_bottle_map(current.get("stockLosses"), "perte"),
                }
                for _key in _GLOBAL_PATCH_KEYS:
                    if _key not in payload:
                        continue
                    # Toujours fusionner par id (même superadmin) : un client scoped ou un
                    # instantané partiel ne doit jamais remplacer toute la table en RAM/PG.
                    if _key == "casiers":
                        current["casiers"] = casier_sync.merge_casier_rows(
                            current.get("casiers"),
                            payload["casiers"],
                            lambda r: row_effective_site_id(r, sid_list, set(sid_list)),
                            set(sid_list),
                        )
                    elif _key == "ventes" and put_delta.get("ventes"):
                        current[_key] = merge_scoped_rows(
                            current.get(_key, []),
                            payload[_key],
                            set(sid_list),
                            sid_list,
                        )
                    elif _key == "ventes":
                        current[_key] = merge_ventes_scoped(
                            current.get(_key, []),
                            payload[_key],
                            set(sid_list),
                            sid_list,
                        )
                    elif _key == "commandes" and put_delta.get("commandes"):
                        current[_key] = merge_scoped_rows(
                            current.get(_key, []),
                            payload[_key],
                            set(sid_list),
                            sid_list,
                        )
                    elif _key == "commandes":
                        current[_key] = merge_commandes_scoped(
                            current.get(_key, []),
                            payload[_key],
                            set(sid_list),
                            sid_list,
                            ventes=current.get("ventes", []),
                        )
                    elif _key == "stock":
                        current[_key] = merge_stock_rows(
                            current.get(_key, []),
                            payload[_key],
                            set(sid_list),
                            sid_list,
                            allow_absolute=session_may_set_stock_qty_absolute(session),
                        )
                    else:
                        current[_key] = merge_scoped_rows(
                            current.get(_key, []),
                            payload[_key],
                            set(sid_list),
                            sid_list,
                        )
                sync_stock_with_movements(current, _mov_before_g)
                if "pdjWorkDateBySite" in payload:
                    current["pdjWorkDateBySite"] = _sanitize_pdj_work_date_map(
                        payload.get("pdjWorkDateBySite") or {},
                        site_ids,
                    )
                if "categories" in payload:
                    current["categories"] = payload.get("categories", DEFAULT_STATE["categories"])
                if "nextId" in payload:
                    current["nextId"] = merge_next_id_dict(current.get("nextId", {}), payload.get("nextId"))
                sync_casiers_after_put(
                    current, _before_put_g, _mov_before_g, session, payload, put_delta, delta_rows,
                )

                auth_payload = payload.get("auth", {})
                users_payload = auth_payload.get("users")
                is_partial_users = bool(auth_payload.get("partial"))
                if isinstance(users_payload, list):
                    existing_by_name = {u["username"]: u for u in current["auth"]["users"]}
                    new_users = []
                    payload_usernames: set[str] = set()
                    for user_data in users_payload:
                        username = str(user_data.get("username", "")).strip()
                        role = str(user_data.get("role", "serveuse"))
                        if username.strip().lower() == "admin":
                            role = "superadmin"
                        if not username or role not in VALID_USER_ROLES:
                            continue
                        payload_usernames.add(username.lower())
                        password = str(user_data.get("password", "")).strip()
                        if password:
                            password_hash = hash_password(password)
                        elif username in existing_by_name:
                            password_hash = existing_by_name[username]["passwordHash"]
                        else:
                            password_hash = hash_password("serveuse123")
                        raw = user_data.get("allowedSiteIds")
                        if raw is not None:
                            allowed = [sid for sid in raw if sid in site_ids] or site_ids[:1]
                        elif username in existing_by_name:
                            allowed = [sid for sid in existing_by_name[username].get("allowedSiteIds", []) if sid in site_ids] or site_ids[:1]
                        else:
                            allowed = site_ids[:1]
                        if username.strip().lower() == "admin":
                            allowed = list(site_ids)
                        existing = existing_by_name.get(username, {})
                        dn_sup = str(user_data.get("displayName", existing.get("displayName", "")) or "").strip()[:120]
                        wa_sup = _normalize_international_phone(str(user_data.get("waPhone", existing.get("waPhone", "")) or "").strip())
                        user_entry: dict[str, Any] = {
                            "username": username,
                            "passwordHash": password_hash,
                            "role": role,
                            "allowedSiteIds": allowed,
                            "twoFactorEnabled": existing.get("twoFactorEnabled", False),
                            "wa2faEnabled": bool(user_data.get("wa2faEnabled", existing.get("wa2faEnabled", False))),
                            "displayName": dn_sup,
                        }
                        if password:
                            if str(session.get("username", "")) == username:
                                user_entry["passwordChangedAt"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                                user_entry["mustChangePassword"] = False
                            else:
                                user_entry["passwordChangedAt"] = PASSWORD_FORCE_CHANGE_AT
                                user_entry["mustChangePassword"] = True
                        else:
                            if existing.get("passwordChangedAt"):
                                user_entry["passwordChangedAt"] = existing.get("passwordChangedAt")
                            if "mustChangePassword" in existing:
                                user_entry["mustChangePassword"] = bool(existing.get("mustChangePassword"))
                        if wa_sup:
                            user_entry["waPhone"] = wa_sup
                        user_entry["planningPermanent"] = _user_planning_permanent(user_data, existing)
                        if existing.get("twoFactorSecret"):
                            user_entry["twoFactorSecret"] = existing["twoFactorSecret"]
                        new_users.append(_preserve_user_license_fields(existing, user_entry))
                    if is_partial_users:
                        # Mise à jour partielle (profil) : conserver les utilisateurs absents du payload
                        for eu in current["auth"]["users"]:
                            eu_un = str(eu.get("username", "")).strip().lower()
                            if eu_un and eu_un not in payload_usernames:
                                new_users.append(eu)
                    if not new_users:
                        raise ValueError("Aucun utilisateur valide.")
                    if not any(u["role"] in ("superadmin", "admin", "manager") for u in new_users):
                        raise ValueError("Au moins un super administrateur, administrateur de maquis ou gerant est obligatoire.")
                    old_snap = {
                        str(u.get("username", "")).strip(): json.loads(json.dumps(u))
                        for u in current["auth"]["users"]
                        if isinstance(u, dict) and str(u.get("username", "")).strip()
                    }
                    invalidate_sessions_on_auth_changes(old_snap, new_users)
                    current["auth"]["users"] = new_users
                if current["activeSiteId"] not in site_ids and site_ids:
                    current["activeSiteId"] = site_ids[0]

                self._write(
                    current,
                    changed_keys=set(payload.keys()),
                    put_delta=put_delta,
                    delta_rows=delta_rows,
                )
                _sites_by_id_g = {str(s.get("id", "")): s for s in (current.get("sites") or []) if isinstance(s, dict)}
                _auth_g = current.get("auth", {}).get("users", [])
                if "stockChecks" in payload:
                    _trigger_stockcheck_wa_notifications(current.get("stockChecks") or [], _old_sc_snap_g, _sites_by_id_g, _auth_g, current.get("ventes") or [], current.get("stock") or [])
                if "stock" in payload:
                    _trigger_stock_alert_wa_notifications(current.get("stock") or [], _old_stock_snap_g, _sites_by_id_g, _auth_g)
                return self.public_state(keys=set(payload.keys()))

            allowed = session_allowed_sites(session, sid_list)
            if not allowed:
                raise ValueError("Session sans maquis autorise.")

            validate_serveuse_pdj_payload(session, payload)

            # Restrictions par rôle : supprimer silencieusement les collections non autorisées.
            # - serveuse  : ventes + commandes + dayBooks uniquement
            # - manager/admin : tout sauf sites/auth (gérés séparément)
            # - rôle inconnu  : aucune écriture de collection
            _role_str = str(session.get("role", "")).strip().lower()
            # Encaissement d'une commande (finalizeOrder) met a jour stock + casiers :
            # ces cles doivent etre autorisees en ecriture pour les serveuses.
            _SERVEUSE_WRITE = frozenset({
                "ventes", "commandes", "dayBooks",
                "stock", "casiers", "casierMouvements", "staffAuditLog",
                "creditRecoveries", "clientAvoirs", "loyaltyClients", "serviceRelay",
            })
            _MANAGER_WRITE = frozenset({
                "ventes", "stock", "commandes", "stockChecks", "dayBooks",
                "purchaseOrders", "supplierPrices", "casiers", "casierMouvements",
                "creditRecoveries", "clientAvoirs", "loyaltyClients", "serviceRelay", "consignes", "charges", "staffAuditLog",
                "stockEntrees", "stockLosses", "workShifts",
            })
            if _role_str == "serveuse":
                _role_write_allowed = _SERVEUSE_WRITE
            elif _role_str in ("manager", "admin"):
                _role_write_allowed = _MANAGER_WRITE
            else:
                _role_write_allowed = frozenset()

            # Ne merger une collection que si elle est explicitement presente dans le payload.
            # Si elle est absente (patch partiel), conserver la valeur courante intacte.
            _SCOPED_KEYS = [
                "ventes", "stock", "commandes", "stockChecks", "dayBooks",
                "purchaseOrders", "supplierPrices", "casiers", "casierMouvements",
                "creditRecoveries", "clientAvoirs", "loyaltyClients", "serviceRelay", "consignes", "charges", "staffAuditLog",
                "stockEntrees", "stockLosses", "workShifts",
            ]
            # Retirer du payload les clés que le rôle ne peut pas écrire
            for _rk in [k for k in list(payload.keys()) if k in _MANAGER_WRITE and k not in _role_write_allowed]:
                payload.pop(_rk, None)
            _old_sc_snap: dict[str, dict[str, Any]] = (
                {str(r.get("id", "")): copy.deepcopy(r) for r in (current.get("stockChecks") or []) if isinstance(r, dict) and r.get("id")}
                if "stockChecks" in payload else {}
            )
            _old_stock_snap: dict[tuple[str, str], int] = (
                {(str(r.get("siteId", "")), str(r.get("article", "")).lower()): stock_total(r) for r in (current.get("stock") or []) if isinstance(r, dict)}
            )
            _before_put = snapshot_before_put(current)
            _mov_before = {
                "ventes": _movement_bottle_map(current.get("ventes"), "vente"),
                "stockEntrees": _movement_bottle_map(current.get("stockEntrees"), "entree"),
                "stockLosses": _movement_bottle_map(current.get("stockLosses"), "perte"),
            }
            if "workShifts" in payload:
                if str(session.get("role", "")).strip().lower() == "serveuse":
                    payload.pop("workShifts", None)  # ignorer silencieusement pour les serveuses
            auth_users = list(current.get("auth", {}).get("users", []))
            ws_snapshot = bool(payload.get("workShiftsScopedSnapshot"))
            for _key in _SCOPED_KEYS:
                if _key in payload:
                    if _key == "workShifts":
                        current[_key] = merge_work_shifts_scoped(
                            current.get(_key, []),
                            payload[_key],
                            session,
                            allowed,
                            sid_list,
                            auth_users,
                            snapshot=ws_snapshot,
                        )
                        audit_log(
                            "work_shifts_put",
                            {
                                "username": str(session.get("username", "")),
                                "incoming": len(payload.get("workShifts") or []),
                                "stored": len(current.get("workShifts") or []),
                                "snapshot": ws_snapshot,
                                "siteId": str(payload.get("activeSiteId") or ""),
                            },
                        )
                    elif _key == "serviceRelay":
                        if str(session.get("role", "")).strip().lower() == "serveuse":
                            current[_key] = merge_service_relay_serveuse(
                                current.get(_key, []),
                                payload[_key],
                                session,
                                allowed,
                                sid_list,
                            )
                        else:
                            current[_key] = merge_scoped_rows(
                                current.get(_key, []),
                                payload[_key],
                                allowed,
                                sid_list,
                            )
                    elif _key == "ventes":
                        if put_delta.get("ventes"):
                            current[_key] = merge_scoped_rows(
                                current.get(_key, []),
                                payload[_key],
                                allowed,
                                sid_list,
                            )
                        else:
                            current[_key] = merge_ventes_scoped(
                                current.get(_key, []),
                                payload[_key],
                                allowed,
                                sid_list,
                            )
                    elif _key == "commandes":
                        if put_delta.get("commandes"):
                            current[_key] = merge_scoped_rows(
                                current.get(_key, []),
                                payload[_key],
                                allowed,
                                sid_list,
                            )
                        else:
                            current[_key] = merge_commandes_scoped(
                                current.get(_key, []),
                                payload[_key],
                                allowed,
                                sid_list,
                                ventes=current.get("ventes", []),
                            )
                    elif _key == "casiers":
                        current[_key] = casier_sync.merge_casier_rows(
                            current.get(_key),
                            payload[_key],
                            lambda r: row_effective_site_id(r, sid_list, allowed),
                            allowed,
                        )
                    elif _key == "stockChecks":
                        incoming_sc = sanitize_stock_checks_for_session(
                            payload[_key], session
                        )
                        current[_key] = merge_scoped_rows(
                            current.get(_key, []), incoming_sc, allowed, sid_list
                        )
                    elif _key == "stock":
                        current[_key] = merge_stock_rows(
                            current.get(_key, []),
                            payload[_key],
                            allowed,
                            sid_list,
                            allow_absolute=session_may_set_stock_qty_absolute(session),
                        )
                    else:
                        current[_key] = merge_scoped_rows(
                            current.get(_key, []), payload[_key], allowed, sid_list
                        )
            sync_stock_with_movements(current, _mov_before)

            if "pdjWorkDateBySite" in payload:
                _prev_pdj = dict(current.get("pdjWorkDateBySite") or {})
                current["pdjWorkDateBySite"] = _merge_pdj_work_date_map_session(
                    current.get("pdjWorkDateBySite"),
                    payload.get("pdjWorkDateBySite"),
                    set(allowed),
                    sid_list,
                )
                # #region agent log
                _dbg_session(
                    "put_pdj_merge",
                    "E",
                    {
                        "username": str(session.get("username", "")),
                        "role": str(session.get("role", "")),
                        "prev_keys": list(_prev_pdj.keys()),
                        "new_keys": list((current.get("pdjWorkDateBySite") or {}).keys()),
                        "payload_keys": list((payload.get("pdjWorkDateBySite") or {}).keys())
                        if isinstance(payload.get("pdjWorkDateBySite"), dict)
                        else [],
                    },
                )
                # #endregion

            aid = payload.get("activeSiteId", current.get("activeSiteId"))
            if aid in site_ids and str(aid) in allowed:
                current["activeSiteId"] = aid
            elif str(current.get("activeSiteId", "")) not in allowed:
                current["activeSiteId"] = sorted(allowed)[0]

            # merge_next_id_dict utilise max() : une serveuse peut augmenter nextId
            # mais jamais le diminuer → pas de risque de collision en autorisant tous les rôles
            current["nextId"] = merge_next_id_dict(current.get("nextId", {}), payload.get("nextId"))
            sync_casiers_after_put(
                current, _before_put, _mov_before, session, payload, put_delta, delta_rows,
            )

            users_payload = payload.get("auth", {}).get("users")
            if isinstance(users_payload, list):
                old_snap = {
                    str(u.get("username", "")).strip(): json.loads(json.dumps(u))
                    for u in current["auth"]["users"]
                    if isinstance(u, dict) and str(u.get("username", "")).strip()
                }
                merged_users = merge_auth_users_scoped(session, current["auth"]["users"], users_payload, sid_list)
                invalidate_sessions_on_auth_changes(old_snap, merged_users)
                current["auth"]["users"] = merged_users

            if current["activeSiteId"] not in site_ids and site_ids:
                current["activeSiteId"] = site_ids[0]

            self._write(
                current,
                changed_keys=set(payload.keys()),
                put_delta=put_delta,
                delta_rows=delta_rows,
            )
            _sites_by_id = {str(s.get("id", "")): s for s in (current.get("sites") or []) if isinstance(s, dict)}
            _auth_u = current.get("auth", {}).get("users", [])
            print(f"[PUT scoped] payload keys={list(payload.keys())[:10]} sites_by_id={list(_sites_by_id.keys())}", flush=True)
            if "stockChecks" in payload:
                print(f"[PUT scoped] stockChecks detecte dans payload → lancement trigger WA", flush=True)
                _trigger_stockcheck_wa_notifications(current.get("stockChecks") or [], _old_sc_snap, _sites_by_id, _auth_u, current.get("ventes") or [], current.get("stock") or [])
            if "stock" in payload:
                _trigger_stock_alert_wa_notifications(current.get("stock") or [], _old_stock_snap, _sites_by_id, _auth_u)
            return self.public_state_for_session(session, keys=set(payload.keys()))

    def reset(self) -> dict[str, Any]:
        """Réinitialise complètement l'état applicatif aux valeurs par défaut."""
        with self._lock:
            self._state = build_default_state()
            self._write(self._state)
            return self.public_state()

    def purge_maquis_data(self, site_id: str, *, keep_stock_catalog: bool = False) -> dict[str, Any]:
        """Efface l'historique operationnel lie a un maquis ; conserve la fiche dans ``sites``.

        Si ``keep_stock_catalog`` est True : les lignes ``stock`` de ce maquis sont conservees mais les
        quantites (init, entrees, sorties, frigo, reserve) sont remises a zero.
        """
        sid = str(site_id or "").strip()
        if not sid:
            raise ValueError("Identifiant maquis invalide.")
        with self._lock:
            site_ids = [str(s.get("id")) for s in self._state.get("sites", []) if s.get("id")]
            if sid not in site_ids:
                raise ValueError("Maquis introuvable.")

            def belongs_site(row: Any) -> bool:
                """Prédicat : la ligne appartient-elle au maquis ciblé par la purge ?"""
                if not isinstance(row, dict):
                    return False
                raw_sid = row.get("siteId")
                if raw_sid is None or raw_sid == "":
                    return False
                return str(raw_sid).strip() == sid

            def keep_row(row: Any) -> bool:
                """Prédicat : conserver la ligne si elle n'appartient pas au maquis purgé."""
                if not isinstance(row, dict):
                    return True
                raw_sid = row.get("siteId")
                if raw_sid is None or raw_sid == "":
                    return True
                return str(raw_sid).strip() != sid

            for key in _SITE_SCOPED_ROW_KEYS:
                rows = self._state.get(key)
                if not isinstance(rows, list):
                    continue
                if key == "stock" and keep_stock_catalog:
                    new_stock: list[Any] = []
                    for r in rows:
                        if not isinstance(r, dict):
                            new_stock.append(r)
                            continue
                        if not belongs_site(r):
                            new_stock.append(r)
                            continue
                        copy_row = json.loads(json.dumps(r))
                        _zero_stock_row_quantities(copy_row)
                        new_stock.append(copy_row)
                    self._state[key] = new_stock
                elif keep_stock_catalog and key == "supplierPrices":
                    continue
                else:
                    self._state[key] = [r for r in rows if keep_row(r)]

            self._write(self._state)
            return self.public_state()

    def list_backups_for_session(self, session: dict[str, Any]) -> dict[str, Any]:
        """Filtre la liste des sauvegardes selon le périmètre maquis autorisé de la session."""
        full = self.list_backups()
        site_ids = [str(s["id"]) for s in self._state["sites"] if s.get("id")]
        if session_is_superadmin(session, all_site_ids=site_ids):
            return full
        allowed = session_allowed_sites(session, site_ids)
        if not allowed:
            scoped = dict(full)
            scoped["jsonBackups"] = []
            scoped["sqliteBackups"] = []
            scoped["scopedNote"] = (
                "Aucun maquis autorise pour ce compte. Contactez le super administrateur."
            )
            return scoped

        def json_visible(name: str) -> bool:
            """Prédicat : la sauvegarde JSON nommée est-elle visible pour les maquis autorisés du superadmin scopé ?"""
            low = name.lower()
            if low.startswith("site-"):
                return any(site_backup_filename_matches_site(name, sid) for sid in allowed)
            if low.startswith("data-"):
                return True
            return False

        json_rows = [b for b in (full.get("jsonBackups") or []) if json_visible(str(b.get("name", "")))]
        scoped = dict(full)
        scoped["jsonBackups"] = json_rows
        scoped["sqliteBackups"] = list(full.get("sqliteBackups") or [])
        scoped["scopedNote"] = (
            "Sauvegardes de vos maquis autorises. Les snapshots complets (data-*.json) "
            "ne restaurent que le maquis choisi ci-dessous."
        )
        return scoped

    def list_backups(self) -> dict[str, Any]:
        """Liste toutes les sauvegardes disponibles (JSON et SQLite) sans filtrage par maquis."""
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        json_rows: list[dict[str, Any]] = []
        sqlite_rows: list[dict[str, Any]] = []
        for p in sorted(BACKUP_DIR.glob("*.json"), key=lambda x: x.name, reverse=True):
            try:
                st = p.stat()
                json_rows.append({"name": p.name, "size": st.st_size, "mtimeIso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(st.st_mtime))})
            except OSError:
                continue
        for p in sorted(BACKUP_DIR.glob("app-*.sqlite3"), key=lambda x: x.name, reverse=True):
            try:
                st = p.stat()
                sqlite_rows.append({"name": p.name, "size": st.st_size, "mtimeIso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(st.st_mtime))})
            except OSError:
                continue
        return {
            "storageMode": "sqlite" if self._sqlite_enabled else ("postgres" if self._pg_enabled else "json"),
            "keepCount": BACKUP_KEEP_COUNT,
            "jsonBackups": json_rows,
            "sqliteBackups": sqlite_rows,
            "autoNote": "Chaque enregistrement sur le serveur cree une copie dans backups/ (nombre limite configurable : MAQUIS_MANAGER_BACKUP_KEEP, ou TDB_BAR_BACKUP_KEEP pour compatibilite).",
        }

    def restore_site_from_backup(self, backup_filename: str, site_id: str) -> dict[str, Any]:
        """Pour un maquis existant : remplace toutes ses donnees listees par celles du snapshot (autres maquis inchanges)."""
        backup = load_backup_state_payload(backup_filename)
        sid = str(site_id or "").strip()
        if not sid:
            raise ValueError("Maquis invalide.")

        def row_site(r: Any) -> str | None:
            """Extrait le siteId d'une ligne, ou None si absent (pour cibler les lignes à restaurer pour ce maquis)."""
            if not isinstance(r, dict):
                return None
            v = r.get("siteId")
            if v is None or v == "":
                return None
            return str(v).strip()

        with self._lock:
            current = self._state
            site_ids = [str(s.get("id")) for s in current.get("sites", []) if s.get("id")]
            if sid not in site_ids:
                raise ValueError("Ce maquis n'existe pas dans la base actuelle. Creez-le d'abord dans la liste des sites.")

            for key in _SITE_SCOPED_ROW_KEYS:
                cur_list = list(current.get(key) or [])
                bu_list = list(backup.get(key) or [])
                cur_kept: list[Any] = []
                for r in cur_list:
                    if isinstance(r, dict) and row_site(r) == sid:
                        continue
                    cur_kept.append(r)
                from_bu = [json.loads(json.dumps(r)) for r in bu_list if isinstance(r, dict) and row_site(r) == sid]
                current[key] = cur_kept + from_bu

            bu_sites = backup.get("sites") or []
            bu_site = next((s for s in bu_sites if isinstance(s, dict) and str(s.get("id")) == sid), None)
            if bu_site:
                fresh = json.loads(json.dumps(bu_site))
                new_sites = []
                for s in current["sites"]:
                    if isinstance(s, dict) and str(s.get("id")) == sid:
                        new_sites.append(fresh)
                    else:
                        new_sites.append(s)
                current["sites"] = new_sites

            current["nextId"] = merge_next_id_dict(current.get("nextId") or {}, backup.get("nextId") or {})
            normalize_auth_users(current)
            self._write(current)
            return self.public_state()

    def write_manual_backup(self) -> dict[str, str]:
        """Ecrit une copie supplementaire dans backups/ (suffixe -manuel), sans modifier l'etat courant."""
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        manual_keep = 40
        stamp = time.strftime("%Y%m%d-%H%M%S")
        with self._lock:
            if self._sqlite_enabled:
                name = f"app-{stamp}-manuel.sqlite3"
                dest = BACKUP_DIR / name
                if not self._sqlite_path.exists():
                    raise ValueError("Base SQLite introuvable.")
                dest.write_bytes(self._sqlite_path.read_bytes())
            else:
                name = f"data-{stamp}-manuel.json"
                dest = BACKUP_DIR / name
                body = json.dumps(self._state, ensure_ascii=False, indent=2)
                dest.write_text(body, encoding="utf-8")
            # Postgres : même comportement que JSON (sauvegarde état en mémoire)
        self._prune_manual_backups(manual_keep)
        return {"ok": "true", "file": name}

    def write_site_backup(self, site_id: str) -> dict[str, str]:
        """Cree une sauvegarde uniquement pour un maquis dans backups/site-{id}-YYYYMMDD-HHMMSS.json."""
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        sid = str(site_id or "").strip()
        if not sid:
            raise ValueError("Maquis invalide.")

        def row_site(r: Any) -> str | None:
            """Extrait le siteId d'une ligne, ou None si absent (pour filtrer les lignes du maquis sauvegardé)."""
            if not isinstance(r, dict):
                return None
            v = r.get("siteId")
            return str(v).strip() if v is not None and v != "" else None

        stamp = time.strftime("%Y%m%d-%H%M%S")
        with self._lock:
            current = self._state
            site_ids = [str(s.get("id")) for s in current.get("sites", []) if s.get("id")]
            if sid not in site_ids:
                raise ValueError("Ce maquis n'existe pas.")
            site_state: dict[str, Any] = {
                "sites": json.loads(json.dumps(current.get("sites", []))),
                "activeSiteId": sid,
                "categories": json.loads(json.dumps(current.get("categories", []))),
                "nextId": json.loads(json.dumps(current.get("nextId", {}))),
            }
            for key in _SITE_SCOPED_ROW_KEYS:
                site_state[key] = [
                    json.loads(json.dumps(r))
                    for r in (current.get(key) or [])
                    if isinstance(r, dict) and row_site(r) == sid
                ]
            site_nom = next((str(s.get("nom", "")) for s in current.get("sites", []) if str(s.get("id")) == sid), "")
            safe_nom = re.sub(r"[^a-zA-Z0-9_-]", "_", site_nom)[:30].strip("_")
            safe_sid = re.sub(r"[^a-zA-Z0-9_-]", "_", sid)
            slug = f"{safe_nom}-{safe_sid}" if safe_nom else safe_sid
            name = f"site-{slug}-{stamp}.json"
            dest = BACKUP_DIR / name
            dest.write_text(json.dumps(site_state, ensure_ascii=False, indent=2), encoding="utf-8")
        # Purger les anciennes sauvegardes de ce maquis (garder 40)
        try:
            safe_sid_clean = re.sub(r"[^a-zA-Z0-9_-]", "_", sid)
            old_files = sorted(BACKUP_DIR.glob(f"site-*-{safe_sid_clean}-*.json"), key=lambda p: p.name, reverse=True)
            for old in old_files[40:]:
                try:
                    old.unlink()
                except OSError:
                    pass
        except OSError:
            pass
        return {"ok": "true", "file": name, "siteId": sid}

    def _prune_manual_backups(self, keep: int) -> None:
        """Supprime les sauvegardes manuelles excédentaires, n'en conserve que les plus récentes."""
        try:
            if self._sqlite_enabled:
                paths = list(BACKUP_DIR.glob("app-*-manuel.sqlite3"))
            else:
                paths = list(BACKUP_DIR.glob("data-*-manuel.json"))
        except OSError:
            return
        try:
            paths.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        except OSError:
            return
        for p in paths[keep:]:
            try:
                p.unlink()
            except OSError:
                pass


store = DataStore(DATA_FILE)
# Registre des paiements Wave, séparé de data.json (cf. wave_pay.py).
wave_store = wave_pay.WavePaymentStore(Path(os.environ.get("MAQUIS_WAVE_STORE", "").strip() or (BASE_DIR / "wave_payments.json")))
# Une seule création de demande à la fois : deux clics simultanés ne doivent pas ouvrir deux paiements.
wave_checkout_lock = threading.Lock()
# Choix de paiement du client et espèces confirmées par le personnel (cf. cash_pay.py).
cash_store = cash_pay.CashPaymentStore(Path(os.environ.get("MAQUIS_CASH_STORE", "").strip() or (BASE_DIR / "cash_payments.json")))


def order_payment_view(site_id: str, order_id: int, ctx: dict[str, Any]) -> dict[str, Any]:
    """Reste à payer d'une commande, réparti entre Wave et espèces."""
    wave_paid = int(wave_store.order_summary(site_id, order_id).get("paidAmount") or 0)
    return cash_store.view(site_id, order_id, str(ctx.get("orderKey") or ""), float(ctx.get("total") or 0), wave_paid)
sessions = SessionManager(absolute_seconds=SESSION_ABSOLUTE_SECONDS, idle_seconds=SESSION_IDLE_SECONDS)


def invalidate_sessions_on_auth_changes(
    old_by_username: dict[str, dict[str, Any]],
    new_users: list[dict[str, Any]],
) -> None:
    """Deconnecte les sessions d'un utilisateur si mot de passe, role ou maquis autorises changent."""
    for nu in new_users or []:
        if not isinstance(nu, dict):
            continue
        un = str(nu.get("username", "")).strip()
        if not un:
            continue
        ou = old_by_username.get(un)
        if not ou or not isinstance(ou, dict):
            continue
        sites_old = sorted(str(x) for x in (ou.get("allowedSiteIds") or []))
        sites_new = sorted(str(x) for x in (nu.get("allowedSiteIds") or []))
        if (
            ou.get("passwordHash") != nu.get("passwordHash")
            or str(ou.get("role", "")) != str(nu.get("role", ""))
            or sites_old != sites_new
            or bool(ou.get("twoFactorEnabled")) != bool(nu.get("twoFactorEnabled"))
            or str(ou.get("twoFactorSecret") or "") != str(nu.get("twoFactorSecret") or "")
        ):
            sessions.invalidate_all_for_username(un)
            audit_log("sessions_invalidated", {"username": un, "reason": "auth_or_2fa_change"})


class AppHandler(BaseHTTPRequestHandler):
    server_version = "MaquisManagerServer/1.0"
    # Anti-Slowloris : une connexion qui n'envoie/recoit rien pendant ce delai est coupee,
    # ce qui libere le thread (sinon un client lent peut immobiliser une connexion indefiniment).
    timeout = 30

    def _request_is_https(self) -> bool:
        """Détecte si la requête d'origine est en HTTPS via les en-têtes de proxy (Cloudflare)."""
        proto = (self.headers.get("X-Forwarded-Proto") or "").strip().lower()
        if proto == "https":
            return True
        cf_visitor = (self.headers.get("CF-Visitor") or "").strip()
        return '"scheme":"https"' in cf_visitor

    def _cookie_secure(self) -> str:
        """Retourne l'attribut "; Secure" à ajouter au cookie si la connexion est en HTTPS."""
        return "; Secure" if (cookie_secure_flag() or self._request_is_https()) else ""

    def _send_security_headers(self) -> None:
        """Ajoute les en-têtes HTTP de sécurité standard (anti-clickjacking, CSP, etc.) à la réponse."""
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' https://cdnjs.cloudflare.com; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src 'self' data: https://fonts.gstatic.com; "
            "img-src 'self' data: blob: https://quickchart.io; "
            "connect-src 'self'; "
            "frame-ancestors 'none';",
        )

    def client_ip(self) -> str:
        """Détermine l'IP réelle du client, en tenant compte d'un éventuel proxy Cloudflare."""
        # Si derrière cloudflared, essaie CF-Connecting-IP.
        ip = (self.headers.get("CF-Connecting-IP") or "").strip()
        if ip:
            return ip
        return (self.client_address[0] if self.client_address else "") or "unknown"

    def do_GET(self) -> None:
        """Routeur principal des requêtes GET : API publique/privée ou fichiers statiques selon le chemin."""
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        get_path = (parsed.path or "/").rstrip("/") or "/"
        if get_path == "/api/public/menu":
            site_id = str((query.get("siteId") or [""])[0]).strip()
            location = str((query.get("location") or ["Intérieur"])[0]).strip()
            payload = store.public_menu(site_id, location)
            if payload is None:
                self.send_json(HTTPStatus.NOT_FOUND, {"error": "Maquis introuvable."})
                return
            payload["wave"] = wave_pay.public_info(site_id)
            self.send_json(HTTPStatus.OK, payload)
            return
        if get_path == "/api/public/orders":
            site_id = str((query.get("siteId") or [""])[0]).strip()
            table = str((query.get("table") or [""])[0]).strip()
            client = str((query.get("client") or [""])[0]).strip()
            result = store.public_orders(site_id, table, client)
            open_ids = [int(o["id"]) for o in result.get("orders", []) if not o.get("paid") and isinstance(o.get("id"), int)]
            # Retour depuis Wave : relit les sessions ouvertes (bornées) au cas où le webhook tarde.
            if str((query.get("wave") or [""])[0]) == "ok":
                for oid in open_ids[:3]:
                    self.wave_reconcile(site_id, oid)
            wave_by_order = wave_store.site_summaries(site_id) if open_ids else {}
            for o in result.get("orders", []):
                if not o.get("paid") and isinstance(o.get("id"), int):
                    o["wavePaid"] = int((wave_by_order.get(o["id"]) or {}).get("paidAmount") or 0)
                    ctx = store.wave_order_context(site_id, o["id"])
                    if ctx and not ctx["paid"]:
                        o["payment"] = order_payment_view(site_id, o["id"], ctx)
                        received = min(float(o.get("total") or 0), o["wavePaid"] + o["payment"]["cashConfirmed"])
                        result["totalDue"] -= received
                        result["totalPaid"] += received
            result["wave"] = wave_pay.public_info(site_id)
            self.send_json(HTTPStatus.OK, result)
            return
        if get_path == "/api/wave/payments":
            session = self.require_session()
            if session is None:
                return
            site_id = str((query.get("site") or [""])[0]).strip()
            if not site_id:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Parametres manquants."})
                return
            if not session_is_superadmin(session, all_site_ids=store.all_site_ids()) and site_id not in (session.get("allowedSiteIds") or []):
                self.send_json(HTTPStatus.FORBIDDEN, {"error": "Accès refusé."})
                return
            summaries = wave_store.site_summaries(site_id)
            cash: dict[str, dict[str, int]] = {}
            merchant = wave_pay.public_info(site_id).get("mode") == "merchant"
            for oid in cash_store.order_ids(site_id):
                ctx = store.wave_order_context(site_id, oid)
                if ctx is None or ctx["paid"] or ctx["total"] <= 0:
                    continue
                view = order_payment_view(site_id, oid, ctx)
                # Lien marchand : Wave ne confirme rien au serveur, le personnel doit vérifier.
                announced = view["waveDue"] if merchant and view["method"] in ("wave", "both") else 0
                if view["cashPending"] or view["cashConfirmed"] or announced:
                    cash[str(oid)] = {"pending": view["cashPending"], "confirmed": view["cashConfirmed"], "waveAnnounced": announced}
            self.send_json(HTTPStatus.OK, {"payments": {str(k): v for k, v in summaries.items()}, "cash": cash})
            return
        if get_path == "/sso":
            # SSO désactivé tant que le portail n'est pas configuré avec un secret propre :
            # sinon le secret par défaut (public dans le code) permettrait de forger un jeton.
            if not portal_sso_enabled():
                audit_log("sso_disabled_attempt", {"ip": self.client_ip()})
                self.send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
                return
            token_raw = str((query.get("token") or [""])[0]).strip()
            sso_user = _verify_portal_sso_token(token_raw)
            if sso_user is None:
                audit_log("sso_invalid_token", {"ip": self.client_ip()})
                # Retour au portail (pas la 2e page login locale)
                self.send_response(HTTPStatus.FOUND)
                self._send_security_headers()
                self.send_header("Location", PORTAIL_URL.rstrip("/") + "/?error=sso_invalid")
                self.end_headers()
                return
            aids_sso = store.all_site_ids()
            # Rôle et périmètre recalculés depuis le compte local (jamais depuis le jeton).
            with store._lock:
                sso_row = auth_user_row_by_username(
                    str(sso_user.get("username", "")), store._state["auth"]["users"]
                )
                sso_row = dict(sso_row) if sso_row else None
            if sso_row is None:
                audit_log("sso_unknown_user", {"ip": self.client_ip(), "username": str(sso_user.get("username", ""))[:64]})
                self.send_response(HTTPStatus.FOUND)
                self._send_security_headers()
                self.send_header("Location", PORTAIL_URL.rstrip("/") + "/?error=sso_invalid")
                self.end_headers()
                return
            sso_username = str(sso_row.get("username", ""))
            sso_role = str(sso_row.get("role", ""))
            sso_allowed = [
                sid for sid in (sso_row.get("allowedSiteIds") or []) if sid in aids_sso
            ] or (aids_sso[:1] if aids_sso else [])
            if sso_username.strip().lower() in ("admin", "tanoh"):
                sso_role = "superadmin"
                sso_allowed = list(aids_sso)
            sso_gs = compute_global_superadmin(sso_username, sso_role, sso_allowed, aids_sso)
            sess_token = sessions.create(
                sso_username,
                sso_role,
                sso_allowed,
                global_superadmin=sso_gs,
                all_site_ids=aids_sso,
            )
            secure = self._cookie_secure()
            audit_log("sso_login_success", {"ip": self.client_ip(), "username": sso_username})
            # 200 + HTML : plus fiable que 302 pour stocker le cookie HttpOnly (Chrome/ports locaux)
            body = (
                "<!DOCTYPE html><html lang=fr><head><meta charset=utf-8>"
                "<title>Connexion…</title></head><body>"
                "<p>Connexion en cours…</p>"
                "<script>setTimeout(function(){location.replace('/');},100);</script>"
                "</body></html>"
            ).encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self._send_security_headers()
            self.send_header(
                "Set-Cookie",
                f"{SESSION_COOKIE}={sess_token}; Path=/; HttpOnly; SameSite=Lax{secure}; Max-Age={SESSION_ABSOLUTE_SECONDS}",
            )
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return


        if get_path == "/api/license":
            session = self.require_session()
            if session is None:
                return
            # Licence liée au compte (SaaS portail) prioritaire sur le mode serveur global
            tenant = _tenant_license_for_session(session)
            if tenant is not None:
                self.send_json(HTTPStatus.OK, tenant)
                return
            status = _get_license_status_cached()
            sites_used = 0
            try:
                with store._lock:
                    sites_used = len([s for s in (store._state.get("sites") or []) if isinstance(s, dict)])
            except Exception:
                sites_used = 0
            payload = status.payload or {}
            body: dict[str, Any] = {
                "required": _license_env_required(),
                "state": status.state,
                "message": status.message,
                "customer": payload.get("cust") or None,
                "expires": payload.get("exp") or None,
                "daysLeft": status.days_left,
                "sitesMax": payload.get("sites"),
                "sitesUsed": sites_used,
                "features": payload.get("feat") or [],
                "scope": "server",
            }
            aids = store.all_site_ids()
            if session_is_superadmin(session, all_site_ids=aids):
                body["licenseId"] = payload.get("lid")
                body["deploymentId"] = payload.get("dep")
                body["integrator"] = payload.get("intg")
            self.send_json(HTTPStatus.OK, body)
            return

        if get_path == "/api/session":
            session = self.require_session(allow_password_expired=True)
            if session is None:
                return
            with store._lock:
                user_row = auth_user_row_by_username(str(session.get("username", "")), list(store._state.get("auth", {}).get("users", [])))
                if user_row and grandfather_password_month_if_needed(user_row):
                    store._write(store._state)
            aids = store.all_site_ids()
            bs = resolve_backup_session(session, store)
            role = str(bs.get("role", session.get("role", "")))
            allowed = list(bs.get("allowedSiteIds") or session.get("allowedSiteIds") or [])
            global_sa = bool(bs.get("globalSuperadmin"))
            self.send_json(
                HTTPStatus.OK,
                {
                    "authenticated": True,
                    "username": session["username"],
                    "role": role,
                    "allowedSiteIds": allowed,
                    "globalSuperadmin": global_sa,
                    "maquisBackupAllowed": session_can_manage_maquis_backups(bs, all_site_ids=aids),
                    **session_timing_fields(session),
                    **password_policy_fields(user_row),
                },
            )
            return
        if get_path == "/api/admin/backups":
            session = self.require_session()
            if session is None:
                return
            all_ids = store.all_site_ids()
            bs = resolve_backup_session(session, store)
            if not session_can_manage_maquis_backups(bs, all_site_ids=all_ids):
                self.send_json(HTTPStatus.FORBIDDEN, {"error": "Acces refuse."})
                return
            with store._lock:
                payload = (
                    store.list_backups()
                    if session_is_superadmin(bs, all_site_ids=all_ids)
                    else store.list_backups_for_session(bs)
                )
            self.send_json(HTTPStatus.OK, payload, cache_control="no-store")
            return
        if get_path == "/api/changes":
            session = self.require_session()
            if session is None:
                return
            since = str((query.get("since") or [""])[0]).strip()
            site_id = str((query.get("siteId") or [""])[0]).strip() or None
            try:
                limit = int((query.get("limit") or ["500"])[0])
            except (ValueError, TypeError):
                limit = 500
            try:
                offset = int((query.get("offset") or ["0"])[0])
            except (ValueError, TypeError):
                offset = 0
            if site_id and not session_is_superadmin(session, all_site_ids=store.all_site_ids()) and site_id not in (session.get("allowedSiteIds") or []):
                self.send_json(HTTPStatus.FORBIDDEN, {"error": "Maquis non autorisé pour cette session."})
                return
            self.send_json(HTTPStatus.OK, store.changes(since=since, site_id=site_id, session=session, limit=limit, offset=offset), cache_control="no-store")
            return
        if get_path == "/api/state":
            session = self.require_session()
            if session is None:
                return
            etag = session_state_etag(store.etag(), session, all_site_ids=store.all_site_ids())
            if self.headers.get("If-None-Match") == etag:
                self.send_not_modified(etag)
                return
            self.send_json(HTTPStatus.OK, store.public_state_for_session(session), etag=etag, cache_control="no-store")
            return
        if get_path == "/api/ventes":
            session = self.require_session()
            if session is None:
                return
            site_id = str((query.get("siteId") or [""])[0]).strip() or None
            date_from = str((query.get("from") or [""])[0]).strip()
            date_to = str((query.get("to") or [""])[0]).strip()
            try:
                limit = int((query.get("limit") or ["200"])[0])
            except (ValueError, TypeError):
                limit = 200
            try:
                offset = int((query.get("offset") or ["0"])[0])
            except (ValueError, TypeError):
                offset = 0
            if site_id and not session_is_superadmin(session, all_site_ids=store.all_site_ids()) and site_id not in (session.get("allowedSiteIds") or []):
                self.send_json(HTTPStatus.FORBIDDEN, {"error": "Maquis non autorisé pour cette session."})
                return
            self.send_json(
                HTTPStatus.OK,
                store.list_ventes_page(
                    session=session,
                    site_id=site_id,
                    date_from=date_from,
                    date_to=date_to,
                    limit=limit,
                    offset=offset,
                ),
                cache_control="no-store",
            )
            return
        if get_path == "/api/public/order":
            self.send_error(HTTPStatus.METHOD_NOT_ALLOWED)
            return
        if get_path == "/api/credit-verify-link":
            session = self.require_session()
            if session is None:
                return
            site_id = str((query.get("site") or [""])[0]).strip()
            debtor_key = _debtor_display_key((query.get("debtor") or [""])[0])
            if not site_id or not debtor_key:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Parametres manquants."})
                return
            if not session_is_superadmin(session, all_site_ids=store.all_site_ids()) and site_id not in (session.get("allowedSiteIds") or []):
                self.send_json(HTTPStatus.FORBIDDEN, {"error": "Maquis non autorisé pour cette session."})
                return
            token = qr_verify_token(store.qr_verify_secret(), site_id, debtor_key)
            self.send_json(HTTPStatus.OK, {"token": token, "site": site_id, "debtor": debtor_key})
            return
        if get_path == "/verify-solde":
            site_id = str((query.get("site") or [""])[0]).strip()
            debtor_key = _debtor_display_key((query.get("debtor") or [""])[0])
            token = str((query.get("t") or [""])[0]).strip()
            expected = qr_verify_token(store.qr_verify_secret(), site_id, debtor_key) if site_id and debtor_key else ""
            if not expected or not hmac.compare_digest(expected, token):
                self.send_html(HTTPStatus.FORBIDDEN, _verify_solde_html(None, debtor_key, None))
                return
            info = store.credit_verify_info(site_id, debtor_key)
            if info is None:
                self.send_html(HTTPStatus.NOT_FOUND, _verify_solde_html(None, debtor_key, None))
                return
            self.send_html(HTTPStatus.OK, _verify_solde_html(info["siteName"], debtor_key, info["outstanding"]))
            return
        if get_path == "/api/order-verify-link":
            session = self.require_session()
            if session is None:
                return
            site_id = str((query.get("site") or [""])[0]).strip()
            try:
                order_id = int((query.get("order") or [""])[0])
            except (TypeError, ValueError):
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Parametres manquants."})
                return
            if not site_id:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Parametres manquants."})
                return
            if not session_is_superadmin(session, all_site_ids=store.all_site_ids()) and site_id not in (session.get("allowedSiteIds") or []):
                self.send_json(HTTPStatus.FORBIDDEN, {"error": "Maquis non autorisé pour cette session."})
                return
            token = qr_verify_token(store.qr_verify_secret(), site_id, f"order:{order_id}")
            self.send_json(HTTPStatus.OK, {"token": token, "site": site_id, "order": order_id, "wave": wave_pay.public_info(site_id).get("mode")})
            return
        if get_path == "/verify-commande":
            site_id = str((query.get("site") or [""])[0]).strip()
            try:
                order_id = int((query.get("order") or [""])[0])
            except (TypeError, ValueError):
                order_id = None
            token = str((query.get("t") or [""])[0]).strip()
            expected = qr_verify_token(store.qr_verify_secret(), site_id, f"order:{order_id}") if site_id and order_id is not None else ""
            if not expected or not hmac.compare_digest(expected, token):
                self.send_html(HTTPStatus.FORBIDDEN, _verify_commande_html(None, order_id or 0, None))
                return
            wave_flag = str((query.get("wave") or [""])[0]).strip()
            if wave_flag == "ok":
                self.wave_reconcile(site_id, order_id)
            info = store.order_verify_info(site_id, order_id)
            if info is None:
                self.send_html(HTTPStatus.NOT_FOUND, _verify_commande_html(None, order_id, None))
                return
            wave_paid = int(wave_store.order_summary(site_id, order_id).get("paidAmount") or 0)
            ctx = store.wave_order_context(site_id, order_id) or {}
            payment = order_payment_view(site_id, order_id, ctx)
            pay_error = "Choix de paiement impossible. Vérifiez le montant ou adressez-vous au serveur." if (query.get("pay") or [""])[0] == "err" else ""
            wave_html = _verify_commande_wave_html(site_id, order_id, token, info, wave_paid, wave_flag, payment, pay_error)
            # Même adresse que le QR du ticket ; l'hôte n'est repris que s'il a une forme valide.
            host = str(self.headers.get("Host") or "")
            meta = ""
            if re.fullmatch(r"[A-Za-z0-9.-]+(:\d+)?", host):
                page_url = f"https://{host}/verify-commande?" + urlencode({"site": site_id, "order": order_id, "t": token})
                meta = _ticket_preview_meta(info["siteName"], order_id, info, page_url)
            self.send_html(HTTPStatus.OK, _verify_commande_html(info["siteName"], order_id, info, wave_html, meta))
            return
        if get_path == "/api/table-verify-link":
            session = self.require_session()
            if session is None:
                return
            site_id = str((query.get("site") or [""])[0]).strip()
            table = str((query.get("table") or [""])[0]).strip()
            if not site_id or not table:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Parametres manquants."})
                return
            if not session_is_superadmin(session, all_site_ids=store.all_site_ids()) and site_id not in (session.get("allowedSiteIds") or []):
                self.send_json(HTTPStatus.FORBIDDEN, {"error": "Maquis non autorisé pour cette session."})
                return
            token = qr_verify_token(store.qr_verify_secret(), site_id, f"table:{table.lower()}")
            self.send_json(HTTPStatus.OK, {"token": token, "site": site_id, "table": table})
            return
        if get_path == "/verify-table":
            site_id = str((query.get("site") or [""])[0]).strip()
            table = str((query.get("table") or [""])[0]).strip()
            token = str((query.get("t") or [""])[0]).strip()
            expected = qr_verify_token(store.qr_verify_secret(), site_id, f"table:{table.lower()}") if site_id and table else ""
            if not expected or not hmac.compare_digest(expected, token):
                self.send_html(HTTPStatus.FORBIDDEN, _verify_table_html(None, table, None))
                return
            info = store.table_verify_info(site_id, table)
            if info is None:
                self.send_html(HTTPStatus.NOT_FOUND, _verify_table_html(None, table, None))
                return
            secret = store.qr_verify_secret()
            entries = [
                {**e, "_siteId": site_id, "_token": qr_verify_token(secret, site_id, f"order:{e['orderId']}")}
                for e in info["entries"]
            ]
            self.send_html(HTTPStatus.OK, _verify_table_html(info["siteName"], table, entries))
            return
        self.serve_static(parsed.path)

    def do_POST(self) -> None:
        """Routeur principal des requêtes POST : dispatche vers chaque endpoint API selon le chemin."""
        post_path = (urlparse(self.path).path or "/").rstrip("/") or "/"

        # Provisionnement tenant depuis le portail licences (secret partagé, pas de session cookie)
        if post_path == "/api/internal/provision-client":
            expected = os.environ.get("MAQUIS_PROVISION_SECRET", "").strip()
            got = (self.headers.get("X-Provision-Secret") or "").strip()
            if not expected or not got or not hmac.compare_digest(expected, got):
                self.send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Provision non autorisée."})
                return
            body = self.read_json() or {}
            boot = body.get("bootstrapAdmin") if isinstance(body.get("bootstrapAdmin"), dict) else body
            if not isinstance(boot, dict):
                self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Payload bootstrap invalide."})
                return
            try:
                ok = _apply_license_bootstrap_admin(boot)
            except Exception as exc:
                print(f"[provision] erreur : {exc}", flush=True)
                self.send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": "Échec provisionnement."})
                return
            if not ok:
                self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Bootstrap incomplet."})
                return
            site = boot.get("site") if isinstance(boot.get("site"), dict) else {}
            self.send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "data": {
                        "username": boot.get("username"),
                        "siteId": site.get("id"),
                        "siteName": site.get("nom"),
                        "stockCount": len(boot.get("stock") or []),
                        "deploymentId": boot.get("deploymentId"),
                        "licenseId": boot.get("licenseId"),
                    },
                },
                cache_control="no-store",
            )
            return

        if post_path == "/api/admin/restore-from-json":
            session = self.require_session()
            if session is None:
                return
            if not self.require_csrf(session):
                return
            if not session_is_superadmin(session, all_site_ids=store.all_site_ids()):
                self.send_json(HTTPStatus.FORBIDDEN, {"error": "Acces refuse."})
                return
            try:
                restored = store.restore_from_json_file()
            except ValueError as error:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
                return
            audit_log("restore_from_json", {"ip": self.client_ip(), "username": session.get("username", "")})
            self.send_json(HTTPStatus.OK, restored, cache_control="no-store")
            return
        if post_path == "/api/admin/restore-from-backup":
            session = self.require_session()
            if session is None:
                return
            if not self.require_csrf(session):
                return
            if not session_is_superadmin(session, all_site_ids=store.all_site_ids()):
                self.send_json(HTTPStatus.FORBIDDEN, {"error": "Acces refuse."})
                return
            body = self.read_json()
            bf = str((body or {}).get("backupFile", "")).strip()
            if not bf:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Fichier de sauvegarde requis."})
                return
            try:
                restored = store.restore_from_backup_file(bf)
            except ValueError as error:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
                return
            audit_log(
                "restore_from_backup",
                {"ip": self.client_ip(), "username": session.get("username", ""), "backupFile": bf},
            )
            self.send_json(HTTPStatus.OK, restored, cache_control="no-store")
            return
        if post_path == "/api/admin/restore-site-from-backup":
            session = self.require_session()
            if session is None:
                return
            if not self.require_csrf(session):
                return
            all_ids = store.all_site_ids()
            bs = resolve_backup_session(session, store)
            if not session_can_manage_maquis_backups(bs, all_site_ids=all_ids):
                self.send_json(HTTPStatus.FORBIDDEN, {"error": "Acces refuse."})
                return
            body = self.read_json()
            bf = str((body or {}).get("backupFile", "")).strip()
            site_raw = str((body or {}).get("siteId", "")).strip()
            if not session_site_id_allowed_for_backup(bs, site_raw, all_ids):
                self.send_json(HTTPStatus.FORBIDDEN, {"error": "Maquis non autorise."})
                return
            try:
                restored_site = store.restore_site_from_backup(bf, site_raw)
            except ValueError as error:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
                return
            audit_log(
                "restore_site_from_backup",
                {"ip": self.client_ip(), "username": session.get("username", ""), "backupFile": bf, "siteId": site_raw},
            )
            self.send_json(HTTPStatus.OK, restored_site, cache_control="no-store")
            return
        if post_path == "/api/admin/create-site-backup":
            session = self.require_session()
            if session is None:
                return
            if not self.require_csrf(session):
                return
            all_ids = store.all_site_ids()
            bs = resolve_backup_session(session, store)
            if not session_can_manage_maquis_backups(bs, all_site_ids=all_ids):
                self.send_json(HTTPStatus.FORBIDDEN, {"error": "Acces refuse."})
                return
            body = self.read_json()
            site_raw = str((body or {}).get("siteId", "")).strip()
            if not session_site_id_allowed_for_backup(bs, site_raw, all_ids):
                self.send_json(HTTPStatus.FORBIDDEN, {"error": "Maquis non autorise."})
                return
            try:
                info = store.write_site_backup(site_raw)
            except ValueError as error:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
                return
            except OSError:
                self.send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Sauvegarde impossible."})
                return
            audit_log(
                "create_site_backup",
                {"ip": self.client_ip(), "username": session.get("username", ""), "siteId": site_raw, "file": info.get("file", "")},
            )
            self.send_json(HTTPStatus.OK, info, cache_control="no-store")
            return
        if post_path == "/api/admin/create-manual-backup":
            session = self.require_session()
            if session is None:
                return
            if not self.require_csrf(session):
                return
            if not session_is_superadmin(session, all_site_ids=store.all_site_ids()):
                self.send_json(HTTPStatus.FORBIDDEN, {"error": "Acces refuse."})
                return
            try:
                info = store.write_manual_backup()
            except ValueError as error:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
                return
            except OSError:
                audit_log("create_manual_backup_failed", {"ip": self.client_ip(), "username": session.get("username", "")})
                self.send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Sauvegarde impossible. Reessayez plus tard."})
                return
            audit_log(
                "create_manual_backup",
                {"ip": self.client_ip(), "username": session.get("username", ""), "file": info.get("file", "")},
            )
            self.send_json(HTTPStatus.OK, info, cache_control="no-store")
            return
        if post_path == "/api/admin/archive-history":
            session = self.require_session()
            if session is None:
                return
            if not self.require_csrf(session):
                return
            if not session_is_superadmin(session, all_site_ids=store.all_site_ids()):
                self.send_json(HTTPStatus.FORBIDDEN, {"error": "Acces refuse."})
                return
            try:
                days = int((self.read_json() or {}).get("days") or HISTORY_HOT_DAYS)
            except (TypeError, ValueError, OSError):
                days = HISTORY_HOT_DAYS
            try:
                info = store.archive_old_history(days=days)
            except Exception as error:
                audit_log("archive_history_failed", {"ip": self.client_ip(), "username": session.get("username", ""), "error": str(error)[:200]})
                self.send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Archivage impossible."})
                return
            audit_log("archive_history", {"ip": self.client_ip(), "username": session.get("username", ""), **info})
            self.send_json(HTTPStatus.OK, info, cache_control="no-store")
            return
        if post_path == "/api/wave/webhook":
            # Appelé par Wave : pas de session ni CSRF, authentifié par la signature HMAC du corps brut.
            raw = self.read_raw_body()
            if not wave_pay.webhook_configured():
                self.send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "Webhook non configuré."})
                return
            if not raw or not wave_pay.verify_webhook_request(self.headers, raw):
                audit_log("wave_webhook_rejected", {"ip": self.client_ip()})
                self.send_json(HTTPStatus.UNAUTHORIZED, {"error": "Signature invalide."})
                return
            try:
                event = json.loads(raw.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Corps invalide."})
                return
            if not isinstance(event, dict):
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Corps invalide."})
                return
            event_type = str(event.get("type") or "")
            data = event.get("data") if isinstance(event.get("data"), dict) else None
            is_checkout = event_type.startswith("checkout.session.") and data is not None
            known = wave_store.get_session(str(data.get("id") or "")) if is_checkout else None
            # Chaque maquis a son compte Wave : l'événement doit être signé par le secret de CE maquis.
            if known and not wave_pay.verify_webhook_request(self.headers, raw, known["siteId"]):
                audit_log("wave_webhook_wrong_account", {"ip": self.client_ip(), "siteId": known["siteId"], "sessionId": known["id"]})
                self.send_json(HTTPStatus.UNAUTHORIZED, {"error": "Signature invalide."})
                return
            if wave_store.seen_event(str(event.get("id") or "")):
                self.send_json(HTTPStatus.OK, {"ok": True, "duplicate": True})
                return
            if is_checkout:
                rec, became_paid = wave_store.apply_session_update(data)
                if rec is None:
                    audit_log("wave_webhook_unknown_session", {"type": event_type, "sessionId": str(data.get("id") or "")[:40]})
                elif became_paid:
                    audit_log("wave_payment_succeeded", {
                        "source": "webhook", "siteId": rec["siteId"], "orderId": rec["orderId"],
                        "amount": rec["amount"], "sessionId": rec["id"], "transactionId": rec.get("transactionId"),
                    })
            self.send_json(HTTPStatus.OK, {"ok": True})
            return
        if post_path == "/api/public/wave/checkout":
            if not public_order_rate_limit_check(self.client_ip()):
                self.send_json(HTTPStatus.TOO_MANY_REQUESTS, {"error": "Trop de demandes. Réessayez dans quelques instants."})
                return
            payload = self.read_json()
            site_id = str(payload.get("siteId", "")).strip()
            table = str(payload.get("table", "")).strip()[:80]
            client = str(payload.get("client", "")).strip()[:80]
            location = str(payload.get("location", "")).strip()[:40]
            try:
                order_id = int(payload.get("orderId"))
            except (TypeError, ValueError):
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Commande invalide."})
                return
            ctx = store.wave_order_context(site_id, order_id, table=table, client=client) if site_id else None
            if ctx is None:
                self.send_json(HTTPStatus.NOT_FOUND, {"error": "Commande introuvable."})
                return
            back = f"{wave_pay.public_base_url()}/order.html?" + urlencode({
                "site": site_id, "table": table or "Comptoir", "location": location or "Intérieur", "order": order_id,
            })
            url, error = self.wave_start_checkout(site_id, order_id, ctx, back + "&wave=ok", back + "&wave=err")
            if error:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": error})
                return
            self.send_json(HTTPStatus.OK, {"ok": True, "url": url})
            return
        if post_path == "/api/public/payment/choice":
            if not public_order_rate_limit_check(self.client_ip()):
                self.send_json(HTTPStatus.TOO_MANY_REQUESTS, {"error": "Trop de demandes. Réessayez dans quelques instants."})
                return
            payload = self.read_json()
            site_id = str(payload.get("siteId", "")).strip()
            try:
                order_id = int(payload.get("orderId"))
                cash_amount = int(payload.get("cash") or 0)
            except (TypeError, ValueError):
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Commande ou montant invalide."})
                return
            ctx = store.wave_order_context(
                site_id, order_id, table=str(payload.get("table", "")).strip()[:80], client=str(payload.get("client", "")).strip()[:80]
            ) if site_id else None
            if ctx is None:
                self.send_json(HTTPStatus.NOT_FOUND, {"error": "Commande introuvable."})
                return
            view, error = self.payment_choose(site_id, order_id, ctx, str(payload.get("method", "")), cash_amount)
            if error:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": error})
                return
            self.send_json(HTTPStatus.OK, {"ok": True, "payment": view})
            return
        if post_path == "/ticket/payment-choice":
            # Formulaire de la page ticket : même jeton HMAC que /wave/pay.
            if not public_order_rate_limit_check(self.client_ip()):
                self.send_html(HTTPStatus.TOO_MANY_REQUESTS, _wave_message_html("Patientez", "Trop de demandes. Réessayez dans quelques instants."))
                return
            form = parse_qs(self.read_raw_body(4096).decode("utf-8", errors="replace"))
            site_id = str((form.get("site") or [""])[0]).strip()
            token = str((form.get("t") or [""])[0]).strip()
            try:
                order_id = int((form.get("order") or [""])[0])
                cash_amount = int((form.get("cash") or ["0"])[0])
            except (TypeError, ValueError):
                self.send_html(HTTPStatus.BAD_REQUEST, _wave_message_html("Paiement", "Montant invalide."))
                return
            expected = qr_verify_token(store.qr_verify_secret(), site_id, f"order:{order_id}") if site_id else ""
            if not expected or not hmac.compare_digest(expected, token):
                self.send_html(HTTPStatus.FORBIDDEN, _wave_message_html("Accès refusé", "Lien de paiement invalide."))
                return
            ctx = store.wave_order_context(site_id, order_id)
            if ctx is None:
                self.send_html(HTTPStatus.NOT_FOUND, _wave_message_html("Introuvable", "Commande introuvable."))
                return
            _view, error = self.payment_choose(site_id, order_id, ctx, str((form.get("method") or [""])[0]), cash_amount)
            back = {"site": site_id, "order": order_id, "t": token}
            if error:
                back["pay"] = "err"
            self.send_redirect("/verify-commande?" + urlencode(back))
            return
        if post_path in ("/api/cash/confirm", "/api/cash/cancel"):
            session = self.require_session()
            if session is None:
                return
            if not self.require_csrf(session):
                return
            payload = self.read_json()
            site_id = str(payload.get("site", "")).strip()
            if not session_is_superadmin(session, all_site_ids=store.all_site_ids()) and site_id not in (session.get("allowedSiteIds") or []):
                self.send_json(HTTPStatus.FORBIDDEN, {"error": "Accès refusé."})
                return
            try:
                order_id = int(payload.get("order"))
                amount = int(payload.get("amount") or 0)
            except (TypeError, ValueError):
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Commande ou montant invalide."})
                return
            ctx = store.wave_order_context(site_id, order_id)
            if ctx is None or ctx["paid"] or ctx["total"] <= 0:
                self.send_json(HTTPStatus.NOT_FOUND, {"error": "Commande introuvable ou déjà encaissée."})
                return
            username = str(session.get("username", ""))
            if post_path == "/api/cash/cancel":
                amount = cash_store.cancel(site_id, order_id, ctx["orderKey"])
            else:
                wave_paid = int(wave_store.order_summary(site_id, order_id).get("paidAmount") or 0)
                try:
                    cash_store.confirm(site_id, order_id, ctx["orderKey"], ctx["total"], wave_paid, amount, username)
                except ValueError as exc:
                    self.send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
                    return
            audit_log(
                "cash_payment_cancelled" if post_path == "/api/cash/cancel" else "cash_payment_confirmed",
                {"ip": self.client_ip(), "username": username, "siteId": site_id, "orderId": order_id, "amount": amount},
            )
            self.send_json(HTTPStatus.OK, {"ok": True, "payment": order_payment_view(site_id, order_id, ctx)})
            return
        if post_path == "/wave/pay":
            # Formulaire de la page ticket (/verify-commande) : jeton HMAC du ticket requis.
            if not public_order_rate_limit_check(self.client_ip()):
                self.send_html(HTTPStatus.TOO_MANY_REQUESTS, _wave_message_html("Patientez", "Trop de demandes. Réessayez dans quelques instants."))
                return
            form = parse_qs(self.read_raw_body(4096).decode("utf-8", errors="replace"))
            site_id = str((form.get("site") or [""])[0]).strip()
            token = str((form.get("t") or [""])[0]).strip()
            try:
                order_id = int((form.get("order") or [""])[0])
            except (TypeError, ValueError):
                order_id = None
            expected = qr_verify_token(store.qr_verify_secret(), site_id, f"order:{order_id}") if site_id and order_id is not None else ""
            if not expected or not hmac.compare_digest(expected, token):
                self.send_html(HTTPStatus.FORBIDDEN, _wave_message_html("Accès refusé", "Lien de paiement invalide."))
                return
            ctx = store.wave_order_context(site_id, order_id)
            if ctx is None:
                self.send_html(HTTPStatus.NOT_FOUND, _wave_message_html("Introuvable", "Commande introuvable."))
                return
            back = f"{wave_pay.public_base_url()}/verify-commande?" + urlencode({"site": site_id, "order": order_id, "t": token})
            url, error = self.wave_start_checkout(site_id, order_id, ctx, back + "&wave=ok", back + "&wave=err")
            if error:
                self.send_html(HTTPStatus.BAD_REQUEST, _wave_message_html("Paiement Wave", error))
                return
            self.send_redirect(url)
            return
        if post_path == "/api/public/order":
            if not public_order_rate_limit_check(self.client_ip()):
                self.send_json(
                    HTTPStatus.TOO_MANY_REQUESTS,
                    {"error": "Trop de commandes. Réessayez dans quelques instants."},
                )
                return
            payload = self.read_json()
            try:
                order = store.create_public_order(
                    site_id=str(payload.get("siteId", "")).strip(),
                    client=str(payload.get("client", "")).strip(),
                    table_label=str(payload.get("table", "")).strip(),
                    note=str(payload.get("note", "")).strip(),
                    location=str(payload.get("location", "Intérieur")).strip(),
                    items=payload.get("items", []),
                )
            except ValueError as error:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
                return
            self.send_json(HTTPStatus.OK, {"ok": True, "order": order})
            return

        if post_path == "/api/login":
            payload = self.read_json()
            username = str(payload.get("username", "")).strip()
            password = str(payload.get("password", ""))
            ip = self.client_ip()
            allowed, retry_after = login_rate_limit_check(ip, username)
            if not allowed:
                audit_log("login_blocked", {"ip": ip, "username": username, "retryAfter": retry_after})
                self.send_json(
                    HTTPStatus.TOO_MANY_REQUESTS,
                    {"error": "Trop de tentatives. Reessayez plus tard.", "retryAfter": retry_after},
                    cache_control="no-store",
                )
                return
            user = store.verify_credentials(username, password)
            if user is None:
                login_rate_limit_fail(ip, username)
                audit_log("login_failed", {"ip": ip, "username": username})
                self.send_json(HTTPStatus.UNAUTHORIZED, {"error": "Identifiants invalides."})
                return
            canon = str(user.get("username", "")).strip()
            with store._lock:
                user_data = next((u for u in store._state["auth"]["users"] if u["username"] == canon), None)
                has_2fa = bool(user_data and user_data.get("twoFactorEnabled") and user_data.get("twoFactorSecret"))
            if REQUIRE_2FA_FOR_PRIVILEGED and privileged_role_requires_2fa_policy(user["role"]) and not has_2fa:
                audit_log(
                    "login_denied_2fa_required",
                    {"ip": ip, "username": canon, "role": user.get("role", "")},
                )
                self.send_json(
                    HTTPStatus.FORBIDDEN,
                    {
                        "error": "La double authentification (2FA) est obligatoire pour les comptes administrateur. Activez le 2FA sur ce compte (ou désactivez temporairement MAQUIS_MANAGER_REQUIRE_2FA_ADMINS sur le serveur).",
                    },
                    cache_control="no-store",
                )
                return
            login_rate_limit_success(ip, canon)
            audit_log("login_success", {"ip": ip, "username": canon})
            # WhatsApp 2FA — prioritaire sur le TOTP si activé
            with store._lock:
                wa_user_data = next((u for u in store._state["auth"]["users"] if u["username"] == canon), None)
            wa2fa_active = bool(wa_user_data and wa_user_data.get("wa2faEnabled") and wa_user_data.get("waPhone"))
            if wa2fa_active:
                otp = _wa_otp_generate(canon)
                sent = False
                try:
                    sent = _whatsapp_send(
                        wa_user_data["waPhone"],
                        f"[Cave des Amis] Votre code de connexion : *{otp}*\nValable 15 minutes. Ne le partagez pas.",
                        force_text=True,
                    )
                except Exception as ex:
                    # En cas d'exception inattendue, on loggue et on marque comme non envoyé
                    print(f"[WA 2FA] Exception envoi OTP: {ex}", flush=True)
                    audit_log("wa_send_error", {"to": wa_user_data.get("waPhone"), "error": str(ex), "context": "login_otp"})
                    sent = False
                if not sent:
                    print(f"[WA 2FA] OTP non envoye pour {canon}", flush=True)
                    self.send_json(
                        HTTPStatus.SERVICE_UNAVAILABLE,
                        {"error": "Impossible d'envoyer le code WhatsApp. Verifiez la configuration ou consultez les logs."},
                        cache_control="no-store",
                    )
                    return
                self.send_json(HTTPStatus.OK, {"require2fa": "whatsapp", "username": canon})
                return
            if has_2fa:
                pre_auth = create_pre_auth_token(canon)
                self.send_json(HTTPStatus.OK, {"needsTwoFactor": True, "preAuthToken": pre_auth})
                return
            aids_login = store.all_site_ids()
            token = sessions.create(
                user["username"],
                user["role"],
                user["allowedSiteIds"],
                global_superadmin=bool(user.get("globalSuperadmin")),
                all_site_ids=aids_login,
            )
            sess_view = sessions.get(token) or {}
            bs_login = resolve_backup_session(sess_view, store)
            with store._lock:
                login_user_row = auth_user_row_by_username(user["username"], store._state["auth"]["users"])
                if login_user_row and grandfather_password_month_if_needed(login_user_row):
                    store._write(store._state)
            self.send_json(
                HTTPStatus.OK,
                {
                    "authenticated": True,
                    "username": user["username"],
                    "role": bs_login.get("role", user["role"]),
                    "allowedSiteIds": list(bs_login.get("allowedSiteIds") or user["allowedSiteIds"]),
                    "globalSuperadmin": bool(bs_login.get("globalSuperadmin")),
                    "maquisBackupAllowed": session_can_manage_maquis_backups(bs_login, all_site_ids=aids_login),
                    **session_timing_fields(sess_view),
                    **password_policy_fields(login_user_row),
                },
                cookie=token,
            )
            return

        if post_path == "/api/2fa/verify":
            payload = self.read_json()
            pre_auth_token = str(payload.get("preAuthToken", "")).strip()
            code = str(payload.get("code", "")).strip()
            username = consume_pre_auth_token(pre_auth_token)
            if username is None:
                self.send_json(HTTPStatus.UNAUTHORIZED, {"error": "Token expire ou invalide."})
                return
            with store._lock:
                user_data = next((u for u in store._state["auth"]["users"] if u["username"] == username), None)
                if not user_data or not user_data.get("twoFactorEnabled") or not user_data.get("twoFactorSecret"):
                    self.send_json(HTTPStatus.UNAUTHORIZED, {"error": "2FA non configure."})
                    return
                if not verify_totp(user_data["twoFactorSecret"], code):
                    self.send_json(HTTPStatus.UNAUTHORIZED, {"error": "Code 2FA invalide."})
                    return
                all_site_ids = [s["id"] for s in store._state["sites"]]
                allowed = [sid for sid in user_data.get("allowedSiteIds", all_site_ids) if sid in all_site_ids] or all_site_ids[:1]
                role = str(user_data["role"])
                if str(username).strip().lower() in ("admin", "tanoh"):
                    role = "superadmin"
                    allowed = list(all_site_ids)
                    prev_sites = [str(x) for x in (user_data.get("allowedSiteIds") or [])]
                    if user_data.get("role") != "superadmin" or prev_sites != [str(x) for x in all_site_ids]:
                        user_data["role"] = "superadmin"
                        user_data["allowedSiteIds"] = list(all_site_ids)
                        store._write(store._state)
                elif role == "superadmin":
                    allowed = [sid for sid in user_data.get("allowedSiteIds", all_site_ids) if sid in all_site_ids] or all_site_ids[:1]
                if grandfather_password_month_if_needed(user_data):
                    store._write(store._state)
                gs = compute_global_superadmin(str(username), role, allowed, all_site_ids)
            aids_2fa = store.all_site_ids()
            token = sessions.create(username, role, allowed, global_superadmin=gs, all_site_ids=aids_2fa)
            sess_view = sessions.get(token) or {}
            bs_2fa = resolve_backup_session(sess_view, store)
            self.send_json(
                HTTPStatus.OK,
                {
                    "authenticated": True,
                    "username": username,
                    "role": bs_2fa.get("role", role),
                    "allowedSiteIds": list(bs_2fa.get("allowedSiteIds") or allowed),
                    "globalSuperadmin": bool(bs_2fa.get("globalSuperadmin")),
                    "maquisBackupAllowed": session_can_manage_maquis_backups(bs_2fa, all_site_ids=aids_2fa),
                    **session_timing_fields(sess_view),
                    **password_policy_fields(user_data),
                },
                cookie=token,
            )
            return

        if post_path == "/api/2fa/wa-verify":
            body = self.read_json() or {}
            uname = str(body.get("username", "")).strip().lower()
            otp = str(body.get("code", "")).strip()
            if not uname or not otp:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Identifiant ou code manquant."})
                return
            with store._lock:
                wv_users = store._state.get("auth", {}).get("users", [])
                wv_user_row = next(
                    (u for u in wv_users if str(u.get("username", "")).strip().lower() == uname),
                    None,
                )
            if not wv_user_row:
                self.send_json(HTTPStatus.UNAUTHORIZED, {"error": "Acces refuse."})
                return
            if not _wa_otp_verify(uname, otp):
                self.send_json(HTTPStatus.UNAUTHORIZED, {"error": "Code invalide ou expire."})
                return
            # Code correct — créer la session (même logique que /api/2fa/verify)
            wv_username = str(wv_user_row.get("username", ""))
            with store._lock:
                wv_all_site_ids = [s["id"] for s in store._state["sites"]]
                wv_allowed = [
                    sid for sid in wv_user_row.get("allowedSiteIds", wv_all_site_ids)
                    if sid in wv_all_site_ids
                ] or wv_all_site_ids[:1]
                wv_role = str(wv_user_row.get("role", "serveuse"))
                if wv_username.strip().lower() in ("admin", "tanoh"):
                    wv_role = "superadmin"
                    wv_allowed = list(wv_all_site_ids)
                    prev_sites = [str(x) for x in (wv_user_row.get("allowedSiteIds") or [])]
                    if wv_user_row.get("role") != "superadmin" or prev_sites != [str(x) for x in wv_all_site_ids]:
                        wv_user_row["role"] = "superadmin"
                        wv_user_row["allowedSiteIds"] = list(wv_all_site_ids)
                        store._write(store._state)
                elif wv_role == "superadmin":
                    wv_allowed = [
                        sid for sid in wv_user_row.get("allowedSiteIds", wv_all_site_ids)
                        if sid in wv_all_site_ids
                    ] or wv_all_site_ids[:1]
                if grandfather_password_month_if_needed(wv_user_row):
                    store._write(store._state)
                wv_gs = compute_global_superadmin(wv_username, wv_role, wv_allowed, wv_all_site_ids)
            wv_aids = store.all_site_ids()
            wv_token = sessions.create(wv_username, wv_role, wv_allowed, global_superadmin=wv_gs, all_site_ids=wv_aids)
            wv_sess_view = sessions.get(wv_token) or {}
            wv_bs = resolve_backup_session(wv_sess_view, store)
            audit_log("login_wa2fa_success", {"username": wv_username})
            self.send_json(
                HTTPStatus.OK,
                {
                    "authenticated": True,
                    "username": wv_username,
                    "role": wv_bs.get("role", wv_role),
                    "allowedSiteIds": list(wv_bs.get("allowedSiteIds") or wv_allowed),
                    "globalSuperadmin": bool(wv_bs.get("globalSuperadmin")),
                    "maquisBackupAllowed": session_can_manage_maquis_backups(wv_bs, all_site_ids=wv_aids),
                    **session_timing_fields(wv_sess_view),
                    **password_policy_fields(wv_user_row),
                },
                cookie=wv_token,
            )
            return

        if post_path == "/api/2fa/setup":
            session = self.require_session()
            if session is None:
                return
            if not self.require_csrf(session):
                return
            payload = self.read_json()
            target = str(payload.get("username", session["username"])).strip()
            with store._lock:
                auth_users = list(store._state["auth"]["users"])
            if target != session["username"] and not session_may_configure_2fa_for_other(
                session, target, auth_users, all_site_ids=store.all_site_ids()
            ):
                self.send_json(HTTPStatus.FORBIDDEN, {"error": "Acces refuse."})
                return
            secret = generate_totp_secret()
            with store._lock:
                for u in store._state["auth"]["users"]:
                    if u["username"] == target:
                        u["twoFactorSecretPending"] = secret
                        store._write(store._state)
                        break
                else:
                    self.send_json(HTTPStatus.NOT_FOUND, {"error": "Utilisateur introuvable."})
                    return
            iss = quote(TOTP_APP_LABEL, safe="")
            acc = quote(target, safe="")
            otp_url = (
                f"otpauth://totp/{iss}:{acc}?secret={secret}"
                f"&issuer={iss}&algorithm=SHA1&digits=6&period=30"
            )
            self.send_json(HTTPStatus.OK, {"secret": secret, "otpauthUrl": otp_url})
            return

        if post_path == "/api/2fa/enable":
            session = self.require_session()
            if session is None:
                return
            if not self.require_csrf(session):
                return
            payload = self.read_json()
            target = str(payload.get("username", session["username"])).strip()
            code = str(payload.get("code", "")).strip()
            with store._lock:
                auth_users = list(store._state["auth"]["users"])
            if target != session["username"] and not session_may_configure_2fa_for_other(
                session, target, auth_users, all_site_ids=store.all_site_ids()
            ):
                self.send_json(HTTPStatus.FORBIDDEN, {"error": "Acces refuse."})
                return
            with store._lock:
                for u in store._state["auth"]["users"]:
                    if u["username"] == target:
                        pending = u.get("twoFactorSecretPending")
                        if not pending:
                            self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Aucune configuration 2FA en attente. Lancez d'abord la configuration."})
                            return
                        if not verify_totp(pending, code):
                            self.send_json(HTTPStatus.UNAUTHORIZED, {"error": "Code invalide. Verifiez l'heure de votre appareil."})
                            return
                        u["twoFactorSecret"] = pending
                        u["twoFactorEnabled"] = True
                        u.pop("twoFactorSecretPending", None)
                        store._write(store._state)
                        self.send_json(HTTPStatus.OK, {"ok": True})
                        return
                self.send_json(HTTPStatus.NOT_FOUND, {"error": "Utilisateur introuvable."})
            return

        if post_path == "/api/2fa/disable":
            session = self.require_session()
            if session is None:
                return
            if not self.require_csrf(session):
                return
            payload = self.read_json()
            target = str(payload.get("username", session["username"])).strip()
            with store._lock:
                auth_users = list(store._state["auth"]["users"])
            if target != session["username"] and not session_may_configure_2fa_for_other(
                session, target, auth_users, all_site_ids=store.all_site_ids()
            ):
                self.send_json(HTTPStatus.FORBIDDEN, {"error": "Acces refuse."})
                return
            with store._lock:
                for u in store._state["auth"]["users"]:
                    if u["username"] == target:
                        target_role = str(u.get("role", ""))
                        if REQUIRE_2FA_FOR_PRIVILEGED and privileged_role_requires_2fa_policy(target_role):
                            self.send_json(
                                HTTPStatus.FORBIDDEN,
                                {"error": "La desactivation du 2FA est interdite pour les comptes administrateur et gerant."},
                            )
                            return
                        u.pop("twoFactorSecret", None)
                        u.pop("twoFactorSecretPending", None)
                        u["twoFactorEnabled"] = False
                        store._write(store._state)
                        sessions.invalidate_all_for_username(target)
                        audit_log(
                            "2fa_disabled",
                            {
                                "ip": self.client_ip(),
                                "target": target,
                                "by": str(session.get("username", "")),
                            },
                        )
                        self.send_json(HTTPStatus.OK, {"ok": True})
                        return
                self.send_json(HTTPStatus.NOT_FOUND, {"error": "Utilisateur introuvable."})
            return

        if post_path == "/api/logout":
            token = self.session_token()
            sess = sessions.get(token)
            if sess:
                audit_log("logout", {"ip": self.client_ip(), "username": str(sess.get("username", ""))})
            sessions.clear(token)
            self.send_json(
                HTTPStatus.OK,
                {"authenticated": False, **({"portalUrl": PORTAIL_URL} if PORTAIL_URL_CONFIGURED else {})},
                clear_cookie=True,
            )
            return

        if post_path == "/api/account/password":
            session = self.require_session(allow_password_expired=True)
            if session is None:
                return
            if not self.require_csrf(session):
                return
            body = self.read_json() or {}
            current_password = str(body.get("currentPassword", ""))
            new_password = str(body.get("newPassword", "")).strip()
            confirm_password = str(body.get("confirmPassword", new_password)).strip()
            if not current_password or not new_password:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Mot de passe actuel et nouveau mot de passe requis."})
                return
            if new_password != confirm_password:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Les mots de passe ne correspondent pas."})
                return
            if len(new_password) < 6:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Mot de passe trop court (6 caracteres minimum)."})
                return
            username = str(session.get("username", ""))
            if store.verify_credentials(username, current_password) is None:
                audit_log("password_change_failed", {"ip": self.client_ip(), "username": username})
                self.send_json(HTTPStatus.UNAUTHORIZED, {"error": "Mot de passe actuel incorrect."})
                return
            with store._lock:
                user_row = next(
                    (u for u in store._state["auth"]["users"] if u.get("username") == username),
                    None,
                )
                if not user_row:
                    self.send_json(HTTPStatus.NOT_FOUND, {"error": "Utilisateur introuvable."})
                    return
                user_row["passwordHash"] = hash_password(new_password)
                user_row["passwordChangedAt"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                user_row["mustChangePassword"] = False
                store._write(store._state)
            audit_log("password_changed", {"ip": self.client_ip(), "username": username})
            self.send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "mustChangePassword": False,
                    "passwordMonth": current_password_month_ym(),
                },
            )
            return

        if post_path == "/api/reauth":
            session = self.require_session()
            if session is None:
                return
            if not self.require_csrf(session):
                return
            body = self.read_json() or {}
            password = str(body.get("password", "")).strip()
            if not password:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Mot de passe requis."})
                return
            user = store.verify_credentials(str(session.get("username", "")), password)
            if user is None:
                audit_log("reauth_failed", {"ip": self.client_ip(), "username": str(session.get("username", ""))})
                self.send_json(HTTPStatus.UNAUTHORIZED, {"error": "Mot de passe incorrect."})
                return
            reauth_tok = create_reauth_token(str(session.get("username", "")), self.session_token())
            audit_log("reauth_ok", {"ip": self.client_ip(), "username": str(session.get("username", ""))})
            self.send_json(HTTPStatus.OK, {"reauthToken": reauth_tok})
            return

        if post_path == "/api/reset":
            session = self.require_session()
            if session is None:
                return
            if not self.require_csrf(session):
                return
            if not session_is_superadmin(session, all_site_ids=store.all_site_ids()):
                self.send_json(HTTPStatus.FORBIDDEN, {"error": "Seul le super administrateur peut reinitialiser l'application."})
                return
            body = self.read_json() or {}
            reauth_tok = str(body.get("reauthToken", "")).strip()
            if not consume_reauth_token(reauth_tok, self.session_token()):
                self.send_json(HTTPStatus.FORBIDDEN, {"error": "Confirmation du mot de passe requise. Veuillez re-authentifier."})
                return
            payload = store.reset()
            audit_log(
                "app_reset",
                {"ip": self.client_ip(), "username": str(session.get("username", "")), "role": str(session.get("role", ""))},
            )
            self.send_json(HTTPStatus.OK, payload)
            return

        if post_path == "/api/purge-maquis":
            session = self.require_session()
            if session is None:
                return
            if not self.require_csrf(session):
                return
            if not session_is_superadmin(session, all_site_ids=store.all_site_ids()):
                self.send_json(HTTPStatus.FORBIDDEN, {"error": "Seul le super administrateur peut purger un maquis."})
                return
            body = self.read_json() or {}
            reauth_tok = str(body.get("reauthToken", "")).strip()
            if not consume_reauth_token(reauth_tok, self.session_token()):
                self.send_json(HTTPStatus.FORBIDDEN, {"error": "Confirmation du mot de passe requise. Veuillez re-authentifier."})
                return
            target = str(body.get("siteId", "")).strip()
            keep_cat = bool(body.get("keepStockCatalog"))
            try:
                payload = store.purge_maquis_data(target, keep_stock_catalog=keep_cat)
            except ValueError as error:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
                return
            audit_log(
                "purge_maquis",
                {
                    "ip": self.client_ip(),
                    "username": str(session.get("username", "")),
                    "siteId": target,
                    "keepStockCatalog": keep_cat,
                },
            )
            self.send_json(HTTPStatus.OK, payload)
            return

        if post_path == "/api/wa-test":
            session = self.require_session()
            if session is None:
                return
            if not self.require_csrf(session):
                return
            body = self.read_json() or {}
            phone = str(body.get("phone", "")).strip()
            if not phone:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Numéro de téléphone requis."})
                return
            try:
                _whatsapp_send(phone, "[Cave des Amis] ✅ Test de notification WhatsApp réussi. Le bot est opérationnel.")
                audit_log("wa_test", {"ip": self.client_ip(), "username": str(session.get("username", "")), "to": phone})
                self.send_json(HTTPStatus.OK, {"ok": True, "to": phone})
            except Exception as ex:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": str(ex)})
            return

        if post_path == "/api/email-test":
            session = self.require_session()
            if session is None:
                return
            if not self.require_csrf(session):
                return
            role = str(session.get("role") or "").strip().lower()
            if role not in ("manager", "admin", "superadmin", "gerant"):
                self.send_json(HTTPStatus.FORBIDDEN, {"error": "Accès refusé."})
                return
            body = self.read_json() or {}
            to_raw = str(body.get("email") or body.get("to") or "").strip()
            addrs = _parse_email_list(to_raw)
            if not addrs:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Adresse e-mail requise."})
                return
            if not _smtp_configured():
                self.send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "SMTP non configuré sur le serveur (SMTP_HOST / SMTP_FROM)."},
                )
                return
            try:
                _send_email(
                    addrs,
                    "[Cave des Amis] Test e-mail",
                    "Test de notification e-mail réussi. Le rapport quotidien du point des ventes pourra être envoyé.",
                )
                audit_log("email_test", {"ip": self.client_ip(), "username": str(session.get("username", "")), "to": addrs})
                self.send_json(HTTPStatus.OK, {"ok": True, "to": addrs})
            except Exception as ex:
                print(f"[email] test failed: {ex}", flush=True)
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Envoi impossible. Vérifiez la configuration SMTP."})
                audit_log("email_test_failed", {"error": str(ex), "to": addrs})
            return

        if post_path.startswith("/api"):
            self.send_json(HTTPStatus.NOT_FOUND, {"error": "Route API introuvable. Verifiez que la derniere version du serveur est deployee."})
            return
        # Soumission HTML accidentelle (ex. formulaire login) → renvoyer vers l'app, pas une page 404.
        if post_path in ("/", "/index.html", ""):
            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header("Location", "/")
            self.end_headers()
            return
        self.send_error(HTTPStatus.NOT_FOUND)

    def do_OPTIONS(self) -> None:
        """Répond aux requêtes CORS preflight."""
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-CSRF-Token")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, OPTIONS")
        self.end_headers()

    def do_PUT(self) -> None:
        """Route PUT /api/state : valide session/CSRF/déduplication puis applique la mise à jour d'état."""
        parsed = urlparse(self.path)
        print(f"[PUT] {parsed.path} depuis {self.client_ip()}", flush=True)
        if parsed.path == "/api/state":
            session = self.require_session()
            if session is None:
                print("[PUT] session invalide → rejet", flush=True)
                return
            if not self.require_csrf(session):
                print("[PUT] CSRF invalide → rejet", flush=True)
                return
            op_id = str(self.headers.get("X-Op-Id") or "").strip()
            if _state_put_check_dedup(op_id):
                self.send_json(HTTPStatus.OK, {"meta": store.meta(), "idempotent": True})
                return
            payload = self.read_json()
            sent_keys = set(payload) if isinstance(payload, dict) else set()
            put_delta_resp: dict[str, bool] = {}
            if isinstance(payload, dict) and isinstance(payload.get("_putDelta"), dict):
                put_delta_resp = {str(k): bool(v) for k, v in payload["_putDelta"].items()}
            print(f"[PUT] payload recu, cles={sorted((payload or {}).keys())[:12]}", flush=True)
            if put_delta_resp:
                v_n = len(payload.get("ventes") or []) if isinstance(payload.get("ventes"), list) else 0
                print(f"[PUT] delta mode: {sorted(k for k, v in put_delta_resp.items() if v)} ventes_in={v_n}", flush=True)
            try:
                validate_state_put_payload(payload)
                updated = store.update_state(payload, session)
            except ValueError as error:
                print(f"[PUT] ValueError: {error}", flush=True)
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
                return
            except Exception as error:
                import traceback as _tb2
                print(f"[PUT] ERREUR INTERNE: {type(error).__name__}: {error}", flush=True)
                _tb2.print_exc()
                self.send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "La modification n'a pas pu être enregistrée (erreur interne). Réessayez."})
                return
            # Casiers bougés par le serveur : seules les lignes touchées repartent au client.
            casiers_delta = payload.pop("_casiersDelta", None)
            audit_log(
                "state_put",
                {
                    "ip": self.client_ip(),
                    "username": str(session.get("username", "")),
                    "role": str(session.get("role", "")),
                    "globalSuperadmin": bool(session.get("globalSuperadmin")),
                    "sections": sorted(str(k) for k in (payload or {}).keys()),
                },
            )
            # Renvoyer uniquement les clés modifiées + meta/activeSiteId.
            # Le client fusionne localement (patchedKeys guard dans mergeStateFromServerResponse).
            _resp_keys = set((payload or {}).keys()) | {"meta", "activeSiteId"}
            _resp_keys.discard("_putDelta")
            for _dk, _dv in put_delta_resp.items():
                if _dv:
                    _resp_keys.discard(_dk)
            if "casierMouvements" not in sent_keys:
                _resp_keys.discard("casierMouvements")
            response = {k: v for k, v in updated.items() if k in _resp_keys}
            if casiers_delta is not None:
                response.pop("casiers", None)
                response["casiersDelta"] = casiers_delta
            self.send_json(HTTPStatus.OK, response)
            return
        if parsed.path.startswith("/api/"):
            self.send_json(HTTPStatus.NOT_FOUND, {"error": "Route API introuvable. Verifiez que la derniere version du serveur est deployee."})
            return
        self.send_error(HTTPStatus.NOT_FOUND)

    def serve_static(self, raw_path: str) -> None:
        """Sert un fichier statique autorisé (HTML/CSS/JS/JSON/SVG) avec gestion ETag et gzip."""
        route = "/" if raw_path == "" else raw_path
        if route == "/":
            route = "/index.html"
        # Une seule page de connexion : l'app principale redirige vers le portail
        # une fois celui-ci deploye et configure (PORTAIL_URL) ; sinon, ecran de
        # connexion local habituel.
        if route == "/index.html" and PORTAIL_URL_CONFIGURED:
            token = self.session_token()
            if sessions.get(token) is None:
                self.send_response(HTTPStatus.FOUND)
                self._send_security_headers()
                self.send_header("Location", PORTAIL_URL.rstrip("/") + "/")
                self.end_headers()
                return
        target = (BASE_DIR / route.lstrip("/")).resolve()
        if BASE_DIR not in target.parents and target != BASE_DIR / "index.html":
            self.send_error(HTTPStatus.FORBIDDEN)
            return
        # Sécurité : ne jamais servir les données/secrets/code (liste blanche d'assets).
        if not _is_servable_static(target):
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        if not target.exists() or not target.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        content_type = self.guess_content_type(target.suffix.lower())
        try:
            stat = target.stat()
            etag = f'W/"{int(stat.st_mtime)}-{stat.st_size}"'
        except OSError:
            etag = None

        if etag and self.headers.get("If-None-Match") == etag:
            self.send_response(HTTPStatus.NOT_MODIFIED)
            self._send_security_headers()
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            return

        body = target.read_bytes()
        cache_control = "no-store, no-cache, must-revalidate"
        suffix = target.suffix.lower()
        if suffix in (".js", ".css"):
            # Toujours revalider avec le serveur (déploiements + ?v= dans index.html).
            cache_control = "no-cache"
        elif suffix in (".svg", ".json"):
            cache_control = "public, max-age=3600"

        accept_encoding = self.headers.get("Accept-Encoding", "")
        use_gzip = "gzip" in accept_encoding.lower() and target.suffix.lower() in (".html", ".css", ".js", ".json", ".svg") and len(body) > 1024
        if use_gzip:
            body = gzip.compress(body, compresslevel=6)
        self.send_response(HTTPStatus.OK)
        self._send_security_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        if etag:
            self.send_header("ETag", etag)
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
        self.end_headers()
        self.wfile.write(body)

    def require_session(self, *, allow_password_expired: bool = False) -> dict[str, Any] | None:
        """Valide la session courante (existence, 2FA, expiration mot de passe) ou répond une erreur HTTP."""
        token = self.session_token()
        session = sessions.get(token)
        if session is None:
            self.send_json(
                HTTPStatus.UNAUTHORIZED,
                {
                    "authenticated": False,
                    "error": "Session invalide ou expiree.",
                    **({"portalUrl": PORTAIL_URL} if PORTAIL_URL_CONFIGURED else {}),
                },
                clear_cookie=True,
            )
            return None
        with store._lock:
            auth_users = list(store._state.get("auth", {}).get("users", []))
        if session_missing_required_2fa(session, auth_users):
            sessions.clear(token)
            self.send_json(
                HTTPStatus.UNAUTHORIZED,
                {
                    "authenticated": False,
                    "error": "La double authentification (2FA) est obligatoire. Activez le 2FA puis reconnectez-vous.",
                    "requires2FA": True,
                },
                clear_cookie=True,
            )
            return None
        sessions.sync_from_auth_user(token, store)
        session = sessions.get(token)
        if session is None:
            self.send_json(
                HTTPStatus.UNAUTHORIZED,
                {
                    "authenticated": False,
                    "error": "Session invalide ou expiree.",
                    **({"portalUrl": PORTAIL_URL} if PORTAIL_URL_CONFIGURED else {}),
                },
                clear_cookie=True,
            )
            return None
        if not allow_password_expired and session_password_change_required(session, auth_users):
            self.send_json(
                HTTPStatus.FORBIDDEN,
                {
                    "error": "Changez votre mot de passe pour continuer (renouvellement tous les 90 jours).",
                    "mustChangePassword": True,
                    "passwordMonth": current_password_month_ym(),
                },
            )
            return None
        return session

    def require_csrf(self, session: dict[str, Any]) -> bool:
        """Valide le jeton CSRF de la requête contre celui de la session (fail-closed), journalise les rejets."""
        # Fail-closed : une session validee possede toujours un csrfToken (backfill cote serveur).
        # Si le jeton attendu est absent, on refuse (au lieu d'autoriser) pour ne pas creer de trou CSRF.
        expected = str(session.get("csrfToken") or "").strip()
        provided = (self.headers.get("X-CSRF-Token") or "").strip()
        if expected and provided and hmac.compare_digest(provided, expected):
            return True
        audit_log(
            "csrf_rejected",
            {"ip": self.client_ip(), "username": str(session.get("username", ""))},
        )
        self.send_json(
            HTTPStatus.FORBIDDEN,
            {"error": "Requete refusee. Rechargez la page puis reconnectez-vous si le probleme persiste."},
        )
        return False

    def session_token(self) -> str | None:
        """Extrait le jeton de session depuis le cookie de la requête."""
        cookie_header = self.headers.get("Cookie")
        if not cookie_header:
            return None
        cookies = SimpleCookie()
        cookies.load(cookie_header)
        morsel = cookies.get(SESSION_COOKIE)
        return morsel.value if morsel else None

    def read_json(self) -> dict[str, Any]:
        """Lit et décode le corps JSON de la requête, retourne {} si invalide ou trop volumineux."""
        # Content-Length invalide / absent / négatif / hors borne → corps vide (pas de crash, pas de DoS).
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except (TypeError, ValueError):
            return {}
        if length <= 0 or length > MAX_BODY_BYTES:
            return {}
        raw = self.rfile.read(length)
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return {}

    def send_json(
        self,
        status: HTTPStatus,
        payload: dict[str, Any],
        *,
        cookie: str | None = None,
        clear_cookie: bool = False,
        etag: str | None = None,
        cache_control: str = "no-store",
    ) -> None:
        """Sérialise et envoie une réponse JSON (gzip si profitable, cookie de session optionnel)."""
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        accept_encoding = self.headers.get("Accept-Encoding", "")
        use_gzip = "gzip" in accept_encoding.lower() and len(body) > 1024
        if use_gzip:
            body = gzip.compress(body, compresslevel=6)
        self.send_response(status)
        self._send_security_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        if etag:
            self.send_header("ETag", etag)
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
        secure = self._cookie_secure()
        if cookie:
            self.send_header(
                "Set-Cookie",
                f"{SESSION_COOKIE}={cookie}; Path=/; HttpOnly; SameSite=Lax{secure}; Max-Age={SESSION_ABSOLUTE_SECONDS}",
            )
        if clear_cookie:
            self.send_header(
                "Set-Cookie",
                f"{SESSION_COOKIE}=; Path=/; HttpOnly; SameSite=Lax{secure}; Max-Age=0",
            )
        self.end_headers()
        self.wfile.write(body)

    def send_not_modified(self, etag: str) -> None:
        """Répond 304 Not Modified avec l'ETag fourni (cache HTTP)."""
        self.send_response(HTTPStatus.NOT_MODIFIED)
        self._send_security_headers()
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()

    def read_raw_body(self, limit: int = 1024 * 1024) -> bytes:
        """Corps brut de la requête (webhook signé : la signature porte sur les octets exacts)."""
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except (TypeError, ValueError):
            return b""
        if length <= 0 or length > limit:
            return b""
        return self.rfile.read(length)

    def send_redirect(self, location: str, status: HTTPStatus = HTTPStatus.SEE_OTHER) -> None:
        self.send_response(status)
        self._send_security_headers()
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def wave_start_checkout(
        self, site_id: str, order_id: int, ctx: dict[str, Any], success_url: str, error_url: str
    ) -> tuple[str | None, str | None]:
        """Crée (ou réutilise) une session Wave Checkout. Renvoie (url_wave, message_erreur).

        Le montant = total des lignes recalculé côté serveur − ce qui a déjà été payé via Wave."""
        if not wave_pay.checkout_enabled(site_id):
            return None, "Paiement Wave indisponible."
        if ctx.get("paid"):
            return None, "Cette commande est déjà réglée."
        with wave_checkout_lock:
            return self._wave_start_checkout_locked(site_id, order_id, ctx, success_url, error_url)

    def _wave_start_checkout_locked(
        self, site_id: str, order_id: int, ctx: dict[str, Any], success_url: str, error_url: str
    ) -> tuple[str | None, str | None]:
        # Un paiement a pu aboutir sans que le webhook arrive : sans relecture, on redemanderait
        # le montant déjà payé. Si Wave ne répond pas, on refuse plutôt que risquer un double débit.
        unverifiable = "Impossible de vérifier le paiement Wave précédent. Réessayez ou payez au serveur."
        if not self.wave_sync_sessions(site_id, order_id):
            return None, unverifiable
        view = order_payment_view(site_id, order_id, ctx)
        if view["remaining"] <= 0:
            return None, "Cette commande est déjà payée."
        remaining = view["waveDue"]
        if remaining <= 0:
            return None, "Vous avez choisi de payer en espèces. Choisissez Wave pour changer."
        amount = wave_pay.amount_to_wave(remaining)
        reuse = wave_store.reusable_session(site_id, order_id, amount)
        if reuse:
            return reuse["launchUrl"], None
        # Montant changé : ferme les anciennes demandes, sinon le client pourrait payer les deux.
        if not self.wave_close_sessions(site_id, order_id):
            return None, unverifiable
        reference = f"{site_id}:{order_id}:{secrets.token_hex(4)}"
        try:
            session = wave_pay.create_checkout_session(site_id, amount, reference, success_url, error_url)
            rec = wave_store.add_session(site_id, order_id, amount, reference, session)
        except wave_pay.WaveError as exc:
            audit_log("wave_checkout_failed", {"ip": self.client_ip(), "siteId": site_id, "orderId": order_id, "code": exc.code, "status": exc.status})
            return None, "Le paiement Wave n'a pas pu démarrer. Réessayez ou payez au serveur."
        audit_log("wave_checkout_created", {"ip": self.client_ip(), "siteId": site_id, "orderId": order_id, "amount": amount, "sessionId": rec["id"]})
        return rec["launchUrl"], None

    def wave_close_sessions(self, site_id: str, order_id: int) -> bool:
        """Ferme chez Wave les demandes encore ouvertes. False si l'une n'a pas pu l'être."""
        for session_id in wave_store.open_sessions_for_order(site_id, order_id):
            try:
                wave_pay.expire_checkout_session(site_id, session_id)
            except wave_pay.WaveError as exc:
                audit_log("wave_expire_failed", {"siteId": site_id, "orderId": order_id, "sessionId": session_id, "code": exc.code, "status": exc.status})
                return False
            wave_store.mark_expired(session_id)
        return True

    def payment_choose(
        self, site_id: str, order_id: int, ctx: dict[str, Any], method: str, cash_amount: int
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Enregistre le choix du client. Les espèces restent à confirmer par le personnel."""
        if ctx.get("paid") or float(ctx.get("total") or 0) <= 0:
            return None, "Cette commande est déjà réglée ou introuvable."
        if method != "cash" and not wave_pay.public_info(site_id).get("mode"):
            return None, "Paiement Wave indisponible."
        with wave_checkout_lock:
            # Des espèces remplacent tout ou partie de Wave : une ancienne demande Wave ne doit plus être payable.
            if not self.wave_sync_sessions(site_id, order_id) or (
                method != "wave" and not self.wave_close_sessions(site_id, order_id)
            ):
                return None, "Impossible de vérifier le paiement Wave précédent. Réessayez ou payez au serveur."
            wave_paid = int(wave_store.order_summary(site_id, order_id).get("paidAmount") or 0)
            try:
                view = cash_store.choose(site_id, order_id, str(ctx.get("orderKey") or ""), ctx["total"], wave_paid, method, cash_amount)
            except ValueError as exc:
                return None, str(exc)
        audit_log("payment_choice", {"ip": self.client_ip(), "siteId": site_id, "orderId": order_id, "method": method, "cash": view["cashPending"]})
        return view, None

    def wave_reconcile(self, site_id: str, order_id: int) -> None:
        """Relit chez Wave les sessions ouvertes d'une commande (filet si le webhook n'est pas arrivé)."""
        if not wave_pay.checkout_enabled(site_id):
            return
        if not public_order_rate_limit_check(self.client_ip()):
            return
        self.wave_sync_sessions(site_id, order_id)

    def wave_sync_sessions(self, site_id: str, order_id: int) -> bool:
        """Relit chaque session non soldée. False si l'état d'au moins une n'a pas pu être vérifié."""
        verified = True
        for session_id in wave_store.open_sessions_for_order(site_id, order_id):
            try:
                session = wave_pay.retrieve_checkout_session(site_id, session_id)
            except wave_pay.WaveError:
                verified = False
                continue
            rec, became_paid = wave_store.apply_session_update(session)
            if rec is None:
                verified = False
            if rec and became_paid:
                audit_log("wave_payment_succeeded", {"source": "reconcile", "siteId": site_id, "orderId": order_id, "amount": rec["amount"], "sessionId": session_id, "transactionId": rec.get("transactionId")})
        return verified

    def send_html(self, status: HTTPStatus, html: str) -> None:
        """Envoie une page HTML autonome (pages de verification publique, sans app shell)."""
        body = html.encode("utf-8")
        self.send_response(status)
        self._send_security_headers()
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def guess_content_type(self, suffix: str) -> str:
        """Déduit le Content-Type HTTP à partir de l'extension de fichier."""
        mapping = {
            ".html": "text/html; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".json": "application/json; charset=utf-8",
            ".svg": "image/svg+xml",
        }
        return mapping.get(suffix, "application/octet-stream")

    def log_message(self, format: str, *args: Any) -> None:
        """Désactive la journalisation HTTP par défaut sur la sortie standard."""
        return


# ---------------------------------------------------------------------------
# Clôture automatique côté serveur (background thread, toujours actif)
# ---------------------------------------------------------------------------

def _stock_frigo_py(item: dict[str, Any]) -> float:
    """Calcule le stock en frigo d'un article."""
    if item.get("frigo") is not None:
        return max(0.0, float(item["frigo"] or 0))
    return max(0.0, float(item.get("init", 0) or 0) + float(item.get("entrees", 0) or 0) - float(item.get("sorties", 0) or 0))


def _stock_reserve_py(item: dict[str, Any]) -> float:
    """Calcule le stock en réserve d'un article (hors frigo)."""
    if item.get("reserve") is not None:
        return max(0.0, float(item["reserve"] or 0))
    total = max(0.0, float(item.get("init", 0) or 0) + float(item.get("entrees", 0) or 0) - float(item.get("sorties", 0) or 0))
    return max(0.0, total - _stock_frigo_py(item))


def _stock_actuel_py(item: dict[str, Any]) -> float:
    """Calcule le stock total actuel (frigo + réserve) d'un article."""
    if item.get("frigo") is not None or item.get("reserve") is not None:
        return max(0.0, _stock_frigo_py(item) + _stock_reserve_py(item))
    return max(0.0, float(item.get("init", 0) or 0) + float(item.get("entrees", 0) or 0) - float(item.get("sorties", 0) or 0))


def _add_calendar_days_iso(iso_date: str, days: int) -> str:
    """Ajoute un nombre de jours calendaires à une date ISO et renvoie la date ISO résultante."""
    from datetime import date, timedelta
    y, m, d = iso_date[:10].split("-")
    return (date(int(y), int(m), int(d)) + timedelta(days=days)).isoformat()


def _auto_open_next_day_after_close(state: dict[str, Any], site_id: str, closed_date: str, closing_cash: float) -> str | None:
    """Ouvre la journée comptable suivante (fonds = caisse à la fermeture) et positionne pdjWorkDateBySite."""
    today_str = _today_iso_local()
    next_date = _add_calendar_days_iso(closed_date, 1)
    if next_date > today_str:
        return None
    opening = max(0, int(round(float(closing_cash or 0))))
    books = list(state.get("dayBooks", []))
    book = next(
        (b for b in books if str(b.get("siteId", "")) == site_id and str(b.get("date", ""))[:10] == next_date),
        None,
    )
    if book and book.get("openingCashRecorded"):
        pass
    else:
        ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        snapshot: dict[str, str] = {}
        for item in state.get("stock", []):
            if str(item.get("siteId", "")) != site_id:
                continue
            snapshot[str(item.get("id"))] = _stock_actuel_py(item)
        if not book:
            book = {
                "id": int(time.time() * 1000) + 1,
                "siteId": site_id,
                "date": next_date,
                "openedAt": ts,
                "openingStockById": snapshot,
                "openingCashFcfa": opening,
                "openingCashRecorded": True,
                "openingRecordedAt": ts,
                "openingRecordedBy": "clôture auto",
                "autoOpenedFromClose": True,
                "autoOpenedFromDate": closed_date[:10],
            }
        else:
            book["openingCashFcfa"] = opening
            book["openingCashRecorded"] = True
            book["openingRecordedAt"] = ts
            book["openingRecordedBy"] = "clôture auto"
            if not book.get("openingStockById"):
                book["openingStockById"] = snapshot
            book["autoOpenedFromClose"] = True
            book["autoOpenedFromDate"] = closed_date[:10]
            if not book.get("openedAt"):
                book["openedAt"] = ts
        books = [book] + [b for b in books if not (str(b.get("siteId", "")) == site_id and str(b.get("date", ""))[:10] == next_date)]
        state["dayBooks"] = books

    pdj_map = dict(state.get("pdjWorkDateBySite") or {})
    if next_date == today_str:
        pdj_map.pop(site_id, None)
    else:
        pdj_map[site_id] = next_date
    state["pdjWorkDateBySite"] = pdj_map
    return next_date


def _server_auto_close_site(site_id: str, d_str: str) -> None:
    """Clôture automatique d'un maquis pour une date donnée. Thread-safe via store._lock (RLock)."""
    site_for_email: dict[str, Any] | None = None
    with store._lock:
        state = store._state
        # Vérification idempotente : déjà clôturé ?
        if any(sc.get("siteId") == site_id and sc.get("date") == d_str for sc in state.get("stockChecks", [])):
            return
        # Commandes encore au statut « En attente » (aligné client pendingOrdersForJournalDate)
        pending = [
            c for c in state.get("commandes", [])
            if str(c.get("siteId", "")) == site_id
            and str(c.get("date", "")).startswith(d_str)
            and str(c.get("status") or "").strip() == "En attente"
        ]
        if pending:
            print(f"[auto-cloture] Site {site_id} {d_str}: {len(pending)} commande(s) en attente — clôture reportée.", flush=True)
            return

        site_for_email = next(
            (dict(s) for s in (state.get("sites") or []) if isinstance(s, dict) and str(s.get("id") or "") == site_id),
            None,
        )
        site_stock = [item for item in state.get("stock", []) if str(item.get("siteId", "")) == site_id]
        ventes_jour = [v for v in state.get("ventes", [])
                       if str(v.get("siteId", "")) == site_id
                       and str(v.get("date", "")).startswith(d_str)]
        # Ne pas clôturer automatiquement un jour sans ventes et sans caisse ouverte
        day_books = state.get("dayBooks", [])
        day_book = next(
            (b for b in day_books if str(b.get("siteId", "")) == site_id and str(b.get("date", "")).startswith(d_str)),
            None,
        )
        day_book_exists = day_book is not None
        opened_at = str(day_book.get("openedAt") or "") if day_book else ""

        def _po_in_accounting_day(po: dict) -> bool:
            """Prédicat : le bon de commande reçu appartient-il à la journée comptable en cours de clôture ?"""
            if str(po.get("status", "")) != "Reçue":
                return False
            effective = str(po.get("receivedAt") or po.get("date", ""))
            if effective.startswith(d_str):
                return True
            # Journée comptable multi-jour : PO reçu après l'ouverture de caisse
            if opened_at and effective >= opened_at:
                return True
            return False

        po_recues_jour = [
            po for po in state.get("purchaseOrders", [])
            if str(po.get("siteId", "")) == site_id and _po_in_accounting_day(po)
        ]
        if not ventes_jour and not day_book_exists:
            print(f"[auto-cloture] Site {site_id} {d_str}: aucune vente ni caisse ouverte — clôture ignorée.", flush=True)
            return

        # Totaux paiements
        payment_totals: dict[str, float] = {}
        for v in ventes_jour:
            details = v.get("paiementDetails") or []
            if isinstance(details, list) and details:
                for d in details:
                    m = str(d.get("method") or "Espèces")
                    payment_totals[m] = payment_totals.get(m, 0.0) + float(d.get("amount") or 0)
            else:
                m = str(v.get("paiement") or "Espèces")
                net = max(0.0, float(v.get("prix") or 0) * float(v.get("qty") or 0) - float(v.get("remise") or 0))
                payment_totals[m] = payment_totals.get(m, 0.0) + net

        ca_encaisse = sum(amt for method, amt in payment_totals.items() if "dit client" not in method.lower())

        day_book = next((b for b in day_books
                         if str(b.get("siteId", "")) == site_id
                         and str(b.get("date", "")).startswith(d_str)), None)
        # Ne pas reclore un jour réouvert manuellement (évite la boucle réouverture↔auto-clôture)
        if day_book and day_book.get("manualReopenedAt"):
            print(f"[auto-cloture] Site {site_id} {d_str}: réouvert manuellement — clôture auto ignorée.", flush=True)
            return
        opening_cash = float((day_book or {}).get("openingCashFcfa") or 0)

        especes_ventes = payment_totals.get("Espèces", payment_totals.get("EspÃ¨ces", 0.0))
        especes_recouvrement = sum(
            float(r.get("montant") or 0)
            for r in state.get("creditRecoveries", [])
            if str(r.get("siteId", "")) == site_id
            and str(r.get("paidAt") or r.get("date") or "").startswith(d_str)
            and "pèces" in str(r.get("paiement") or "")
        )
        # Monnaie de clients gardée (avoir émis) : l'espèce reste physiquement en caisse → +théorique.
        especes_avoirs = sum(
            float(a.get("montant") or 0)
            for a in state.get("clientAvoirs", [])
            if str(a.get("siteId", "")) == site_id
            and str(a.get("type") or "") == "emission"
            and str(a.get("date") or "").startswith(d_str)
        )
        expected_especes = opening_cash + especes_ventes + especes_recouvrement + especes_avoirs
        closing_cash = expected_especes

        # Construire checkedItems avec valeurs théoriques
        opening_stock_by_id: dict[str, float] = {}
        if day_book and isinstance(day_book.get("openingStockById"), dict):
            for k, v in day_book["openingStockById"].items():
                try:
                    opening_stock_by_id[str(k)] = float(v)
                except (TypeError, ValueError):
                    pass

        prev_close = next((sc for sc in state.get("stockChecks", [])
                           if sc.get("siteId") == site_id and sc.get("date") == d_str), None)

        checked_items = []
        for item in site_stock:
            frigo = _stock_frigo_py(item)
            reserve = _stock_reserve_py(item)
            item_id_str = str(item.get("id", ""))
            if item_id_str in opening_stock_by_id:
                stock_at_open = opening_stock_by_id[item_id_str]
            else:
                stock_at_open = max(0.0, float(item.get("init") or 0) + float(item.get("entrees") or 0) - float(item.get("sorties") or 0))
            sorties_today = sum(
                float(v.get("qty") or 0) * max(1.0, float(v.get("formatQuantite") or v.get("packSize") or 1))
                for v in ventes_jour
                if v.get("article") == item.get("article")
            )
            expected_remaining = frigo + reserve
            counted = frigo + reserve
            ecart = 0
            checked_items.append({
                "id": item["id"],
                "article": item.get("article", ""),
                "cat": item.get("cat", ""),
                "stockAvant": stock_at_open,
                "sortiesToday": sorties_today,
                "expected": expected_remaining,
                "frigo": frigo,
                "reserve": reserve,
                "counted": counted,
                "ecart": ecart,
                "stockApres": counted,
            })

        # Mettre à jour le stock
        for checked in checked_items:
            item = next((i for i in state["stock"] if i.get("id") == checked["id"]), None)
            if not item:
                continue
            item["frigo"] = checked["frigo"]
            item["reserve"] = checked["reserve"]
            if prev_close:
                prev_item = next((pi for pi in (prev_close.get("items") or []) if pi.get("id") == checked["id"]), None)
                if prev_item:
                    if float(prev_item.get("sortiesToday") or 0) > 0:
                        item["sorties"] = max(0.0, float(item.get("sorties") or 0) - float(prev_item["sortiesToday"]))
                    prev_ecart = float(prev_item.get("ecart") or 0)
                    if prev_ecart > 0:
                        item["entrees"] = max(0.0, float(item.get("entrees") or 0) - prev_ecart)
                    elif prev_ecart < 0:
                        item["sorties"] = max(0.0, float(item.get("sorties") or 0) - abs(prev_ecart))
            if checked["sortiesToday"] > 0:
                item["sorties"] = float(item.get("sorties") or 0) + checked["sortiesToday"]
                item["lastSortieAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                item["lastSortieBy"] = "auto-cloture-serveur"
            if checked["ecart"] > 0:
                item["entrees"] = float(item.get("entrees") or 0) + checked["ecart"]
            elif checked["ecart"] < 0:
                item["sorties"] = float(item.get("sorties") or 0) + abs(checked["ecart"])

        check = {
            "id": int(time.time() * 1000),
            "siteId": site_id,
            "date": d_str,
            "createdAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "openedAt": (day_book or {}).get("openedAt", ""),
            "openingCashFcfa": opening_cash,
            "closingCashFcfa": closing_cash,
            "expectedEspecesCash": expected_especes,
            "cashEcartEspeces": 0,
            "caEncaisse": ca_encaisse,
            "caCreances": 0,
            "caCreancesEmisesJour": 0,
            "nbVentes": len(ventes_jour),
            "totauxJour": payment_totals,
            "items": checked_items,
            "autoClose": True,
        }
        state["stockChecks"] = [check] + [
            sc for sc in state.get("stockChecks", [])
            if not (sc.get("siteId") == site_id and sc.get("date") == d_str)
        ]
        pdj_map = dict(state.get("pdjWorkDateBySite") or {})
        if pdj_map.get(site_id) == d_str:
            pdj_map.pop(site_id, None)
            state["pdjWorkDateBySite"] = pdj_map

        next_opened = _auto_open_next_day_after_close(state, site_id, d_str, closing_cash)
        store._write(state)

    audit_log("auto_cloture_jour", {
        "siteId": site_id,
        "date": d_str,
        "caEncaisse": ca_encaisse,
        "nbVentes": len(ventes_jour),
        "method": "server_background",
    })
    extra = f" → journée suivante {next_opened} ouverte auto" if next_opened else ""
    print(f"[auto-cloture] Site {site_id} clôturée pour le {d_str} (CA {ca_encaisse:.0f} FCFA, {len(ventes_jour)} ventes){extra}", flush=True)
    if site_for_email:
        _send_point_ventes_email_on_cloture(site_for_email, d_str)


def _auto_cloture_check() -> None:
    """Vérifie toutes les minutes si une clôture automatique est due."""
    def _to_mins(hhmm: str) -> int:
        """Convertit une heure "HH:MM" en minutes depuis minuit."""
        try:
            h, m = hhmm[:5].split(":")
            return int(h) * 60 + int(m)
        except Exception:
            return -1

    try:
        now = time.localtime()
        today_str = time.strftime("%Y-%m-%d", now)
        current_mins = _to_mins(time.strftime("%H:%M", now))

        to_close: list[tuple[str, str]] = []
        with store._lock:
            state = store._state
            closed_by_site: dict[str, set[str]] = {}
            for sc in state.get("stockChecks", []):
                sid = str(sc.get("siteId") or "")
                d = str(sc.get("date") or "")[:10]
                if sid and len(d) >= 10:
                    closed_by_site.setdefault(sid, set()).add(d)

            for site in state.get("sites", []):
                site_id = str(site.get("id") or "")
                if not site_id or not site.get("autoClotureEnabled"):
                    continue
                cloture_time = str(site.get("autoClotureTime") or "")
                if len(cloture_time) < 5:
                    continue
                cloture_mins = _to_mins(cloture_time)
                if cloture_mins < 0:
                    continue
                closed_dates = closed_by_site.get(site_id, set())

                unclosed_dates: set[str] = set()
                # Journées ouvertes automatiquement en cascade (par _auto_open_next_day_after_close
                # juste après la clôture de la veille) : ne jamais les clôturer le jour même sous
                # prétexte que l'heure de clôture est déjà passée dans la journée calendaire — sinon
                # une journée fraîchement ouverte se retrouve reclôturée quelques secondes plus tard,
                # avec 0 vente, bloquant toute nouvelle vente (bug constaté le 31-07-2026).
                same_day_cascade_opened: set[str] = set()
                for b in state.get("dayBooks", []):
                    if str(b.get("siteId", "")) != site_id:
                        continue
                    d = str(b.get("date") or "")[:10]
                    if len(d) >= 10 and d <= today_str and d not in closed_dates:
                        unclosed_dates.add(d)
                    if b.get("autoOpenedFromClose") and str(b.get("openedAt") or "")[:10] == d:
                        same_day_cascade_opened.add(d)
                for v in state.get("ventes", []):
                    if str(v.get("siteId", "")) != site_id:
                        continue
                    d = str(v.get("date", ""))[:10]
                    if len(d) >= 10 and d <= today_str and d not in closed_dates:
                        unclosed_dates.add(d)

                for d_str in sorted(unclosed_dates):
                    if d_str < today_str:
                        to_close.append((site_id, d_str))
                        break
                    if d_str == today_str and current_mins >= cloture_mins and d_str not in same_day_cascade_opened:
                        to_close.append((site_id, d_str))
                        break

        for site_id, d_str in to_close:
            _server_auto_close_site(site_id, d_str)
    except Exception as exc:
        print(f"[auto-cloture] Erreur inattendue : {exc}", flush=True)


def _purge_expired_inmemory() -> None:
    """Purge périodique des structures en mémoire à TTL (anti-croissance lente, SRV-13)."""
    now = time.time()
    try:
        with _pre_auth_lock:
            for k in [k for k, d in _pre_auth_tokens.items() if not isinstance(d, dict) or d.get("expiresAt", 0) <= now]:
                _pre_auth_tokens.pop(k, None)
        with _reauth_lock:
            for k in [k for k, d in _reauth_tokens.items() if not isinstance(d, dict) or d.get("expiresAt", 0) <= now]:
                _reauth_tokens.pop(k, None)
        with _wa_otp_lock:
            for k in [k for k, d in _wa_otp_store.items() if not isinstance(d, dict) or d.get("expires", 0) <= now]:
                _wa_otp_store.pop(k, None)
        with _public_order_rl_lock:
            for ip in list(_public_order_rl.keys()):
                hits = [t for t in _public_order_rl.get(ip, []) if now - t < _PUBLIC_ORDER_WINDOW]
                if hits:
                    _public_order_rl[ip] = hits
                else:
                    _public_order_rl.pop(ip, None)
        with _state_put_dedup_lock:
            for k in [k for k, t in _state_put_dedup.items() if now - t >= 300]:
                _state_put_dedup.pop(k, None)
    except Exception:
        pass


# --- Rapport e-mail quotidien (point des ventes) ---------------------------------

_daily_email_sent: set[str] = set()
_daily_email_sent_lock = threading.Lock()

_license_status_cache = None


def _parse_email_list(raw: str) -> list[str]:
    """Découpe une liste d'adresses e-mail séparées par virgule / point-virgule / espace."""
    out: list[str] = []
    seen: set[str] = set()
    for part in re.split(r"[,;\s]+", str(raw or "").strip()):
        addr = part.strip()
        if not addr or "@" not in addr:
            continue
        key = addr.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(addr)
    return out


def _smtp_configured() -> bool:
    """True si le serveur SMTP est suffisamment configuré pour envoyer."""
    return bool(os.environ.get("SMTP_HOST", "").strip() and os.environ.get("SMTP_FROM", "").strip())


def _send_email(to_addrs: list[str], subject: str, body: str) -> None:
    """Envoie un e-mail texte via SMTP (TLS STARTTLS par défaut sur port 587)."""
    host = os.environ.get("SMTP_HOST", "").strip()
    from_addr = os.environ.get("SMTP_FROM", "").strip()
    if not host or not from_addr:
        raise RuntimeError("SMTP non configuré (SMTP_HOST / SMTP_FROM).")
    recipients = [a for a in to_addrs if a and "@" in a]
    if not recipients:
        raise RuntimeError("Aucun destinataire e-mail valide.")
    try:
        port = int(os.environ.get("SMTP_PORT", "587") or "587")
    except (TypeError, ValueError):
        port = 587
    user = os.environ.get("SMTP_USER", "").strip()
    password = os.environ.get("SMTP_PASSWORD", "").strip()
    use_ssl = str(os.environ.get("SMTP_SSL", "")).strip().lower() in ("1", "true", "yes")
    use_tls = str(os.environ.get("SMTP_TLS", "1")).strip().lower() not in ("0", "false", "no")

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = ", ".join(recipients)
    msg.set_content(body)

    if use_ssl:
        with smtplib.SMTP_SSL(host, port, timeout=30) as smtp:
            if user:
                smtp.login(user, password)
            smtp.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=30) as smtp:
            smtp.ehlo()
            if use_tls:
                smtp.starttls()
                smtp.ehlo()
            if user:
                smtp.login(user, password)
            smtp.send_message(msg)


def _vente_net_server(v: dict[str, Any]) -> int:
    """Montant net d'une ligne de vente (prix × qty − remise)."""
    prix = int(v.get("prix") or 0)
    qty = int(v.get("qty") or 0)
    remise = int(v.get("remise") or 0)
    return max(0, prix * qty - remise)


def _is_supplier_credit_payment(paiement: Any) -> bool:
    """True si le mode de paiement est un crédit fournisseur (dette du maquis)."""
    s = _normalize_payment_method_key(paiement)
    return "credit" in s and "fournisseur" in s


def _date_label_fr(iso_or_any: Any) -> str:
    """Convertit une date ISO (YYYY-MM-DD…) en libellé JJ/MM/AAAA, sinon retourne la chaîne brute."""
    raw = str(iso_or_any or "").strip()
    day = raw[:10]
    if len(day) == 10 and day[4] == "-" and day[7] == "-":
        y, m, d = day.split("-")
        return f"{d}/{m}/{y}"
    return raw or "—"


def _send_time_hm() -> str:
    """Heure locale HH:MM pour l'horodatage d'envoi du rapport."""
    return time.strftime("%H:%M", time.localtime())


def _open_supplier_creanciers(
    site_id: str,
    charges: list[dict[str, Any]] | None = None,
    purchase_orders: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Dettes fournisseur ouvertes pour un maquis (miroir Stock → Créanciers).

    Retourne (commandes crédit non reçues/annulées, charges crédit non réglées).
    """
    pending_orders: list[dict[str, Any]] = []
    for po in purchase_orders or []:
        if not isinstance(po, dict):
            continue
        if str(po.get("siteId") or "") != site_id:
            continue
        status = str(po.get("status") or "").strip()
        if status in ("Reçue", "Recue", "Annulée", "Annulee"):
            continue
        if not _is_supplier_credit_payment(po.get("payment") or po.get("paiement")):
            continue
        pending_orders.append(po)
    pending_orders.sort(key=lambda p: str(p.get("date") or ""), reverse=True)

    open_charges: list[dict[str, Any]] = []
    for charge in charges or []:
        if not isinstance(charge, dict):
            continue
        if str(charge.get("siteId") or "") != site_id:
            continue
        if not _is_supplier_credit_payment(charge.get("paiement") or charge.get("payment")):
            continue
        if charge.get("supplierDebtPaidAt"):
            continue
        open_charges.append(charge)
    open_charges.sort(key=lambda c: str(c.get("date") or ""), reverse=True)
    return pending_orders, open_charges


def _credit_issued_on_vente(v: dict[str, Any]) -> int:
    """Montant de crédit client émis sur une ligne de vente (0 si paiement comptant)."""
    net = _vente_net_server(v)
    details = v.get("paiementDetails")
    if not (isinstance(details, list) and details):
        details = [{"method": v.get("paiement") or "", "amount": net}]
    credit_amount = 0
    for det in details:
        if not isinstance(det, dict):
            continue
        if _is_credit_client_method(det.get("method")):
            credit_amount += int(det.get("amount") or 0)
    if credit_amount <= 0 and _is_a_regler_paiement(v.get("paiement")):
        credit_amount = net
    return max(0, credit_amount)


def _credit_first_opened_iso(v: dict[str, Any]) -> str:
    """Date ISO de prise du crédit pour une vente (soldAt / createdAt / date)."""
    for key in ("soldAt", "createdAt"):
        raw = str(v.get(key) or "").strip()
        if raw:
            return raw[:10] if len(raw) >= 10 else raw
    return str(v.get("date") or "")[:10]


def _credit_outstanding_entries(
    site_id: str,
    ventes: list[dict[str, Any]] | None = None,
    credit_recoveries: list[dict[str, Any]] | None = None,
) -> list[tuple[str, int, str]]:
    """Soldes débiteurs > 0 pour un maquis : (nom, reste dû, date 1re prise crédit JJ/MM/AAAA).

    Miroir de creditOutstandingMap() + creditFirstOpenedLabelByDebtor() côté app.
    """
    issued: dict[str, int] = {}
    first_iso: dict[str, str] = {}
    for v in ventes or []:
        if not isinstance(v, dict):
            continue
        if str(v.get("siteId") or "") != site_id:
            continue
        amount = _credit_issued_on_vente(v)
        if amount <= 0:
            continue
        name = _debtor_display_key(v.get("debiteur") or v.get("client") or "Client inconnu")
        issued[name] = issued.get(name, 0) + amount
        day = _credit_first_opened_iso(v)
        if day and (name not in first_iso or day < first_iso[name]):
            first_iso[name] = day
    for p in credit_recoveries or []:
        if not isinstance(p, dict):
            continue
        if str(p.get("siteId") or "") != site_id:
            continue
        name = _debtor_display_key(p.get("debiteur") or "Client inconnu")
        if name not in issued:
            continue
        issued[name] = issued.get(name, 0) - int(p.get("montant") or 0)
    entries: list[tuple[str, int, str]] = []
    for name, bal in issued.items():
        if bal <= 0:
            continue
        entries.append((name, bal, _date_label_fr(first_iso.get(name) or "")))
    entries.sort(key=lambda x: (-x[1], x[0]))
    return entries


def _fmt_fcfa_plain(n: int) -> str:
    """Formate un montant entier avec espaces (ex. 1 250 000 FCFA)."""
    s = str(abs(int(n)))
    groups: list[str] = []
    while len(s) > 3:
        groups.append(s[-3:])
        s = s[:-3]
    groups.append(s)
    return ("-" if n < 0 else "") + " ".join(reversed(groups)) + " FCFA"


def _format_daily_ventes_report(
    site: dict[str, Any],
    report_date: str,
    ventes: list[dict[str, Any]],
    stock_checks: list[dict[str, Any]],
    credit_recoveries: list[dict[str, Any]] | None = None,
    commandes: list[dict[str, Any]] | None = None,
) -> str:
    """Construit le corps texte du point des ventes pour une date (veille en général)."""
    site_id = str(site.get("id") or "")
    nom = str(site.get("nom") or site.get("name") or site_id or "Maquis")
    try:
        y, m, d = report_date.split("-")
        date_label = f"{d}/{m}/{y}"
    except ValueError:
        date_label = report_date

    ventes_jour = [
        v for v in (ventes or [])
        if isinstance(v, dict)
        and str(v.get("siteId") or "") == site_id
        and str(v.get("date") or "")[:10] == report_date
    ]
    totaux: dict[str, int] = {}
    ca_total = 0
    for v in ventes_jour:
        net = _vente_net_server(v)
        ca_total += net
        details = v.get("paiementDetails")
        if isinstance(details, list) and details:
            for det in details:
                if not isinstance(det, dict):
                    continue
                method = str(det.get("method") or "Autre").strip() or "Autre"
                amount = int(det.get("amount") or 0)
                if amount <= 0:
                    continue
                totaux[method] = totaux.get(method, 0) + amount
        else:
            method = str(v.get("paiement") or "Autre").strip() or "Autre"
            totaux[method] = totaux.get(method, 0) + net

    by_article: dict[str, dict[str, int]] = {}
    for v in ventes_jour:
        art = str(v.get("article") or "—").strip() or "—"
        qty = max(0, int(v.get("qty") or 0))
        net = _vente_net_server(v)
        bucket = by_article.setdefault(art, {"qty": 0, "total": 0})
        bucket["qty"] += qty
        bucket["total"] += net
    top_articles = sorted(by_article.items(), key=lambda x: x[1]["total"], reverse=True)[:12]

    recouvrements = [
        r for r in (credit_recoveries or [])
        if isinstance(r, dict)
        and str(r.get("siteId") or "") == site_id
        and (
            str(r.get("date") or "")[:10] == report_date
            or str(r.get("paidAt") or "")[:10] == report_date
        )
    ]
    ca_recouv = sum(int(r.get("montant") or 0) for r in recouvrements)

    # Commandes encore ouvertes = en attente d'encaissement (pas Payé / Annulé)
    pending_orders: list[dict[str, Any]] = []
    pending_total = 0
    for order in commandes or []:
        if not isinstance(order, dict):
            continue
        if str(order.get("siteId") or "") != site_id:
            continue
        if str(order.get("date") or "")[:10] != report_date:
            continue
        if _order_status_finalized(order.get("status") or order.get("statut")):
            continue
        lines_ord = [ln for ln in (order.get("lignes") or []) if isinstance(ln, dict)]
        if not lines_ord:
            continue
        order_net = sum(_vente_net_server(ln) for ln in lines_ord)
        pending_orders.append(order)
        pending_total += order_net

    check = next(
        (
            sc for sc in (stock_checks or [])
            if isinstance(sc, dict)
            and str(sc.get("siteId") or "") == site_id
            and str(sc.get("date") or "")[:10] == report_date
        ),
        None,
    )

    lines = [
        f"Point des ventes — {nom}",
        f"Date comptable : {date_label}",
        f"Envoi du rapport : {_date_label_fr(datetime.now().strftime('%Y-%m-%d'))} {_send_time_hm()}",
        "",
        f"Nombre de lignes de vente : {len(ventes_jour)}",
        f"CA ventes encaissées : {_fmt_fcfa_plain(ca_total)}",
    ]
    if pending_orders:
        lines.append(
            f"En attente d'encaissement : {len(pending_orders)} commande(s) — {_fmt_fcfa_plain(pending_total)}"
        )
        lines.append(f"CA théorique (encaissé + attente) : {_fmt_fcfa_plain(ca_total + pending_total)}")
    if ca_recouv:
        lines.append(f"Recouvrement crédit : {_fmt_fcfa_plain(ca_recouv)} ({len(recouvrements)} versement(s))")
    if totaux:
        lines.append("")
        lines.append("Répartition paiements (encaissé) :")
        for method, amount in sorted(totaux.items(), key=lambda x: -x[1]):
            lines.append(f"  • {method} : {_fmt_fcfa_plain(amount)}")
    if top_articles:
        lines.append("")
        lines.append("Top articles (encaissés) :")
        for art, stats in top_articles:
            lines.append(f"  • {art} — qty {stats['qty']} — {_fmt_fcfa_plain(stats['total'])}")
    if pending_orders:
        lines.append("")
        lines.append(f"Commandes en attente d'encaissement ({len(pending_orders)}) :")
        for order in pending_orders[:25]:
            oid = order.get("id", "?")
            client = str(order.get("client") or order.get("table") or "Client").strip() or "Client"
            statut = str(order.get("status") or order.get("statut") or "En attente").strip() or "En attente"
            server = str(order.get("server") or order.get("serveur") or "").strip()
            lignes_ord = [ln for ln in (order.get("lignes") or []) if isinstance(ln, dict)]
            order_net = sum(_vente_net_server(ln) for ln in lignes_ord)
            n_lines = len(lignes_ord)
            who = f" · {server}" if server else ""
            lines.append(
                f"  • #{oid} · {client} · {statut}{who} · {n_lines} ligne(s) · {_fmt_fcfa_plain(order_net)}"
            )
            # Détail articles (max 6 lignes par commande)
            for ln in lignes_ord[:6]:
                art = str(ln.get("article") or "—").strip() or "—"
                qty = int(ln.get("qty") or 0)
                lines.append(f"      - {art} ×{qty} · {_fmt_fcfa_plain(_vente_net_server(ln))}")
            if n_lines > 6:
                lines.append(f"      - … +{n_lines - 6} autre(s) ligne(s)")
        if len(pending_orders) > 25:
            lines.append(f"  … +{len(pending_orders) - 25} autre(s) commande(s)")
    if check:
        lines.append("")
        lines.append("Clôture PDJ :")
        lines.append(f"  CA encaissé (fiche) : {_fmt_fcfa_plain(int(check.get('caEncaisse') or 0))}")
        lines.append(f"  Ouverture caisse : {_fmt_fcfa_plain(int(check.get('openingCashFcfa') or 0))}")
        lines.append(f"  Caisse dénombrée : {_fmt_fcfa_plain(int(check.get('closingCashFcfa') or 0))}")
        ecart = int(check.get("cashEcartEspeces") or 0)
        lines.append(f"  Écart espèces : {'+' if ecart >= 0 else ''}{_fmt_fcfa_plain(ecart)}")
        closed_by = str(check.get("managerConfirmedBy") or check.get("closedBy") or "").strip()
        if closed_by:
            lines.append(f"  Clôturé par : {closed_by}")
    else:
        lines.append("")
        lines.append("Note : journée non clôturée (ou fiche absente) — totaux calculés depuis les ventes.")

    # Crédits clients (snapshot courant — clients qui doivent encore au maquis)
    credit_entries = _credit_outstanding_entries(site_id, ventes, credit_recoveries)
    lines.append("")
    if credit_entries:
        total_due = sum(amount for _, amount, _ in credit_entries)
        lines.append("Crédits clients (reste à payer) :")
        lines.append(f"  Total dû : {_fmt_fcfa_plain(total_due)} — {len(credit_entries)} débiteur(s)")
        for name, amount, opened in credit_entries[:40]:
            when = opened if opened and opened != "—" else "date inconnue"
            lines.append(f"  • {name} · depuis {when} · {_fmt_fcfa_plain(amount)}")
        if len(credit_entries) > 40:
            lines.append(f"  … +{len(credit_entries) - 40} autre(s) débiteur(s)")
    else:
        lines.append("Crédits clients : aucun solde débiteur actif.")

    lines += [
        "",
        "—",
        "Message automatique Cave des Amis (rapport quotidien).",
    ]
    return "\n".join(lines)


def _send_email_async(to_addrs: list[str], subject: str, body: str, *, audit_event: str = "email_send") -> None:
    """Envoie un e-mail en arrière-plan (thread daemon)."""
    recipients = list(to_addrs)

    def run() -> None:
        try:
            _send_email(recipients, subject, body)
            print(f"[email] OK → {', '.join(recipients)} | {subject}", flush=True)
            audit_log(audit_event, {"to": recipients, "subject": subject[:200]})
        except Exception as ex:
            print(f"[email] ÉCHEC → {recipients}: {ex}", flush=True)
            audit_log(f"{audit_event}_failed", {"error": str(ex), "to": recipients})

    threading.Thread(target=run, daemon=True, name="email-send").start()



def _email_report_mode(site: dict[str, Any]) -> str:
    """Mode d'envoi du point e-mail : cloture | heure | plage."""
    mode = str((site or {}).get("emailDailyReportMode") or "cloture").strip().lower()
    if mode in ("heure", "time", "fixed"):
        return "heure"
    if mode in ("plage", "window", "range"):
        return "plage"
    return "cloture"


def _hhmm_to_mins(hhmm: str) -> int:
    try:
        h, m = str(hhmm or "00:00")[:5].split(":")
        return int(h) * 60 + int(m)
    except Exception:
        return -1


def _send_point_ventes_email_report(
    site: dict[str, Any],
    report_date: str,
    *,
    reason: str = "cloture",
) -> None:
    """Envoie le point des ventes (clôture ou planification horaire)."""
    if not _smtp_configured():
        print(f"[email] {reason} ignoré : SMTP non configuré", flush=True)
        return
    if not isinstance(site, dict) or not site.get("emailDailyReportEnabled"):
        return
    site_id = str(site.get("id") or "")
    day = str(report_date or "")[:10]
    if not site_id or not day:
        return
    addrs = _parse_email_list(str(site.get("emailDailyReportAddresses") or ""))
    if not addrs:
        addrs = _parse_email_list(os.environ.get("EMAIL_DAILY_TO", ""))
    if not addrs:
        print(f"[email] {reason} site={site_id} date={day} : aucune adresse", flush=True)
        return

    dedupe_key = f"{reason}|{site_id}|{day}"
    with _daily_email_sent_lock:
        if dedupe_key in _daily_email_sent:
            print(f"[email] {reason} site={site_id} date={day} : déjà envoyé", flush=True)
            return
        _daily_email_sent.add(dedupe_key)

    try:
        with store._lock:
            state = store._state
            ventes_snap = list(state.get("ventes") or [])
            checks_snap = list(state.get("stockChecks") or [])
            recoveries_snap = list(state.get("creditRecoveries") or [])
            commandes_snap = list(state.get("commandes") or [])
        nom = str(site.get("nom") or site.get("id") or "Maquis")
        try:
            y, m, d = day.split("-")
            date_label = f"{d}/{m}/{y}"
        except ValueError:
            date_label = day
        body = _format_daily_ventes_report(
            site, day, ventes_snap, checks_snap, recoveries_snap, commandes_snap
        )
        subject = f"Point des ventes — {nom} — journée comptable {date_label}"
        _send_email_async(addrs, subject, body, audit_event=f"email_{reason}_ventes")
        print(f"[email] Rapport {reason} site={site_id} date={day} → {', '.join(addrs)}", flush=True)
    except Exception as exc:
        print(f"[email] Erreur rapport {reason} site={site_id}: {exc}", flush=True)
        with _daily_email_sent_lock:
            _daily_email_sent.discard(dedupe_key)


def _daily_email_schedule_check() -> None:
    """Envoie le point des ventes selon l'heure / plage configurée par maquis (pas à la clôture)."""
    if not _smtp_configured():
        return
    try:
        now = time.localtime()
        today_str = time.strftime("%Y-%m-%d", now)
        current_mins = _hhmm_to_mins(time.strftime("%H:%M", now))
        yesterday = (datetime.now().date() - timedelta(days=1)).strftime("%Y-%m-%d")

        jobs: list[tuple[dict[str, Any], str]] = []
        with store._lock:
            state = store._state
            for site in state.get("sites") or []:
                if not isinstance(site, dict) or not site.get("emailDailyReportEnabled"):
                    continue
                mode = _email_report_mode(site)
                if mode == "cloture":
                    continue
                site_id = str(site.get("id") or "")
                if not site_id:
                    continue
                addrs = _parse_email_list(str(site.get("emailDailyReportAddresses") or ""))
                if not addrs and not _parse_email_list(os.environ.get("EMAIL_DAILY_TO", "")):
                    continue

                due = False
                if mode == "heure":
                    due_mins = _hhmm_to_mins(str(site.get("emailDailyReportTime") or "10:00"))
                    if due_mins < 0:
                        continue
                    # Fenêtre de 30 minutes après l'heure choisie
                    if current_mins < due_mins or current_mins > due_mins + 30:
                        continue
                    due = True
                elif mode == "plage":
                    start_m = _hhmm_to_mins(str(site.get("emailDailyReportTimeStart") or "09:00"))
                    end_m = _hhmm_to_mins(str(site.get("emailDailyReportTimeEnd") or "11:00"))
                    if start_m < 0 or end_m < 0:
                        continue
                    if start_m <= end_m:
                        in_range = start_m <= current_mins <= end_m
                    else:
                        # Plage qui chevauche minuit
                        in_range = current_mins >= start_m or current_mins <= end_m
                    if not in_range:
                        continue
                    due = True
                if not due:
                    continue
                # Une seule fois par jour calendaire d'envoi pour la veille
                dedupe_probe = f"schedule|{site_id}|{yesterday}"
                with _daily_email_sent_lock:
                    if dedupe_probe in _daily_email_sent:
                        continue
                jobs.append((dict(site), yesterday))

        for site, report_date in jobs:
            # La dédup est gérée dans _send_point_ventes_email_report (clé schedule|site|date)
            _send_point_ventes_email_report(site, report_date, reason="schedule")
    except Exception as exc:
        print(f"[email] Erreur schedule report : {exc}", flush=True)


def _send_point_ventes_email_on_cloture(
    site: dict[str, Any],
    report_date: str,
    *,
    ventes: list[dict[str, Any]] | None = None,
    stock_checks: list[dict[str, Any]] | None = None,
    credit_recoveries: list[dict[str, Any]] | None = None,
    commandes: list[dict[str, Any]] | None = None,
) -> None:
    """Envoie le point à la clôture uniquement si le maquis est en mode « cloture »."""
    if not isinstance(site, dict):
        return
    if _email_report_mode(site) != "cloture":
        print(
            f"[email] Clôture site={site.get('id')} : mode={_email_report_mode(site)} — pas d'envoi à la clôture",
            flush=True,
        )
        return
    _send_point_ventes_email_report(site, report_date, reason="cloture")



def _tenant_license_for_session(session: dict[str, Any] | None) -> dict[str, Any] | None:
    """Statut licence commerciale lié au compte (provision portail), si présent.

    Uniquement les champs licence du **compte connecté** — jamais ceux d'un maquis
    accessible (un superadmin éditeur voit tous les sites clients et ne doit pas
    hériter de la licence d'un autre client).
    """
    if not session:
        return None
    username = str(session.get("username") or "").strip()
    if not username:
        return None
    # Comptes plateforme éditeur : pas de licence SaaS client
    if username.strip().lower() in ("admin", "tanoh"):
        return None
    with store._lock:
        users = list((store._state.get("auth") or {}).get("users") or [])
        user = auth_user_row_by_username(username, users)
        sites = list(store._state.get("sites") or [])
    if not user:
        return None
    license_id = str(user.get("licenseId") or "").strip()
    dep_id = str(user.get("licenseDeploymentId") or "").strip()
    if not license_id and not dep_id:
        return None
    expires = str(user.get("licenseExpires") or "")
    sites_max = user.get("licenseSitesMax")
    customer = str(user.get("licenseCustomer") or "")

    # Compter les maquis liés à ce déploiement / autorisés
    sites_used = 0
    for s in sites:
        if not isinstance(s, dict):
            continue
        sid = str(s.get("id") or "")
        if dep_id and str(s.get("licenseDeploymentId") or "") == dep_id:
            sites_used += 1
        elif sid in {str(x) for x in (user.get("allowedSiteIds") or []) if str(x)}:
            sites_used += 1
    # éviter double comptage
    if dep_id:
        sites_used = len(
            [
                s
                for s in sites
                if isinstance(s, dict) and str(s.get("licenseDeploymentId") or "") == dep_id
            ]
        )
        if sites_used == 0:
            sites_used = len([x for x in (user.get("allowedSiteIds") or []) if str(x)])

    state = "ok"
    message = "Licence client active (liée au compte)."
    days_left = None
    if expires:
        try:
            exp_d = datetime.strptime(expires[:10], "%Y-%m-%d").date()
            today = datetime.now(timezone.utc).date()
            days_left = (exp_d - today).days
            if days_left < 0:
                state = "expired"
                message = "Licence client expirée — contactez l'éditeur pour renouveler."
            elif days_left <= 7:
                state = "grace"
                message = f"Licence client bientôt expirée ({days_left} j. restants)."
            else:
                message = "Licence client valide."
        except ValueError:
            state = "invalid"
            message = "Date d'expiration de licence invalide."

    return {
        "required": True,
        "state": state,
        "message": message,
        "customer": customer or None,
        "expires": expires or None,
        "daysLeft": days_left,
        "sitesMax": sites_max,
        "sitesUsed": sites_used,
        "features": [],
        "licenseId": license_id or None,
        "deploymentId": dep_id or None,
        "scope": "account",
    }


def _license_env_required() -> bool:
    """True si MAQUIS_LICENSE_REQUIRED active la validation au démarrage."""
    return str(os.environ.get("MAQUIS_LICENSE_REQUIRED", "0")).strip().lower() in ("1", "true", "yes", "on")


def _license_grace_days() -> int:
    try:
        return max(0, int(os.environ.get("MAQUIS_LICENSE_GRACE_DAYS", "7") or "7"))
    except (TypeError, ValueError):
        return 7


def _refresh_license_status_cache() -> Any:
    """Recalcule et mémorise le statut de licence courant."""
    global _license_status_cache
    required = _license_env_required()
    token = mm_license.read_license_token(path=BASE_DIR / "license.key")
    secret = os.environ.get("MAQUIS_LICENSE_SECRET", "").strip()
    dep = os.environ.get("MAQUIS_DEPLOYMENT_ID", "").strip()
    _license_status_cache = mm_license.license_status(
        required=required,
        token=token,
        secret=secret,
        deployment_id=dep,
        grace_days=_license_grace_days(),
    )
    return _license_status_cache


def _get_license_status_cached() -> Any:
    global _license_status_cache
    if _license_status_cache is None:
        return _refresh_license_status_cache()
    return _license_status_cache


def _enforce_license_at_startup() -> None:
    """Valide la licence au démarrage si requise ; sinon mode ouvert."""
    # Sync optionnelle depuis le portail avant contrôle
    try:
        _license_online_sync_once(quiet=True)
    except Exception as exc:
        print(f"[license] sync portail (démarrage) : {exc}", flush=True)
    status = _refresh_license_status_cache()
    if status.state == "disabled":
        print("[license] non requise (mode ouvert) — MAQUIS_LICENSE_REQUIRED non activé.", flush=True)
        return
    if status.state in ("ok", "grace"):
        cust = (status.payload or {}).get("cust", "?")
        exp = (status.payload or {}).get("exp") or "perpétuelle"
        print(f"[license] OK — client={cust} exp={exp} state={status.state}", flush=True)
        if status.state == "grace":
            print(f"[license] ATTENTION : {status.message}", flush=True)
        try:
            audit_log("license_ok", {"state": status.state, "customer": cust})
        except Exception:
            pass
        return
    print(f"[license] REFUSÉ — {status.message}", flush=True)
    try:
        audit_log("license_invalid", {"state": status.state})
    except Exception:
        pass
    raise SystemExit(2)


def _apply_license_bootstrap_admin(bootstrap: dict[str, Any]) -> bool:
    """Crée le superadmin lié à la licence + maquis + stock boissons. Retourne True si écriture."""
    if not isinstance(bootstrap, dict):
        return False
    username = str(bootstrap.get("username") or "").strip()
    password = str(bootstrap.get("password") or "")
    if not username or not password:
        return False
    dep_id = str(bootstrap.get("deploymentId") or os.environ.get("MAQUIS_DEPLOYMENT_ID") or "").strip()
    license_id = str(bootstrap.get("licenseId") or "").strip()
    site = bootstrap.get("site") if isinstance(bootstrap.get("site"), dict) else None
    stock_rows = bootstrap.get("stock") if isinstance(bootstrap.get("stock"), list) else []

    with store._lock:
        state = store._state
        sites = list(state.get("sites") or [])
        stock = list(state.get("stock") or [])
        next_id = dict(state.get("nextId") or {})

        site_id = ""
        if site and site.get("id") and site.get("nom"):
            site_id = str(site.get("id"))
            site_row = dict(site)
            site_row["licenseDeploymentId"] = dep_id
            site_row["licenseId"] = license_id
            site_row["licenseExpires"] = str(bootstrap.get("expires") or "")
            site_row["licenseSitesMax"] = bootstrap.get("sitesMax")
            site_row["licenseCustomer"] = str(bootstrap.get("customer") or "")
            existing_site = next((s for s in sites if str(s.get("id")) == site_id), None)
            if existing_site is None:
                sites = [*sites, site_row]
            else:
                sites = [
                    ({**s, **{k: site_row[k] for k in (
                        "licenseDeploymentId", "licenseId", "licenseExpires",
                        "licenseSitesMax", "licenseCustomer",
                    ) if k in site_row}} if str(s.get("id")) == site_id else s)
                    for s in sites
                ]

            # Ajouter le stock uniquement s'il n'y a encore aucune ligne pour ce site
            has_stock = any(str(s.get("siteId") or "") == site_id for s in stock if isinstance(s, dict))
            if not has_stock and stock_rows:
                max_stock_id = 0
                for s in stock:
                    try:
                        max_stock_id = max(max_stock_id, int(s.get("id") or 0))
                    except (TypeError, ValueError):
                        pass
                try:
                    cursor = max(int(next_id.get("stock") or 1), max_stock_id + 1)
                except (TypeError, ValueError):
                    cursor = max_stock_id + 1
                new_stock: list[dict[str, Any]] = []
                for raw in stock_rows:
                    if not isinstance(raw, dict):
                        continue
                    row = dict(raw)
                    row["id"] = cursor
                    row["siteId"] = site_id
                    new_stock.append(row)
                    cursor += 1
                stock = [*stock, *new_stock]
                next_id["stock"] = cursor

        auth = state.setdefault("auth", {})
        users = list(auth.get("users") or [])
        allowed = [site_id] if site_id else [
            str(s.get("id")) for s in sites if isinstance(s, dict) and s.get("id")
        ]
        new_row = {
            "username": username,
            "passwordHash": hash_password(password),
            "role": "superadmin",
            "allowedSiteIds": allowed,
            "mustChangePassword": True,
            "passwordChangedAt": PASSWORD_FORCE_CHANGE_AT,
            "licenseBootstrap": True,
            "licenseDeploymentId": dep_id,
            "licenseId": license_id,
            "licenseExpires": str(bootstrap.get("expires") or ""),
            "licenseSitesMax": bootstrap.get("sitesMax"),
            "licenseCustomer": str(bootstrap.get("customer") or ""),
            "licenseToken": str(bootstrap.get("token") or ""),
        }
        existing = auth_user_row_by_username(username, users)
        if existing:
            updated = []
            for u in users:
                if str(u.get("username") or "").strip().lower() == username.lower():
                    merged = {**u, **new_row}
                    # conserver les maquis déjà autorisés en plus du nouveau
                    old_sites = [str(x) for x in (u.get("allowedSiteIds") or []) if str(x)]
                    merged["allowedSiteIds"] = list(dict.fromkeys([*old_sites, *allowed]))
                    updated.append(merged)
                else:
                    updated.append(u)
            auth["users"] = updated
        else:
            auth["users"] = [*users, new_row]

        state["sites"] = sites
        state["stock"] = stock
        state["nextId"] = next_id
        store._write(state)

    try:
        audit_log(
            "license_bootstrap_admin",
            {
                "username": username,
                "role": "superadmin",
                "deploymentId": dep_id,
                "licenseId": license_id,
                "siteId": site_id,
                "stockCount": len(stock_rows or []),
            },
        )
    except Exception:
        pass
    print(
        f"[license] Bootstrap : superadmin={username} maquis={site_id or '-'} stock={len(stock_rows or [])}",
        flush=True,
    )
    return True


def _license_online_sync_once(*, quiet: bool = False) -> None:
    """Tire la licence active depuis le portail si MAQUIS_LICENSE_SERVER_URL est défini."""
    url = os.environ.get("MAQUIS_LICENSE_SERVER_URL", "").strip()
    if not url:
        return
    dep = os.environ.get("MAQUIS_DEPLOYMENT_ID", "").strip()
    secret = os.environ.get("MAQUIS_LICENSE_SECRET", "").strip()
    if not dep or not secret:
        if not quiet:
            print("[license] sync ignorée : DEPLOYMENT_ID / LICENSE_SECRET manquants", flush=True)
        return
    try:
        from license_sync import claim_bootstrap_on_server, sync_license_once
    except ImportError:
        print("[license] license_sync.py manquant — sync désactivée", flush=True)
        return
    result = sync_license_once(
        server_url=url,
        deployment_id=dep,
        license_secret=secret,
        license_path=BASE_DIR / "license.key",
    )
    if result.get("changed"):
        _refresh_license_status_cache()
        print(
            f"[license] renouvellement en ligne appliqué — lid={result.get('licenseId')} exp={result.get('expires') or 'perpétuelle'}",
            flush=True,
        )
        try:
            audit_log("license_online_sync", {"licenseId": result.get("licenseId"), "expires": result.get("expires")})
        except Exception:
            pass
    elif not quiet:
        print("[license] sync portail : déjà à jour", flush=True)

    boot = result.get("bootstrapAdmin")
    if isinstance(boot, dict) and boot.get("username") and boot.get("password"):
        try:
            if _apply_license_bootstrap_admin(boot):
                claim_bootstrap_on_server(
                    server_url=url,
                    deployment_id=dep,
                    license_secret=secret,
                    username=str(boot.get("username") or ""),
                )
        except Exception as exc:
            print(f"[license] bootstrap admin échoué : {exc}", flush=True)


def _start_license_sync_thread() -> None:
    """Boucle de fond : renouvelle la licence depuis le portail (si configuré)."""
    url = os.environ.get("MAQUIS_LICENSE_SERVER_URL", "").strip()
    if not url:
        return
    try:
        interval = int(os.environ.get("MAQUIS_LICENSE_SYNC_HOURS", "6") or "6")
    except ValueError:
        interval = 6
    interval = max(1, interval)
    sleep_sec = interval * 3600

    def loop() -> None:
        while True:
            time.sleep(sleep_sec)
            try:
                _license_online_sync_once(quiet=False)
            except Exception as exc:
                print(f"[license] sync portail échouée : {exc}", flush=True)

    threading.Thread(target=loop, daemon=True, name="license-sync").start()
    print(f"[license] Sync portail activée → {url} (toutes les {interval} h)", flush=True)


def _start_auto_cloture_thread() -> None:
    """Lance le thread d'arrière-plan qui vérifie périodiquement les clôtures automatiques."""
    def loop() -> None:
        """Boucle de fond : clôtures auto, e-mails planifiés, purge sessions."""
        while True:
            time.sleep(60)
            _auto_cloture_check()
            _daily_email_schedule_check()
            _purge_expired_inmemory()
    threading.Thread(target=loop, daemon=True, name="auto-cloture").start()
    print("[auto-cloture] Planificateur de clôture automatique démarré.", flush=True)
    if _smtp_configured():
        print("[email] SMTP configuré — point des ventes : clôture / heure / plage (paramétrable par maquis).", flush=True)
    else:
        print("[email] SMTP non configuré (SMTP_HOST / SMTP_FROM) — rapports e-mail désactivés.", flush=True)


def main() -> None:
    """Démarre le serveur HTTP : choix du port libre, planificateur de clôture, boucle d'écoute."""
    host = _env_first("MAQUIS_MANAGER_HOST", "TDB_BAR_HOST", default="0.0.0.0")
    requested_port = int(_env_first("MAQUIS_MANAGER_PORT", "TDB_BAR_PORT", default="8000"))
    candidate_ports = []
    for port in (requested_port, 8001, 8080, 8765):
        if port not in candidate_ports:
            candidate_ports.append(port)

    server = None
    bound_port = None
    last_error = None

    for port in candidate_ports:
        try:
            server = ThreadingHTTPServer((host, port), AppHandler)
            bound_port = port
            break
        except OSError as error:
            last_error = error
            continue

    if server is None or bound_port is None:
        message = "Impossible de demarrer le serveur. Aucun port disponible."
        if isinstance(last_error, OSError):
            message += f" Derniere erreur: {last_error}"
        raise OSError(message)

    _enforce_license_at_startup()
    _start_license_sync_thread()
    _start_auto_cloture_thread()
    print(f"Maquis Manager server running on http://127.0.0.1:{bound_port}", flush=True)
    print(f"Storage mode: {STORAGE_MODE}", flush=True)
    print(f"Sauvegardes automatiques dans {BACKUP_DIR} (garder jusqu'a {BACKUP_KEEP_COUNT} fichiers par type)", flush=True)
    _wa_phone_id = os.environ.get("WHATSAPP_PHONE_NUMBER_ID", "").strip()
    _wa_token = os.environ.get("WHATSAPP_ACCESS_TOKEN", "").strip()
    if _wa_phone_id and _wa_token:
        print(f"WhatsApp: ACTIF (Phone ID={_wa_phone_id})", flush=True)
    else:
        print("WhatsApp: NON CONFIGURE - demarrer via lancer.bat pour activer les notifications", flush=True)
    try:
        hostname = socket.gethostname()
        lan_ip = socket.gethostbyname(hostname)
        if lan_ip and not lan_ip.startswith("127."):
            print(f"Reseau local: http://{lan_ip}:{bound_port}")
    except OSError:
        pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
