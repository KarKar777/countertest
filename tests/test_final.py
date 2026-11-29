import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from harness import final, runner


class FinalTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.archive = self.root / 'synthetic.zip'
        with ZipFile(self.archive, 'w') as out:
            for task in (2, 4, 6, 8, 10):
                out.writestr(f'{task}/statement.md', 'Print n.')
                for variant in ('correct', '1', '2'):
                    out.writestr(f'{task}/{task}-{variant}.py', 'print(int(input()))')

    def test_directory_and_single_task(self):
        tasks = self.root / 'tasks'
        with ZipFile(self.archive) as archive:
            archive.extractall(tasks)
        for source, count in [(tasks, 10), (tasks / '6', 2)]:
            packed = final.prepare_archive(source, self.root)
            self.assertEqual(len(final.select(packed, [])), count)
        with self.assertRaises(ValueError):
            final.select(self.archive, ['99'])

    def test_selection_deadlines_and_final_retry(self):
        for tasks, minutes, count in [([], 30, 10), (['4', '10'], 12, 4), (['8'], 6, 2)]:
            with self.subTest(tasks=tasks), patch.dict(os.environ, HACK_TOKEN='synthetic'), \
                    patch.object(final, 'run_until', side_effect=[None, 0]) as run:
                started = time.monotonic()
                self.assertEqual(final.main([str(self.archive), *tasks, '--state', str(self.root)]), 0)
                search, send = run.call_args_list
                command, cutoff, _ = search.args
                self.assertEqual(len(command[3:command.index('--archive')]), count)
                self.assertIn('--submit', command)
                self.assertEqual(send.args[0][2], 'harness.submit')
                self.assertAlmostEqual(send.args[1] - started, minutes * 60 - 3, delta=1)
                self.assertEqual(send.args[1] - cutoff, final.SUBMISSION_RESERVE)

    def test_synthetic_archive_reaches_client_and_resumes(self):
        try:
            runner.Sandbox()
        except runner.Unavailable as error:
            self.skipTest(str(error))
        with ZipFile(self.archive, 'w') as out:
            out.writestr('9/statement.md', 'Print n as given.')
            out.writestr('9/9-correct.py', 'print(int(input()))')
            out.writestr('9/9-1.py', 'print(0)')
        client = self.root / 'client.py'
        client.write_text("import sys, zipfile\n"
                          "assert sys.argv[1] == 'submit'\n"
                          "assert zipfile.ZipFile(sys.argv[2]).read('9-1.in') == b'5\\n'\n"
                          "open('received', 'a').write('ok\\n')\n")
        real_run = final.run_until

        def synthetic_run(command, deadline, env):
            if command[2] == 'harness.hunt':
                setup = ("from harness import hunt, provider; from pathlib import Path; "
                         "hunt.PROJECT = Path(" + repr(str(self.root)) + "); "
                         "provider.review = lambda *a, **k: []; "
                         "provider.generate = lambda *a, **k: "
                         "(b'print(5)' if a[5]=='generator' else b'5\\n', 'n=5'); "
                         "provider.ask_json = lambda *a, **k: {'valid': True, 'reason': 'integer'}; "
                         "raise SystemExit(hunt.main())")
                command = [sys.executable, '-c', setup, *command[3:]]
            return real_run(command, deadline, env)

        with patch.object(final, 'PROJECT', self.root), patch.dict(os.environ, HACK_TOKEN='synthetic'), \
                patch.object(final, 'run_until', side_effect=synthetic_run):
            args = [str(self.archive), '--attempts', '1', '--state', str(self.root / 'state')]
            self.assertEqual(final.main(args), 0)
            self.assertEqual(final.main(args), 0)
        self.assertEqual((self.root / 'received').read_text().splitlines(), ['ok'])

    def test_timeout_kills_slow_client(self):
        marker = self.root / 'late'
        command = [sys.executable, '-c', 'import time,sys;time.sleep(.3);open(sys.argv[1],"w").close()', str(marker)]
        self.assertIsNone(final.run_until(command, time.monotonic() + .05, os.environ))
        time.sleep(.35)
        self.assertFalse(marker.exists())
