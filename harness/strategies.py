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
    kind: str          # WA (wrong answer), TL (time limit), RE (runtime error), ML (memory limit)
    title: str         # short label for the terminal
    prompt: str
    response_format: str = 'input'
    weight: float = 1.0
    repeat: int = 1    # >1: run the generator with this many seeds

    @property
    def focus(self):
        return {'WA': 'answer', 'TL': 'timing', 'RE': 'resources', 'ML': 'memory'}[self.kind]

    @property
    def label(self):
        return f'{self.kind}·{self.title}'


S = ' Маленький вход, ответ посчитай вручную.'
L = ' Максимальные размеры.'
STRESS = (' Используй модуль random без seed (random.randint, random.choice); харнесс запустит генератор '
          'много раз с разными seed, и каждый запуск должен печатать другой полный допустимый тест.')

PACK = ('Если формат допускает несколько наборов, упакуй в один вход максимум случайных маленьких наборов '
        '(размеры 1–8, значения из маленького диапазона) в пределах ограничений на их число и сумму размеров; '
        'иначе — один маленький случайный набор.')

POOL = (
    # Wrong answer, small inputs.
    Strategy('min', 'WA', 'минимум', 'Сравни пустой объект и минимальный непустой, если оба допустимы. Уточни точные токены ожидаемого вывода.' + S),
    Strategy('equal', 'WA', 'равные', 'Много равных значений или ключей: строгие и нестрогие сравнения.' + S),
    Strategy('order', 'WA', 'порядок', 'Отсортированный, обратный или пилообразный порядок данных.' + S),
    Strategy('bounds', 'WA', 'границы', 'Значения на границах диапазонов: минимум, максимум, ноль, отрицательные.' + S),
    Strategy('off-by-one', 'WA', '±1', 'Ошибка на единицу: границы циклов, < против <=, первый и последний элемент.' + S),
    Strategy('degenerate', 'WA', 'вырожденный', 'Вырожденная структура: один элемент, цепочка, звезда, всё на одной прямой.' + S),
    Strategy('multitest', 'WA', 'мультитест', 'Если формат допускает мультитест, выбери B с известным ответом. Перед ним поставь A, заполняющий состояние, которое B читает до перезаписи.' + S),
    Strategy('assumption', 'WA', 'допущение', 'Допустимый случай, ломающий допущение решения о входе.' + S),
    Strategy('diff', 'WA', 'код vs эталон', 'Найди ветку, где код решения расходится с эталоном, и попади в неё.' + S, weight=2.0),
    Strategy('trace', 'WA', 'прогон', 'Мысленно прогони оба кода на трёх крошечных входах и верни тот, где ответы разные.' + S, weight=1.5),
    Strategy('ties', 'WA', 'равенство', 'Разбери точное равенство порогу и ближайшие допустимые значения с обеих сторон. Для событий с общей координатой проверь, что означает касание по условию.' + S),
    Strategy('extreme-answer', 'WA', 'крайний ответ', 'Правильный ответ крайний: 0, -1, «невозможно», максимум.' + S),
    Strategy('two', 'WA', 'два-три объекта', 'Ровно два или три объекта в самой неудобной конфигурации.' + S),
    Strategy('signs', 'WA', 'знаки', 'Смесь отрицательных, нулевых и положительных значений, если разрешено.' + S),
    Strategy('dup-order', 'WA', 'дубли+порядок', 'Равные значения в разных позициях: выбор среди равных и устойчивость.' + S),
    Strategy('split', 'WA', 'границы разбиения',
             'Возьми длину около степени двойки и разные перемешанные значения. Проследи границы обеих частей и из какого буфера читается каждый элемент.' + S),
    Strategy('invariant', 'WA', 'глобальное условие',
             'Сохрани все соседние сравнения, нарушив одно требование между удалёнными элементами. Остальные свойства оставь верными.' + S),
    Strategy('first-feasible', 'WA', 'первый допустимый',
             'Создай два допустимых ответа разного качества. Помести худший первым в порядке обхода решения и докажи лучший.' + S),
    Strategy('witness', 'WA', 'восстановление',
             'Пусть оптимум достигается поздно или перед неудачной итерацией. Проверь, что выведенные объекты допустимы и дают напечатанное значение.' + S),
    Strategy('oracle', 'WA', 'малый перебор',
             'Возьми малые объекты над двумя-тремя различимыми значениями. Вычисли ответ перебором по определению, выбери вход с нарушением условия.' + S),
    # Wrong answer, large inputs.
    Strategy('cutoff', 'WA', 'ограниченный перебор',
             'Найди предел окна или числа сохранённых кандидатов. Помести единственный оптимум за пределом и проверь, что другие проходы его тоже пропускают.',
             'generator'),
    Strategy('overflow', 'WA', 'переполнение', 'Суммы или произведения выходят за int32 в решении.' + L, 'generator', 1.5),
    Strategy('precision', 'WA', 'точность', 'Проверь границы поиска и разрядность напечатанного числа. Выбери допустимый масштаб с дробным ответом и вычисли ошибку относительно допуска.' + L, 'generator', 0.7),
    Strategy('random-max', 'WA', 'большой случайный', 'Большой случайный вход с повторами и крайними значениями.', 'generator'),
    # Time limit.
    Strategy('worst-case', 'TL', 'худший случай', 'Найди операцию внутри цикла: вставку со сдвигом, копирование, очистку или обход. Увеличь и число вызовов, и объём работы каждого.' + L,
             'generator', 2.0),
    Strategy('adversarial', 'TL', 'неудобная структура',
             'Восстанови выбор опоры, включая приоритет равных и фиксированный seed. Сохраняй большой остаток после каждого разбиения и проверь ранний выход.' + L, 'generator', 1.5),
    Strategy('pruning', 'TL', 'ранний выход',
             'Найди условие отсечения по текущему ответу. Построй малый пример, где три итерации подряд продолжают дорогой поиск, затем масштабируй его.',
             'generator'),
    Strategy('branching', 'TL', 'ветвление поиска',
             'Заполни обе ветви поиска разными состояниями. Сделай отсечение возможным только глубоко и повтори такой запрос много раз.',
             'generator'),
    Strategy('distinct-states', 'TL', 'различные состояния',
             'Определи ключ дедупликации. Построй данные, где почти каждая операция создаёт новое состояние, и оцени их число.',
             'generator'),
    Strategy('many-queries', 'TL', 'много запросов', 'Максимум запросов или наборов, каждый заставляет решение работать заново.' + L,
             'generator'),
    Strategy('io-heavy', 'TL', 'ввод-вывод', 'Максимальный объём ввода и вывода.' + L, 'generator', 0.6),
    # Runtime error.
    Strategy('array-bounds', 'RE', 'размер массива', 'Массивы или константы решения меньше ограничений — выйди за них.' + L,
             'generator', 2.0),
    Strategy('recursion', 'RE', 'рекурсия', 'Построй допустимую цепочку рекурсивных вызовов. Сохрани прохождение ранних проверок и сравни глубину с эталоном.' + L,
             'generator', 1.5),
    Strategy('index-edge', 'RE', 'индекс -1/n', 'Обращение к индексу -1 или n на крайнем элементе.' + S),
    Strategy('empty', 'RE', 'пусто', 'Найди операцию, требующую непустой результат. Подбери минимальный допустимый вход, где поиск ничего не находит и выполнение доходит до операции.' + S),
    # Many random small cases packed into one input (multitest formats): thousands of checks per request.
    Strategy('pack', 'WA', 'пакет мультитеста', PACK + ' Используй модуль random.', 'generator', 4.0),
    Strategy('memory-profile', 'ML', 'профиль памяти',
             'Посчитай размеры таблицы и байты на ячейку. Увеличь параметры в произведении, сохрани малое число входных объектов, если возможно. Сравни с лимитом и эталоном.',
             'generator'),
    Strategy('memory-peak', 'ML', 'пик памяти',
             'Посчитай одновременно живые версии, копии и временные буферы. Построй допустимый вход с пиком выше лимита, на котором эталон помещается в память.',
             'generator'),
)

def sampling(count):
    return Strategy('sampling', 'WA', 'начальный стресс',
                    'Сгенерируй разнообразные малые входы по условию. ' + PACK + STRESS,
                    'generator', repeat=count)


REVIEW = Strategy('review', 'WA', 'находка ревьюера', 'Построй вход, проходящий через строку из находки ревьюера.' + S, weight=3.0)
REVIEW_MODES = {
    'input': REVIEW,
    'generator': Strategy('review-generator', 'WA', 'генератор по коду',
                          'Построй один воспроизводимый допустимый вход нужной длины. '
                          'Проверь математический признак, из-за которого ответы различаются.', 'generator'),
    'benchmark': Strategy('review-benchmark', 'TL', 'сложность по коду',
                          'Найди дорогую операцию и условие её отсечения. Сохрани дорогую ветвь на многих шагах, учитывая выбор среди равных. '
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


PACK_SHARE = 0.2   # one pack request checks thousands of small cases, so it gets a share of its own


def choose(pair, rng, findings=(), recent=(), focus=None):
    """Pick a strategy after the initial random sampling stage (pack has a fixed share)."""
    pack = [s for s in POOL if s.key == 'pack']
    explored = {s.kind for s in (*POOL, *REVIEW_MODES.values()) if s.key in recent} >= set(KINDS)
    if pack and explored and focus in (None, 'WA') and recent[-1:] != ['pack'] and rng.random() < PACK_SHARE:
        return pack[0]
    kinds = weights_for(pair, findings, focus)
    options = list(POOL) + ([REVIEW] if findings else [])
    blocked = set(recent[-3:])
    pool = [s for s in options if s.key not in blocked] or options
    if not focus:
        tried = {s.kind for s in (*POOL, *REVIEW_MODES.values()) if s.key in recent}
        unexplored = [s for s in pool if s.kind not in tried]
        if unexplored:
            pool = unexplored           # every kind gets one try before the shares apply
    present = sorted({s.kind for s in pool})
    kind = rng.choices(present, weights=[kinds.get(k, 0.05) for k in present], k=1)[0]
    members = [s for s in pool if s.kind == kind]
    return rng.choices(members, weights=[s.weight for s in members], k=1)[0]


def automatic_strategy(pair, rng, findings, recent):
    """Use a code-review finding when available, covering each kind before repeats."""
    if not recent and findings:
        return findings.pop(0)
    tried = {s.kind for s in (*POOL, *REVIEW_MODES.values()) if s.key in recent}
    for kind in KINDS:
        if kind in tried:
            continue
        for index, (strategy, _) in enumerate(findings):
            if strategy.kind == kind:
                return findings.pop(index)
        if kind == 'TL':
            return REVIEW_MODES['benchmark'], None
        members = [s for s in POOL if s.kind == kind and s.key != 'pack']
        return rng.choices(members, weights=[s.weight for s in members], k=1)[0], None
    if findings:
        return findings.pop(0)
    return choose(pair, rng, recent=recent), None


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
