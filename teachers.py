import sqlite3
import traceback
from flask import Blueprint, render_template, request, redirect, url_for, session, jsonify, flash
import os

teachers_bp = Blueprint('teachers', __name__, template_folder='templates')

def get_db():
    from app import host, user, password, database, execute_sql, supabase
    if os.environ.get('RENDER') or not host:
        conn = sqlite3.connect('database.db')
        conn.row_factory = sqlite3.Row
        return conn, 'sqlite'
    try:
        import mysql.connector
        conn = mysql.connector.connect(
            host=host,
            user=user,
            password=password,
            database=database
        )
        return conn, 'mysql'
    except Exception as err:
        print("MySQL serveur inaccessible, utilisation automatique de SQLite local:", err)
        conn = sqlite3.connect('database.db')
        conn.row_factory = sqlite3.Row
        return conn, 'sqlite'

def teacher_login_required(f):
    def wrapper(*args, **kwargs):
        if 'teacher_logged_in' not in session:
            if request.path.startswith('/api/'):
                return jsonify({'error': 'Authentification enseignant requise'}), 401
            return redirect(url_for('teachers.teacher_login'))
        return f(*args, **kwargs)
    wrapper.__name__ = f.__name__
    return wrapper

# --- INSCRIPTION ENSEIGNANT ---
@teachers_bp.route('/teacher/register', methods=['GET', 'POST'])
def teacher_register():
    if 'teacher_logged_in' in session:
        return redirect(url_for('teachers.teacher_dashboard'))

    error = None
    success = None

    if request.method == 'POST':
        matricule = request.form.get('matricule', '').strip()
        nom = request.form.get('nom', '').strip()
        postnom = request.form.get('postnom', '').strip()
        prenom = request.form.get('prenom', '').strip()
        email = request.form.get('email', '').strip()
        telephone = request.form.get('telephone', '').strip()
        password = request.form.get('password', '').strip()

        if not matricule or not nom or not postnom or not prenom or not password:
            error = "Veuillez remplir tous les champs obligatoires (Matricule, Nom, Postnom, Prénom, Mot de passe)."
        else:
            try:
                from app import supabase
                registered = False

                if supabase:
                    try:
                        data = {
                            "matricule": matricule,
                            "nom": nom,
                            "postnom": postnom,
                            "prenom": prenom,
                            "email": email,
                            "telephone": telephone,
                            "password": password
                        }
                        supabase.table("teachers").insert(data).execute()
                        registered = True
                    except Exception as se:
                        print("Supabase error (teacher register), fallback sur local:", se)

                if not registered:
                    try:
                        conn, db_type = get_db()
                    except Exception as db_err:
                        print("Échec de connexion BD (MySQL inaccessible), bascule sur SQLite locale...")
                        conn = sqlite3.connect('database.db')
                        conn.row_factory = sqlite3.Row
                        db_type = 'sqlite'
                        
                    cursor = conn.cursor()
                    q = "INSERT INTO teachers (matricule, nom, postnom, prenom, email, telephone, password) VALUES (%s, %s, %s, %s, %s, %s, %s)"
                    if db_type == 'sqlite':
                        q = q.replace('%s', '?')
                    cursor.execute(q, (matricule, nom, postnom, prenom, email, telephone, password))
                    conn.commit()
                    cursor.close()
                    conn.close()

                flash("Compte enseignant créé avec succès ! Connectez-vous ci-dessous.", "success")
                return redirect(url_for('teachers.teacher_login'))

            except Exception as e:
                traceback.print_exc()
                err_msg = str(e)
                if "2003" in err_msg or "Can't connect to MySQL" in err_msg:
                    error = "Impossible de se connecter à la base MySQL locale (MySQL Server n'est pas démarré sur la machine)."
                elif "UNIQUE" in err_msg or "Duplicate" in err_msg:
                    error = f"Le matricule '{matricule}' est déjà utilisé par un autre enseignant."
                else:
                    error = f"Erreur lors de l'enregistrement : {err_msg}"

    return render_template('teacher_register.html', error=error, success=success)


# --- CONNEXION ENSEIGNANT (MATRICULE + MOT DE PASSE) ---
@teachers_bp.route('/teacher/login', methods=['GET', 'POST'])
def teacher_login():
    if 'teacher_logged_in' in session:
        return redirect(url_for('teachers.teacher_dashboard'))
        
    error = None
    if request.method == 'POST':
        matricule = request.form.get('matricule', '').strip()
        password = request.form.get('password', '').strip()
        
        if not matricule or not password:
            error = "Veuillez saisir votre matricule et votre mot de passe."
        else:
            teacher_found = None
            try:
                from app import supabase
                if supabase:
                    try:
                        res = supabase.table("teachers").select("*").eq("matricule", matricule).eq("password", password).execute()
                        if res.data:
                            teacher_found = res.data[0]
                    except Exception:
                        pass

                if not teacher_found:
                    conn, db_type = get_db()
                    cursor = conn.cursor()
                    q = "SELECT * FROM teachers WHERE matricule = %s AND password = %s"
                    if db_type == 'sqlite': q = q.replace('%s', '?')
                    cursor.execute(q, (matricule, password))
                    if db_type == 'sqlite':
                        row = cursor.fetchone()
                        if row: teacher_found = dict(row)
                    else:
                        row = cursor.fetchone()
                        if row:
                            cols = [c[0] for c in cursor.description]
                            teacher_found = dict(zip(cols, row))
                    cursor.close()
                    conn.close()

                # Fallback démo par défaut si la table est encore vide
                if not teacher_found and matricule == "PROF1001" and password == "Prof123#":
                    teacher_found = {"matricule": "PROF1001", "nom": "Professeur", "postnom": "UPL", "prenom": "Enseignant"}

                if teacher_found:
                    session['teacher_logged_in'] = True
                    session['teacher_matricule'] = teacher_found.get('matricule')
                    session['teacher_name'] = f"{teacher_found.get('nom', '')} {teacher_found.get('postnom', '')}".strip()
                    return redirect(url_for('teachers.teacher_dashboard'))
                else:
                    error = "Matricule ou mot de passe incorrect."

            except Exception as e:
                traceback.print_exc()
                error = f"Erreur de connexion : {str(e)}"

    return render_template('teacher_login.html', error=error)

@teachers_bp.route('/teacher/logout')
def teacher_logout():
    session.pop('teacher_logged_in', None)
    session.pop('teacher_name', None)
    session.pop('teacher_matricule', None)
    return redirect(url_for('teachers.teacher_login'))

@teachers_bp.route('/teacher/dashboard')
@teacher_login_required
def teacher_dashboard():
    teacher_name = session.get('teacher_name', 'Enseignant')
    teacher_matricule = session.get('teacher_matricule', '')
    courses = []
    auditoriums = []
    
    total_courses_count = 0
    total_hours_count = 0
    active_sessions_count = 0
    completed_sessions_count = 0

    # Valeurs par défaut (sécurise le rendu si une exception survient)
    total_sessions_total = 0
    active_sessions_total = 0
    completed_sessions_total = 0

    chart_labels = ['Jan', 'Fév', 'Mar', 'Avr', 'Mai', 'Juin', 'Juil', 'Août', 'Sep']
    chart_active_sessions = [0] * 9
    chart_completed_sessions = [0] * 9
    chart_new_courses = [0] * 9

    donut_faculty_labels = ['Autres', '—', '—']
    donut_faculty_values = [0, 0, 0]
    donut_faculty_colors = ['#000080', '#000040', '#ff0000']

    top_course_progress = [
        {'course_name': '—', 'percent': 0},
        {'course_name': '—', 'percent': 0},
        {'course_name': '—', 'percent': 0},
    ]

    try:
        from app import supabase
        # On limite l'affichage aux cours appartenant à l'enseignant connecté
        if supabase:
            # Récupération depuis Supabase
            try:
                if teacher_matricule:
                    res_c = supabase.table("courses").select("*").eq("teacher_username", teacher_matricule).order("created_at", desc=True).execute()
                else:
                    res_c = supabase.table("courses").select("*").order("created_at", desc=True).execute()
                courses = res_c.data or []
            except Exception:
                courses = []

            # Auditoriums depuis Supabase
            try:
                res_a = supabase.table("auditoriums").select("*").execute()
                auditoriums = res_a.data or []
            except Exception:
                auditoriums = []

            # Si Supabase ne retourne rien, fallback local
            if not courses:
                try:
                    conn, db_type = get_db()
                    cursor = conn.cursor()
                    if teacher_matricule:
                        q = "SELECT * FROM courses WHERE teacher_username = %s ORDER BY created_at DESC"
                        if db_type == 'sqlite': q = q.replace('%s', '?')
                        cursor.execute(q, (teacher_matricule,))
                    else:
                        cursor.execute("SELECT * FROM courses ORDER BY created_at DESC")

                    if db_type == 'sqlite':
                        courses = [dict(row) for row in cursor.fetchall()]
                    else:
                        columns = [col[0] for col in cursor.description]
                        courses = [dict(zip(columns, row)) for row in cursor.fetchall()]

                    cursor.execute("SELECT * FROM auditoriums ORDER BY nom ASC")
                    if db_type == 'sqlite':
                        auditoriums = [dict(row) for row in cursor.fetchall()]
                    else:
                        columns = [col[0] for col in cursor.description]
                        auditoriums = [dict(zip(columns, row)) for row in cursor.fetchall()]

                    cursor.close()
                    conn.close()
                except Exception:
                    pass
        else:
            # Pas de Supabase, lecture locale
            conn, db_type = get_db()
            cursor = conn.cursor()
            if teacher_matricule:
                q = "SELECT * FROM courses WHERE teacher_username = %s ORDER BY created_at DESC"
                if db_type == 'sqlite': q = q.replace('%s', '?')
                cursor.execute(q, (teacher_matricule,))
            else:
                cursor.execute("SELECT * FROM courses ORDER BY created_at DESC")

            if db_type == 'sqlite':
                courses = [dict(row) for row in cursor.fetchall()]
            else:
                columns = [col[0] for col in cursor.description]
                courses = [dict(zip(columns, row)) for row in cursor.fetchall()]

            cursor.execute("SELECT * FROM auditoriums ORDER BY nom ASC")
            if db_type == 'sqlite':
                auditoriums = [dict(row) for row in cursor.fetchall()]
            else:
                columns = [col[0] for col in cursor.description]
                auditoriums = [dict(zip(columns, row)) for row in cursor.fetchall()]

            cursor.close()
            conn.close()
        

        # Calcul des métriques statistiques du dashboard
        total_courses_count = len(courses)

        total_sessions_total = 0
        active_sessions_total = 0
        completed_sessions_total = 0

        for c in courses:
            # Totaux “logiques” (séances réellement enregistrées)
            tot_sess_raw = c.get('total_sessions') or 0
            curr_sess_raw = c.get('current_session') or 0
            try:
                tot_sess = int(tot_sess_raw)
            except Exception:
                tot_sess = 0
            try:
                curr_sess = int(curr_sess_raw)
            except Exception:
                curr_sess = 0

            tot_sess = max(tot_sess, 0)
            curr_sess = max(curr_sess, 0)

            total_sessions_total += tot_sess
            active_sessions_total += curr_sess
            completed_sessions_total += max(tot_sess - curr_sess, 0)

            # Estimation “heures” (2h par séance) — garde un fallback de 1
            tot_sess_for_hours = tot_sess if tot_sess > 0 else 1
            total_hours_count += (tot_sess_for_hours * 2)

            # Compteurs de progression (par cours)
            if curr_sess > 0 and curr_sess < tot_sess:
                active_sessions_count += 1
            elif curr_sess >= tot_sess and tot_sess > 0:
                completed_sessions_count += 1

        # --- Séries pour le graphique (9 derniers mois) ---
        from datetime import datetime
        from collections import Counter

        fr_months = ['Jan', 'Fév', 'Mar', 'Avr', 'Mai', 'Juin', 'Juil', 'Août', 'Sep', 'Oct', 'Nov', 'Déc']
        now = datetime.now()

        chart_labels = []
        chart_month_keys = []
        for i in range(8, -1, -1):
            idx = (now.year * 12 + (now.month - 1)) - i
            year = idx // 12
            month = idx % 12 + 1
            chart_month_keys.append(f"{year}-{month:02d}")
            chart_labels.append(fr_months[month - 1])

        chart_active_sessions = [0] * len(chart_month_keys)
        chart_completed_sessions = [0] * len(chart_month_keys)
        chart_new_courses = [0] * len(chart_month_keys)

        key_to_index = {k: i for i, k in enumerate(chart_month_keys)}

        def parse_created_at(val):
            if not val:
                return None
            if isinstance(val, datetime):
                return val
            if isinstance(val, str):
                try:
                    return datetime.fromisoformat(val.replace('Z', '+00:00'))
                except Exception:
                    try:
                        return datetime.strptime(val.split('.')[0], '%Y-%m-%d %H:%M:%S')
                    except Exception:
                        return None
            return None

        for c in courses:
            created_dt = parse_created_at(c.get('created_at'))
            if not created_dt:
                continue
            k = f"{created_dt.year}-{created_dt.month:02d}"
            if k not in key_to_index:
                continue
            i = key_to_index[k]

            tot_sess = c.get('total_sessions') or 0
            curr_sess = c.get('current_session') or 0
            try:
                tot_sess = int(tot_sess)
            except Exception:
                tot_sess = 0
            try:
                curr_sess = int(curr_sess)
            except Exception:
                curr_sess = 0

            tot_sess = max(tot_sess, 0)
            curr_sess = max(curr_sess, 0)

            chart_active_sessions[i] += curr_sess
            chart_completed_sessions[i] += max(tot_sess - curr_sess, 0)
            chart_new_courses[i] += 1

        # --- Donut: répartition des cours par faculté (top 3) ---
        fac_counts = Counter()
        for c in courses:
            fac = (c.get('faculte') or '').strip()
            if fac:
                fac_counts[fac] += 1

        top_fac = fac_counts.most_common(3)
        palette = ['#000080', '#000040', '#ff0000']
        donut_faculty_labels = []
        donut_faculty_values = []
        donut_faculty_colors = palette

        for i in range(3):
            if i < len(top_fac):
                label, value = top_fac[i]
            else:
                label, value = ('Autres', 0) if i == 0 else ('—', 0)
            donut_faculty_labels.append(label)
            donut_faculty_values.append(value)

        # --- Progress bars: top 3 cours les plus “avancés” ---
        progress_items = []
        for c in courses:
            course_name = (c.get('course_name') or 'Cours').strip() or 'Cours'
            tot_sess = c.get('total_sessions') or 0
            curr_sess = c.get('current_session') or 0
            try:
                tot_sess = int(tot_sess)
            except Exception:
                tot_sess = 0
            try:
                curr_sess = int(curr_sess)
            except Exception:
                curr_sess = 0

            tot_sess = max(tot_sess, 0)
            curr_sess = max(curr_sess, 0)

            percent = 0
            if tot_sess > 0:
                percent = round((curr_sess / tot_sess) * 100)
            percent = max(0, min(100, percent))

            progress_items.append({
                'course_name': course_name,
                'percent': percent
            })

        progress_items.sort(key=lambda x: x['percent'], reverse=True)
        top_course_progress = progress_items[:3]
        while len(top_course_progress) < 3:
            top_course_progress.append({'course_name': '—', 'percent': 0})

    except Exception as e:
        traceback.print_exc()
        
    return render_template('teacher_dashboard.html', 
                           teacher_name=teacher_name, 
                           teacher_matricule=teacher_matricule,
                           courses=courses, 
                           auditoriums=auditoriums,
                           total_courses_count=total_courses_count,
                           total_hours_count=total_hours_count,
                           active_sessions_count=active_sessions_count,
                           completed_sessions_count=completed_sessions_count,
                           total_sessions_total=total_sessions_total,
                           active_sessions_total=active_sessions_total,
                           completed_sessions_total=completed_sessions_total,
                           chart_labels=chart_labels,
                           chart_active_sessions=chart_active_sessions,
                           chart_completed_sessions=chart_completed_sessions,
                           chart_new_courses=chart_new_courses,
                           donut_faculty_labels=donut_faculty_labels,
                           donut_faculty_values=donut_faculty_values,
                           donut_faculty_colors=donut_faculty_colors,
                           top_course_progress=top_course_progress)

# Routes placeholder pour les liens futurs (À revoir)
@teachers_bp.route('/teacher/planning')
@teacher_login_required
def teacher_planning():
    # Récupère les cours de l'enseignant pour les afficher dans l'emploi du temps
    teacher_matricule = session.get('teacher_matricule', '')
    courses = []
    try:
        from app import supabase
        if supabase:
            try:
                if teacher_matricule:
                    res = supabase.table("courses").select("*").eq("teacher_username", teacher_matricule).order("created_at", desc=True).execute()
                else:
                    res = supabase.table("courses").select("*").order("created_at", desc=True).execute()
                courses = res.data or []
            except Exception:
                courses = []

            # Si Supabase ne contient pas encore de cours, on utilise la base locale
            if not courses:
                conn, db_type = get_db()
                cursor = conn.cursor()
                if teacher_matricule:
                    q = "SELECT * FROM courses WHERE teacher_username = %s ORDER BY created_at DESC"
                    if db_type == 'sqlite': q = q.replace('%s', '?')
                    cursor.execute(q, (teacher_matricule,))
                else:
                    cursor.execute("SELECT * FROM courses ORDER BY created_at DESC")

                if db_type == 'sqlite':
                    courses = [dict(row) for row in cursor.fetchall()]
                else:
                    columns = [col[0] for col in cursor.description]
                    courses = [dict(zip(columns, row)) for row in cursor.fetchall()]

                cursor.close()
                conn.close()
        else:
            conn, db_type = get_db()
            cursor = conn.cursor()
            if teacher_matricule:
                q = "SELECT * FROM courses WHERE teacher_username = %s ORDER BY created_at DESC"
                if db_type == 'sqlite': q = q.replace('%s', '?')
                cursor.execute(q, (teacher_matricule,))
            else:
                cursor.execute("SELECT * FROM courses ORDER BY created_at DESC")

            if db_type == 'sqlite':
                courses = [dict(row) for row in cursor.fetchall()]
            else:
                columns = [col[0] for col in cursor.description]
                courses = [dict(zip(columns, row)) for row in cursor.fetchall()]

            cursor.close()
            conn.close()
    except Exception:
        courses = []

    return render_template('teacher_placeholder.html', title="Emploi du temps / Planning", icon="fa-calendar-days", courses=courses)

@teachers_bp.route('/teacher/students-attendance')
@teacher_login_required
def teacher_students_attendance():
    return render_template('teacher_placeholder.html', title="Fiches d'émargement & Présences", icon="fa-user-check")

@teachers_bp.route('/teacher/evaluations')
@teacher_login_required
def teacher_evaluations():
    return render_template('teacher_placeholder.html', title="Évaluations & Examens", icon="fa-file-signature")

@teachers_bp.route('/teacher/reports')
@teacher_login_required
def teacher_reports():
    return render_template('teacher_placeholder.html', title="Rapports & Statistiques Académiques", icon="fa-chart-pie")


@teachers_bp.route('/teacher/course/add', methods=['GET', 'POST'])
@teacher_login_required
def add_course():
    if request.method == 'GET':
        return render_template('teacher_add_course.html')

    teacher_name = session.get('teacher_name', 'Enseignant UPL')
    teacher_matricule = session.get('teacher_matricule', '')
    course_name = request.form.get('course_name', '').strip()
    total_sessions = request.form.get('total_sessions', '1')
    faculte = request.form.get('faculte', '').strip()
    parcours = request.form.get('parcours', '').strip()
    filiere = request.form.get('filiere', '').strip()
    promotion = request.form.get('promotion', '').strip()
    auditorium_code = request.form.get('auditorium_code', '').strip()
    
    try:
        total_sessions = int(total_sessions)
    except ValueError:
        total_sessions = 1

    if not course_name or not faculte or not promotion:
        flash("Veuillez remplir tous les champs obligatoires du cours.", "error")
        return redirect(url_for('teachers.teacher_dashboard'))

    try:
        from app import supabase
        success_db = False
        if supabase:
            try:
                # Vérification d'unicité: même nom de cours pour la même promotion par le même enseignant
                existing = None
                try:
                    existing = supabase.table("courses").select("id").eq("course_name", course_name).eq("promotion", promotion).eq("teacher_username", teacher_matricule or teacher_name).execute()
                    if existing and existing.data:
                        flash("Un cours avec ce nom existe déjà pour cette promotion.", "error")
                        return redirect(url_for('teachers.teacher_planning'))
                except Exception:
                    # si la table n'existe pas ou erreur supabase, on laissera le fallback gérer
                    pass
                data = {
                    "teacher_username": teacher_matricule or teacher_name,
                    "teacher_name": teacher_name,
                    "course_name": course_name,
                    "total_sessions": total_sessions,
                    "current_session": 0,
                    "faculte": faculte,
                    "parcours": parcours,
                    "filiere": filiere,
                    "promotion": promotion,
                    "auditorium_code": auditorium_code,
                    "status": "ACTIVE"
                }
                supabase.table("courses").insert(data).execute()
                success_db = True
            except Exception as se:
                print("Supabase table 'courses' absente ou erreur, fallback sur base de données locale:", se)
                success_db = False
                
        if not success_db:
            conn, db_type = get_db()
            cursor = conn.cursor()
            # Vérification d'unicité en local
            try:
                q_check = "SELECT id FROM courses WHERE course_name = %s AND promotion = %s AND teacher_username = %s"
                if db_type == 'sqlite': q_check = q_check.replace('%s', '?')
                cursor.execute(q_check, (course_name, promotion, (teacher_matricule or teacher_name)))
                row = cursor.fetchone()
                if row:
                    flash("Un cours avec ce nom existe déjà pour cette promotion.", "error")
                    cursor.close()
                    conn.close()
                    return redirect(url_for('teachers.teacher_planning'))
            except Exception:
                pass
            query = """
                INSERT INTO courses (teacher_username, teacher_name, course_name, total_sessions, current_session, faculte, parcours, filiere, promotion, auditorium_code, status)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """
            if db_type == 'sqlite':
                query = query.replace('%s', '?')
            cursor.execute(query, (teacher_matricule or teacher_name, teacher_name, course_name, total_sessions, 0, faculte, parcours, filiere, promotion, auditorium_code, 'ACTIVE'))
            conn.commit()
            cursor.close()
            conn.close()
            
        flash(f"Le cours '{course_name}' a été créé avec succès !", "success")
    except Exception as e:
        traceback.print_exc()
        flash(f"Erreur lors de l'ajout du cours : {str(e)}", "error")
        
    return redirect(url_for('teachers.teacher_planning'))

@teachers_bp.route('/teacher/course/<int:course_id>/start_session', methods=['POST'])
@teacher_login_required
def start_session(course_id):
    try:
        from app import supabase
        if supabase:
            res = supabase.table("courses").select("*").eq("id", course_id).execute()
            course = res.data[0] if res.data else None
            if course:
                new_session = (course.get('current_session') or 0) + 1
                if new_session <= course.get('total_sessions', 1):
                    supabase.table("courses").update({
                        "current_session": new_session,
                        "status": "SESSION_IN_PROGRESS"
                    }).eq("id", course_id).execute()
                    
                    supabase.table("course_sessions").insert({
                        "course_id": course_id,
                        "session_number": new_session,
                        "status": "ACTIVE"
                    }).execute()
        else:
            conn, db_type = get_db()
            cursor = conn.cursor()
            q_get = "SELECT current_session, total_sessions FROM courses WHERE id = %s"
            if db_type == 'sqlite': q_get = q_get.replace('%s', '?')
            cursor.execute(q_get, (course_id,))
            row = cursor.fetchone()
            if row:
                curr, tot = (row[0] or 0), (row[1] or 1)
                new_session = curr + 1
                if new_session <= tot:
                    q_up = "UPDATE courses SET current_session = %s, status = 'SESSION_IN_PROGRESS' WHERE id = %s"
                    if db_type == 'sqlite': q_up = q_up.replace('%s', '?')
                    cursor.execute(q_up, (new_session, course_id))
                    
                    q_ins = "INSERT INTO course_sessions (course_id, session_number, status) VALUES (%s, %s, %s)"
                    if db_type == 'sqlite': q_ins = q_ins.replace('%s', '?')
                    cursor.execute(q_ins, (course_id, new_session, 'ACTIVE'))
                    
                    conn.commit()
            cursor.close()
            conn.close()
    except Exception as e:
        traceback.print_exc()

    return redirect(url_for('teachers.teacher_planning'))

# --- SUPPRESSION DE COURS ---
@teachers_bp.route('/teacher/course/<int:course_id>/delete', methods=['POST'])
@teacher_login_required
def delete_course(course_id):
    try:
        from app import supabase
        deleted = False
        if supabase:
            try:
                supabase.table("courses").delete().eq("id", course_id).execute()
                deleted = True
            except Exception:
                deleted = False
        if not deleted:
            conn, db_type = get_db()
            cursor = conn.cursor()
            q = "DELETE FROM courses WHERE id = %s"
            if db_type == 'sqlite': q = q.replace('%s', '?')
            cursor.execute(q, (course_id,))
            conn.commit()
            cursor.close()
            conn.close()

        flash("Le cours a été supprimé avec succès.", "success")
    except Exception as e:
        traceback.print_exc()
        flash(f"Erreur lors de la suppression : {str(e)}", "error")

    return redirect(url_for('teachers.teacher_planning'))

# --- MODIFICATION DE COURS ---
@teachers_bp.route('/teacher/course/<int:course_id>/edit', methods=['GET', 'POST'])
@teacher_login_required
def edit_course(course_id):
    if request.method == 'GET':
        course = None
        try:
            from app import supabase
            if supabase:
                try:
                    res = supabase.table("courses").select("*").eq("id", course_id).execute()
                    if res.data:
                        course = res.data[0]
                except Exception:
                    course = None

            if not course:
                conn, db_type = get_db()
                cursor = conn.cursor()
                q = "SELECT * FROM courses WHERE id = %s"
                if db_type == 'sqlite': q = q.replace('%s', '?')
                cursor.execute(q, (course_id,))
                row = cursor.fetchone()
                if row:
                    if db_type == 'sqlite':
                        course = dict(row)
                    else:
                        cols = [col[0] for col in cursor.description]
                        course = dict(zip(cols, row))
                cursor.close()
                conn.close()
        except Exception:
            course = None

        if not course:
            flash("Cours introuvable.", "error")
            return redirect(url_for('teachers.teacher_planning'))

        return render_template('teacher_edit_course.html', course=course)

    course_name = request.form.get('course_name', '').strip()
    total_sessions = request.form.get('total_sessions', '1')
    faculte = request.form.get('faculte', '').strip()
    parcours = request.form.get('parcours', '').strip()
    filiere = request.form.get('filiere', '').strip()
    promotion = request.form.get('promotion', '').strip()
    auditorium_code = request.form.get('auditorium_code', '').strip()
    try: total_sessions = int(total_sessions)
    except ValueError: total_sessions = 1

    try:
        from app import supabase
        updated = False
        if supabase:
            try:
                # Vérification d'unicité côté supabase (autre id avec même nom+promotion+teacher)
                try:
                    dup = supabase.table("courses").select("id").eq("course_name", course_name).eq("promotion", promotion).eq("teacher_username", session.get('teacher_matricule', '') or session.get('teacher_name', '')).neq("id", course_id).execute()
                    if dup and dup.data:
                        flash("Un autre cours avec ce nom existe déjà pour cette promotion.", "error")
                        return redirect(url_for('teachers.teacher_planning'))
                except Exception:
                    pass

                supabase.table("courses").update({
                    "course_name": course_name,
                    "total_sessions": total_sessions,
                    "faculte": faculte,
                    "parcours": parcours,
                    "filiere": filiere,
                    "promotion": promotion,
                    "auditorium_code": auditorium_code
                }).eq("id", course_id).execute()
                updated = True
            except Exception:
                updated = False

        if not updated:
            conn, db_type = get_db()
            cursor = conn.cursor()
            # Vérification d'unicité locale (exclure l'id courant)
            try:
                q_check = "SELECT id FROM courses WHERE course_name = %s AND promotion = %s AND teacher_username = %s AND id != %s"
                if db_type == 'sqlite': q_check = q_check.replace('%s', '?')
                cursor.execute(q_check, (course_name, promotion, session.get('teacher_matricule', '') or session.get('teacher_name', ''), course_id))
                if cursor.fetchone():
                    flash("Un autre cours avec ce nom existe déjà pour cette promotion.", "error")
                    cursor.close()
                    conn.close()
                    return redirect(url_for('teachers.teacher_planning'))
            except Exception:
                pass

            q = """
                UPDATE courses SET course_name = %s, total_sessions = %s, faculte = %s, parcours = %s, filiere = %s, promotion = %s, auditorium_code = %s
                WHERE id = %s
            """
            if db_type == 'sqlite': q = q.replace('%s', '?')
            cursor.execute(q, (course_name, total_sessions, faculte, parcours, filiere, promotion, auditorium_code, course_id))
            conn.commit()
            cursor.close()
            conn.close()

        flash("Le cours a été modifié avec succès.", "success")
    except Exception as e:
        traceback.print_exc()
        flash(f"Erreur lors de la modification : {str(e)}", "error")

    return redirect(url_for('teachers.teacher_planning'))
    

