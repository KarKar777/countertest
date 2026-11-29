"""Учебные проверки допустимости; конкурсные решения здесь не запускаются."""

import itertools
import unittest

try:
    from harness import validators_b as v
except ImportError:
    import validators_b as v


def figure(points, query=(0, 0)):
    rows = [f"{len(points)} {query[0]} {query[1]}"] + [f"{x} {y}" for x, y in points]
    return ("\n".join(rows) + "\n").encode()


class ValidatorsTest(unittest.TestCase):
    def test_published_examples(self):
        for validator, data in (
            (v.tournament, b"4\n6 4 2 0\n"),
            (v.tournament, b"4\n3 3 3 3\n"),
            (v.graph, b"4 5\n1 2\n1 3\n2 3\n2 4\n3 4\n1 4\n"),
            (v.graph, b"4 6\n1 2\n1 3\n1 4\n2 3\n2 4\n3 4\n3 2\n"),
            (v.fibonacci, b"8\n1\n2\n3\n4\n5\n6\n7\n8\n"),
            (v.polygon, b"3 2 3\n1 1\n10 2\n2 8\n"),
        ):
            self.assertIsNone(validator(data))

    def test_tournament_criterion_agrees_with_enumerated_small_tables(self):
        for n in range(1, 5):
            pairs = list(itertools.combinations(range(n), 2))
            possible = set()
            for cells in itertools.product(range(3), repeat=len(pairs)):
                scores = [0] * n
                for (i, j), cell in zip(pairs, cells):
                    scores[i] += cell
                    scores[j] += 2 - cell
                possible.add(tuple(sorted(scores, reverse=True)))
            for ascending in itertools.combinations_with_replacement(range(2*n-1), n):
                scores = ascending[::-1]
                rows = f"{n}\n{' '.join(map(str, scores))}\n".encode()
                self.assertEqual(v.tournament(rows) is None, scores in possible)

    def test_graph_components_and_format(self):
        self.assertIsNone(v.graph(b"2 2\r\n1 2\r\n2 1\r\n1 2\r\n"))
        for graph in (b"", b"1 1\n1 1\n1 1", b"3 1\n1 2\n1 2", b"2 1\n1 2\n1 1",
                      b"2 1\n1 1\n1 2", b"2 1\n1 3\n1 2", b"2 1\n1 2 1 2"):
            self.assertIsNotNone(v.graph(graph))

    def test_decimal_queries_and_size(self):
        self.assertIsNone(v.fibonacci(b"1\n-" + b"1"*5000 + b"\n"))
        for data in (b"1\n+", b"1\n1.0", b"2\n3 4", b"0\n", b"1\n"+b"1"*5001):
            self.assertIsNotNone(v.fibonacci(data))
        self.assertIsInstance(v.fibonacci(b"1\n1\n"+b" "*1_000_000), v.ReviewRequired)
        over = v.fibonacci(b"1\n1\n"+b" "*1_048_576)
        self.assertIsInstance(over, str)
        self.assertNotIsInstance(over, v.ReviewRequired)

    def test_polygon_certificates(self):
        # A concave shape and an edge subdivided with a collinear vertex.
        self.assertIsNone(v.polygon(figure([(0,0),(1,0),(2,0),(2,2),(1,1),(0,2)])))
        for points in ([(0,0)], [(0,0),(1,0)], [(0,0),(2,2),(0,2),(2,0)],
                       [(0,0),(2,0),(1,0),(1,1)], [(1,1)]*3):
            self.assertIsInstance(v.polygon(figure(points)), v.ReviewRequired)
        self.assertNotIsInstance(v.polygon(figure([(0,0),(0,1),(1,1)], query=(10_001,0))),
                                 v.ReviewRequired)
        self.assertIsNotNone(v.polygon(figure([(0,0),(0,1),(1,1)], query=(10_001,0))))
        square = [(0,0),(2,0),(2,2),(0,2)]
        self.assertTrue(v.strictly_convex_order(square[2:]+square[:2]))
        self.assertTrue(v.strictly_convex_order(square[::-1]))
        self.assertFalse(v.strictly_convex_order([square[i] for i in (0,2,1,3)]))
        self.assertIsInstance(v.polygon(figure([(i, 0) for i in range(513)])), v.ReviewRequired)

    def test_register(self):
        self.assertEqual(len(v.VALIDATORS), 4)
        self.assertTrue(all(len(key) == 64 for key in v.VALIDATORS))


if __name__ == "__main__":
    unittest.main()
