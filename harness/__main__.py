import argparse
import re
from dataclasses import asdict
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from time import sleep
from zipfile import BadZipFile

from . import auto_review, checker, history, provider, runner
from .source import Archive


INPUT_LIMIT = 15 * 1024**2


def emit(result):
    print(json.dumps(result, ensure_ascii=False), flush=True)


def read_input(path):
    with path.open('rb') as source:
        data = source.read(INPUT_LIMIT + 1)
    if len(data) > INPUT_LIMIT:
        raise ValueError('Вход превышает 15 МиБ')
    return data


def write_candidate(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_suffix(f'.{os.getpid()}.tmp')
    pending.write_bytes(data)
    pending.replace(path)


def check(pair, data, state, semantics, hypothesis, sandbox=None, event=None):
    if len(data) > INPUT_LIMIT:
        raise ValueError('Вход превышает 15 МиБ')
    settings = {'runner': runner.VERSION, 'checker': checker.VERSION,
                'semantics': semantics, 'python': sys.version.split()[0],
                'cpu_seconds': pair.cpu_seconds, 'memory_mib': pair.memory_mib,
                'output_limit': runner.OUTPUT_LIMIT,
                'reference_language': pair.reference_language, 'language': pair.language}
    interval_task = sha256(pair.statement.encode()).hexdigest() == auto_review.INTERVAL_STATEMENT
    if interval_task:
        settings['input_validator'] = 'intervals-1'
    identifier = history.check_id(pair, data, settings)
    owner, existing = history.reserve(state, identifier, pair.id, data)
    if existing is not None:
        return {**existing, 'duplicate': True, **history.statistics(state)}
    result = {'id': identifier, 'pair': pair.id, 'hypothesis': hypothesis,
              'input_status': 'review_required', 'settings': settings, 'duplicate': False}

    def done(verdict, reason, **fields):
        result.update(verdict=verdict, reason=reason, **fields)
        result['team_update'] = ' / '.join(
            (pair.id, 'указать участника', verdict, hypothesis or 'указать гипотезу',
             fields.get('candidate') or reason, 'указать полезный приём'))
        history.save(state, identifier, owner, result, event)
        return {**result, **history.statistics(state)}

    if interval_task:
        try:
            auto_review.parse_intervals(data)
        except auto_review.InvalidInput as error:
            return done('invalid_input', str(error))
        except auto_review.ReviewUnavailable:
            return done('inconclusive', 'Не удалось проверить числовой формат входа.')
        result['input_status'] = 'validated'
    try:
        sandbox = sandbox or runner.Sandbox()
        reference = sandbox.run(pair.reference, pair.reference_language, data,
                                pair.cpu_seconds, pair.memory_mib)
        solution = sandbox.run(pair.candidate, pair.language, data,
                               pair.cpu_seconds, pair.memory_mib)
    except (runner.Unavailable, OSError) as error:
        return done('inconclusive', f'Среда запуска недоступна: {error}', infrastructure=True)
    for role, run in [('reference', reference), ('solution', solution)]:
        details = asdict(run)
        for stream in ('stdout', 'stderr'):
            details[stream] = details[stream].decode('utf-8', errors='backslashreplace')
        result[role] = details
    if reference.status != 'ok':
        return done('inconclusive', f'Эталон {reference.status}, решение {solution.status}')
    if solution.status in ('runtime_error', 'cpu_timeout', 'memory_limit'):
        verdict, reason = 'candidate', f'Эталон завершился, решение получило {solution.status}'
    elif solution.status != 'ok':
        return done('inconclusive', f'Результат решения требует дополнительной проверки: {solution.status}')
    else:
        verdict, reason = checker.compare(pair, data, reference.stdout, solution.stdout, semantics)
    if verdict == 'candidate':
        location = state / 'cases' / identifier / f'{pair.id}.in'
        write_candidate(location, data)
        return done(verdict, reason, candidate=str(location))
    return done(verdict, reason)


class GeneratorDeadline(provider.ProviderError):
    """The supervisor has too little wall time left to start the generator."""


def run_generator(source, sandbox=None):
    # Qwen sometimes puts a complete one-integer input in the generator field.
    if re.fullmatch(rb'[+-]?[0-9]+(?:\r?\n)?', source):
        return source if source.endswith(b'\n') else source + b'\n'
    try:
        result = (sandbox or runner.Sandbox()).run(source, 'py', b'', 5, 256, output_limit=INPUT_LIMIT + 1)
    except OSError:
        raise runner.Unavailable('Среда запуска генератора недоступна') from None
    if result.status == 'wall_timeout' and result.elapsed_ms == 0 and result.stderr == b'Insufficient search time remaining':
        raise GeneratorDeadline('Недостаточно времени до дедлайна для запуска следующего seed')
    if result.status != 'ok':
        tail = result.stderr.decode('utf-8', errors='replace').strip().splitlines()[-1:] or ['']
        raise provider.ProviderError(f'Генератор завершился со статусом {result.status}: {tail[0][:200]}')
    if not result.stdout:
        raise provider.ProviderError('Генератор вернул пустой stdout')
    return result.stdout


def parser():
    root = argparse.ArgumentParser(prog='python -m harness')
    commands = root.add_subparsers(dest='command', required=True)
    for name in ('list', 'prepare', 'check', 'generate', 'review', 'report'):
        sub = commands.add_parser(name)
        if name != 'report':
            sub.add_argument('--archive', type=Path, required=True)
        if name in ('prepare', 'check', 'generate', 'review'):
            sub.add_argument('--pair', required=True)
        if name in ('check', 'generate', 'report'):
            sub.add_argument('--state', type=Path, default=Path(os.environ.get('HACK_STATE', '.harness')))
        if name in ('check', 'generate'):
            sub.add_argument('--checker', choices=['auto', 'tokens'], default='auto')
        if name == 'check':
            sub.add_argument('--input', type=Path, required=True)
            sub.add_argument('--hypothesis', default='')
        if name == 'prepare':
            sub.add_argument('--directory', type=Path, required=True)
        if name in ('generate', 'review'):
            sub.add_argument('--provider', choices=['qwen'], required=True)
            sub.add_argument('--model-timeout', type=float, default=30)
            sub.add_argument('--max-tokens', type=int, default=4096)
            sub.add_argument('--hint', default='')
            sub.add_argument('--mock', action='store_true')
        if name == 'generate':
            sub.add_argument('--response-format', choices=provider.RESPONSE_FORMATS, default='input')
            sub.add_argument('--attempts', type=int, default=1)
        if name == 'report':
            sub.add_argument('--follow', action='store_true')
    return root


def main():
    args = parser().parse_args()
    try:
        if args.command == 'report':
            previous = None
            while True:
                snapshot = history.events(args.state)
                if snapshot != previous:
                    emit(snapshot)
                    previous = snapshot
                if not args.follow:
                    return 0
                sleep(1)
        archive = Archive(args.archive)
        if args.command == 'list':
            emit([{'pair': pair, 'language': language} for pair, language in archive.list()])
            return 0
        pair = archive.pair(args.pair)
        if args.command == 'review':
            if not (0 < args.model_timeout <= 300 and 1 <= args.max_tokens <= 32768):
                raise ValueError('Лимиты ревью: 0–300 с на запрос, 1–32768 токенов')
            findings = provider.review(pair, args.mock, args.model_timeout, args.max_tokens, args.hint)
            emit({'pair': pair.id, 'findings': findings})
            return 0
        if args.command == 'prepare':
            args.directory.mkdir(parents=True, exist_ok=True)
            for name, data in [
                ('statement.md', pair.statement.encode()),
                (f'reference.{pair.reference_language}', pair.reference),
                (f'{pair.id}.{pair.language}', pair.candidate),
            ]:
                with (args.directory / name).open('xb') as output:
                    output.write(data)
            emit({'pair': pair.id, 'directory': str(args.directory)})
            return 0
        state = args.state.resolve()
        if args.command == 'check':
            emit(check(pair, read_input(args.input), state,
                       args.checker == 'auto', args.hypothesis))
            return 0
        if not (1 <= args.attempts <= 20 and 0 < args.model_timeout <= 300 and 1 <= args.max_tokens <= 32768):
            raise ValueError('Лимиты генерации: 1–20 запросов, 0–300 с на запрос, 1–32768 токенов')
        for _ in range(args.attempts):
            generator_log = {}
            try:
                data, hypothesis = provider.generate(pair, args.mock, args.model_timeout,
                                                     args.max_tokens, args.hint, args.response_format)
                if args.response_format == 'generator':
                    generator_log = {'generator': data.decode('utf-8'), 'hypothesis': hypothesis,
                                     'response_format': args.response_format, 'mock': args.mock}
                    data = run_generator(data)
                result = check(pair, data, state, args.checker == 'auto', hypothesis)
            except runner.Unavailable:
                result = {'pair': pair.id, 'verdict': 'inconclusive', 'infrastructure': True,
                          'reason': 'Среда запуска генератора недоступна'}
                history.provider_event(state, {**result, **generator_log})
                emit(result)
                return 1
            except ValueError as error:
                result = {'pair': pair.id, 'verdict': 'provider_error', 'reason': str(error)}
                history.provider_event(state, {**result, **generator_log})
                emit(result)
                return 1
            history.provider_event(state, {'pair': pair.id, 'id': result['id'], 'verdict': result['verdict'],
                                           'hypothesis': hypothesis, 'duplicate': result['duplicate'],
                                           'mock': args.mock, 'response_format': args.response_format,
                                           **generator_log})
            emit(result)
            if result['verdict'] == 'candidate':
                break
        return 0
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, KeyError, BadZipFile) as error:
        emit({'verdict': 'error', 'reason': str(error)})
        return 1


if __name__ == '__main__':
    sys.exit(main())
