# free signals: https://194-242-56-10.sslip.io/m/gh
"""Add a covering read index under the pipeline lock; never mutate quote rows."""
import argparse
import json
import sqlite3
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
from data.config import resolve_cache_dir
from data.pipeline_runtime import process_lock

INDEX = 'idx_daily_bar_adjust_date_code'


def optimize(database):
    database = Path(database)
    if not database.is_file():
        raise FileNotFoundError(database)
    with process_lock(BASE / 'data/logs/daily_pipeline.lock'):
        with sqlite3.connect(database.resolve().as_uri() + '?mode=rw', uri=True, timeout=30) as con:
            def authorize(action, table, column, database_name, trigger):
                if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE) and table not in ('sqlite_master', 'sqlite_stat1'):
                    return sqlite3.SQLITE_DENY
                if action in (sqlite3.SQLITE_DROP_TABLE, sqlite3.SQLITE_DROP_INDEX, sqlite3.SQLITE_ALTER_TABLE):
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK
            con.set_authorizer(authorize)
            existing = con.execute('SELECT 1 FROM sqlite_master WHERE type=\'index\' AND name=?', (INDEX,)).fetchone()
            con.execute('CREATE INDEX IF NOT EXISTS ' + INDEX + ' ON daily_bar(adjust,date,code)')
            plan = con.execute("EXPLAIN QUERY PLAN SELECT date FROM daily_bar WHERE adjust='qfq' AND date<=? "
                               "ORDER BY date DESC LIMIT 1", ('9999-12-31',)).fetchall()
    return {'status': 'already_present' if existing else 'created', 'index': INDEX,
            'quote_mutations': 'denied_by_sqlite_authorizer', 'query_plan': [row[3] for row in plan]}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', type=Path, default=resolve_cache_dir() / 'bars.db')
    args = parser.parse_args()
    print(json.dumps(optimize(args.database), ensure_ascii=False))
