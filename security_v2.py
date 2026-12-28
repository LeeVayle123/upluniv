"""
UPL Attendance — Module de sécurité V2 / V3
- QR dynamique signé HMAC (rotation 15 s, tolérance ±1 créneau)
- Auto-enregistrement vérifié par OTP Email (HMAC-SHA256, expiration 5 min)
- Liaison stricte 1 matricule = 1 téléphone (cookie HttpOnly Secure signé)
- Codes d'audit standardisés & retours étudiant neutres (anti-indice)
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import os
import secrets
import smtplib
import threading
import time
import urllib.error
import urllib.request
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Any, Optional, Tuple

import qrcode

# --- CONFIGURATION GLOBALE (pilotable par variables d'environnement Render) ---
SECRET_KEY = os.environ.get("SECRET_KEY") or os.environ.get("FLASK_SECRET_KEY") or "upl_dev_secret_change_in_prod_2026"
REQUIRE_DYNAMIC_QR = os.environ.get("REQUIRE_DYNAMIC_QR", "false").strip().lower() in ("1", "true", "yes", "on")

QR_ROTATION_SECONDS = int(os.environ.get("QR_ROTATION_SECONDS", "15"))
QR_GRACE_SLOTS = int(os.environ.get("QR_GRACE_SLOTS", "1"))  # +1 créneau de grâce = max ~30s

DEVICE_COOKIE_NAME = "upl_device"
DEVICE_COOKIE_MAX_AGE = 365 * 24 * 3600  # 1 an

OTP_TTL_SECONDS = 300  # 5 minutes
OTP_MAX_ATTEMPTS = 5

# Probabilité de contrôle ciblé aléatoire en deux temps (0.0 à 1.0)
RANDOM_CHECK_PROBABILITY = float(os.environ.get("RANDOM_CHECK_PROBABILITY", "0.10"))

# Messages strictement neutres côté étudiant (anti-indice)
STUDENT_SUCCESS_MSG = "Présence signée"
STUDENT_FAILURE_MSG = "Échec de validation"

# Référentiel des codes d'audit (miroir de audit_refusal_codes en SQL)
AUDIT_CODES = {
    "OK":                {"severity": "INFO", "label_fr": "Présence validée (QR + GPS + appareil)", "triggers_review": False},
    "QR_MISSING":        {"severity": "WARN", "label_fr": "Jeton QR dynamique absent", "triggers_review": False},
    "QR_INVALID":        {"severity": "HIGH", "label_fr": "Signature QR invalide ou falsifiée", "triggers_review": True},
    "QR_EXPIRED":        {"severity": "WARN", "label_fr": "QR expiré (photo/capture dépassant la fenêtre 15s)", "triggers_review": True},
    "QR_SESSION_CLOSED": {"severity": "WARN", "label_fr": "Séance fermée ou inconnue", "triggers_review": False},
    "OUT_OF_ZONE":       {"severity": "HIGH", "label_fr": "Position GPS hors zone campus UPL", "triggers_review": True},
    "GPS_MISSING":       {"severity": "WARN", "label_fr": "Coordonnées GPS absentes", "triggers_review": False},
    "GPS_LOW_ACCURACY":  {"severity": "WARN", "label_fr": "Précision GPS insuffisante", "triggers_review": True},
    "STUDENT_UNKNOWN":   {"severity": "WARN", "label_fr": "Matricule introuvable", "triggers_review": False},
    "STUDENT_UNVERIFIED":{"severity": "WARN", "label_fr": "Compte étudiant non vérifié par OTP", "triggers_review": False},
    "DEVICE_UNBOUND":    {"severity": "WARN", "label_fr": "Aucun appareil lié (enrôlement requis)", "triggers_review": False},
    "DEVICE_MISMATCH":   {"severity": "HIGH", "label_fr": "Tentative depuis un second téléphone (prêt / partage)", "triggers_review": True},
    "DUPLICATE_ENTRY":   {"severity": "WARN", "label_fr": "Entrée déjà active pour ce matricule", "triggers_review": False},
    "NO_OPEN_ENTRY":     {"severity": "WARN", "label_fr": "Sortie sans entrée ouverte correspondante", "triggers_review": False},
    "DAILY_LIMIT":       {"severity": "WARN", "label_fr": "Limite quotidienne de pointages atteinte", "triggers_review": False},
    "PIN_REQUIRED":      {"severity": "WARN", "label_fr": "Contrôle ciblé (code séance / PIN) en attente", "triggers_review": True},
    "PIN_FAILED":        {"severity": "HIGH", "label_fr": "Échec du contrôle ciblé (code séance / PIN)", "triggers_review": True},
    "DEPARTED_EARLY":    {"severity": "HIGH", "label_fr": "Sortie de zone détectée pendant la séance (scan et départ)", "triggers_review": True},
    "RATE_LIMITED":      {"severity": "HIGH", "label_fr": "Trop de tentatives depuis cette IP / appareil", "triggers_review": True},
}


def now_lubumbashi() -> datetime:
    """Heure locale Lubumbashi (UTC+2) naïve pour cohérence avec app.py."""
    return datetime.now(timezone(timedelta(hours=2))).replace(tzinfo=None)


# --- LIMITATION DE DÉBIT (SLIDING WINDOW EN MÉMOIRE) ---
_rate_lock = threading.Lock()
_rate_buckets: dict[str, deque] = defaultdict(deque)


def is_rate_limited(key: str, limit: int = 15, window_seconds: int = 60) -> bool:
    now = time.time()
    cutoff = now - window_seconds
    with _rate_lock:
        dq = _rate_buckets[key]
        while dq and dq[0] < cutoff:
            dq.popleft()
        if len(dq) >= limit:
            return True
        dq.append(now)
        return False


# --- COOKIE APPAREIL PERSISTANT & SIGNÉ (1 MATRICULE = 1 TÉLÉPHONE) ---
def _sign_value(raw_token: str) -> str:
    sig = hmac.new(SECRET_KEY.encode("utf-8"), raw_token.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{raw_token}.{sig}"


def issue_device_token() -> Tuple[str, str, str]:
    """
    Génère un nouveau jeton d'appareil cryptographique.
    Retourne (signed_cookie_value, device_hash, hash_prefix).
    """
    raw = secrets.token_urlsafe(32)
    signed = _sign_value(raw)
    dev_hash = hash_device_token(raw)
    return signed, dev_hash, dev_hash[:12]


def verify_device_cookie(cookie_value: Optional[str]) -> Optional[str]:
    """Vérifie la signature HMAC du cookie upl_device et renvoie le raw token si valide."""
    if not cookie_value or "." not in cookie_value:
        return None
    raw, sig = cookie_value.rsplit(".", 1)
    expected = hmac.new(SECRET_KEY.encode("utf-8"), raw.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    return raw


def hash_device_token(raw_token: str) -> str:
    return hashlib.sha256(f"upl_dev:{raw_token}".encode("utf-8")).hexdigest()


def device_hash_prefix(dev_hash: Optional[str]) -> Optional[str]:
    return dev_hash[:12] if dev_hash else None


def get_device_hash_from_request(request_obj: Any) -> Optional[str]:
    cookie_val = request_obj.cookies.get(DEVICE_COOKIE_NAME)
    raw = verify_device_cookie(cookie_val)
    if not raw:
        return None
    return hash_device_token(raw)


def set_device_cookie(response: Any, signed_cookie_value: str, request_obj: Any) -> Any:
    is_https = bool(
        os.environ.get("RENDER")
        or request_obj.is_secure
        or request_obj.headers.get("X-Forwarded-Proto", "") == "https"
    )
    response.set_cookie(
        DEVICE_COOKIE_NAME,
        signed_cookie_value,
        max_age=DEVICE_COOKIE_MAX_AGE,
        httponly=True,
        secure=is_https,
        samesite="Lax",
        path="/",
    )
    return response


# --- QR DYNAMIQUE HMAC (ROTATION 15 SECONDES) ---
def create_qr_session_data(
    label: str = "Séance de cours",
    started_by: str = "admin",
    course_id: Optional[int] = None,
    duration_hours: int = 4,
) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    return {
        "session_uid": secrets.token_urlsafe(9).replace("-", "").replace("_", "")[:12],
        "course_id": course_id,
        "label": label,
        "hmac_secret": secrets.token_hex(32),
        "rotation_seconds": QR_ROTATION_SECONDS,
        "short_code": f"{secrets.randbelow(10000):04d}",
        "started_by": started_by,
        "status": "ACTIVE",
        "started_at": now.isoformat(),
        "expires_at": (now + timedelta(hours=duration_hours)).isoformat(),
    }


def current_qr_slot(rotation_seconds: int = QR_ROTATION_SECONDS, ts: Optional[float] = None) -> Tuple[int, int]:
    """Retourne (slot_index, expires_in_ms)."""
    now = ts if ts is not None else time.time()
    slot = int(now // rotation_seconds)
    remaining_s = rotation_seconds - (now % rotation_seconds)
    return slot, int(remaining_s * 1000)


def compute_qr_signature(hmac_secret: str, session_uid: str, slot: int) -> str:
    msg = f"{session_uid}:{slot}".encode("utf-8")
    return hmac.new(hmac_secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()[:24]


def verify_qr_token(
    hmac_secret: str,
    session_uid: str,
    slot_str: Optional[str],
    sig_str: Optional[str],
    rotation_seconds: int = QR_ROTATION_SECONDS,
    grace_slots: int = QR_GRACE_SLOTS,
) -> Tuple[bool, str, Optional[int]]:
    """
    Vérifie la signature HMAC et la fraîcheur du jeton QR dynamique.
    Retourne (is_valid, audit_code, parsed_slot).
    """
    if not slot_str or not sig_str:
        return False, "QR_MISSING", None
    try:
        slot = int(slot_str)
    except (ValueError, TypeError):
        return False, "QR_INVALID", None

    expected = compute_qr_signature(hmac_secret, session_uid, slot)
    if not hmac.compare_digest(sig_str.strip(), expected):
        return False, "QR_INVALID", slot

    cur_slot, _ = current_qr_slot(rotation_seconds)
    # Autorise slot courant + grâce courte (slot_now - grace_slots)
    if cur_slot - grace_slots <= slot <= cur_slot + 1:
        return True, "OK", slot
    return False, "QR_EXPIRED", slot


def generate_qr_data_url(target_url: str, fill_color: str = "#000080") -> str:
    qr = qrcode.QRCode(
        version=1,
        error_correction=qrcode.constants.ERROR_CORRECT_L,
        box_size=10,
        border=2,
    )
    qr.add_data(target_url)
    qr.make(fit=True)
    img = qr.make_image(fill_color=fill_color, back_color="white")
    buf = io.BytesIO()
    img.save(buf, "PNG")
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/png;base64,{b64}"


# --- OTP EMAIL (AUTO-ENREGISTREMENT & LIAISON APPAREIL) ---
def generate_otp_code() -> str:
    return f"{secrets.randbelow(10**6):06d}"


def hash_otp(matricule: str, code: str) -> str:
    msg = f"otp:{matricule.strip()}:{code.strip()}".encode("utf-8")
    return hmac.new(SECRET_KEY.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def verify_otp_hash(matricule: str, code: str, expected_hash: str) -> bool:
    return hmac.compare_digest(hash_otp(matricule, code), expected_hash or "")


def _otp_email_bodies(matricule: str, code: str) -> Tuple[str, str, str]:
    subject = "UPL Présence — Votre code de confirmation"
    text_body = (
        f"Bonjour,\n\n"
        f"Votre code de confirmation UPL Présence pour le matricule {matricule} est :\n\n"
        f"    {code}\n\n"
        f"Ce code expire dans 5 minutes.\n"
        f"Si vous n'êtes pas à l'origine de cette demande, ignorez ce message.\n\n"
        f"— Université Protestante de Lubumbashi (UPL)"
    )
    html_body = (
        f'<div style="font-family: Arial, sans-serif; max-width: 480px; margin: 0 auto; border: 1px solid #e2e8f0; border-radius: 12px; overflow: hidden;">'
        f'<div style="background: #000080; color: #ffffff; padding: 18px 24px;">'
        f'<h2 style="margin: 0; font-size: 18px;">UPL Présence — Code de confirmation</h2>'
        f'</div>'
        f'<div style="padding: 24px; color: #1e293b;">'
        f'<p>Bonjour,</p>'
        f'<p>Voici votre code de confirmation pour le matricule <strong>{matricule}</strong> :</p>'
        f'<div style="margin: 20px 0; text-align: center; background: #f1f5f9; padding: 16px; border-radius: 10px; letter-spacing: 8px; font-size: 28px; font-weight: 800; color: #000080;">'
        f'{code}'
        f'</div>'
        f'<p style="font-size: 13px; color: #475569;">Ce code expire dans <strong>5 minutes</strong>.</p>'
        f'<p style="font-size: 12px; color: #94a3b8; margin-top: 20px;">Si vous n\'êtes pas à l\'origine de cette demande, ignorez simplement ce message.</p>'
        f'</div>'
        f'</div>'
    )
    return subject, text_body, html_body


def _send_via_brevo(api_key: str, sender: str, to_email: str, subject: str, text_body: str, html_body: str) -> Tuple[bool, str]:
    payload = {
        "sender": {"name": "UPL Présence", "email": sender},
        "to": [{"email": to_email}],
        "subject": subject,
        "textContent": text_body,
        "htmlContent": html_body,
    }
    req = urllib.request.Request(
        "https://api.brevo.com/v3/smtp/email",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "api-key": api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            if 200 <= resp.status < 300:
                return True, "Email envoyé via Brevo"
            return False, f"Erreur Brevo HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="ignore")[:240]
        print(f"[OTP-BREVO-ERROR] HTTP {exc.code}: {body}")
        return False, f"Erreur Brevo HTTP {exc.code}"
    except Exception as exc:
        print(f"[OTP-BREVO-ERROR] {exc}")
        return False, f"Erreur Brevo: {exc}"


def _send_via_resend(api_key: str, sender: str, to_email: str, subject: str, text_body: str, html_body: str) -> Tuple[bool, str]:
    payload = {
        "from": sender,
        "to": [to_email],
        "subject": subject,
        "text": text_body,
        "html": html_body,
    }
    req = urllib.request.Request(
        "https://api.resend.com/emails",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            if 200 <= resp.status < 300:
                return True, "Email envoyé via Resend"
            return False, f"Erreur Resend HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="ignore")[:240]
        print(f"[OTP-RESEND-ERROR] HTTP {exc.code}: {body}")
        return False, f"Erreur Resend HTTP {exc.code}"
    except Exception as exc:
        print(f"[OTP-RESEND-ERROR] {exc}")
        return False, f"Erreur Resend: {exc}"


def send_otp_email(to_email: str, code: str, matricule: str) -> Tuple[bool, str]:
    """
    Envoie le code OTP à 6 chiffres par email.
    Priorité (compatible Render Free où les ports SMTP 25/465/587 sont bloqués) :
      1. API HTTPS Brevo  : BREVO_API_KEY (+ EMAIL_FROM ou SMTP_FROM)
      2. API HTTPS Resend : RESEND_API_KEY (+ EMAIL_FROM ou SMTP_FROM, défaut onboarding@resend.dev)
      3. SMTP classique   : SMTP_HOST, SMTP_PORT (587), SMTP_USER, SMTP_PASS, SMTP_FROM, SMTP_USE_SSL
    """
    subject, text_body, html_body = _otp_email_bodies(matricule, code)
    sender_env = (os.environ.get("EMAIL_FROM") or os.environ.get("SMTP_FROM") or "").strip()

    # 1. Brevo API HTTPS (port 443)
    brevo_key = os.environ.get("BREVO_API_KEY", "").strip()
    if brevo_key:
        if not sender_env:
            return False, "EMAIL_FROM manquant pour Brevo (adresse expéditeur vérifiée)."
        return _send_via_brevo(brevo_key, sender_env, to_email, subject, text_body, html_body)

    # 2. Resend API HTTPS (port 443)
    resend_key = os.environ.get("RESEND_API_KEY", "").strip()
    if resend_key:
        resend_sender = sender_env or "UPL Présence <onboarding@resend.dev>"
        return _send_via_resend(resend_key, resend_sender, to_email, subject, text_body, html_body)

    # 3. Fallback SMTP (local ou plan Render payant uniquement)
    host = os.environ.get("SMTP_HOST", "").strip()
    port = int(os.environ.get("SMTP_PORT", "587"))
    user = os.environ.get("SMTP_USER", "").strip()
    password = os.environ.get("SMTP_PASS", "").strip()
    sender = sender_env or user or "no-reply@upl-univ.local"
    use_ssl = os.environ.get("SMTP_USE_SSL", "false").strip().lower() in ("1", "true", "yes")

    if not host or not user or not password:
        print(f"[OTP-PILOT] Aucun service email configuré (BREVO_API_KEY / RESEND_API_KEY / SMTP). Code pour {matricule} -> {to_email} : {code}")
        return False, "Service email non configuré (ajoutez BREVO_API_KEY ou RESEND_API_KEY + EMAIL_FROM sur Render)."

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = to_email
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")

    try:
        if use_ssl or port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=12) as server:
                server.login(user, password)
                server.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=12) as server:
                server.starttls()
                server.login(user, password)
                server.send_message(msg)
        return True, "Email envoyé"
    except Exception as exc:
        print(f"[OTP-ERROR] Échec envoi SMTP vers {to_email}: {exc}")
        return False, f"Erreur SMTP: {exc}"


def parse_iso_utc(value: Any) -> Optional[datetime]:
    """Parse une date ISO-8601 en datetime UTC aware."""
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        s = str(value).strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None
