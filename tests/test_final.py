import os
from pathlib import Path
import subprocess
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

    def test_run_script_routes_relative_archive_from_caller_directory(self):
        script = Path(final.__file__).resolve().parents[1] / 'run.sh'
        result = subprocess.run([script, self.archive.name, '99'], cwd=self.root, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn('В архиве нет задач: 99', result.stderr)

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
        for tasks, minutes, count in [([], 30, 10), (['4', '10'], 12, 4), (['8'], 6, 2), (['8-2'], 6, 1)]:
            with self.subTest(tasks=tasks), patch.dict(os.environ, HACK_TOKEN='synthetic'), \
                    patch.object(final, 'run_until', side_effect=[0] + [None, 0] * (minutes // 6)) as run:
                started = time.monotonic()
                mode = ['--plan-first'] if tasks == ['8-2'] else []
                self.assertEqual(final.main([str(self.archive), *tasks, '--state', str(self.root), *mode]), 0)
                first, *calls = run.call_args_list
                first_command, first_end, _ = first.args
                self.assertEqual(first_command[2], 'harness.sampling')
                self.assertEqual(len(first_command[3:first_command.index('--archive')]), count)
                self.assertEqual(first_command[first_command.index('--stress-tests') + 1], '40')
                self.assertLess(first_end - started, 31)
                chosen = []
                for search, send in zip(calls[::2], calls[1::2]):
                    command, cutoff, _ = search.args
                    chosen.extend(command[3:command.index('--archive')])
                    self.assertIn('--submit', command)
                    self.assertEqual(search.args[2]['HARNESS_FINAL_PHASE'], 'hypotheses')
                    self.assertEqual('--plan-first' in command, bool(mode))
                    self.assertEqual(send.args[0][2], 'harness.submit')
                    self.assertLessEqual(send.args[1] - started, 360)
                    self.assertEqual(send.args[1] - cutoff, final.SUBMISSION_RESERVE)
                self.assertEqual(len(chosen), count)
                self.assertEqual(len(calls), 2 * (minutes // 6))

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
            if command[2] in ('harness.hunt', 'harness.sampling'):
                setup = ("from harness import hunt, provider; from pathlib import Path; "
                         "hunt.PROJECT = Path(" + repr(str(self.root)) + "); "
                         "provider.review = lambda *a, **k: []; "
                         "provider.generate = lambda *a, **k: "
                         "(b'print(5)' if a[5]=='generator' else b'5\\n', 'n=5'); "
                         "provider.ask_json = lambda *a, **k: {'valid': True, 'reference_correct': True, 'solution_correct': False, 'reason': 'integer'}; "
                         )
                setup += f"from {command[2]} import main; raise SystemExit(main())"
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
