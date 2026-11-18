import glob, os, sqlite3
from datetime import datetime, timezone

files = glob.glob('reports/2026-11-17/*_summary.md')
tickers = [os.path.basename(f).split('_')[0] for f in files]
print('Tickers with _summary.md:', sorted(tickers))

conn = sqlite3.connect('data/research_watch.db')
c = conn.cursor()
updated_count = 0
for t in tickers:
    c.execute('SELECT job_id, stage, status, stage_detail FROM active_research_jobs WHERE ticker = ? AND target_date = "2026-11-17" ORDER BY rowid DESC LIMIT 1', (t,))
    row = c.fetchone()
    print(f'{t}: {row}')
    if row:
        job_id, stage, status, stage_detail = row
        if stage_detail and 'skipped by triage gate' in stage_detail:
            print(f'  -> Updating {t} ({job_id}) to stage=DONE, stage_detail=Deep Research Completed')
            c.execute('UPDATE active_research_jobs SET stage = "DONE", status = "COMPLETED", stage_detail = "Deep Research Completed" WHERE job_id = ?', (job_id,))
            updated_count += 1
    else:
        # Insert a completed record so the UI knows DR is done!
        jid = f"job_20261117_{t}_completed"
        now_iso = datetime.now(timezone.utc).isoformat()
        c.execute('''
            INSERT INTO active_research_jobs (job_id, ticker, mode, stage, status, started_at, completed_at, target_date, stage_detail, tier)
            VALUES (?, ?, 'full', 'DONE', 'COMPLETED', ?, ?, '2026-11-17', 'Deep Research Completed', 'MID')
        ''', (jid, t, now_iso, now_iso))
        updated_count += 1

conn.commit()
print(f'Updated {updated_count} jobs.')
