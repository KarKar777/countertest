import hashlib
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from harness import history, runner
from harness.__main__ import check
from harness.auto_review import CHECKS, InvalidInput, intervals, radio, review_candidate, roof, sorting
from harness.pack import pack
from harness.source import Archive, Pair


class AutomaticReviewTests(unittest.TestCase):
    def test_interval_oracle_keeps_zero_at_run_boundary(self):
        rows = [[7, 1, *([0] * 8000), 1], [5, 0, 0], [0, 0], [5, 5]]
        lines = [str(len(rows))]
        for row in rows:
            lines.extend((str(len(row)), ' '.join(map(str, row))))
        correct = intervals('\n'.join(lines).encode())
        self.assertTrue(correct(b'7 5 0 0'))
        self.assertFalse(correct(b'6 5 0 0'))

    def test_execution_failure_evidence(self):
        pair = Pair('1-1', 'Synthetic execution fixture', b'pass', 'py', b'pass', 'py', 1, 64)
        result = {'input_status': 'validated', 'reference': {'status': 'ok'}, 'solution': {}}
        for status, label in [('cpu_timeout', 'TL'), ('memory_limit', 'ML'), ('runtime_error', 'RE')]:
            with self.subTest(status=status):
                result['solution']['status'] = status
                decision = review_candidate(pair, b'1', result)
                self.assertTrue(decision.confirmed)
                self.assertIn(label, decision.reason)
                for changes in [{'input_status': 'review_required'}, {'reference': {'status': 'wall_timeout'}}]:
                    self.assertIsNone(review_candidate(pair, b'1', {**result, **changes}))
        for status in ['wall_timeout', 'output_limit', 'compile_error']:
            result['solution']['status'] = status
            self.assertIsNone(review_candidate(pair, b'1', result))

    def test_synthetic_execution_failures_through_runner(self):
        try:
            sandbox = runner.Sandbox()
        except runner.Unavailable as error:
            self.skipTest(str(error))
        cases = [('RE', b'raise ValueError("fixture")'), ('TL', b'while True: pass')]
        if sys.platform == 'darwin':
            cases.append(('ML', b'import time; data = bytearray(48 * 1024**2); time.sleep(0.2)'))
        statement = 'Synthetic fixture accepting a single zero'
        digest = hashlib.sha256(statement.encode()).hexdigest()
        with tempfile.TemporaryDirectory() as directory, patch.dict(CHECKS, {digest: sorting}):
            for label, source in cases:
                with self.subTest(label=label):
                    pair = Pair('1-1', statement, b'print()', 'py', source, 'py', 1, 32)
                    result = check(pair, b'0\n', Path(directory), True, '', sandbox=sandbox)
                    self.assertEqual(result['verdict'], 'candidate', result['reason'])
                    decision = review_candidate(pair, b'0\n', result)
                    self.assertTrue(decision.confirmed)
                    self.assertTrue(decision.reason.startswith(label + ':'), decision.reason)

    def test_radio_accepts_alternate_coloring(self):
        correct = radio(b'3\n0 0\n0 2\n2 0\n')
        self.assertTrue(correct(b'1.414213562 1 2 2'))
        self.assertFalse(correct(b'1.414213562 1 2 1'))

    def test_roof_checks_overlap_and_alternate_optima(self):
        with self.assertRaises(InvalidInput):
            roof(b'3 10 10\n0 0 0 5 10 2\n5 0 1 10 10 3\n0 0 2 10 10 4')
        correct = roof(b'2 10 10\n0 0 0 10 10 2\n0 0 2 10 10 4')
        self.assertTrue(correct(b'YES 1 1'))
        self.assertTrue(correct(b'YES 1 2'))

    def test_pack_confirms_and_rejects_without_editing_manifest(self):
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            archive_path = state / 'problems.zip'
            statement = b'Synthetic sorting fixture'
            with ZipFile(archive_path, 'w') as archive:
                archive.writestr('1/statement.md', statement)
                for name in ('1-correct', '1-1', '1-2', '1-3'):
                    archive.writestr(f'1/{name}.py', 'pass')
            archive = Archive(archive_path)
            for key, data in [('1-1', b'3 2 0 1'), ('1-3', b'1 0'), ('1-2', b'2 7')]:
                settings = {'test': 1}
                identifier = history.check_id(archive.pair(key), data, settings)
                owner, _ = history.reserve(state, identifier, key, data)
                history.save(state, identifier, owner, {
                    'settings': settings, 'verdict': 'candidate', 'input_status': 'validated',
                    'reference': {'status': 'ok', 'stdout': '0 1 2'},
                    'solution': {'status': 'cpu_timeout' if key == '1-3' else 'ok', 'stdout': '2 1 0'},
                })
                history.provider_event(state, {
                    'pair': key, 'id': identifier, 'verdict': 'candidate', 'mock': False,
                })
            with patch.dict(CHECKS, {hashlib.sha256(statement).hexdigest(): sorting}):
                output = pack(archive_path, state)
            with ZipFile(output) as bundle:
                self.assertEqual(bundle.namelist(), ['1-1.in', '1-3.in'])
                self.assertEqual(bundle.read('1-3.in'), b'1 0')
                self.assertEqual(bundle.read('1-1.in'), b'3 2 0 1')
            with history.connect(state) as db:
                self.assertIn(identifier, history.rejected_checks(state, db))
