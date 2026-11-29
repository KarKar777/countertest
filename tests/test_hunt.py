"""Hunt engine with a fake Qwen on synthetic tasks; nothing reaches the real API."""
import io
import json
from pathlib import Path
import random
import tempfile
import sys
import time
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch
from zipfile import ZipFile

from harness import final, hunt, provider, runner, strategies
from harness.source import Archive


def make_archive(path):
    with ZipFile(path, 'w') as z:
        for task in ('1', '2'):
            z.writestr(f'{task}/statement.md', 'На входе одно целое n от 1 до 10. Выведите 2*n.\n')
            z.writestr(f'{task}/{task}-correct.py', 'print(2 * int(input()))\n')
        z.writestr('1/1-1.py', 'print(int(input()) + 1)\n')      # wrong unless n == 1
        z.writestr('2/2-1.py', 'print(2 * int(input()))\n')      # correct: never hacked


class SamplingDeadlineTest(unittest.TestCase):
    def test_tl_focus_goes_directly_to_code_review(self):
        args = hunt.parser().parse_args(['--focus', 'TL'])
        with patch.object(hunt, 'run_initial_sampling') as sampling, patch.object(hunt, 'Hunt') as engine:
            hunt.run_phases(args, ['--focus', 'TL'])
        sampling.assert_not_called()
        self.assertEqual(engine.call_args.args[0].stress_tests, 0)

    def test_slow_generator_is_stopped_and_search_resumes_once(self):
        args = hunt.parser().parse_args([])
        self.assertEqual(args.stress_tests, 40)
        self.assertEqual(final.SAMPLING_SECONDS, 30)
        run_until = final.run_until
        with tempfile.TemporaryDirectory() as tmp:
            late = Path(tmp) / 'late'
            def slow_phase(command, end, env):
                self.assertEqual(command[2], 'harness.sampling')
                self.assertEqual(float(env['HARNESS_SEARCH_DEADLINE']), end)
                code = f'import time; time.sleep(1); open({str(late)!r}, "w").close()'
                return run_until([sys.executable, '-c', code], end, env)
            with patch.object(final, 'SAMPLING_SECONDS', 0.2), patch.object(
                    final, 'run_until', side_effect=slow_phase) as stage, patch.object(hunt, 'Hunt') as engine:
                start = time.monotonic()
                hunt.run_phases(args, [])
                self.assertLess(time.monotonic() - start, 1)
            stage.assert_called_once()
            engine.return_value.run.assert_called_once()
            self.assertEqual(engine.call_args.args[0].stress_tests, 0)
            self.assertFalse(late.exists())
        self.assertTrue(all(strategy.repeat == 1 for strategy in strategies.POOL))
        self.assertTrue(all(strategy.repeat == 1 for strategy in strategies.REVIEW_MODES.values()))


class HuntTest(unittest.TestCase):
    def setUp(self):
        try:
            runner.Sandbox()
        except runner.Unavailable as error:
            self.skipTest(str(error))
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.archive = self.root / 'problems.zip'
        make_archive(self.archive)
        self.client = self.root / 'client.py'
        self.client.write_text('import sys\nprint("{\\"id\\": \\"x\\"}")\n')
        for name, value in (('judged_hacked', lambda: set()), ('PROJECT', self.root)):
            patcher = patch(f'harness.hunt.{name}', value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def run_hunt(self, *extra, generate=None, ask=None, review=False):
        args = hunt.parser().parse_args(['--archive', str(self.archive), '--state', str(self.root / 'campaign'),
                                         '--workers', '3', '--attempts', '4', '--seed', '1', '--no-review',
                                         *extra])
        # Most engine tests isolate the post-sampling phase.
        if '--stress-tests' not in extra:
            args.stress_tests = 0
        args.no_review = not review
        args.archive, args.state = Path(args.archive), Path(args.state)
        args.state.mkdir(parents=True, exist_ok=True)
        out = io.StringIO()
        with patch('harness.provider.generate', generate or self.fake_generate), \
                patch('harness.provider.ask_json', ask or (lambda *a, **k: {'valid': True, 'reference_correct': True, 'solution_correct': False, 'reason': 'n в [1, 10]'})), \
                redirect_stdout(out):
            code = hunt.Hunt(args).run()
        return code, out.getvalue()

    @staticmethod
    def fake_generate(pair, mock, timeout, max_tokens, hint, response_format='input', **options):
        if response_format == 'generator':
            return b'print(3)', 'генератор печатает 3'
        return b'5\n', 'n=5: ответ 10, решение даст 6'

    def test_random_prepass_before_review_and_observed_feedback(self):
        calls = []
        def generate(pair, mock, timeout, budget, hint, fmt, **options):
            calls.append((options['focus'], hint))
            if options['focus'] == 'sampling':
                self.assertEqual(fmt, 'generator')
                return b'import random\nprint(random.randint(1, 10))', 'random integers'
            return b'5\n', 'next hypothesis'
        def review(*args):
            calls.append(('review', ''))
            return []
        with patch.object(provider, 'review', side_effect=review):
            code, output = self.run_hunt('2-1', '--wa-only', '--workers', '2', '--stress-tests', '5',
                                         '--attempts', '2', generate=generate, review=True)
        self.assertEqual(code, 0)
        self.assertEqual([kind for kind, _ in calls], ['sampling', 'review', 'answer'])
        self.assertIn('Фактические ответы', calls[-1][1])
        rows = (self.root / 'campaign/hunt/attempts.jsonl').read_text().splitlines()
        first = json.loads(rows[0])
        self.assertEqual(first['stress_counts'], {'match': 5})
        self.assertGreater(first['fresh_inputs'], 1)
        self.assertIn('стресс: 5 тестов', output)

    def test_empty_stress_generator_gets_one_repair_before_review(self):
        calls = []
        def generate(pair, mock, timeout, budget, hint, fmt, **options):
            calls.append((options['focus'], hint))
            if len(calls) == 1:
                return b'def main(): print(3)', 'synthetic broken generator'
            return b'print(6)', 'synthetic fixed generator'
        code, output = self.run_hunt('1-1', '--wa-only', '--stress-tests', '12',
                                     '--attempts', '2', generate=generate)
        self.assertEqual(code, 0)
        self.assertEqual([kind for kind, _ in calls], ['sampling', 'sampling'])
        self.assertIn('пустой stdout', calls[1][1])
        self.assertIn('ПОДТВЕРЖДЁН', output)
        row = json.loads((self.root / 'campaign/hunt/attempts.jsonl').read_text().splitlines()[-1])
        self.assertEqual(row['variants'], 1)

    def test_first_finding_then_match_feedback_and_coverage(self):
        calls = []
        def generate(pair, mock, timeout, max_tokens, hint, response_format, **options):
            calls.append(hint)
            return self.fake_generate(pair, mock, timeout, max_tokens, hint, response_format)
        findings = [{'line': 1, 'explanation': text, 'fix': 'compare', 'test_mode': mode}
                    for text, mode in [('check equality', 'input'), ('check optimum', 'generator'),
                                       ('costly operation', 'benchmark')]]
        with patch.object(provider, 'review', return_value=findings):
            code, _ = self.run_hunt('2-1', '--workers', '1', generate=generate, review=True)
        self.assertEqual(code, 0)
        self.assertIn('check equality', calls[0])
        self.assertIn('costly operation', calls[1])
        self.assertIn('Фактические ответы:', calls[1])
        rows = (self.root / 'campaign/hunt/attempts.jsonl').read_text().splitlines()
        self.assertEqual([json.loads(row)['kind'] for row in rows], ['WA', 'TL', 'RE', 'ML'])

    def test_tl_review_continues_after_matching_output(self):
        calls = []

        def generate(pair, mock, timeout, budget, hint, fmt, **options):
            calls.append((fmt, options['focus'], hint))
            return f'print({len(calls) + 2})'.encode(), 'synthetic workload'

        findings = [{'line': i, 'explanation': f'нагрузка {i}', 'fix': 'измерить'} for i in (1, 2)]
        with patch.object(provider, 'review', return_value=findings) as review:
            self.run_hunt('2-1', '--focus', 'TL', '--attempts', '2', generate=generate, review=True)
        self.assertIn('раннего выхода', review.call_args.args[-1])
        self.assertEqual([(fmt, focus) for fmt, focus, _ in calls], [('generator', 'timing')] * 2)
        self.assertIn('нагрузка 1', calls[0][2])
        self.assertIn('нагрузка 2', calls[1][2])

    def test_wa_only_respects_explicit_generator(self):
        formats = []

        def generate(pair, mock, timeout, budget, hint, fmt, **options):
            formats.append((fmt, options['focus']))
            self.assertEqual(hint, 'long input')
            return b'print(3)', 'synthetic generated input'

        self.run_hunt('2-1', '--attempts', '1')
        self.run_hunt('2-1', '--wa-only', '--hint-mode', 'generator', '--hint', 'long input',
                      '--attempts', '1', generate=generate)
        self.assertEqual(formats, [('generator', 'specified_input')])

    def test_resource_focus_for_custom_generator(self):
        for kind, expected in [('TL', 'timing'), ('ML', 'memory'), ('RE', 'resources')]:
            with self.subTest(kind=kind):
                calls = []

                def generate(pair, mock, budget, tokens, hint, fmt, **options):
                    calls.append((fmt, options['focus']))
                    self.assertIn('проверяемое свойство', hint)
                    return b'print(3)', 'synthetic example'

                self.run_hunt('2-1', '--state', str(self.root / kind), '--attempts', '1',
                              '--focus', kind, '--hint-mode', 'generator', '--hint', 'проверяемое свойство',
                              generate=generate)
                self.assertEqual(calls, [('generator', expected)])

    def test_reviewer_can_request_a_generator_or_benchmark(self):
        for mode, focus in [('generator', 'answer'), ('benchmark', 'timing')]:
            with self.subTest(mode=mode):
                calls = []

                def generate(pair, mock, timeout, max_tokens, hint, response_format, **options):
                    calls.append((response_format, options['focus'], hint))
                    return b'print(3)', 'valid synthetic example'

                findings = [{'line': 1, 'explanation': 'проверь размер', 'fix': 'проверь формулу',
                             'test_mode': mode}]
                with patch.object(provider, 'review', return_value=findings):
                    self.run_hunt('2-1', '--workers', '1', '--attempts', '1', '--state', str(self.root / mode),
                                  generate=generate, review=True)
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0][:2], ('generator', focus))
                self.assertIn('Строка 1: проверь размер', calls[0][2])

    def test_pivot_after_match_is_stable_across_rate_limit_retries(self):
        calls = []
        def generate(pair, mock, timeout, budget, hint, fmt, **options):
            calls.append(hint)
            if len(calls) in (2, 3):
                raise provider.ProviderError('HTTP 429')
            return b'3', 'synthetic equality'
        with patch('harness.hunt.RATE_LIMIT_PAUSE', (0,)):
            self.run_hunt('2-1', '--workers', '1', '--wa-only', '--attempts', '2', generate=generate)
        # The second attempt repeats input "3", so one extra re-ask follows within that attempt.
        self.assertEqual(len(calls), 5)
        self.assertIn('Сменить гипотезу', calls[1])
        self.assertEqual(calls[1:4], [calls[1]] * 3)
        self.assertIn('уже проверен', calls[4])

    def test_plan_first_changes_wa_request(self):
        calls = []
        def generate(pair, mock, timeout, max_tokens, hint, response_format, **options):
            calls.append((max_tokens, hint, response_format))
            return self.fake_generate(pair, mock, timeout, max_tokens, hint, response_format)
        finding = {'line': 1, 'explanation': 'compare outputs', 'fix': 'check formula'}
        with patch.object(provider, 'review', return_value=[finding]):
            self.run_hunt('1-1', '--attempts', '1', '--plan-first', generate=generate, review=True)
        self.assertEqual(len(calls), 1)
        budget, hint, response_format = calls[0]
        self.assertEqual((budget, response_format), (8192, 'plain'))
        self.assertIn('сравни два допустимых', hint)

    def test_compile_error_skips_model(self):
        with ZipFile(self.archive, 'a') as archive:
            archive.writestr('3/statement.md', 'Print n.')
            archive.writestr('3/3-correct.py', 'print(input())')
            archive.writestr('3/3-1.cpp', 'synthetic syntax error')
        with patch.object(provider, 'review') as reviewer:
            _, output = self.run_hunt('3-1', review=True, generate=lambda *a, **k: self.fail('unexpected generation'))
        reviewer.assert_not_called()
        self.assertIn('compile_error', output)

    def test_finds_confirms_and_reports(self):
        code, text = self.run_hunt()
        self.assertEqual(code, 0)
        self.assertRegex(text, r'1-1 +✔ ПОДТВЕРЖДЁН')
        self.assertIn('2-1   не найден', text)
        review = json.loads((self.root / 'campaign' / 'review-hunt.json').read_text())
        self.assertEqual([c['pair'] for c in review['checks']], ['1-1'])
        rows = [json.loads(line) for line in (self.root / 'campaign/hunt/attempts.jsonl').read_text().splitlines()]
        self.assertEqual(sum(row['pair'] == '2-1' for row in rows), 4)

    def test_second_run_skips_found_pair_and_submits(self):
        self.run_hunt()
        code, text = self.run_hunt('--submit', '--submit-interval', '0', '2-1', '1-1')
        self.assertIn('1-1   пропуск — подтверждённый контртест уже есть', text)
        self.assertIn('ОТПРАВКА: 1 пар (1-1) → принято', text)

    def test_judge_verdict_reopens_or_closes_pair(self):
        for verdict, expected in (('NOT_HACKED', 'вход отклонён, пара снова в поиске'),
                                  ('HACKED', 'ДЖАДЖ: HACKED ✔')):
            with self.subTest(verdict=verdict):
                self.client.write_text(
                    'import json, sys\n'
                    'if sys.argv[1] == "submit":\n'
                    '    print(json.dumps({"submission_id": "s1", "state": "PENDING"}))\n'
                    'else:\n'
                    f'    print(json.dumps({{"state": "DONE", "results": {{"1-1": ["{verdict}"]}}}}))\n')
                for path in (self.root / 'campaign').glob('**/*'):
                    if path.is_file():
                        path.unlink()
                with patch('harness.hunt.time.sleep'):
                    code, text = self.run_hunt('1-1', '--submit', '--submit-interval', '0', '--attempts', '2',
                                               '--workers', '1')
                self.assertIn(expected, text)

    def test_resume_pending_upload_then_replace_after_judgment(self):
        self.client.write_text(
            'import json, sys, zipfile\n'
            'from pathlib import Path\n'
            'if sys.argv[1] == "submit":\n'
            '    with zipfile.ZipFile(sys.argv[2]) as z: n = z.read("1-1.in").strip().decode()\n'
            '    with Path("uploads").open("a") as f: print(n, file=f)\n'
            '    print(json.dumps({"submission_id":"sub_" + n}))\n'
            'else:\n'
            '    verdict = "HACKED" if sys.argv[2] == "sub_6" else "NOT_HACKED"\n'
            '    print(json.dumps({"state":"DONE","results":{"1-1":[verdict]}}))\n')
        args = ('1-1', '--submit', '--wa-only', '--workers', '1', '--attempts', '1', '--submit-interval', '0')
        poll = hunt.Hunt.poll_verdicts
        def interrupt_after_upload(engine, states):
            if engine.watching:
                raise InterruptedError('synthetic stop after upload')
            poll(engine, states)
        with patch.object(hunt.Hunt, 'poll_verdicts', interrupt_after_upload), self.assertRaises(InterruptedError):
            self.run_hunt(*args)
        code, log = self.run_hunt(*args, generate=lambda *a, **kw: (b'6\n', 'second input'))
        self.assertEqual(code, 0)
        self.assertIn('вход отклонён', log)
        self.assertIn('ДЖАДЖ: HACKED', log)
        self.assertEqual((self.root / 'uploads').read_text().splitlines(), ['5', '6'])

    def test_resume_after_candidate_commit_before_confirmation(self):
        with patch.object(hunt, 'confirm', side_effect=InterruptedError), self.assertRaises(InterruptedError):
            self.run_hunt('1-1', '--wa-only', '--attempts', '1')
        code, log = self.run_hunt('1-1', generate=lambda *a, **kw: self.fail('generation repeated'))
        self.assertEqual(code, 0)
        self.assertIn('перепроверка кандидата: confirmed', log)

    def test_alternative_solution_and_validator_unavailable(self):
        def unavailable(*args, **kwargs):
            raise provider.ProviderError('HTTP 429')
        code, log = self.run_hunt('1-1', '--attempts', '1', ask=unavailable)
        self.assertIn('ожидает проверки', log)
        def review(instructions, content, **kwargs):
            self.assertEqual(json.loads(content)['outputs'], {'reference': '10\n', 'solution': '6\n'})
            return {'valid': True, 'solution_correct': True, 'reason': 'both allowed'}
        self.run_hunt('1-1', '--attempts', '1', ask=review)
        self.assertFalse((self.root / 'campaign/review-hunt.json').exists())

    def test_task_number_selects_all_its_pairs(self):
        code, text = self.run_hunt('1', '--attempts', '1')
        self.assertIn('Ищу: 1-1', text)
        self.assertNotIn('2-1', text.split('Ищу:')[1].splitlines()[0])

    def test_agent_rejection_keeps_searching(self):
        code, text = self.run_hunt('1-1', ask=lambda *a, **k: {'valid': False, 'reason': 'n вне диапазона'})
        self.assertIn('✘ отклонён: Агент-валидатор: n вне диапазона', text)
        self.assertIn('1-1   не найден', text)

    def test_rate_limit_and_format_errors(self):
        calls = []

        def flaky(pair, mock, timeout, max_tokens, hint, response_format='input', **options):
            calls.append(hint)
            if len(calls) == 1:
                raise provider.ProviderError('HTTP 429: квота/лимит запросов')
            if len(calls) == 2:
                raise provider.CompletionFormatError('битый JSON')
            return self.fake_generate(pair, mock, timeout, max_tokens, hint, response_format)

        with patch('harness.hunt.RATE_LIMIT_PAUSE', (0,)):
            code, text = self.run_hunt('1-1', '--workers', '1', generate=flaky)
        self.assertIn('сервер Qwen перегружен (429/5xx)', text)
        self.assertIn('плохой ответ Qwen', text)
        self.assertIn('✔ ПОДТВЕРЖДЁН', text)
        # The failed attempt is described to Qwen in the next prompt.
        self.assertIn('Не сработало', calls[-1])

    def test_retry_length_once_then_restore_match(self):
        budgets = []
        def generate(pair, mock, timeout, max_tokens, hint, response_format, **options):
            budgets.append(max_tokens)
            if len(budgets) == 1:
                raise provider.TruncatedCompletion('finish_reason=length')
            return self.fake_generate(pair, mock, timeout, max_tokens, hint, response_format)
        self.run_hunt('2-1', '--attempts', '1', generate=generate)
        self.assertEqual(budgets, [budgets[0], budgets[0] * 2])
        hints = []
        def capture(pair, mock, timeout, max_tokens, hint, response_format, **options):
            hints.append(hint)
            return self.fake_generate(pair, mock, timeout, max_tokens, hint, response_format)
        self.run_hunt('2-1', '--attempts', '1', generate=capture)
        self.assertIn('Фактические ответы:', hints[0])
        self.assertIn('reference=', hints[0])

    def test_fatal_auth_error_stops(self):
        def denied(*a, **k):
            raise provider.ProviderError('HTTP 401: авторизация')
        code, text = self.run_hunt('1-1', generate=denied)
        self.assertEqual(code, 1)
        self.assertIn('ОСТАНОВКА: HTTP 401', text)


class GateTest(unittest.TestCase):
    def test_short_retry_and_retry_after(self):
        gate = hunt.Gate(2, fast_retry=True)
        error = provider.ProviderError('HTTP 429')
        with patch('harness.hunt.time.monotonic', return_value=100):
            with self.assertRaises(provider.ProviderError), gate:
                raise error
            self.assertEqual((gate.until, gate.limit), (101, 1))
        with patch('harness.hunt.time.monotonic', return_value=101):
            with self.assertRaises(provider.ProviderError), gate:
                raise error
            self.assertEqual(gate.until, 103)
        with patch('harness.hunt.time.monotonic', return_value=103):
            error.retry_after = 17
            with self.assertRaises(provider.ProviderError), gate:
                raise error
            self.assertEqual(gate.until, 120)

    def test_retry_after_header(self):
        with patch('harness.provider.time.time', return_value=0):
            self.assertEqual(provider.retry_after_seconds('2'), 2)
            self.assertEqual(provider.retry_after_seconds('Thu, 01 Jan 1970 00:00:09 GMT'), 9)
            self.assertEqual(provider.retry_after_seconds('unknown'), 0)

    def test_burst_of_429_counts_once_and_limit_recovers(self):
        gate = hunt.Gate(6)
        with patch('harness.hunt.RATE_LIMIT_PAUSE', (0, 0)):
            for _ in range(4):
                gate.active = 4
                gate.hit()
        self.assertEqual((gate.streak, gate.limit), (1, 3))
        gate.active = 0
        for _ in range(hunt.Gate.GROW_AFTER * 3):
            gate.ok()
        self.assertEqual(gate.limit, 6)
        with gate:
            self.assertEqual(gate.active, 1)
        self.assertEqual(gate.active, 0)


class StressTest(unittest.TestCase):
    def test_invalid_seeds_do_not_count_as_matches_or_stop_at_old_candidate(self):
        checks = [
            {'verdict': 'candidate', 'duplicate': True},
            {'verdict': 'invalid_input', 'reason': 'нарушен диапазон'},
            {'verdict': 'invalid_input', 'reason': 'лишние числа'},
        ]
        with tempfile.TemporaryDirectory() as tmp, patch.object(hunt, 'run_generator', return_value=b'1'), patch.object(hunt, 'check', side_effect=checks):
            archive = Path(tmp) / 'demo.zip'
            make_archive(archive)
            for i, row in enumerate(checks):
                row['id'] = str(i)
            _, result, variants = hunt.stress_run(Archive(archive).pair('2-1'), 'print(1)', 3, Path(tmp), 'fixture')
        self.assertEqual(variants, 3)
        self.assertEqual(result['verdict'], 'invalid_input')
        self.assertIn('с совпадением 0', result['reason'])
        self.assertIn('лишние числа', result['reason'])

    def test_seeded_replaces_qwen_seed_and_varies_output(self):
        source = 'import random\nrandom.seed(42)\nprint(random.randint(1, 10**9))\n'
        outputs = set()
        for seed in range(5):
            code = strategies.seeded(source, seed)
            self.assertNotIn('random.seed(42)', code)
            namespace = {}
            with redirect_stdout(io.StringIO()) as out:
                exec(code, namespace)
            outputs.add(out.getvalue())
        self.assertEqual(len(outputs), 5)


class StrategyTest(unittest.TestCase):
    def test_choice_covers_all_kinds_and_honours_focus(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / 'a.zip'
            make_archive(archive)
            pair = Archive(archive).pair('1-1')
        rng = random.Random(0)
        kinds = {strategies.choose(pair, rng).kind for _ in range(300)}
        self.assertEqual(kinds, {'WA', 'TL', 'RE', 'ML'})
        focused = [strategies.choose(pair, rng, focus='TL').kind for _ in range(300)]
        self.assertGreater(focused.count('TL') / len(focused), 0.6)
        recent = ['diff', 'trace', 'min']
        self.assertTrue(all(strategies.choose(pair, rng, recent=recent).key not in recent for _ in range(100)))


if __name__ == '__main__':
    unittest.main()


class FeedbackTest(unittest.TestCase):
    def test_timing_note_and_tl_hint(self):
        note, ratio = hunt.timing_note({'solution': {'elapsed_ms': 710, 'status': 'ok'},
                                        'reference': {'elapsed_ms': 280}})
        self.assertIn('отношение 2.5×', note)
        self.assertAlmostEqual(ratio, 711 / 281)
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / 'a.zip'
            make_archive(archive)
            state = hunt.PairState(Archive(archive).pair('1-1'))
        state.best_timing = note + "; вход '5'"
        tl = next(s for s in strategies.POOL if s.kind == 'TL')
        wa = next(s for s in strategies.POOL if s.kind == 'WA')
        self.assertIn('Самый медленный', hunt.build_hint(state, tl, None))
        self.assertNotIn('Самый медленный', hunt.build_hint(state, wa, None))

    def test_pack_strategy_is_single_input_and_mentions_multitest(self):
        pack = next(s for s in strategies.POOL if s.key == 'pack')
        self.assertEqual((pack.repeat, pack.response_format), (1, 'generator'))
        self.assertIn('несколько наборов', pack.prompt)
        self.assertIn('несколько наборов', strategies.sampling(10).prompt)
