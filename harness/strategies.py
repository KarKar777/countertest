"""Universal strategy pool for the Qwen counter-test hunt.

Every strategy is task-independent: it names a property of the input and how to
use it, never a concrete problem. A strategy has a kind (what failure it aims at)
and a response format: small hand-computed inputs go as `input`, large or
adversarial inputs as a Python `generator`.
"""
from dataclasses import dataclass
import random
import re


@dataclass(frozen=True)
class Strategy:
    key: str
    kind: str          # WA (wrong answer), TL (time limit), RE (runtime error)
    title: str         # short label for the terminal
    prompt: str
    response_format: str = 'input'
    weight: float = 1.0

    @property
    def focus(self):
        return 'answer' if self.kind in ('WA', 'ML') else 'resources'

    @property
    def label(self):
        return f'{self.kind}·{self.title}'


SMALL = ' Вход должен быть маленьким, чтобы правильный ответ можно было вычислить вручную; вычисли его в hypothesis.'
LARGE = ' Используй максимально допустимые размеры там, где это помогает гипотезе.'

POOL = (
    # Wrong answer on small, hand-checkable inputs.
    Strategy('min', 'WA', 'минимальный случай',
             'Возьми минимальный допустимый случай: наименьшие размеры, нули, единицы, пустые части, если условие их допускает.' + SMALL),
    Strategy('equal', 'WA', 'равные значения',
             'Сделай много равных значений или ключей: проверь строгие и нестрогие сравнения и обработку дубликатов.' + SMALL),
    Strategy('order', 'WA', 'порядок данных',
             'Подай данные в отсортированном, обратном или «пилообразном» порядке и проверь, зависит ли ответ решения от порядка.' + SMALL),
    Strategy('bounds-small', 'WA', 'граничные значения',
             'Поставь значения на границы диапазонов из условия (минимум, максимум, отрицательные, ноль) в маленьком входе.' + SMALL),
    Strategy('off-by-one', 'WA', 'ошибка на единицу',
             'Найди в solution_source границы циклов, сравнения < против <=, обработку первого и последнего элемента и построй вход, где это важно.' + SMALL),
    Strategy('degenerate', 'WA', 'вырожденная структура',
             'Построй вырожденную структуру: один элемент, цепочка, звезда, все объекты совпадают по одной координате, всё на одной прямой.' + SMALL),
    Strategy('multitest', 'WA', 'сброс между наборами',
             'Если во входе несколько наборов или запросов, проверь, сбрасывает ли решение состояние между ними: поставь простой набор после сложного.' + SMALL),
    Strategy('assumption', 'WA', 'скрытое допущение',
             'Найди в решении допущение об устройстве входа (связность, уникальность, порядок, положительность) и проверь допустимый случай, где оно ложно.' + SMALL),
    Strategy('diff', 'WA', 'сравнить код с эталоном',
             'Сравни solution_source с reference_source по шагам: найди ветку или формулу, где они расходятся, и построй вход, который туда попадает.' + SMALL, weight=2.0),
    Strategy('trace', 'WA', 'мысленный прогон',
             'Придумай три разных крошечных входа, мысленно выполни оба кода на каждом и выбери тот, где ответы различаются.' + SMALL, weight=1.5),
    Strategy('ties', 'WA', 'равенство на границе',
             'Построй случай, где ответ определяется точным равенством: касание, равные расстояния, равные ключи, граница интервала включена или нет.' + SMALL),
    Strategy('answer-extreme', 'WA', 'крайний ответ',
             'Построй вход, где правильный ответ крайний: ноль, минус один или «невозможно», максимум или все элементы.' + SMALL),
    # Wrong answer on big inputs (overflow, precision, structure at scale).
    Strategy('overflow', 'WA', 'переполнение', 'Подбери данные, на которых суммы, произведения или счётчики в solution_source выходят '
             'за 32-битный диапазон или теряют точность, а эталон считает верно.' + LARGE, 'generator', 1.5),
    Strategy('precision', 'WA', 'точность', 'Если есть вещественные вычисления или деления, подбери данные, где погрешность или '
             'сравнение с eps в solution_source даёт другой ответ.' + LARGE, 'generator', 0.7),
    Strategy('random-max', 'WA', 'большой случайный', 'Сгенерируй большой случайный вход с фиксированным seed и структурой, '
             'которая нарушает допущения решения (много равных, отсортированные куски, крайние значения).', 'generator'),
    # Time limit: worst case for the solution, while the reference stays fast.
    Strategy('worst-case', 'TL', 'худший случай', 'Оцени по коду сложность solution_source, найди квадратичную, экспоненциальную '
             'или повторную работу и построй максимальный вход, где она проявляется сильнее всего.' + LARGE, 'generator', 2.0),
    Strategy('adversarial', 'TL', 'неудобная структура', 'Построй структуру, на которой решение работает дольше всего: '
             'длинная цепочка, звезда, все значения равны, отсортированный порядок, много одинаковых запросов.' + LARGE, 'generator', 1.5),
    Strategy('io-heavy', 'TL', 'объём ввода-вывода', 'Сделай вход и ответ максимального объёма: медленное чтение, '
             'конкатенация строк или вывод по одному числу могут не уложиться в лимит.' + LARGE, 'generator', 0.7),
    # Runtime error: bounds, recursion depth, empty containers.
    Strategy('array-bounds', 'RE', 'размер массива', 'Сверь размеры массивов и констант в solution_source с ограничениями условия '
             '(например, 10002 вместо 100002) и индексы вида -1 или n; построй вход на максимальных значениях, '
             'где произойдёт выход за границы.' + LARGE, 'generator', 2.0),
    Strategy('recursion', 'RE', 'глубокая рекурсия', 'Если в решении есть рекурсия, построй структуру максимальной глубины '
             '(цепочка, вырожденное дерево): у Python предел около 1000 вызовов, у C++ ограничен стек.' + LARGE, 'generator', 1.5),
    Strategy('empty', 'RE', 'пустые данные', 'Проверь пустые или минимальные части входа, если условие их допускает: n=0, пустая строка, '
             'один элемент; решение может обратиться к пустому контейнеру или делить на ноль.' + SMALL, 'input'),
    Strategy('memory-profile', 'ML', 'профиль памяти',
             'Построй репрезентативный допустимый набор для проверки пространственной сложности. '
             'Сохрани воспроизводимость и ограничения условия, оцени ожидаемый правильный ответ.',
             'generator'),
)

REVIEW = Strategy('review', 'WA', 'находка ревьюера',
                  'Ревьюер отметил подозрительное место в solution_source (см. ниже). Построй допустимый вход, '
                  'который проходит через это место и даёт ответ, отличный от эталона.' + SMALL, weight=3.0)

KINDS = ('WA', 'TL', 'RE', 'ML')


def weights_for(pair, findings, focus=None):
    """Kind weights: base split, nudged by the solution language and by --focus."""
    # Tuned on the first 56 live attempts: small WA inputs rarely broke anything, TL/RE did.
    kind = {'WA': 0.8, 'TL': 0.65, 'RE': 0.55, 'ML': 0.4}
    if pair.language == 'py':
        kind['TL'] += 0.15          # Python solutions often lose on time first
    if re.search(rb'\b[0-9]{4,}\b', pair.candidate) and not re.search(rb'\b[0-9]{4,}\b', pair.reference):
        kind['RE'] += 0.2           # hard-coded sizes only in the solution
    if findings:
        kind['WA'] += 0.2
    if focus:
        for name in kind:
            kind[name] = 3.0 if name == focus else 0.3
    return kind


def choose(pair, rng, findings=(), recent=(), focus=None):
    """Weighted random strategy; avoids the last few keys used for this pair."""
    kinds = weights_for(pair, findings, focus)
    options = list(POOL) + ([REVIEW] if findings else [])
    blocked = set(recent[-3:])
    pool = [s for s in options if s.key not in blocked] or options
    if not focus:
        tried = {s.kind for s in (*POOL, REVIEW) if s.key in recent}
        unexplored = [s for s in pool if s.kind not in tried]
        if unexplored:
            pool = unexplored
    totals = [kinds[s.kind] * s.weight for s in pool]
    return rng.choices(pool, weights=totals, k=1)[0]


def describe_pool():
    return '\n'.join(f'  {s.label:<28} {s.response_format:<9} вес {s.weight}' for s in (*POOL, REVIEW))


def new_rng(seed=None):
    return random.Random(seed)
