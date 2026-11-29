"""Universal strategy pool for the Qwen counter-test hunt.

Every strategy is one short, task-independent sentence: a property of the input
and how to use it. Short prompts keep Qwen's answers short, which is what makes a
request fast. Small inputs are returned as `input`; large or adversarial ones as a
Python `generator`. `stress` strategies ask for a random generator of small tests
that the harness runs many times with different seeds (one request, dozens of tests).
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
    repeat: int = 1    # >1: run the generator with this many seeds

    @property
    def focus(self):
        if self.key == 'review-benchmark':
            return 'timing'
        return {'WA': 'answer', 'ML': 'memory'}.get(self.kind, 'resources')

    @property
    def label(self):
        return f'{self.kind}·{self.title}'


S = ' Маленький вход, ответ посчитай вручную.'
L = ' Максимальные размеры.'
STRESS = (' Используй модуль random без seed (random.randint, random.choice); харнесс запустит генератор '
          'много раз с разными seed, и каждый запуск должен печатать другой полный допустимый тест.')

POOL = (
    # Wrong answer, small inputs.
    Strategy('min', 'WA', 'минимум', 'Минимальный допустимый случай: наименьшие размеры, нули, единицы.' + S),
    Strategy('equal', 'WA', 'равные', 'Много равных значений или ключей: строгие и нестрогие сравнения.' + S),
    Strategy('order', 'WA', 'порядок', 'Отсортированный, обратный или пилообразный порядок данных.' + S),
    Strategy('bounds', 'WA', 'границы', 'Значения на границах диапазонов: минимум, максимум, ноль, отрицательные.' + S),
    Strategy('off-by-one', 'WA', '±1', 'Ошибка на единицу: границы циклов, < против <=, первый и последний элемент.' + S),
    Strategy('degenerate', 'WA', 'вырожденный', 'Вырожденная структура: один элемент, цепочка, звезда, всё на одной прямой.' + S),
    Strategy('multitest', 'WA', 'мультитест', 'Несколько наборов подряд: решение может не сбрасывать состояние.' + S),
    Strategy('assumption', 'WA', 'допущение', 'Допустимый случай, ломающий допущение решения о входе.' + S),
    Strategy('diff', 'WA', 'код vs эталон', 'Найди ветку, где код решения расходится с эталоном, и попади в неё.' + S, weight=2.0),
    Strategy('trace', 'WA', 'прогон', 'Мысленно прогони оба кода на трёх крошечных входах и верни тот, где ответы разные.' + S, weight=1.5),
    Strategy('ties', 'WA', 'равенство', 'Ответ решается точным равенством: касание, равные расстояния, граница включена или нет.' + S),
    Strategy('extreme-answer', 'WA', 'крайний ответ', 'Правильный ответ крайний: 0, -1, «невозможно», максимум.' + S),
    Strategy('two', 'WA', 'два-три объекта', 'Ровно два или три объекта в самой неудобной конфигурации.' + S),
    Strategy('signs', 'WA', 'знаки', 'Смесь отрицательных, нулевых и положительных значений, если разрешено.' + S),
    Strategy('dup-order', 'WA', 'дубли+порядок', 'Равные значения в разных позициях: выбор среди равных и устойчивость.' + S),
    # Stress: one generator, many seeds.
    Strategy('stress', 'WA', 'стресс', 'Генератор случайных маленьких тестов (размеры до 8, значения до 10).' + STRESS,
             'generator', 5.0, repeat=40),
    Strategy('stress-edge', 'WA', 'стресс границ',
             'Генератор случайных маленьких тестов со значениями у границ диапазонов и повторами.' + STRESS,
             'generator', 3.0, repeat=40),
    # Wrong answer, large inputs.
    Strategy('overflow', 'WA', 'переполнение', 'Суммы или произведения выходят за int32 в решении.' + L, 'generator', 1.5),
    Strategy('precision', 'WA', 'точность', 'Вещественные вычисления: погрешность или eps меняют ответ.' + L, 'generator', 0.7),
    Strategy('random-max', 'WA', 'большой случайный', 'Большой случайный вход с повторами и крайними значениями.', 'generator'),
    # Time limit.
    Strategy('worst-case', 'TL', 'худший случай', 'Найди квадратичную или повторную работу решения и построй худший вход.' + L,
             'generator', 2.0),
    Strategy('adversarial', 'TL', 'неудобная структура',
             'Цепочка, звезда, все равны или отсортировано — где решение работает дольше всего.' + L, 'generator', 1.5),
    Strategy('many-queries', 'TL', 'много запросов', 'Максимум запросов или наборов, каждый заставляет решение работать заново.' + L,
             'generator'),
    Strategy('io-heavy', 'TL', 'ввод-вывод', 'Максимальный объём ввода и вывода.' + L, 'generator', 0.6),
    # Runtime error.
    Strategy('array-bounds', 'RE', 'размер массива', 'Массивы или константы решения меньше ограничений — выйди за них.' + L,
             'generator', 2.0),
    Strategy('recursion', 'RE', 'рекурсия', 'Рекурсия максимальной глубины: цепочка (Python ~1000 вызовов, стек C++).' + L,
             'generator', 1.5),
    Strategy('index-edge', 'RE', 'индекс -1/n', 'Обращение к индексу -1 или n на крайнем элементе.' + S),
    Strategy('empty', 'RE', 'пусто', 'Пустые части или n=0/1, если разрешено: пустой контейнер, деление на ноль.' + S),
    Strategy('memory-profile', 'ML', 'профиль памяти',
             'Построй репрезентативный допустимый набор для проверки пространственной сложности. '
             'Сохрани воспроизводимость и ограничения условия, оцени ожидаемый правильный ответ.',
             'generator'),
)

def sampling(count):
    return Strategy('sampling', 'WA', 'начальный стресс',
                    'Сгенерируй разнообразные малые входы по условию.' + STRESS,
                    'generator', repeat=count)


REVIEW = Strategy('review', 'WA', 'находка ревьюера', 'Построй вход, проходящий через строку из находки ревьюера.' + S, weight=3.0)
REVIEW_MODES = {
    'input': REVIEW,
    'generator': Strategy('review-generator', 'WA', 'генератор по коду',
                          'Построй один воспроизводимый допустимый вход нужной длины. '
                          'Проверь математический признак, из-за которого ответы различаются.', 'generator'),
    'stress': Strategy('review-stress', 'WA', 'перебор по коду',
                       'Варьируй только свойство, которое выделил ревьюер. '
                       'Выбирай небольшие входы, для которых можно посчитать ответ перебором.' + STRESS,
                       'generator', repeat=12),
    'benchmark': Strategy('review-benchmark', 'TL', 'сложность по коду',
                          'Построй допустимый вход, на котором частота дорогой операции максимальна. '
                          'Сопоставь сложность решения и эталона.', 'generator'),
}

KINDS = ('WA', 'TL', 'RE', 'ML')


def weights_for(pair, findings, focus=None):
    """Share of each failure kind (the kind is drawn first, then a strategy inside it).

    Measured on 284 live attempts: WA got 80% of the picks but produced no accepted hack,
    TL produced all three (3-4, 4-4, 5-5). Weighting each strategy separately let the 17
    WA strategies outvote the 3 TL ones, so the kind is now chosen on its own.
    """
    kind = {'WA': 0.33, 'TL': 0.35, 'RE': 0.22, 'ML': 0.10}
    if pair.language == 'py':
        kind['TL'] += 0.10          # Python solutions often lose on time first
    if re.search(rb'\b[0-9]{4,}\b', pair.candidate) and not re.search(rb'\b[0-9]{4,}\b', pair.reference):
        kind['RE'] += 0.10          # hard-coded sizes only in the solution
    if findings:
        kind['WA'] += 0.10          # the reviewer's findings are WA strategies
    if focus:
        kind = {name: (0.85 if name == focus else 0.05) for name in kind}
    return kind


STRESS_SHARE = 0.25   # one stress request runs 40 tests, so it gets a fixed share of its own


def choose(pair, rng, findings=(), recent=(), focus=None):
    """Stress with a fixed share; otherwise a kind by its share, then a strategy of that kind."""
    stress = [s for s in POOL if s.repeat > 1 and s.key not in recent[-1:]]
    explored = {s.kind for s in (*POOL, REVIEW) if s.key in recent} >= set(KINDS)
    if stress and (explored or focus) and focus in (None, 'WA') and rng.random() < STRESS_SHARE:
        return rng.choices(stress, weights=[s.weight for s in stress], k=1)[0]
    kinds = weights_for(pair, findings, focus)
    options = list(POOL) + ([REVIEW] if findings else [])
    blocked = set(recent[-3:])
    pool = [s for s in options if s.key not in blocked] or options
    if not focus:
        tried = {s.kind for s in (*POOL, REVIEW) if s.key in recent}
        unexplored = [s for s in pool if s.kind not in tried]
        if unexplored:
            pool = unexplored           # every kind gets one try before the shares apply
    present = sorted({s.kind for s in pool})
    kind = rng.choices(present, weights=[kinds.get(k, 0.05) for k in present], k=1)[0]
    members = [s for s in pool if s.kind == kind]
    return rng.choices(members, weights=[s.weight for s in members], k=1)[0]


SEED_CALL = re.compile(r'^(\s*)(?:random\.)?seed\s*\(.*\)\s*$', re.M)
OWN_RNG = re.compile(r'\bRandom\s*\(\s*[^()]*\)')


def seeded(source, seed):
    """Generator source for one stress run: our seed first, Qwen's own seeds overridden.

    random.seed(...) lines are disabled and random.Random(<anything>) instances get our seed,
    so every run prints a different test even if Qwen hard-coded a seed.
    """
    body = SEED_CALL.sub(r'\1pass', source)
    body = OWN_RNG.sub(f'Random({seed})', body)
    return f'import random as _harness_random\n_harness_random.seed({seed})\n{body}'


def describe_pool():
    return '\n'.join(f'  {s.label:<26} {s.response_format:<9} вес {s.weight:<4} {s.prompt}' for s in (*POOL, REVIEW))


def new_rng(seed=None):
    return random.Random(seed)
