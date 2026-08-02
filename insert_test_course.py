import sqlite3
import os
import sys

db_path = os.path.join(os.path.dirname(__file__), '..', 'database.db')
db_path = os.path.abspath(db_path)

teacher = sys.argv[1] if len(sys.argv) > 1 else '2019021018'
course_name = sys.argv[2] if len(sys.argv) > 2 else 'Cours de Test'

conn = sqlite3.connect(db_path)
cur = conn.cursor()
q = '''INSERT INTO courses (teacher_username, teacher_name, course_name, total_sessions, current_session, faculte, parcours, filiere, promotion, auditorium_code, status)
       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)'''
cur.execute(q, (teacher, 'Enseignant Test', course_name, 10, 0, 'Informatique', '', '', '2024', '', 'ACTIVE'))
conn.commit()
print('Inserted course id', cur.lastrowid)
cur.close()
conn.close()
