import mysql.connector
import sqlite3
import qrcode
import io
import traceback
from flask import Flask, request, render_template, redirect, url_for, jsonify, send_file, session
from datetime import datetime, timedelta, timezone
try: 
    from db_config import host, user, password, database
except ImportError:
    # definition d'une paramettre par defaut, si db_confing est absent cas de render qui n'a pas une base de données 
    host = user = password = database = None

import os
import hmac
import math
import time
import secrets
from flask import make_response

# --- MODIFICATION SUPABASE : Importations nécessaires ---
from dotenv import load_dotenv
from supabase import create_client, Client
import security_v2 as sec

# Chargement des variables d'environnement depuis le fichier .env
load_dotenv()

SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY")

# Initialisation du client Supabase
# --- MODIFICATION SUPABASE : Création du client global ---
supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY) if SUPABASE_URL and SUPABASE_KEY else None

# Aide pour la compatibilité MySQL/SQLite
def execute_sql(cursor, query, params=None):
    # On remplace par ? si on détecte SQLite ou si on n'est pas sûr
    cursor_type = str(type(cursor)).lower()
    is_mysql = 'mysql' in cursor_type
    
    actual_query = query
    if not is_mysql:   
        actual_query = query.replace('%s', '?')
        
    if params is None:
        return cursor.execute(actual_query)
    return cursor.execute(actual_query, params)


def format_presence_datetime(value):
    """Formate une valeur de date/heure pour l'affichage en page de présences."""
    formatted_date = "N/A"
    formatted_time = "N/A"

    if not value:
        return {"formatted_date": formatted_date, "formatted_time": formatted_time}

    dt = None

    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        cleaned = value.split('.')[0] if '.' in value else value
        cleaned = cleaned.replace('Z', '+00:00') if cleaned.endswith('Z') else cleaned

        try:
            dt = datetime.fromisoformat(cleaned)
        except ValueError:
            for fmt in ['%Y-%m-%d %H:%M:%S', '%Y-%m-%dT%H:%M:%S']:
                try:
                    dt = datetime.strptime(cleaned, fmt)
                    break
                except ValueError:
                    continue

    if dt is not None:
        formatted_date = dt.strftime('%d/%m/%Y')
        formatted_time = dt.strftime('%H:%M:%S')

    return {"formatted_date": formatted_date, "formatted_time": formatted_time}


def safe_supabase_delete(table_name):
    """Supprime les lignes d'une table Supabase si elle existe."""
    try:
        supabase.table(table_name).delete().neq("id", 0).execute()
    except Exception as err:
        err_msg = str(err)
        if "Could not find the table" in err_msg or "PGRST205" in err_msg:
            return
        raise

def calculate_distance(lat1, lon1, lat2, lon2):
    """
    Calcule la distance en mètres entre deux points (Haversine formula).
    """
    if lat1 is None or lon1 is None or lat2 is None or lon2 is None:
        return float('inf')
        
    R = 6371000  # Rayon de la Terre en mètres
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lon2 - lon1)
    
    a = math.sin(delta_phi / 2)**2 + \
        math.cos(phi1) * math.cos(phi2) * \
        math.sin(delta_lambda / 2)**2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    
    return R * c

# Choix intelligent du dossier de ressources (Compatible PC local et Render)
basedir = os.path.abspath(os.path.dirname(__file__))
template_dir = os.path.join(basedir, 'templates')
static_dir = os.path.join(basedir, 'static')

# Si les dossiers n'existent pas (cas particulier de certains déploiements), on revient à la racine
if not os.path.isdir(template_dir):
    template_dir = basedir
if not os.path.isdir(static_dir):
    static_dir = basedir

app = Flask(__name__, template_folder=template_dir, static_folder=static_dir)
app.secret_key = sec.SECRET_KEY

# --- CONFIGURATION DU SYSTÈME DE VALIDATION ---
# valeurs peuvent être ajustées selon les besoins
ACCURACY_MAX = 150.0     # Précision GPS maximale acceptée (mètres)
TIME_MAX_SECONDS = 300   # Fenêtre de temps maximale (secondes pour que le formulaire puisse réouvrir à nouveau)
DEFAULT_TOLERANCE = 10.0 # Tolérance par défaut (mètres)
UNIV_CENTER_LAT = -11.652075
UNIV_CENTER_LON = 27.4862517
UNIV_MAX_RADIUS_M = 500.0

# --- CONFIGURATION DE L'URL PUBLIQUE (NGROK) ---
# j'utilise Ngrok, pour modifiez cette variable avec le  lien https://...
# Sinon, je laisse vide pour utiliser l'adresse locale.
PUBLIC_URL = os.environ.get('PUBLIC_URL', '') 
if PUBLIC_URL and not PUBLIC_URL.startswith(('http://', 'https://')):
    PUBLIC_URL = f"https://{PUBLIC_URL}"

# --- CONFIGURATION DES HORAIRES DE SUIVI (PRODUCTION) ---
# NOTE: Ces horaires sont utilisés pour le suivi standard.

# Heures de vérification pour la session du MATIN (Entrée possible dès 07:00)
MORNING_CHECK_TIMES = ["09:00", "10:00", "10:30", "10:40", "11:00", "11:30", "11:55"]

# Heures de vérification pour la session de l'APRÈS-MIDI (Entrée possible dès 12:36)
AFTERNOON_CHECK_TIMES = ["14:00", "14:55", "15:00", "15:45", "16:30", "16:50"]

# Heure d'ouverture globale du formulaire de sortie (le matin et l'après-midi)
MORNING_EXIT_OPEN_TIME = "11:50"
AFTERNOON_EXIT_OPEN_TIME = "16:50"

# Délai de désactivation temporaire du formulaire après une sortie (en secondes)
# Mis à 30 secondes de l'activaton du formulaire après l'inssertion
EXIT_COOLDOWN_SECONDS = 30 

# --- sécurité admin pour empecher à n'import qui d'accèder sur l'interface admin---
ADMIN_USERNAME = os.environ.get('ADMIN_USERNAME', 'Lee-vayle')
ADMIN_PASSWORD = os.environ.get('ADMIN_PASSWORD', 'Lee123#')

def login_required(f):
    def wrapper(*args, **kwargs):
        if 'admin_logged_in' not in session:
            # For API routes, return JSON error
            if request.path.startswith('/api/'):
                return jsonify({'error': 'Authentication required'}), 401
            # For web routes, redirect to login
            return redirect(url_for('admin_login'))
        return f(*args, **kwargs)
    wrapper.__name__ = f.__name__
    return wrapper

@app.route('/admin/login', methods=['GET', 'POST'])
def admin_login():
    if 'admin_logged_in' in session:
        return redirect(url_for('admin_general_dashboard'))
        
    if request.method == 'POST':
        username = request.form.get('username')
        password = request.form.get('password')
        
        if username == ADMIN_USERNAME and password == ADMIN_PASSWORD:
            session['admin_logged_in'] = True
            return redirect(url_for('admin_general_dashboard'))
        else:
            return render_template('admin_login.html', error='Identifiants incorrects')
    
    return render_template('admin_login.html')

@app.route('/admin/logout')
def admin_logout():
    session.pop('admin_logged_in', None)
    return redirect(url_for('admin_login'))

# --- CONFIGURATION DE LA CONNEXION À LA BASE DE DONNÉES ---
def get_db_connection():
    # --- MODIFICATION SUPABASE : donc, ici, La connexion passe désormais par le client Supabase ---
    # Cette fonction est conservée pour la compatibilité, mais nous privilégierons 
    # l'utilisation de l'objet 'supabase' directement pour les nouvelles opérations cloud.
    
    # Détection de l'environnement : Si on est sur Render, on utilise SQLite par défaut
    if os.environ.get('RENDER') or not host:
        print("BD: Utilisation de SQLite")
        conn = sqlite3.connect('database.db')
        conn.row_factory = sqlite3.Row
        return conn
    
    # Sinon on utilise MySQL
    print(f"BD: Connexion à MySQL ({host})")
    return mysql.connector.connect(
        host=host,
        user=user,
        password=password,
        database=database
    )

def init_sqlite_db():
    if os.environ.get('RENDER') or not host:
        conn = sqlite3.connect('database.db')
        cursor = conn.cursor()

        # Table centrale des étudiants (fallback local / Render sans Supabase)
        execute_sql(cursor, '''
            CREATE TABLE IF NOT EXISTS students (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                matricule TEXT UNIQUE,
                nom TEXT,
                postnom TEXT,
                prenom TEXT,
                sexe TEXT,
                parcours TEXT,
                promotion TEXT,
                filiere TEXT,
                faculte TEXT,
                date_inscription DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        ''')
  
        # Table centrale globale des présences
        execute_sql(cursor, '''
            CREATE TABLE IF NOT EXISTS presences (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                matricule TEXT,
                nom TEXT,
                postnom TEXT,
                prenom TEXT,
                sexe TEXT,
                parcours TEXT,
                promotion TEXT,
                filiere TEXT,
                faculte TEXT,
                type_presence TEXT,
                device_signature TEXT,
                latitude REAL,
                longitude REAL,
                status_geoloc TEXT DEFAULT 'Inconnu',
                date_inscription DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        ''')

        # Table des auditoriums
        execute_sql(cursor, '''
            CREATE TABLE IF NOT EXISTS auditoriums (
                code TEXT PRIMARY KEY,
                nom TEXT,
                latitude REAL,
                longitude REAL,
                radius_m REAL DEFAULT 30,
                floor INTEGER DEFAULT 0,
                tolerance_m REAL DEFAULT 10,
                version INTEGER DEFAULT 1
            )
        ''')

        # Table des tentatives de présence (Immuable)
        execute_sql(cursor, '''
            CREATE TABLE IF NOT EXISTS attendance_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_external_id TEXT,
                auditorium_code TEXT,
                latitude REAL,
                longitude REAL,
                accuracy_meters REAL,
                timestamp DATETIME,
                device_id TEXT,
                ip TEXT,
                device_info TEXT,
                distance REAL,
                result TEXT,
                reason TEXT,
                auditorium_version INTEGER
            )
        ''')

        # Table des contrôles aléatoires (PIN)
        execute_sql(cursor, '''
            CREATE TABLE IF NOT EXISTS attendance_checks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                attempt_id INTEGER,
                check_type TEXT DEFAULT 'PIN',
                pin TEXT,
                status TEXT DEFAULT 'PENDING',
                sent_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                responded_at DATETIME,
                FOREIGN KEY (attempt_id) REFERENCES attendance_attempts(id)
            )
        ''')

        # Table auditoriums_versions
        execute_sql(cursor, '''
            CREATE TABLE IF NOT EXISTS auditoriums_versions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                auditorium_code TEXT,
                latitude REAL,
                longitude REAL,
                radius_m REAL,
                tolerance_m REAL,
                version INTEGER,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        ''')

        # Table random_checks (Vérifications programmées)
        execute_sql(cursor, '''
            CREATE TABLE IF NOT EXISTS random_checks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                matricule TEXT,
                auditorium_code TEXT,
                type TEXT, -- 'SCHEDULED', 'PIN'
                scheduled_time TEXT, -- HH:MM
                status TEXT DEFAULT 'PENDING', -- 'PENDING', 'COMPLETED', 'MISSED'
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        ''')

        # Table random_check_responses (Rapports de suivi)
        execute_sql(cursor, '''
            CREATE TABLE IF NOT EXISTS random_check_responses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                check_id INTEGER,
                matricule TEXT,
                auditorium_code TEXT,
                auditorium_version_id INTEGER,
                latitude REAL,
                longitude REAL,
                accuracy_meters REAL,
                distance REAL,
                timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
                device_id TEXT,
                ip TEXT,
                device_info TEXT,
                result TEXT, -- 'confirmé', 'hors zone', 'breaktime', 'fraude', 'non vérifié'
                reason TEXT,
                FOREIGN KEY (check_id) REFERENCES random_checks(id)
            )
        ''')
        
        # Insertion des données de base pour les auditoires si vide
        execute_sql(cursor, "SELECT COUNT(*) FROM auditoriums")
        if cursor.fetchone()[0] == 0:
            auds = [
                ('EC-101', 'Eco-A', -11.667, 27.483, 30, 1, 10, 1),
                ('D-101', 'Droit-1', -11.668, 27.484, 25, 0, 10, 1),
                ('B-101', 'Biblio', -11.669, 27.485, 40, 0, 15, 1),
                ('IF-301', 'Info-301', -11.670, 27.486, 30, 3, 10, 1),
                ('IF-101', 'Info-101', -11.671, 27.487, 30, 1, 10, 1),
                ('IF-302', 'Info-302', -11.672, 27.488, 30, 3, 10, 1),
                ('IF-102', 'Info-102', -11.6529086, 27.48359, 15, 1, 10, 1),
                ('IF-304', 'Info-304', -11.674, 27.490, 30, 3, 10, 1),
                ('Labo-GL', 'Labo-GL', -11.675, 27.491, 30, 3, 10, 1),
                ('Labo-SI', 'Labo-SI', -11.676, 27.492, 30, 3, 10, 1),
                ('Labo-IOT', 'Labo-IOT', -11.677, 27.493, 30, 3, 10, 1),
                ('salle-machines', 'salle-machines', -11.6683023, 27.4833253, 30, 3, 10, 1)
            ]
            for aud in auds:
                execute_sql(cursor, "INSERT INTO auditoriums (code, nom, latitude, longitude, radius_m, floor, tolerance_m, version) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", aud)
        
        # Table courses
        execute_sql(cursor, '''
            CREATE TABLE IF NOT EXISTS courses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                teacher_username TEXT,
                teacher_name TEXT,
                course_name TEXT NOT NULL,
                total_sessions INTEGER DEFAULT 1,
                current_session INTEGER DEFAULT 0,
                faculte TEXT NOT NULL,
                parcours TEXT,
                filiere TEXT,
                promotion TEXT NOT NULL,
                auditorium_code TEXT,
                status TEXT DEFAULT 'ACTIVE',
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        ''')

        # Table course_sessions
        execute_sql(cursor, '''
            CREATE TABLE IF NOT EXISTS course_sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                course_id INTEGER,
                session_number INTEGER,
                status TEXT DEFAULT 'ACTIVE',
                started_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                ended_at DATETIME
            )
        ''')

        # --- TABLES SÉCURITÉ V2 / V3 (SQLite parity) ---
        execute_sql(cursor, '''
            CREATE TABLE IF NOT EXISTS audit_refusal_codes (
                code TEXT PRIMARY KEY,
                severity TEXT NOT NULL,
                label_fr TEXT NOT NULL,
                triggers_review INTEGER NOT NULL DEFAULT 0
            )
        ''')
        for _code, _meta in sec.AUDIT_CODES.items():
            execute_sql(
                cursor,
                "INSERT OR REPLACE INTO audit_refusal_codes (code, severity, label_fr, triggers_review) VALUES (?, ?, ?, ?)",
                (_code, _meta["severity"], _meta["label_fr"], 1 if _meta["triggers_review"] else 0),
            )

        execute_sql(cursor, '''
            CREATE TABLE IF NOT EXISTS otp_verifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                matricule TEXT NOT NULL,
                channel TEXT NOT NULL,
                destination TEXT NOT NULL,
                code_hash TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                max_attempts INTEGER NOT NULL DEFAULT 5,
                expires_at TEXT NOT NULL,
                consumed_at TEXT,
                pending_device_hash TEXT,
                request_ip TEXT,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        ''')

        execute_sql(cursor, '''
            CREATE TABLE IF NOT EXISTS qr_sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_uid TEXT UNIQUE NOT NULL,
                course_id INTEGER,
                label TEXT,
                hmac_secret TEXT NOT NULL,
                rotation_seconds INTEGER NOT NULL DEFAULT 15,
                short_code TEXT,
                started_by TEXT,
                status TEXT NOT NULL DEFAULT 'ACTIVE',
                started_at TEXT,
                expires_at TEXT,
                ended_at TEXT
            )
        ''')

        execute_sql(cursor, '''
            CREATE TABLE IF NOT EXISTS device_reset_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                matricule TEXT NOT NULL,
                old_device_hash_prefix TEXT,
                old_device_label TEXT,
                reason TEXT NOT NULL,
                reset_by TEXT NOT NULL,
                admin_ip TEXT,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        ''')

        conn.commit()
        conn.close()

# Initialisation de la BD SQLite
init_sqlite_db()

# Enregistrement du Blueprint Enseignant (teachers.py)
from teachers import teachers_bp
app.register_blueprint(teachers_bp)
            

# --------INITIALISATION MYSQL : Création automatique des tables et colonnes manquantes----------

def init_mysql_db():
    """
    Crée automatiquement toutes les tables MySQL nécessaires si elles n'existent pas.
    Ne bloque jamais : chaque table est créée dans un try/except indépendant.
    """
    if os.environ.get('RENDER') or not host:
        return  # SQLite géré par init_sqlite_db()

    try:
        conn = mysql.connector.connect(host=host, user=user, password=password, database=database)
        cursor = conn.cursor()
        print("MySQL: Vérification et création automatique des tables...")

        # --- 1. Table centrale des étudiants (Supabase fallback local) ---
        try:
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS students (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    matricule VARCHAR(50) UNIQUE,
                    nom VARCHAR(100),
                    postnom VARCHAR(100),
                    prenom VARCHAR(100),
                    sexe VARCHAR(10),
                    parcours VARCHAR(150),
                    promotion VARCHAR(100),
                    filiere VARCHAR(150),
                    faculte VARCHAR(200),
                    date_inscription TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                ) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci
            ''')
            conn.commit()
            print("MySQL: Table 'students' OK")
        except Exception as e:
            print(f"MySQL: students -> {e}")

        # --- 2. Table centrale des présences ---
        try:
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS presences (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    matricule VARCHAR(50),
                    nom VARCHAR(100),
                    postnom VARCHAR(100),
                    prenom VARCHAR(100),
                    sexe VARCHAR(10),
                    parcours VARCHAR(150),
                    promotion VARCHAR(100),
                    filiere VARCHAR(150),
                    faculte VARCHAR(200),
                    type_presence VARCHAR(20),
                    device_signature VARCHAR(100),
                    latitude DOUBLE,
                    longitude DOUBLE,
                    status_geoloc VARCHAR(150) DEFAULT 'Inconnu',
                    date_inscription TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                ) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci
            ''')
            conn.commit()
            print("MySQL: Table 'presences' OK")
        except Exception as e:
            print(f"MySQL: presences -> {e}")

        # --- 3. Table des auditoires ---
        try:
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS auditoriums (
                    code VARCHAR(50) PRIMARY KEY,
                    nom VARCHAR(100),
                    latitude DOUBLE,
                    longitude DOUBLE,
                    radius_m DOUBLE DEFAULT 30,
                    floor INT DEFAULT 0,
                    tolerance_m DOUBLE DEFAULT 10,
                    version INT DEFAULT 1
                ) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci
            ''')
            conn.commit()
            # Insertion des auditoires par défaut si vide
            cursor.execute("SELECT COUNT(*) FROM auditoriums")
            if cursor.fetchone()[0] == 0:
                auds = [
                    ('EC-101', 'Eco-A', -11.667, 27.483, 30, 1, 10, 1),
                    ('D-101', 'Droit-1', -11.668, 27.484, 25, 0, 10, 1),
                    ('B-101', 'Biblio', -11.669, 27.485, 40, 0, 15, 1),
                    ('IF-301', 'Info-301', -11.670, 27.486, 30, 3, 10, 1),
                    ('IF-101', 'Info-101', -11.671, 27.487, 30, 1, 10, 1),
                    ('IF-302', 'Info-302', -11.672, 27.488, 30, 3, 10, 1),
                    ('IF-102', 'Info-102', -11.6529086, 27.48359, 15, 1, 10, 1),
                    ('IF-304', 'Info-304', -11.674, 27.490, 30, 3, 10, 1)
                ]
                for aud in auds:
                    cursor.execute("INSERT IGNORE INTO auditoriums (code, nom, latitude, longitude, radius_m, floor, tolerance_m, version) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)", aud)
                conn.commit()
            print("MySQL: Table 'auditoriums' OK")
        except Exception as e:
            print(f"MySQL: auditoriums -> {e}")

        # --- 4. Table des tentatives de présence ---
        try:
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS attendance_attempts (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    student_external_id VARCHAR(50),
                    auditorium_code VARCHAR(50),
                    latitude DOUBLE,
                    longitude DOUBLE,
                    accuracy_meters DOUBLE,
                    timestamp DATETIME,
                    device_id VARCHAR(100),
                    ip VARCHAR(45),
                    device_info TEXT,
                    distance DOUBLE,
                    result VARCHAR(50),
                    reason TEXT,
                    auditorium_version INT
                ) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci
            ''')
            conn.commit()
            print("MySQL: Table 'attendance_attempts' OK")
        except Exception as e:
            print(f"MySQL: attendance_attempts -> {e}")

        # --- 5. Table des contrôles aléatoires (PIN) ---
        try:
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS attendance_checks (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    attempt_id INT,
                    check_type VARCHAR(20) DEFAULT 'PIN',
                    pin VARCHAR(10),
                    expected_value VARCHAR(50),
                    received_value VARCHAR(50),
                    status VARCHAR(20) DEFAULT 'PENDING',
                    sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    responded_at DATETIME
                ) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci
            ''')
            conn.commit()
            print("MySQL: Table 'attendance_checks' OK")
        except Exception as e:
            print(f"MySQL: attendance_checks -> {e}")

        # --- 6. Table des versions d'auditoires ---
        try:
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS auditoriums_versions (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    auditorium_code VARCHAR(50),
                    latitude DOUBLE,
                    longitude DOUBLE,
                    radius_m DOUBLE,
                    tolerance_m DOUBLE,
                    version INT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                ) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci
            ''')
            conn.commit()
            print("MySQL: Table 'auditoriums_versions' OK")
        except Exception as e:
            print(f"MySQL: auditoriums_versions -> {e}")

        # --- 7. Table des vérifications programmées ---
        try:
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS random_checks (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    matricule VARCHAR(50),
                    auditorium_code VARCHAR(50),
                    type VARCHAR(20),
                    scheduled_time VARCHAR(10),
                    status VARCHAR(20) DEFAULT 'PENDING',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                ) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci
            ''')
            conn.commit()
            print("MySQL: Table 'random_checks' OK")
        except Exception as e:
            print(f"MySQL: random_checks -> {e}")

        # --- 8. Table des rapports de suivi ---
        try:
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS random_check_responses (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    check_id INT,
                    matricule VARCHAR(50),
                    auditorium_code VARCHAR(50),
                    auditorium_version_id INT,
                    latitude DOUBLE,
                    longitude DOUBLE,
                    accuracy_meters DOUBLE,
                    distance DOUBLE,
                    timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
                    device_id VARCHAR(100),
                    ip VARCHAR(45),
                    device_info TEXT,
                    result VARCHAR(50),
                    reason TEXT
                ) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci
            ''')
            conn.commit()
            print("MySQL: Table 'random_check_responses' OK")
        except Exception as e:
            print(f"MySQL: random_check_responses -> {e}")

        # --- 9. Tables locales supprimées (on utilise la table globale students et presences) ---

        print("MySQL: Toutes les tables vérifiées.")
        cursor.close()
        conn.close()
    except Exception as e:
        print(f"MySQL init_mysql_db() erreur globale (non bloquant) : {e}")


def ensure_columns():
    """
    Vérifie et ajoute automatiquement les colonnes manquantes dans les tables existantes.
    Compatible MySQL et SQLite. Ne bloque jamais.
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        is_sqlite = isinstance(conn, sqlite3.Connection)

        # Dictionnaire : table -> liste de (colonne, type_sqlite, type_mysql)
        schema = {
            'presences': [
                ('device_signature', 'TEXT', 'VARCHAR(100)'),
                ('latitude',         'REAL', 'DOUBLE'),
                ('longitude',        'REAL', 'DOUBLE'),
                ('status_geoloc',    'TEXT', 'VARCHAR(150)'),
                ('faculte',          'TEXT', 'VARCHAR(200)'),
                ('parcours',         'TEXT', 'VARCHAR(150)'),
                ('filiere',          'TEXT', 'VARCHAR(150)'),
                ('qr_session_id',    'INTEGER', 'BIGINT'),
                ('device_verified',  'INTEGER DEFAULT 0', 'TINYINT(1) DEFAULT 0'),
                ('review_status',    "TEXT DEFAULT 'VALID'", "VARCHAR(20) DEFAULT 'VALID'"),
            ],
            'students': [
                ('faculte',           'TEXT', 'VARCHAR(200)'),
                ('parcours',          'TEXT', 'VARCHAR(150)'),
                ('filiere',           'TEXT', 'VARCHAR(150)'),
                ('email',             'TEXT', 'VARCHAR(200)'),
                ('telephone',         'TEXT', 'VARCHAR(50)'),
                ('otp_verified',      'INTEGER DEFAULT 0', 'TINYINT(1) DEFAULT 0'),
                ('otp_verified_at',   'TEXT', 'DATETIME'),
                ('bound_device_hash', 'TEXT', 'VARCHAR(128)'),
                ('device_bound_at',   'TEXT', 'DATETIME'),
                ('device_label',      'TEXT', 'VARCHAR(200)'),
                ('device_locked',     'INTEGER DEFAULT 0', 'TINYINT(1) DEFAULT 0'),
                ('enrollment_status', "TEXT DEFAULT 'LEGACY'", "VARCHAR(30) DEFAULT 'LEGACY'"),
            ],
            'attendance_attempts': [
                ('refusal_code',       'TEXT', 'VARCHAR(40)'),
                ('review_status',      "TEXT DEFAULT 'REJECTED'", "VARCHAR(20) DEFAULT 'REJECTED'"),
                ('qr_session_id',      'INTEGER', 'BIGINT'),
                ('qr_slot',            'INTEGER', 'BIGINT'),
                ('device_hash_prefix', 'TEXT', 'VARCHAR(20)'),
                ('reviewed_by',        'TEXT', 'VARCHAR(100)'),
                ('reviewed_at',        'TEXT', 'DATETIME'),
                ('review_note',        'TEXT', 'TEXT'),
            ],
            'attendance_checks': [
                ('expected_value', 'TEXT', 'VARCHAR(50)'),
                ('received_value', 'TEXT', 'VARCHAR(50)'),
                ('created_at',     'TEXT', 'DATETIME'),
                ('expires_at',     'TEXT', 'DATETIME'),
            ],
        }

        for table, columns in schema.items():
            for col_name, sqlite_type, mysql_type in columns:
                try:
                    if is_sqlite:
                        cursor.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {sqlite_type}")
                        conn.commit()
                    else:
                        # MySQL : vérifie d'abord si la colonne existe
                        cursor.execute(
                            "SELECT COUNT(*) FROM information_schema.COLUMNS "
                            "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s AND COLUMN_NAME = %s",
                            (database, table, col_name)
                        )
                        if cursor.fetchone()[0] == 0:
                            cursor.execute(f"ALTER TABLE `{table}` ADD COLUMN `{col_name}` {mysql_type}")
                            conn.commit()
                            print(f"MySQL: Colonne '{col_name}' ajoutée à '{table}'")
                except Exception:
                    pass  # Colonne déjà existante ou table absente -> ignoré silencieusement

        cursor.close()
        conn.close()
    except Exception as e:
        print(f"ensure_columns() erreur (non bloquant) : {e}")


# Initialisation automatique au démarrage
init_sqlite_db()
init_mysql_db()
ensure_columns()

# --- ROUTES DE NAVIGATION ---

# Route d'accueil : Affiche le formulaire d'inscription par défaut
@app.route('/register_student')
def index():
    return render_template('register.html')

# Route pour la page de présence
@app.route('/attendance')
def attendance():
    return render_template(
        'attendance.html',
        require_dynamic_qr=sec.REQUIRE_DYNAMIC_QR,
        qr_sid=request.args.get('sid', ''),
        qr_sl=request.args.get('sl', ''),
        qr_sg=request.args.get('sg', ''),
    )

# Route pour l'auto-enregistrement / pré-enrôlement vérifié (OTP + liaison téléphone)
@app.route('/enroll')
def enroll_page():
    return render_template(
        'enroll.html',
        matricule=request.args.get('matricule', '').strip(),
        qr_sid=request.args.get('sid', ''),
        qr_sl=request.args.get('sl', ''),
        qr_sg=request.args.get('sg', ''),
    )

# --- HELPERS BDD V2/V3 (Supabase + fallback SQLite/MySQL) ---
def _v2_get_student(matricule):
    if supabase:
        try:
            res = supabase.table("students").select("*").eq("matricule", matricule).limit(1).execute()
            if res.data:
                return dict(res.data[0]), "supabase"
        except Exception as e:
            print(f"V2 Supabase get_student error: {e}")
    conn = get_db_connection()
    cursor = conn.cursor() if isinstance(conn, sqlite3.Connection) else conn.cursor(dictionary=True)
    execute_sql(cursor, "SELECT * FROM students WHERE matricule = %s", (matricule,))
    row = cursor.fetchone()
    cursor.close()
    conn.close()
    return (dict(row) if row else None), "local"


def _v2_device_used_by_other(device_hash, matricule):
    if not device_hash:
        return False
    if supabase:
        try:
            res = supabase.table("students").select("matricule").eq("bound_device_hash", device_hash).neq("matricule", matricule).limit(1).execute()
            if res.data:
                return True
        except Exception:
            pass
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        execute_sql(cursor, "SELECT matricule FROM students WHERE bound_device_hash = %s AND matricule != %s", (device_hash, matricule))
        hit = cursor.fetchone() is not None
        cursor.close()
        conn.close()
        return hit
    except Exception:
        return False


def _v2_get_qr_session(session_uid):
    if not session_uid:
        return None, None
    if supabase:
        try:
            res = supabase.table("qr_sessions").select("*").eq("session_uid", session_uid).limit(1).execute()
            if res.data:
                return dict(res.data[0]), "supabase"
        except Exception as e:
            print(f"V2 Supabase get_qr_session error: {e}")
    try:
        conn = get_db_connection()
        cursor = conn.cursor() if isinstance(conn, sqlite3.Connection) else conn.cursor(dictionary=True)
        execute_sql(cursor, "SELECT * FROM qr_sessions WHERE session_uid = %s", (session_uid,))
        row = cursor.fetchone()
        cursor.close()
        conn.close()
        return (dict(row) if row else None), "local"
    except Exception:
        return None, None


def _v2_get_active_qr_short_code():
    now_iso = datetime.now(timezone.utc).isoformat()
    if supabase:
        try:
            res = supabase.table("qr_sessions").select("id, short_code, expires_at").eq("status", "ACTIVE").order("started_at", desc=True).limit(1).execute()
            if res.data:
                s = res.data[0]
                exp = sec.parse_iso_utc(s.get("expires_at"))
                if not exp or exp > datetime.now(timezone.utc):
                    return s.get("short_code")
        except Exception:
            pass
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        execute_sql(cursor, "SELECT short_code, expires_at FROM qr_sessions WHERE status = 'ACTIVE' ORDER BY id DESC LIMIT 1")
        row = cursor.fetchone()
        cursor.close()
        conn.close()
        if row:
            code, exp_val = row[0], row[1]
            exp = sec.parse_iso_utc(exp_val)
            if not exp or exp > datetime.now(timezone.utc):
                return code
    except Exception:
        pass
    return None


def _v2_record_attempt(attempt_data):
    """Enregistre une tentative d'audit avec refusal_code et review_status (sans casser si colonnes manquantes)."""
    if supabase:
        try:
            supabase.table("attendance_attempts").insert(attempt_data).execute()
            return
        except Exception as e:
            # Fallback si la migration SQL n'a pas encore été exécutée sur Supabase
            minimal = {k: v for k, v in attempt_data.items() if k in {
                "student_external_id", "auditorium_code", "latitude", "longitude",
                "accuracy_meters", "device_id", "ip", "device_info", "distance",
                "result", "reason", "auditorium_version", "timestamp",
            }}
            try:
                supabase.table("attendance_attempts").insert(minimal).execute()
                return
            except Exception as e2:
                print(f"V2 Supabase record_attempt error: {e} / {e2}")
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        execute_sql(
            cursor,
            """
            INSERT INTO attendance_attempts
            (student_external_id, auditorium_code, latitude, longitude, accuracy_meters, timestamp,
             device_id, ip, device_info, distance, result, reason, auditorium_version,
             refusal_code, review_status, qr_session_id, qr_slot, device_hash_prefix)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                attempt_data.get("student_external_id"),
                None,
                attempt_data.get("latitude"),
                attempt_data.get("longitude"),
                attempt_data.get("accuracy_meters"),
                attempt_data.get("timestamp"),
                attempt_data.get("device_id"),
                attempt_data.get("ip"),
                attempt_data.get("device_info"),
                attempt_data.get("distance"),
                attempt_data.get("result"),
                attempt_data.get("reason"),
                None,
                attempt_data.get("refusal_code"),
                attempt_data.get("review_status"),
                attempt_data.get("qr_session_id"),
                attempt_data.get("qr_slot"),
                attempt_data.get("device_hash_prefix"),
            ),
        )
        conn.commit()
        cursor.close()
        conn.close()
    except Exception as e:
        print(f"V2 local record_attempt error: {e}")

# Route de redirection courte pour "masquer" le lien du code QR
@app.route('/s')
def short_presence_redirect():
    return redirect(url_for('attendance'))

# --- LOGIQUE DE RÉCUPÉRATION ET TRAITEMENT DES DONNÉES ---
@app.route('/check_attendance', methods=['POST'])
def check_attendance():
    """
    SYSTÈME DE VALIDATION DE PRÉSENCE V2/V3.
    Vérification croisée : QR dynamique 15s + cookie appareil lié (1 matricule = 1 téléphone)
    + compte OTP vérifié + GPS campus UPL + séquence/doublon.
    Retour étudiant STRICTEMENT neutre (anti-indice) :
      - Succès : "Présence signée"
      - Refus  : "Échec de validation"
    Motif exact et horodatage conservés dans attendance_attempts (audit décanat/prof).
    """
    matricule = request.form.get('matricule', '').strip()
    type_presence = request.form.get('type_presence', 'Entrée')
    if type_presence not in ('Entrée', 'Sortie'):
        type_presence = 'Entrée'

    qr_sid = (request.form.get('qr_sid') or '').strip()
    qr_sl = (request.form.get('qr_sl') or '').strip()
    qr_sg = (request.form.get('qr_sg') or '').strip()

    try:
        lat = float(request.form.get('latitude')) if request.form.get('latitude') else None
        lon = float(request.form.get('longitude')) if request.form.get('longitude') else None
        accuracy = float(request.form.get('accuracy_meters', 0))
    except (ValueError, TypeError):
        lat, lon, accuracy = None, None, 0

    user_ip = request.headers.get('X-Forwarded-For', request.remote_addr or '').split(',')[0].strip()
    device_info = request.headers.get('User-Agent', '')
    device_hash = sec.get_device_hash_from_request(request)
    dev_prefix = sec.device_hash_prefix(device_hash)
    now_lub = sec.now_lubumbashi()
    today_date = now_lub.strftime('%Y-%m-%d')

    distance = calculate_distance(lat, lon, UNIV_CENTER_LAT, UNIV_CENTER_LON)
    refusal_code = "OK"
    internal_reason = ""
    result = "Accepté"
    review_status = "VALID"
    qr_session_id = None
    qr_slot = None
    student_data_dict = None

    def _reject(code, detail, force_review=None):
        meta = sec.AUDIT_CODES.get(code, {"triggers_review": False, "label_fr": code})
        rev = "TO_VERIFY" if (force_review if force_review is not None else meta["triggers_review"]) else "REJECTED"
        _v2_record_attempt({
            "student_external_id": matricule or None,
            "auditorium_code": None,
            "latitude": lat,
            "longitude": lon,
            "accuracy_meters": accuracy,
            "device_id": dev_prefix or "NO_COOKIE",
            "ip": user_ip,
            "device_info": device_info,
            "distance": distance if distance != float('inf') else None,
            "result": "Rejeté",
            "reason": f"[{code}] {detail}",
            "auditorium_version": None,
            "timestamp": now_lub.isoformat(),
            "refusal_code": code,
            "review_status": rev,
            "qr_session_id": qr_session_id,
            "qr_slot": qr_slot,
            "device_hash_prefix": dev_prefix,
        })
        return jsonify({"status": "error", "message": sec.STUDENT_FAILURE_MSG}), 403

    try:
        # 0. Limitation de débit (anti force brute)
        if sec.is_rate_limited(f"att:{user_ip}:{matricule}", limit=12, window_seconds=60):
            return _reject("RATE_LIMITED", "Trop de tentatives de pointage en moins d'une minute")

        # 1. Format matricule
        if len(matricule) != 10:
            return _reject("STUDENT_UNKNOWN", f"Format de matricule invalide ({len(matricule)} caractères)")

        # 2. Validation QR dynamique (obligatoire si REQUIRE_DYNAMIC_QR=true, sinon validé dès qu'il est présent)
        has_qr_params = bool(qr_sid or qr_sl or qr_sg)
        if sec.REQUIRE_DYNAMIC_QR or has_qr_params:
            if not qr_sid or not qr_sl or not qr_sg:
                return _reject("QR_MISSING", "Paramètres QR dynamiques absents (REQUIRE_DYNAMIC_QR actif)")
            qr_sess, _ = _v2_get_qr_session(qr_sid)
            if not qr_sess:
                return _reject("QR_SESSION_CLOSED", f"Séance QR inconnue : {qr_sid}")
            qr_session_id = qr_sess.get("id")
            if qr_sess.get("status") != "ACTIVE":
                return _reject("QR_SESSION_CLOSED", f"Séance QR non active ({qr_sess.get('status')})")
            exp = sec.parse_iso_utc(qr_sess.get("expires_at"))
            if exp and exp < datetime.now(timezone.utc):
                return _reject("QR_SESSION_CLOSED", f"Séance QR expirée ({qr_sid})")
            ok_qr, qr_code, qr_slot = sec.verify_qr_token(
                qr_sess.get("hmac_secret", ""),
                qr_sid,
                qr_sl,
                qr_sg,
                int(qr_sess.get("rotation_seconds") or sec.QR_ROTATION_SECONDS),
                sec.QR_GRACE_SLOTS,
            )
            if not ok_qr:
                return _reject(qr_code, f"Jeton QR refusé (sid={qr_sid}, slot={qr_sl})")

        # 3. Validation GPS
        if lat is None or lon is None:
            return _reject("GPS_MISSING", "Coordonnées GPS absentes")
        if accuracy > ACCURACY_MAX:
            return _reject("GPS_LOW_ACCURACY", f"Précision GPS insuffisante ({int(accuracy)}m > {int(ACCURACY_MAX)}m)")
        if distance > UNIV_MAX_RADIUS_M:
            return _reject("OUT_OF_ZONE", f"Position hors périmètre campus UPL ({int(distance)}m > {int(UNIV_MAX_RADIUS_M)}m)")

        # 4. Vérification étudiant + statut OTP obligatoire (y compris LEGACY — aucune liaison auto)
        student_data_dict, _ = _v2_get_student(matricule)
        if not student_data_dict:
            return _reject("STUDENT_UNKNOWN", f"Matricule introuvable : {matricule}")

        otp_ok = bool(student_data_dict.get("otp_verified"))
        bound_hash = student_data_dict.get("bound_device_hash") or ""
        if not otp_ok or student_data_dict.get("enrollment_status") not in ("VERIFIED",):
            return _reject("STUDENT_UNVERIFIED", "Compte non vérifié par OTP (pré-enrôlement requis)")

        # 5. Verrouillage strict 1 matricule = 1 téléphone
        if not bound_hash:
            return _reject("DEVICE_UNBOUND", "Aucun téléphone lié (enrôlement OTP requis)")
        if not device_hash:
            return _reject("DEVICE_MISMATCH", "Cookie d'appareil absent ou falsifié sur un compte verrouillé")
        if not hmac.compare_digest(device_hash, bound_hash):
            return _reject("DEVICE_MISMATCH", f"Second téléphone détecté (reçu={dev_prefix}, attendu={bound_hash[:12]})")
        if _v2_device_used_by_other(device_hash, matricule):
            return _reject("DEVICE_MISMATCH", "Appareil partagé entre plusieurs matricules")

        # 6. Limite quotidienne et séquence Entrée -> Sortie
        today_types = []
        if supabase:
            try:
                res_seq = supabase.table("presences").select("type_presence").eq("matricule", matricule).gte("date_inscription", today_date).order("date_inscription", desc=True).execute()
                today_types = [r['type_presence'] for r in (res_seq.data or [])]
            except Exception:
                today_types = []
        else:
            conn = get_db_connection()
            cursor = conn.cursor()
            execute_sql(cursor, "SELECT type_presence FROM presences WHERE matricule = %s AND date(date_inscription) = %s ORDER BY date_inscription DESC", (matricule, today_date))
            rows = cursor.fetchall()
            today_types = [r[0] for r in rows]
            cursor.close()
            conn.close()

        if len(today_types) >= 4:
            return _reject("DAILY_LIMIT", f"Limite quotidienne atteinte ({len(today_types)}/4)")

        last_type = today_types[0] if today_types else None
        if type_presence == 'Entrée' and last_type == 'Entrée':
            return _reject("DUPLICATE_ENTRY", "Entrée déjà active sans sortie")
        if type_presence == 'Sortie' and last_type != 'Entrée':
            return _reject("NO_OPEN_ENTRY", "Sortie sans entrée correspondante")

        # 7. Enregistrement d'audit OK + présence
        _v2_record_attempt({
            "student_external_id": matricule,
            "auditorium_code": None,
            "latitude": lat,
            "longitude": lon,
            "accuracy_meters": accuracy,
            "device_id": dev_prefix,
            "ip": user_ip,
            "device_info": device_info,
            "distance": distance,
            "result": "Accepté",
            "reason": "[OK] Présence validée (QR + GPS + appareil)",
            "auditorium_version": None,
            "timestamp": now_lub.isoformat(),
            "refusal_code": "OK",
            "review_status": "VALID",
            "qr_session_id": qr_session_id,
            "qr_slot": qr_slot,
            "device_hash_prefix": dev_prefix,
        })

        status_geoloc = "Validé"
        presence_data = {
            "matricule": matricule,
            "nom": student_data_dict.get('nom'),
            "postnom": student_data_dict.get('postnom'),
            "prenom": student_data_dict.get('prenom'),
            "sexe": student_data_dict.get('sexe'),
            "parcours": student_data_dict.get('parcours'),
            "promotion": student_data_dict.get('promotion'),
            "filiere": student_data_dict.get('filiere'),
            "faculte": student_data_dict.get('faculte'),
            "type_presence": type_presence,
            "device_signature": dev_prefix,
            "latitude": lat,
            "longitude": lon,
            "status_geoloc": status_geoloc,
            "date_inscription": now_lub.isoformat(),
            "qr_session_id": qr_session_id,
            "device_verified": True,
            "review_status": "VALID",
        }

        if supabase:
            try:
                supabase.table("presences").insert(presence_data).execute()
            except Exception:
                minimal_pres = {k: v for k, v in presence_data.items() if k not in ("qr_session_id", "device_verified", "review_status")}
                supabase.table("presences").insert(minimal_pres).execute()
        else:
            conn = get_db_connection()
            cursor = conn.cursor()
            execute_sql(
                cursor,
                """
                INSERT INTO presences
                (matricule, nom, postnom, prenom, sexe, parcours, promotion, filiere, faculte,
                 type_presence, device_signature, latitude, longitude, status_geoloc, date_inscription,
                 qr_session_id, device_verified, review_status)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    matricule, presence_data['nom'], presence_data['postnom'], presence_data['prenom'],
                    presence_data['sexe'], presence_data['parcours'], presence_data['promotion'],
                    presence_data['filiere'], presence_data['faculte'], type_presence, dev_prefix,
                    lat, lon, status_geoloc, now_lub.isoformat(), qr_session_id, 1, "VALID",
                ),
            )
            conn.commit()
            cursor.close()
            conn.close()

        # Retour STRICTEMENT neutre côté étudiant (anti-indice)
        return jsonify({"status": "success", "message": sec.STUDENT_SUCCESS_MSG})

    except Exception as e:
        traceback.print_exc()
        return _reject("QR_INVALID", f"Erreur interne: {e}")


@app.route('/api/tracking/config')
def get_tracking_config():
    """
    Renvoie les horaires et paramètres de suivi pour le client.
    """
    return jsonify({
        "morning_checks": MORNING_CHECK_TIMES,
        "afternoon_checks": AFTERNOON_CHECK_TIMES,
        "exit_cooldown": EXIT_COOLDOWN_SECONDS,
        "morning_exit_open": MORNING_EXIT_OPEN_TIME,
        "afternoon_exit_open": AFTERNOON_EXIT_OPEN_TIME
    })

@app.route('/attendance/check/report', methods=['POST'])
def check_report():
    """
    Point de terminaison pour recevoir les rapports de position programmés.
    """
    data = request.json
    matricule = data.get('matricule')
    lat = data.get('latitude')
    lon = data.get('longitude')
    accuracy = data.get('accuracy_meters', 0)
    scheduled_time = data.get('scheduled_time')
    device_signature = data.get('device_signature')
    
    user_ip = request.remote_addr
    device_info = request.headers.get('User-Agent', '')
    now_lub = datetime.now(timezone(timedelta(hours=2))).replace(tzinfo=None)
    
    # Log pour débogage (essai)
    print(f"DEBUG: Rapport reçu pour {matricule} ({scheduled_time}) à {now_lub}")

    if not all([matricule, lat, lon]):
        return jsonify({"status": "error", "message": "Données incomplètes"}), 400

    try:
        # --- MODIFICATION SUPABASE : Validation et Persistance Cloud ---
        if supabase:
            # 1. Calcul distance par rapport au campus UPL
            distance = calculate_distance(lat, lon, UNIV_CENTER_LAT, UNIV_CENTER_LON)
            max_allowed = UNIV_MAX_RADIUS_M
            
            # 2. Logique de statut
            result = "confirmé"
            reason = ""
            
            if distance > max_allowed:
                if scheduled_time == "15S_CHECK" or (scheduled_time and scheduled_time.startswith("TEST_SUIVI")):
                    result = "fraude"
                    reason = f"[DEPARTED_EARLY] Signal fraude : le matricule {matricule} est toujours hors zone"
                elif scheduled_time == "10:30":
                    result = "breaktime"
                    reason = "Hors zone pendant le break"
                elif scheduled_time == "10:40":
                    result = "fraude"
                    reason = "[DEPARTED_EARLY] Signal fraude : toujours hors zone après le break"
                elif scheduled_time == "15:00":
                    result = "pause"
                    reason = "Signal hors zone pendant la pause"
                else:
                    result = "à vérifier"
                    reason = f"[DEPARTED_EARLY] Sortie de zone détectée ({int(distance)}m)"

                # Trace audit DEPARTED_EARLY -> file À vérifier côté CP/prof
                _v2_record_attempt({
                    "student_external_id": matricule,
                    "auditorium_code": None,
                    "latitude": lat,
                    "longitude": lon,
                    "accuracy_meters": accuracy,
                    "device_id": sec.device_hash_prefix(sec.get_device_hash_from_request(request)) or device_signature,
                    "ip": user_ip,
                    "device_info": device_info,
                    "distance": distance,
                    "result": "Alerte",
                    "reason": reason,
                    "auditorium_version": None,
                    "timestamp": now_lub.isoformat(),
                    "refusal_code": "DEPARTED_EARLY",
                    "review_status": "TO_VERIFY",
                    "qr_session_id": None,
                    "qr_slot": None,
                    "device_hash_prefix": sec.device_hash_prefix(sec.get_device_hash_from_request(request)),
                })
            elif accuracy > ACCURACY_MAX:
                 result = "non vérifié"
                 reason = f"Précision GPS insuffisante ({int(accuracy)}m)"

            # 3. Enregistrement de la vérification
            check_data = {
                "matricule": matricule,
                "auditorium_code": None,
                "type": 'SCHEDULED',
                "scheduled_time": scheduled_time,
                "status": 'COMPLETED'
            }
            res_check = supabase.table("random_checks").insert(check_data).execute()
            check_id = res_check.data[0]['id']
            
            # 4. Enregistrement du rapport détaillé
            resp_data = {
                "check_id": check_id,
                "matricule": matricule,
                "auditorium_code": None,
                "auditorium_version_id": None,
                "latitude": lat,
                "longitude": lon,
                "accuracy_meters": accuracy,
                "distance": distance,
                "timestamp": now_lub.isoformat(),
                "device_id": device_signature,
                "ip": user_ip,
                "device_info": device_info,
                "result": result,
                "reason": reason
            }
            supabase.table("random_check_responses").insert(resp_data).execute()
            
            return jsonify({"status": "success", "result": result, "reason": reason})
        else:
            return jsonify({"status": "error", "message": "Supabase non configuré"}), 500

    except Exception as e:
        traceback.print_exc()
        return jsonify({"error": str(e)}), 500

@app.route('/api/student/<path:matricule>')
def get_student_info(matricule):
    """
    Contrôle anti-énumération V2/V3 :
    Ne retourne les informations nominatives de l'étudiant QUE si le cookie signé
    upl_device correspond au téléphone verrouillé pour ce matricule.
    Sinon, renvoie un statut neutre invitant à l'enrôlement / vérification OTP.
    """
    matricule = matricule.strip()
    if len(matricule) != 10:
        return jsonify({"status": "error", "message": sec.STUDENT_FAILURE_MSG}), 400
    try:
        device_hash = sec.get_device_hash_from_request(request)
        student, source = _v2_get_student(matricule)

        if not student:
            return jsonify({"bound": False, "needs_enrollment": True, "message": "Enregistrement requis"}), 200

        otp_ok = bool(student.get("otp_verified"))
        bound_hash = student.get("bound_device_hash") or ""
        is_verified_device = (
            otp_ok
            and student.get("enrollment_status") == "VERIFIED"
            and bool(bound_hash)
            and bool(device_hash)
            and hmac.compare_digest(device_hash, bound_hash)
        )

        if not is_verified_device:
            # Ne jamais exposer nom / prénom / promotion sans preuve d'appareil lié
            return jsonify({"bound": False, "needs_enrollment": True, "message": "Enregistrement / vérification OTP requis"}), 200

        now_lub = sec.now_lubumbashi()
        today = now_lub.strftime('%Y-%m-%d')
        types = []
        pending_check = None

        if source == "supabase" and supabase:
            pres_res = supabase.table("presences").select("type_presence").eq("matricule", matricule).gte("date_inscription", today).order("date_inscription", desc=True).execute()
            types = [p['type_presence'] for p in (pres_res.data or [])]
            try:
                check_res = supabase.table("random_checks").select("id, type").eq("matricule", matricule).eq("status", "PENDING").order("created_at", desc=True).limit(1).execute()
                if check_res.data:
                    pending_check = check_res.data[0]
            except Exception:
                pending_check = None
        else:
            conn = get_db_connection()
            cursor = conn.cursor()
            if isinstance(conn, sqlite3.Connection):
                execute_sql(cursor, "SELECT type_presence FROM presences WHERE matricule = %s AND date(date_inscription) = %s ORDER BY date_inscription DESC", (matricule, today))
            else:
                execute_sql(cursor, "SELECT type_presence FROM presences WHERE matricule = %s AND DATE(date_inscription) = %s ORDER BY date_inscription DESC", (matricule, today))
            rows = cursor.fetchall()
            types = [r[0] for r in rows]
            cursor.close()
            conn.close()

        return jsonify({
            "bound": True,
            "needs_enrollment": False,
            "matricule": matricule,
            "nom": student.get("nom"),
            "postnom": student.get("postnom"),
            "prenom": student.get("prenom"),
            "promotion": student.get("promotion"),
            "filiere": student.get("filiere"),
            "faculte": student.get("faculte"),
            "last_type": types[0] if types else None,
            "count_today": len(types),
            "pending_check": pending_check,
        })

    except Exception as e:
        traceback.print_exc()
        return jsonify({"status": "error", "message": sec.STUDENT_FAILURE_MSG}), 500

@app.route('/api/historique/<path:matricule>')
def get_historique(matricule):
    """
    Retourne les présences d'un étudiant pour une semaine donnée.
    Paramètres GET : from=YYYY-MM-DD, to=YYYY-MM-DD
    """
    matricule = matricule.strip()
    date_from = request.args.get('from')
    date_to   = request.args.get('to')

    try:
        if supabase:
            query = supabase.table("presences").select(
                "matricule, type_presence, date_inscription, filiere, faculte"
            ).eq("matricule", matricule).order("date_inscription", desc=True)

            if date_from:
                query = query.gte("date_inscription", date_from)
            if date_to:
                query = query.lte("date_inscription", date_to + "T23:59:59")

            res = query.execute()
            presences = res.data if res.data else []

            return jsonify({"presences": presences})
        else:
            conn = get_db_connection()
            cursor = conn.cursor()
            q = "SELECT matricule, type_presence, date_inscription, filiere, faculte FROM presences WHERE matricule = %s"
            params = [matricule]
            if date_from:
                q += " AND date(date_inscription) >= %s"
                params.append(date_from)
            if date_to:
                q += " AND date(date_inscription) <= %s"
                params.append(date_to)
            q += " ORDER BY date_inscription DESC"
            execute_sql(cursor, q, tuple(params))
            rows = cursor.fetchall()
            presences = []
            for row in rows:
                if isinstance(row, dict):
                    presences.append(dict(row))
                else:
                    presences.append({
                        "matricule": row[0], "type_presence": row[1],
                        "date_inscription": str(row[2]), "filiere": row[3],
                        "faculte": row[4]
                    })
            conn.close()
            return jsonify({"presences": presences})

    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route('/generate_qr')
def generate_qr():
    """
    Génère un QR code pointant vers la page de présence.
    Supporte l'option de téléchargement via le paramètre ?download=1
    """
    download = request.args.get('download', '0') == '1'
    # On utilise l'URL publique si elle est définie, sinon l'URL locale (HTTPS sur Render)
    if PUBLIC_URL:
        base_url = PUBLIC_URL.rstrip('/')
        target_url = f"{base_url}{url_for('attendance')}"
    else:
        is_https = os.environ.get('RENDER') or request.headers.get('X-Forwarded-Proto', '') == 'https'
        if is_https:
            target_url = url_for('attendance', _external=True, _scheme='https')
        else:
            target_url = url_for('attendance', _external=True)
    

    
    qr = qrcode.QRCode(
        version=1,
        error_correction=qrcode.constants.ERROR_CORRECT_L,
        box_size=12,
        border=2,
    )
    qr.add_data(target_url)
    qr.make(fit=True)

    img = qr.make_image(fill_color="#000080", back_color="white")
    
    # Sauvegarde de l'image dans un flux mémoire
    img_io = io.BytesIO()
    img.save(img_io, 'PNG')
    img_io.seek(0)
    
    return send_file(img_io, mimetype='image/png', as_attachment=download, download_name='qr_presence_upl.png')


@app.route('/')
@app.route('/official_qr')
def official_qr():
    """
    Affiche le poster officiel avec le QR code prêt à être imprimé.
    """
    if PUBLIC_URL:
        base_url = PUBLIC_URL.rstrip('/')
        target_url = f"{base_url}{url_for('attendance')}"
    else:
        is_https = os.environ.get('RENDER') or request.headers.get('X-Forwarded-Proto', '') == 'https'
        if is_https:
            target_url = url_for('attendance', _external=True, _scheme='https')
        else:
            target_url = url_for('attendance', _external=True)
        
    return render_template('qr_poster.html', target_url=target_url, now_timestamp=int(time.time()))

@app.route('/register', methods=['POST'])
def register():
    """
    Cette fonction sert à RÉCUPÉRER les données envoyées par le formulaire d'inscription.
    Elle enregistre désormais les données sur Supabase Cloud.
    """
    # --- MODIFICATION SUPABASE : Migration vers la base de données Cloud ---
    try:
        # Récupération des données du formulaire
        matricule = request.form['matricule'].strip()
        nom = request.form['nom']
        postnom = request.form['postnom']
        prenom = request.form['prenom']
        sexe = request.form['sexe']
        parcours = request.form['parcours']
        promotion = request.form.get('promotion', '')
        filiere = request.form.get('filiere', '')
        faculte = request.form['faculte']

        if len(matricule) != 10:
            return render_template(
                'register.html',
                error='Le matricule doit contenir exactement 10 caractères.',
                matricule=matricule,
                nom=nom,
                postnom=postnom,
                prenom=prenom,
                sexe=sexe,
                parcours=parcours,
                promotion=promotion,
                filiere=filiere,
                faculte=faculte
            )

        # Préparation des données pour Supabase
        student_data = {
            "matricule": matricule,
            "nom": nom,
            "postnom": postnom,
            "prenom": prenom,
            "sexe": sexe,
            "parcours": parcours,
            "promotion": promotion,
            "filiere": filiere,
            "faculte": faculte
        }

        # --- Vérification : le matricule existe-t-il déjà ? ---
        already_exists = False
        if supabase:
            try:
                check_res = supabase.table("students").select("matricule").eq("matricule", matricule).execute()
                if check_res.data:
                    already_exists = True
            except Exception:
                pass  # Supabase inaccessible, on vérifiera en local

        if not already_exists:
            # Vérification en local aussi
            try:
                conn_check = get_db_connection()
                cursor_check = conn_check.cursor()
                execute_sql(cursor_check, "SELECT matricule FROM students WHERE matricule = %s", (matricule,))
                if cursor_check.fetchone():
                    already_exists = True
                cursor_check.close()
                conn_check.close()
            except Exception:
                pass

        if already_exists:
            return render_template(
                'register.html',
                error='Ce matricule est déjà utilisé.',
                matricule=matricule,
                nom=nom,
                postnom=postnom,
                prenom=prenom,
                sexe=sexe,
                parcours=parcours,
                promotion=promotion,
                filiere=filiere,
                faculte=faculte
            )

        # --- Insertion : Supabase avec fallback local ---
        saved_to_cloud = False
        if supabase:
            try:
                result = supabase.table("students").insert(student_data).execute()
                saved_to_cloud = True
                print(f"INFO: Étudiant {matricule} enregistré sur Supabase Cloud.")
            except Exception as e_supa:
                err_msg = str(e_supa).lower()
                # Détecter les erreurs de contrainte UNIQUE (duplicate key)
                if 'duplicate' in err_msg or 'unique' in err_msg or '23505' in err_msg or 'already exists' in err_msg:
                    return render_template(
                        'register.html',
                        error='Ce matricule est déjà utilisé. Impossible d\'avoir deux matricules identiques dans la base de données.',
                        matricule=matricule,
                        nom=nom,
                        postnom=postnom,
                        prenom=prenom,
                        sexe=sexe,
                        parcours=parcours,
                        promotion=promotion,
                        filiere=filiere,
                        faculte=faculte
                    )
                print(f"AVERTISSEMENT: Supabase inaccessible ({e_supa}). Fallback vers la base locale.")
                saved_to_cloud = False

        if not saved_to_cloud:
            # Fallback local (SQLite ou MySQL)
            try:
                conn = get_db_connection()
                cursor = conn.cursor()
                query = "INSERT INTO students (matricule, nom, postnom, prenom, sexe, parcours, promotion, filiere, faculte) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)"
                execute_sql(cursor, query, (matricule, nom, postnom, prenom, sexe, parcours, promotion, filiere, faculte))
                conn.commit()
                conn.close()
                print(f"INFO: Étudiant {matricule} enregistré en local dans la table students.")
            except Exception as e_local:
                err_local = str(e_local).lower()
                if 'unique' in err_local or 'duplicate' in err_local:
                    return render_template(
                        'register.html',
                        error='Ce matricule est déjà utilisé. Impossible d\'avoir deux matricules identiques dans la base de données.',
                        matricule=matricule,
                        nom=nom,
                        postnom=postnom,
                        prenom=prenom,
                        sexe=sexe,
                        parcours=parcours,
                        promotion=promotion,
                        filiere=filiere,
                        faculte=faculte
                    )
                raise  # Re-lever l'erreur si ce n'est pas un doublon

        # Rester sur la page d'inscription et afficher le message de confirmation
        return render_template(
            'register.html',
            success='Saved succes!'
        )
    except Exception as err:
        return f"Erreur lors de l'inscription : {err}"

# --- ROUTES D'AFFICHAGE DES DONNÉES ---

@app.route('/presences')
def view_presences():
    """
    CETTE ROUTE AFFICHE LA TABLE DES PRÉSENCES.
    Elle rassemble les présences de toutes les promotions pour un affichage global.
    """
    try:
        # Suppression de la liste des tables (non nécessaire avec la table globale)
        
        conn = get_db_connection()
        if isinstance(conn, sqlite3.Connection):
            cursor = conn.cursor()
        else:
            cursor = conn.cursor(dictionary=True)
        
        # la lecture de la table centrale 'presences'

        try:
            execute_sql(cursor, "SELECT * FROM presences ORDER BY date_inscription DESC")
            rows = cursor.fetchall()
            # On convertit en ddictionnaire car sqlite3.Row est immuable
            all_presences = [dict(r) if isinstance(r, sqlite3.Row) else r for r in rows]
        except (mysql.connector.Error, sqlite3.Error, Exception):
            all_presences = []

        cursor.close()
        conn.close()

        # 3. FORMATAGE DES DATES pour un affichage propre à l'écran
        for presence in all_presences:
            formatted = format_presence_datetime(presence.get('date_inscription'))
            presence['formatted_date'] = formatted['formatted_date']
            presence['formatted_time'] = formatted['formatted_time']
        
        # 4. TRI des présences par ordre chronologique décroissant (la plus récente en haut)
        # C'est ici qu'on gère l'ordre demandé par l'utilisateur.
        all_presences.sort(key=lambda x: x['date_inscription'] if x['date_inscription'] else '', reverse=True)
        
        # 5. On envoie les données au template HTML pour l'affichage final
        return render_template('presences.html', presences=all_presences)
    except (mysql.connector.Error, sqlite3.Error, Exception) as err:
        return f"Erreur lors de la récupération des présences : {err}"

@app.route('/admin/timeline')
@login_required
def admin_timeline():
    """
    Affiche l'interface du tableau de bord temps réel (Timeline).
    """
    return render_template('admin_timeline.html')

@app.route('/api/admin/timeline')
@login_required
def api_admin_timeline():
    """
    Renvoie les données consolidées pour la timeline via Supabase.
    --- MODIFICATION SUPABASE : Consolidation Cloud en temps réel ---
    """
    try:
        if supabase:
            now_lub = datetime.now(timezone(timedelta(hours=2))).replace(tzinfo=None)
            today = now_lub.strftime('%Y-%m-%d')
            promo = request.args.get('promotion')

            # 1. Récupération des présences
            query_pres = supabase.table("presences").select("*").gte("date_inscription", today)
            
            if promo:
                # Filtrage intelligent par promotion
                if "_IAGE" in promo:
                    query_pres = query_pres.eq("promotion", promo.replace("_IAGE", "").capitalize())
                else:
                    query_pres = query_pres.ilike("promotion", f"%{promo.replace('_', ' ')}%")
            
            try:
                res_pres = query_pres.order("date_inscription", desc=True).execute()
                presences_list = res_pres.data or []
            except Exception:
                presences_list = []

            reports_list = []
            try:
                res_reports = supabase.table("random_check_responses") \
                    .select("*, random_checks(scheduled_time, type)") \
                    .gte("timestamp", today) \
                    .order("timestamp", desc=True) \
                    .execute()
                reports_list = res_reports.data or []
            except Exception:
                reports_list = []

            # Filtrage par matricule si une promotion est sélectionnée
            if promo:
                valid_mats = [p['matricule'] for p in presences_list]
                reports_list = [r for r in reports_list if r['matricule'] in valid_mats]

            return jsonify({
                "presences": presences_list,
                "reports": reports_list
            })
        else:
            return jsonify({"presences": [], "reports": []})

    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route('/export_sql')
def export_sql():
    """
    Génère un fichier .sql compatible MySQL pour importer les présences 
    depuis Render vers XAMPP.
    """
    try:
        conn = get_db_connection()
        if isinstance(conn, sqlite3.Connection):
            cursor = conn.cursor()
        else:
            cursor = conn.cursor(dictionary=True)
            
        # On récupère toutes les présences
        execute_sql(cursor, "SELECT * FROM presences ORDER BY date_inscription ASC")
        rows = cursor.fetchall()
        
        # Construction du script SQL
        sql_content = "/* EXPORT DES PRÉSENCES UPL - DEPUIS RENDER VERS XAMPP */\n"
        sql_content += "/* Importez ce fichier dans l'onglet 'Importer' de phpMyAdmin */\n\n"
        
        # On s'assure que la table existe côté MySQL (au cas où)
        # Mais l'utilisateur l'a déjà normalement.
        
        for row in rows:
            # Formattage des valeurs pour SQL
            # On échappe les guillemets simples pour éviter les erreurs SQL
            def escape(val):
                if val is None: return "NULL"
                if isinstance(val, (int, float)): return str(val)
                # Conversion date
                if hasattr(val, 'strftime'):
                    return f"'{val.strftime('%Y-%m-%d %H:%M:%S')}'"
                # String simple
                safe_val = str(val).replace("'", "''")
                return f"'{safe_val}'"

            vals = [
                escape(row['matricule']),
                escape(row['nom']),
                escape(row['postnom']),
                escape(row['prenom']),
                escape(row['sexe']),
                escape(row['parcours']),
                escape(row['promotion']),
                escape(row['filiere']),
                escape(row['faculte']),
                escape(row['type_presence']),
                escape(row['device_signature']),
                escape(row['date_inscription'])
            ]
            
            sql_content += f"INSERT INTO presences (matricule, nom, postnom, prenom, sexe, parcours, promotion, filiere, faculte, type_presence, device_signature, date_inscription) VALUES ({', '.join(vals)});\n"
        
        cursor.close()
        conn.close()
        
        # Envoi du fichier au navigateur
        output = io.BytesIO(sql_content.encode('utf-8'))
        return send_file(
            output,
            mimetype='text/sql',
            as_attachment=True,
            download_name=f"export_presences_upl_{datetime.now().strftime('%d_%m_%Y')}.sql"
        )
        
    except Exception as e:
        return f"Erreur lors de l'exportation : {e}"

@app.route('/students')
@app.route('/students_list')
@app.route('/students/<promo>')
def view_students(promo=None):
    """
    Rend simplement la page de la liste des étudiants.
    Si promo est fourni, l'interface se concentrera sur cette promotion.
    """
    return render_template('students_list.html', promo=promo)

# --- API ENDPOINTS ---

@app.route('/api/presences')
def api_presences():
    """
    API endpoint qui retourne les présences depuis Supabase Cloud.
    """
    promo = request.args.get('promotion')
    faculte = request.args.get('faculte')
    filiere = request.args.get('filiere')
    parcours = request.args.get('parcours')
    promotion_label = request.args.get('promotion_label')

    try:
        if supabase:
            query = supabase.table("presences").select("*")
            if promo:
                if "_IAGE" in promo:
                    p_name = promo.split("_")[0].capitalize()
                    query = query.eq("parcours", "IAGE").eq("promotion", p_name)
                elif "_tech_" in promo:
                    parts = promo.split("_tech_")
                    if len(parts) == 2:
                        promo_name = parts[0].capitalize()
                        filiere_name = parts[1].upper()
                        query = query.eq("parcours", "TECHNOLOGIE").eq("promotion", promo_name).eq("filiere", filiere_name)
                else:
                    query = query.eq("promotion", promo)
            else:
                if faculte: query = query.eq("faculte", faculte)
                if filiere: query = query.eq("filiere", filiere)
                if parcours: query = query.eq("parcours", parcours)
                if promotion_label: query = query.eq("promotion", promotion_label)

            result = query.order("date_inscription", desc=True).execute()
            all_presences = result.data
        else:
            # Fallback local
            conn = get_db_connection()
            if isinstance(conn, sqlite3.Connection):
                cursor = conn.cursor()
            else:
                cursor = conn.cursor(dictionary=True)

            sql = "SELECT * FROM presences WHERE 1=1"
            params = []

            if promo:
                if "_IAGE" in promo:
                    p_name = promo.split("_")[0].capitalize()
                    sql += " AND parcours = %s AND promotion = %s"
                    params.extend(["IAGE", p_name])
                elif "_tech_" in promo:
                    parts = promo.split("_tech_")
                    if len(parts) == 2:
                        promo_name = parts[0].capitalize()
                        filiere_name = parts[1].upper()
                        sql += " AND parcours = %s AND promotion = %s AND filiere = %s"
                        params.extend(["TECHNOLOGIE", promo_name, filiere_name])
                else:
                    sql += " AND promotion = %s"
                    params.append(promo)
            else:
                if faculte:
                    sql += " AND faculte = %s"
                    params.append(faculte)
                if filiere:
                    sql += " AND filiere = %s"
                    params.append(filiere)
            sql += " ORDER BY date_inscription DESC"
            
            if isinstance(conn, sqlite3.Connection):
                sql = sql.replace("%s", "?")
                cursor.execute(sql, params)
                all_presences = [dict(row) for row in cursor.fetchall()]
            else:
                cursor.execute(sql, params)
                all_presences = cursor.fetchall()
                
            cursor.close()
            conn.close()

        # Formatage des données pour le frontend
        for row in all_presences:
            formatted = format_presence_datetime(row.get('date_inscription'))
            row['formatted_date'] = formatted['formatted_date']
            row['formatted_time'] = formatted['formatted_time']

        return jsonify(all_presences)
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route('/api/attendance/check/respond', methods=['POST'])
def respond_to_check():
    """
    Endpoint pour répondre à un contrôle aléatoire (PIN) via Supabase.
    --- MODIFICATION SUPABASE : Validation Cloud ---
    """
    check_id = request.json.get('check_id')
    value = request.json.get('value')
    
    try:
        if supabase:
            # 1. Récupération du check
            res = supabase.table("attendance_checks").select("expected_value").eq("id", check_id).eq("status", "PENDING").execute()
            if not res.data:
                return jsonify({"status": "error", "message": "Contrôle non trouvé ou déjà expiré"}), 404
            
            expected = res.data[0]['expected_value']
            status = 'SUCCESS' if str(value) == str(expected) else 'FAILED'
            now = datetime.now(timezone(timedelta(hours=2))).replace(tzinfo=None)
            
            # 2. Mise à jour du statut
            supabase.table("attendance_checks").update({
                "received_value": value,
                "status": status,
                "responded_at": now.isoformat()
            }).eq("id", check_id).execute()
            
            return jsonify({"status": "success", "result": status})
        else:
            return jsonify({"status": "error", "message": "Supabase non configuré"}), 500
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route('/api/admin/trigger_check', methods=['POST'])
@login_required
def trigger_check():
    """
    Déclenche un contrôle ciblé (code court 4 chiffres de la séance QR active).
    """
    matricule = (request.json or {}).get('matricule', '').strip()
    active_code = _v2_get_active_qr_short_code()
    pin = active_code or f"{secrets.randbelow(10000):04d}"

    try:
        if supabase:
            now_lub = sec.now_lubumbashi()
            today = now_lub.strftime('%Y-%m-%d')

            res_att = supabase.table("attendance_attempts") \
                .select("id") \
                .eq("student_external_id", matricule) \
                .eq("result", "Accepté") \
                .gte("timestamp", today) \
                .order("timestamp", desc=True) \
                .limit(1).execute()

            if not res_att.data:
                return jsonify({"status": "error", "message": "Aucune présence valide trouvée pour cet étudiant aujourd'hui"}), 404

            attempt_id = res_att.data[0]['id']
            expires_at = (datetime.now(timezone.utc) + timedelta(minutes=2)).isoformat()
            supabase.table("attendance_checks").insert({
                "attempt_id": attempt_id,
                "check_type": 'PIN',
                "expected_value": pin,
                "status": 'PENDING',
                "expires_at": expires_at,
            }).execute()

            return jsonify({"status": "success", "message": f"Contrôle ciblé déclenché (code séance : {pin}, expire dans 2 min)"})
        else:
            return jsonify({"status": "error", "message": "Supabase non configuré"}), 500
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route('/api/presence_stats')
def api_presence_stats():
    """
    API endpoint qui retourne des statistiques sur les présences via Supabase.
    """
    promo = request.args.get('promotion')
    faculte = request.args.get('faculte')
    filiere = request.args.get('filiere')
    parcours = request.args.get('parcours')
    promotion_label = request.args.get('promotion_label')
    
    try:
        if supabase:
            query = supabase.table("presences").select("type_presence")
            if promo:
                if "_IAGE" in promo:
                    p_name = promo.split("_")[0].capitalize()
                    query = query.eq("parcours", "IAGE").eq("promotion", p_name)
                elif "_tech_" in promo:
                    parts = promo.split("_tech_")
                    if len(parts) == 2:
                        promo_name = parts[0].capitalize()
                        filiere_name = parts[1].upper()
                        query = query.eq("parcours", "TECHNOLOGIE").eq("promotion", promo_name).eq("filiere", filiere_name)
                else:
                    query = query.ilike("promotion", f"%{promo.replace('_', ' ')}%")
            else:
                if faculte: query = query.eq("faculte", faculte)
                if filiere: query = query.eq("filiere", filiere)
                if parcours: query = query.eq("parcours", parcours)
                if promotion_label: query = query.eq("promotion", promotion_label)
            
            res = query.execute()
            rows = res.data
            
            total = len(rows)
            entrees = len([r for r in rows if r['type_presence'] == 'Entrée'])
            sorties = len([r for r in rows if r['type_presence'] == 'Sortie'])
            
            return jsonify({
                "total": total,
                "entrees": entrees,
                "sorties": sorties
            })
        else:
            # Fallback local
            conn = get_db_connection()
            if isinstance(conn, sqlite3.Connection):
                cursor = conn.cursor()
            else:
                cursor = conn.cursor(dictionary=True)
                
            sql = "SELECT type_presence FROM presences WHERE 1=1"
            params = []
            
            if promo:
                if "_IAGE" in promo:
                    p_name = promo.split("_")[0].capitalize()
                    sql += " AND parcours = %s AND promotion = %s"
                    params.extend(["IAGE", p_name])
                elif "_tech_" in promo:
                    parts = promo.split("_tech_")
                    if len(parts) == 2:
                        promo_name = parts[0].capitalize()
                        filiere_name = parts[1].upper()
                        sql += " AND parcours = %s AND promotion = %s AND filiere = %s"
                        params.extend(["TECHNOLOGIE", promo_name, filiere_name])
                else:
                    sql += " AND promotion LIKE %s"
                    params.append(f"%{promo.replace('_', ' ')}%")
            else:
                if faculte:
                    sql += " AND faculte = %s"
                    params.append(faculte)
                if filiere:
                    sql += " AND filiere = %s"
                    params.append(filiere)
                if parcours:
                    sql += " AND parcours = %s"
                    params.append(parcours)
                if promotion_label:
                    sql += " AND promotion = %s"
                    params.append(promotion_label)
            
            if isinstance(conn, sqlite3.Connection):
                sql = sql.replace("%s", "?")
                cursor.execute(sql, params)
                rows = [dict(row) for row in cursor.fetchall()]
            else:
                cursor.execute(sql, params)
                rows = cursor.fetchall()
                
            cursor.close()
            conn.close()

            total = len(rows)
            entrees = len([r for r in rows if r.get('type_presence') == 'Entrée'])
            sorties = len([r for r in rows if r.get('type_presence') == 'Sortie'])
            
            return jsonify({
                "total": total,
                "entrees": entrees,
                "sorties": sorties
            })
    except Exception as e:
        return jsonify({"error": str(e)}), 500



@app.route('/api/students')
def api_students():
    """
    API endpoint that returns students in JSON format.
    """
    promo = request.args.get('promotion')
    faculte = request.args.get('faculte')
    parcours = request.args.get('parcours')
    promotion_label = request.args.get('promotion_label')
    
    try:
        if supabase:
            query = supabase.table("students").select("*")
            if promo:
                if "_IAGE" in promo:
                    p_name = promo.split("_")[0].capitalize()
                    query = query.eq("parcours", "IAGE").eq("promotion", p_name)
                elif "_tech_" in promo:
                    parts = promo.split("_tech_")
                    if len(parts) == 2:
                        promo_name = parts[0].capitalize()
                        filiere_name = parts[1].upper()
                        query = query.eq("parcours", "TECHNOLOGIE").eq("promotion", promo_name).eq("filiere", filiere_name)
                else:
                    query = query.eq("promotion", promo)
            else:
                if faculte: query = query.eq("faculte", faculte)
                if parcours: query = query.eq("parcours", parcours)
                if promotion_label: query = query.eq("promotion", promotion_label)
            
            result = query.order("date_inscription", desc=True).execute()
            all_students = result.data
        else:
            # Fallback local
            conn = get_db_connection()
            if isinstance(conn, sqlite3.Connection):
                cursor = conn.cursor()
            else:
                cursor = conn.cursor(dictionary=True)
                
            sql = "SELECT * FROM students WHERE 1=1"
            params = []
            
            if promo:
                if "_IAGE" in promo:
                    p_name = promo.split("_")[0].capitalize()
                    sql += " AND parcours = %s AND promotion = %s"
                    params.extend(["IAGE", p_name])
                elif "_tech_" in promo:
                    parts = promo.split("_tech_")
                    if len(parts) == 2:
                        promo_name = parts[0].capitalize()
                        filiere_name = parts[1].upper()
                        sql += " AND parcours = %s AND promotion = %s AND filiere = %s"
                        params.extend(["TECHNOLOGIE", promo_name, filiere_name])
                else:
                    sql += " AND promotion = %s"
                    params.append(promo)
            else:
                if faculte:
                    sql += " AND faculte = %s"
                    params.append(faculte)
                if parcours:
                    sql += " AND parcours = %s"
                    params.append(parcours)
                if promotion_label:
                    sql += " AND promotion = %s"
                    params.append(promotion_label)
                    
            sql += " ORDER BY date_inscription DESC"
            
            if isinstance(conn, sqlite3.Connection):
                sql = sql.replace("%s", "?")
                cursor.execute(sql, params)
                all_students = [dict(row) for row in cursor.fetchall()]
            else:
                cursor.execute(sql, params)
                all_students = cursor.fetchall()
                
            cursor.close()
            conn.close()
        
        # Formatage des dates pour l'affichage
        for student in all_students:
            dt_str = student.get('date_inscription')
            if isinstance(dt_str, datetime):
                dt_str = dt_str.isoformat()
            elif hasattr(dt_str, 'strftime'):
                dt_str = dt_str.strftime('%Y-%m-%dT%H:%M:%S')
                
            if dt_str:
                student['formatted_date'] = dt_str.replace('T', ' ').split('.')[0]
            else:
                student['formatted_date'] = "N/A"
                
        return jsonify(all_students)
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route('/api/stats')
def api_stats():
    """
    API endpoint that returns student statistics via Supabase.
    """
    promo = request.args.get('promotion')
    faculte = request.args.get('faculte')
    parcours = request.args.get('parcours')
    promotion_label = request.args.get('promotion_label')

    try:
        if supabase:
            query = supabase.table("students").select("sexe")
            if promo:
                if "_IAGE" in promo:
                    p_name = promo.split("_")[0].capitalize()
                    query = query.eq("parcours", "IAGE").eq("promotion", p_name)
                elif "_tech_" in promo:
                    parts = promo.split("_tech_")
                    if len(parts) == 2:
                        promo_name = parts[0].capitalize()
                        filiere_name = parts[1].upper()
                        query = query.eq("parcours", "TECHNOLOGIE").eq("promotion", promo_name).eq("filiere", filiere_name)
                else:
                    query = query.ilike("promotion", f"%{promo.replace('_', ' ')}%")
            else:
                if faculte: query = query.eq("faculte", faculte)
                if parcours: query = query.eq("parcours", parcours)
                if promotion_label: query = query.eq("promotion", promotion_label)
            
            res = query.execute()
            rows = res.data
            
            male_count = len([r for r in rows if r['sexe'] == 'M'])
            female_count = len([r for r in rows if r['sexe'] == 'F'])
            total_count = len(rows)
            
            return jsonify({
                "total_students": total_count,
                "male_count": male_count,
                "female_count": female_count
            })
        else:
            # Fallback local
            conn = get_db_connection()
            if isinstance(conn, sqlite3.Connection):
                cursor = conn.cursor()
            else:
                cursor = conn.cursor(dictionary=True)
                
            sql = "SELECT sexe FROM students WHERE 1=1"
            params = []
            
            if promo:
                if "_IAGE" in promo:
                    p_name = promo.split("_")[0].capitalize()
                    sql += " AND parcours = %s AND promotion = %s"
                    params.extend(["IAGE", p_name])
                elif "_tech_" in promo:
                    parts = promo.split("_tech_")
                    if len(parts) == 2:
                        promo_name = parts[0].capitalize()
                        filiere_name = parts[1].upper()
                        sql += " AND parcours = %s AND promotion = %s AND filiere = %s"
                        params.extend(["TECHNOLOGIE", promo_name, filiere_name])
                else:
                    sql += " AND promotion LIKE %s"
                    params.append(f"%{promo.replace('_', ' ')}%")
            else:
                if faculte:
                    sql += " AND faculte = %s"
                    params.append(faculte)
                if parcours:
                    sql += " AND parcours = %s"
                    params.append(parcours)
                if promotion_label:
                    sql += " AND promotion = %s"
                    params.append(promotion_label)
            
            if isinstance(conn, sqlite3.Connection):
                sql = sql.replace("%s", "?")
                cursor.execute(sql, params)
                rows = [dict(row) for row in cursor.fetchall()]
            else:
                cursor.execute(sql, params)
                rows = cursor.fetchall()
                
            cursor.close()
            conn.close()
            
            male_count = len([r for r in rows if r.get('sexe') == 'M'])
            female_count = len([r for r in rows if r.get('sexe') == 'F'])
            total_count = len(rows)
            
            return jsonify({
                "total_students": total_count,
                "male_count": male_count,
                "female_count": female_count
            })
    except Exception as e:
        return jsonify({"error": str(e)}), 500

# --- DEBOGAGE ---

@app.route('/debug_db')
def debug_db():
    """
    Route de secours pour voir si la base contient des données.
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Récupération de toutes les tables
        if isinstance(conn, sqlite3.Connection):
            execute_sql(cursor, "SELECT name FROM sqlite_master WHERE type='table'")
        else:
            execute_sql(cursor, "SHOW TABLES")
        
        tables = [row[0] for row in cursor.fetchall()]
        
        db_info = {}
        for table in tables:
            try:
                execute_sql(cursor, f"SELECT COUNT(*) FROM {table}")
                db_info[table] = cursor.fetchone()[0]
            except:
                db_info[table] = "Error"
        
        cursor.close()
        conn.close()
        return jsonify({
            "environment": "SQLite (Render/Fallback)" if isinstance(conn, sqlite3.Connection) else "MySQL (Local)",
            "tables": db_info
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500

# --- ADMINISTRATION ---

@app.route('/admin')
@login_required
def admin_dashboard():
    """
    Tableau de bord pour l'administrateur montrant quelques statistiques.
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Compte total des étudiants (fallback local)
        try:
            execute_sql(cursor, "SELECT COUNT(*) FROM students")
            bac1_count = cursor.fetchone()[0]
        except:
            bac1_count = 0
        
        # Compte total des présences (fallback local)
        try:
            execute_sql(cursor, "SELECT COUNT(*) FROM presences")
            presence_count = cursor.fetchone()[0]
        except Exception:
            presence_count = 0
        cursor.close()
        conn.close()
        return render_template('students_list.html', bac1_count=bac1_count, presence_count=presence_count)
    except (mysql.connector.Error, sqlite3.Error, Exception) as err:
        return f"Erreur : {err}"

@app.route('/admin/students')
@login_required
def admin_students():
    """Redirection vers la nouvelle interface unifiée Supabase."""
    return redirect(url_for('view_students'))

@app.route('/admin/bac1_iage')
@login_required
def admin_bac1_iage():
    """Redirection vers la vue filtrée Supabase pour Bac1 IAGE."""
    return redirect(url_for('view_students', promo='bac1_IAGE'))

@app.route('/admin/attendance')
def admin_attendance():
    """Redirection vers la vue globale des présences."""
    return redirect(url_for('view_presences'))

@app.route('/admin/reset_table', methods=['POST'])
@login_required
def reset_table():
    """
    Cette route sert à réinitialiser (vider) une table de données.
    """
    table_name = request.form.get('table_name')
    
    allowed_tables = ['students', 'presences']
    
    if table_name not in allowed_tables and table_name != 'presence': # 'presence' is old UI param
        return "Table non autorisée ou invalide."
        
    try:
        if supabase:
            # Pour Supabase, la table s'appelle "students" ou "presences"
            if table_name == 'presence':
                # Vider toute la table presences
                supabase.table("presences").delete().neq('id', 0).execute()
            elif table_name.startswith('presence_'):
                # Exemple: presence_bac1_IAGE
                parts = table_name.replace('presence_', '').split('_')
                if 'tech' in table_name:
                    promo = parts[0].capitalize()  # Bac1
                    filiere = parts[2].upper()     # IA
                    supabase.table("presences").delete().eq("parcours", "TECHNOLOGIE").eq("promotion", promo).eq("filiere", filiere).execute()
                else:
                    promo = parts[0].capitalize()
                    supabase.table("presences").delete().eq("parcours", "IAGE").eq("promotion", promo).execute()
            else:
                # C'est une table d'étudiants (ex: bac1_IAGE)
                parts = table_name.split('_')
                if 'tech' in table_name:
                    promo = parts[0].capitalize()
                    filiere = parts[2].upper()
                    # La suppression en cascade effacera aussi les présences associées
                    supabase.table("students").delete().eq("parcours", "TECHNOLOGIE").eq("promotion", promo).eq("filiere", filiere).execute()
                else:
                    promo = parts[0].capitalize()
                    supabase.table("students").delete().eq("parcours", "IAGE").eq("promotion", promo).execute()
        
        # Fallback local (XAMPP / SQLite)
        conn = get_db_connection()
        cursor = conn.cursor()
        if isinstance(conn, sqlite3.Connection):
            execute_sql(cursor, f"DELETE FROM {table_name}")
            execute_sql(cursor, "DELETE FROM sqlite_sequence WHERE name=?", (table_name,))
        else:
            execute_sql(cursor, f"TRUNCATE TABLE {table_name}")
        conn.commit()
        cursor.close()
        conn.close()
        
        if table_name.startswith('presence'):
            return redirect(url_for('view_presences'))
        else:
            return redirect(url_for('view_students', promo=table_name))
            
    except Exception as err:
        return f"Erreur lors de la réinitialisation : {err}"

@app.route('/admin/delete_student', methods=['POST'])
@login_required
def delete_student():
    """
    Supprime un étudiant spécifique (et ses présences en cascade).
    """
    matricule = request.form.get('matricule')
    if not matricule:
        return "Matricule manquant."
        
    try:
        if supabase:
            supabase.table("students").delete().eq("matricule", matricule).execute()
            # Si jamais certaines présences n'ont pas la contrainte CASCADE, on force :
            supabase.table("presences").delete().eq("matricule", matricule).execute()
            
        # Fallback local
        conn = get_db_connection()
        cursor = conn.cursor()
        try:
            execute_sql(cursor, "DELETE FROM students WHERE matricule = %s", (matricule,))
            execute_sql(cursor, "DELETE FROM presences WHERE matricule = %s", (matricule,))
        except Exception as e:
            print(f"Erreur suppression locale: {e}")
        conn.commit()
        cursor.close()
        conn.close()
        
        return redirect(url_for('view_students'))
    except Exception as err:
        return f"Erreur lors de la suppression de l'étudiant : {err}"

@app.route('/admin/reset_all', methods=['POST'])
@login_required
def reset_all():
    """
    Supprime de manière irréversible toutes les données du système (Étudiants et Présences).
    """
    try:
        if supabase:
            # Ne supprime pas l'historique RLS mais vide les données
            safe_supabase_delete("presences")
            safe_supabase_delete("students")
            safe_supabase_delete("attendance_attempts")
            safe_supabase_delete("attendance_checks")
            safe_supabase_delete("random_check_responses")
            
        # Fallback local
        conn = get_db_connection()
        cursor = conn.cursor()
        
        all_tables = ['students', 'presences', 'attendance_attempts', 'attendance_checks', 'random_check_responses']
        
        for t in all_tables:
            try:
                if isinstance(conn, sqlite3.Connection):
                    execute_sql(cursor, f"DELETE FROM {t}")
                    execute_sql(cursor, "DELETE FROM sqlite_sequence WHERE name=?", (t,))
                else:
                    execute_sql(cursor, f"TRUNCATE TABLE {t}")
            except: pass
        
        conn.commit()
        cursor.close()
        conn.close()
        
        return redirect(url_for('view_students'))
    except Exception as err:
        return f"Erreur critique lors de la réinitialisation globale : {err}"

@app.route('/general-dashboard')
@app.route('/admin/general_dashboard')
@login_required
def admin_general_dashboard():
    """
    Rends le nouveau tableau de bord de rapport général.
    """
    return render_template('general_dashboard.html')

@app.route('/api/admin/update_auditorium', methods=['POST'])
@login_required
def update_auditorium():
    """
    Met à jour les dimensions d'un auditoire dans Supabase.
    Payload JSON : { "code": "IF-102", "radius_m": 15, "tolerance_m": 10 }
    """
    try:
        data = request.json
        code = data.get('code')
        radius_m = data.get('radius_m')
        tolerance_m = data.get('tolerance_m')
        if not code:
            return jsonify({"status": "error", "message": "Code auditoire manquant"}), 400
        update_data = {}
        if radius_m is not None:
            update_data['radius_m'] = radius_m
        if tolerance_m is not None:
            update_data['tolerance_m'] = tolerance_m
        if not update_data:
            return jsonify({"status": "error", "message": "Aucune donnée à mettre à jour"}), 400
        if supabase:
            supabase.table("auditoriums").update(update_data).eq("code", code).execute()
        # Fallback local aussi
        try:
            conn = get_db_connection()
            cursor = conn.cursor()
            for key, val in update_data.items():
                execute_sql(cursor, f"UPDATE auditoriums SET {key} = %s WHERE code = %s", (val, code))
            conn.commit()
            cursor.close()
            conn.close()
        except Exception:
            pass
        return jsonify({"status": "success", "message": f"Auditoire {code} mis à jour : {update_data}"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route('/api/admin/stats_summary')
@login_required
def api_admin_stats_summary():
    """
    Retourne un résumé des statistiques pour le dashboard via Supabase.
    --- MODIFICATION SUPABASE : Agrégation Cloud complète ---
    """
    try:
        if supabase:
            now_lub = datetime.now(timezone(timedelta(hours=2))).replace(tzinfo=None)
            today = now_lub.strftime('%Y-%m-%d')

            # 1. Étudiants Totaux
            res_total = supabase.table("students").select("id", count="exact").execute()
            total_students = res_total.count or 0

            # 1b. Genre des étudiants
            male_count = 0
            female_count = 0
            try:
                res_gender = supabase.table("students").select("sexe").execute()
                for row in res_gender.data or []:
                    sexe = (row.get('sexe') or '').strip().upper()
                    if sexe == 'M':
                        male_count += 1
                    elif sexe == 'F':
                        female_count += 1
            except Exception:
                pass

            # 2. Présences du jour
            today_presences = []
            try:
                res_pres = supabase.table("presences").select("type_presence, status_geoloc").gte("date_inscription", today).execute()
                today_presences = res_pres.data or []
            except Exception:
                today_presences = []
            
            entrees_today = len([p for p in today_presences if p.get('type_presence') == 'Entrée'])
            sorties_today = len([p for p in today_presences if p.get('type_presence') == 'Sortie'])
            hors_zone_today = len([p for p in today_presences if p.get('status_geoloc') and 'Hors Zone' in p['status_geoloc']])
            
            # 3. Fraudes du jour
            fraudes_pres = len([p for p in today_presences if p.get('status_geoloc') and 'Fraude' in p['status_geoloc']])
            report_rows = []
            try:
                res_reports = supabase.table("random_check_responses").select("result").gte("timestamp", today).execute()
                report_rows = res_reports.data or []
            except Exception:
                report_rows = []
            fraudes_reports = len([r for r in report_rows if (r.get('result') or '').lower() == 'fraude'])
            suivis_ok_today = len([r for r in report_rows if (r.get('result') or '').lower() == 'confirmé'])
            
            fraudes_today = fraudes_pres + fraudes_reports

            # 4. Historique des 7 derniers jours
            history_points = []
            for i in range(6, -1, -1):
                day_dt = now_lub - timedelta(days=i)
                day_start = day_dt.strftime('%Y-%m-%d')
                day_end = (day_dt + timedelta(days=1)).strftime('%Y-%m-%d')
                day_label = day_dt.strftime('%d/%m')
                
                try:
                    res_day = supabase.table("presences").select("id", count="exact").gte("date_inscription", day_start).lt("date_inscription", day_end).execute()
                    count_day = res_day.count or 0
                except Exception:
                    count_day = 0
                try:
                    res_fraude = supabase.table("random_check_responses").select("id", count="exact").eq("result", "fraude").gte("timestamp", day_start).lt("timestamp", day_end).execute()
                    fraude_count = res_fraude.count or 0
                except Exception:
                    fraude_count = 0
                history_points.append({"label": day_label, "count": count_day, "fraudes": fraude_count})

            return jsonify({
                "total_students": total_students,
                "male_count": male_count,
                "female_count": female_count,
                "entrees_today": entrees_today,
                "sorties_today": sorties_today,
                "hors_zone_today": hors_zone_today,
                "fraudes_today": fraudes_today,
                "suivis_ok_today": suivis_ok_today,
                "history": history_points
            })
        else:
            return jsonify({"error": "Supabase non configuré"}), 500
    except Exception as e:
        traceback.print_exc()
        return jsonify({"error": str(e)}), 500

# ============================================================================
# ROUTES SÉCURITÉ V2 / V3
# - Auto-enregistrement & pré-enrôlement vérifié par OTP Email
# - QR dynamique 15s (console CP / professeur)
# - Audit / alertes À vérifier & réinitialisation d'appareil (décanat)
# ============================================================================

@app.route('/api/enroll/start', methods=['POST'])
def api_enroll_start():
    """
    Démarre l'auto-enregistrement (nouvel étudiant) OU le pré-enrôlement OTP
    (étudiant existant LEGACY). Refuse tout compte déjà verrouillé sur un autre téléphone.
    """
    data = request.get_json(silent=True) or request.form or {}
    matricule = str(data.get('matricule', '')).strip()
    email = str(data.get('email', '')).strip().lower()
    telephone = str(data.get('telephone', '')).strip()
    nom = str(data.get('nom', '')).strip()
    postnom = str(data.get('postnom', '')).strip()
    prenom = str(data.get('prenom', '')).strip()
    sexe = str(data.get('sexe', '')).strip().upper()
    parcours = str(data.get('parcours', '')).strip()
    promotion = str(data.get('promotion', '')).strip()
    filiere = str(data.get('filiere', '')).strip()
    faculte = str(data.get('faculte', '')).strip()
    device_label = str(data.get('device_label', '')).strip()[:120] or request.headers.get('User-Agent', '')[:120]

    user_ip = request.headers.get('X-Forwarded-For', request.remote_addr or '').split(',')[0].strip()

    if sec.is_rate_limited(f"enroll_start:{user_ip}:{matricule}", limit=5, window_seconds=900):
        return jsonify({"status": "error", "message": "Trop de demandes de code. Réessayez dans quelques minutes."}), 429

    if len(matricule) != 10:
        return jsonify({"status": "error", "message": "Le matricule doit contenir exactement 10 caractères."}), 400
    if not email or '@' not in email or '.' not in email:
        return jsonify({"status": "error", "message": "Veuillez saisir une adresse email valide."}), 400

    neutral_msg = "Si les informations sont valides, un code de confirmation (OTP) a été envoyé à votre adresse email."

    # Récupère ou génère un cookie d'appareil signé pour ce téléphone
    existing_cookie_raw = sec.verify_device_cookie(request.cookies.get(sec.DEVICE_COOKIE_NAME))
    if existing_cookie_raw:
        signed_cookie = f"{existing_cookie_raw}.{hmac.new(sec.SECRET_KEY.encode('utf-8'), existing_cookie_raw.encode('utf-8'), sec.hashlib.sha256).hexdigest()}"
        dev_hash = sec.hash_device_token(existing_cookie_raw)
    else:
        signed_cookie, dev_hash, _ = sec.issue_device_token()

    try:
        # Un téléphone déjà lié à un autre matricule actif ne peut pas enrôler un 2e matricule
        if _v2_device_used_by_other(dev_hash, matricule):
            _v2_record_attempt({
                "student_external_id": matricule,
                "auditorium_code": None,
                "latitude": None,
                "longitude": None,
                "accuracy_meters": 0,
                "device_id": sec.device_hash_prefix(dev_hash),
                "ip": user_ip,
                "device_info": device_label,
                "distance": None,
                "result": "Rejeté",
                "reason": "[DEVICE_MISMATCH] Tentative d'enrôlement avec un téléphone déjà lié à un autre matricule",
                "auditorium_version": None,
                "timestamp": sec.now_lubumbashi().isoformat(),
                "refusal_code": "DEVICE_MISMATCH",
                "review_status": "TO_VERIFY",
                "qr_session_id": None,
                "qr_slot": None,
                "device_hash_prefix": sec.device_hash_prefix(dev_hash),
            })
            resp = make_response(jsonify({"status": "error", "message": sec.STUDENT_FAILURE_MSG}), 403)
            return resp

        existing_student, source = _v2_get_student(matricule)
        if existing_student:
            # Si déjà verrouillé sur un téléphone différent -> seul le décanat peut réinitialiser
            bound_hash = existing_student.get("bound_device_hash") or ""
            if existing_student.get("device_locked") and bound_hash and not hmac.compare_digest(bound_hash, dev_hash):
                _v2_record_attempt({
                    "student_external_id": matricule,
                    "auditorium_code": None,
                    "latitude": None,
                    "longitude": None,
                    "accuracy_meters": 0,
                    "device_id": sec.device_hash_prefix(dev_hash),
                    "ip": user_ip,
                    "device_info": device_label,
                    "distance": None,
                    "result": "Rejeté",
                    "reason": "[DEVICE_MISMATCH] Tentative de ré-enrôlement OTP sur un compte déjà verrouillé",
                    "auditorium_version": None,
                    "timestamp": sec.now_lubumbashi().isoformat(),
                    "refusal_code": "DEVICE_MISMATCH",
                    "review_status": "TO_VERIFY",
                    "qr_session_id": None,
                    "qr_slot": None,
                    "device_hash_prefix": sec.device_hash_prefix(dev_hash),
                })
                return jsonify({"status": "error", "message": sec.STUDENT_FAILURE_MSG}), 403

            # Si l'étudiant existant a déjà un email enregistré différent, on évite la prise de contrôle du compte
            stored_email = (existing_student.get("email") or "").strip().lower()
            if stored_email and stored_email != email:
                return jsonify({"status": "otp_sent", "message": neutral_msg, "email_sent": False}), 200

            # Mettre à jour email / téléphone si non encore renseignés
            if not stored_email:
                upd = {"email": email, "enrollment_status": "PENDING_OTP", "device_label": device_label}
                if telephone:
                    upd["telephone"] = telephone
                if source == "supabase" and supabase:
                    supabase.table("students").update(upd).eq("matricule", matricule).execute()
                else:
                    conn = get_db_connection()
                    cursor = conn.cursor()
                    execute_sql(cursor, "UPDATE students SET email=%s, telephone=%s, enrollment_status='PENDING_OTP', device_label=%s WHERE matricule=%s", (email, telephone or existing_student.get("telephone"), device_label, matricule))
                    conn.commit()
                    cursor.close()
                    conn.close()
        else:
            # Nouvel étudiant -> création du profil en statut PENDING_OTP
            if not nom or not prenom or not faculte or not promotion or sexe not in ('M', 'F'):
                return jsonify({"status": "error", "message": "Veuillez renseigner tous les champs obligatoires (Nom, Prénom, Sexe, Faculté, Promotion)."}), 400
            student_row = {
                "matricule": matricule,
                "nom": nom,
                "postnom": postnom,
                "prenom": prenom,
                "sexe": sexe,
                "parcours": parcours,
                "promotion": promotion,
                "filiere": filiere,
                "faculte": faculte,
                "email": email,
                "telephone": telephone,
                "otp_verified": False,
                "device_locked": False,
                "device_label": device_label,
                "enrollment_status": "PENDING_OTP",
            }
            if supabase:
                supabase.table("students").insert(student_row).execute()
            else:
                conn = get_db_connection()
                cursor = conn.cursor()
                execute_sql(
                    cursor,
                    """INSERT INTO students (matricule, nom, postnom, prenom, sexe, parcours, promotion, filiere, faculte, email, telephone, otp_verified, device_locked, device_label, enrollment_status)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 0, 0, %s, 'PENDING_OTP')""",
                    (matricule, nom, postnom, prenom, sexe, parcours, promotion, filiere, faculte, email, telephone, device_label),
                )
                conn.commit()
                cursor.close()
                conn.close()

        # Génération & persistance du hash OTP (expire dans 5 min)
        otp_code = sec.generate_otp_code()
        otp_hash = sec.hash_otp(matricule, otp_code)
        expires_at = (datetime.now(timezone.utc) + timedelta(seconds=sec.OTP_TTL_SECONDS)).isoformat()
        otp_row = {
            "matricule": matricule,
            "channel": "email",
            "destination": email,
            "code_hash": otp_hash,
            "attempts": 0,
            "max_attempts": sec.OTP_MAX_ATTEMPTS,
            "expires_at": expires_at,
            "pending_device_hash": dev_hash,
            "request_ip": user_ip,
        }
        if supabase:
            supabase.table("otp_verifications").insert(otp_row).execute()
        else:
            conn = get_db_connection()
            cursor = conn.cursor()
            execute_sql(
                cursor,
                """INSERT INTO otp_verifications (matricule, channel, destination, code_hash, attempts, max_attempts, expires_at, pending_device_hash, request_ip)
                   VALUES (%s, %s, %s, %s, 0, %s, %s, %s, %s)""",
                (matricule, "email", email, otp_hash, sec.OTP_MAX_ATTEMPTS, expires_at, dev_hash, user_ip),
            )
            conn.commit()
            cursor.close()
            conn.close()

        email_ok, email_info = sec.send_otp_email(email, otp_code, matricule)

        # Message explicite si SMTP n'est pas encore configuré sur Render (sans jamais exposer le code OTP)
        response_msg = neutral_msg if email_ok else f"Enregistrement initié, mais l'email n'a pas pu être envoyé ({email_info}). Vérifiez la configuration SMTP sur Render."

        resp = make_response(jsonify({
            "status": "otp_sent",
            "message": response_msg,
            "email_sent": email_ok,
            "expires_in_seconds": sec.OTP_TTL_SECONDS,
        }), 200)
        sec.set_device_cookie(resp, signed_cookie, request)
        return resp
    except Exception as e:
        traceback.print_exc()
        return jsonify({"status": "error", "message": "Erreur lors de l'envoi du code. Vérifiez vos informations et la migration SQL."}), 500


@app.route('/api/enroll/verify', methods=['POST'])
def api_enroll_verify():
    """
    Vérifie le code OTP à 6 chiffres et verrouille définitivement
    la liaison 1 matricule = 1 téléphone (cookie HttpOnly Secure).
    """
    data = request.get_json(silent=True) or request.form or {}
    matricule = str(data.get('matricule', '')).strip()
    otp_code = str(data.get('otp_code', '')).strip()
    user_ip = request.headers.get('X-Forwarded-For', request.remote_addr or '').split(',')[0].strip()

    if sec.is_rate_limited(f"enroll_verify:{user_ip}:{matricule}", limit=10, window_seconds=300):
        return jsonify({"status": "error", "message": sec.STUDENT_FAILURE_MSG}), 429
    if len(matricule) != 10 or len(otp_code) != 6 or not otp_code.isdigit():
        return jsonify({"status": "error", "message": sec.STUDENT_FAILURE_MSG}), 400

    now_utc = datetime.now(timezone.utc)
    now_iso = now_utc.isoformat()

    try:
        otp_row = None
        backend = "local"
        if supabase:
            try:
                res = supabase.table("otp_verifications").select("*").eq("matricule", matricule).is_("consumed_at", "null").order("created_at", desc=True).limit(1).execute()
                if res.data:
                    otp_row = dict(res.data[0])
                    backend = "supabase"
            except Exception as e:
                print(f"V2 Supabase otp lookup error: {e}")

        if not otp_row:
            conn = get_db_connection()
            cursor = conn.cursor() if isinstance(conn, sqlite3.Connection) else conn.cursor(dictionary=True)
            execute_sql(cursor, "SELECT * FROM otp_verifications WHERE matricule = %s AND consumed_at IS NULL ORDER BY id DESC LIMIT 1", (matricule,))
            r = cursor.fetchone()
            cursor.close()
            conn.close()
            if r:
                otp_row = dict(r)
                backend = "local"

        if not otp_row:
            return jsonify({"status": "error", "message": sec.STUDENT_FAILURE_MSG}), 403

        exp = sec.parse_iso_utc(otp_row.get("expires_at"))
        attempts = int(otp_row.get("attempts") or 0)
        max_attempts = int(otp_row.get("max_attempts") or sec.OTP_MAX_ATTEMPTS)

        if attempts >= max_attempts or (exp and exp < now_utc):
            return jsonify({"status": "error", "message": sec.STUDENT_FAILURE_MSG}), 403

        if not sec.verify_otp_hash(matricule, otp_code, otp_row.get("code_hash", "")):
            new_attempts = attempts + 1
            if backend == "supabase" and supabase:
                supabase.table("otp_verifications").update({"attempts": new_attempts}).eq("id", otp_row["id"]).execute()
            else:
                conn = get_db_connection()
                cursor = conn.cursor()
                execute_sql(cursor, "UPDATE otp_verifications SET attempts=%s WHERE id=%s", (new_attempts, otp_row["id"]))
                conn.commit()
                cursor.close()
                conn.close()
            return jsonify({"status": "error", "message": sec.STUDENT_FAILURE_MSG}), 403

        # Récupération du cookie d'appareil signé
        raw_cookie = sec.verify_device_cookie(request.cookies.get(sec.DEVICE_COOKIE_NAME))
        pending_hash = otp_row.get("pending_device_hash") or ""
        if not raw_cookie or not hmac.compare_digest(sec.hash_device_token(raw_cookie), pending_hash):
            return jsonify({"status": "error", "message": sec.STUDENT_FAILURE_MSG}), 403

        if _v2_device_used_by_other(pending_hash, matricule):
            return jsonify({"status": "error", "message": sec.STUDENT_FAILURE_MSG}), 403

        # Consomme l'OTP et verrouille le couple matricule <-> téléphone
        if backend == "supabase" and supabase:
            supabase.table("otp_verifications").update({"consumed_at": now_iso}).eq("id", otp_row["id"]).execute()
            supabase.table("students").update({
                "otp_verified": True,
                "otp_verified_at": now_iso,
                "bound_device_hash": pending_hash,
                "device_bound_at": now_iso,
                "device_locked": True,
                "enrollment_status": "VERIFIED",
            }).eq("matricule", matricule).execute()
        else:
            conn = get_db_connection()
            cursor = conn.cursor()
            execute_sql(cursor, "UPDATE otp_verifications SET consumed_at=%s WHERE id=%s", (now_iso, otp_row["id"]))
            execute_sql(
                cursor,
                """UPDATE students SET otp_verified=1, otp_verified_at=%s, bound_device_hash=%s,
                   device_bound_at=%s, device_locked=1, enrollment_status='VERIFIED'
                   WHERE matricule=%s""",
                (now_iso, pending_hash, now_iso, matricule),
            )
            conn.commit()
            cursor.close()
            conn.close()

        signed_cookie = f"{raw_cookie}.{hmac.new(sec.SECRET_KEY.encode('utf-8'), raw_cookie.encode('utf-8'), sec.hashlib.sha256).hexdigest()}"
        resp = make_response(jsonify({
            "status": "success",
            "message": "Téléphone vérifié et lié à votre matricule.",
        }), 200)
        sec.set_device_cookie(resp, signed_cookie, request)
        return resp
    except Exception as e:
        traceback.print_exc()
        return jsonify({"status": "error", "message": sec.STUDENT_FAILURE_MSG}), 500


# --- QR DYNAMIQUE 15s (CONSOLE CP / PROFESSEUR) ---
def _can_manage_qr():
    return ('admin_logged_in' in session) or ('teacher_id' in session) or ('teacher_matricule' in session)


def _qr_manager_required(f):
    def wrapper(*args, **kwargs):
        if not _can_manage_qr():
            if request.path.startswith('/api/'):
                return jsonify({"error": "Authentication required"}), 401
            return redirect(url_for('admin_login'))
        return f(*args, **kwargs)
    wrapper.__name__ = f.__name__
    return wrapper


@app.route('/cp/qr/live')
@app.route('/cp/qr/live/<session_uid>')
@_qr_manager_required
def cp_qr_live(session_uid=None):
    return render_template(
        'cp_qr_live.html',
        session_uid=session_uid or '',
        require_dynamic_qr=sec.REQUIRE_DYNAMIC_QR,
        rotation_seconds=sec.QR_ROTATION_SECONDS,
    )


@app.route('/api/cp/qr/session/start', methods=['POST'])
@_qr_manager_required
def api_qr_session_start():
    body = request.get_json(silent=True) or {}
    label = str(body.get('label', 'Séance de cours')).strip()[:120] or 'Séance de cours'
    course_id = body.get('course_id')
    duration_hours = max(1, min(12, int(body.get('duration_hours', 4))))
    started_by = session.get('teacher_matricule') or session.get('teacher_name') or ADMIN_USERNAME

    sess_data = sec.create_qr_session_data(
        label=label,
        started_by=started_by,
        course_id=course_id,
        duration_hours=duration_hours,
    )
    try:
        if supabase:
            supabase.table("qr_sessions").insert(sess_data).execute()
        else:
            conn = get_db_connection()
            cursor = conn.cursor()
            execute_sql(
                cursor,
                """INSERT INTO qr_sessions (session_uid, course_id, label, hmac_secret, rotation_seconds, short_code, started_by, status, started_at, expires_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (
                    sess_data["session_uid"], sess_data["course_id"], sess_data["label"],
                    sess_data["hmac_secret"], sess_data["rotation_seconds"], sess_data["short_code"],
                    sess_data["started_by"], sess_data["status"], sess_data["started_at"], sess_data["expires_at"],
                ),
            )
            conn.commit()
            cursor.close()
            conn.close()
        return jsonify({
            "status": "success",
            "session_uid": sess_data["session_uid"],
            "label": sess_data["label"],
            "rotation_seconds": sess_data["rotation_seconds"],
            "short_code": sess_data["short_code"],
            "expires_at": sess_data["expires_at"],
        })
    except Exception as e:
        traceback.print_exc()
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route('/api/cp/qr/session/<session_uid>/current')
@_qr_manager_required
def api_qr_session_current(session_uid):
    qr_sess, _ = _v2_get_qr_session(session_uid)
    if not qr_sess or qr_sess.get("status") != "ACTIVE":
        return jsonify({"status": "error", "message": "Séance inactive ou introuvable"}), 404

    exp = sec.parse_iso_utc(qr_sess.get("expires_at"))
    if exp and exp < datetime.now(timezone.utc):
        return jsonify({"status": "error", "message": "Séance expirée"}), 410

    rot = int(qr_sess.get("rotation_seconds") or sec.QR_ROTATION_SECONDS)
    slot, expires_in_ms = sec.current_qr_slot(rot)
    sig = sec.compute_qr_signature(qr_sess.get("hmac_secret", ""), session_uid, slot)

    if PUBLIC_URL:
        base_url = PUBLIC_URL.rstrip('/')
        target_url = f"{base_url}/attendance?sid={session_uid}&sl={slot}&sg={sig}"
    else:
        is_https = os.environ.get('RENDER') or request.headers.get('X-Forwarded-Proto', '') == 'https'
        target_url = url_for('attendance', sid=session_uid, sl=slot, sg=sig, _external=True, **({'_scheme': 'https'} if is_https else {}))

    qr_data_url = sec.generate_qr_data_url(target_url, fill_color="#000080")
    return jsonify({
        "status": "success",
        "session_uid": session_uid,
        "label": qr_sess.get("label"),
        "slot": slot,
        "rotation_seconds": rot,
        "expires_in_ms": expires_in_ms,
        "short_code": qr_sess.get("short_code"),
        "qr_data_url": qr_data_url,
    })


@app.route('/api/cp/qr/session/<session_uid>/close', methods=['POST'])
@_qr_manager_required
def api_qr_session_close(session_uid):
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        if supabase:
            supabase.table("qr_sessions").update({"status": "CLOSED", "ended_at": now_iso}).eq("session_uid", session_uid).execute()
        else:
            conn = get_db_connection()
            cursor = conn.cursor()
            execute_sql(cursor, "UPDATE qr_sessions SET status='CLOSED', ended_at=%s WHERE session_uid=%s", (now_iso, session_uid))
            conn.commit()
            cursor.close()
            conn.close()
        return jsonify({"status": "success", "message": "Séance fermée"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


# --- AUDIT / ALERTES À VÉRIFIER (DÉCANAT & PROFESSEUR) ---
@app.route('/api/admin/audit')
@_qr_manager_required
def api_admin_audit():
    status_filter = (request.args.get('review_status') or '').strip().upper()
    code_filter = (request.args.get('refusal_code') or '').strip().upper()
    limit = max(10, min(200, int(request.args.get('limit', 100))))

    try:
        rows = []
        if supabase:
            try:
                q = supabase.table("attendance_attempts").select("*").order("timestamp", desc=True).limit(limit)
                if status_filter:
                    q = q.eq("review_status", status_filter)
                if code_filter:
                    q = q.eq("refusal_code", code_filter)
                res = q.execute()
                rows = res.data or []
            except Exception:
                res = supabase.table("attendance_attempts").select("*").order("timestamp", desc=True).limit(limit).execute()
                rows = res.data or []
        else:
            conn = get_db_connection()
            cursor = conn.cursor() if isinstance(conn, sqlite3.Connection) else conn.cursor(dictionary=True)
            sql = "SELECT * FROM attendance_attempts WHERE 1=1"
            params = []
            if status_filter:
                sql += " AND review_status = %s"
                params.append(status_filter)
            if code_filter:
                sql += " AND refusal_code = %s"
                params.append(code_filter)
            sql += " ORDER BY timestamp DESC LIMIT %s"
            params.append(limit)
            execute_sql(cursor, sql, tuple(params))
            rows = [dict(r) for r in cursor.fetchall()]
            cursor.close()
            conn.close()
        return jsonify({"attempts": rows, "codes": sec.AUDIT_CODES})
    except Exception as e:
        traceback.print_exc()
        return jsonify({"error": str(e)}), 500


@app.route('/api/admin/audit/<int:attempt_id>/review', methods=['POST'])
@_qr_manager_required
def api_admin_audit_review(attempt_id):
    body = request.get_json(silent=True) or {}
    decision = str(body.get('decision', '')).strip().upper()
    note = str(body.get('note', '')).strip()[:300]
    if decision not in ('CONFIRMED', 'REJECTED', 'TO_VERIFY'):
        return jsonify({"status": "error", "message": "Décision invalide"}), 400

    reviewer = session.get('teacher_matricule') or session.get('teacher_name') or ADMIN_USERNAME
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        if supabase:
            supabase.table("attendance_attempts").update({
                "review_status": decision,
                "reviewed_by": reviewer,
                "reviewed_at": now_iso,
                "review_note": note,
            }).eq("id", attempt_id).execute()
        else:
            conn = get_db_connection()
            cursor = conn.cursor()
            execute_sql(cursor, "UPDATE attendance_attempts SET review_status=%s, reviewed_by=%s, reviewed_at=%s, review_note=%s WHERE id=%s", (decision, reviewer, now_iso, note, attempt_id))
            conn.commit()
            cursor.close()
            conn.close()
        return jsonify({"status": "success", "decision": decision})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


# --- RÉINITIALISATION D'APPAREIL (DÉCANAT UNIQUEMENT + JOURNAL IMMUABLE) ---
@app.route('/api/admin/students/<path:matricule>/reset_device', methods=['POST'])
@login_required
def api_admin_reset_device(matricule):
    matricule = matricule.strip()
    body = request.get_json(silent=True) or {}
    reason = str(body.get('reason', '')).strip()
    if len(reason) < 10:
        return jsonify({"status": "error", "message": "Un motif détaillé (minimum 10 caractères) est obligatoire."}), 400

    admin_ip = request.headers.get('X-Forwarded-For', request.remote_addr or '').split(',')[0].strip()
    try:
        student, source = _v2_get_student(matricule)
        if not student:
            return jsonify({"status": "error", "message": "Étudiant introuvable"}), 404

        old_prefix = sec.device_hash_prefix(student.get("bound_device_hash"))
        old_label = student.get("device_label") or ""
        log_row = {
            "matricule": matricule,
            "old_device_hash_prefix": old_prefix,
            "old_device_label": old_label,
            "reason": reason,
            "reset_by": ADMIN_USERNAME,
            "admin_ip": admin_ip,
        }
        if source == "supabase" and supabase:
            supabase.table("device_reset_logs").insert(log_row).execute()
            supabase.table("students").update({
                "bound_device_hash": None,
                "device_bound_at": None,
                "device_locked": False,
                "otp_verified": False,
                "enrollment_status": "PENDING_OTP",
            }).eq("matricule", matricule).execute()
        else:
            conn = get_db_connection()
            cursor = conn.cursor()
            execute_sql(
                cursor,
                "INSERT INTO device_reset_logs (matricule, old_device_hash_prefix, old_device_label, reason, reset_by, admin_ip) VALUES (%s, %s, %s, %s, %s, %s)",
                (matricule, old_prefix, old_label, reason, ADMIN_USERNAME, admin_ip),
            )
            execute_sql(
                cursor,
                "UPDATE students SET bound_device_hash=NULL, device_bound_at=NULL, device_locked=0, otp_verified=0, enrollment_status='PENDING_OTP' WHERE matricule=%s",
                (matricule,),
            )
            conn.commit()
            cursor.close()
            conn.close()

        return jsonify({"status": "success", "message": f"Appareil réinitialisé pour {matricule}. L'étudiant devra refaire la validation OTP."})
    except Exception as e:
        traceback.print_exc()
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route('/api/admin/device_reset_logs')
@login_required
def api_admin_device_reset_logs():
    try:
        if supabase:
            res = supabase.table("device_reset_logs").select("*").order("created_at", desc=True).limit(100).execute()
            return jsonify({"logs": res.data or []})
        conn = get_db_connection()
        cursor = conn.cursor() if isinstance(conn, sqlite3.Connection) else conn.cursor(dictionary=True)
        execute_sql(cursor, "SELECT * FROM device_reset_logs ORDER BY id DESC LIMIT 100")
        rows = [dict(r) for r in cursor.fetchall()]
        cursor.close()
        conn.close()
        return jsonify({"logs": rows})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# Lancement du serveur
if __name__ == '__main__':
    app.run(host='127.0.0.1', port=5000, debug=False, threaded=True)