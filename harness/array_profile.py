"""Reproducible input contracts for the interval benchmarks."""
import random

from .auto_review import ReviewUnavailable, parse_intervals

COUNT = 32
SIZE = 4096
PROFILES = ('permutations', 'uniform8', 'uniform18')


def instruction(profile, seed):
    recipe = ('Для каждого массива заново создай list(range(4096)) и вызови rng.shuffle(row).'
              if profile == 'permutations' else
              f'Для каждого элемента последовательно вызови rng.randrange({256 if profile == "uniform8" else 262144}).')
    return (f'Точный воспроизводимый профиль {profile}. Один раз до циклов создай '
            f'rng = random.Random({seed}). Напечатай t={COUNT}, затем для каждого из {COUNT} '
            f'массивов напечатай n={SIZE} и массив. {recipe} Не выполняй других вызовов rng.')


def validate(profile, seed, data):
    try:
        rows = parse_intervals(data)
    except ValueError as error:
        lines = data.splitlines()
        if lines and lines[0].strip() == str(COUNT).encode():
            for i in range(COUNT):
                first = 1 + 2 * i
                if first + 1 >= len(lines) or lines[first].strip() != str(SIZE).encode():
                    break
                actual = len(lines[first + 1].split())
                if actual != SIZE:
                    raise ValueError(f'Массив {i + 1}: после n={SIZE} в строке значений '
                                     f'{actual} чисел вместо {SIZE}.') from error
        raise
    except ReviewUnavailable as error:
        raise ValueError('В stdout есть целое число, которое не удалось разобрать.') from error
    if len(rows) != COUNT:
        raise ValueError(f'Ожидалось {COUNT} массивов, получено {len(rows)}.')
    unique = len(set(map(tuple, rows)))
    if unique != COUNT:
        raise ValueError(f'Из {COUNT} массивов уникальны {unique}, ожидалось {COUNT}.')
    rng = random.Random(seed)
    for number, row in enumerate(rows, 1):
        if len(row) != SIZE:
            raise ValueError(f'Массив {number}: длина {len(row)}, ожидалось {SIZE}.')
        if profile == 'permutations':
            expected = list(range(SIZE))
            rng.shuffle(expected)
        else:
            bound = 256 if profile == 'uniform8' else 262144
            expected = [rng.randrange(bound) for _ in range(SIZE)]
        if row != expected:
            idx = next(i for i in range(SIZE) if row[i] != expected[i])
            raise ValueError(f'Массив {number}, индекс {idx}: получено {row[idx]}, '
                             f'ожидалось {expected[idx]} по профилю {profile}, seed={seed}.')
    return {'rows': COUNT, 'size': SIZE, 'unique_rows': unique,
            'min': min(map(min, rows)), 'max': max(map(max, rows))}
