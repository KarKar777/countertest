"""Verify candidate inputs and answers against the five supported statements."""
from dataclasses import dataclass
from hashlib import sha256
import math
import re

from . import radio as radio_checker


class InvalidInput(ValueError):
    pass


class ReviewUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class Review:
    confirmed: bool
    reason: str
    validity: str = ''


def integers(data):
    tokens = data.split()
    if any(not re.fullmatch(rb'[+-]?[0-9]+', token) for token in tokens):
        raise InvalidInput('Ожидались целые числа.')
    try:
        return list(map(int, tokens))
    except ValueError:
        raise ReviewUnavailable from None


def sorting(data):
    size, *values = integers(data)
    if size != len(values) or not 0 <= size <= 10**6 or any(abs(value) > 10**9 for value in values):
        raise InvalidInput('Число элементов или значения выходят за ограничения сортировки.')
    expected = sorted(values)
    return lambda output: integers(output) == expected


def radio(data):
    try:
        points = radio_checker.parse_input(data)
    except ValueError as error:
        raise InvalidInput(str(error)) from None
    optimum = radio_checker.optimal_power(points)

    def correct(output):
        verdict, _ = radio_checker.assess(points, optimum, output)
        if verdict == 'borderline':
            raise ReviewUnavailable
        return verdict == 'ok'

    return correct


def red_black(data):
    tokens = data.split()
    size, = integers(tokens[0])
    if not 0 <= size <= 10**5 or len(tokens) != (2 + 5 * size if size else 1):
        raise InvalidInput('Размер дерева не совпадает с числом описаний.')
    if size == 0:
        return lambda output: output.split() == [b'YES']
    root, = integers(tokens[1])
    nodes = {}
    for i in range(2, len(tokens), 5):
        number, key = integers(b' '.join(tokens[i:i + 2]))
        left, right = (0 if token == b'null' else integers(token)[0] for token in tokens[i + 2:i + 4])
        color = tokens[i + 4]
        if (not 1 <= number <= size or number in nodes or color not in (b'R', b'B')
                or any(token != b'null' and not 1 <= child <= size
                       for token, child in zip(tokens[i + 2:i + 4], (left, right)))):
            raise InvalidInput('Некорректный номер, ссылка или цвет вершины.')
        nodes[number] = key, left, right, color
    if root not in nodes:
        raise InvalidInput('Корень отсутствует в описании.')

    valid = nodes[root][3] == b'B'
    stack = [(root, -math.inf, math.inf, False, 0)]
    seen = set()
    leaf_depth = None
    while stack:
        number, lower, upper, parent_red, depth = stack.pop()
        if not number:
            if leaf_depth is None:
                leaf_depth = depth
            valid &= depth == leaf_depth
            continue
        if number in seen:
            raise InvalidInput('У дерева есть цикл или вершина с несколькими родителями.')
        seen.add(number)
        key, left, right, color = nodes[number]
        red = color == b'R'
        valid &= lower < key < upper and not (parent_red and red)
        depth += not red
        stack.extend(((left, lower, key, red, depth), (right, key, upper, red, depth)))
    if len(seen) != size:
        raise InvalidInput('Не все вершины достижимы из корня.')
    expected = b'YES' if valid else b'NO'
    return lambda output: output.split() == [expected]


def roof(data):
    count, width, length, *coords = integers(data)
    if not (1 <= count <= 10**5 and 1 <= width <= 10**4 and 1 <= length <= 10**4
            and len(coords) == 6 * count):
        raise InvalidInput('Размеры здания или число блоков выходят за ограничения.')
    blocks = list(zip(*(coords[i::6] for i in range(6))))
    area = {}
    levels = {}
    for index, (x, y, z, u, v, w) in enumerate(blocks, 1):
        if not (0 <= x < u <= width and 0 <= y < v <= length and 0 <= z < w <= 10**9):
            raise InvalidInput('Координаты блока выходят за допустимые границы.')
        area[index] = (u - x) * (v - y)
        levels.setdefault(z, []).append(index)
        levels.setdefault(w, []).append(-index)

    active = set()
    covered = 0
    minimum = None
    comparisons = 0
    for height in sorted(levels):
        for index in sorted(levels[height]):
            if index < 0:
                active.remove(-index)
                covered -= area[-index]
                continue
            x, y, _, u, v, _ = blocks[index - 1]
            comparisons += len(active)
            if comparisons > 2_000_000:
                raise ReviewUnavailable
            for other in active:
                a, b, _, c, d, _ = blocks[other - 1]
                if max(x, a) < min(u, c) and max(y, b) < min(v, d):
                    raise InvalidInput('Два блока пересекаются внутренними объёмами.')
            active.add(index)
            covered += area[index]
        if covered == width * length and (minimum is None or len(active) < minimum):
            minimum = len(active)

    def correct(output):
        if minimum is None:
            return output.split() == [b'NO']
        answer, rest = output.split(maxsplit=1)
        count, *selected = integers(rest)
        if (answer != b'YES' or count != minimum or len(selected) != count
                or len(set(selected)) != count or any(i not in area for i in selected)):
            return False
        return (sum(area[i] for i in selected) == width * length
                and max(blocks[i - 1][2] for i in selected) < min(blocks[i - 1][5] for i in selected))

    return correct


def attains_array_maximum(row, maximum):
    """An interval reaching the upper bound must contain maximum and XOR to it under its mask."""
    earliest = {0: 0}
    prefix = 0
    last_max = -1
    for right, value in enumerate(row):
        prefix ^= value & maximum
        if value == maximum:
            last_max = right
        # The left endpoint must include the maximum and leave room for two values.
        if earliest.get(prefix ^ maximum, len(row)) <= min(last_max, right - 1):
            return True
        earliest.setdefault(prefix, right + 1)
    return False


INTERVAL_STATEMENT = '85ade94d5fcb9872c113e582de552ab625be59924e664f7725310556a6c3d54e'


def parse_intervals(data):
    numbers = integers(data)
    if not numbers:
        raise InvalidInput('Во входе нет числа наборов.')
    count, *values = numbers
    if not 1 <= count <= 10**4 or not 2 <= len(values) - count <= 2 * 10**5:
        raise InvalidInput('Число наборов или суммарная длина массивов выходят за ограничения.')
    arrays = []
    pos = 0
    for _ in range(count):
        if pos >= len(values):
            raise InvalidInput('Во входе не хватает наборов.')
        size = values[pos]
        end = pos + 1 + size
        if not 2 <= size <= 2 * 10**5 or end > len(values):
            raise InvalidInput('Длина массива не соответствует ограничению или входу.')
        row = values[pos + 1:end]
        if any(not 0 <= value < 2**18 for value in row):
            raise InvalidInput('Значение элемента выходит за ограничения.')
        arrays.append(row)
        pos = end
    if pos != len(values):
        raise InvalidInput('Во входе есть лишние числа.')
    return arrays


def intervals(data):
    remaining_work = 4_000_000
    expected = []
    for values in parse_intervals(data):
        # Removing consecutive zeroes preserves XOR and max. Keep one zero so
        # a neighbouring singleton can still extend to an interval of length two.
        row = [value for i, value in enumerate(values) if value or i == 0 or values[i - 1]]
        upper = max(row)
        if attains_array_maximum(row, upper):
            expected.append(upper)
            continue
        remaining_work -= len(row)**2
        if remaining_work < 0:
            raise ReviewUnavailable
        best = 0
        for start, first in enumerate(row):
            maximum = xor = first
            for end in range(start + 1, len(row)):
                value = row[end]
                maximum = max(maximum, value)
                xor ^= value
                best = max(best, xor & maximum)
        expected.append(best)
    return lambda output: integers(output) == expected


CHECKS = {
    '49d9a501086fda5a58434cbcdf000dd63706af1fba155a0eba836d10417358b2': sorting,
    radio_checker.STATEMENT: radio,
    '5ac39081bc12fc3c40a35b4eb548f675302ce313f7e6140e65b707fd9ae8e771': red_black,
    'acd20c3f333873fddae98913149528190e039a9bf8f4ebb2bd016bbeb5965010': roof,
    INTERVAL_STATEMENT: intervals,
}


def review(pair, data, result):
    verify = CHECKS.get(sha256(pair.statement.encode()).hexdigest())
    if verify is None:
        return None
    try:
        correct = verify(data)
    except ReviewUnavailable:
        return None
    except (IndexError, ValueError) as error:
        reason = str(error) if isinstance(error, InvalidInput) else 'Вход не соответствует формату задачи.'
        return Review(False, reason)

    def accepts(run):
        try:
            return 'stdout' in run and correct(run['stdout'].encode())
        except (ValueError, OverflowError):
            return False

    reference, solution = result.get('reference', {}), result.get('solution', {})
    if reference.get('status') != 'ok':
        return None
    try:
        if not accepts(reference):
            return None
        status = solution.get('status')
        if status in EXECUTION_FAILURES:
            return Review(True, f'{EXECUTION_FAILURES[status]}: решение получило {status}.',
                          'Эталонный ответ подтверждён чекером задачи.')
        if status != 'ok':
            return None
        if accepts(solution):
            return Review(False, 'Ответ решения допустим по условию.')
    except ReviewUnavailable:
        return None
    return Review(True, 'Ответ решения не прошёл независимую проверку по условию.',
                  'Формат и ограничения входа проверены по условию.')


EXECUTION_FAILURES = {'cpu_timeout': 'TL', 'memory_limit': 'ML', 'runtime_error': 'RE'}


def review_candidate(pair, data, result):
    """Review a wrong answer or a recorded execution failure."""
    decision = review(pair, data, result)
    if decision is not None:
        return decision
    status = result.get('solution', {}).get('status')
    if (status in EXECUTION_FAILURES and result.get('input_status') == 'validated'
            and result.get('reference', {}).get('status') == 'ok'):
        return Review(True, f'{EXECUTION_FAILURES[status]}: эталон завершился, решение получило {status}.',
                      'Вход прошёл валидатор условия.')
    return None
