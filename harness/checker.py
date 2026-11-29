"""Checker and validator extensions. Validators return a reason on rejection."""
from hashlib import sha256
import re


from . import radio, validators_a, validators_b, validators_final
from .validators_b import ReviewRequired


VERSION = 'semantic-and-validity-4'
VALIDATORS = {**validators_a.VALIDATORS, **validators_b.VALIDATORS, radio.STATEMENT: radio.validate,
              **validators_final.VALIDATORS}
CHECKERS = {}
# Judges see the input and both outputs and return (verdict, reason) themselves.
JUDGES = {radio.STATEMENT: radio.judge, **validators_final.JUDGES}


def tournament(data, output):
    count, *scores = map(int, data.split())
    if count < 1 or count > 100 or len(scores) != count:
        raise ValueError('Некорректный формат входа турнира')
    rows = [line.split() for line in output.strip().splitlines()]
    if len(rows) != count or any(len(row) != count for row in rows):
        return None
    if any(cell not in (b'0', b'1', b'2') for row in rows for cell in row):
        return None
    table = [list(map(int, row)) for row in rows]
    if [sum(row) for row in table] != scores:
        return None
    if any(table[i][i] for i in range(count)):
        return None
    if any(table[i][j] + table[j][i] != 2 for i in range(count) for j in range(i)):
        return None
    return True


def fur_manager(data, output):
    count_token, *tokens = data.split()
    count = int(count_token)
    names = tokens[:count]
    block_count, *destinations = map(int, tokens[count:])
    if (not 1 <= count <= 1000 or not 1 <= block_count <= 10
            or len(destinations) != block_count or set(destinations) - set(range(1, count + 1))):
        raise ValueError('Некорректный формат входа файлового менеджера')
    keys = iter(output.split())
    current = 0
    costs = []
    for destination in destinations:
        size = next(keys, b'')
        if not re.fullmatch(rb'[0-9]{1,8}', size):
            return None
        cost = int(size)
        block = []
        for _ in range(cost):
            key = next(keys, None)
            if key is None:
                return None
            block.append(key)
        offset = 0
        while offset < len(block):
            key = block[offset]
            offset += 1
            if key == b'down':
                current = (current + 1) % count
            elif key == b'up':
                current = (current - 1) % count
            elif key == b'Alt':
                letters = []
                while offset < len(block) and re.fullmatch(rb'[a-z]', block[offset]):
                    letters.append(block[offset])
                    offset += 1
                prefix = b''.join(letters)
                for step in range(count):
                    index = (current + step) % count
                    if names[index].startswith(prefix):
                        current = index
                        break
            else:
                return None
        if current != destination - 1:
            return None
        costs.append(cost)
    return costs if next(keys, None) is None else None


def compare(pair, data, reference, candidate, semantics):
    judge = JUDGES.get(sha256(pair.statement.encode()).hexdigest()) if semantics else None
    if judge is not None:
        return judge(data, reference, candidate)
    checker = CHECKERS.get(sha256(pair.statement.encode()).hexdigest()) if semantics else None
    if checker is None:
        return ('match', 'Выводы совпадают по токенам') if reference.split() == candidate.split() else (
            'candidate', 'Выводы различаются по токенам')
    try:
        expected = checker(data, reference)
        actual = checker(data, candidate)
    except (ValueError, IndexError) as error:
        return 'inconclusive', str(error)
    if expected is None:
        return 'inconclusive', 'Вывод эталона не прошёл семантическую проверку'
    if actual is None:
        return 'candidate', 'Вывод решения не прошёл семантическую проверку'
    if actual == expected:
        return 'match', 'Оба вывода прошли семантическую проверку'
    if any(observed < reference for observed, reference in zip(actual, expected)):
        return 'inconclusive', 'Решение нашло путь короче эталона'
    return 'candidate', 'Решение нашло более длинный путь, чем эталон'


CHECKERS.update({
    'fc74c187321bb4ebe91324e5f650bf33ccdbec73249db4f8e274c69e5d916396': fur_manager,
    '407c28e1120bdf51209fc2ed821aa1c3a0a5f3458999b40de63bb82b40133cfb': tournament,
})
