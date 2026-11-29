import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from harness import contest, history
from harness.hints import GENERIC
from harness.radio import judge
from harness.provider import parse_completion


class ContestStartTests(unittest.TestCase):
    def test_radio_accepts_permuted_frequencies_and_rejects_overlapping_ones(self):
        towers = b'4\n0 0\n0 1\n1 0\n1 1\n'
        reference = b'0.70710678\n2 1 1 2\n'
        self.assertEqual(judge(towers, reference, b'0.7071064\n1 2 2 1')[0], 'match')
        self.assertEqual(judge(towers, reference, b'0.70710678\n1 1 2 2')[0], 'candidate')

    def test_input_only_completion_preserves_stdin(self):
        raw = json.dumps({'choices': [{'message': {'content': '{"input":"2\\n"}'}}]}).encode()
        self.assertEqual(parse_completion(raw)[0], b'2\n')

    def test_second_launch_respects_shared_slot(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with ZipFile(root / 'problems.zip', 'w') as archive:
                archive.writestr('1/statement.md', 'Synthetic sorting example')
                archive.writestr('1/1-2.py', 'print(1)')
                archive.writestr('1/1-correct.py', 'print(1)')
            with (patch.object(contest, 'PROJECT', root), patch.object(contest, 'DATA', root), patch('sys.argv', ['qwen']),
                  patch.dict('os.environ', {}, clear=True),
                  patch.object(contest, 'time') as clock,
                  patch.object(contest.provider, 'generate', return_value=(b'1', 'example')) as model,
                  patch.object(contest, 'check', return_value={'id': 'sample', 'verdict': 'match'})):
                clock.time.return_value = 100
                self.assertEqual(contest.main(), 0)
                self.assertEqual(contest.main(), 2)
                model.assert_called_once()

    def test_all_waits_and_resumes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with ZipFile(root / 'problems.zip', 'w') as archive:
                archive.writestr('1/statement.md', 'Sort the numbers')
                archive.writestr('2/statement.md', 'Double the number')
                for name in ('1-correct', '1-1', '2-correct', '2-1'):
                    archive.writestr(f'{name[0]}/{name}.py', 'print(2)')
            with (patch.object(contest, 'PROJECT', root), patch.object(contest, 'DATA', root),
                  patch('sys.argv', ['qwen', 'all']), patch.dict('os.environ', {}, clear=True),
                  patch.object(contest, 'time') as clock,
                  patch.object(contest, 'saved_candidate', return_value=False),
                  patch.object(contest, 'run_pair', side_effect=['match', 'error', 'match', 'candidate',
                                                                 'match', 'match']) as run):
                clock.time.side_effect = [100, 100.05, 100.2, 102, 103, 104, 105]
                self.assertEqual(contest.main(), 1)
                # Only mark the second pair as saved after its successful check.
                def saved(pair, state):
                    return pair.id == '2-1' and run.call_count >= 4
                with patch.object(contest, 'saved_candidate', side_effect=saved):
                    self.assertEqual(contest.main(), 0)
                clock.sleep.assert_called_once()
                self.assertAlmostEqual(clock.sleep.call_args.args[0], 0.15)
                self.assertEqual([call.args[0].id for call in run.call_args_list],
                                 ['1-1', '2-1', '1-1', '2-1', '1-1', '1-1'])

    def test_malformed_completion_retries_after_other_pair(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with ZipFile(root / 'problems.zip', 'w') as archive:
                archive.writestr('1/statement.md', 'Double the number')
                for name in ('1-correct', '1-1', '1-2'):
                    archive.writestr(f'1/{name}.py', 'print(2)')
            seen = []
            def generate(pair, *args):
                seen.append(pair.id)
                if pair.id == '1-1':
                    return parse_completion(b'{"choices":[{"message":{"content":"{broken}"}}]}')
                return b'1', 'small example'

            with (patch.object(contest, 'PROJECT', root), patch.object(contest, 'DATA', root),
                  patch.dict('os.environ', {}, clear=True), patch('sys.argv', ['qwen', 'all']),
                  patch.object(contest, 'reserve_slot', return_value=0),
                  patch.object(contest.provider, 'generate', side_effect=generate),
                  patch.object(contest, 'check', return_value={'id': 'sample', 'verdict': 'match'})):
                self.assertEqual(contest.main(), 3)
                self.assertEqual(seen, ['1-1', '1-2'] * 3)

    def test_custom_hints_and_defaults_reach_provider_with_previous_inputs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with ZipFile(root / 'problems.zip', 'w') as archive:
                archive.writestr('1/statement.md', 'Synthetic fixture: read an integer')
                archive.writestr('1/1-2.py', 'print(input())')
                archive.writestr('1/1-correct.py', 'print(input())')
            hints = []
            inputs = iter((b'7\n', b' 7\n', b'8\n', b'9\n'))

            def generate(pair, mock, timeout, max_tokens, hint):
                hints.append(hint)
                return next(inputs), 'example'

            def save_match(pair, data, state, semantics, hypothesis):
                settings = {'synthetic': True}
                identifier = history.check_id(pair, data, settings)
                owner, _ = history.reserve(state, identifier, pair.id, data)
                result = {'id': identifier, 'verdict': 'match', 'settings': settings}
                history.save(state, identifier, owner, result)
                return result

            with (patch.object(contest, 'PROJECT', root), patch.object(contest, 'DATA', root),
                  patch.dict('os.environ', {}, clear=True),
                  patch.object(contest, 'reserve_slot', return_value=0),
                  patch.object(contest.provider, 'generate', side_effect=generate),
                  patch.object(contest, 'check', side_effect=save_match)):
                with patch('sys.argv', ['qwen', '1-2', '--hint', 'First', '--hint', 'Second']):
                    self.assertEqual(contest.main(), 0)
                with patch('sys.argv', ['qwen', '1-2']):
                    self.assertEqual(contest.main(), 0)
                    self.assertEqual(contest.main(), 0)
            self.assertTrue(hints[0].startswith('First'))
            self.assertTrue(hints[1].startswith('Second'))
            self.assertIn(json.dumps(['7\n']), hints[1])
            self.assertTrue(hints[2].startswith(GENERIC[0]))
            self.assertTrue(hints[3].startswith(GENERIC[1]))
            self.assertIn(json.dumps(['8\n', ' 7\n']), hints[3])
