from hashlib import sha256
import os
import re
import unittest
from zipfile import ZipFile

from harness import validators_a as v


class InputConstraints(unittest.TestCase):
    def test_ambulance(self):
        self.assertIsNone(v.ambulance(b'7 1 3 1 2\n'))
        self.assertIsNone(v.ambulance(b'1000000 1 1 1 1'))
        for data in (b'1 2 3 4', b'1 2 3 4 0', b'1 2 3 4 1000001', b'1\n2 3 4 5'):
            self.assertIsNotNone(v.ambulance(data))

    def test_gcd(self):
        self.assertIsNone(v.gcd(b'00007\r\n1000000000\r\n'))
        for data in (b'3 5', b'0\n1', b'1\n1000000001', b'1\n', b'2\n3\nextra'):
            self.assertIsNotNone(v.gcd(data))

    def test_files(self):
        self.assertIsNone(v.files(b'2\nab\nac\n3\n2 2 1\n'))
        self.assertIsNone(v.files(b'1\n' + b'q'*2000 + b'\n1\n1'))
        for data in (b'2\na\na\n1\n1', b'1\na1\n1\n1', b'1\nA\n1\n1',
                     b'1\n\n1\n1', b'1\na\n1\n2', b'1\na\n2\n1',
                     b'1\n' + b'x'*2001 + b'\n1\n1'):
            self.assertIsNotNone(v.files(data))

    def test_knapsack(self):
        self.assertIsNone(v.knapsack(b'2 4\n3 4\n1 100'))
        for data in (b'101 1\n', b'2 10001\n', b'2 4\n3\n1 2',
                     b'2 4\n3 101\n1 2', b'2 4\n1 9\n3 0'):
            self.assertIsNotNone(v.knapsack(data))

    def test_counters(self):
        self.assertIsNone(v.counters(b'2\n23 59 00 03\n08 04 08 04'))
        for data in (b'0', b'1\n1 60 2 3', b'1\n0 30 24 0',
                     b'2\n1 2 3 4', b'1\n1 2 3\n4'):
            self.assertIsNotNone(v.counters(data))

    def test_internet(self):
        cards = b' '.join([b'1000000000']*31)
        self.assertIsNone(v.internet(b'1\n' + cards))
        for data in (b'0\n' + cards, b'1\n' + cards + b' 1', b'1\n' + b'1 '*30):
            self.assertIsNotNone(v.internet(data))

    def test_nondecimal_and_unbounded_tokens(self):
        for token in (b'1.0', b'0x1', b'1_000', b'x', b'+', b'\xff', b'9'*100000):
            self.assertIsNotNone(v.gcd(token + b'\n1'))
        self.assertIsNotNone(v.gcd(b'1 '*100000 + b'\n1'))

    @unittest.skipUnless(os.environ.get('HARNESS_TEST_ARCHIVE'), 'local statements archive is optional')
    def test_published_inputs(self):
        examples = 0
        with ZipFile(os.environ['HARNESS_TEST_ARCHIVE']) as archive:
            for task in range(1, 7):
                statement = archive.read(f'{task}/statement.md')
                check = v.VALIDATORS[sha256(statement).hexdigest()]
                cases = re.findall(rb'\*\*' + 'Ввод'.encode() + rb'\*\*\s*```\r?\n(.*?)```',
                                   statement, re.DOTALL)
                self.assertTrue(cases, task)
                for data in cases:
                    with self.subTest(task=task):
                        self.assertIsNone(check(data))
                examples += len(cases)
        self.assertEqual(examples, 11)
