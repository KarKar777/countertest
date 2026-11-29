"""Resume a bounded, numerically ordered pass using the regular generate/check path."""
import argparse
from contextlib import closing
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

from . import history as check_history
from . import submit as auto_submit
from .provider import RESPONSE_FORMATS
from .source import Archive


STRATEGIES = (
    'Check a boundary case allowed by the statement. Explain its admissibility.',
    'Try a distinct hypothesis involving equal values, ordering, or an end condition.',
    'Look for a small regular example that distinguishes the algorithms.',
)
VERDICTS = {'match', 'candidate', 'inconclusive', 'provider_error', 'invalid_input', 'running'}


def positive(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError('must be positive')
    return number


def output(**fields):
    print(json.dumps(fields, ensure_ascii=False), flush=True)


def archive_digest(archive):
    digest = hashlib.sha256()
    with archive.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def run_one(args, pair, hint, remaining):
    command = [sys.executable, '-m', 'harness', 'generate', '--provider', 'qwen',
               '--archive', str(args.archive), '--pair', pair, '--state', str(args.state),
               '--attempts', '1', '--max-tokens', str(args.max_tokens),
               '--model-timeout', str(min(args.model_timeout, math.ceil(remaining))),
               '--hint', hint, '--response-format', args.response_format]
    if args.mock:
        command.append('--mock')
    try:
        child = subprocess.run(command, timeout=remaining, capture_output=True,
                               pass_fds=(args.lock_fd,))
    except subprocess.TimeoutExpired:
        return {'verdict': 'inconclusive', 'detail': 'pair_time_limit'}
    for line in reversed(child.stdout.splitlines()):
        try:
            row = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if isinstance(row, dict) and row.get('pair') == pair and row.get('verdict') in VERDICTS:
            return {key: row[key] for key in ('verdict', 'id', 'hypothesis', 'detail', 'reason',
                                              'infrastructure', 'candidate', 'input_status') if key in row}
    return {'verdict': 'infrastructure_error', 'detail': 'generate returned no result',
            'exit_code': child.returncode}


def run(args, db):
    db.row_factory = sqlite3.Row
    db.execute('''CREATE TABLE IF NOT EXISTS attempts (
        id INTEGER PRIMARY KEY, pair TEXT NOT NULL, pass INTEGER NOT NULL,
        elapsed REAL NOT NULL, verdict TEXT NOT NULL, result TEXT NOT NULL
    )''')
    # A killed parent may already have sent a paid request. Keep its reservation.
    with db:
        db.execute("UPDATE attempts SET verdict='interrupted' WHERE verdict='reserved'")
    if args.reject_attempt is not None:
        row = db.execute('SELECT pair, verdict, result FROM attempts WHERE id=?',
                         (args.reject_attempt,)).fetchone()
        if row is None or row['verdict'] != 'candidate':
            raise ValueError('only an existing candidate may be rejected')
        result = json.loads(row['result'])
        result['rejection_reason'] = args.reason.strip()
        check_id = result.get('id')
        if not check_id:
            raise ValueError('candidate has no check ID')
        check_history.reject(args.state, check_id, result['rejection_reason'])
        with db:
            db.execute("UPDATE attempts SET verdict='rejected', result=? WHERE id=?",
                       (json.dumps(result), args.reject_attempt))
        output(pair=row['pair'], batch_attempt_id=args.reject_attempt, status='rejected',
               reason=result['rejection_reason'])
        return 0
    pairs = [pair for pair, _ in Archive(args.archive).list()]
    if args.pair:
        unknown = sorted(set(args.pair) - set(pairs))
        if unknown:
            raise ValueError('unknown pairs: ' + ', '.join(unknown))
        pairs = [pair for pair in pairs if pair in args.pair]
    if not pairs:
        raise ValueError('archive contains no matching pairs')
    total, = db.execute('SELECT COUNT(*) FROM attempts').fetchone()
    with check_history.connect(args.state) as checks:
        rejected = check_history.rejected_checks(args.state, checks)
    for pair in pairs:
        history = db.execute('SELECT * FROM attempts WHERE pair=? ORDER BY id', (pair,)).fetchall()
        candidate = next((row for row in history
                          if row['verdict'] == 'candidate'
                          and json.loads(row['result']).get('id') not in rejected), None)
        if candidate is not None:
            output(pair=pair, status='candidate_saved', batch_attempt_id=candidate['id'],
                   check_id=json.loads(candidate['result']).get('id'))
            continue
        previous = [row for row in history if row['pass'] == args.pass_number]
        remaining = args.pair_seconds - sum(row['elapsed'] for row in previous)
        if any(row['verdict'] == 'inconclusive' and not json.loads(row['result']).get('infrastructure')
               for row in previous):
            output(pair=pair, status='deferred')
            continue
        for index in range(len(previous), args.per_pair):
            if remaining <= 0:
                break
            if total >= args.budget:
                output(status='budget_exhausted', attempts=total, next_pair=pair)
                finish_submissions(args)
                return 0
            with db:
                reservation = db.execute(
                    "INSERT INTO attempts(pair,pass,elapsed,verdict,result) VALUES (?,?,?,'reserved','{}')",
                    (pair, args.pass_number, remaining)).lastrowid
            strategy = STRATEGIES[len(history) % len(STRATEGIES)]
            hints = []
            for row in history[-3:]:
                prior = json.loads(row['result'])
                note = prior.get('rejection_reason') or prior.get('hypothesis') or ''
                hints.append(row['verdict'] + ' ' + str(note)[:200])
            hint = strategy + (' Prior attempts: ' + ' | '.join(hints) if hints else '')
            start = time.monotonic()
            result = run_one(args, pair, hint, remaining)
            if result['verdict'] == 'candidate' and result.get('id') in rejected:
                result['verdict'] = 'rejected'
                result['rejection_reason'] = rejected[result['id']]
            elapsed = time.monotonic() - start
            with db:
                db.execute('UPDATE attempts SET elapsed=?, verdict=?, result=? WHERE id=?',
                           (elapsed, result['verdict'], json.dumps(result), reservation))
            remaining -= elapsed
            total += 1
            verdict = result['verdict']
            output(pair=pair, pass_number=args.pass_number, attempt=index+1,
                   batch_attempt_id=reservation, **result)
            if verdict in {'provider_error', 'infrastructure_error'}:
                finish_submissions(args)
                return 2
            if verdict == 'candidate':
                send(args, wait=False)
            if verdict in {'candidate', 'inconclusive'}:
                break
            history.append({'verdict': verdict, 'result': json.dumps(result)})
        if not any(json.loads(row['result']).get('id') not in rejected for row in db.execute(
                "SELECT result FROM attempts WHERE pair=? AND verdict='candidate'", (pair,))):
            output(pair=pair, status='deferred')
    output(status='pass_finished', attempts=total, pass_number=args.pass_number)
    finish_submissions(args)
    return 0


def send(args, wait):
    if getattr(args, 'submitter', None) is None:
        return
    try:
        result = args.submitter.submit(wait=wait)
    except (OSError, ValueError, sqlite3.Error) as error:
        result = {'status': 'error', 'reason': str(error)}
    output(event='auto_submit', **result)


def finish_submissions(args):
    """Send candidates that are still waiting for the interval before the batch exits."""
    send(args, wait=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', type=Path, required=True)
    parser.add_argument('--state', type=Path, default=Path(os.environ.get('HACK_STATE', '.harness')))
    parser.add_argument('--budget', type=positive, default=1,
                        help='total requests allowed for this archive in this state directory, including previous runs')
    parser.add_argument('--pass', dest='pass_number', type=positive, default=1,
                        help='increment for a new pass over deferred pairs')
    parser.add_argument('--per-pair', type=positive, default=3)
    parser.add_argument('--pair-seconds', type=positive, default=300)
    parser.add_argument('--model-timeout', type=positive, default=60)
    parser.add_argument('--max-tokens', type=positive, default=2048)
    parser.add_argument('--pair', action='append', help='restrict the pass to these pair IDs (repeatable)')
    parser.add_argument('--response-format', choices=RESPONSE_FORMATS, default='input')
    parser.add_argument('--mock', action='store_true', help='use the local synthetic API')
    parser.add_argument('--reject-attempt', type=positive, metavar='BATCH_ID',
                        help='record a manual rejection and make this pair eligible again')
    parser.add_argument('--reason', help='reason for rejecting that candidate')
    parser.add_argument('--auto-submit', action='store_true',
                        help='send every new live-Qwen candidate through the official client.py')
    auto_submit.add_arguments(parser)
    args = parser.parse_args(argv)
    if args.auto_submit and args.mock:
        parser.error('--auto-submit sends only live Qwen candidates; it cannot be combined with --mock')
    if (args.reject_attempt is not None) != bool(args.reason and args.reason.strip()):
        parser.error('--reject-attempt requires a nonempty --reason')
    if args.model_timeout > 300 or args.max_tokens > 32768:
        parser.error('--model-timeout must be at most 300 and --max-tokens at most 32768')
    directory = args.state / 'batch'
    directory.mkdir(parents=True, exist_ok=True)
    try:
        key = archive_digest(args.archive) + ('-mock' if args.mock else '-qwen')
        with (directory / (key + '.lock')).open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # Keep the lock until any in-flight request exits, even if the coordinator is killed.
            args.lock_fd = lock.fileno()
            args.submitter = None
            if args.auto_submit and args.reject_attempt is None:
                args.submitter = auto_submit.Submitter(
                    args.archive, args.state, client=args.client, interval=args.submit_interval,
                    unvalidated=args.submit_unvalidated)
            with closing(sqlite3.connect(directory / (key + '.sqlite3'))) as db:
                return run(args, db)
    except BlockingIOError:
        parser.exit(2, 'another batch is using this archive and state\n')
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(2, str(exc) + '\n')


if __name__ == '__main__':
    sys.exit(main())
