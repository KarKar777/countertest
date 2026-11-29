"""Auto-submission with a fake client.py; nothing is sent to the real system."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from harness import auto_review, batch, history
from harness.source import Archive
from harness.submit import Submitter


FAKE_CLIENT = '''import json, sys, zipfile
from pathlib import Path
log = Path(__file__).with_name("calls.jsonl")
with zipfile.ZipFile(sys.argv[2]) as z:
    members = {name: z.read(name).decode() for name in z.namelist()}
with log.open("a") as out:
    out.write(json.dumps({"argv": sys.argv[1:2], "key_flag": sys.argv[3], "members": members}) + "\\n")
print("accepted")
sys.exit(int(Path(__file__).with_name("fail").exists()))
'''


class SubmitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.archive = self.root / 'inputs.zip'
        with ZipFile(self.archive, 'w') as z:
            for task in ('90', '91'):
                z.writestr(f'{task}/statement.md', 'Synthetic fixture')
                z.writestr(f'{task}/{task}-correct.py', 'print(2)')
                z.writestr(f'{task}/{task}-1.py', 'print(1)')
        self.state = self.root / 'campaign'
        self.client_dir = self.root / 'private'
        self.client_dir.mkdir()
        self.client = self.client_dir / 'client.py'
        self.client.write_text(FAKE_CLIENT)

        # Synthetic statements are unknown to auto_review; decide by the input bytes instead.
        reviewer = patch('harness.auto_review.review', side_effect=self.fake_review)
        reviewer.start()
        self.addCleanup(reviewer.stop)

    @staticmethod
    def fake_review(pair, data, result):
        if data.startswith(b'ok'):
            return auto_review.Review(False, 'Ответ решения допустим по условию.')
        if data.startswith(b'?'):
            return None
        return auto_review.Review(True, 'Ответ решения не прошёл независимую проверку.', 'Формат проверен.')

    def tearDown(self):
        self.tmp.cleanup()

    def candidate(self, pair_id, data, *, live=True, status='validated', solution='ok'):
        pair = Archive(self.archive).pair(pair_id)
        settings = {'test': 1}
        key = history.check_id(pair, data, settings)
        owner, _ = history.reserve(self.state, key, pair.id, data)
        history.save(self.state, key, owner, {
            'settings': settings, 'verdict': 'candidate', 'input_status': status,
            'reference': {'status': 'ok'}, 'solution': {'status': solution}, 'reason': 'Output mismatch'})
        history.provider_event(self.state, {'pair': pair.id, 'id': key, 'verdict': 'candidate', 'mock': not live})
        return key

    def calls(self):
        log = self.client_dir / 'calls.jsonl'
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def submitter(self, **options):
        return Submitter(self.archive, self.state, client=self.client, **{'interval': 0, **options})

    def test_sends_cumulative_zip_once_per_new_content(self):
        self.candidate('90-1', b'2\n')
        result = self.submitter().submit()
        self.assertEqual((result['status'], result['pairs']), ('submitted', ['90-1']))
        self.assertEqual(self.calls()[-1]['members'], {'90-1.in': '2\n'})
        self.assertEqual(self.calls()[-1]['argv'][0], 'submit')
        self.assertEqual(self.calls()[-1]['key_flag'], '--key')
        self.assertEqual(self.submitter().submit()['reason'], 'already_submitted')
        self.candidate('91-1', b'3\n')
        self.assertEqual(self.submitter().submit()['pairs'], ['90-1', '91-1'])
        self.assertEqual(self.calls()[-1]['members'], {'90-1.in': '2\n', '91-1.in': '3\n'})
        self.assertEqual(len(self.calls()), 2)

    def test_zip_limit_preserves_previous_pairs_and_reports_omissions(self):
        self.candidate('91-1', b'3')
        self.submitter().submit()
        self.candidate('90-1', b'2')
        with patch('harness.bundle.MAX_UPLOAD_BYTES', 150):
            result = self.submitter().submit()
        self.assertEqual(result['reason'], 'already_submitted')
        self.assertEqual(result['omitted'], ['90-1'])
        self.assertEqual(len(self.calls()), 1)

    def test_only_live_confirmed_candidates_are_sent(self):
        self.candidate('90-1', b'2\n', live=False)
        self.candidate('91-1', b'ok\n')
        self.assertEqual(self.submitter().submit()['reason'], 'no_candidates')
        # auto_review's rejection is recorded, so the search treats the pair as open again.
        with history.connect(self.state) as db:
            self.assertEqual(len(history.rejected_checks(self.state, db)), 1)

    def test_crash_on_validated_input_is_sent_without_answer_check(self):
        self.candidate('90-1', b'?crash\n', solution='runtime_error')
        self.candidate('91-1', b'?unknown\n', status='review_required', solution='runtime_error')
        self.assertEqual(self.submitter().submit()['pairs'], ['90-1'])

    def test_rejected_candidate_is_dropped(self):
        key = self.candidate('90-1', b'2\n')
        history.reject(self.state, key, 'invalid by hand')
        self.assertEqual(self.submitter().submit()['reason'], 'no_candidates')

    def test_interval_and_client_failure(self):
        (self.client_dir / 'fail').touch()
        self.candidate('90-1', b'2\n')
        self.assertEqual(self.submitter(interval=3600).submit()['status'], 'client_error')
        # A failed attempt also starts the interval; the content is retried later.
        self.assertEqual(self.submitter(interval=3600).submit()['status'], 'deferred')
        (self.client_dir / 'fail').unlink()
        with patch('harness.submit.time.sleep') as sleep, \
                patch('harness.submit.Submitter.wait_seconds', return_value=5.0):
            self.assertEqual(self.submitter(interval=3600).submit(wait=True)['status'], 'submitted')
            sleep.assert_called_once_with(5.0)

    def test_dry_run_builds_without_client(self):
        self.candidate('90-1', b'2\n')
        result = Submitter(self.archive, self.state, client=self.root / 'missing.py', dry_run=True).submit()
        self.assertEqual(result['status'], 'dry_run')
        with ZipFile(result['zip']) as z:
            self.assertEqual(z.namelist(), ['90-1.in'])
        self.assertEqual(self.calls(), [])

    def test_batch_submits_each_new_candidate(self):
        def fake_run_one(args, pair, hint, remaining):
            return {'verdict': 'candidate', 'id': self.candidate(pair, pair.encode() + b'\n')}

        argv = ['--archive', str(self.archive), '--state', str(self.state), '--budget', '5',
                '--auto-submit', '--client', str(self.client), '--submit-interval', '0']
        with patch('harness.batch.run_one', fake_run_one), patch('builtins.print'):
            self.assertEqual(batch.main(argv), 0)
        self.assertEqual([sorted(call['members']) for call in self.calls()],
                         [['90-1.in'], ['90-1.in', '91-1.in']])

    def test_batch_refuses_auto_submit_with_mock(self):
        with self.assertRaises(SystemExit), patch('sys.stderr'):
            batch.main(['--archive', str(self.archive), '--mock', '--auto-submit'])

    def test_missing_client_is_an_error(self):
        with self.assertRaises(ValueError):
            Submitter(self.archive, self.state, client=self.root / 'missing.py')


if __name__ == '__main__':
    unittest.main()
