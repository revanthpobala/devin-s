import sqlite3

conn = sqlite3.connect("data/research_watch.db")
c = conn.cursor()
c.execute("""
    SELECT job_id, ticker, stage, status, stage_detail, completed_at 
    FROM active_research_jobs 
    WHERE ticker IN ('ALNY', 'BKR', 'BWA', 'BROS', 'VICR', 'AXSM', 'SPXC', 'ORCL', 'SNEX', 'CAT')
    ORDER BY rowid DESC
""")
for r in c.fetchall():
    print(r)
