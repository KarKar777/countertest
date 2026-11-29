"""Use the organizers' OpenAI-compatible API for generation and code review."""
import ipaddress
import json
import os
import re
import time
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


MODEL = 'Qwen/Qwen3-Coder-Next'
OFFICIAL_HOST = 'hack-contest.hse-hack-club.ru'
RESPONSE_FORMATS = ('input', 'generator')
BODY_LIMIT = 2 * 1024**2
DEFAULT_TOKEN_FILE = Path('.secrets/participant.token')
FINISH_REASONS = ('stop', 'length', 'content_filter', 'tool_calls', 'function_call')
FENCE_OPEN = re.compile(r'```(?:json)?[ 	]*', re.IGNORECASE)


class ProviderError(ValueError):
    retry_after = 0.0


def retry_after_seconds(header):
    if not header:
        return 0.0
    value = header.strip()
    try:
        if value.isascii() and value.isdecimal():
            return float(int(value))
        date = parsedate_to_datetime(value)
        return max(0.0, date.timestamp() - time.time()) if date.tzinfo else 0.0
    except (ValueError, TypeError, OverflowError, OSError):
        return 0.0


class CompletionFormatError(ProviderError):
    """The model returned content that cannot be used for this request."""


class TruncatedCompletion(CompletionFormatError):
    """An unusable completion that reached the model output limit."""


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def validate_endpoint(mock):
    default = '' if mock else f'https://{OFFICIAL_HOST}'
    base = urlsplit(os.environ.get('QWEN_BASE_URL') or default)
    if not base.netloc or base.username is not None or base.password is not None or base.query or base.fragment:
        raise ProviderError('Укажите адрес API в QWEN_BASE_URL')
    if mock:
        try:
            loopback = ipaddress.ip_address(base.hostname).is_loopback
        except ValueError:
            loopback = base.hostname == 'localhost'
        if not loopback or base.scheme not in ('http', 'https'):
            raise ProviderError('Подставной API допускает только loopback')
    elif base.scheme != 'https' or base.hostname != OFFICIAL_HOST or base.port not in (None, 443):
        raise ProviderError(f'Для ключа команды нужен официальный HTTPS origin {OFFICIAL_HOST}')
    path = base.path.rstrip('/')
    if not path.endswith('/v1'):
        path += '/v1'
    return urlunsplit((base.scheme, base.netloc, path + '/chat/completions', '', ''))


class DuplicateKey(ValueError):
    pass


def unique_object(fields):
    parsed = {}
    for key, value in fields:
        if key in parsed:
            raise DuplicateKey
        parsed[key] = value
    return parsed


def reject_constant(_literal):
    raise ValueError


def parse_completion(raw, response_format='input'):
    # Diagnostics use shape and offsets only. The response can mirror request data.
    details = [f'байт={len(raw)}']

    finish = None

    def error(stage, cause):
        error_type = ProviderError if stage == 'ответ API' else CompletionFormatError
        if error_type is CompletionFormatError and finish == 'length':
            error_type = TruncatedCompletion
        return error_type(f"Ответ Qwen не разобран на этапе «{stage}» ({', '.join(details)}). Причина — {cause}.")

    def read_json(value, stage):
        try:
            # Some models put literal line breaks inside a quoted stdin string.
            multiline = stage == 'кандидат' and response_format == 'input'
            if multiline and re.search(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', value):
                raise ValueError
            return json.loads(value, strict=not multiline, object_pairs_hook=unique_object,
                              parse_constant=reject_constant)
        except DuplicateKey:
            raise error(stage, 'повторяющийся ключ JSON') from None
        except json.JSONDecodeError as failure:
            raise error(stage, f'ошибка JSON в строке {failure.lineno}, столбец {failure.colno}') from None
        except (ValueError, RecursionError):
            raise error(stage, 'некорректный JSON') from None

    envelope = read_json(raw, 'ответ API')
    choices = envelope.get('choices') if isinstance(envelope, dict) else None
    if not isinstance(choices, list):
        raise error('ответ API', 'отсутствует список choices')
    details.append(f'choices={len(choices)}')
    if len(choices) != 1 or not isinstance(choices[0], dict):
        raise error('ответ API', 'ожидался один вариант ответа')
    choice = choices[0]
    finish = choice.get('finish_reason')
    if finish in FINISH_REASONS:
        details.append(f'finish_reason={finish}')
    message = choice.get('message')
    if not isinstance(message, dict):
        raise error('сообщение', 'отсутствует объект message')
    content = message.get('content')
    if not isinstance(content, str):
        kind = type(content).__name__ if 'content' in message else 'отсутствует'
        raise error('сообщение', f'ожидался текст в content, тип={kind}')
    details.append(f'символов content={len(content)}')
    if message.get('reasoning_content'):
        details.append('отдельное поле reasoning')
    body = content.strip()
    if body.startswith('<think>'):
        details.append('обёртка think')
        reasoning, close, body = body[len('<think>'):].partition('</think>')
        if not close or '<think>' in reasoning:
            raise error('сообщение', 'незавершённая или вложенная обёртка think')
        body = body.strip()
    if body.startswith('```'):
        details.append('обёртка Markdown')
        opening, _, remainder = body.partition('\n')
        payload, separator, closing = remainder.rpartition('\n')
        opening = opening.rstrip()
        plain_fence = response_format == 'plain' and opening.lower() in ('```text', '```plain')
        if not (FENCE_OPEN.fullmatch(opening) or plain_fence) or not separator or closing.strip() != '```':
            raise error('сообщение', 'ожидался один завершённый блок ответа')
        body = payload.removesuffix('\r')

    if response_format == 'plain':
        if body.lstrip().startswith('{'):
            return parse_completion(raw, 'input')
        parsed = re.fullmatch(
            r'((?:(?:HYPOTHESIS|REFERENCE|SOLUTION):[^\r\n]*\r?\n)*)'
            r'BEGIN_INPUT\r?\n(.*?)\r?\nEND_INPUT', body, re.DOTALL)
        if not parsed:
            markers = re.findall(r'^(BEGIN_INPUT|END_INPUT)\r?$', body, re.MULTILINE)
            block = re.search(r'^BEGIN_INPUT\r?\n(.*?)\r?\nEND_INPUT\Z', body, re.MULTILINE | re.DOTALL)
            if markers == ['BEGIN_INPUT', 'END_INPUT'] and block:
                try:
                    return block[1].encode(), body[:block.start()].strip()[:500]
                except UnicodeError:
                    raise error('кандидат', 'поле не кодируется в UTF-8') from None
            raise error('кандидат', 'ожидался блок BEGIN_INPUT/END_INPUT')
        header, data = parsed.groups()
        if re.search(r'(?m)^(?:BEGIN_INPUT|END_INPUT)\r?$', data):
            raise error('кандидат', 'ожидался ровно один блок входа')
        predictions = dict(line.split(':', 1) for line in header.split('\n')[:-1])
        idea = predictions.get('HYPOTHESIS', '').strip() or 'Qwen вернул вход без пояснения'
        if predictions.get('REFERENCE') and predictions.get('SOLUTION'):
            idea = (f'Прогноз: reference={predictions["REFERENCE"].strip()}; '
                    f'solution={predictions["SOLUTION"].strip()}. {idea}')
        try:
            return data.encode(), idea
        except UnicodeError:
            raise error('кандидат', 'поле не кодируется в UTF-8') from None

    if response_format == 'self_hint':
        proposal = read_json(body, 'подсказка')
        if not isinstance(proposal, dict) or set(proposal) != {'hint'}:
            raise error('подсказка', 'ожидался объект с полем hint')
        hint = proposal['hint']
        if hint is None:
            return None
        if not isinstance(hint, str) or not hint.strip():
            raise error('подсказка', 'ожидалась непустая строка или null')
        try:
            hint.encode('utf-8')
        except UnicodeError:
            raise error('подсказка', 'поле hint не кодируется в UTF-8') from None
        return hint.strip()

    if response_format == 'review':
        review = read_json(body, 'ревью')
        if not isinstance(review, dict) or review.keys() != {'findings'}:
            raise error('ревью', 'ожидался объект с полем findings')
        findings = review['findings']
        if not isinstance(findings, list):
            raise error('ревью', 'ожидался список findings')
        for finding in findings:
            required = {'line', 'explanation', 'fix'}
            if not isinstance(finding, dict) or not required <= finding.keys() <= required | {'test_mode'}:
                raise error('ревью', 'ожидались поля line, explanation, fix и опциональный test_mode')
            if finding.get('test_mode', 'input') not in ('input', 'generator', 'stress', 'benchmark'):
                raise error('ревью', 'неизвестный test_mode')
            if type(finding['line']) is not int or finding['line'] < 1:
                raise error('ревью', 'номер строки должен быть положительным целым числом')
            for field in ('explanation', 'fix'):
                value = finding[field]
                if not isinstance(value, str) or not value.strip():
                    raise error('ревью', f'поле {field} должно содержать непустой текст')
                try:
                    value.encode('utf-8')
                except UnicodeError:
                    raise error('ревью', f'поле {field} не кодируется в UTF-8') from None
        return findings

    candidate = read_json(body, 'кандидат')
    if not isinstance(candidate, dict):
        raise error('кандидат', 'ожидался объект JSON')
    if response_format == 'specified_generator':
        source = candidate.get('generator')
        hypothesis = candidate.get('hypothesis')
        if not isinstance(source, str) or not source.strip() or not isinstance(hypothesis, str) or not hypothesis.strip():
            raise error('генератор', 'ожидались непустые строки generator и hypothesis')
        try:
            return source.encode(), hypothesis.strip()
        except UnicodeError:
            raise error('генератор', 'исходник не кодируется в UTF-8') from None
    if response_format == 'random_generator':
        source = candidate.get('generator')
        if not isinstance(source, str) or not source.strip():
            raise error('генератор', 'ожидался исходник в поле generator')
        try:
            return source.encode(), 'Случайная выборка малых допустимых входов'
        except UnicodeError:
            raise error('генератор', 'исходник не кодируется в UTF-8') from None
    other_format = 'generator' if response_format == 'input' else 'input'
    if other_format in candidate:
        raise error('кандидат', f'поле {other_format} не ожидается в режиме {response_format}')
    data, hypothesis = candidate.get(response_format), candidate.get('hypothesis')
    if response_format == 'input' and set(candidate) == {'input'} and isinstance(data, str) and data.strip():
        hypothesis = 'Qwen вернул вход без пояснения'
    if response_format == 'generator' and isinstance(data, str) and data.strip() and (
            list(candidate) != ['hypotheses', 'selected', 'hypothesis', 'generator']):
        # Lenient path: a usable generator is run even if the bookkeeping fields are off.
        options = candidate.get('hypotheses')
        notes = [hypothesis] if isinstance(hypothesis, str) and hypothesis.strip() else []
        if isinstance(options, list):
            notes += [item for item in options if isinstance(item, str) and item.strip()]
        elif isinstance(options, str) and options.strip():
            notes.append(options)
        text = ' | '.join(note.strip() for note in notes) or 'Qwen вернул генератор без пояснения'
        try:
            return data.encode('utf-8'), text
        except UnicodeError:
            raise error('генератор', 'исходник не кодируется в UTF-8') from None
    if not isinstance(data, str) or not isinstance(hypothesis, str) or not hypothesis.strip():
        raise error('кандидат', f'ожидались строки {response_format} и hypothesis с непустой гипотезой')
    if response_format == 'generator':
        if list(candidate) != ['hypotheses', 'selected', 'hypothesis', 'generator']:
            raise error('генератор', 'ожидались поля hypotheses, selected, hypothesis, generator в таком порядке')
        options = candidate['hypotheses']
        if isinstance(options, str):
            options = [options]
        if not isinstance(options, list):
            raise error('генератор', f'hypotheses: ожидался список, получен {type(options).__name__}')
        if not 1 <= len(options) <= 3:
            raise error('генератор', f'hypotheses: получено элементов {len(options)}, ожидалось 1–3')
        proposals = []
        for index, item in enumerate(options, 1):
            if isinstance(item, dict):
                # Some completions separate the claim and its justification into fields.
                parts = [f'{key}: {value.strip()}' for key, value in item.items()
                         if key not in ('id', 'index', 'number') and isinstance(value, str) and value.strip()]
                item = ' | '.join(parts)
            if not isinstance(item, str) or not item.strip():
                raise error('генератор', f'hypotheses[{index - 1}]: отсутствует текст гипотезы')
            proposals.append(f'{index}. {item.strip()}')
        selected = candidate['selected']
        if type(selected) is not int or not 1 <= selected <= len(options):
            raise error('генератор', 'selected должен указывать номер предложенной гипотезы начиная с 1')
        if not data.strip():
            raise error('кандидат', 'ожидался непустой генератор')
        hypothesis = '\n'.join([*proposals, f'Выбрана №{selected}. {hypothesis.strip()}'])
    try:
        hypothesis.encode('utf-8')
        return data.encode('utf-8'), hypothesis.strip()
    except UnicodeError:
        raise error('кандидат', 'поле не кодируется в UTF-8') from None


def generate(pair, mock, timeout, max_tokens, hint, response_format='input', *, focus='answer',
             temperature=None):
    """focus='resources' asks for a time-limit or runtime-error input instead of a wrong answer."""
    return _complete(pair, mock, timeout, max_tokens, hint, response_format, focus, temperature)


def suggest_hint(pair, hint):
    return _complete(pair, False, 90, 1024, hint, 'self_hint')


def review(pair, mock, timeout, max_tokens, hint):
    return _complete(pair, mock, timeout, max_tokens, hint, 'review')


def ask_json(instructions, content, *, mock=False, timeout=90, max_tokens=1024, temperature=None):
    """One free-form request whose answer must be a JSON object (used by helper agents)."""
    url = validate_endpoint(mock)
    payload = {'model': MODEL, 'max_tokens': max_tokens, 'stream': False,
               'messages': [{'role': 'system', 'content': instructions},
                            {'role': 'user', 'content': content}]}
    if temperature is not None:
        payload['temperature'] = temperature
    raw = _post(url, _key(mock), payload, timeout)
    try:
        message = json.loads(raw)['choices'][0]['message']['content']
    except (ValueError, KeyError, IndexError, TypeError):
        raise ProviderError('Ответ API не содержит сообщения') from None
    body = (message or '').strip()
    if body.startswith('<think>'):
        body = body.partition('</think>')[2].strip()
    start, end = body.find('{'), body.rfind('}')
    if start < 0 or end < start:
        raise CompletionFormatError('Ответ агента не содержит JSON-объекта')
    try:
        answer = json.loads(body[start:end + 1], strict=False)
    except ValueError:
        raise CompletionFormatError('Ответ агента содержит некорректный JSON') from None
    if not isinstance(answer, dict):
        raise CompletionFormatError('Ответ агента не является JSON-объектом')
    return answer


def _key(mock):
    key = 'mock' if mock else os.environ.get('QWEN_API_KEY') or os.environ.get('HACK_TOKEN')
    # Same lookup order as the official client.py: HACK_TOKEN_FILE, then .secrets/participant.token.
    token_file = os.environ.get('HACK_TOKEN_FILE') or (DEFAULT_TOKEN_FILE if DEFAULT_TOKEN_FILE.is_file() else '')
    if not key and token_file:
        try:
            key = Path(token_file).read_text(encoding='utf-8').strip()
        except (OSError, UnicodeError):
            raise ProviderError('Не удалось прочитать файл ключа команды') from None
    if not key:
        raise ProviderError('Не задан QWEN_API_KEY, HACK_TOKEN, HACK_TOKEN_FILE или .secrets/participant.token')
    if any(not 33 <= ord(character) <= 126 for character in key):
        raise ProviderError('Ключ команды содержит недопустимые символы')
    return key


def _post(url, key, payload, timeout):
    request = Request(url, data=json.dumps(payload, ensure_ascii=False).encode(), headers={
        'Authorization': 'Bearer ' + key,
        'Content-Type': 'application/json',
    })
    opener = build_opener(ProxyHandler({}), NoRedirects())
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read(BODY_LIMIT + 1)
        if len(raw) > BODY_LIMIT:
            raise ProviderError('Ответ превышает лимит размера')
    except HTTPError as error:
        with error:
            condition = {401: 'авторизация', 403: 'доступ', 429: 'квота/лимит запросов'}.get(error.code, 'ошибка API')
        failure = ProviderError(f'HTTP {error.code}: {condition}')
        failure.retry_after = retry_after_seconds(error.headers.get('Retry-After') if error.headers else None)
        raise failure from None
    except (TimeoutError, OSError, URLError) as error:
        raise ProviderError(f'Связь с API недоступна: {type(error).__name__}') from None
    return raw


def _complete(pair, mock, timeout, max_tokens, hint, response_format, focus='answer', temperature=None):
    url = validate_endpoint(mock)
    key = _key(mock)
    prompt = json.dumps({
        'pair': pair.id,
        'statement': pair.statement,
        'reference_source': pair.reference.decode('utf-8'),
        'solution_source': pair.candidate.decode('utf-8'),
        'hint': hint,
        'response_format': response_format,
    }, ensure_ascii=False)
    if response_format == 'self_hint':
        instructions = (
            'Изучи условие и сравни математические результаты двух алгоритмов. Предложи свою короткую '
            'идею проверки корректности на небольшом допустимом входе, учитывая общий ориентир '
            'и ранее проверенные входы. Назови свойство данных и способ независимо определить '
            'правильный ответ. Рассматривай только нормально завершающиеся вычисления. '
            'Верни JSON {"hint":"твоя идея"} либо {"hint":null}, если отдельной идеи нет.'
        )
    elif response_format == 'review':
        instructions = (
            'Проведи статическое ревью solution_source по условию задачи. '
            'Сверь размеры массивов, выражения индексации и границы циклов '
            'с допустимыми значениями из условия. Проверь также логику и типы данных. '
            'Верни только JSON-объект со списком findings. Каждая находка содержит '
            'line (номер строки solution_source начиная с 1), explanation (причина ошибки) '
            'и fix (минимальная правка). Если ошибок не нашлось, верни пустой список. '
            'Если hint просит выбрать test_mode, добавь это поле к каждой находке. '
            'Не генерируй входы, сценарии воспроизведения или исполняемый код.'
        )
    elif focus == 'timing':
        instructions = (
            'Сформируй корректный вход для проверки времени вычисления двух олимпиадных алгоритмов. '
            'Выбери допустимую структуру, на которой решение многократно повторяет дорогую операцию, '
            'а эталон обрабатывает её быстрее. Обе программы должны вычислять один математический ответ. '
            'В генераторе сначала проверь свою конструкцию на малом размере: воспроизведи выбор опоры '
            'или переходы дорогого цикла вместе с обновлением лучшего ответа и ранним выходом. '
            'Посчитай объём реально выполненной работы, например сумму длин обработанных частей '
            'или число посещённых ветвей. Сравни на двух размерах. Если быстрый выход срабатывает '
            'или ветвление исчезает, подбери другие параметры семейства на малом примере. '
            'На полном размере только построй вход. В stdout печатай только данные задачи. '
        )
    elif focus == 'memory':
        instructions = ('Сформируй допустимый вход для измерения памяти двух реализаций. '
                        'Объясни размеры структур данных и ожидаемый ответ. ')
    elif focus == 'resources':
        instructions = (
            'Сформируй один корректный вход по формату и ограничениям задачи. '
            'Цель — превышение лимита времени или ошибка выполнения в solution_source '
            '(выход за границы массива, переполнение стека, деление на ноль), '
            'при этом reference_source обязан уложиться в лимиты и завершиться корректно. '
        )
    else:
        instructions = (
            'Сформируй один корректный вход по формату и ограничениям задачи. '
            'Проверь математическую гипотезу о различии двух алгоритмов на этом входе. '
        )
    if focus == 'specified_input':
        prompt = json.dumps({'statement': pair.statement, 'requested_property': hint}, ensure_ascii=False)
        instructions = (
            'Реализуй в компактном Python-коде ровно указанное свойство входа. '
            'Повторы задавай циклом или умножением списка. В stdout печатай только вход. '
            'Соблюдай условие. Собирай последовательности в списки, печатай их фактическую '
            'длину через len, а затем сами значения. Проверь крайние элементы и длины. '
            'Верни JSON с полями generator (готовая программа Python, которая печатает вход) '
            'и hypothesis (кратко опиши, какое свойство выполнено).'
        )
        response_format = 'specified_generator'
    elif focus == 'sampling':
        response_format = 'random_generator'
        prompt = json.dumps({'statement': pair.statement, 'hint': hint}, ensure_ascii=False)
        instructions = ('По условию напиши генератор случайных малых допустимых примеров. '
                        'Соблюдай все ограничения. Вариируй размеры и значения. Используй модуль random '
                        'без установки seed: харнесс задаст его перед запуском. Каждый запуск без аргументов '
                        'и stdin печатает ровно один полный вход. Если определяешь функцию, обязательно вызови её в конце файла. '
                        'Ответ — JSON с одним полем generator, '
                        'содержащим исходник Python 3.')
    elif response_format == 'generator':
        purpose = {
            'memory': 'Сравни потребление памяти при успешном выполнении эталона. ',
            'timing': 'Обоснуй разницу в объёме вычислений и почему эталон справится. ',
            'resources': 'Эталон должен уложиться в лимиты на этом входе. ',
        }.get(focus, 'Проверь ответ по условию с учётом погрешности и равноправных решений. ')
        instructions += (
            'Верни единственный JSON-объект. Заполняй поля строго по порядку. '
            'Форма ответа: {"hypotheses":["текст гипотезы"],"selected":1,'
            '"hypothesis":"план проверки","generator":"print(42)"}. Это пример формы, число замени по задаче. '
            'Сначала hypotheses: массив из 1–3 непустых JSON-строк с гипотезами для выбранной цели. '
            'Для каждой назови свойство допустимого входа и конкретное '
            'различие в вычислениях эталона и решения. Если hint уже содержит конкретную гипотезу, '
            'достаточно обосновать её одну. Учитывай предыдущие попытки. '
            'Затем selected: номер наиболее обоснованной гипотезы, начиная с 1. '
            'Затем hypothesis: краткий план проверки выбранной гипотезы, обоснование '
            'допустимости и ожидаемый результат. ' + purpose +
            'Только затем generator: реализуй вход с указанным свойством для выбранной гипотезы. '
            'В generator помести исполняемый исходник Python 3 без обёртки Markdown. '
            'Используй только стандартную библиотеку. Скрипт должен без stdin, аргументов '
            'и внешних файлов детерминированно напечатать в stdout ровно один полный вход. '
            'Обязательно вызови print(...) или sys.stdout.write(...); голое значение в скрипте ничего не печатает. '
            'Если hint просит разные seed, используй random без вызова seed: его задаст харнесс. '
            'Для одиночной генерации задай фиксированный seed. Размер входа до 15 МиБ. '
            'В hypothesis объясни допустимость входа и ожидаемое различие алгоритмов.'
        )
    elif response_format == 'plain':
        instructions += (
            'Верни обычный текст строго по шаблону, без Markdown и JSON. В первых трёх строках '
            'кратко назови гипотезу и предскажи результаты обеих программ. Затем помести точный '
            'вход между маркерами. Перенос перед END_INPUT отделяет маркер: если сам вход '
            'оканчивается переводом строки, оставь перед маркером ещё один перенос. Шаблон:\n'
            'HYPOTHESIS: гипотеза\nREFERENCE: прогноз эталона\nSOLUTION: прогноз решения\n'
            'BEGIN_INPUT\nточные байты ввода\nEND_INPUT'
        )
    elif response_format == 'input':
        instructions += (
            'Верни только JSON-объект со строками input и hypothesis. '
            'Поле input должно содержать точное содержимое входного файла.'
        )
    payload = {
        'model': MODEL,
        'messages': [
            {'role': 'system', 'content': instructions},
            {'role': 'user', 'content': prompt},
        ],
        'max_tokens': max_tokens,
        'stream': False,
    }
    if temperature is not None:
        payload['temperature'] = temperature
    return parse_completion(_post(url, key, payload, timeout), response_format)
