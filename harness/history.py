from contextlib import closing, contextmanager
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from time import time
from uuid import uuid4


@contextmanager
def connect(directory):
    directory.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(directory / 'history.sqlite3', timeout=20)) as connection:
        connection.row_factory = sqlite3.Row
        with connection:
            connection.execute('''
                CREATE TABLE IF NOT EXISTS checks (
                    id TEXT PRIMARY KEY, pair TEXT NOT NULL, input BLOB NOT NULL,
                    started REAL NOT NULL, owner TEXT NOT NULL, result TEXT,
                    duplicates INTEGER NOT NULL DEFAULT 0
                )
            ''')
            connection.execute('''
                CREATE TABLE IF NOT EXISTS provider_events (
                    event_id INTEGER PRIMARY KEY, time REAL NOT NULL, pair TEXT NOT NULL,
                    result TEXT NOT NULL
                )
            ''')
            connection.execute('''
                CREATE TABLE IF NOT EXISTS check_retries (
                    retry_id INTEGER PRIMARY KEY, id TEXT NOT NULL, started REAL NOT NULL,
                    result TEXT NOT NULL
                )
            ''')
            connection.execute('''
                CREATE TABLE IF NOT EXISTS check_rejections (
                    id TEXT PRIMARY KEY, time REAL NOT NULL, reason TEXT NOT NULL
                )
            ''')
            connection.execute("""CREATE TABLE IF NOT EXISTS candidate_reviews (
                id TEXT PRIMARY KEY, status TEXT NOT NULL, reason TEXT NOT NULL)""")
            yield connection


def check_id(pair, data, settings):
    parts = [pair.id.encode(), data, pair.reference, pair.candidate,
             pair.statement.encode(), json.dumps(settings, sort_keys=True).encode()]
    return sha256(b''.join(sha256(part).digest() for part in parts)).hexdigest()


def reserve(directory, identifier, pair, data):
    owner = uuid4().hex
    now = time()
    with connect(directory) as connection:
        created = connection.execute(
            'INSERT OR IGNORE INTO checks(id, pair, input, started, owner) VALUES (?, ?, ?, ?, ?)',
            (identifier, pair, data, now, owner)).rowcount
        if created:
            return owner, None
        row = connection.execute('SELECT started, result FROM checks WHERE id = ?', (identifier,)).fetchone()
        previous = json.loads(row['result']) if row['result'] else None
        retry = previous is not None and (previous.get('infrastructure') is True or any(
            previous.get(role, {}).get('stderr') == 'Insufficient search time remaining'
            for role in ('reference', 'solution')))
        if retry or (previous is None and row['started'] < now - 120):
            if retry:
                connection.execute('INSERT INTO check_retries(id, started, result) VALUES (?, ?, ?)',
                                   (identifier, row['started'], row['result']))
            connection.execute('UPDATE checks SET owner = ?, started = ?, result = NULL WHERE id = ?',
                               (owner, now, identifier))
            return owner, None
        connection.execute('UPDATE checks SET duplicates = duplicates + 1 WHERE id = ?', (identifier,))
        return None, previous if previous is not None else {'id': identifier, 'pair': pair, 'verdict': 'running'}


def save(directory, identifier, owner, result, event=None):
    with connect(directory) as connection:
        saved = connection.execute('UPDATE checks SET result = ? WHERE id = ? AND owner = ?',
                           (json.dumps(result, ensure_ascii=False), identifier, owner)).rowcount
        if saved and event is not None and result['verdict'] == 'candidate':
            connection.execute("INSERT OR IGNORE INTO candidate_reviews VALUES (?, 'pending_review', '')",
                               (identifier,))
            payload = {**event, 'id': identifier, 'verdict': 'candidate', 'hypothesis': result['hypothesis']}
            connection.execute('INSERT INTO provider_events(time,pair,result) VALUES (?,?,?)',
                               (time(), result['pair'], json.dumps(payload, ensure_ascii=False)))


def record_decision(directory, identifier, status, reason):
    with connect(directory) as db:
        db.execute('INSERT OR REPLACE INTO candidate_reviews VALUES (?,?,?)', (identifier, status, reason))
        if status == 'rejected':
            db.execute('INSERT OR IGNORE INTO check_rejections VALUES (?,?,?)', (identifier, time(), reason))


def provider_event(directory, result):
    with connect(directory) as connection:
        connection.execute('INSERT INTO provider_events(time, pair, result) VALUES (?, ?, ?)',
                           (time(), result['pair'], json.dumps(result, ensure_ascii=False)))


def statistics(directory):
    with connect(directory) as connection:
        row = connection.execute('SELECT COUNT(*) AS tests, COALESCE(SUM(duplicates), 0) AS duplicates FROM checks').fetchone()
        return dict(row)


def reject(directory, identifier, reason):
    with connect(directory) as connection:
        connection.execute('INSERT OR IGNORE INTO check_rejections(id, time, reason) VALUES (?, ?, ?)',
                           (identifier, time(), reason))


def rejected_checks(directory, connection):
    rejected = {}
    if has_table(connection, 'check_rejections'):
        rejected.update(connection.execute('SELECT id, reason FROM check_rejections'))
    # Older versions wrote the decision only to the per-campaign database.
    for campaign in (directory / 'batch').glob('*.sqlite3'):
        uri = campaign.resolve().as_uri() + '?mode=ro'
        with closing(sqlite3.connect(uri, uri=True)) as db:
            if not has_table(db, 'attempts'):
                continue
            for result, in db.execute("SELECT result FROM attempts WHERE verdict = 'rejected'"):
                item = json.loads(result)
                if item.get('id'):
                    rejected.setdefault(item['id'], item.get('rejection_reason', 'Отклонён при проверке'))
    return rejected


def has_table(connection, name):
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


def events(directory):
    with connect(directory) as connection:
        checks = [dict(row) for row in connection.execute(
            'SELECT pair, id, started, result, duplicates FROM checks ORDER BY started, id')]
        failures = [dict(row) for row in connection.execute(
            'SELECT time, result FROM provider_events ORDER BY event_id')]
        retries = [dict(row) for row in connection.execute(
            'SELECT id, started, result FROM check_retries ORDER BY retry_id')]
        rejections = rejected_checks(directory, connection)
    for row in checks:
        row['result'] = json.loads(row['result']) if row['result'] else {'verdict': 'running'}
    for row in failures:
        row['result'] = json.loads(row['result'])
    for row in retries:
        row['result'] = json.loads(row['result'])
    return {'checks': checks, 'provider_events': failures, 'retries': retries, 'rejections': rejections}
