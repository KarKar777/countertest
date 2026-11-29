"""Input constraints for six known statements, selected by their exact SHA-256."""
import re


MAX_BYTES = 15 * 1024**2
TOKEN = re.compile(rb'[^ \t]+')
DECIMAL = re.compile(rb'[0-9]+')
NONZERO = re.compile(rb'[1-9]')
FILENAME = re.compile(rb'[a-z]+')


class Invalid(ValueError):
    pass


class Rows:
    """Scan exact LF or CRLF rows without materializing an unbounded token list."""

    def __init__(self, data):
        if len(data) > MAX_BYTES:
            raise Invalid('Размер входа превышает лимит харнесса в 15 МиБ')
        self.data = data
        self.position = 0
        self.number = 0

    def bounds(self):
        self.number += 1
        start = self.position
        if start == len(self.data):
            raise Invalid(f'Отсутствует строка {self.number}')
        end = self.data.find(b'\n', start)
        if end < 0:
            end = len(self.data)
            self.position = end
        else:
            self.position = end + 1
            if end > start and self.data[end - 1] == 13:
                end -= 1
        return start, end

    def integers(self, count, low, high):
        start, end = self.bounds()
        values = []
        for match in TOKEN.finditer(self.data, start, end):
            left, right = match.span()
            if len(values) == count:
                raise Invalid(f'Лишнее число в строке {self.number}')
            sign = self.data[left]
            if sign in (43, 45):
                left += 1
            if not DECIMAL.fullmatch(self.data, left, right):
                raise Invalid(f'Ожидается десятичное целое в строке {self.number}')
            first = NONZERO.search(self.data, left, right)
            value = 0
            if first:
                if right - first.start() > len(str(high)):
                    raise Invalid(f'Число вне диапазона в строке {self.number}')
                value = int(self.data[first.start():right])
                if sign == 45:
                    value = -value
            if not low <= value <= high:
                raise Invalid(f'В строке {self.number} ожидаются числа от {low} до {high}')
            values.append(value)
        if len(values) != count:
            raise Invalid(f'В строке {self.number} ожидается чисел: {count}')
        return values

    def filename(self):
        start, end = self.bounds()
        if not 1 <= end-start <= 2000 or not FILENAME.fullmatch(self.data, start, end):
            raise Invalid(f'Имя файла в строке {self.number} должно содержать 1–2000 строчных латинских букв')
        return self.data[start:end]


def validator(parse):
    def validate(data):
        try:
            rows = Rows(data)
            parse(rows)
            if rows.position != len(data):
                return 'После последней строки ввода есть дополнительные данные'
        except Invalid as problem:
            return str(problem)
        return None
    return validate


@validator
def ambulance(rows):
    # Contradictory apartment information is explicitly permitted by this statement.
    rows.integers(5, 1, 10**6)


@validator
def gcd(rows):
    rows.integers(1, 1, 10**9)
    rows.integers(1, 1, 10**9)


@validator
def files(rows):
    count, = rows.integers(1, 1, 1000)
    names = set()
    for _ in range(count):
        name = rows.filename()
        if name in names:
            raise Invalid(f'Повтор имени в строке {rows.number}')
        names.add(name)
    k, = rows.integers(1, 1, 10)
    rows.integers(k, 1, count)


@validator
def knapsack(rows):
    count, _ = rows.integers(2, 1, 10000)
    if count > 100:
        raise Invalid('Число предметов превышает 100')
    rows.integers(count, 1, 100)
    rows.integers(count, 1, 100)


@validator
def counters(rows):
    count, = rows.integers(1, 1, 1000)
    for _ in range(count):
        start, _, end, _ = rows.integers(4, 0, 59)
        if start > 23 or end > 23:
            raise Invalid(f'Часы вне диапазона 0–23 в строке {rows.number}')


@validator
def internet(rows):
    rows.integers(1, 1, 10**9)
    rows.integers(31, 1, 10**9)


VALIDATORS = {
    'a29657f6dacb5d3a33e0d3cdc45bf3ebd2ea1e4c17375d4288c34a0f0afc50cb': ambulance,
    '0b6786afc24eba52caaf4cb1970e7133ef9731e1a25ed6a134c376ea7669a72a': gcd,
    'fc74c187321bb4ebe91324e5f650bf33ccdbec73249db4f8e274c69e5d916396': files,
    '4516173f6115730d9943110547894b76ed39b67169a07d46e36704842a328f11': knapsack,
    '1d4ea6ac4bd0dd10ae12e80413e56e6a79421ff725bb7316502305412915e81c': counters,
    '839bacea006efc303b4ebca9d9c09fa57e57d9182bd83e59a9a0c4894fdb5142': internet,
}
