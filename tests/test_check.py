from pathlib import Path
from hashlib import sha256
import tempfile
import unittest
from unittest.mock import patch

from harness.__main__ import check
from harness.checker import fur_manager, tournament
from harness.runner import Run
from harness.source import Pair


PAIR = Pair('1-1', 'Synthetic test', b'reference', 'py', b'solution', 'py', 2, 256)


class CheckTests(unittest.TestCase):
    def test_interval_input_with_generator_diagnostics_is_rejected_before_execution(self):
        digest = sha256(PAIR.statement.encode()).hexdigest()
        with tempfile.TemporaryDirectory() as directory, patch(
                'harness.auto_review.INTERVAL_STATEMENT', digest), patch('harness.runner.Sandbox') as sandbox:
            result = check(PAIR, b'1\n2\n1 2\nGenerated one case\n', Path(directory), True, '')
            self.assertEqual(result['verdict'], 'invalid_input')
            sandbox.assert_not_called()

    def test_failed_solution_keeps_candidate_and_deduplicates(self):
        with tempfile.TemporaryDirectory() as directory, patch('harness.runner.Sandbox') as sandbox:
            run = sandbox.return_value.run
            run.side_effect = [Run('ok', 2, b'4\n', b''), Run('runtime_error', 1, b'', b'error')]
            path = Path(directory)
            result = check(PAIR, b'2\n', path, True, '')
            duplicate = check(PAIR, b'2\n', path, True, '')
            self.assertEqual(result['verdict'], 'candidate')
            self.assertEqual(Path(result['candidate']).read_bytes(), b'2\n')
            self.assertTrue(duplicate['duplicate'])
            self.assertEqual(run.call_count, 2)

    def test_reference_and_wall_timeout_remain_inconclusive(self):
        for reference, solution in [('runtime_error', 'ok'), ('ok', 'wall_timeout')]:
            with tempfile.TemporaryDirectory() as directory, patch('harness.runner.Sandbox') as sandbox:
                sandbox.return_value.run.side_effect = [
                    Run(reference, 2, b'', b''), Run(solution, 1, b'', b'')]
                result = check(PAIR, b'2\n', Path(directory), True, '')
                self.assertEqual(result['verdict'], 'inconclusive')
                self.assertNotIn('candidate', result)

    def test_semantic_checkers_accept_alternative_answers(self):
        tournament_input = b'3\n2 2 2\n'
        self.assertTrue(tournament(tournament_input, b'0 2 0\n0 0 2\n2 0 0\n'))
        self.assertTrue(tournament(tournament_input, b'0 1 1\n1 0 1\n1 1 0\n'))
        self.assertIsNone(tournament(tournament_input, b'0 2 0\n2 0 0\n0 0 2\n'))
        manager_input = b'4\na\nb\nc\nd\n1\n3\n'
        self.assertEqual(fur_manager(manager_input, b'2\nup\nup\n'), [2])
        self.assertEqual(fur_manager(manager_input, b'2\nAlt\nc\n'), [2])
        self.assertIsNone(fur_manager(manager_input, b'1\nup\n'))


if __name__ == '__main__':
    unittest.main()
