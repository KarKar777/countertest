"""Output checker for «НГУ-стройка»."""
import re


STATEMENT = 'acd20c3f333873fddae98913149528190e039a9bf8f4ebb2bd016bbeb5965010'
INTEGER = re.compile(rb'[+-]?[0-9]+')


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
