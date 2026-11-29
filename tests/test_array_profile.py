import random
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from harness import array_profile, hunt
from harness.source import Pair


class ProfileTests(unittest.TestCase):
    def test_seed_and_distribution(self):
        for name in array_profile.PROFILES:
            rng = random.Random(0)
            rows = []
            for _ in range(2):
                if name == 'permutations':
                    row = list(range(6))
                    rng.shuffle(row)
                else:
                    bound = 256 if name == 'uniform8' else 262144
                    row = [rng.randrange(bound) for _ in range(6)]
                rows.append('6\n' + ' '.join(map(str, row)))
            data = ('2\n' + '\n'.join(rows)).encode()
            with self.subTest(name=name), patch.object(array_profile, 'COUNT', 2), patch.object(array_profile, 'SIZE', 6):
                self.assertEqual(array_profile.validate(name, 0, data)['unique_rows'], 2)
                with self.assertRaisesRegex(ValueError, 'индекс'):
                    array_profile.validate(name, 17, data)

    def test_repair_before_running_solutions(self):
        pair = Pair('5-2', 'fixture', b'', 'py', b'', 'py', 2, 256)
        strategy = hunt.strategies.REVIEW_MODES['generator']
        args = hunt.parser().parse_args(['--array-profile', 'uniform8', '--seed', '0'])
        repeated = b'2\n2\n1 1\n2\n1 1'
        fixed = b'2\n2\n197 215\n2\n20 132'
        for replacement in (fixed, repeated):
            with self.subTest(repaired=replacement == fixed), tempfile.TemporaryDirectory() as directory, \
                    patch.object(array_profile, 'COUNT', 2), patch.object(array_profile, 'SIZE', 2), \
                    patch.object(hunt.provider, 'generate', side_effect=[(b'first', 'a'), (b'second', 'b')]) as qwen, \
                    patch.object(hunt, 'run_generator', side_effect=[repeated, replacement]), \
                    patch.object(hunt, 'check', return_value={'id': 'test', 'verdict': 'match'}) as check:
                result = hunt.attempt_job(hunt.PairState(pair), strategy, '', args, hunt.Gate(1), Path(directory))
                self.assertEqual(qwen.call_count, 2)
                self.assertIn('уникальны 1', qwen.call_args.args[4])
                if replacement == fixed:
                    self.assertEqual(check.call_args.args[1], fixed)
                    self.assertEqual(result.verdict, 'match')
                else:
                    check.assert_not_called()
                    self.assertEqual(result.verdict, 'invalid_input')
