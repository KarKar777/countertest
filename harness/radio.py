"""«Радио Байтик»: чекер с несколькими правильными ответами.

Ответ: мощность R и раскраска вышек в частоты 1/2. Правильных раскрасок обычно
много, а R можно печатать с любой точностью, поэтому сравнивать токены нельзя.

Оптимум считается независимо от эталона: R* = d*/2, где d* — наименьшее
расстояние, при котором граф «пары вышек на расстоянии <= d» перестаёт быть
двудольным. Рёбра добавляются по возрастанию точного квадрата расстояния в DSU
с чётностью; первое ребро, замыкающее нечётный цикл, даёт d*.
"""
from math import isfinite, sqrt
import re


STATEMENT = '8b0c8ca6e10ded6961cfd2687ba9208fd0377e9c89f75c10bdad0027c71247d4'
POWER_TOLERANCE = 1e-6
COLORING_SLACK = 2e-6
# Ответы ближе этого к границе допуска не объявляются ошибочными: результат
# зависит от округления печати и арифметики джаджа.
MARGIN = 1e-9
# Превышение мощности на e даёт нарушение раскраски до 2e, поэтому запас вдвое больше.
COLORING_MARGIN = 2.5e-9
REAL = re.compile(rb'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?')
INTEGER = re.compile(rb"[+-]?[0-9]+")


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


def parse_input(data):
    lines = lines_of(data)
    if not lines:
        raise ValueError('Пустой вход')
    n, = integers(lines[0], 1, 3, 1200)
    if len(lines) != n + 1:
        raise ValueError(f'Ожидалось строк с координатами: {n}')
    points = [tuple(integers(line, 2, -10**4, 10**4)) for line in lines[1:]]
    if len(set(points)) != n:
        raise ValueError('Координаты вышек должны быть различны')
    return points


def optimal_power(points):
    n = len(points)
    edges = sorted(
        ((points[i][0] - points[j][0]) ** 2 + (points[i][1] - points[j][1]) ** 2, i, j)
        for i in range(n) for j in range(i + 1, n))
    parent = list(range(n))
    parity = [0] * n  # цвет вершины относительно корня

    def find(v):
        path = []
        while parent[v] != v:
            path.append(v)
            v = parent[v]
        root, flip = v, 0
        for u in reversed(path):  # сжатие путей с накоплением чётности
            flip ^= parity[u]
            parity[u] = flip
            parent[u] = root
        return root

    for squared, i, j in edges:
        a, b = find(i), find(j)
        if a == b:
            if parity[i] == parity[j]:
                return sqrt(squared) / 2
        else:
            parent[a] = b
            parity[a] = parity[i] ^ parity[j] ^ 1
    raise AssertionError('При N >= 3 полный граф содержит треугольник')


def parse_output(output, n):
    tokens = output.split()
    if len(tokens) != n + 1:
        return None, f'Ожидалось {n + 1} токенов, получено {len(tokens)}'
    if not REAL.fullmatch(tokens[0]):
        return None, 'Мощность не является вещественным числом'
    power = float(tokens[0])
    if not isfinite(power):
        return None, 'Мощность не конечна'
    if any(token not in (b'1', b'2') for token in tokens[1:]):
        return None, 'Частоты должны быть 1 или 2'
    return (power, [token == b'1' for token in tokens[1:]]), None


def coloring_gap(points, colors, power):
    """Наибольшее нарушение: насколько пара одной частоты ближе 2R - 2e-6."""
    need = 2 * power - COLORING_SLACK
    if need <= 0:
        return 0.0
    need_squared = need * need
    worst = 0.0
    for i, (xi, yi) in enumerate(points):
        color = colors[i]
        for j in range(i + 1, len(points)):
            if colors[j] == color:
                squared = (xi - points[j][0]) ** 2 + (yi - points[j][1]) ** 2
                if squared < need_squared:
                    worst = max(worst, need - sqrt(squared))
    return worst


def assess(points, optimum, output):
    """('ok'|'wrong'|'borderline', пояснение) для одного вывода."""
    parsed, problem = parse_output(output, len(points))
    if parsed is None:
        return 'wrong', problem
    power, colors = parsed
    error = abs(power - optimum)
    if error > POWER_TOLERANCE + MARGIN:
        return 'wrong', f'Мощность {power:.12f}, оптимум {optimum:.12f}, погрешность {error:.3g}'
    gap = coloring_gap(points, colors, power)
    if gap > COLORING_MARGIN:
        return 'wrong', f'Две вышки одной частоты ближе 2R - 2e-6 на {gap:.3g}'
    if error > POWER_TOLERANCE or gap > 0:
        return 'borderline', f'Ответ на границе допуска: погрешность {error:.3g}, нарушение {gap:.3g}'
    return 'ok', f'Мощность {power:.12f} в допуске, раскраска корректна'


def match_difference(reference, solution):
    """Describe outputs already accepted by the semantic judge."""
    ref_power, *ref_colors = reference.split()
    sol_power, *sol_colors = solution.split()
    if ref_colors == sol_colors:
        colors = 'одинаковая раскраска'
    elif all(a != b for a, b in zip(ref_colors, sol_colors)):
        colors = 'полная замена 1↔2'
    else:
        colors = 'другая допустимая раскраска'
    return abs(float(ref_power) - float(sol_power)), colors


def judge(data, reference, candidate):
    try:
        points = parse_input(data)
    except ValueError as error:
        return 'inconclusive', f'Вход не прошёл проверку чекера: {error}'
    optimum = optimal_power(points)
    expected, why = assess(points, optimum, reference)
    if expected != 'ok':
        return 'inconclusive', f'Эталон не прошёл проверку чекера: {why}'
    actual, why = assess(points, optimum, candidate)
    if actual == 'wrong':
        return 'candidate', why
    if actual == 'borderline':
        return 'inconclusive', why
    return 'match', why
