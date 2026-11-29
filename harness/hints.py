"""Choose hypotheses for Qwen and carry forward recent distinct inputs."""
from hashlib import sha256
import json

from . import auto_review
from .history import check_id, connect


GENERIC = (
    'Проверь минимальные допустимые размеры и простой ответ.',
    'Проверь равные значения или несколько допустимых вариантов, если условие их допускает.',
    'Проверь, влияет ли перестановка элементов на правильный ответ.',
    'Проверь сочетание крайних и обычных значений в одном небольшом входе.',
    'Проверь две группы данных с разными свойствами и вычисли ответ для каждой.',
)

BY_TASK = {
    auto_review.sorting: (
        'Проверь слияние при нечётной длине, когда две половины разного размера.',
        'Проверь повторы по обе стороны разбиения. Подсчитай кратность каждого элемента.',
        'Проверь смесь отрицательных чисел, нулей и положительных чисел.',
        'Проверь обратный порядок и чередование больших и маленьких элементов.',
        'Проверь массив длины 0 или 1. Для пустого массива сохрани вторую пустую строку.',
    ),
    auto_review.radio: (
        'Проверь симметричное расположение вышек с несколькими одинаковыми расстояниями.',
        'Проверь небольшой нечётный цикл в графе близости и вычисли мощность, при которой он появляется.',
        'Проверь две компактные группы вышек на большом расстоянии друг от друга.',
        'Проверь точки на одной прямой с неодинаковыми промежутками.',
        'Проверь почти равные расстояния на целочисленной сетке. Учти допуск мощности и правила раскраски.',
    ),
    auto_review.red_black: (
        'Проверь глобальный порядок ключей в поддеревьях, даже когда все непосредственные дети упорядочены.',
        'Проверь равенство чёрных высот на ветвях разной длины.',
        'Проверь допустимое дерево, где чёрная вершина имеет чёрного родителя.',
        'Проверь корректное дерево с корнем, номер которого отличается от 1.',
        'Проверь разные ключи и номера вершин. Переставь строки описаний, сохранив то же дерево.',
    ),
    auto_review.roof: (
        'Проверь два непересекающихся яруса с разным числом блоков в полном перекрытии.',
        'Проверь блоки, соприкасающиеся только на границе высот. Перекрытие должно иметь ненулевую толщину.',
        'Проверь два разных минимальных набора. Считай любой допустимый оптимальный набор правильным.',
        'Проверь план с незакрытой полосой или углом и сравни покрытие каждого яруса.',
        'Проверь ярус, где несколько блоков начинаются и заканчиваются на общей высоте без пересечения объёмов.',
    ),
    auto_review.intervals: (
        'Проверь случаи, где оптимальный отрезок строго внутри массива.',
        'Проверь, как повторяющиеся максимумы влияют на XOR при чётной и нечётной кратности.',
        'Проверь нули и числа с непересекающимися битами.',
        'Проверь несколько наборов разной длины в одном входе. Вычисли каждый ответ перебором.',
        'Проверь случаи, где добавление нового максимума меняет маску и оптимальный отрезок.',
    ),
}


def pair_context(pair):
    return check_id(pair, b'', {})


def choose_hint(pair, state, custom):
    verifier = auto_review.CHECKS.get(sha256(pair.statement.encode()).hexdigest())
    options = BY_TASK.get(verifier, GENERIC)
    context = pair_context(pair)
    last = None
    previous = {}
    with connect(state) as db:
        rows = db.execute("""
            SELECT e.result, c.id, c.input, c.result
            FROM provider_events e
            LEFT JOIN checks c ON c.id = json_extract(e.result, '$.id') AND c.pair = e.pair
            WHERE e.pair = ? AND json_type(e.result, '$.mock') = 'false'
            ORDER BY e.event_id DESC LIMIT 30
        """, (pair.id,))
        for event_json, identifier, data, check_json in rows:
            event = json.loads(event_json)
            if last is None and event.get('pair_context') == context and event.get('hint') in options:
                last = options.index(event['hint'])
            if not check_json or len(previous) >= 3 or len(data) > 200:
                continue
            settings = json.loads(check_json).get('settings')
            if settings and check_id(pair, data, settings) == identifier:
                previous.setdefault(b' '.join(data.split()), data.decode('utf-8', errors='replace'))

    strategy = custom or options[0 if last is None else (last + 1) % len(options)]
    return strategy, list(previous.values())
