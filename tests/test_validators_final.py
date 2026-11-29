"""Validators and the «НГУ-стройка» judge on statement examples and hand-made inputs."""
import unittest

from harness import validators_final as v
from harness.validators_b import ReviewRequired


EXAMPLES_3 = [
    b'5 1\n1 2 2 4 B\n2 0 null 3 R\n3 1 null null B\n4 3 null 5 R\n5 4 null null B\n',
    b'3 1\n1 2 2 3 B\n2 3 null null R\n3 1 null null R\n',
    b'7 7\n7 4 6 5 B\n6 2 4 3 R\n5 6 2 1 R\n4 1 null null B\n3 3 null null B\n2 5 null null B\n1 7 null null B\n',
    b'1 1\n1 1 null null R\n',
    b'0\n',
]


class ValidatorsFinalTest(unittest.TestCase):
    def test_statement_examples_are_valid(self):
        for validator, data in [(v.merge_sort, b'5\n1 5 2 4 3\n'), (v.merge_sort, b'0\n\n'),
                                (v.construction, b'1 10 10\n0 0 0 10 10 10\n'),
                                (v.construction, b'2 10 10\n0 0 0 10 5 5\n0 5 5 10 10 10\n'),
                                (v.segments, b'4\n5\n1 7 3 7 2\n3\n3 1 2\n5\n1 5 2 3 4\n4\n3 5 2 6\n')] + \
                               [(v.red_black, data) for data in EXAMPLES_3]:
            with self.subTest(data=data):
                self.assertIsNone(validator(data))

    def test_invalid_inputs_are_rejected(self):
        cases = [
            (v.merge_sort, b'3\n1 2\n'), (v.merge_sort, b'2\n1 1000000001\n'), (v.merge_sort, b'2\n1\n2\n'),
            (v.merge_sort, b'1000001\n'), (v.merge_sort, b'0\n'),
            (v.red_black, b'2 1\n1 5 2 null B\n2 5 1 null B\n'),       # cycle / root as child
            (v.red_black, b'2 1\n1 5 null null B\n2 3 null null B\n'),  # not connected
            (v.red_black, b'1 1\n1 5 null null X\n'),
            (v.red_black, b'2 1\n1 5 2 2 B\n2 3 null null R\n'),        # two parents
            (v.construction, b'2 10 10\n0 0 0 10 10 10\n5 5 5 6 6 6\n'),  # intersecting boxes
            (v.construction, b'1 10 10\n0 0 0 11 10 10\n'),
            (v.construction, b'1 10 10\n0 0 5 10 10 5\n'),
            (v.segments, b'1\n1\n5\n'), (v.segments, b'1\n2\n1 262144\n'), (v.segments, b'2\n2\n1 2\n'),
        ]
        for validator, data in cases:
            with self.subTest(data=data):
                result = validator(data)
                self.assertIsInstance(result, str)
                self.assertNotIsInstance(result, ReviewRequired)

    def test_touching_blocks_are_not_intersections(self):
        self.assertIsNone(v.construction(b'2 10 10\n0 0 0 5 10 1\n5 0 0 10 10 1\n'))

    def test_wide_keys_need_review(self):
        self.assertIsInstance(v.red_black(b'1 1\n1 5000000000 null null B\n'), ReviewRequired)

    def test_construction_judge(self):
        data = b'4 10 10\n0 0 0 10 5 2\n0 5 1 10 10 3\n0 0 2 10 10 4\n0 0 5 10 10 6\n'
        reference = b'YES\n1\n3\n'
        self.assertEqual(v.judge_construction(data, reference, b'YES\n1\n4\n')[0], 'match')
        self.assertEqual(v.judge_construction(data, reference, b'YES\n2\n1 2\n')[0], 'candidate')
        self.assertEqual(v.judge_construction(data, reference, b'YES\n1\n1\n')[0], 'candidate')
        self.assertEqual(v.judge_construction(data, reference, b'NO\n')[0], 'candidate')
        self.assertEqual(v.judge_construction(data, reference, b'YES\n1\n3 3\n')[0], 'candidate')
        self.assertEqual(v.judge_construction(data, b'YES\n2\n1 2\n', b'YES\n1\n3\n')[0], 'inconclusive')
        self.assertEqual(v.judge_construction(data, b'NO\n', b'YES\n1\n3\n')[0], 'inconclusive')
        two = b'2 10 10\n0 0 0 10 5 5\n0 5 5 10 10 10\n'
        self.assertEqual(v.judge_construction(two, b'NO', b'NO\n')[0], 'match')
        self.assertEqual(v.judge_construction(two, b'NO', b'YES\n2\n1 2\n')[0], 'candidate')


if __name__ == '__main__':
    unittest.main()
