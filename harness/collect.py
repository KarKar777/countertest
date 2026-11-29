"""Build a review manifest from live Qwen candidates, without sending anything."""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3

from .history import check_id, has_table, rejected_checks
from .source import Archive


def collect(archive_path, database, reviews=None, *, review_candidate=None, rejections=None, pairs=None, answers_only=False):
    archive = Archive(archive_path)
    candidates = {}
    reviews = reviews or {}
    uri = database.resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute('BEGIN')
        rejected = rejected_checks(database.parent, db)
        confirmed = dict(db.execute("SELECT id, reason FROM candidate_reviews WHERE status='confirmed'")) if (
            has_table(db, 'candidate_reviews')) else {}
        query = """
            SELECT p.result, c.id, c.pair, c.input, c.result
            FROM provider_events p
            JOIN checks c ON c.id = json_extract(p.result, '$.id') AND c.pair = p.pair
            WHERE json_extract(p.result, '$.verdict') = 'candidate'
            ORDER BY p.event_id
        """
        seen = set()
        for event_json, identifier, pair, data, check_json in db.execute(query):
            if pairs is not None and pair not in pairs:
                continue
            event = json.loads(event_json)
            if identifier in seen or identifier in rejected or event.get('mock') is not False or not check_json:
                continue
            seen.add(identifier)
            result = json.loads(check_json)
            if result.get('verdict') != 'candidate' or not result.get('settings'):
                continue
            try:
                current = archive.pair(pair)
            except (ValueError, KeyError):
                continue
            if check_id(current, data, result['settings']) != identifier:
                continue
            reference = result.get('reference', {})
            solution = result.get('solution', {})
            if reference.get('status') != 'ok' or (answers_only and solution.get('status') != 'ok'):
                continue
            item = {
                'pair': pair,
                'id': identifier,
                'sha256': hashlib.sha256(data).hexdigest(),
                'origin': 'organizer-qwen',
                'confirmed': False,
                'validity': ('Вход прошёл валидатор условия.' if
                             result.get('input_status') == 'validated' else ''),
                'failure': result.get('reason', ''),
                'details': {'reference': reference.get('status'), 'solution': solution.get('status'),
                            'input_status': result.get('input_status'),
                            'candidate_file': result.get('candidate'),
                            'hypothesis': event.get('hypothesis')},
            }
            review = reviews.get(identifier)
            # Older hunt manifests marked incomplete validation and input-only model
            # reviews as confirmed. Re-evaluate these entries, including copies in review.json.
            if review and not review.get('review_version') and str(review.get('validity', '')).startswith(
                    ('Отправляю без полной проверки', 'Агент-валидатор', 'Вход прошёл валидатор, вывод')):
                review = None
            if review and all(review.get(field) == item[field] for field in ('pair', 'sha256', 'origin')):
                for field in ('confirmed', 'validity', 'failure', 'review_version'):
                    if field in review:
                        item[field] = review[field]
            if identifier in confirmed:
                item.update(confirmed=True, validity=confirmed[identifier], review_version=2)
            if review_candidate is not None and item['confirmed'] is not True:
                decision = review_candidate(current, data, result)
                if decision is not None:
                    if not decision.confirmed:
                        if rejections is not None:
                            rejections[identifier] = (pair, decision.reason)
                        continue
                    item.update(confirmed=True, validity=decision.validity, failure=decision.reason)
            # Keep an approved input ahead of fresh candidates for the same pair.
            rank = (item['confirmed'] is not True, result.get('input_status') != 'validated',
                    len(data), identifier)
            if pair not in candidates or rank < candidates[pair][0]:
                candidates[pair] = (rank, item)
    pairs = sorted(candidates, key=lambda value: tuple(map(int, value.split('-'))))
    return {'format': 'harness-review-v1', 'checks': [candidates[pair][1] for pair in pairs]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', type=Path, required=True)
    parser.add_argument('--history', type=Path, required=True)
    args = parser.parse_args()
    try:
        manifest = collect(args.archive, args.history)
    except (OSError, sqlite3.Error, ValueError) as error:
        parser.exit(1, str(error) + '\n')
    print(json.dumps(manifest, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
