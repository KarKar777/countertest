"""Choose hypotheses for Qwen and carry forward recent distinct inputs."""
import json

from .history import check_id, connect


GENERIC = (
    'Возьми минимальный допустимый случай и вычисли ожидаемый ответ по условию.',
    'Проверь равные значения или несколько допустимых вариантов, если условие их допускает.',
    'Проверь, зависит ли результат от порядка данных согласно условию.',
    'Проверь сочетание крайних и обычных значений в одном небольшом входе.',
    'Найди в решении допущение об устройстве входа и проверь разрешённый случай, где оно не выполняется.',
    'Если условие задаёт порог, сравни ближайшие допустимые значения по обе стороны и на самом пороге.',
    'Подбери маленький случай, где правильный ответ можно независимо получить полным перебором.',
    'Если условие допускает симметрию, примени её к примеру и опиши, как должен измениться ответ.',
    'Составь пример из двух простых частей, ответы для которых можно проверить отдельно. Проверь их сочетание.',
    'Сравни два допустимых входа, различающихся одним элементом. Вычисли, что именно должно измениться в ответе.',
)

def pair_context(pair):
    return check_id(pair, b'', {})


def choose_hint(pair, state, custom):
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
            if last is None and event.get('pair_context') == context and event.get('hint') in GENERIC:
                last = GENERIC.index(event['hint'])
            if not check_json or len(previous) >= 3 or len(data) > 200:
                continue
            settings = json.loads(check_json).get('settings')
            if settings and check_id(pair, data, settings) == identifier:
                previous.setdefault(b' '.join(data.split()), data.decode('utf-8', errors='replace'))

    strategy = custom or GENERIC[0 if last is None else (last + 1) % len(GENERIC)]
    return strategy, list(previous.values())
