import sqlite3, os

for db in ['data/thesis_ledger.db', 'data/agent_trades.db', 'data/alerts.db', 'data/trading_alerts.db', 'data/research_watch.db']:
    if not os.path.exists(db):
        continue
    try:
        conn = sqlite3.connect(db)
        c = conn.cursor()
        c.execute("SELECT name FROM sqlite_master WHERE type='table'")
        tables = [t[0] for t in c.fetchall()]
        print('=== ' + db + ' ===')
        for t in tables:
            c.execute('SELECT count(*) FROM ' + t)
            print(f'  {t}: {c.fetchone()[0]}')
            # If table is related to scores, trades, or forward log, print columns
            if any(k in t.lower() for k in ['score', 'trade', 'log', 'target', 'order', 'thesis']):
                c.execute(f"PRAGMA table_info({t})")
                cols = [col[1] for col in c.fetchall()]
                print(f'    cols: {cols[:8]}...')
    except Exception as e:
        print('Error ' + db + ': ' + str(e))
