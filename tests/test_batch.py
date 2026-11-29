import io
from contextlib import redirect_stdout
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from harness import batch


class ResumeTest(unittest.TestCase):
    def test_budget_survives_restart_and_candidates_survive_new_pass(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            archive = path / 'synthetic.zip'
            with ZipFile(archive, 'w') as fixture:
                for name in ('10/10-1.py', '2/2-1.py', '1/1-10.py'):
                    fixture.writestr(name, 'print(11)\n')
            args = ['--archive', str(archive), '--state', str(path), '--mock', '--per-pair', '2']
            attempted = []

            def model(options, pair, hint, remaining):
                attempted.append(pair)
                return {'verdict': 'candidate' if pair == '1-10' else 'match', 'hypothesis': 'fixture', 'id': pair}

            with patch.object(batch, 'run_one', model), redirect_stdout(io.StringIO()):
                self.assertEqual(batch.main(args + ['--budget', '2']), 0)
                self.assertEqual(attempted, ['1-10', '2-1'])
                self.assertEqual(batch.main(args + ['--budget', '2']), 0)
                self.assertEqual(attempted, ['1-10', '2-1'])
                self.assertEqual(batch.main(args + ['--budget', '5']), 0)
                self.assertEqual(attempted, ['1-10', '2-1', '2-1', '10-1', '10-1'])
                self.assertEqual(batch.main(args + ['--budget', '6', '--pass', '2']), 0)
                self.assertEqual(attempted[-1], '2-1')
                self.assertEqual(batch.main(args + ['--reject-attempt', '1', '--reason', 'synthetic bounds']), 0)
                self.assertEqual(len(attempted), 6)
                self.assertEqual(batch.main(args + ['--budget', '7', '--pass', '2']), 0)
                self.assertEqual(attempted[-1], '1-10')
                self.assertEqual(batch.main(args + ['--budget', '8', '--pass', '2']), 0)
                self.assertEqual(attempted[-2:], ['1-10', '1-10'])


if __name__ == '__main__':
    unittest.main()
