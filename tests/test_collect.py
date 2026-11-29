from pathlib import Path
import tempfile
import unittest
from zipfile import ZipFile

from harness import history
from harness.collect import collect
from harness.source import Archive


class CollectTest(unittest.TestCase):
    def test_draft_only_contains_live_candidates_for_exact_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive_path = root / 'inputs.zip'

            def archive(reference):
                with ZipFile(archive_path, 'w') as z:
                    for path, data in [('90/statement.md', 'Synthetic fixture'),
                                       ('90/90-correct.py', reference), ('90/90-1.py', 'print(1)')]:
                        z.writestr(path, data)

            archive('print(2)')
            pair = Archive(archive_path).pair('90-1')
            state = root / 'history'
            settings = {'test': 1}
            data = b'2\n'
            key = history.check_id(pair, data, settings)
            owner, _ = history.reserve(state, key, pair.id, data)
            history.save(state, key, owner, {'settings': settings, 'verdict': 'candidate',
                         'reference': {'status': 'ok'}, 'solution': {'status': 'ok'},
                         'input_status': 'review_required', 'reason': 'Output mismatch'})
            database = state / 'history.sqlite3'
            event = {'pair': pair.id, 'id': key, 'verdict': 'candidate'}
            history.provider_event(state, dict(event, mock=True))
            self.assertEqual(collect(archive_path, database)['checks'], [])
            history.provider_event(state, dict(event, mock=False))
            draft, = collect(archive_path, database)['checks']
            self.assertEqual(draft['id'], key)
            self.assertFalse(draft['confirmed'])
            self.assertFalse(draft['validity'])
            archive('print(3)')
            self.assertEqual(collect(archive_path, database)['checks'], [])
