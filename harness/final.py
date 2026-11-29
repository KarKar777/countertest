"""Запуск закрытого этапа: выбор задач, поиск Qwen и отправка в пределах общего дедлайна."""
import argparse
import fcntl
import hashlib
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
from zipfile import BadZipFile, ZipFile

from .examples import PROJECT
from .source import Archive


SECONDS_PER_TASK = 360
MAX_SECONDS = 1800
SUBMISSION_RESERVE = 55


def prepare_archive(source, temporary):
    if not source.is_dir():
        return source
    folders = [source] if source.name.isdecimal() else sorted(source.iterdir())
    archive = temporary / 'tasks.zip'
    with ZipFile(archive, 'w') as output:
        for folder in folders:
            if not folder.name.isdecimal() or not folder.is_dir():
                continue
            for path in sorted(folder.iterdir()):
                if path.name == 'statement.md' or (
                    path.name.startswith(folder.name + '-') and path.suffix in ('.cpp', '.py')
                ):
                    output.write(path, f'{folder.name}/{path.name}')
    return archive


def select(archive, tasks):
    available = [pair for pair, _ in Archive(archive).list()]
    task_ids = {pair.split('-')[0] for pair in available}
    unknown = set(tasks) - task_ids
    if unknown:
        raise ValueError('В архиве нет задач: ' + ', '.join(sorted(unknown)))
    pairs = [pair for pair in available if not tasks or pair.split('-')[0] in tasks]
    if not pairs:
        raise ValueError('Нет пар. Ожидается каталог N/ с N-M.py или N-M.cpp.')
    return pairs


def run_until(command, deadline, env):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    with subprocess.Popen(command, start_new_session=True, env=env) as process:
        try:
            return process.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            return None
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)


def run(args, temporary, started):
    archive = prepare_archive(args.input, temporary).resolve()
    pairs = select(archive, args.tasks)
    count = len({pair.split('-')[0] for pair in pairs})
    deadline = started + min(MAX_SECONDS, count * SECONDS_PER_TASK) - 3
    signal.setitimer(signal.ITIMER_REAL, max(0.001, deadline - time.monotonic()))
    with archive.open('rb') as file:
        digest = hashlib.file_digest(file, 'sha256')
    digest.update(' '.join(pairs).encode())
    state = args.state.resolve() / digest.hexdigest()
    state.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.setdefault('HACK_TOKEN_FILE', str(PROJECT / '.secrets/participant.token'))
    if not env.get('HACK_TOKEN') and not Path(env['HACK_TOKEN_FILE']).is_file():
        raise ValueError('Для client.py задайте HACK_TOKEN или HACK_TOKEN_FILE.')
    common = ['--archive', str(archive), '--state', str(state)]
    search_end = deadline - SUBMISSION_RESERVE
    print(f'Задач: {count}, пар: {len(pairs)}. Состояние: {state}', flush=True)
    with (state / 'final.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        search = [sys.executable, '-m', 'harness.hunt', *pairs, *common, '--submit',
                  '--attempts', str(args.attempts), '--timeout', '45', '--no-skip-hacked',
                  '--minutes', str(max(.001, (search_end - time.monotonic() - 50) / 60))]
        code = run_until(search, search_end, {**env, 'HARNESS_SEARCH_DEADLINE': str(search_end)})
        if code is None:
            print('Бюджет поиска исчерпан. Отправляю сохранённые подтверждения.', flush=True)
        final = run_until([sys.executable, '-m', 'harness.submit', *common, '--client',
                           str(PROJECT / 'client.py'), '--submit-interval', '31', '--wait'], deadline, env)
        if final is None:
            raise TimeoutError('Истёк срок финальной отправки. Проверьте журнал submissions.')
        return code or final


def main(argv=None):
    started = time.monotonic()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path, help='ZIP, каталог задач или каталог одной задачи N/')
    parser.add_argument('tasks', nargs='*', help='номера выбранных задач; по умолчанию все')
    parser.add_argument('--state', type=Path, default=PROJECT / 'campaign' / 'final')
    parser.add_argument('--attempts', type=int, default=10, choices=range(1, 201), metavar='1..200')
    args = parser.parse_args(argv)

    def expired(*_):
        raise TimeoutError('Исчерпан общий лимит времени.')

    old_handler = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, SECONDS_PER_TASK - 2)
    try:
        with tempfile.TemporaryDirectory() as temp:
            return run(args, Path(temp), started)
    except (OSError, ValueError, BadZipFile, KeyError) as error:
        parser.exit(1, f'Ошибка: {error}\n')
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old_handler)


if __name__ == '__main__':
    sys.exit(main())
