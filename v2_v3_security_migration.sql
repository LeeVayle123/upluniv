-- ============================================================================
-- UPL ATTENDANCE — MIGRATION SÉCURITÉ V2 / V3 (SUPABASE / POSTGRESQL)
-- Migration additive & idempotente : n'efface aucune donnée existante.
-- À exécuter dans Supabase -> SQL Editor avant d'activer le code V2/V3.
-- ============================================================================

-- 1. TABLE DE RÉFÉRENCE DES CODES D'AUDIT / REFUS
CREATE TABLE IF NOT EXISTS audit_refusal_codes (
    code TEXT PRIMARY KEY,
    severity TEXT NOT NULL CHECK (severity IN ('INFO', 'WARN', 'HIGH')),
    label_fr TEXT NOT NULL,
    triggers_review BOOLEAN NOT NULL DEFAULT FALSE
);

INSERT INTO audit_refusal_codes (code, severity, label_fr, triggers_review)
VALUES
    ('OK',                'INFO', 'Présence validée (QR + GPS + appareil)', FALSE),
    ('QR_MISSING',        'WARN', 'Jeton QR dynamique absent', FALSE),
    ('QR_INVALID',        'HIGH', 'Signature QR invalide ou falsifiée', TRUE),
    ('QR_EXPIRED',        'WARN', 'QR expiré (photo/capture dépassant la fenêtre 15s)', TRUE),
    ('QR_SESSION_CLOSED', 'WARN', 'Séance fermée ou inconnue', FALSE),
    ('OUT_OF_ZONE',       'HIGH', 'Position GPS hors zone campus UPL', TRUE),
    ('GPS_MISSING',       'WARN', 'Coordonnées GPS absentes', FALSE),
    ('GPS_LOW_ACCURACY',  'WARN', 'Précision GPS insuffisante', TRUE),
    ('STUDENT_UNKNOWN',   'WARN', 'Matricule introuvable', FALSE),
    ('STUDENT_UNVERIFIED','WARN', 'Compte étudiant non vérifié par OTP', FALSE),
    ('DEVICE_UNBOUND',    'WARN', 'Aucun appareil lié (enrôlement requis)', FALSE),
    ('DEVICE_MISMATCH',   'HIGH', 'Tentative depuis un second téléphone (prêt / partage)', TRUE),
    ('DUPLICATE_ENTRY',   'WARN', 'Entrée déjà active pour ce matricule', FALSE),
    ('NO_OPEN_ENTRY',     'WARN', 'Sortie sans entrée ouverte correspondante', FALSE),
    ('DAILY_LIMIT',       'WARN', 'Limite quotidienne de pointages atteinte', FALSE),
    ('PIN_REQUIRED',      'WARN', 'Contrôle ciblé (code séance / PIN) en attente', TRUE),
    ('PIN_FAILED',        'HIGH', 'Échec du contrôle ciblé (code séance / PIN)', TRUE),
    ('DEPARTED_EARLY',    'HIGH', 'Sortie de zone détectée pendant la séance (scan et départ)', TRUE),
    ('RATE_LIMITED',      'HIGH', 'Trop de tentatives depuis cette IP / appareil', TRUE)
ON CONFLICT (code) DO UPDATE SET
    severity = EXCLUDED.severity,
    label_fr = EXCLUDED.label_fr,
    triggers_review = EXCLUDED.triggers_review;

-- 2. EXTENSION DE LA TABLE students (OTP + LIAISON 1 MATRICULE = 1 APPAREIL)
ALTER TABLE students
    ADD COLUMN IF NOT EXISTS email TEXT,
    ADD COLUMN IF NOT EXISTS telephone TEXT,
    ADD COLUMN IF NOT EXISTS otp_verified BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS otp_verified_at TIMESTAMP WITH TIME ZONE,
    ADD COLUMN IF NOT EXISTS bound_device_hash TEXT,
    ADD COLUMN IF NOT EXISTS device_bound_at TIMESTAMP WITH TIME ZONE,
    ADD COLUMN IF NOT EXISTS device_label TEXT,
    ADD COLUMN IF NOT EXISTS device_locked BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS enrollment_status TEXT NOT NULL DEFAULT 'LEGACY'
        CHECK (enrollment_status IN ('LEGACY', 'PENDING_OTP', 'VERIFIED', 'SUSPENDED'));

-- Empêcher qu'un même téléphone soit lié simultanément à deux matricules actifs
CREATE UNIQUE INDEX IF NOT EXISTS idx_students_bound_device_hash_unique
    ON students (bound_device_hash)
    WHERE bound_device_hash IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS idx_students_email_unique
    ON students (LOWER(email))
    WHERE email IS NOT NULL AND email <> '';

-- 3. TABLE DES VÉRIFICATIONS OTP (AUTO-ENREGISTREMENT)
CREATE TABLE IF NOT EXISTS otp_verifications (
    id BIGINT PRIMARY KEY GENERATED ALWAYS AS IDENTITY,
    matricule TEXT NOT NULL REFERENCES students(matricule) ON DELETE CASCADE,
    channel TEXT NOT NULL CHECK (channel IN ('email', 'sms')),
    destination TEXT NOT NULL,
    code_hash TEXT NOT NULL,                  -- HMAC-SHA256 du code 6 chiffres (jamais en clair)
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 5,
    expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
    consumed_at TIMESTAMP WITH TIME ZONE,
    pending_device_hash TEXT,                 -- Appareil qui sera lié à la validation OTP
    request_ip TEXT,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_otp_matricule_active
    ON otp_verifications (matricule, expires_at DESC)
    WHERE consumed_at IS NULL;

-- 4. TABLE DES SÉANCES QR DYNAMIQUES (ROTATION 15 SECONDES)
CREATE TABLE IF NOT EXISTS qr_sessions (
    id BIGINT PRIMARY KEY GENERATED ALWAYS AS IDENTITY,
    session_uid TEXT UNIQUE NOT NULL,         -- Identifiant public court inclus dans le QR
    course_id BIGINT,                         -- Lien optionnel vers courses.id
    label TEXT,                               -- Ex: "Algorithmique - Bac1 IAGE"
    hmac_secret TEXT NOT NULL,                -- Secret serveur de la séance (rotation 15s)
    rotation_seconds INTEGER NOT NULL DEFAULT 15,
    short_code TEXT,                          -- Code court 4 chiffres optionnel (contrôle ciblé CP/prof)
    started_by TEXT,                          -- Identifiant CP / enseignant / admin
    status TEXT NOT NULL DEFAULT 'ACTIVE'
        CHECK (status IN ('ACTIVE', 'PAUSED', 'CLOSED')),
    started_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
    expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
    ended_at TIMESTAMP WITH TIME ZONE
);

CREATE INDEX IF NOT EXISTS idx_qr_sessions_active
    ON qr_sessions (status, expires_at DESC);

-- 5. JOURNAL IMMUABLE DE RÉINITIALISATION D'APPAREIL (DÉCANAT UNIQUEMENT)
CREATE TABLE IF NOT EXISTS device_reset_logs (
    id BIGINT PRIMARY KEY GENERATED ALWAYS AS IDENTITY,
    matricule TEXT NOT NULL,
    old_device_hash_prefix TEXT,              -- 12 premiers caractères du hash (traçabilité sans exposer)
    old_device_label TEXT,
    reason TEXT NOT NULL,                     -- Obligatoire : "Téléphone perdu", "Remplacement matériel", etc.
    reset_by TEXT NOT NULL,                   -- Compte décanat / admin ayant autorisé
    admin_ip TEXT,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_device_reset_logs_matricule
    ON device_reset_logs (matricule, created_at DESC);

-- 6. EXTENSION DE attendance_attempts (AUDIT DÉTAILLÉ + STATUT À VÉRIFIER)
ALTER TABLE attendance_attempts
    ADD COLUMN IF NOT EXISTS refusal_code TEXT REFERENCES audit_refusal_codes(code),
    ADD COLUMN IF NOT EXISTS review_status TEXT NOT NULL DEFAULT 'REJECTED'
        CHECK (review_status IN ('VALID', 'TO_VERIFY', 'REJECTED', 'CONFIRMED')),
    ADD COLUMN IF NOT EXISTS qr_session_id BIGINT REFERENCES qr_sessions(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS qr_slot BIGINT,
    ADD COLUMN IF NOT EXISTS device_hash_prefix TEXT,
    ADD COLUMN IF NOT EXISTS reviewed_by TEXT,
    ADD COLUMN IF NOT EXISTS reviewed_at TIMESTAMP WITH TIME ZONE,
    ADD COLUMN IF NOT EXISTS review_note TEXT;

CREATE INDEX IF NOT EXISTS idx_attempts_review_status
    ON attendance_attempts (review_status, timestamp DESC);

CREATE INDEX IF NOT EXISTS idx_attempts_refusal_code
    ON attendance_attempts (refusal_code, timestamp DESC);

-- 7. EXTENSION DE presences (TRAÇABILITÉ QR + STATUT CONTRÔLE)
ALTER TABLE presences
    ADD COLUMN IF NOT EXISTS qr_session_id BIGINT REFERENCES qr_sessions(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS device_verified BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS review_status TEXT NOT NULL DEFAULT 'VALID'
        CHECK (review_status IN ('VALID', 'TO_VERIFY', 'CONFIRMED', 'FRAUD'));

-- 8. CRÉATION / HARMONISATION DE attendance_checks & random_checks (si absentes)
CREATE TABLE IF NOT EXISTS attendance_checks (
    id BIGINT PRIMARY KEY GENERATED ALWAYS AS IDENTITY,
    attempt_id BIGINT,
    check_type TEXT NOT NULL DEFAULT 'PIN',
    pin TEXT,
    expected_value TEXT,
    received_value TEXT,
    status TEXT DEFAULT 'PENDING',
    sent_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
    responded_at TIMESTAMP WITH TIME ZONE,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
    expires_at TIMESTAMP WITH TIME ZONE
);

ALTER TABLE attendance_checks
    ADD COLUMN IF NOT EXISTS expected_value TEXT,
    ADD COLUMN IF NOT EXISTS received_value TEXT,
    ADD COLUMN IF NOT EXISTS created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
    ADD COLUMN IF NOT EXISTS expires_at TIMESTAMP WITH TIME ZONE;

CREATE TABLE IF NOT EXISTS random_checks (
    id BIGINT PRIMARY KEY GENERATED ALWAYS AS IDENTITY,
    matricule TEXT,
    auditorium_code TEXT,
    type TEXT,
    scheduled_time TEXT,
    status TEXT DEFAULT 'PENDING',
    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS random_check_responses (
    id BIGINT PRIMARY KEY GENERATED ALWAYS AS IDENTITY,
    check_id BIGINT,
    matricule TEXT,
    auditorium_code TEXT,
    auditorium_version_id INTEGER,
    latitude DOUBLE PRECISION,
    longitude DOUBLE PRECISION,
    accuracy_meters DOUBLE PRECISION,
    distance DOUBLE PRECISION,
    timestamp TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
    device_id TEXT,
    ip TEXT,
    device_info TEXT,
    result TEXT,
    reason TEXT
);

-- 9. SÉCURITÉ RLS (seul service_role backend accède aux tables sensibles)
ALTER TABLE audit_refusal_codes ENABLE ROW LEVEL SECURITY;
ALTER TABLE otp_verifications ENABLE ROW LEVEL SECURITY;
ALTER TABLE qr_sessions ENABLE ROW LEVEL SECURITY;
ALTER TABLE device_reset_logs ENABLE ROW LEVEL SECURITY;
ALTER TABLE attendance_checks ENABLE ROW LEVEL SECURITY;
ALTER TABLE random_checks ENABLE ROW LEVEL SECURITY;
ALTER TABLE random_check_responses ENABLE ROW LEVEL SECURITY;

-- Note : aucune policy anon/authenticated n'est ajoutée volontairement.
-- Le backend Flask utilisant service_role contourne RLS et contrôle les accès.
