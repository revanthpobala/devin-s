import sqlite3, os

for db_path in ['data/research_jobs.db', 'data/research_watch.db']:
    if not os.path.exists(db_path):
        continue
    conn = sqlite3.connect(db_path)
    c = conn.cursor()
    c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE '%job%'")
    tables = c.fetchall()
    for t in tables:
        tname = t[0]
        c.execute(f"SELECT * FROM {tname} ORDER BY rowid DESC LIMIT 10")
        rows = c.fetchall()
        c.execute(f"PRAGMA table_info({tname})")
        cols = [col[1] for col in c.fetchall()]
        print(f"=== {db_path} {tname} (cols: {cols}) ===")
        for r in rows:
            print(r)
