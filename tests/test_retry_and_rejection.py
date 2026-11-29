from contextlib import closing, redirect_stdout
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from harness import batch, history
from harness.__main__ import check
from harness.bundle import make_bundle
from harness.collect import collect
from harness.runner import Run, Sandbox, Unavailable
from harness.source import Archive, Pair


class RetryAndRejectionTests(unittest.TestCase):
    def test_same_input_retries_infrastructure_failure_and_preserves_it(self):
        pair = Pair('91-1', 'Synthetic fixture', b'first', 'py', b'second', 'py', 2, 256)
        with tempfile.TemporaryDirectory() as temp, patch('harness.runner.Sandbox') as sandbox:
            state = Path(temp)
            sandbox.side_effect = Unavailable('sandbox absent')
            first = check(pair, b'2\n', state, True, '')
            self.assertEqual(first['verdict'], 'inconclusive')
            self.assertTrue(first['infrastructure'])

            sandbox.side_effect = None
            sandbox.return_value.run.side_effect = [Run('ok', 1, b'4', b''), Run('ok', 1, b'3', b'')]
            retry = check(pair, b'2\n', state, True, '')
            duplicate = check(pair, b'2\n', state, True, '')
            self.assertEqual(retry['id'], first['id'])
            self.assertEqual(retry['verdict'], 'candidate')
            self.assertFalse(retry['duplicate'])
            self.assertTrue(duplicate['duplicate'])
            report = history.events(state)
            self.assertEqual(report['checks'][0]['result']['verdict'], 'candidate')
            self.assertEqual(report['retries'][0]['result']['reason'], first['reason'])
            self.assertEqual(report['retries'][0]['id'], first['id'])

    def test_collect_and_bundle_reject_new_and_legacy_batch_decisions(self):
        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp)
            archive_path = state / 'demo.zip'
            with ZipFile(archive_path, 'w') as archive:
                archive.writestr('91/statement.md', 'Synthetic fixture')
                archive.writestr('91/91-correct.py', 'print(4)')
                archive.writestr('91/91-1.py', 'print(3)')
            pair = Archive(archive_path).pair('91-1')
            database = state / 'history.sqlite3'
            rejected_old, rejected_new, next_check = [
                self.record_candidate(state, pair, data) for data in (b'2', b'22', b'222')
            ]
            batch_state = state / 'batch'
            batch_state.mkdir()
            campaign = batch_state / (batch.archive_digest(archive_path) + '-qwen.sqlite3')
            with closing(sqlite3.connect(campaign)) as db, db:
                db.execute("""CREATE TABLE attempts (
                    id INTEGER PRIMARY KEY, pair TEXT NOT NULL, pass INTEGER NOT NULL,
                    elapsed REAL NOT NULL, verdict TEXT NOT NULL, result TEXT NOT NULL
                )""")
                for entry, verdict in ((rejected_old, 'rejected'), (rejected_new, 'candidate')):
                    result = {'id': entry['id'], 'rejection_reason': 'old review'}
                    db.execute('INSERT INTO attempts (pair, pass, elapsed, verdict, result) VALUES (?,1,0,?,?)',
                               (pair.id, verdict, json.dumps(result)))
            with redirect_stdout(StringIO()):
                self.assertEqual(batch.main(['--archive', str(archive_path), '--state', str(state),
                                             '--reject-attempt', '2', '--reason', 'new review']), 0)
            manifest = collect(archive_path, database)
            self.assertEqual([item['id'] for item in manifest['checks']], [next_check['id']])
            report = history.events(state)
            self.assertEqual(len(report['checks']), 3)
            self.assertEqual(report['rejections'], {
                rejected_old['id']: 'old review',
                rejected_new['id']: 'new review',
            })
            for entry in (rejected_old, rejected_new, next_check):
                manifest_path = state / 'review.json'
                manifest_path.write_text(json.dumps({'format': 'harness-review-v1', 'checks': [entry]}))
                target = state / 'submission.zip'
                if entry == next_check:
                    make_bundle(manifest_path, database, target)
                    with ZipFile(target) as bundle:
                        self.assertEqual(bundle.read('91-1.in'), b'222')
                else:
                    with self.assertRaisesRegex(ValueError, 'отклонил'):
                        make_bundle(manifest_path, database, target)
                    self.assertFalse(target.exists())

    def record_candidate(self, state, pair, data):
        settings = {'fixture': True}
        identifier = history.check_id(pair, data, settings)
        owner, _ = history.reserve(state, identifier, pair.id, data)
        history.save(state, identifier, owner, {'verdict': 'candidate', 'settings': settings,
                     'reference': {'status': 'ok'}, 'solution': {'status': 'ok'}})
        history.provider_event(state, {'pair': pair.id, 'id': identifier,
                               'mock': False, 'verdict': 'candidate'})
        return {'pair': pair.id, 'id': identifier, 'sha256': sha256(data).hexdigest(),
                'origin': 'organizer-qwen', 'confirmed': True,
                'validity': 'fixture valid', 'failure': 'fixture mismatch'}

    def test_fractional_cpu_limit(self):
        try:
            sandbox = Sandbox()
        except Unavailable as error:
            self.skipTest(str(error))
        for consumed, expected in ((0.20, 'ok'), (0.60, 'cpu_timeout')):
            source = ('import time\n'
                      'start = time.process_time()\n'
                      f'while time.process_time() - start < {consumed}: pass\n'
                      'print(42)\n')
            with self.subTest(consumed=consumed):
                result = sandbox.run(source.encode(), 'py', b'', 0.50, 256)
                self.assertEqual(result.status, expected, result)


if __name__ == '__main__':
    unittest.main()
