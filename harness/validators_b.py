"""Валидация ввода по идентификаторам содержимого опубликованных условий 7–10."""

import re


INTEGER = re.compile(rb"[+-]?[0-9]+")
TOURNAMENT = "407c28e1120bdf51209fc2ed821aa1c3a0a5f3458999b40de63bb82b40133cfb"
GRAPH = "5945485e9df3258d5c97aef9327a3e80060e313297b5d578c28e34a42d198296"
FIBONACCI = "23b1a75f01a5f5d825094d316bcd6d153cf7d2675167880ecc35a391520c9eb7"
POLYGON = "92b77944172a90c6df1f66d722d87701148ce5be2aa2547ba0c1c0837d3eb317"


class ReviewRequired(str):
    """Структура проверена, но допустимость требует решения проверяющего."""


def integers(line, count, lower, upper):
    tokens = line.split()
    if len(tokens) != count:
        raise ValueError(f"Ожидалось целых чисел в строке: {count}")
    values = []
    max_digits = len(str(max(abs(lower), abs(upper))))
    for token in tokens:
        if not INTEGER.fullmatch(token):
            raise ValueError("Ожидалось целое число в десятичной записи")
        digits = token.lstrip(b"+-").lstrip(b"0") or b"0"
        if len(digits) > max_digits:
            raise ValueError(f"Целое число вне диапазона [{lower}, {upper}]")
        value = int(digits) * (-1 if token.startswith(b"-") else 1)
        if not lower <= value <= upper:
            raise ValueError(f"Целое число вне диапазона [{lower}, {upper}]")
        values.append(value)
    return values


def lines_of(data):
    # Разрешаем завершающие переводы строк и пробелы, но сохраняем границы строк.
    return data.rstrip(b" \r\n\t").splitlines()


def tournament(data):
    lines = lines_of(data)
    if len(lines) != 2:
        return "Ожидались две строки: число команд и список очков"
    try:
        n, = integers(lines[0], 1, 1, 100)
        scores = integers(lines[1], n, 0, 2 * (n - 1))
    except ValueError as error:
        return str(error)
    if scores != sorted(scores, reverse=True):
        return "Очки должны быть упорядочены по невозрастанию"
    if sum(scores) != n * (n - 1):
        return "Сумма очков должна равняться удвоенному числу матчей"
    # Each match distributes two integral points to its two endpoints. The
    # capacitated Hall criterion requires that every subset of k teams have
    # total capacity >= k*(k-1) for its internal matches. Checking the k
    # smallest scores is sufficient; integrality gives outcomes 0:2, 1:1, 2:0.
    points = 0
    for count, score in enumerate(reversed(scores), 1):
        points += score
        if points < count * (count - 1):
            return "Среди команд с наименьшими очками невозможно распределить очки внутренних матчей"
    return None


def graph(data):
    lines = lines_of(data)
    if not lines:
        return "Отсутствует заголовок графа"
    try:
        n, m = integers(lines[0], 2, 1, 100_000)
        if n < 2 or len(lines) != m + 2:
            return "Требуются N >= 2, ровно M строк рёбер и отдельная строка S T"
        parent = list(range(n + 1))
        rank = [0] * (n + 1)
        components = n

        def root(node):
            while node != parent[node]:
                parent[node] = parent[parent[node]]
                node = parent[node]
            return node

        for line in lines[1:-1]:
            a, b = integers(line, 2, 1, n)
            if a == b:
                return "Петли запрещены"
            u, v = root(a), root(b)
            if u != v:
                if rank[u] < rank[v]:
                    u, v = v, u
                parent[v] = u
                if rank[u] == rank[v]:
                    rank[u] += 1
                components -= 1
        s, t = integers(lines[-1], 2, 1, n)
    except ValueError as error:
        return str(error)
    if s == t:
        return "S и T должны различаться"
    if components != 1:
        return "Граф должен быть связным"
    return None


def fibonacci(data):
    if len(data) > 1024 * 1024:
        return "Размер входа превышает 1 МиБ"
    lines = lines_of(data)
    if not lines:
        return "Отсутствует число запросов"
    try:
        n, = integers(lines[0], 1, 1, 1_000_000)
    except ValueError as error:
        return str(error)
    if len(lines) != n + 1:
        return "Числу запросов должно соответствовать столько же отдельных строк"
    for line in lines[1:]:
        token = line.strip(b" \t")
        if not INTEGER.fullmatch(token):
            return "В строке запроса ожидалось одно целое число"
        if len(token) - int(token[:1] in (b"+", b"-")) > 5000:
            return "Число в запросе длиннее 5000 десятичных цифр"
    if len(data) > 1_000_000:
        return ReviewRequired("Требуется ручная проверка: условие указывает 1 Мб без уточнения единицы")
    return None


def cross(a, b, c):
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def intersect(a, b, c, d):
    if any(max(a[i], b[i]) < min(c[i], d[i]) or max(c[i], d[i]) < min(a[i], b[i])
           for i in (0, 1)):
        return False
    return cross(a, b, c) * cross(a, b, d) <= 0 and cross(c, d, a) * cross(c, d, b) <= 0


def strictly_convex_order(points):
    # Quick certificate for large strictly convex polygons. A constant turn
    # direction alone would also allow star polygons; compare actual hull order.
    ordered = sorted(points)

    def half(sequence):
        hull = []
        for point in sequence:
            while len(hull) >= 2 and cross(hull[-2], hull[-1], point) <= 0:
                hull.pop()
            hull.append(point)
        return hull[:-1]

    hull = half(ordered) + half(reversed(ordered))
    if len(hull) != len(points):
        return False
    i = points.index(ordered[0])
    rotated = points[i:] + points[:i]
    return rotated == hull or rotated == hull[:1] + hull[:0:-1]


def polygon(data):
    lines = lines_of(data)
    if not lines:
        return "Отсутствует заголовок многоугольника"
    try:
        head = lines[0].split()
        if len(head) != 3:
            return "В заголовке требуются N и две координаты"
        n, = integers(head[0], 1, 1, 90_000)
        integers(b" ".join(head[1:]), 2, -10_000, 10_000)
        if len(lines) != n + 1:
            return "Ожидалось ровно N строк вершин"
        points = [tuple(integers(line, 2, -10_000, 10_000)) for line in lines[1:]]
    except ValueError as error:
        return str(error)
    if n < 3 or len(set(points)) != n:
        return ReviewRequired("Требуется ручная проверка вырожденной фигуры или повторяющихся вершин")
    if n > 512:
        if strictly_convex_order(points):
            return None
        return ReviewRequired("Требуется ручная проверка простоты этого многоугольника")
    for i in range(n):
        a, b, c = points[i - 1], points[i], points[(i + 1) % n]
        if cross(a, b, c) == 0:
            overlap = (a[0] - b[0]) * (c[0] - b[0]) + (a[1] - b[1]) * (c[1] - b[1])
            if overlap > 0:
                return ReviewRequired("Требуется ручная проверка наложения соседних сторон")
    for i, a in enumerate(points):
        b = points[(i + 1) % n]
        for j in range(i + 2, n):
            if i == 0 and j == n - 1:
                continue
            if intersect(a, b, points[j], points[(j + 1) % n]):
                return ReviewRequired("Требуется ручная проверка пересечения несоседних сторон")
    return None


VALIDATORS = {TOURNAMENT: tournament, GRAPH: graph, FIBONACCI: fibonacci, POLYGON: polygon}
