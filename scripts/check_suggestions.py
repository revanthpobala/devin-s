import sqlite3

conn = sqlite3.connect('data/research_watch.db')
c = conn.cursor()

c.execute("SELECT ticker, date, reasons FROM rejected_plans ORDER BY id DESC LIMIT 25")
print("Recent rejected plans:")
for r in c.fetchall():
    print(r)

c.execute("""
    SELECT ticker, date, gate_reasons FROM suggestions 
    WHERE source = 'judge' AND gate_status = 'REJECTED_BY_GATE' 
    ORDER BY id DESC LIMIT 25
""")
print("\nRejected judge suggestions in suggestions table:")
for r in c.fetchall():
    print(r)
