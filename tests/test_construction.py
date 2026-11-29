import unittest

from harness.construction import judge_construction


class ConstructionTests(unittest.TestCase):
    def test_construction_judge(self):
        data = b'4 10 10\n0 0 0 10 5 2\n0 5 1 10 10 3\n0 0 2 10 10 4\n0 0 5 10 10 6\n'
        reference = b'YES\n1\n3\n'
        self.assertEqual(judge_construction(data, reference, b'YES\n1\n4\n')[0], 'match')
        self.assertEqual(judge_construction(data, reference, b'YES\n2\n1 2\n')[0], 'candidate')
        self.assertEqual(judge_construction(data, reference, b'YES\n1\n1\n')[0], 'candidate')
        self.assertEqual(judge_construction(data, reference, b'NO\n')[0], 'candidate')
        self.assertEqual(judge_construction(data, reference, b'YES\n1\n3 3\n')[0], 'candidate')
        self.assertEqual(judge_construction(data, b'YES\n2\n1 2\n', b'YES\n1\n3\n')[0], 'inconclusive')
        self.assertEqual(judge_construction(data, b'NO\n', b'YES\n1\n3\n')[0], 'inconclusive')
        two = b'2 10 10\n0 0 0 10 5 5\n0 5 5 10 10 10\n'
        self.assertEqual(judge_construction(two, b'NO', b'NO\n')[0], 'match')
        self.assertEqual(judge_construction(two, b'NO', b'YES\n2\n1 2\n')[0], 'candidate')


if __name__ == '__main__':
    unittest.main()
