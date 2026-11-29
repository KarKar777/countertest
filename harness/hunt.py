"""Parallel counter-test hunt with Qwen agents.

    ./run.sh qwen                      # all pairs not yet hacked, 6 parallel Qwen requests
    ./run.sh qwen 3-4 5-1 --attempts 20 --focus TL
    ./run.sh qwen --submit             # send confirmed counter-tests as soon as they appear

Pipeline for one pair:
  1. reviewer agent (once per pair, cached): static review of the solution -> suspicious lines;
  2. generator agent: a weighted random strategy from harness/strategies.py (WA/TL/RE),
     the reviewer's finding when chosen, and a digest of previous attempts;
  3. local check: reference vs solution in the sandbox, validators and checkers;
  4. confirmation: auto_review recomputes the answer for known statements; a crash or
     timeout on a validated input is accepted; for unknown statements a validator agent
     checks admissibility against the statement;
  5. submission (with --submit): cumulative ZIP through client.py, at most every 31 s.
"""
import argparse
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import datetime
from hashlib import sha256
import json
import math
import os
import subprocess
import sys
import threading
import time
import fcntl

from . import auto_review, checker, history, provider, runner, strategies
from .__main__ import check, run_generator
from .examples import DATA, PROJECT
from .source import Archive
from .submit import Submitter


FATAL_HTTP = ('HTTP 401', 'HTTP 403')
RATE_LIMIT_PAUSE = (10, 20, 40, 60, 120)
STATUS_EVERY = 60
HACKED_REFRESH = 300
SMALL_INPUT = 300


class Fatal(RuntimeError):
    pass


@dataclass
class PairState:
    pair: object
    attempts: int = 0
    in_flight: int = 0
    done: str = ''                 # '', 'found', 'hacked', 'exhausted'
    recent: list = field(default_factory=list)
    log: list = field(default_factory=list)
    findings: list = None          # None until the reviewer ran
    reviewing: bool = False
    custom: list = field(default_factory=list)
    candidates: int = 0
    note: str = ''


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
    confirmation: tuple = None     # (status, reason, source): confirmed | rejected | unconfirmed
    findings: list = None
    fatal: str = ''


class Console:
    def __init__(self):
        self.lock = threading.Lock()
        self.started = time.monotonic()

    def line(self, text):
        with self.lock:
            print(f'{datetime.now():%H:%M:%S}  {text}', flush=True)

    def elapsed(self):
        return time.monotonic() - self.started


class Cooldown:
    """Shared pause after HTTP 429 so all workers back off together."""

    def __init__(self):
        self.lock = threading.Lock()
        self.until = 0.0
        self.streak = 0

    def wait(self):
        while True:
            with self.lock:
                delay = self.until - time.monotonic()
            if delay <= 0:
                return
            time.sleep(min(delay, 1.0))

    def hit(self):
        with self.lock:
            pause = RATE_LIMIT_PAUSE[min(self.streak, len(RATE_LIMIT_PAUSE) - 1)]
            self.streak += 1
            self.until = max(self.until, time.monotonic() + pause)
            return pause

    def ok(self):
        with self.lock:
            self.streak = 0


# ---------------------------------------------------------------- agents

def review_agent(pair, args):
    try:
        findings = provider.review(pair, False, min(args.timeout, 120), 2048,
                                   'Найди места, где решение может дать неверный ответ, упасть или работать слишком долго '
                                   'на допустимых данных. Не больше трёх самых вероятных находок; explanation и fix — '
                                   'по одному короткому предложению. Без рассуждений вне JSON.')
    except provider.ProviderError as error:
        return [], str(error)
    return [f for f in findings if isinstance(f, dict)][:6], ''


VALIDATOR_INSTRUCTIONS = (
    'Ты строгий проверяющий входных данных олимпиадной задачи. По условию проверь, что вход полностью '
    'соответствует формату и всем ограничениям (диапазоны, количество чисел, гарантии вроде различности, '
    'связности, отсутствия пересечений). Ничего не придумывай сверх условия. Верни только JSON-объект '
    '{"valid": true или false, "reason": "кратко, какое ограничение проверено или нарушено"}.'
)


def validator_agent(pair, data, generator_source, args):
    if len(data) <= 20000:
        shown = data.decode('utf-8', errors='replace')
        note = 'Полный вход.'
    else:
        shown = data[:3000].decode('utf-8', errors='replace')
        note = (f'Вход занимает {len(data)} байт; показаны первые 3000. Ниже исходник генератора, '
                'который его печатает: проверь ограничения по нему.')
    content = json.dumps({'statement': pair.statement, 'input': shown, 'note': note,
                          'generator': generator_source or ''}, ensure_ascii=False)
    answer = provider.ask_json(VALIDATOR_INSTRUCTIONS, content, timeout=args.timeout, max_tokens=1024,
                               temperature=0.0)
    return answer.get('valid') is True, str(answer.get('reason', ''))[:300]


def confirm(pair, data, result, generator_source, args):
    """(status, reason, source): status is confirmed / rejected / unconfirmed."""
    decision = auto_review.review(pair, data, result)
    if decision is not None:
        return ('confirmed' if decision.confirmed else 'rejected'), decision.reason, 'auto_review'
    solution = result.get('solution', {}).get('status')
    if result.get('input_status') == 'validated':
        if solution in ('runtime_error', 'cpu_timeout'):
            return 'confirmed', f'Вход прошёл валидатор, решение получило {solution}', 'validator'
        return 'confirmed', 'Вход прошёл валидатор, вывод решения отклонён чекером', 'validator'
    known = sha256(pair.statement.encode()).hexdigest() in checker.VALIDATORS
    if known:
        return 'unconfirmed', result.get('input_status_detail') or 'Валидатор требует ручной проверки', 'validator'
    try:
        valid, reason = validator_agent(pair, data, generator_source, args)
    except provider.ProviderError as error:
        return 'unconfirmed', f'Агент-валидатор недоступен: {error}', 'agent'
    return ('confirmed' if valid else 'rejected'), f'Агент-валидатор: {reason}', 'agent'


# ---------------------------------------------------------------- one attempt

def build_hint(state, strategy, custom):
    parts = [custom or strategy.prompt]
    if strategy.key == 'review' and state.findings:
        finding = state.findings[(state.attempts) % len(state.findings)]
        lines = state.pair.candidate.decode('utf-8', errors='replace').splitlines()
        number = finding.get('line', 0)
        code = lines[number - 1].strip() if 0 < number <= len(lines) else ''
        parts.append(f'Находка ревьюера: строка {number} `{code[:160]}` — {finding.get("explanation", "")[:400]}')
    if state.log:
        digest = []
        for entry in state.log[-4:]:
            item = f'[{entry["label"]}] → {entry["verdict"]}: {entry["hypothesis"][:160]}'
            if entry.get('input'):
                item += f' Вход: {entry["input"]!r}'
            digest.append(item)
        parts.append('Предыдущие попытки по этой паре не нашли расхождения, предложи другое свойство входа: '
                     + ' | '.join(digest))
    return ' '.join(parts)


def attempt_job(state, strategy, custom, args, cooldown, campaign):
    pair = state.pair
    hint = build_hint(state, strategy, custom)
    event = {'pair': pair.id, 'mock': False, 'hint': custom or strategy.prompt, 'strategy': strategy.key,
             'kind': strategy.kind, 'response_format': strategy.response_format}
    started = time.monotonic()
    generator_source = ''
    cooldown.wait()
    try:
        max_tokens = 6144 if strategy.response_format == 'generator' else 4096
        data, hypothesis = provider.generate(pair, False, args.timeout, max_tokens, hint,
                                             strategy.response_format, focus=strategy.focus,
                                             temperature=args.temperature)
        cooldown.ok()
        if strategy.response_format == 'generator':
            generator_source = data.decode('utf-8', errors='replace')
            event['generator'] = generator_source
            data = run_generator(data)
        result = check(pair, data, campaign, True, hypothesis)
    except provider.ProviderError as error:
        text = str(error)
        history.provider_event(campaign, {**event, 'verdict': 'provider_error', 'reason': text})
        if text.startswith('HTTP 429'):
            return Outcome('rate_limited', pair.id, strategy, reason=f'пауза {cooldown.hit()} с')
        verdict = 'format_error' if isinstance(error, provider.CompletionFormatError) else 'provider_error'
        if verdict == 'provider_error' and 'генератор' in text.lower():
            verdict = 'generator_error'
        return Outcome('attempt', pair.id, strategy, verdict, text[:200], seconds=time.monotonic() - started,
                       fatal=text if text.startswith(FATAL_HTTP) else '')
    except runner.Unavailable as error:
        return Outcome('attempt', pair.id, strategy, 'infrastructure', str(error), fatal=str(error))
    except (ValueError, OSError, UnicodeError) as error:      # e.g. generator printed more than 15 MiB
        history.provider_event(campaign, {**event, 'verdict': 'invalid_input', 'reason': str(error)})
        return Outcome('attempt', pair.id, strategy, 'invalid_input', str(error)[:200],
                       seconds=time.monotonic() - started)
    history.provider_event(campaign, {**event, 'id': result.get('id'), 'verdict': result['verdict'],
                                      'hypothesis': hypothesis, 'duplicate': result.get('duplicate', False)})
    verdict = result['verdict']
    if verdict == 'running' or result.get('duplicate'):
        verdict = 'duplicate'          # the same bytes were (or are being) checked by another attempt
    outcome = Outcome('attempt', pair.id, strategy, verdict, result.get('reason', ''), hypothesis,
                      time.monotonic() - started, data, result)
    if result.get('infrastructure'):
        outcome.fatal = result.get('reason', 'Среда запуска недоступна')
    if verdict == 'candidate' and not state.done:
        outcome.confirmation = confirm(pair, data, result, generator_source, args)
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
                               'validity': reason, 'failure': result.get('reason', '')})
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    temporary.replace(path)


class Hunt:
    def __init__(self, args):
        self.args = args
        self.console = Console()
        self.cooldown = Cooldown()
        self.campaign = args.state
        self.archive = Archive(args.archive)
        self.rng = strategies.new_rng(args.seed)
        self.stats = Counter()
        self.by_strategy = Counter()
        self.found_by_strategy = Counter()
        self.submitter = None
        self.submit_pending = False
        self.submissions = 0
        self.hacked_checked = 0.0
        self.log_path = self.campaign / 'hunt' / 'attempts.jsonl'

    # -- setup
    def select_pairs(self):
        available = [key for key, _ in self.archive.list()]
        wanted = [p for p in self.args.pairs if p != 'all'] or available
        unknown = sorted(set(wanted) - set(available))
        if unknown:
            raise ValueError('В архиве нет пар: ' + ', '.join(unknown))
        states = {key: PairState(self.archive.pair(key), custom=list(self.args.hint)) for key in wanted}
        confirmed = {e['pair'] for e in Submitter(self.args.archive, self.campaign, dry_run=True).manifest()}
        for key, state in states.items():
            if key in confirmed:
                state.done, state.note = 'found', 'подтверждённый контртест уже есть в истории'
        self.refresh_hacked(states, force=True)
        return states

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
        active = [s for s in states.values() if not s.done]
        if not active:
            return None
        cap = max(1, math.ceil(self.args.workers / len(active)))
        # Fewest attempts first keeps the search breadth-first across pairs.
        for state in sorted(active, key=lambda s: (s.attempts + s.in_flight, int(s.pair.id.split('-')[1]), int(s.pair.id.split('-')[0]))):
            # The review runs alongside the first attempts instead of blocking the pair.
            if not self.args.no_review and state.findings is None and not state.reviewing:
                state.reviewing = True
                return ('review', state)
            if state.in_flight >= cap or state.attempts + state.in_flight >= self.args.attempts:
                continue
            custom = state.custom.pop(0) if state.custom else None
            strategy = strategies.choose(state.pair, self.rng, state.findings or (), state.recent, self.args.focus)
            state.recent.append(strategy.key)
            return ('attempt', state, strategy, custom)
        return None

    def run(self):
        states = self.select_pairs()
        self.print_plan(states)
        if self.args.submit:
            self.submitter = Submitter(self.args.archive, self.campaign, client=PROJECT / 'client.py',
                                       interval=self.args.submit_interval)
        deadline = time.monotonic() + self.args.minutes * 60 if self.args.minutes else math.inf
        last_status = time.monotonic()
        futures = {}
        with ThreadPoolExecutor(self.args.workers) as pool:
            try:
                while True:
                    while len(futures) < self.args.workers and time.monotonic() < deadline:
                        job = self.next_job(states, futures)
                        if job is None:
                            break
                        if job[0] == 'review':
                            future = pool.submit(self.review_job, job[1])
                        else:
                            _, state, strategy, custom = job
                            state.in_flight += 1
                            future = pool.submit(attempt_job, state, strategy, custom, self.args,
                                                 self.cooldown, self.campaign)
                        futures[future] = job
                    if not futures:
                        if time.monotonic() >= deadline:
                            self.console.line('Лимит времени исчерпан.')
                        break
                    finished, _ = wait(futures, timeout=5, return_when=FIRST_COMPLETED)
                    for future in finished:
                        job = futures.pop(future)
                        self.handle(states, job, future.result())
                    self.flush_submission()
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
        cache = self.campaign / 'hunt' / f'review-{state.pair.id}-{history.check_id(state.pair, b"", {})[:12]}.json'
        if cache.is_file():
            return Outcome('review', state.pair.id, findings=json.loads(cache.read_text(encoding='utf-8')),
                           reason='из кэша')
        self.cooldown.wait()
        findings, error = review_agent(state.pair, self.args)
        if error.startswith('HTTP 429'):
            self.cooldown.hit()
            return Outcome('review', state.pair.id, findings=None, reason=error)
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
            what = f'{len(outcome.findings)} подозрительных мест' if outcome.findings else 'замечаний нет'
            extra = f' ({outcome.reason})' if outcome.reason else ''
            self.console.line(f'{state.pair.id:<5} ревью: {what}{extra}')
            return
        state.in_flight -= 1
        if outcome.kind == 'rate_limited':
            state.recent.pop() if state.recent else None
            self.stats['rate_limited'] += 1
            self.console.line(f'{state.pair.id:<5} лимит запросов Qwen (429), {outcome.reason}; попытка повторится')
            return
        state.attempts += 1
        self.stats['attempts'] += 1
        self.stats[outcome.verdict] += 1
        strategy = outcome.strategy
        self.by_strategy[strategy.label] += 1
        small = outcome.data if 0 < len(outcome.data) <= SMALL_INPUT else b''
        state.log.append({'label': strategy.label, 'verdict': outcome.verdict,
                          'hypothesis': outcome.hypothesis or outcome.reason,
                          'input': small.decode('utf-8', errors='replace') if small else ''})
        self.write_log(state, outcome)
        if outcome.fatal:
            raise Fatal(outcome.fatal)
        self.print_attempt(state, outcome)
        if outcome.verdict == 'candidate' and outcome.confirmation:
            state.candidates += 1
            status, reason, source = outcome.confirmation
            if status == 'confirmed':
                self.found_by_strategy[strategy.label] += 1
                if source != 'auto_review':
                    record_review(self.campaign, state.pair, outcome.result, outcome.data, reason)
                state.done, state.note = 'found', f'{strategy.label}: {reason}'
                self.console.line(f'{state.pair.id:<5}   ✔ ПОДТВЕРЖДЁН: {reason}. Вход: {outcome.result.get("candidate")}')
                self.submit_pending = True
            elif status == 'rejected':
                history.reject(self.campaign, outcome.result['id'], reason)
                self.console.line(f'{state.pair.id:<5}   ✘ отклонён: {reason}')
            else:
                self.console.line(f'{state.pair.id:<5}   ? нужна ручная проверка: {reason}')
                state.note = f'есть кандидат на ручную проверку: {outcome.result.get("candidate")}'
        if not state.done and state.attempts >= self.args.attempts and state.in_flight == 0:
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
        if result['status'] == 'deferred':
            return                                        # interval not over yet, retry on the next tick
        self.submit_pending = False
        if result['status'] == 'submitted':
            self.submissions += 1
            self.console.line(f'ОТПРАВКА: {len(result["pairs"])} пар ({", ".join(result["pairs"])}) → принято. '
                              f'Ответ: {result.get("client", "")[:200]}')
        elif result['status'] == 'client_error':
            self.console.line(f'ОТПРАВКА: клиент вернул ошибку — {result.get("client", "")[:300]}')
        elif result.get('reason') not in ('already_submitted', 'no_candidates'):
            self.console.line(f'ОТПРАВКА: {result}')

    # -- output
    def print_plan(self, states):
        todo = [k for k, s in states.items() if not s.done]
        skipped = {k: s.note for k, s in states.items() if s.done}
        self.console.line(f'Архив: {self.args.archive} · пар в поиске: {len(todo)} · потоков: {self.args.workers} · '
                          f'попыток на пару: {self.args.attempts} · ревьюер: {"нет" if self.args.no_review else "да"} · '
                          f'отправка: {"да" if self.args.submit else "нет"}' +
                          (f' · фокус: {self.args.focus}' if self.args.focus else ''))
        for key, note in skipped.items():
            self.console.line(f'{key:<5} пропуск — {note}')
        if todo:
            self.console.line('Ищу: ' + ', '.join(todo))

    def print_attempt(self, state, outcome):
        verdict = {'match': 'совпало', 'candidate': '★ РАСХОЖДЕНИЕ', 'invalid_input': 'вход недопустим',
                   'duplicate': 'повтор уже проверенного входа',
                   'format_error': 'плохой ответ Qwen', 'provider_error': 'ошибка API',
                   'generator_error': 'генератор упал', 'inconclusive': 'неясно'}.get(outcome.verdict, outcome.verdict)
        result = outcome.result or {}
        timing = ''
        if result.get('solution'):
            timing = f' · решение {result["solution"].get("status")} {result["solution"].get("elapsed_ms")} мс'
        detail = outcome.reason if outcome.verdict != 'match' else ''
        self.console.line(f'{state.pair.id:<5} #{state.attempts:<2} {outcome.strategy.label:<28} {verdict}{timing}'
                          f' · {outcome.seconds:.0f} с' + (f' — {detail[:140]}' if detail else ''))

    def print_status(self, states, running):
        counts = Counter(s.done or 'ищем' for s in states.values())
        self.console.line(f'── {self.console.elapsed() / 60:.1f} мин · попыток {self.stats["attempts"]} '
                          f'(в работе {running}) · найдено {counts["found"]} · ищем {counts["ищем"]} · '
                          f'взломано ранее {counts["hacked"]} · исчерпано {counts["exhausted"]} · '
                          f'отправок {self.submissions}')

    def write_log(self, state, outcome):
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        row = {'time': time.time(), 'pair': state.pair.id, 'strategy': outcome.strategy.key,
               'kind': outcome.strategy.kind, 'format': outcome.strategy.response_format,
               'verdict': outcome.verdict, 'seconds': round(outcome.seconds, 1),
               'confirmation': outcome.confirmation[0] if outcome.confirmation else None,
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
        names = {'found': 'НАЙДЕН', 'hacked': 'взломан ранее', 'exhausted': 'не найден', '': 'не завершён'}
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
    root.add_argument('pairs', nargs='*', help='ID пар (по умолчанию все); all — тоже все')
    root.add_argument('--workers', type=int, default=int(os.environ.get('HUNT_WORKERS', 6)),
                      help='параллельных запросов к Qwen (по умолчанию 6)')
    root.add_argument('--attempts', type=int, default=12, help='попыток генерации на пару (по умолчанию 12)')
    root.add_argument('--minutes', type=float, default=0, help='общий лимит времени, 0 — без лимита')
    root.add_argument('--focus', choices=strategies.KINDS, help='искать в основном WA, TL или RE')
    root.add_argument('--hint', action='append', default=[], help='своя подсказка; используется первой, можно несколько')
    root.add_argument('--temperature', type=float, default=0.8, help='разнообразие ответов Qwen (по умолчанию 0.8)')
    root.add_argument('--timeout', type=float, default=150, help='таймаут одного запроса к Qwen, с')
    root.add_argument('--seed', type=int, help='seed выбора стратегий для воспроизводимости')
    root.add_argument('--no-review', action='store_true', help='не запускать агента-ревьюера')
    root.add_argument('--no-skip-hacked', action='store_true', help='искать и по парам, уже засчитанным тест-системой')
    root.add_argument('--submit', action='store_true', help='сразу отправлять подтверждённые контртесты через client.py')
    root.add_argument('--submit-interval', type=float, default=31, help='минимум секунд между отправками (сервер: 30)')
    root.add_argument('--archive', default=str(DATA / 'problems.zip'))
    root.add_argument('--state', default=str(PROJECT / 'campaign'))
    root.add_argument('--strategies', action='store_true', help='показать пул стратегий и выйти')
    return root


def main(argv=None):
    from pathlib import Path
    args = parser().parse_args(argv)
    if args.strategies:
        print(strategies.describe_pool())
        return 0
    if not 1 <= args.workers <= 32 or not 1 <= args.attempts <= 200:
        parser().error('--workers 1–32, --attempts 1–200')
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
            return Hunt(args).run()
    except BlockingIOError:
        print('В этой копии уже запущен поиск (campaign/contest.lock).', file=sys.stderr)
        return 2
    except (ValueError, OSError) as error:
        print(f'Ошибка: {error}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
