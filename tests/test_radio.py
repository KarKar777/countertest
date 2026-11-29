"""Чекер «Радио Байтик» на синтетических входах; конкурсные решения не запускаются."""
from math import sqrt
import random
import unittest

from harness import radio


def encode(points):
    return (f'{len(points)}\n' + ''.join(f'{x} {y}\n' for x, y in points)).encode()


def bipartite(points, limit_squared):
    """Граф рёбер с квадратом длины < limit_squared двудолен (BFS)."""
    n = len(points)
    color = [None] * n
    for start in range(n):
        if color[start] is not None:
            continue
        color[start], stack = 0, [start]
        while stack:
            v = stack.pop()
            for u in range(n):
                if u == v:
                    continue
                d = (points[v][0] - points[u][0]) ** 2 + (points[v][1] - points[u][1]) ** 2
                if d < limit_squared:
                    if color[u] is None:
                        color[u] = color[v] ^ 1
                        stack.append(u)
                    elif color[u] == color[v]:
                        return None
    return color


def brute_optimum(points):
    """Наибольшее R = d/2 среди расстояний d, при котором раскраска существует."""
    distances = sorted({(a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2
                        for i, a in enumerate(points) for b in points[i + 1:]})
    best = 0
    for squared in distances:
        if bipartite(points, squared) is not None:
            best = squared
    return sqrt(best) / 2


def answer(points, power, colors=None, digits=12):
    if colors is None:
        colors = bipartite(points, (2 * power) ** 2 - 1e-9)
    return (f'{power:.{digits}f}\n' + ' '.join(str(c + 1) for c in colors) + '\n').encode()


class RadioTest(unittest.TestCase):
    def test_statement_examples(self):
        square = [(0, 0), (0, 1), (1, 0), (1, 1)]
        line = [(0, 0), (0, 1), (0, 2)]
        self.assertAlmostEqual(radio.optimal_power(square), sqrt(2) / 2, places=12)
        self.assertAlmostEqual(radio.optimal_power(line), 1.0, places=12)
        self.assertEqual(radio.judge(encode(square), b'0.707106780737\n2 1 1 2 ',
                                     b'0.707106781186548\n1 2 2 1\n')[0], 'match')
        self.assertEqual(radio.judge(encode(line), b'1.000000000000000\n1 2 1\n',
                                     b'0.9999995\n2 1 2\n')[0], 'match')

    def test_match_feedback_distinguishes_valid_colorings(self):
        for output, expected in [('1 2 1', 'одинаковая раскраска'), ('2 1 2', 'полная замена 1↔2'),
                                 ('1 1 2', 'другая допустимая раскраска')]:
            delta, colors = radio.match_difference('1.000000 1 2 1', '0.9999999 ' + output)
            self.assertAlmostEqual(delta, 1e-7)
            self.assertEqual(colors, expected)

    def test_optimum_matches_brute_force(self):
        rng = random.Random(7)
        for _ in range(300):
            n = rng.randint(3, 9)
            span = rng.choice((2, 4, 30))
            points = list({(rng.randint(-span, span), rng.randint(-span, span)) for _ in range(n * 2)})[:n]
            if len(points) < 3:
                continue
            with self.subTest(points=points):
                self.assertAlmostEqual(radio.optimal_power(points), brute_optimum(points), places=9)

    def test_wrong_power_and_coloring_are_candidates(self):
        square = encode([(0, 0), (0, 1), (1, 0), (1, 1)])
        reference = b'0.707106781186548\n1 2 2 1\n'
        cases = {
            b'0.707108\n1 2 2 1\n': 'candidate',   # погрешность 1.2e-6
            b'0.5\n1 2 2 1\n': 'candidate',        # мощность занижена
            b'0.707106781186548\n1 1 2 2\n': 'candidate',  # соседи одной частоты
            b'0.707106781186548\n1 2 2\n': 'candidate',    # не хватает частот
            b'0.707106781186548\n1 2 3 1\n': 'candidate',
            b'nan\n1 2 2 1\n': 'candidate',
            b'0.7071067811865\n1 2 2 1\n': 'match',
            b'7.071067811865e-1\n2 1 1 2\n': 'match',
        }
        for output, verdict in cases.items():
            with self.subTest(output=output):
                self.assertEqual(radio.judge(square, reference, output)[0], verdict)

    def test_boundary_of_tolerance_is_not_reported(self):
        square = [(0, 0), (0, 1), (1, 0), (1, 1)]
        optimum = sqrt(2) / 2
        reference = answer(square, optimum, [0, 1, 1, 0], 15)
        edge = answer(square, optimum + 1e-6 + 5e-10, [0, 1, 1, 0], 15)
        self.assertEqual(radio.judge(encode(square), reference, edge)[0], 'inconclusive')

    def test_wrong_reference_is_inconclusive(self):
        square = encode([(0, 0), (0, 1), (1, 0), (1, 1)])
        verdict, reason = radio.judge(square, b'0.6\n1 2 2 1\n', b'0.707106781186548\n1 2 2 1\n')
        self.assertEqual(verdict, 'inconclusive')
        self.assertIn('Эталон', reason)

    def test_validator(self):
        self.assertIsNone(radio.validate(b'3\n0 0\n0 1\n0 2\n'))
        self.assertIsNone(radio.validate(b'3\r\n-10000 10000\r\n0 1\r\n0 2\r\n'))
        for data in (b'2\n0 0\n0 1\n', b'3\n0 0\n0 1\n', b'3\n0 0\n0 0\n1 1\n',
                     b'3\n0 0\n0 10001\n1 1\n', b'3\n0 0\n0 1.5\n1 1\n', b'3\n0 0\n0 1 2\n1 1\n'):
            with self.subTest(data=data):
                self.assertIsNotNone(radio.validate(data))

    def test_large_input_is_fast_enough(self):
        rng = random.Random(1)
        points = list({(rng.randint(-10**4, 10**4), rng.randint(-10**4, 10**4)) for _ in range(1300)})[:1200]
        optimum = radio.optimal_power(points)
        output = answer(points, optimum, bipartite(points, (2 * optimum) ** 2 - 1e-6))
        self.assertEqual(radio.judge(encode(points), output, output)[0], 'match')


if __name__ == '__main__':
    unittest.main()
