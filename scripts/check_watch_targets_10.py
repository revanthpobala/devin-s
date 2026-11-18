import sqlite3

conn = sqlite3.connect("data/research_watch.db")
c = conn.cursor()
c.execute("""
    SELECT ticker, verdict, conviction, actionable, entry_type, entry_zone_low, entry_zone_high, tactical_stop, target_1, status
    FROM watch_targets
    WHERE ticker IN ('ALNY', 'BKR', 'BWA', 'BROS', 'VICR', 'AXSM', 'SPXC', 'ORCL', 'SNEX', 'CAT', 'QQQ')
    ORDER BY ticker ASC
""")
rows = c.fetchall()
print(f"Total watch_targets matching candidates: {len(rows)}")
for r in rows:
    print(r)
