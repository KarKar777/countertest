"""Parallel counter-test hunt with Qwen agents.

    ./run.sh qwen                      # all pairs not yet hacked, 6 parallel Qwen requests
    ./run.sh qwen 3-4 5-1 --attempts 20 --focus TL
    ./run.sh qwen --submit             # send confirmed counter-tests as soon as they appear

Pipeline for one pair:
  1. reviewer agent (once per pair, cached): static review of the solution -> suspicious lines;
  2. generator agent: a weighted random strategy from harness/strategies.py (WA/TL/RE/ML),
     the reviewer's finding when chosen, and a digest of previous attempts;
  3. local check: reference vs solution in the sandbox, then output checkers;
  4. confirmation: auto_review recomputes the answer for known statements; a crash or
     timeout on a validated input is accepted; for unknown statements a validator agent
     checks admissibility against the statement;
  5. submission (with --submit): cumulative ZIP through client.py, at most every 31 s.
"""
import argparse
from copy import copy
from collections import Counter
from contextlib import nullcontext
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import datetime
from hashlib import sha256
import json
import math
import os
import subprocess
import sys
import shutil
import tempfile
from pathlib import Path
import threading
import time
import fcntl

from . import array_profile, auto_review, checker, history, provider, runner, strategies
from .__main__ import GeneratorDeadline, check, run_generator
from .examples import DATA, PROJECT
from .final import run_initial_sampling
from .source import Archive
from .submit import Submitter


FATAL_HTTP = ('HTTP 401', 'HTTP 403')
RETRY_HTTP = ('HTTP 429', 'HTTP 502', 'HTTP 503', 'HTTP 504')
# The server limits concurrent generations per key: waiting a little is enough.
RATE_LIMIT_PAUSE = (10, 15, 20, 30)
BENCHMARK_RETRY_PAUSE = (1, 2, 4, 8, 15, 30)
STATUS_EVERY = 60
HACKED_REFRESH = 300
SMALL_INPUT = 300
REVIEW_CACHE_VERSION = 3


class Fatal(RuntimeError):
    pass


class PreparedPair:
    """Private, read-only-at-runtime build directories for this search process."""
    def __init__(self, pair, root):
        self.backend = runner.Sandbox()
        self.programs = {}
        for role, source, language in [('reference', pair.reference, pair.reference_language),
                                       ('solution', pair.candidate, pair.language)]:
            directory = root / pair.id / role
            directory.mkdir(parents=True)
            command = self.backend.prepare(str(directory), source, language, pair.memory_mib)
            if language == 'py':
                syntax = self.backend._run(str(directory), [*command[:-1], '-c',
                    'import sys; compile(open(sys.argv[1],"rb").read(), sys.argv[1], "exec")', command[-1]],
                    b'', 5, pair.memory_mib)
                if syntax.status != 'ok':
                    raise ValueError(f'{role}: {syntax.stderr.decode(errors="replace")[:800]}')
            if isinstance(command, runner.Run) and command.status == 'compile_error':
                reason = command.stderr.decode(errors='replace')[:800]
                raise ValueError(f'{role}: {command.status}: {reason}')
            self.programs[source, language] = (directory, command)

    def run(self, source, language, data, cpu_seconds, memory_mib):
        directory, command = self.programs[source, language]
        if isinstance(command, runner.Run):
            return command
        # Isolate writes and concurrent runs, including on macOS.
        filename = 'solution.py' if language == 'py' else 'program'
        with tempfile.TemporaryDirectory() as work:
            path = Path(work).resolve() / filename
            shutil.copy2(directory / filename, path)
            return self.backend._run(work, command, data, cpu_seconds, memory_mib)


@dataclass
class PairState:
    pair: object
    attempts: int = 0
    in_flight: int = 0
    done: str = ''                 # '', 'found', 'hacked', 'exhausted'
    recent: list = field(default_factory=list)
    log: list = field(default_factory=list)
    findings: list = None          # None until the reviewer ran
    retry_attempt: tuple = None
    sampled: bool = False
    sampling_error: str = ''
    reviewing: bool = False
    custom: list = field(default_factory=list)
    prepared: object = None
    preparing: bool = False
    review_hints: list = field(default_factory=list)
    candidates: int = 0
    note: str = ''
    best_ratio: float = 0.0        # slowest solution/reference time ratio seen so far
    best_timing: str = ''          # its timing note and input preview, for TL feedback


@dataclass
class Outcome:
    kind: str                      # attempt | review | rate_limited
    pair_id: str
    strategy: object = None
    verdict: str = ''
    reason: str = ''
    hypothesis: str = ''
    seconds: float = 0.0
    data: bytes = b''
    result: dict = None
    confirmation: tuple = None     # (status, reason, source): confirmed | rejected
    findings: list = None
    fatal: str = ''
    hint: str = ''                 # what was asked of Qwen (shown in the terminal)


class Console:
    def __init__(self):
        self.lock = threading.Lock()
        self.started = time.monotonic()

    def line(self, text):
        with self.lock:
            print(f'{datetime.now():%H:%M:%S}  {text}', flush=True)

    def elapsed(self):
        return time.monotonic() - self.started


class Gate:
    """Adaptive limit of concurrent Qwen requests (AIMD) plus a shared pause after HTTP 429.

    The server's concurrency limit is unknown: every 429 lowers the limit to what was running
    minus one and pauses everyone; every few successes raise it by one up to --workers.
    Simultaneous 429s from one burst count once, so the pause does not escalate needlessly.
    """
    GROW_AFTER = 4

    def __init__(self, maximum, fast_retry=False):
        self.maximum = maximum
        self.fast_retry = fast_retry
        self.request = threading.local()
        self.limit = maximum
        self.active = 0
        self.successes = 0
        self.until = 0.0
        self.streak = 0
        self.last_hit = -math.inf
        self.condition = threading.Condition()

    def __enter__(self):
        with self.condition:
            while True:
                if time.monotonic() >= getattr(self, 'deadline', math.inf):
                    raise provider.ProviderError('Исчерпано время ожидания Qwen')
                delay = self.until - time.monotonic()
                if delay <= 0 and self.active < self.limit:
                    self.request.started = time.monotonic()
                    self.active += 1
                    return self
                self.condition.wait(timeout=max(0.05, min(delay, 1.0)) if delay > 0 else 1.0)

    def __exit__(self, exc_type, error, traceback):
        with self.condition:
            if isinstance(error, provider.ProviderError) and str(error).startswith(RETRY_HTTP):
                self.hit(error.retry_after)
            self.active -= 1
            self.condition.notify_all()
        return False

    def ok(self):
        with self.condition:
            self.streak = 0
            self.successes += 1
            if self.successes >= self.GROW_AFTER and self.limit < self.maximum:
                self.limit += 1
                self.successes = 0
            self.condition.notify_all()

    def hit(self, retry_after=0.0):
        """Register a 429; returns (pause seconds, new limit)."""
        with self.condition:
            now = time.monotonic()
            self.successes = 0
            # A request admitted after the previous error is a new retry, even
            # when our first backoff was just a second. Earlier siblings share it.
            started = getattr(self.request, 'started', None)
            new_burst = started > self.last_hit if started is not None else now - self.last_hit > 5
            if new_burst:
                self.streak += 1
                self.limit = max(1, min(self.limit, self.active) - 1)
                pauses = BENCHMARK_RETRY_PAUSE if self.fast_retry else RATE_LIMIT_PAUSE
                pause = pauses[min(self.streak - 1, len(pauses) - 1)]
                self.until = max(self.until, now + pause)
                self.last_hit = now
            self.until = max(self.until, now + retry_after)
            return max(0, round(self.until - now)), self.limit


# ---------------------------------------------------------------- agents

def review_agent(pair, args):
    if args.focus == 'TL' and not args.wa_only:
        hint = ('Разбери время работы решения. Найди дорогую операцию, число вызовов и условия '
                'раннего выхода. Укажи, как допустимыми значениями сохранить дорогую ветвь на многих шагах. '
                'При разбиении учти выбор среди равных опор, при обходе дерева — число посещённых ветвей. '
                'В explanation назови конкретное свойство данных, почему оно сохраняется и почему эталон '
                'успеет. Для каждой из максимум трёх находок укажи строку и test_mode benchmark.')
    else:
        hint = ('Сравни решение с условием и эталоном. Ищи сначала проверяемые причины '
                'неправильного ответа: жёсткие границы поиска и перебора, округление с учётом '
                'допуска, восстановление ответа из промежуточного состояния. '
                'Для возможного TL укажи дорогую операцию, число её вызовов и свойство данных, '
                'при котором ранний выход не срабатывает. Для такой находки выбери benchmark. '
                'Для каждой из максимум трёх находок назови строку и в explanation укажи '
                'первое расхождение вычислений, свойство допустимого входа и прогноз результата. '
                'Укажи test_mode: input для маленького случая, generator если нужна '
                'строго заданная большая структура, '
                'benchmark для сравнения времени вычислений. Разные допустимые ответы '
                'считай эквивалентными. Возвращай разные гипотезы без повторов.')
    try:
        findings = provider.review(pair, False, min(args.timeout, 120), 2048, hint)
    except provider.ProviderError as error:
        if str(error).startswith(RETRY_HTTP):
            raise
        return [], str(error)
    return [f for f in findings if isinstance(f, dict)][:6], ''


def confirm(pair, data, result, generator_source, args, gate=None):
    decision = auto_review.review_candidate(pair, data, result)
    if decision is not None:
        return ('confirmed' if decision.confirmed else 'rejected'), decision.reason, 'auto_review'
    digest = sha256(pair.statement.encode()).hexdigest()
    status = result.get('solution', {}).get('status')
    if result.get('reference', {}).get('status') != 'ok':
        return 'pending_review', 'Эталон не завершился успешно', 'pending'
    if (status == 'ok' and result.get('input_status') == 'validated'
            and (digest in checker.JUDGES or digest in checker.CHECKERS)):
        return 'confirmed', result['reason'], 'checker'
    outputs = {role: result.get(role, {}).get('stdout', '') for role in ('reference', 'solution')}
    if status != 'ok' or len(data) + sum(len(value) for value in outputs.values()) > 20000:
        return 'pending_review', 'Недостаточно данных для полной проверки', 'pending'
    content = json.dumps({'statement': pair.statement, 'input': data.decode(errors='replace'),
                          'outputs': outputs}, ensure_ascii=False)
    try:
        with gate or nullcontext():
            answer = provider.ask_json(
                'Проверь весь вход и оба ответа по условию, включая допуски и равноправные ответы. '
                'Верни JSON с полями valid (вход допустим), reference_correct, solution_correct '
                '(true/false либо null при неопределённости) и reason с конкретным обоснованием.',
                content, timeout=args.timeout, max_tokens=1024, temperature=0.0)
    except provider.ProviderError as error:
        return 'pending_review', str(error), 'pending'
    reason = 'Агент-валидатор: ' + str(answer.get('reason') or '')[:300]
    if answer.get('valid') is False or answer.get('solution_correct') is True:
        return 'rejected', reason, 'agent'
    if (answer.get('valid') is True and answer.get('reference_correct') is True
            and answer.get('solution_correct') is False and answer.get('reason')):
        return 'confirmed', reason, 'agent'
    return 'pending_review', reason, 'pending'


# ---------------------------------------------------------------- one attempt

def describe_input(data):
    """Small inputs verbatim, large ones as their beginning plus size (for the do-not-repeat list)."""
    if not data:
        return ''
    if len(data) <= SMALL_INPUT:
        return data.decode('utf-8', errors='replace')
    head = ' '.join(data[:80].decode('utf-8', errors='replace').split())
    return f'{head} … ({len(data) // 1024} КБ)'


def observed_match(pair, reference, solution, reason):
    observed = f'reference={reference[:160]!r}, solution={solution[:160]!r}'
    if ('раскраска корректна' in reason and
            sha256(pair.statement.encode()).hexdigest() == checker.radio.STATEMENT):
        delta, coloring = checker.radio.match_difference(reference, solution)
        observed += f'. Оба ответа приняты: {coloring}, |R_ref − R_sol|={delta:.3g}'
    return observed


def timing_note(result):
    """'решение 710 мс, эталон 280 мс (2.5×)' for a finished run, else ''."""
    solution, reference = (result or {}).get('solution') or {}, (result or {}).get('reference') or {}
    if solution.get('elapsed_ms') is None or reference.get('elapsed_ms') is None:
        return '', 0.0
    ratio = (solution['elapsed_ms'] + 1) / (reference['elapsed_ms'] + 1)
    return (f'решение {solution["elapsed_ms"]} мс ({solution.get("status")}), '
            f'эталон {reference["elapsed_ms"]} мс, отношение {ratio:.1f}×'), ratio


def build_hint(state, strategy, custom):
    """A strategy and a bounded digest of actual outcomes from earlier attempts."""
    parts = [strategy.prompt]
    if custom:
        parts.append(custom)
    parts.append('В гипотезе назови один участок кода и свойство допустимого входа, которое его проверяет. '
                 'Учитывай гарантии структуры и сумму размеров. Пиши кратко, используй свой пример.')
    tried = list(dict.fromkeys(e['input'] for e in state.log
                              if e['verdict'] == 'match' and e.get('input')))[-8:]
    if tried:
        parts.append('На этих входах ответы совпали: ' + json.dumps(tried, ensure_ascii=False))
    ideas = []
    for entry in state.log[-3:]:
        idea = f'{entry["verdict"]}: {entry.get("hypothesis", "")[:240]}'
        if entry.get('reason'):
            idea += ' Причина: ' + entry['reason'][-450:]
        if entry.get('input'):
            idea += f' Вход: {entry["input"]!r}.'
        if entry.get('observed'):
            idea += ' Фактические ответы: ' + entry['observed']
        if entry.get('timing'):
            idea += f' Время: {entry["timing"]}.'
        if entry['verdict'] == 'match':
            idea += ' Проверь, достигнута ли нужная ветвь и где сработал ранний выход.'
        elif entry['verdict'] == 'invalid_input':
            idea += ' Исправь указанное нарушение формата или ограничений.'
        ideas.append(idea)
    if ideas:
        parts.append('Не сработало: ' + ' | '.join(ideas))
    if strategy.kind == 'TL' and state.best_timing:
        # Hill-climb the worst case instead of starting from scratch every time.
        parts.append(f'Самый медленный для решения вход пока: {state.best_timing}. Лимит '
                     f'{state.pair.cpu_seconds:g} с. Измени структуру так, чтобы решение работало ещё дольше '
                     'относительно эталона.')
    return ' '.join(parts)


def shown_hint(state, strategy, custom):
    """The hint as printed: strategy text, reviewer finding, note about the attempt digest."""
    text = custom or strategy.prompt
    if state.log:
        text += f' | + сводка {min(len(state.log), 4)} прошлых попыток'
    return text


def stress_run(pair, source, repeat, campaign, hypothesis, sandbox=None, event=None, deadline=math.inf):
    """Run one Qwen generator with `repeat` seeds; stop at the first discrepancy."""
    last, variants, fresh = None, 0, 0
    fresh_match = fresh_other = None
    matches = 0
    counts = Counter()
    colorings = Counter()
    max_power_delta = 0.0
    radio_task = sha256(pair.statement.encode()).hexdigest() == checker.radio.STATEMENT
    errors = Counter()
    rejected = set()
    if (campaign / 'history.sqlite3').exists():
        with history.connect(campaign) as db:
            rejected = set(history.rejected_checks(campaign, db))
    for seed in range(repeat):
        if time.monotonic() >= deadline:
            if last is None:
                raise GeneratorDeadline('Время стресса истекло до первого seed')
            break
        try:
            data = run_generator(strategies.seeded(source, seed).encode(), sandbox.backend if sandbox else None)
        except GeneratorDeadline:
            if last is None:
                raise
            break
        except provider.ProviderError as error:
            counts['generator_error'] += 1
            errors[str(error)] += 1
            if last is None and (errors[str(error)] >= 3 or seed == repeat - 1):
                raise
            continue
        variants += 1
        seed_event = {**event, 'seed': seed} if event else None
        result = check(pair, data, campaign, True, f'{hypothesis} [seed {seed}]',
                       sandbox=sandbox, event=seed_event)
        if result['id'] in rejected:
            result = {**result, 'verdict': 'rejected'}
        counts[result['verdict']] += 1
        if radio_task and result['verdict'] == 'match':
            delta, coloring = checker.radio.match_difference(result['reference']['stdout'], result['solution']['stdout'])
            max_power_delta = max(max_power_delta, delta)
            colorings[coloring] += 1
        last = (data, result)
        if result.get('infrastructure'):
            break
        if result.get('duplicate') or result['verdict'] == 'running':
            continue
        fresh += 1
        if result['verdict'] == 'candidate':
            break
        if result['verdict'] == 'match':
            matches += 1
            fresh_match = last
        else:
            fresh_other = last
    if last is None:
        raise provider.ProviderError('Генератор не напечатал ни одного теста')
    data, result = last
    if not result.get('infrastructure') and (result['verdict'] != 'candidate' or result.get('duplicate')):
        data, result = fresh_match or fresh_other or last
        reason = f'новых тестов {fresh} из {variants}, с совпадением {matches}'
        if matches < fresh and fresh_other:
            reason += f'; {fresh_other[1].get("reason", fresh_other[1]["verdict"])}'
        result = {**result, 'duplicate': fresh == 0, 'reason': reason}
    result = {**result, '_stress_counts': dict(counts), '_fresh': fresh}
    if colorings:
        summary = (f'Чекер принял оба ответа на {sum(colorings.values())} входах. '
                   f'Максимальная разница мощностей двух программ {max_power_delta:.3g}; '
                   f'допуск к оптимуму {checker.radio.POWER_TOLERANCE:g}. '
                   + ', '.join(f'{key}: {count}' for key, count in colorings.items()))
        result = {**result, '_match_feedback': summary, 'reason': result['reason'] + '. ' + summary}
        if event is not None:
            event['match_feedback'] = summary
    return data, result, variants


def attempt_job(state, strategy, custom, args, gate, campaign):
    pair = state.pair
    sampling = strategy.key == 'sampling'
    profile = args.array_profile
    profile_seed = args.seed if args.seed is not None else 0
    specified = args.wa_only and args.hint_mode == 'generator' and custom and strategy.key == 'review-generator'
    if profile:
        hint = ' '.join(filter(None, (custom, array_profile.instruction(profile, profile_seed))))
    elif specified:
        hint = custom
    elif sampling:
        hint = strategy.prompt
    else:
        hint = build_hint(state, strategy, custom)
    display_hint = hint if specified or profile else shown_hint(state, strategy, custom)
    if sampling and state.sampling_error:
        hint += f' Исправь ошибку предыдущего генератора: {state.sampling_error}. Проверь точку входа и печать.'
    event = {'pair': pair.id, 'mock': False, 'hint': hint, 'strategy': strategy.key,
             'kind': strategy.kind, 'response_format': 'plain' if strategy.response_format == 'input' else strategy.response_format}
    plan_first = not sampling and not specified and args.plan_first and strategy.kind == 'WA'
    if plan_first:
        hint += (' Перед созданием входа сравни два допустимых малых случая. Для каждого оцени '
                 'результаты эталона и решения. Выбери случай с конкретным расхождением и проверь '
                 'его по ограничениям условия и истории попыток. В поле гипотезы кратко укажи '
                 'условие расхождения и прогноз обоих ответов, затем дай вход в заданном формате.')
    if args.wa_only and not sampling and not specified:
        hint += ' Нужен допустимый вход, на котором обе программы штатно завершаются. Сравни математические ответы.'
    if sha256(pair.statement.encode()).hexdigest() == checker.radio.STATEMENT:
        hint += (' Проверь формат до ответа: разные точки на целочисленной решётке. '
                 'Для каждой координаты нужен токен целого числа; десятичные приближения недопустимы. '
                 'Чекер отдельно сравнивает каждую мощность с оптимумом при допуске 1e-6. '
                 'Если предсказываешь WA, оцени отклонение от оптимума или укажи конфликтующую пару '
                 'одноцветных вышек. Смена меток частот сама по себе допустима.')
    event['hint'] = hint
    if profile:
        event.update(array_profile=profile, profile_seed=profile_seed)
    event['plan_first'] = plan_first
    started = time.monotonic()
    generator_source = ''
    try:
        max_tokens = 3072 if strategy.response_format == 'generator' else 2048
        if plan_first:
            max_tokens = 8192
        event['max_tokens'] = max_tokens
        with gate:
            started = time.monotonic()

            focus = 'sampling' if sampling else strategy.focus
            if specified or profile:
                focus = 'specified_input'

            def generate(budget):
                return provider.generate(pair, False, args.timeout, budget, hint, event['response_format'],
                                         focus=focus, temperature=args.temperature)
            try:
                data, hypothesis = generate(max_tokens)
            except provider.TruncatedCompletion as error:
                deadline = min(getattr(args, 'generation_deadline', math.inf),
                               float(os.environ.get('HARNESS_SEARCH_DEADLINE', 'inf')))
                if deadline - time.monotonic() < args.timeout:
                    raise
                event['retry_reason'] = str(error)
                event['retry_max_tokens'] = 2 * max_tokens
                data, hypothesis = generate(2 * max_tokens)
        gate.ok()
        if strategy.response_format == 'generator':
            generator_source = data.decode('utf-8', errors='replace')
            event['generator'] = generator_source
        if sampling or strategy.repeat > 1:
            data, result, variants = stress_run(pair, generator_source, strategy.repeat, campaign, hypothesis, state.prepared, event,
                                               deadline=args.generation_deadline)
            event['variants'] = variants
            event['stress_counts'] = result['_stress_counts']
            event['fresh_inputs'] = result['_fresh']
            result = {**result, '_variants': variants}
        else:
            if profile:
                try:
                    data = run_generator(data)
                    event['profile_summary'] = array_profile.validate(profile, profile_seed, data)
                except GeneratorDeadline:
                    raise
                except (ValueError, provider.ProviderError) as error:
                    reason = str(error)
                    history.provider_event(campaign, {**event, 'verdict': 'profile_mismatch', 'reason': reason})
                    print(f'{pair.id}: профиль не совпал — {reason} Запрашиваю исправление.', flush=True)
                    hint += f' Исправь генератор. Проверка его stdout: {reason}'
                    event.update(hint=hint, profile_repair=reason)
                    with gate:
                        source, hypothesis = generate(max_tokens)
                    gate.ok()
                    generator_source = source.decode()
                    event['generator'] = generator_source
                    data = run_generator(source)
                    event['profile_summary'] = array_profile.validate(profile, profile_seed, data)
            elif strategy.response_format == 'generator':
                data = run_generator(data)
            result = check(pair, data, campaign, True, hypothesis, sandbox=state.prepared, event=event)
            if result.get('duplicate') and not sampling and not profile:
                # Ask once more within the same attempt instead of burning it on a repeat.
                event['duplicate_retry'] = describe_input(data)[:200]
                retry_hint = (hint + f' Вход {describe_input(data)[:200]!r} уже проверен и не сломал решение — '
                              'дай принципиально другой вход.')
                with gate:
                    data, hypothesis = provider.generate(
                        pair, False, args.timeout, max_tokens, retry_hint, event['response_format'],
                        focus=strategy.focus, temperature=min(1.3, (args.temperature or 0.8) + 0.4))
                gate.ok()
                if strategy.response_format == 'generator':
                    generator_source = data.decode('utf-8', errors='replace')
                    event['generator'] = generator_source
                    data = run_generator(data)
                result = check(pair, data, campaign, True, hypothesis, sandbox=state.prepared, event=event)
    except GeneratorDeadline as error:
        history.provider_event(campaign, {**event, 'verdict': 'deadline', 'reason': str(error)})
        return Outcome('attempt', pair.id, strategy, 'deadline', str(error), seconds=time.monotonic() - started)
    except provider.ProviderError as error:
        text = str(error)
        verdict = 'format_error' if isinstance(error, provider.CompletionFormatError) else 'provider_error'
        if verdict == 'provider_error' and 'генератор' in text.lower():
            verdict = 'generator_error'
        history.provider_event(campaign, {**event, 'verdict': 'provider_error', 'attempt_verdict': verdict, 'reason': text})
        if text.startswith(RETRY_HTTP):
            with gate.condition:
                pause, limit = max(0, round(gate.until - time.monotonic())), gate.limit
            return Outcome('rate_limited', pair.id, strategy,
                           reason=f'пауза {pause} с, одновременных запросов теперь {limit}')
        return Outcome('attempt', pair.id, strategy, verdict, text[-450:], seconds=time.monotonic() - started,
                       fatal=text if text.startswith(FATAL_HTTP) else '', hint=display_hint)
    except runner.Unavailable as error:
        return Outcome('attempt', pair.id, strategy, 'infrastructure', str(error), fatal=str(error))
    except (ValueError, OSError, UnicodeError) as error:      # e.g. generator printed more than 15 MiB
        history.provider_event(campaign, {**event, 'verdict': 'invalid_input', 'reason': str(error)})
        return Outcome('attempt', pair.id, strategy, 'invalid_input', str(error)[:200],
                       seconds=time.monotonic() - started)
    if result['verdict'] != 'candidate' or result.get('duplicate'):
        history.provider_event(campaign, {**event, 'id': result.get('id'), 'verdict': result['verdict'],
                                          'hypothesis': hypothesis, 'duplicate': result.get('duplicate', False)})
    verdict = result['verdict']
    if verdict == 'running' or result.get('duplicate'):
        verdict = 'duplicate'          # the same bytes were (or are being) checked by another attempt
    outcome = Outcome('attempt', pair.id, strategy, verdict, result.get('reason', ''), hypothesis,
                      time.monotonic() - started, data, result, hint=display_hint)
    if result.get('infrastructure'):
        outcome.fatal = result.get('reason', 'Среда запуска недоступна')
    if result['verdict'] == 'candidate' and result.get('duplicate'):
        with history.connect(campaign) as db:
            previous = db.execute('SELECT status FROM candidate_reviews WHERE id=?', (result['id'],)).fetchone()
            if (not previous or previous[0] == 'pending_review') and result['id'] not in history.rejected_checks(campaign, db):
                outcome.verdict = 'candidate'
    if outcome.verdict == 'candidate' and state.done in ('', 'found'):
        outcome.confirmation = confirm(pair, data, result, generator_source, args, gate)
    return outcome


# ---------------------------------------------------------------- engine

def judged_hacked():
    child = subprocess.run([sys.executable, str(PROJECT / 'client.py'), 'progress'], cwd=PROJECT,
                           capture_output=True, text=True, timeout=60)
    results = json.loads(child.stdout)['results']
    return {pair for pair, status in results.items() if status == 'HACKED'}


def record_review(campaign, pair, result, data, reason):
    """Keep a confirmation that auto_review cannot reproduce, for ./run.sh bundle and --submit."""
    path = campaign / 'review-hunt.json'
    manifest = {'format': 'harness-review-v1', 'checks': []}
    if path.is_file():
        manifest = json.loads(path.read_text(encoding='utf-8'))
    manifest['checks'] = [c for c in manifest['checks'] if c.get('id') != result['id']]
    manifest['checks'].append({'pair': pair.id, 'id': result['id'], 'sha256': sha256(data).hexdigest(),
                               'origin': 'organizer-qwen', 'confirmed': True,
                               'review_version': 2, 'validity': reason, 'failure': result.get('reason', '')})
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    temporary.replace(path)


class Hunt:
    def __init__(self, args, *, sampling_only=False):
        self.sampling_only = sampling_only
        self.args = args
        self.console = Console()
        self.gate = Gate(args.workers, fast_retry=args.wa_only or sampling_only)
        self.campaign = args.state
        self.archive = Archive(args.archive)
        self.rng = strategies.new_rng(args.seed)
        self.stats = Counter()
        self.by_strategy = Counter()
        self.found_by_strategy = Counter()
        self.submitter = None
        self.submit_pending = False
        self.submissions = 0
        self.backups = set()
        self.watching = []             # [submission_id, {pair: check id}, next poll time]
        self.hacked_checked = 0.0
        self.log_path = self.campaign / 'hunt' / 'attempts.jsonl'

    # -- setup
    def select_pairs(self):
        available = [key for key, _ in self.archive.list()]
        wanted = []
        for token in self.args.pairs:
            if token == 'all':
                continue
            # A bare task number selects all its pairs: "5" -> 5-1 ... 5-5.
            matches = [key for key in available if key.split('-')[0] == token] if '-' not in token else [token]
            wanted.extend(matches or [token])
        wanted = list(dict.fromkeys(wanted)) or available
        unknown = sorted(set(wanted) - set(available))
        if unknown:
            raise ValueError('В архиве нет пар: ' + ', '.join(unknown))
        states = {key: PairState(self.archive.pair(key), custom=list(self.args.hint)) for key in wanted}
        if self.args.array_profile and any(sha256(s.pair.statement.encode()).hexdigest()
                                           != auto_review.INTERVAL_STATEMENT for s in states.values()):
            raise ValueError('--array-profile применим к задаче об интересных отрезках')
        confirmed = {e['pair'] for e in Submitter(self.args.archive, self.campaign, dry_run=True).manifest()}
        for key, state in states.items():
            if key in confirmed:
                state.done, state.note = 'found', 'подтверждённый контртест уже есть в истории'
        self.refresh_hacked(states, force=True)
        if not self.sampling_only:
            self.recheck_pending(states)
            self.load_tried(states)
        return states

    def load_tried(self, states):
        """Small inputs already checked in earlier runs, so Qwen is told not to repeat them."""
        if not (self.campaign / 'history.sqlite3').is_file():
            return
        with history.connect(self.campaign) as db:
            for key, state in states.items():
                rows = db.execute("""
                    SELECT substr(c.input,1,400), length(c.input),
                           coalesce(json_extract(e.result,'$.hypothesis'),json_extract(c.result,'$.hypothesis'),''),
                           coalesce(json_extract(c.result,'$.verdict'),json_extract(e.result,'$.attempt_verdict'),
                                    json_extract(e.result,'$.verdict')),
                           coalesce(json_extract(e.result,'$.match_feedback'),json_extract(c.result,'$.reason'),json_extract(e.result,'$.reason'),''),
                           json_extract(c.result,'$.reference.stdout'), json_extract(c.result,'$.solution.stdout')
                    FROM provider_events e LEFT JOIN checks c
                      ON c.id=json_extract(e.result,'$.id') AND c.pair=e.pair
                    WHERE e.pair=? AND json_extract(e.result,'$.mock')=0
                      AND NOT (coalesce(json_extract(e.result,'$.reason'),'') GLOB 'HTTP 429*'
                               OR coalesce(json_extract(e.result,'$.reason'),'') GLOB 'HTTP 50[234]*')
                    ORDER BY e.event_id DESC LIMIT 8
                """, (key,)).fetchall()
                for head, size, hypothesis, verdict, reason, ref, sol in reversed(rows):
                    preview = describe_input(head or b'')
                    if size and size > SMALL_INPUT:
                        preview = f'{" ".join(head[:80].decode(errors="replace").split())} … ({size} байт)'
                    observed = ''
                    if verdict == 'match' and ref is not None and sol is not None:
                        observed = observed_match(state.pair, ref, sol, reason)
                    state.log.append(dict(label='история', verdict=verdict, reason=reason,
                                          hypothesis=hypothesis, input=preview, observed=observed))

    def recheck_pending(self, states):
        """Re-run unconfirmed live-Qwen candidates with the current runner and output checkers."""
        import sqlite3
        database = self.campaign / 'history.sqlite3'
        if not database.is_file():
            return
        with history.connect(self.campaign) as db:
            rejected = history.rejected_checks(self.campaign, db)
            rows = db.execute("""
                SELECT DISTINCT c.id, c.pair, c.input, json_extract(e.result, '$.hypothesis')
                FROM provider_events e JOIN checks c ON c.id = json_extract(e.result, '$.id') AND c.pair = e.pair
                WHERE json_extract(e.result, '$.verdict') = 'candidate' AND json_extract(e.result, '$.mock') = 0
            """).fetchall()
        for identifier, pair_id, data, hypothesis in rows:
            state = states.get(pair_id)
            if not state or state.done or identifier in rejected:
                continue
            with history.connect(self.campaign) as db:
                previous = json.loads(db.execute('SELECT result FROM checks WHERE id=?', (identifier,)).fetchone()[0])
            if history.check_id(state.pair, data, previous['settings']) != identifier:
                continue
            result = check(state.pair, data, self.campaign, True, hypothesis or 'перепроверка')
            if result['id'] != identifier:
                history.provider_event(self.campaign, {'pair': pair_id, 'id': result['id'], 'verdict': result['verdict'],
                                                       'hypothesis': hypothesis, 'mock': False, 'recheck_of': identifier})
            if result['verdict'] in ('inconclusive', 'running'):
                continue
            if result['verdict'] != 'candidate':
                history.reject(self.campaign, identifier, f'перепроверка: {result["verdict"]} — {result.get("reason", "")}')
                continue
            status, reason, source = confirm(state.pair, data, result, '', self.args, self.gate)
            self.console.line(f'{pair_id:<5} перепроверка кандидата: {status} — {reason}')
            history.record_decision(self.campaign, result['id'], status, reason)
            if status == 'confirmed':
                if source != 'auto_review':
                    record_review(self.campaign, state.pair, result, data, reason)
                state.done, state.note = 'found', f'перепроверка: {reason}'
                self.submit_pending = True

    def refresh_hacked(self, states, force=False):
        if self.args.no_skip_hacked or (not force and time.monotonic() - self.hacked_checked < HACKED_REFRESH):
            return
        self.hacked_checked = time.monotonic()
        try:
            hacked = judged_hacked()
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
            self.console.line(f'Не удалось узнать прогресс в тест-системе ({error}); ищу по всем парам.')
            return
        for key in hacked & set(states):
            if states[key].done not in ('hacked',):
                if not force:
                    self.console.line(f'{key}: тест-система засчитала взлом, пара снята с поиска')
                states[key].done, states[key].note = 'hacked', 'тест-система: HACKED'

    # -- scheduling
    def next_job(self, states, running_reviews):
        waiting = {key for _, ids, _ in self.watching for key in ids}
        active = [s for s in states.values() if not s.done or
                  (s.done == 'found' and s.pair.id in waiting and s.pair.id not in self.backups)]
        if active and any(not s.done for s in active):
            active = [s for s in active if not s.done]
        if not active:
            return None
        if self.args.stress_tests:
            initial = [s for s in active if not s.sampled]
            if initial:
                active = initial
            elif self.sampling_only:
                return None
        # One generation per pair: its next prompt must see the previous result.
        # Fewest attempts first keeps the search breadth-first across pairs.
        for state in sorted(active, key=lambda s: (s.attempts + s.in_flight, int(s.pair.id.split('-')[1]), int(s.pair.id.split('-')[0]))):
            if state.prepared is None:
                if state.preparing:
                    continue
                state.preparing = True
                return ('prepare', state)
            if state.retry_attempt and not state.in_flight:
                strategy, custom = state.retry_attempt
                state.retry_attempt = None
                return ('attempt', state, strategy, custom)
            if self.args.stress_tests and not state.sampled:
                if not state.in_flight:
                    return ('attempt', state, strategies.sampling(self.args.stress_tests), None)
                continue
            if not self.args.no_review and state.findings is None and not state.reviewing:
                state.reviewing = True
                return ('review', state)
            if state.reviewing:
                continue
            if state.in_flight or (self.args.attempts and state.attempts + state.in_flight >= self.args.attempts):
                continue
            last = state.log[-1] if state.log else {}
            pivot = not state.custom and last.get('verdict') in ('match', 'duplicate') and bool(last.get('observed'))
            if state.custom:
                custom = state.custom.pop(0)
                mode = self.args.hint_mode or ('benchmark' if self.args.focus == 'TL' else 'input')
                strategy = strategies.REVIEW_MODES[mode]
                if not self.args.wa_only and mode != 'benchmark' and self.args.focus in ('TL', 'ML', 'RE'):
                    strategy = strategies.Strategy('custom-' + mode, self.args.focus, 'подсказка команды',
                                                   'Проверь указанное свойство входа.', strategy.response_format)
                if self.args.wa_only and strategy.kind != 'WA':
                    strategy = strategies.REVIEW
            elif not self.args.focus and not self.args.wa_only:
                strategy, custom = strategies.automatic_strategy(state.pair, self.rng, state.review_hints, state.recent)
            elif state.review_hints and (not pivot or self.args.focus == 'TL' and not self.args.wa_only):
                strategy, custom = state.review_hints.pop(0)
                if self.args.wa_only:
                    strategy = strategies.REVIEW
            else:
                custom = None
                if self.args.wa_only:
                    pool = [s for s in strategies.POOL if s.kind == 'WA' and s.response_format == 'input']
                    fresh = [s for s in pool if s.key not in state.recent[-8:]]
                    strategy = self.rng.choice(fresh or pool)
                else:
                    strategy = strategies.choose(state.pair, self.rng, (), state.recent, self.args.focus)
            if pivot and strategy.kind == 'TL':
                custom = (f'{custom or strategy.prompt} Прошлый вход дал верный ответ за отведённое время. '
                          'По его конструкции проверь частоту дорогой операции и момент отсечения. '
                          'Выбери изменение структуры, которое увеличит число операций.')
            elif pivot:
                custom = (f'{custom or strategy.prompt} Сменить гипотезу: предыдущее предсказание '
                          f'{last.get("hypothesis", "")[:320]} проверено на входе {last["input"]!r}. '
                          f'Наблюдение: {last["observed"]}. Чекер: {last.get("reason", "")[:240]}. '
                          'Выбери другое условие в коде с другой причиной расхождения. '
                          'Учитывай допустимую точность и равноправные варианты ответа.')
            state.recent.append(strategy.key)
            return ('attempt', state, strategy, custom)
        return None

    def run(self):
        with tempfile.TemporaryDirectory() as build_dir:
            return self.search(Path(build_dir))

    def search(self, build_dir):
        deadline = min(getattr(self.args, 'deadline', math.inf),
                       time.monotonic() + self.args.minutes * 60 if self.args.minutes else math.inf)
        self.args.generation_deadline = self.gate.deadline = deadline
        states = self.select_pairs()
        self.print_plan(states)
        if self.args.submit:
            self.submitter = Submitter(self.args.archive, self.campaign, client=PROJECT / 'client.py',
                                       interval=self.args.submit_interval)
            for answer in self.submitter.verdicts():
                for pair, verdict in answer['results'].items():
                    if pair in states and 'HACKED' in (verdict if isinstance(verdict, list) else [verdict]):
                        states[pair].done, states[pair].note = 'hacked', 'сохранённый вердикт джаджа'
            self.watching = self.submitter.unresolved()
            self.submit_pending = True
        last_status = time.monotonic()
        futures = {}
        idle_since = None
        with ThreadPoolExecutor(self.args.workers) as pool:
            try:
                while True:
                    # Keep one job more than the current Qwen limit: it does its local check meanwhile.
                    while len(futures) < min(self.args.workers, self.gate.limit + 1) and time.monotonic() < deadline:
                        job = self.next_job(states, futures)
                        if job is None:
                            break
                        if job[0] == 'prepare':
                            future = pool.submit(PreparedPair, job[1].pair, build_dir)
                        elif job[0] == 'review':
                            future = pool.submit(self.review_job, job[1])
                        else:
                            _, state, strategy, custom = job
                            state.in_flight += 1
                            future = pool.submit(attempt_job, state, strategy, custom, self.args,
                                                 self.gate, self.campaign)
                        futures[future] = job
                    if not futures:
                        self.flush_submission()
                        if self.submitter and (self.watching or self.submit_pending) and time.monotonic() < deadline:
                            idle_since = idle_since or time.monotonic()
                            self.poll_verdicts(states)
                            if math.isfinite(deadline) or time.monotonic() - idle_since < 60:
                                time.sleep(0.2)
                                continue
                        if time.monotonic() >= deadline:
                            self.console.line('Лимит времени исчерпан.')
                        break
                    idle_since = None
                    finished, _ = wait(futures, timeout=5, return_when=FIRST_COMPLETED)
                    for future in finished:
                        job = futures.pop(future)
                        if job[0] == 'prepare':
                            state = job[1]
                            try:
                                state.prepared = future.result()
                            except (OSError, ValueError, runner.Unavailable) as error:
                                state.done, state.note = 'unavailable', str(error)
                                self.console.line(f'{state.pair.id}: подготовка не удалась: {error}')
                            continue
                        self.handle(states, job, future.result())
                    self.flush_submission()
                    self.poll_verdicts(states)
                    if time.monotonic() - last_status >= STATUS_EVERY:
                        last_status = time.monotonic()
                        self.refresh_hacked(states)
                        self.print_status(states, len(futures))
            except KeyboardInterrupt:
                self.console.line('Остановка по Ctrl+C: дожидаюсь запущенных запросов…')
                for future in futures:
                    future.cancel()
            except Fatal as error:
                self.console.line(f'ОСТАНОВКА: {error}')
                for future in futures:
                    future.cancel()
                self.finish(states)
                return 1
        self.finish(states)
        return 0

    def review_job(self, state):
        started = time.monotonic()
        settings = {'review_version': REVIEW_CACHE_VERSION}
        if self.args.focus == 'TL' and not self.args.wa_only:
            settings['focus'] = 'TL'
        digest = history.check_id(state.pair, b'', settings)[:12]
        cache = self.campaign / 'hunt' / f'review-{state.pair.id}-{digest}.json'
        if cache.is_file():
            return Outcome('review', state.pair.id, findings=json.loads(cache.read_text(encoding='utf-8')),
                           reason='из кэша')
        try:
            with self.gate:
                findings, error = review_agent(state.pair, self.args)
        except provider.ProviderError as failure:
            findings, error = [], str(failure)
        if error.startswith(RETRY_HTTP):
            return Outcome('review', state.pair.id, findings=None, reason=error)
        self.gate.ok()
        if not error:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps(findings, ensure_ascii=False, indent=1), encoding='utf-8')
        return Outcome('review', state.pair.id, findings=findings, reason=error,
                       seconds=time.monotonic() - started)

    # -- results
    def handle(self, states, job, outcome):
        state = states[outcome.pair_id]
        if outcome.kind == 'review':
            state.reviewing = False
            if outcome.findings is None:
                return                                    # rate limited: review again later
            state.findings = outcome.findings
            for finding in outcome.findings:
                mode = 'benchmark' if self.args.focus == 'TL' and not self.args.wa_only else finding.get('test_mode')
                strategy = strategies.REVIEW_MODES.get(mode, strategies.REVIEW)
                state.review_hints.append((strategy, f'Строка {finding["line"]}: {finding["explanation"]}'))
            what = f'{len(outcome.findings)} подозрительных мест' if outcome.findings else 'замечаний нет'
            extra = f' ({outcome.reason})' if outcome.reason else ''
            self.console.line(f'{state.pair.id:<5} ревью: {what}{extra}')
            for finding in outcome.findings:
                self.console.line(f'{" " * 16}строка {finding.get("line")}: {finding.get("explanation", "")[:200]}')
            return
        state.in_flight -= 1
        if outcome.kind == 'rate_limited':
            state.retry_attempt = (job[2], job[3])
            self.stats['rate_limited'] += 1
            self.console.line(f'{state.pair.id:<5} сервер Qwen перегружен (429/5xx), {outcome.reason}; попытка повторится')
            return
        if job[2].key == 'sampling':
            if outcome.verdict in ('generator_error', 'format_error') and not state.sampling_error:
                state.sampling_error = outcome.reason
            else:
                state.sampled = True
        state.attempts += 1
        self.stats['attempts'] += 1
        self.stats[outcome.verdict] += 1
        strategy = outcome.strategy
        self.by_strategy[strategy.label] += 1
        observed = ''
        if (outcome.result or {}).get('verdict') == 'match' and outcome.result.get('reference'):
            observed = observed_match(state.pair, outcome.result['reference']['stdout'],
                                      outcome.result['solution']['stdout'], outcome.reason)
        timing, ratio = timing_note(outcome.result)
        if ratio > state.best_ratio and outcome.verdict in ('match', 'duplicate'):
            state.best_ratio = ratio
            state.best_timing = f'{timing}; вход {describe_input(outcome.data)[:160]!r}'
        state.log.append({'observed': observed, 'label': strategy.label, 'verdict': outcome.verdict,
                          'hypothesis': outcome.hypothesis, 'reason': outcome.reason,
                          'input': describe_input(outcome.data), 'timing': timing})
        self.write_log(state, outcome)
        if outcome.fatal:
            raise Fatal(outcome.fatal)
        self.print_attempt(state, outcome)
        if outcome.verdict == 'candidate' and outcome.confirmation and state.done != 'hacked':
            state.candidates += 1
            status, reason, source = outcome.confirmation
            history.record_decision(self.campaign, outcome.result['id'], status, reason)
            if status == 'confirmed':
                if state.done == 'found':
                    self.backups.add(state.pair.id)
                self.found_by_strategy[strategy.label] += 1
                if source != 'auto_review':
                    record_review(self.campaign, state.pair, outcome.result, outcome.data, reason)
                state.done, state.note = 'found', f'{strategy.label}: {reason}'
                mark = '✔ ПОДТВЕРЖДЁН'
                self.console.line(f'{state.pair.id:<5}   {mark}: {reason}. Вход: {outcome.result.get("candidate")}')
                self.submit_pending = True
            elif status == 'pending_review':
                self.console.line(f'{state.pair.id:<5}   ожидает проверки: {reason}')
            elif status == 'rejected':
                self.console.line(f'{state.pair.id:<5}   ✘ отклонён: {reason}')
        if not state.done and self.args.attempts and state.attempts >= self.args.attempts and state.in_flight == 0:
            state.done = 'exhausted'

    def flush_submission(self, wait=False):
        if not self.submitter or not (self.submit_pending or wait):
            return
        try:
            result = self.submitter.submit(wait=wait)
        except (OSError, ValueError) as error:
            self.console.line(f'ОТПРАВКА: ошибка — {error}')
            self.submit_pending = False
            return
        if result.get('omitted'):
            self.console.line('В лимит накопительного ZIP не вошли пары: ' + ', '.join(result['omitted']))
        if result['status'] == 'deferred':
            return                                        # interval not over yet, retry on the next tick
        self.submit_pending = False
        if result['status'] == 'submitted':
            self.submissions += 1
            self.console.line(f'ОТПРАВКА: {len(result["pairs"])} пар ({", ".join(result["pairs"])}) → принято, '
                              f'жду вердикт джаджа ({result.get("submission_id") or "без id"})')
            if result.get('submission_id'):
                self.watching.append([result['submission_id'], result['ids'], time.monotonic() + 3])
        elif result['status'] == 'client_error':
            self.console.line(f'ОТПРАВКА: клиент вернул ошибку — {result.get("client", "")[:300]}')
        elif result.get('reason') not in ('already_submitted', 'no_candidates'):
            self.console.line(f'ОТПРАВКА: {result}')

    def poll_verdicts(self, states):
        """Read the judge's verdict for sent ZIPs: HACKED closes a pair, anything else reopens it."""
        for entry in list(self.watching):
            submission_id, ids, due = entry
            if time.monotonic() < due:
                continue
            try:
                child = subprocess.run([sys.executable, str(PROJECT / 'client.py'), 'status', submission_id],
                                       cwd=PROJECT, capture_output=True, text=True, timeout=60)
                answer = json.loads(child.stdout)
            except (OSError, ValueError, subprocess.SubprocessError):
                entry[2] = time.monotonic() + 10
                continue
            if answer.get('state') != 'DONE':
                entry[2] = time.monotonic() + 3
                continue
            if not isinstance(answer.get('results'), dict) or not ids.keys() <= answer['results'].keys():
                entry[2] = time.monotonic() + 5
                continue
            self.watching.remove(entry)
            for pair, verdicts in (answer.get('results') or {}).items():
                verdicts = verdicts if isinstance(verdicts, list) else [verdicts]
                if pair not in ids:
                    continue
                state = states.get(pair)
                if 'HACKED' in verdicts:
                    self.console.line(f'{pair:<5} ДЖАДЖ: HACKED ✔ — взлом засчитан')
                    if state:
                        state.done, state.note = 'hacked', 'тест-система: HACKED (наш вход)'
                    continue
                reason = f'тест-система: {", ".join(map(str, verdicts)) or "нет вердикта"}'
                if pair in ids:
                    history.reject(self.campaign, ids[pair], reason)
                    self.submit_pending = True
                self.console.line(f'{pair:<5} ДЖАДЖ: {reason} — вход отклонён, пара снова в поиске')
                self.backups.discard(pair)
                if state and state.done in ('found', '', 'exhausted'):
                    state.done, state.note = '', reason
                    state.log.append({'label': 'джадж', 'verdict': 'не засчитан', 'input': '',
                                      'hypothesis': f'предыдущий найденный вход не засчитан тест-системой ({reason}); '
                                                    'вероятно, он недопустим или ломает решение только локально'})

            self.submitter.resolve(submission_id, answer)

    # -- output
    def print_plan(self, states):
        todo = [k for k, s in states.items() if not s.done]
        skipped = {k: s.note for k, s in states.items() if s.done}
        self.console.line(f'Архив: {self.args.archive} · пар в поиске: {len(todo)} · потоков: {self.args.workers} · '
                          f'попыток на пару: {self.args.attempts or "без лимита, до находки"} · ревьюер: {"нет" if self.args.no_review else "да"} · '
                          f'отправка: {"да" if self.args.submit else "нет"}' +
                          (f' · фокус: {self.args.focus}' if self.args.focus else ''))
        for key, note in skipped.items():
            self.console.line(f'{key:<5} пропуск — {note}')
        if todo:
            self.console.line('Ищу: ' + ', '.join(todo))

    def print_attempt(self, state, outcome):
        verdict = {'match': 'не сломалось (ответы совпали)', 'candidate': '★ РАСХОЖДЕНИЕ', 'invalid_input': 'вход недопустим',
                   'duplicate': 'повтор уже проверенного входа',
                   'format_error': 'плохой ответ Qwen', 'provider_error': 'ошибка API',
                   'deadline': 'достигнут лимит этапа', 'generator_error': 'генератор упал', 'inconclusive': 'неясно'}.get(outcome.verdict, outcome.verdict)
        result = outcome.result or {}
        timing = ''
        if result.get('solution'):
            timing = f' · решение {result["solution"].get("status")} {result["solution"].get("elapsed_ms")} мс'
        if result.get('_variants'):
            timing += (f' · стресс: {result["_variants"]} тестов, новых {result["_fresh"]}, '
                       f'вердикты {result["_stress_counts"]}')
        detail = outcome.reason if outcome.verdict != 'match' else ''
        self.console.line(f'{state.pair.id:<5} #{state.attempts:<2} {outcome.strategy.label:<28} {verdict}{timing}'
                          f' · {outcome.seconds:.0f} с' + (f' — {detail[:140]}' if detail else ''))
        if not self.args.quiet:
            pad = ' ' * 16
            self.console.line(f'{pad}подсказка: {outcome.hint}')
            if outcome.hypothesis:
                self.console.line(f'{pad}гипотеза Qwen: {" ".join(outcome.hypothesis.split())[:300]}')

    def print_status(self, states, running):
        counts = Counter(s.done or 'ищем' for s in states.values())
        self.console.line(f'── {self.console.elapsed() / 60:.1f} мин · попыток {self.stats["attempts"]} '
                          f'(в работе {running}, лимит Qwen {self.gate.limit}) · найдено {counts["found"]} · ищем {counts["ищем"]} · '
                          f'взломано ранее {counts["hacked"]} · исчерпано {counts["exhausted"]} · '
                          f'отправок {self.submissions}')

    def write_log(self, state, outcome):
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        row = {'time': time.time(), 'pair': state.pair.id, 'strategy': outcome.strategy.key,
               'kind': outcome.strategy.kind, 'format': outcome.strategy.response_format,
               'verdict': outcome.verdict, 'seconds': round(outcome.seconds, 1),
               'confirmation': outcome.confirmation[0] if outcome.confirmation else None,
               'variants': (outcome.result or {}).get('_variants'),
               'stress_counts': (outcome.result or {}).get('_stress_counts'),
               'match_feedback': (outcome.result or {}).get('_match_feedback'),
               'fresh_inputs': (outcome.result or {}).get('_fresh'),
               'hint_chars': len(outcome.hint),
               'solution_status': (outcome.result or {}).get('solution', {}).get('status')}
        with self.log_path.open('a', encoding='utf-8') as log:
            log.write(json.dumps(row, ensure_ascii=False) + '\n')

    def finish(self, states):
        self.flush_submission(wait=bool(self.submitter))
        self.console.line('═' * 72)
        self.console.line(f'Итог за {self.console.elapsed() / 60:.1f} мин: попыток {self.stats["attempts"]}, '
                          f'расхождений {self.stats["candidate"]}, совпадений {self.stats["match"]}, '
                          f'ошибок Qwen {self.stats["format_error"] + self.stats["provider_error"]}, '
                          f'429: {self.stats["rate_limited"]}, отправок {self.submissions}')
        names = {'unavailable': 'ошибка подготовки', 'found': 'НАЙДЕН', 'hacked': 'взломан ранее', 'exhausted': 'не найден', '': 'не завершён'}
        for key in sorted(states, key=lambda k: tuple(map(int, k.split('-')))):
            state = states[key]
            self.console.line(f'  {key:<5} {names[state.done]:<14} попыток {state.attempts:<3} {state.note[:120]}')
        if self.found_by_strategy:
            self.console.line('Сработавшие стратегии: ' + ', '.join(
                f'{label} {count}/{self.by_strategy[label]}' for label, count in self.found_by_strategy.most_common()))
        self.console.line(f'Журнал попыток: {self.log_path}')


def parser():
    root = argparse.ArgumentParser(prog='./run.sh qwen', description=__doc__,
                                   formatter_class=argparse.RawDescriptionHelpFormatter)
    root.add_argument('pairs', nargs='*', help='задачи или пары: 5 (все пары задачи 5), 4-5; по умолчанию все')
    root.add_argument('--workers', type=int, default=int(os.environ.get('HUNT_WORKERS', 2)),
                      help='параллельных запросов к Qwen (по умолчанию 2: сервер держит ~1 генерацию на ключ)')
    root.add_argument('--attempts', type=int, default=12,
                      help='попыток генерации на пару (по умолчанию 12; 0 — без лимита, пока не найдём)')
    root.add_argument('--stress-tests', type=int, choices=range(1, 1001), default=40, metavar='1..1000',
                      help='максимум seed на пару в первые 30 секунд (по умолчанию 40)')
    root.add_argument('--wa-only', action='store_true', help='проверять математические ответы на малых входах')
    root.add_argument('--plan-first', action='store_true', help='сравнить два случая перед генерацией WA, до 8192 токенов')
    root.add_argument('--minutes', type=float, default=0, help='общий лимит времени, 0 — без лимита')
    root.add_argument('--focus', choices=strategies.KINDS, help='искать в основном WA, TL, RE или ML')
    root.add_argument('--hint', action='append', default=[], help='своя подсказка; используется первой, можно несколько')
    root.add_argument('--array-profile', choices=array_profile.PROFILES,
                      help='один проверяемый профиль задачи об отрезках: 32 массива по 4096, seed из --seed')
    root.add_argument('--hint-mode', choices=strategies.REVIEW_MODES,
                      help='тип входа для своих подсказок: один вход, генератор, серия или замер')
    root.add_argument('--temperature', type=float, default=0.8, help='разнообразие ответов Qwen (по умолчанию 0.8)')
    root.add_argument('--timeout', type=float, default=150, help='таймаут одного запроса к Qwen, с')
    root.add_argument('--seed', type=int, help='seed выбора стратегий для воспроизводимости')
    root.add_argument('--no-review', action='store_true', help='не запускать агента-ревьюера')
    root.add_argument('--quiet', action='store_true', help='не печатать подсказку и гипотезу под каждой попыткой')
    root.add_argument('--no-skip-hacked', action='store_true', help='искать и по парам, уже засчитанным тест-системой')
    root.add_argument('--submit', action='store_true', help='сразу отправлять подтверждённые контртесты через client.py')
    root.add_argument('--submit-interval', type=float, default=31, help='минимум секунд между отправками (сервер: 30)')
    root.add_argument('--archive', default=str(DATA / 'problems.zip'))
    root.add_argument('--state', default=str(PROJECT / 'campaign'))
    root.add_argument('--strategies', action='store_true', help='показать пул стратегий и выйти')
    return root


def run_phases(args, argv):
    started = time.monotonic()
    deadline = min(float(os.environ.get('HARNESS_SEARCH_DEADLINE', 'inf')),
                   started + args.minutes * 60 if args.minutes else math.inf)
    code = 0
    if not args.array_profile and os.environ.get('HARNESS_FINAL_PHASE') != 'hypotheses' and (args.focus != 'TL' or args.wa_only):
        code = run_initial_sampling(argv, deadline, os.environ)
        if code == 130:
            return code
    if time.monotonic() >= deadline:
        return code or 0
    print('Переход к гипотезам.', flush=True)
    remaining = copy(args)
    remaining.stress_tests = 0
    remaining.deadline = deadline
    return Hunt(remaining).run()


def main(argv=None):
    from pathlib import Path
    args = parser().parse_args(argv)
    if args.strategies:
        print(strategies.describe_pool())
        return 0
    if args.array_profile:
        if len(args.hint) > 1 or args.hint_mode not in (None, 'generator'):
            parser().error('--array-profile принимает одну подсказку в режиме generator')
        args.hint = args.hint or ['Проверь воспроизводимую выборку.']
        args.hint_mode, args.attempts, args.no_review = 'generator', 1, True
    if not 1 <= args.workers <= 32 or not 0 <= args.attempts <= 1000:
        parser().error('--workers 1–32, --attempts 0–1000 (0 — без лимита)')
    args.archive, args.state = Path(args.archive), Path(args.state).resolve()
    token = PROJECT / '.secrets/participant.token'
    for candidate in (DATA / 'participant.token', DATA / 'private' / 'participant.token'):
        if candidate.is_file():
            token = candidate
    os.environ.setdefault('HACK_TOKEN_FILE', str(token))
    args.state.mkdir(parents=True, exist_ok=True)
    try:
        with (args.state / 'contest.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return run_phases(args, list(sys.argv[1:] if argv is None else argv))
    except BlockingIOError:
        print('В этой копии уже запущен поиск (campaign/contest.lock).', file=sys.stderr)
        return 2
    except (ValueError, OSError) as error:
        print(f'Ошибка: {error}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
