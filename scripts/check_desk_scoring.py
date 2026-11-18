import sqlite3

conn = sqlite3.connect('data/research_watch.db')
c = conn.cursor()

c.execute("""
    SELECT count(*) FROM suggestions 
    WHERE scorer_version = 2 AND kind = 'NEW' AND r_net IS NOT NULL AND exit_date IS NOT NULL AND source = 'judge'
    AND setup_lane IN ('RR_SETUP', 'RR_SETUP_STRONG', 'CODE20', 'OVERSOLD', 'RSI2')
""")
print('Gated filter count (no date):', c.fetchone()[0])

c.execute("""
    SELECT count(*) FROM suggestions 
    WHERE scorer_version = 2 AND kind = 'NEW' AND r_net IS NOT NULL AND exit_date IS NOT NULL AND source = 'judge'
""")
print('Gated filter count without lane restriction:', c.fetchone()[0])

c.execute("""
    SELECT count(*) FROM suggestions 
    WHERE source = 'judge' AND r_net IS NOT NULL
""")
print('Judge with r_net NOT NULL:', c.fetchone()[0])

c.execute("""
    SELECT DISTINCT source, count(*) FROM suggestions WHERE exit_date IS NOT NULL AND r_net IS NOT NULL GROUP BY source
""")
for r in c.fetchall():
    print('source breakdown:', r)

c.execute("""
    SELECT DISTINCT setup_lane, count(*) FROM suggestions WHERE exit_date IS NOT NULL AND r_net IS NOT NULL GROUP BY setup_lane
""")
for r in c.fetchall():
    print('setup_lane breakdown:', r)

c.execute("""
    SELECT id, ticker, date, source, setup_lane, kind, scorer_version, fill_date, r_net, exit_reason 
    FROM suggestions WHERE source = 'judge' AND r_net IS NOT NULL
""")
for r in c.fetchall():
    print('Judge scored trade:', r)
