"""Automatic submission of found counter-tests through the organizers' client.py
(repository root, or private/client.py).

Each submission is cumulative: one ZIP with the best confirmed live-Qwen candidate for
every pair found so far. Confirmation is the same as in ./run.sh bundle (auto_review),
and the ZIP is built by harness.bundle (history bytes, SHA-256 and the live Qwen event
are re-checked). A ZIP is sent only when its content differs from
the last successful submission and the minimum interval has passed.

    python3 -m harness.submit --archive private/problems.zip --state campaign            # send now
    python3 -m harness.submit --archive private/problems.zip --state campaign --dry-run  # build only
"""
import argparse
from contextlib import closing
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
import uuid
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

from . import auto_review, bundle, collect, history
from .pack import load_reviews


def default_client():
    # The official client is committed at the repository root; private/ is the older location.
    for path in (Path('client.py'), Path('private/client.py')):
        if path.is_file():
            return path
    return Path('client.py')


DEFAULT_INTERVAL = 60
CLIENT_TIMEOUT = 300


def output(**fields):
    print(json.dumps(fields, ensure_ascii=False), flush=True)


class Submitter:
    def __init__(self, archive, state, *, client=None, interval=DEFAULT_INTERVAL, dry_run=False):
        self.archive = Path(archive)
        self.state = Path(state)
        self.history = self.state / 'history.sqlite3'
        self.client = Path(client) if client else default_client()
        self.interval = interval
        self.dry_run = dry_run
        self.directory = self.state / 'submissions'
        if not dry_run and not self.client.is_file():
            raise ValueError(f'Не найден официальный клиент {self.client}')

    def _db(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.directory / 'submissions.sqlite3', timeout=20)
        db.execute('''CREATE TABLE IF NOT EXISTS submissions (
            id INTEGER PRIMARY KEY, time REAL NOT NULL, zip_sha256 TEXT NOT NULL,
            checks TEXT NOT NULL, status TEXT NOT NULL, detail TEXT NOT NULL)''')
        db.execute("""CREATE TABLE IF NOT EXISTS judge_results (
            submission_id TEXT PRIMARY KEY, result TEXT NOT NULL)""")
        return db

    def verdicts(self):
        with closing(self._db()) as db:
            return [json.loads(raw) for raw, in db.execute('SELECT result FROM judge_results')]

    def unresolved(self):
        with closing(self._db()) as db:
            done = {row[0] for row in db.execute('SELECT submission_id FROM judge_results')}
            rows = db.execute("SELECT detail, checks FROM submissions WHERE status='submitted'")
            pending = {}
            for detail, checks in rows:
                try:
                    identifier = json.loads(detail)['submission_id']
                except (KeyError, TypeError, ValueError):
                    continue
                if identifier and identifier not in done:
                    pending[identifier] = [identifier, dict(json.loads(checks)), 0]
            return list(pending.values())

    def resolve(self, identifier, answer):
        with closing(self._db()) as db, db:
            db.execute('INSERT OR REPLACE INTO judge_results VALUES (?,?)',
                       (identifier, json.dumps(answer, ensure_ascii=False)))

    def manifest(self):
        """Entries confirmed the same way as ./run.sh bundle, plus validated crash/timeout cases.

        auto_review recomputes the correct answer independently. It cannot judge a run where
        the solution crashed or exceeded the CPU limit, so such a candidate is accepted when the
        statement's validator admitted the input and the reference finished normally.
        """
        if not self.history.is_file():
            return []
        reviews = {}
        for path in sorted(self.state.glob('review-*.json')):
            reviews.update((item['id'], item) for item in load_reviews(path) if item.get('confirmed') is True)
        if (self.state / 'review.json').is_file():
            reviews.update((item['id'], item) for item in load_reviews(self.state / 'review.json'))

        def decide(pair, data, result):
            decision = auto_review.review(pair, data, result)
            status = result.get('solution', {}).get('status')
            if (decision is None and result.get('input_status') == 'validated'
                    and result.get('reference', {}).get('status') == 'ok'
                    and status in ('runtime_error', 'cpu_timeout', 'memory_limit')):
                return auto_review.Review(True, f'Эталон завершился, решение получило {status}.',
                                          'Вход прошёл валидатор условия.')
            return decision

        rejections = {}
        manifest = collect.collect(self.archive, self.history, reviews,
                                   review_candidate=decide, rejections=rejections)
        for identifier, (_, reason) in rejections.items():
            history.reject(self.state, identifier, reason)
        return [{key: item[key] for key in ('pair', 'id', 'sha256', 'origin', 'confirmed', 'validity', 'failure')}
                for item in manifest['checks'] if item['confirmed'] is True]

    def _last(self, db):
        return db.execute("SELECT time, checks FROM submissions WHERE status='submitted' "
                          'ORDER BY id DESC LIMIT 1').fetchone()

    def fit_cumulative(self, entries, last):
        """Preserve previous pair coverage; measure the exact standalone ZIP member overhead."""
        uri = self.history.resolve().as_uri() + '?mode=ro'
        with closing(sqlite3.connect(uri, uri=True)) as db:
            raw_sizes = [db.execute('SELECT length(input) FROM checks WHERE id=?',
                                    (entry['id'],)).fetchone()[0] for entry in entries]
            # zlib's worst-case output plus local/central headers for a short numeric pair ID.
            if 22 + sum(n + n // 1000 + 150 + 2 * len(e['pair'])
                        for n, e in zip(raw_sizes, entries)) <= bundle.MAX_UPLOAD_BYTES:
                return entries
            previous = dict(json.loads(last[1])) if last else {}
            weights = []
            for entry in entries:
                data, = db.execute('SELECT input FROM checks WHERE id=?', (entry['id'],)).fetchone()
                stream = io.BytesIO()
                with ZipFile(stream, 'w') as z:
                    z.writestr(ZipInfo(entry['pair'] + '.in'), data, compress_type=ZIP_DEFLATED)
                weights.append((entry['pair'] not in previous, stream.tell() - 22, entry))
        selected, size = [], 22
        for fresh, weight, entry in sorted(weights, key=lambda item: (item[0], item[1], item[2]['pair'])):
            if size + weight <= bundle.MAX_UPLOAD_BYTES:
                selected.append(entry)
                size += weight
            elif not fresh:
                raise ValueError(f"Накопительный ZIP превышает лимит при добавлении прежней пары {entry['pair']}")
            else:
                self.omitted.append(entry['pair'])
        return selected

    def pending(self):
        """(entries, reason) — entries is None when there is nothing new to send."""
        self.omitted = []
        entries = self.manifest()
        if not entries:
            return None, 'no_candidates'
        with closing(self._db()) as db:
            last = self._last(db)
        entries = self.fit_cumulative(entries, last)
        if not entries:
            raise ValueError('В лимит ZIP не помещаются пары: ' + ', '.join(self.omitted))
        checks = json.dumps(sorted((e['pair'], e['id']) for e in entries))
        if last is not None and last[1] == checks:
            return None, 'already_submitted'
        return entries, checks

    def wait_seconds(self):
        # The interval also applies after a failed attempt, so a broken client is not hammered.
        with closing(self._db()) as db:
            last = db.execute('SELECT MAX(time) FROM submissions').fetchone()[0]
        return 0.0 if last is None else max(0.0, last + self.interval - time.time())

    def submit(self, *, wait=False):
        entries, checks = self.pending()
        if entries is None:
            return {'status': 'skipped', 'reason': checks, 'omitted': self.omitted}
        delay = self.wait_seconds()
        if delay > 0 and not self.dry_run:
            if not wait:
                return {'status': 'deferred', 'reason': 'interval', 'seconds': round(delay)}
            time.sleep(delay)
        manifest = {'format': 'harness-review-v1', 'checks': entries}
        (self.directory / 'auto-manifest.json').write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
        digest = hashlib.sha256(checks.encode()).hexdigest()[:16]
        archive = self.directory / f'submission-{digest}.zip'
        count, size = bundle.write_bundle(manifest, self.history, archive)
        zip_sha = hashlib.sha256(archive.read_bytes()).hexdigest()
        pairs = [e['pair'] for e in entries]
        if self.dry_run:
            return {'status': 'dry_run', 'zip': str(archive), 'pairs': pairs, 'bytes': size}
        try:
            # Same ZIP -> same Idempotency-Key, so a retried upload is not counted twice.
            command = [sys.executable, str(self.client.resolve()), 'submit', str(archive.resolve()),
                       '--key', str(uuid.UUID(zip_sha[:32]))]
            child = subprocess.run(command,
                                   cwd=self.client.resolve().parent, capture_output=True, text=True,
                                   timeout=CLIENT_TIMEOUT)
            status = 'submitted' if child.returncode == 0 else 'client_error'
            detail = (child.stdout if status == 'submitted' else child.stdout[-2000:] + child.stderr[-2000:]).strip()
        except (OSError, subprocess.TimeoutExpired) as error:
            status, detail = 'client_error', f'{type(error).__name__}: {error}'
        with closing(self._db()) as db, db:
            db.execute('INSERT INTO submissions(time, zip_sha256, checks, status, detail) VALUES (?,?,?,?,?)',
                       (time.time(), zip_sha, checks, status, detail))
        submission_id = ''
        try:
            submission_id = json.loads(child.stdout).get('submission_id', '') if status == 'submitted' else ''
        except (ValueError, AttributeError, NameError):
            pass
        return {'status': status, 'zip': str(archive), 'pairs': pairs, 'bytes': size, 'client': detail[-500:],
                'ids': {e['pair']: e['id'] for e in entries}, 'submission_id': submission_id, 'omitted': self.omitted}


def add_arguments(parser, prefix=''):
    parser.add_argument(f'--{prefix}client', type=Path,
                        default=Path(os.environ['HACK_CLIENT']) if os.environ.get('HACK_CLIENT') else None,
                        help='official client.py (default: HACK_CLIENT, ./client.py, private/client.py)')
    parser.add_argument(f'--{prefix}submit-interval', type=float, default=DEFAULT_INTERVAL,
                        help='minimum seconds between submissions')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--archive', type=Path, required=True)
    parser.add_argument('--state', type=Path, default=Path(os.environ.get('HACK_STATE', '.harness')))
    parser.add_argument('--dry-run', action='store_true', help='build the ZIP without sending it')
    parser.add_argument('--wait', action='store_true', help='wait for the interval instead of deferring')
    add_arguments(parser)
    args = parser.parse_args(argv)
    try:
        submitter = Submitter(args.archive, args.state, client=args.client, interval=args.submit_interval,
                              dry_run=args.dry_run)
        result = submitter.submit(wait=args.wait)
    except (OSError, ValueError, sqlite3.Error) as error:
        output(status='error', reason=str(error))
        return 1
    output(**result)
    return 0 if result['status'] != 'client_error' else 1


if __name__ == '__main__':
    sys.exit(main())
