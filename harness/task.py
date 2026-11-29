"""Find and package verified wrong answers for one task or one solution."""
import argparse
import fcntl
import hashlib
import os
import shlex
import sqlite3
import sys
from zipfile import BadZipFile

from .auto_review import review
from .bundle import write_bundle
from .collect import collect
from .contest import run_pair
from .examples import DATA, PROJECT
from .source import Archive


def configure_key():
    if any(os.environ.get(key) for key in ('QWEN_API_KEY', 'HACK_TOKEN', 'HACK_TOKEN_FILE')):
        return
    config = PROJECT / '.secrets/qwen.env'
    if config.is_file():
        for line in config.read_text().splitlines():
            key, _, raw = line.strip().removeprefix('export ').partition('=')
            if key in ('QWEN_API_KEY', 'HACK_TOKEN', 'HACK_TOKEN_FILE'):
                values = shlex.split(raw, comments=True)
                if len(values) == 1 and values[0]:
                    os.environ.setdefault(key, values[0])
    for token in (PROJECT / '.secrets/qwen.token', PROJECT / '.secrets/participant.token',
                  DATA / 'participant.token'):
        if token.is_file():
            os.environ.setdefault('HACK_TOKEN_FILE', str(token))
            break


def search(archive, state, selector, attempts):
    pairs = [key for key, _ in Archive(archive).list()
             if selector in (key, key.split('-')[0])]
    if not pairs:
        raise ValueError(f'В архиве нет задачи или пары {selector}')
    history = state / 'history.sqlite3'

    def confirmed():
        if not history.is_file():
            return {}
        manifest = collect(archive, history, pairs=pairs, answers_only=True, review_candidate=review)
        return {item['pair']: item for item in manifest['checks'] if item['confirmed']}

    approved = confirmed()
    failed = False
    for key in pairs:
        if key in approved:
            print(f'{key}: найден ранее, тест подтверждён.', flush=True)
            continue
        pair = Archive(archive).pair(key)
        for attempt in range(1, attempts + 1):
            print(f'{key}: попытка Qwen {attempt}/{attempts}', flush=True)
            verdict = run_pair(pair, state, None, generator=True)
            if verdict == 'error':
                failed = True
                break
            if verdict == 'candidate':
                approved = confirmed()
                if key in approved:
                    print(f'{key}: найден и подтверждён контртест.', flush=True)
                    break
        if failed:
            break
        if key not in approved:
            print(f'{key}: подтверждённого теста пока нет.', flush=True)

    if approved:
        entries = list(approved.values())
        digest = hashlib.sha256(' '.join(item['id'] for item in entries).encode()).hexdigest()[:12]
        output = state / f'task-{selector}-{digest}.zip'
        write_bundle({'format': 'harness-review-v1', 'checks': entries}, history, output)
        print('Пары в архиве:', ', '.join(approved))
        print('Архив для ручной отправки:', output.resolve(), flush=True)
    else:
        print('Подтверждённых тестов нет. ZIP не создан.')
    return int(failed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('task', help='номер задачи (1) или пары (1-2)')
    parser.add_argument('--attempts', type=int, choices=range(1, 21), default=3, metavar='N')
    args = parser.parse_args()
    state = PROJECT / 'campaign'
    try:
        state.mkdir(exist_ok=True)
        with (state / 'contest.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            configure_key()
            return search(DATA / 'problems.zip', state, args.task, args.attempts)
    except BlockingIOError:
        parser.exit(2, 'В этой копии уже идёт конкурсный проход.\n')
    except (OSError, ValueError, sqlite3.Error, BadZipFile) as error:
        parser.exit(1, f'{error}\n')


if __name__ == '__main__':
    sys.exit(main())
