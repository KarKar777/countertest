"""Check one pair or all archive pairs with Qwen."""
import argparse
from contextlib import closing
import fcntl
import json
import os
import sqlite3
import subprocess
import sys
import time

from . import provider
from .__main__ import check
from .history import check_id, connect, provider_event, rejected_checks
from .source import Archive
from .examples import DATA, PROJECT
from .submit import Submitter


REQUEST_INTERVAL_SECONDS = 0.2
# HTTP 429: wait and retry the same request instead of ending the whole pass.
RATE_LIMIT_PAUSES = (15, 30, 60, 120, 300)


def reserve_slot(db):
    with db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('CREATE TABLE IF NOT EXISTS quota (id INTEGER PRIMARY KEY, started REAL)')
        row = db.execute('SELECT started FROM quota WHERE id=1').fetchone()
        now = time.time()
        if row and now < row[0] + REQUEST_INTERVAL_SECONDS:
            return row[0] + REQUEST_INTERVAL_SECONDS - now
        db.execute('INSERT OR REPLACE INTO quota VALUES (1, ?)', (now,))
        return 0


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


def run_pair(pair, state, attempt):
    try:
        data, hypothesis = provider.generate(pair, False, 90, 2048,
            ('Проверь обычный случай. ', 'Проверь равенства, если они допустимы. ',
             'Проверь влияние порядка значений. ')[attempt] +
            'Составь небольшой допустимый пример для проверки математического ответа. '
            'Вручную вычисли правильный ответ и объясни его в hypothesis. '
            'Верни объект JSON с полями input (строка с полным stdin) и hypothesis (строка).', 'input')
        result = check(pair, data, state, True, hypothesis)
        provider_event(state, {'pair': pair.id, 'id': result['id'], 'verdict': result['verdict'],
                               'hypothesis': hypothesis, 'mock': False, 'response_format': 'input',
                               'duplicate': result.get('duplicate', False)})
        print(pair.id, result['verdict'], result.get('reason', ''))
        if result.get('candidate'):
            print(result['candidate'])
        if result.get('infrastructure'):
            return 'error'
        return result['verdict']
    except provider.ProviderError as error:
        provider_event(state, {'pair': pair.id, 'verdict': 'provider_error', 'reason': str(error)})
        print(f'{pair.id}: {error}', file=sys.stderr)
        if isinstance(error, provider.CompletionFormatError):
            return 'format_error'
        if str(error).startswith('HTTP 429'):
            return 'rate_limited'
        return 'error'


def judged_hacked():
    """Pairs the contest system already reports as HACKED (read-only client.py progress)."""
    child = subprocess.run([sys.executable, str(PROJECT / 'client.py'), 'progress'], cwd=PROJECT,
                           capture_output=True, text=True, timeout=60)
    try:
        results = json.loads(child.stdout)['results']
    except (ValueError, KeyError, TypeError):
        raise ValueError(f'client.py progress не вернул результаты: {child.stdout[-300:]}{child.stderr[-300:]}')
    return {pair for pair, status in results.items() if status == 'HACKED'}


def main():
    parser = argparse.ArgumentParser(description='Проверка решений из архива через Qwen ФКН')
    parser.add_argument('pair', help='ID пары из архива или all',
                        default='1-2', nargs='?')
    parser.add_argument('--submit', action='store_true',
                        help='сразу отправлять подтверждённые контртесты через client.py')
    parser.add_argument('--submit-interval', type=float, default=60,
                        help='минимум секунд между отправками')
    parser.add_argument('--skip-hacked', action='store_true',
                        help='не искать пары, которые тест-система уже отметила HACKED (client.py progress)')
    args = parser.parse_args()
    state = PROJECT / 'campaign'
    archive = Archive(DATA / 'problems.zip')
    token_dir = DATA / 'private' if DATA == PROJECT.parent else DATA
    token_file = token_dir / 'participant.token'
    if not token_file.is_file():
        token_file = PROJECT / '.secrets/participant.token'
    os.environ.setdefault('HACK_TOKEN_FILE', str(token_file))
    batch = args.pair == 'all'
    submitter = None

    def send(wait):
        if submitter is None:
            return
        try:
            outcome = submitter.submit(wait=wait)
        except (OSError, ValueError, sqlite3.Error) as error:
            outcome = {'status': 'error', 'reason': str(error)}
        print('Отправка:', json.dumps(outcome, ensure_ascii=False), flush=True)

    try:
        if args.submit:
            submitter = Submitter(DATA / 'problems.zip', state, client=PROJECT / 'client.py',
                                  interval=args.submit_interval)
        state.mkdir(parents=True, exist_ok=True)
        with (state / 'contest.lock').open('a') as lock, closing(sqlite3.connect(state / 'quota.sqlite3')) as db:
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
            hacked = judged_hacked() if args.skip_hacked else set()
            for key in pairs:
                pair = archive.pair(key)
                if key in hacked:
                    print(f'{key}: тест-система уже засчитала взлом', flush=True)
                elif batch and saved_candidate(pair, state):
                    print(f'{key}: контртест уже сохранён', flush=True)
                else:
                    pending.append(pair)
            for attempt in range(3 if batch else 1):
                retry = []
                for pair in pending:
                    while delay := reserve_slot(db):
                        print(f'Следующий запрос доступен через {delay:.3f} с.', flush=True)
                        if not batch:
                            return 2
                        time.sleep(delay)
                    print(f'Запрос Qwen для {pair.id}, попытка {attempt + 1}', flush=True)
                    verdict = run_pair(pair, state, attempt)
                    for pause in RATE_LIMIT_PAUSES:
                        if verdict != 'rate_limited':
                            break
                        print(f'Лимит запросов Qwen, повтор через {pause} с.', flush=True)
                        time.sleep(pause)
                        verdict = run_pair(pair, state, attempt)
                    if verdict == 'rate_limited':
                        verdict = 'error'
                    if verdict == 'error':
                        send(wait=True)
                        return 1
                    if verdict == 'candidate':
                        send(wait=False)  # also records auto_review rejections before the check below
                    if verdict == 'format_error':
                        if batch and attempt < 2:
                            retry.append(pair)
                            print(f'{pair.id}: новый запрос в следующем круге.', flush=True)
                        else:
                            incomplete.append(pair.id)
                        continue
                    if verdict in ('match', 'invalid_input', 'inconclusive') or (
                            verdict == 'candidate' and batch and not saved_candidate(pair, state)):
                        retry.append(pair)
                    elif verdict != 'candidate':
                        incomplete.append(pair.id)
                pending = retry
                if not pending:
                    break
            if pending:
                print('Контртест пока не найден:', ', '.join(pair.id for pair in pending))
            send(wait=True)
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
