from contextlib import redirect_stdout
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from harness.__main__ import main, run_generator
from harness.history import events
from harness.provider import ProviderError, parse_completion


ANSWER = '{"input":"  2\\n","hypothesis":" разница "}'
ALTERNATIVE = '{"input":"3\\n","hypothesis":"другой ответ"}'
SECRET_FIXTURE = 'SYNTHETIC_TOKEN_MUST_NOT_APPEAR'


def completion(content, finish_reason='stop', **metadata):
    return json.dumps({'choices': [{'finish_reason': finish_reason,
                                   'message': {'content': content, **metadata}}]}).encode()


class ProviderFormatTests(unittest.TestCase):
    def test_plain_predictions_and_input(self):
        prefix = "HYPOTHESIS: equality\nREFERENCE: 2\nSOLUTION: 1\nBEGIN_INPUT\n"
        for data in (' 1  2 ', '0\n\n', ''):
            actual, note = parse_completion(completion(prefix + data + '\nEND_INPUT'), 'plain')
            self.assertEqual(actual, data.encode())
            self.assertIn('reference=2; solution=1', note)
        with self.assertRaises(ProviderError):
            parse_completion(completion(prefix + '0'), 'plain')

    def test_plain_accepts_unique_input_when_model_omits_predictions(self):
        raw = completion('```text\r\nBEGIN_INPUT\r\n0\r\n\r\nEND_INPUT\r\n```')
        self.assertEqual(parse_completion(raw, 'plain')[0], b'0\r\n')
        self.assertEqual(parse_completion(completion(ANSWER), 'plain')[0], b'  2\n')
        with self.assertRaises(ProviderError):
            parse_completion(completion('BEGIN_INPUT\n1\nEND_INPUT\nBEGIN_INPUT\n2\nEND_INPUT'), 'plain')

    def test_recovers_unambiguous_plain_input_without_predictions(self):
        data, _ = parse_completion(completion('idea\nBEGIN_INPUT\n  7  \n\nEND_INPUT'), 'plain')
        self.assertEqual(data, b'  7  \n')
        with self.assertRaises(ProviderError):
            parse_completion(completion('BEGIN_INPUT\nA\nEND_INPUT\nBEGIN_INPUT\nB\nEND_INPUT'), 'plain')

    def test_extracts_exact_candidate_from_known_wrappers(self):
        expected = (b'  2\n', 'разница')
        self.assertEqual(parse_completion(completion(ANSWER)), expected)
        self.assertEqual(parse_completion(completion(f'```JSON\r\n{ANSWER}\r\n```')), expected)
        self.assertEqual(parse_completion(completion(f'```\n{ANSWER}\n```')), expected)
        self.assertEqual(parse_completion(completion(f'<think>{ALTERNATIVE}</think>\n```json\n{ANSWER}\n```')),
                         expected)
        self.assertEqual(parse_completion(completion(ANSWER, reasoning_content=ALTERNATIVE)), expected)

    def test_literal_line_breaks_in_fenced_input(self):
        content = '```json\n{"input":"2\r\n3 4\n","hypothesis":"example"}\n```'
        self.assertEqual(parse_completion(completion(content)), (b'2\r\n3 4\n', 'example'))

    def test_rejects_ambiguous_or_malformed_content(self):
        for content in [
            f'{ANSWER}\n{ALTERNATIVE}',
            f'```json\n{ANSWER}\n```\n```json\n{ALTERNATIVE}\n```',
            '{"input":"2","input":"3","hypothesis":"test"}',
            f'[{ANSWER},{ALTERNATIVE}]',
            f'<think>unfinished\n{ANSWER}',
            f'<think><think>nested</think></think>\n{ANSWER}',
            f'```json\n{ANSWER}',
            '{"input":"2","hypothesis":" "}',
            r'{"input":"2","hypothesis":"\ud800"}',
            '{"input":"2","hypothesis":"test","metadata":NaN}',
        ]:
            with self.subTest(content=content), self.assertRaises(ProviderError):
                parse_completion(completion(content))
        envelopes = [
            b'{"choices":[]}',
            b'{"choices":[],"choices":[]}',
            json.dumps({'choices': [{'message': {'content': content}}
                                   for content in (ANSWER, ALTERNATIVE)]}).encode(),
        ]
        for envelope in envelopes:
            with self.subTest(envelope=envelope), self.assertRaises(ProviderError):
                parse_completion(envelope)

    def test_generator_mode_requires_python_source_field(self):
        source = 'print(2)\n'
        answer = {'hypotheses': ['a', 'b'], 'selected': 2, 'hypothesis': 'test', 'generator': source}
        self.assertEqual(parse_completion(completion(json.dumps(answer)), 'generator'),
                         (source.encode(), '1. a\n2. b\nВыбрана №2. test'))
        with self.assertRaises(ProviderError):
            parse_completion(completion(json.dumps(answer)))
        for content in [ANSWER, json.dumps({**answer, 'input': '2'}),
                        json.dumps({**answer, 'generator': ' '}),
                        json.dumps({**answer, 'selected': 3}), json.dumps({**answer, 'hypotheses': []})]:
            with self.subTest(content=content), self.assertRaises(ProviderError):
                parse_completion(completion(content), 'generator')
        # A usable generator with fields out of order is run, its notes kept as the hypothesis.
        self.assertEqual(parse_completion(completion(json.dumps({'generator': source, **answer})), 'generator'),
                         (source.encode(), 'test | a | b'))
        self.assertEqual(parse_completion(completion(json.dumps({'generator': source})), 'generator'),
                         (source.encode(), 'Qwen вернул генератор без пояснения'))

    def test_integer_input_in_generator_field(self):
        for source, expected in [(b'0', b'0\n'), (b'0\n', b'0\n'), (b'-3\r\n', b'-3\r\n')]:
            self.assertEqual(run_generator(source), expected)
        with self.assertRaisesRegex(ProviderError, 'пустой stdout'):
            run_generator(b'x = 0')

    def test_hypothesis_shapes_preserve_numbering(self):
        for options, selected, summary in [
            ('one', 1, '1. one'),
            (['one', {'id': 2, 'claim': 'two', 'why': 'reason'}], 2,
             '1. one\n2. claim: two | why: reason'),
        ]:
            answer = {'hypotheses': options, 'selected': selected, 'hypothesis': 'plan', 'generator': 'pass'}
            self.assertEqual(parse_completion(completion(json.dumps(answer)), 'generator'),
                             (b'pass', f'{summary}\nВыбрана №{selected}. plan'))
        for options, diagnostic in [([{'id': 1}], r'hypotheses\[0\]'), (['a'] * 4, 'элементов 4')]:
            answer = {'hypotheses': options, 'selected': 1, 'hypothesis': 'plan', 'generator': 'pass'}
            with self.assertRaisesRegex(ProviderError, diagnostic):
                parse_completion(completion(json.dumps(answer)), 'generator')

    def test_logs_only_bounded_format_metadata(self):
        response = completion(f'<think>{SECRET_FIXTURE}</think>\n```json\n{{\n```',
                              finish_reason='length', reasoning_content=SECRET_FIXTURE)
        with self.assertRaisesRegex(ProviderError, 'finish_reason=length') as error:
            parse_completion(response)
        error_text = str(error.exception)
        self.assertIn('столбец', error_text)
        self.assertNotIn(SECRET_FIXTURE, error_text)
        self.assertLess(len(error_text), 300)
        with self.assertRaises(ProviderError) as unknown_reason:
            parse_completion(completion('bad', finish_reason=SECRET_FIXTURE))
        self.assertNotIn(SECRET_FIXTURE, str(unknown_reason.exception))

    def test_review_cli_returns_findings_without_running_solution(self):
        finding = {'line': 1, 'explanation': 'Константа расходится с условием',
                   'fix': 'Использовать значение из условия'}
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / 'demo.zip'
            with ZipFile(archive, 'w') as fixture:
                fixture.writestr('1/statement.md', 'Synthetic fixture')
                fixture.writestr('1/1-correct.py', 'print(4)')
                fixture.writestr('1/1-1.py', 'print(3)')
            arguments = ['harness', 'review', '--provider', 'qwen', '--mock',
                         '--archive', str(archive), '--pair', '1-1', '--hint', 'Проверь константы']
            output = StringIO()
            with (patch.dict(os.environ, {'QWEN_BASE_URL': 'http://127.0.0.1:12345'}, clear=True),
                  patch('sys.argv', arguments),
                  patch('harness.provider.build_opener') as opener,
                  patch('harness.__main__.check') as check,
                  redirect_stdout(output)):
                request = opener.return_value.open
                request.return_value = BytesIO(completion(json.dumps({'findings': [finding]})))
                self.assertEqual(main(), 0)
                check.assert_not_called()
            payload = json.loads(request.call_args.args[0].data)
            self.assertIn('размеры массивов', payload['messages'][0]['content'])
            context = json.loads(payload['messages'][1]['content'])
            self.assertEqual(context['solution_source'], 'print(3)')
            self.assertEqual(context['hint'], 'Проверь константы')
            self.assertEqual(json.loads(output.getvalue()), {'pair': '1-1', 'findings': [finding]})

    def test_review_rejects_invalid_findings(self):
        self.assertEqual(parse_completion(completion('{"findings":[]}'), 'review'), [])
        for content in [ANSWER, '{"findings":[{"line":true,"explanation":"x","fix":"y"}]}',
                        '{"findings":[{"line":1,"explanation":"x","fix":" "}]}']:
            with self.subTest(content=content), self.assertRaises(ProviderError):
                parse_completion(completion(content), 'review')

    def test_review_supports_optional_test_mode(self):
        finding = {'line': 1, 'explanation': 'condition', 'fix': 'change', 'test_mode': 'benchmark'}
        self.assertEqual(parse_completion(completion(json.dumps({'findings': [finding]})), 'review'), [finding])
        finding['test_mode'] = 'unknown'
        with self.assertRaisesRegex(ProviderError, 'test_mode'):
            parse_completion(completion(json.dumps({'findings': [finding]})), 'review')

    def test_cli_stores_safe_diagnostic_without_network(self):
        response = completion(f'{SECRET_FIXTURE} invalid JSON', finish_reason='length')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / 'demo.zip'
            with ZipFile(archive, 'w') as fixture:
                fixture.writestr('1/statement.md', 'Synthetic fixture')
                fixture.writestr('1/1-correct.py', 'print(4)')
                fixture.writestr('1/1-1.py', 'print(3)')
            arguments = ['harness', 'generate', '--provider', 'qwen', '--mock',
                         '--archive', str(archive), '--pair', '1-1', '--state', tmp]
            output = StringIO()
            with (patch.dict(os.environ, {'QWEN_BASE_URL': 'http://127.0.0.1:12345'}, clear=True),
                  patch('sys.argv', arguments),
                  patch('harness.provider.build_opener') as opener,
                  redirect_stdout(output)):
                opener.return_value.open.return_value = BytesIO(response)
                self.assertEqual(main(), 1)
            event = events(root)['provider_events'][0]['result']
            self.assertEqual(event['verdict'], 'provider_error')
            self.assertEqual(json.loads(output.getvalue()), event)
            self.assertIn('finish_reason=length', event['reason'])
            self.assertNotIn(SECRET_FIXTURE, event['reason'])


if __name__ == '__main__':
    unittest.main()
