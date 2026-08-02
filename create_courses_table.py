import sqlite3
import os

db_path = os.path.join(os.path.dirname(__file__), '..', 'database.db')
db_path = os.path.abspath(db_path)
conn = sqlite3.connect(db_path)
cur = conn.cursor()
cur.execute('''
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
conn.commit()
cur.close()
conn.close()
print('courses table ensured in', db_path)
