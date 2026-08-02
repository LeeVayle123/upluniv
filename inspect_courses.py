import sqlite3
import json
import os

db_path = os.path.join(os.path.dirname(__file__), '..', 'database.db')
db_path = os.path.abspath(db_path)
try:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute('SELECT * FROM courses')
    rows = cur.fetchall()
    print(json.dumps([dict(r) for r in rows], ensure_ascii=False, indent=2))
    cur.close()
    conn.close()
except Exception as e:
    print('ERROR:', e)
