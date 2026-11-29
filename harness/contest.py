"""Check one pair or all archive pairs with Qwen."""
import argparse
import fcntl
import json
import os
import sqlite3
import sys

from . import provider
from .runner import Unavailable
from .__main__ import check, run_generator
from .hints import choose_hint, pair_context
from .history import check_id, connect, provider_event, rejected_checks
from .source import Archive
from .examples import DATA, PROJECT


def saved_candidate(pair, state):
    with connect(state) as db:
        rejected = rejected_checks(state, db)
        rows = db.execute("""
            SELECT DISTINCT c.id, c.input, c.result FROM provider_events e
            JOIN checks c ON c.id = json_extract(e.result, '$.id')
            WHERE e.pair = ? AND json_extract(e.result, '$.mock') = 0
              AND json_extract(c.result, '$.verdict') = 'candidate'
        """, (pair.id,))
        for identifier, data, raw in rows:
            settings = json.loads(raw)['settings']
            if identifier not in rejected and check_id(pair, data, settings) == identifier:
                return True
    return False


def run_pair(pair, state, custom_hint, *, generator=False):
    strategy, previous_inputs = choose_hint(pair, state, custom_hint)
    hint = (strategy + ' Составь небольшой допустимый тест для проверки этой гипотезы. '
            'В hypothesis укажи ожидаемый ответ по условию и объясни, где может отличаться ответ решения.')
    if previous_inputs:
        hint += (' Для сравнения: ранее проверенные входы в JSON. Выбери другой набор данных. '
                 + json.dumps(previous_inputs, ensure_ascii=False))
    event = {'pair': pair.id, 'pair_context': pair_context(pair), 'hint': strategy, 'mock': False}
    print(f'{pair.id} — {strategy}', flush=True)
    try:
        if generator:
            try:
                suggestion = provider.suggest_hint(pair, hint)
            except provider.CompletionFormatError:
                suggestion = None
                print(f'{pair.id}: формат подсказки Qwen не распознан, используем общий ориентир.', flush=True)
            event['self_hint'] = suggestion
            if suggestion:
                print(f'{pair.id} — идея Qwen: {suggestion}', flush=True)
                hint += ' Твоя идея для этой попытки: ' + suggestion
            hint += ' Проверь математическое расхождение на допустимом входе с нормальным завершением обеих программ.'
            source, hypothesis = provider.generate(pair, False, 120, 8192, hint, 'generator')
            event.update(generator=source.decode(), response_format='generator', hypothesis=hypothesis)
            data = run_generator(source)
        else:
            data, hypothesis = provider.generate(pair, False, 90, 2048, hint)
        result = check(pair, data, state, True, hypothesis)
        provider_event(state, {**event, 'id': result['id'], 'verdict': result['verdict'],
                               'hypothesis': hypothesis, 'response_format': event.get('response_format', 'input'),
                               'duplicate': result.get('duplicate', False)})
        print(pair.id, result['verdict'], result.get('reason', ''))
        if result.get('candidate'):
            print(result['candidate'])
        if result.get('infrastructure'):
            return 'error'
        return result['verdict']
    except Unavailable as error:
        provider_event(state, {**event, "verdict": "inconclusive", "infrastructure": True, "reason": str(error)})
        print(error, file=sys.stderr)
        return "error"
    except provider.ProviderError as error:
        provider_event(state, {**event, 'verdict': 'provider_error', 'reason': str(error)})
        print(f'{pair.id}: {error}', file=sys.stderr)
        if isinstance(error, provider.CompletionFormatError):
            return 'format_error'
        return 'error'


def main():
    parser = argparse.ArgumentParser(description='Проверка решений из архива через Qwen ФКН')
    parser.add_argument('pair', help='ID пары из архива или all',
                        default='1-2', nargs='?')
    parser.add_argument('--hint', action='append', default=[], help='своя гипотеза, можно указать несколько раз')
    parser.add_argument('--attempts', type=int, choices=range(1, 21), metavar='N',
                        help='максимум запросов на пару за запуск (от 1 до 20)')
    args = parser.parse_args()
    custom_hints = list(dict.fromkeys(hint.strip() for hint in args.hint))
    if '' in custom_hints or len(custom_hints) > 20:
        parser.error('--hint: укажите от 1 до 20 непустых подсказок либо пропустите флаг')
    batch = args.pair == 'all'
    attempts = args.attempts or len(custom_hints) or (3 if batch else 1)
    state = PROJECT / 'campaign'
    archive = Archive(DATA / 'problems.zip')
    token_dir = DATA / 'private' if DATA == PROJECT.parent else DATA
    token_file = token_dir / 'participant.token'
    if not token_file.is_file():
        token_file = PROJECT / '.secrets/participant.token'
    os.environ.setdefault('HACK_TOKEN_FILE', str(token_file))
    try:
        state.mkdir(parents=True, exist_ok=True)
        with (state / 'contest.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            pairs = [key for key, _ in archive.list()]
            if not pairs:
                raise ValueError('В архиве нет пар')
            if not batch:
                if args.pair not in pairs:
                    raise ValueError(f'В архиве нет пары {args.pair}')
                pairs = [args.pair]
            incomplete = []
            pending = []
            for key in pairs:
                pair = archive.pair(key)
                if batch and saved_candidate(pair, state):
                    print(f'{key}: контртест уже сохранён', flush=True)
                else:
                    pending.append(pair)
            for attempt in range(attempts):
                retry = []
                custom_hint = custom_hints[attempt] if attempt < len(custom_hints) else None
                for pair in pending:
                    print(f'Запрос Qwen для {pair.id}, попытка {attempt + 1}', flush=True)
                    verdict = run_pair(pair, state, custom_hint)
                    if verdict == 'error':
                        return 1
                    if verdict in ('format_error', 'invalid_input'):
                        if attempt + 1 < attempts:
                            retry.append(pair)
                            print(f'{pair.id}: новый запрос в следующем круге.', flush=True)
                        else:
                            incomplete.append(pair.id)
                        continue
                    if verdict == 'match' or (verdict == 'candidate' and batch
                                              and not saved_candidate(pair, state)):
                        retry.append(pair)
                    elif verdict != 'candidate':
                        incomplete.append(pair.id)
                pending = retry
                if not pending:
                    break
            if pending:
                print('Контртест пока не найден:', ', '.join(pair.id for pair in pending))
        if incomplete:
            print('Требуют повторной проверки:', ', '.join(incomplete))
            return 3
        return 0
    except BlockingIOError:
        print('В этой копии уже запущен конкурсный проход.', file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    except (ValueError, OSError, sqlite3.Error) as error:
        print(error, file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
