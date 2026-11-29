"""Update the review list and package confirmed contest inputs."""
import argparse
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
from zipfile import BadZipFile

from .auto_review import review_candidate
from .bundle import write_bundle
from .collect import collect
from .examples import DATA, PROJECT
from .history import reject


def load_reviews(path):
    manifest = json.loads(path.read_text(encoding='utf-8'))
    if (not isinstance(manifest, dict) or manifest.get('format') != 'harness-review-v1'
            or not isinstance(manifest.get('checks'), list)):
        raise ValueError(f'{path}: ожидается манифест harness-review-v1')
    return manifest['checks']


def pack(archive, state, output=None):
    history = state / 'history.sqlite3'
    if not history.is_file():
        print('История Qwen пока отсутствует. Запусти ./run.sh qwen all.')
        return None

    review_file = state / 'review.json'
    reviews = {}
    for path in sorted(state.glob('review-*.json')):
        reviews.update((item['id'], item) for item in load_reviews(path) if item.get('confirmed') is True)
    if review_file.is_file():
        reviews.update((item['id'], item) for item in load_reviews(review_file))

    rejections = {}
    manifest = collect(archive, history, reviews, review_candidate=review_candidate, rejections=rejections)
    for identifier, (pair, reason) in rejections.items():
        reject(state, identifier, reason)
        print(f'{pair}: исключён из архива. {reason}')
    content = json.dumps(manifest, ensure_ascii=False, indent=2) + '\n'
    if not review_file.is_file() or review_file.read_text(encoding='utf-8') != content:
        with tempfile.NamedTemporaryFile(dir=state, mode='w', encoding='utf-8', delete=False) as staged:
            temporary = Path(staged.name)
            try:
                staged.write(content)
                staged.close()
                temporary.replace(review_file)
            finally:
                temporary.unlink(missing_ok=True)

    approved = [item for item in manifest['checks'] if item['confirmed'] is True]
    pending = [item['pair'] for item in manifest['checks'] if item['confirmed'] is not True]
    if pending:
        print(f'Автопроверка пока не подтвердила: {", ".join(pending)}. Отчёт: {review_file.resolve()}')
    if not approved:
        print('Подтверждённых контртестов пока нет.')
        return None

    if output is None:
        contents = [(item['pair'], item['sha256']) for item in approved]
        digest = hashlib.sha256(json.dumps(contents).encode('utf-8')).hexdigest()[:12]
        output = state / f'submission-{digest}.zip'
    count, size = write_bundle({**manifest, 'checks': approved}, history, output)
    print(f'{output.resolve()}: {count} пар, {size} байт')
    return output


def main():
    parser = argparse.ArgumentParser(description='Собрать подтверждённые контртесты Qwen в ZIP')
    parser.add_argument('--output', type=Path, help='путь к ZIP от корня countertest или абсолютный путь')
    args = parser.parse_args()
    try:
        pack(DATA / 'problems.zip', PROJECT / 'campaign', args.output)
    except (OSError, ValueError, KeyError, sqlite3.Error, BadZipFile) as error:
        parser.exit(1, f'Ошибка упаковки: {error}\n')


if __name__ == '__main__':
    main()
