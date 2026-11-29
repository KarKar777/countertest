"""Input validators for the on-site round (problems 1, 3, 4, 5) and the
multiple-answer judge for «НГУ-стройка». Selected by the statement's SHA-256.

A validator returns None (input admissible), a rejection reason (str) or
ReviewRequired (structure is fine, admissibility needs a human decision).
"""
import re

from .validators_b import ReviewRequired, lines_of


MERGE_SORT = '49d9a501086fda5a58434cbcdf000dd63706af1fba155a0eba836d10417358b2'
RED_BLACK = '5ac39081bc12fc3c40a35b4eb548f675302ce313f7e6140e65b707fd9ae8e771'
CONSTRUCTION = 'acd20c3f333873fddae98913149528190e039a9bf8f4ebb2bd016bbeb5965010'
SEGMENTS = '85ade94d5fcb9872c113e582de552ab625be59924e664f7725310556a6c3d54e'

INTEGER = re.compile(rb'[+-]?[0-9]+')
INT32 = (-2**31, 2**31 - 1)
OVERLAP_BUDGET = 5_000_000  # pairwise box comparisons before giving up on the disjointness check


class Invalid(ValueError):
    pass


class Tokens:
    def __init__(self, data):
        self.items = data.split()
        self.position = 0

    def word(self, what):
        if self.position >= len(self.items):
            raise Invalid(f'Вход закончился, ожидалось: {what}')
        token = self.items[self.position]
        self.position += 1
        return token

    def integer(self, low, high, what):
        token = self.word(what)
        if not INTEGER.fullmatch(token) or len(token) > 25:
            raise Invalid(f'{what}: ожидалось целое число, получено {token[:20]!r}')
        value = int(token)
        if not low <= value <= high:
            raise Invalid(f'{what} = {value} вне диапазона [{low}, {high}]')
        return value

    def end(self):
        if self.position != len(self.items):
            raise Invalid('После конца ввода есть лишние данные')


def checked(parse):
    def validate(data):
        try:
            return parse(data)
        except Invalid as problem:
            return str(problem)
    validate.__name__ = parse.__name__
    return validate


@checked
def merge_sort(data):
    # Python solutions read the statement's two lines with input(), so the line layout is enforced.
    lines = lines_of(data)
    if not lines:
        raise Invalid('Пустой вход')
    first = Tokens(lines[0])
    n = first.integer(0, 10**6, 'N')
    first.end()
    if n == 0:
        # The statement still has a second (empty) line; a solution calling input() twice needs it.
        raw = data.replace(b'\r\n', b'\n')
        parts = raw[:-1].split(b'\n') if raw.endswith(b'\n') else raw.split(b'\n')
        if len(parts) < 2:
            raise Invalid('При N = 0 нужна вторая (пустая) строка: в условии массив всегда на второй строке')
        if any(part.strip() for part in parts[1:]):
            raise Invalid('При N = 0 вторая строка должна быть пустой')
        return None
    if len(lines) != 2:
        raise Invalid('Ожидались ровно две строки: N и массив')
    values = Tokens(lines[1])
    for index in range(n):
        values.integer(-10**9, 10**9, f'a[{index + 1}]')
    values.end()
    return None


@checked
def red_black(data):
    tokens = Tokens(data)
    n = tokens.integer(0, 10**5, 'N')
    if n == 0:
        tokens.end()
        return None
    root = tokens.integer(1, n, 'root')
    children = {}
    wide_key = False
    for _ in range(n):
        number = tokens.integer(1, n, 'Number')
        if number in children:
            raise Invalid(f'Вершина {number} описана дважды')
        key = tokens.integer(-10**18, 10**18, f'Key вершины {number}')
        wide_key = wide_key or not INT32[0] <= key <= INT32[1]
        sons = []
        for side in ('Left', 'Right'):
            token = tokens.word(side)
            sons.append(None if token == b'null' else Tokens(token).integer(1, n, f'{side} вершины {number}'))
        if tokens.word('Color') not in (b'R', b'B'):
            raise Invalid(f'Цвет вершины {number} должен быть R или B')
        children[number] = sons
    tokens.end()
    parent = {}
    for node, sons in children.items():
        for son in sons:
            if son is None:
                continue
            if son == root or son in parent or son == node:
                raise Invalid(f'Вершина {son} имеет больше одного родителя или является корнем')
            parent[son] = node
    seen, stack = {root}, [root]
    while stack:
        for son in children[stack.pop()]:
            if son is not None and son not in seen:
                seen.add(son)
                stack.append(son)
    if len(seen) != n:
        raise Invalid('Не все вершины достижимы из корня: граф не является деревом')
    if wide_key:
        return ReviewRequired('Ключи вне int32: условие не задаёт диапазон ключей')
    return None


def parse_blocks(data):
    tokens = Tokens(data)
    n = tokens.integer(1, 10**5, 'N')
    w = tokens.integer(1, 10**4, 'W')
    length = tokens.integer(1, 10**4, 'L')
    blocks = []
    for index in range(1, n + 1):
        x1, y1, z1, x2, y2, z2 = (tokens.integer(0, limit, f'{name} блока {index}') for name, limit in (
            ('x1', w), ('y1', length), ('z1', 10**9), ('x2', w), ('y2', length), ('z2', 10**9)))
        if not (x1 < x2 and y1 < y2 and z1 < z2):
            raise Invalid(f'Блок {index}: нужно x1 < x2, y1 < y2, z1 < z2')
        blocks.append((x1, y1, z1, x2, y2, z2))
    tokens.end()
    return w, length, blocks


def sweep_work(blocks, axis):
    """How many pairwise comparisons a sweep along `axis` would need (O(n log n))."""
    import heapq
    ends, work = [], 0
    for low, high in sorted((b[axis], b[axis + 3]) for b in blocks):
        while ends and ends[0] <= low:
            heapq.heappop(ends)
        work += len(ends)
        heapq.heappush(ends, high)
    return work


@checked
def construction(data):
    _, _, blocks = parse_blocks(data)
    # Sweep along the axis with the fewest overlapping intervals (stacked slabs: z, rows: x...).
    axis = min((0, 1, 2), key=lambda a: sweep_work(blocks, a))
    if sweep_work(blocks, axis) > OVERLAP_BUDGET:
        return ReviewRequired('Слишком много пересечений по всем осям, непересечение блоков не проверено полностью')
    others = [a for a in (0, 1, 2) if a != axis]
    order = sorted(range(len(blocks)), key=lambda i: blocks[i][axis])
    active = []
    for i in order:
        box = blocks[i]
        active = [j for j in active if blocks[j][axis + 3] > box[axis]]
        for j in active:
            other = blocks[j]
            if all(box[a] < other[a + 3] and other[a] < box[a + 3] for a in others):
                raise Invalid(f'Блоки {j + 1} и {i + 1} пересекаются')
        active.append(i)
    return None


@checked
def segments(data):
    tokens = Tokens(data)
    t = tokens.integer(1, 10**4, 't')
    total = 0
    for case in range(1, t + 1):
        n = tokens.integer(2, 2 * 10**5, f'n в наборе {case}')
        total += n
        if total > 2 * 10**5:
            raise Invalid('Сумма n превышает 2·10^5')
        for index in range(n):
            tokens.integer(0, 2**18 - 1, f'a[{index + 1}] в наборе {case}')
    tokens.end()
    return None


def assess_construction(w, length, blocks, output):
    """('ok'|'wrong', answer, reason). answer is 'NO' or the block count."""
    tokens = output.split()
    if not tokens or tokens[0] not in (b'YES', b'NO'):
        return 'wrong', None, 'Первым словом должно быть YES или NO'
    if tokens[0] == b'NO':
        return ('ok', 'NO', 'NO') if len(tokens) == 1 else ('wrong', None, 'После NO есть лишние данные')
    if len(tokens) < 2 or not INTEGER.fullmatch(tokens[1]):
        return 'wrong', None, 'После YES ожидалось число блоков'
    count = int(tokens[1])
    if count < 1 or len(tokens) != count + 2:
        return 'wrong', None, f'Ожидалось {count} номеров блоков, получено {len(tokens) - 2}'
    if not all(INTEGER.fullmatch(token) for token in tokens[2:]):
        return 'wrong', None, 'Номера блоков должны быть целыми числами'
    chosen = [int(token) for token in tokens[2:]]
    if len(set(chosen)) != count or not all(1 <= index <= len(blocks) for index in chosen):
        return 'wrong', None, 'Номера блоков должны быть различными и от 1 до N'
    picked = [blocks[index - 1] for index in chosen]
    bottom, top = max(b[2] for b in picked), min(b[5] for b in picked)
    if bottom >= top:
        return 'wrong', None, 'У выбранных блоков нет общего горизонтального слоя ненулевой толщины'
    # The blocks are disjoint and all contain the slab, so their projections are disjoint:
    # the slab is covered exactly when the areas add up to W*L.
    area = sum((b[3] - b[0]) * (b[4] - b[1]) for b in picked)
    if area != w * length:
        return 'wrong', None, f'Слой [{bottom}, {top}] покрыт площадью {area} из {w * length}'
    return 'ok', count, f'{count} блоков образуют слой [{bottom}, {top}]'


def judge_construction(data, reference, candidate):
    try:
        w, length, blocks = parse_blocks(data)
    except Invalid as error:
        return 'inconclusive', f'Вход не прошёл проверку чекера: {error}'
    status, expected, why = assess_construction(w, length, blocks, reference)
    if status != 'ok':
        return 'inconclusive', f'Эталон не прошёл проверку чекера: {why}'
    status, actual, why = assess_construction(w, length, blocks, candidate)
    if status != 'ok':
        return 'candidate', why
    if actual == expected:
        return 'match', why
    if actual != 'NO' and (expected == 'NO' or actual < expected):
        return 'inconclusive', f'Решение нашло корректный ответ лучше эталона: {actual} против {expected}'
    return 'candidate', f'Решение ответило {actual}, эталон {expected}'


VALIDATORS = {MERGE_SORT: merge_sort, RED_BLACK: red_black, CONSTRUCTION: construction, SEGMENTS: segments}
JUDGES = {CONSTRUCTION: judge_construction}
